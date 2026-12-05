"""真实发布地图上的分钟内扫掠遇敌：出发不可见的敌人，途中遮挡解除首次可打即子步截停。

场景来自生产发布地图探针（z=5800 中央桥路）：
- 红方 R-G01 从 (1400,5800) 沿真实道路去 P-05（中央桥面点）；
- 蓝方 B-G01 位于 (3358.2,6111.8)，距路线仅约 360m（已在 600m 射程内），
  但因三维地形遮挡，在红方接近到 S(3178,5800) 之前一直 can_observe=False；
  到 S 附近遮挡解除，首次可见即可打。
- 蓝方 B-G02 远在 (10200,2000) 留守，保证蓝方不被全灭、终局不提前触发。

分钟内规则 encounter-minute-1.0 要求：移动途中对该敌人首次满足可开火（射程+弹道）
的精确子步位置停下并触发打击，而不是按“步初可见集”漏过它。判别要点：
- 分钟扫掠路径会产生 encounter_halt 事件（旧 encounter_target 路径只记 step_halts、不发事件）；
- 截停步的步初，B-G01 尚不可见（途中首次可见）；
- 截停位置可开火、距敌不超过 600m、且本步确有移动（子步截停，非整步不移动）；
- 静止开火伤害 16，击毁后红方继续原占点任务。
"""

import json
import unittest
from copy import deepcopy
from pathlib import Path

from backend import fivepoint_engine as engine
from backend import fivepoint_map_release
from backend.fivepoint_runtime_cache import cached_geometry
from backend.fivepoint_service import point_plan_tasks
from backend.fivepoint_parameters import ENCOUNTER_RULE_MINUTE, VERSION, number
from backend.spatial import business, meters

# 仅用于通过 load() 部署区校验的合法部署位（与遇敌场景位置无关）。
LOAD_RED = {"R-G01": (1400.0, 5800.0), "R-G02": (1200.0, 5800.0)}
LOAD_BLUE = {"B-G01": (10400.0, 5800.0), "B-G02": (10200.0, 2000.0)}
RED_CAMPS = [(1100.0, 5300.0), (1100.0, 5700.0), (1100.0, 6100.0)]
BLUE_CAMPS = [(10100.0, 1950.0), (10100.0, 2250.0), (10100.0, 2650.0)]

SCENE_RED = {"R-G01": (1400.0, 5800.0), "R-G02": (1200.0, 5800.0)}
SCENE_BLUE = {"B-G01": (3358.2, 6111.8), "B-G02": (10200.0, 2000.0)}
ENEMY = "B-G01"
MOVER = "R-G01"


def unit_of(core, identity):
    return next(unit for unit in core["units"] if unit["unit_id"] == identity)


def xy(unit):
    return [float(number(v)) for v in unit["position"]["xy"]]


def dist(a, b):
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


