"""真实发布地图上的移动遇敌闭环验收：一次“去 P-05 占点”，先停后打，战后继续占点。

验收内容：
- 玩家只下达一次“去 P-05 占点”；途中交战，原占点任务保留；
- 进入射程先停下再开火，数值按五点规则（静止16、冷却10秒、同步伤害）；
- 交战结束后，只要单位仍能移动，就继续前往 P-05 并完成占领。

部署位与射界来自生产发布地图探针（z=5800 道路）：红方两坦克
(1400/1200, 5800)，蓝方 B-G01 (10400, 5800) 前进、B-G02 (10200, 2000) 留守，
保证单方未被全灭、终局不提前触发。测试使用正式发布链路
fivepoint_map_release.load()，不用合成 FixtureGeometry。
"""

import json
import unittest
from copy import deepcopy
from pathlib import Path

from backend import fivepoint_engine as engine
from backend import fivepoint_map_release
from backend.fivepoint_service import point_plan_tasks
from backend.fivepoint_parameters import VERSION, number
from backend.spatial import business, meters

RED_CAMPS = [(1100.0, 5300.0), (1100.0, 5700.0), (1100.0, 6100.0)]
BLUE_CAMPS = [(10100.0, 1950.0), (10100.0, 2250.0), (10100.0, 2650.0)]
RED_TANKS = {"R-G01": (1400.0, 5800.0), "R-G02": (1200.0, 5800.0)}
BLUE_TANKS = {"B-G01": (10400.0, 5800.0), "B-G02": (10200.0, 2000.0)}
MOVERS = ("R-G01", "R-G02", "B-G01")


def unit_of(core, identity):
    return next(unit for unit in core["units"] if unit["unit_id"] == identity)


class FivepointEncounterRealMapTests(unittest.TestCase):
    """生产发布地图上的停下-继续-占点闭环；只断言动态时序，不硬编码步号。"""

    def test_go_capture_p05_halt_fight_resume_and_capture(self):
        report = json.loads(Path(fivepoint_map_release.REPORT_FILE).read_text(encoding="utf-8"))
        camps = []
        for side, positions in (("red", RED_CAMPS), ("blue", BLUE_CAMPS)):
            for kind, xy in zip(("recon", "ground", "support"), positions):
                camps.append(dict(camp_id=f"{side}-{kind}", side=side, unit_type=kind, position=business(xy)))
        units = []
        for side, tanks in (("red", RED_TANKS), ("blue", BLUE_TANKS)):
            for unit_id, xy in tanks.items():
                units.append(dict(unit_id=unit_id, side=side, unit_type="ground", position=business(xy)))
        state = dict(manifest=dict(requested_rule_version=VERSION,
                                   map_source_sha256=report["sources"]["definition"]),
                     lifecycle=dict(phase="preparing", ready=dict(red=True, blue=True)),
                     camps=camps, units=units)
        binding, geometry = fivepoint_map_release.load(state)
        self.assertTrue(binding["map_hash"])
        rosters = {side: [dict(unit_id=unit_id, unit_type="ground",
                               position=dict(xy=list(meters(business(xy))), layer=binding["deployment_layer"]))
                          for unit_id, xy in tanks.items()] for side, tanks in (("red", RED_TANKS), ("blue", BLUE_TANKS))}
        engine_camps = [dict(camp_id=camp["camp_id"], side=camp["side"], unit_type=camp["unit_type"],
                             position=dict(xy=list(meters(camp["position"])), layer=binding["deployment_layer"]))
                        for camp in camps]
        core = engine.initialize(rosters, binding["points"], engine_camps, binding["map_hash"], geometry,
                                 binding["capacity_per_side"])
        core["frozen"]["camp_service_anchors"] = deepcopy(getattr(geometry, "service_anchors", []))
        core["frozen_hash"] = engine.digest(core["frozen"])

        issued = {"red": False, "blue": False}
        halt_steps, mutual_halt = [], False
        blue_dead, red_shot = False, False
        for _ in range(400):
            if core["phase"] == "finished":
                break
            if core["phase"] == "planning":
                if not issued["red"]:
                    core = engine.submit_plan(core, "red", {}, core["step"], tasks=point_plan_tasks(core, "red", [
                        dict(unit_id="R-G01", text="去 P-05 占点"),
                        dict(unit_id="R-G02", text="去 P-05 占点")]))
                    issued["red"] = True
                else:
                    core = engine.submit_plan(core, "red", {}, core["step"], decision="reject")
                if not issued["blue"]:
                    core = engine.submit_plan(core, "blue", {}, core["step"], tasks=point_plan_tasks(core, "blue", [
                        dict(unit_id="B-G01", text="去 P-05 占点")]))
                    issued["blue"] = True
                else:
                    core = engine.submit_plan(core, "blue", {}, core["step"], decision="reject")
            before = {identity: unit_of(core, identity)["position"]["xy"] for identity in MOVERS}
            energies = {identity: unit_of(core, identity)["energy"] for identity in MOVERS}
            core = engine.advance(core, geometry, core["step"], f"real-encounter-{core['step']}")
            halts = core.get("step_halts", [])
            if halts:
                halt_steps.append((core["step"], halts))
                for identity in halts:
                    self.assertEqual(unit_of(core, identity)["position"]["xy"], before[identity],
                                     f"第{core['step']}步 {identity} 停下必须不移动")
                    self.assertEqual(unit_of(core, identity)["energy"], energies[identity],
                                     f"第{core['step']}步 {identity} 停下不得消耗移动能源")
                if {"R-G01", "R-G02", "B-G01"} <= set(halts):
                    mutual_halt = True
                red_tasks = {task["task_id"]: task for task in core["tasks"]["red"]}
                for task in red_tasks.values():
                    self.assertNotIn(task["status"], ("failed", "cancelled"),
                                     f"交战中红方任务 {task['task_id']} 不得失败")
            for shot in core.get("step_shots", []):
                if shot["source_id"] in ("R-G01", "R-G02") and shot["target_id"] == "B-G01":
                    red_shot = True
                    self.assertEqual(number(shot["amount"]), 16)
            if "B-G01" in core["kills"]["red"] and not blue_dead:
                blue_dead = True
                self.assertEqual(unit_of(core, "B-G01")["retired"], "destroyed")
                self.assertIsNone(unit_of(core, "R-G01").get("retired"))
            if issued["red"] and core.get("tasks", {}).get("red"):
                captures = [task for task in core["tasks"]["red"] if task.get("target_point_id") == "P-05"]
                if captures and all(task["status"] == "completed" for task in captures):
                    break
        self.assertTrue(issued["red"] and issued["blue"], "双方各只下达一次占点指令")
        self.assertTrue(halt_steps, "真实地图上应出现移动遇敌停下")
        self.assertTrue(mutual_halt, "红蓝双方坦克应同时停下交火")
        self.assertTrue(red_shot, "红方停下后应按五点规则开火")
        self.assertTrue(blue_dead, "交战中蓝方坦克应被击毁")
        captures = [task for task in core["tasks"]["red"] if task.get("target_point_id") == "P-05"]
        self.assertTrue(captures and all(task["status"] == "completed" for task in captures),
                        "交战结束后红方应继续前往并占领 P-05")
        point = next(point for point in core["points"] if point["point_id"] == "P-05")
        self.assertEqual(point["owner"], "red")
        moves = [task for task in core["tasks"]["red"] if task.get("target_point_id") is None]
        self.assertTrue(moves and all(task["status"] == "completed" for task in moves))
        blue_tasks = {task["task_id"]: task for task in core["tasks"]["blue"]}
        self.assertEqual(blue_tasks["point-0-B-G01"]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