class MinuteEncounterRealMapTests(unittest.TestCase):
    """真实地图新版规则短场景：跨过“首次发现→停车→恢复”这一事件即判定，不等整局。"""

    def test_occluded_enemy_triggers_substep_halt_then_resume(self):
        report = json.loads(Path(fivepoint_map_release.REPORT_FILE).read_text(encoding="utf-8"))
        camps = [dict(camp_id=f"{side}-{kind}", side=side, unit_type=kind, position=business(xy))
                 for side, positions in (("red", RED_CAMPS), ("blue", BLUE_CAMPS))
                 for kind, xy in zip(("recon", "ground", "support"), positions)]
        load_units = [dict(unit_id=uid, side=side, unit_type="ground", position=business(xy))
                      for side, tanks in (("red", LOAD_RED), ("blue", LOAD_BLUE)) for uid, xy in tanks.items()]
        state = dict(manifest=dict(requested_rule_version=VERSION,
                                   map_source_sha256=report["sources"]["definition"]),
                     lifecycle=dict(phase="preparing", ready=dict(red=True, blue=True)),
                     camps=camps, units=load_units)
        binding, geometry = fivepoint_map_release.load(state)
        self.assertTrue(binding["map_hash"])
        geometry = cached_geometry(geometry)

        def roster(tanks):
            return [dict(unit_id=uid, unit_type="ground",
                         position=dict(xy=list(meters(business(xy))), layer=binding["deployment_layer"]))
                    for uid, xy in tanks.items()]

        engine_camps = [dict(camp_id=camp["camp_id"], side=camp["side"], unit_type=camp["unit_type"],
                             position=dict(xy=list(meters(camp["position"])), layer=binding["deployment_layer"]))
                        for camp in camps]
        core = engine.initialize({"red": roster(SCENE_RED), "blue": roster(SCENE_BLUE)},
                                 binding["points"], engine_camps, binding["map_hash"], geometry,
                                 binding["capacity_per_side"])
        core["frozen"]["camp_service_anchors"] = deepcopy(getattr(geometry, "service_anchors", []))
        core["frozen"]["encounter_rule"] = ENCOUNTER_RULE_MINUTE
        core["frozen_hash"] = engine.digest(core["frozen"])
        self.assertEqual(core["frozen"]["encounter_rule"], ENCOUNTER_RULE_MINUTE)

        enemy_xy = xy(unit_of(core, ENEMY))
        issued = False
        halt = None
        killed_step = None
        kill_pos = None
        resume_seen = False
        for _ in range(160):
            if core["phase"] == "finished":
                break
            if core["phase"] == "planning":
                if not issued:
                    core = engine.submit_plan(core, "red", {}, core["step"], tasks=point_plan_tasks(core, "red", [
                        dict(unit_id=MOVER, text="去 P-05 占点")]))
                    issued = True
                else:
                    core = engine.submit_plan(core, "red", {}, core["step"], decision="reject")
                core = engine.submit_plan(core, "blue", {}, core["step"], decision="reject")
            before_visible = set(core["visible"]["red"])
            before_pos = xy(unit_of(core, MOVER))
            core = engine.advance(core, geometry, core["step"], f"minute-real-{core['step']}")
            if halt is None:
                for event in core["events"]:
                    if event["kind"] == "encounter_halt" and event["unit_id"] == MOVER:
                        halt = dict(step=core["step"], event=event, before_visible=before_visible,
                                    before_pos=before_pos, halt_pos=xy(unit_of(core, MOVER)),
                                    shots=list(core.get("step_shots", [])))
                        break
            if ENEMY in core["kills"]["red"] and killed_step is None:
                killed_step = core["step"]
                kill_pos = xy(unit_of(core, MOVER))
            if killed_step is not None and core["step"] > killed_step and dist(xy(unit_of(core, MOVER)), kill_pos) > 1:
                resume_seen = True
                break

        self.assertTrue(issued, "红方只下达一次去 P-05 占点")
        self.assertIsNotNone(halt, "分钟扫掠路径必须对途中首次可打的遮挡敌人产生 encounter_halt 事件")
        self.assertEqual(halt["event"]["target_id"], ENEMY)
        # 途中首次可见：截停步的步初敌人尚不可见。
        self.assertNotIn(ENEMY, halt["before_visible"], "截停步步初敌人应仍不可见（途中首次可见）")
        # 子步截停：本步确有移动，且停在距敌不超过 600m 的可开火位置。
        self.assertNotEqual(halt["halt_pos"], halt["before_pos"], "子步截停应本步有移动，而非整步不移动")
        self.assertLessEqual(dist(halt["halt_pos"], enemy_xy), 600.0 + 1e-6)
        # 子步秒数落在本步 5 秒窗口内部（非整步边界）。
        offset = halt["event"]["second"] - (halt["step"] - 1) * 5
        self.assertGreater(offset, 0.001)
        self.assertLess(offset, 4.999)
        # 截停当步静止开火 16 点。
        self.assertTrue(any(s["source_id"] == MOVER and s["target_id"] == ENEMY and number(s["amount"]) == 16
                            for s in halt["shots"]), "截停当步应以静止 16 点开火")
        self.assertIsNotNone(killed_step, "红方应击毁该遮挡敌人")
        self.assertTrue(resume_seen, "击毁后红方应继续向 P-05 移动")


if __name__ == "__main__":
    unittest.main()
