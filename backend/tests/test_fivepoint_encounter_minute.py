"""分钟内扫掠遇敌规则验收：移动单位本步内首次进入射程即截停、触发打击并记录子步秒。

测试使用显式平面几何，只验收时序与账本；真实地图上的闭环由
test_fivepoint_encounter_real_map.py 的 encounter-1.0 路径覆盖，分钟内规则
（encounter-minute-1.0）由本文件在平面几何上核对精确截停位置。
"""

from fractions import Fraction
import unittest

from backend import fivepoint_engine as engine
from backend.fivepoint_parameters import ENCOUNTER_RULE_MINUTE, number
from backend.tests.test_fivepoint_engine import FixtureGeometry, location


def unit_of(state, identity):
    return next(unit for unit in state["units"] if unit["unit_id"] == identity)


def minute_state(red_xy=(0.0, 500.0), blue_xy=(750.0, 500.0),
                 red_kinds=("ground",), blue_kinds=("ground",)):
    """双方编制显式提供；全部单位放在 y=500 线上，避开 x 轴上的五个点。"""
    rosters = {
        "red": [dict(unit_id=f"red-{index}", unit_type=kind, position=location(red_xy[0] + index * 20, red_xy[1]))
                for index, kind in enumerate(red_kinds)],
        "blue": [dict(unit_id=f"blue-{index}", unit_type=kind, position=location(blue_xy[0] + index * 20, blue_xy[1]))
                 for index, kind in enumerate(blue_kinds)],
    }
    camps = [dict(camp_id=f"{side}-{kind}", side=side, unit_type=kind, position=location(-1000 if side == "red" else 3000))
             for side in ("red", "blue") for kind in ("ground", "support", "recon")]
    points = [dict(point_id=f"point-{index}", xy=[index * 2000, 0], layer="ground") for index in range(5)]
    state = engine.initialize(rosters, points, camps, "fixture-only", FixtureGeometry(), 60)
    state["frozen"]["encounter_rule"] = ENCOUNTER_RULE_MINUTE
    state["frozen_hash"] = engine.digest(state["frozen"])
    return state


def tick_once(state, red=None, blue=None):
    """处理规划边界后提交一个完整步。"""
    if state["phase"] == "planning":
        state = engine.submit_plan(state, "red", red or {}, state["step"])
        state = engine.submit_plan(state, "blue", blue or {}, state["step"])
    return engine.advance(state, FixtureGeometry(), state["step"], f"minute-{state['step']}")


class MinuteEncounterTests(unittest.TestCase):
    """分钟内扫掠遇敌：进入射程的精确时刻截停，触发打击，战后继续原任务。"""

    def test_halts_at_exact_range_and_fires(self):
        state = minute_state(red_xy=(25, 500))
        red_order = {"red-0": dict(action="move", destination=location(2000, 500))}
        tracked = []
        for _ in range(3):
            before = dict(position=unit_of(state, "red-0")["position"]["xy"],
                          energy=unit_of(state, "red-0")["energy"])
            state = tick_once(state, red=red_order)
            tracked.append((before, state))
        for index in range(2):
            self.assertEqual(tracked[index][1]["step_halts"], [], f"第{index + 1}步尚未进入射程，不应停下")
            self.assertEqual(tracked[index][1]["step_shots"], [])
        before, state = tracked[2]
        self.assertEqual(state["step_halts"], ["red-0"])
        # 蓝方坦克在 x=750，射程 600；红方沿 x 轴前进，应在 x=150 处首次进入射程即停。
        self.assertEqual(number(unit_of(state, "red-0")["position"]["xy"][0]), 150)
        self.assertEqual(number(unit_of(state, "red-0")["position"]["xy"][1]), 500)
        # 末步只走25米，能耗低于一个完整步。
        delta = number(before["energy"]) - number(unit_of(state, "red-0")["energy"])
        self.assertGreater(delta, 0)
        self.assertLess(delta, Fraction(2, 5))
        shots = state["step_shots"]
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]["source_id"], "red-0")
        self.assertEqual(shots[0]["target_id"], "blue-0")
        self.assertEqual(number(shots[0]["amount"]), 16)
        self.assertEqual(number(unit_of(state, "blue-0")["hp"]), 84)
        halts = [event for event in state["events"] if event["kind"] == "encounter_halt"]
        self.assertEqual(len(halts), 1)
        self.assertEqual(halts[0]["unit_id"], "red-0")
        self.assertEqual(halts[0]["target_id"], "blue-0")
        self.assertAlmostEqual(halts[0]["second"], 12.5, places=6)

    def test_resumes_original_move_task_after_combat(self):
        state = minute_state(blue_kinds=("ground", "ground"))
        unit_of(state, "blue-1")["position"] = location(3000, 500)
        tasks = [dict(task_id="go", unit_id="red-0", order=dict(action="move", destination=location(2000, 500)),
                      depends_on=[])]
        issued, saw_halt = 0, False
        for _ in range(120):
            if state["phase"] == "finished":
                break
            if state["phase"] == "planning":
                if issued == 0:
                    state = engine.submit_plan(state, "red", {}, state["step"], tasks=tasks)
                    issued += 1
                else:
                    state = engine.submit_plan(state, "red", {}, state["step"], decision="reject")
                state = engine.submit_plan(state, "blue", {}, state["step"])
            state = engine.advance(state, FixtureGeometry(), state["step"], f"resume-minute-{state['step']}")
            if state["step_halts"] == ["red-0"]:
                saw_halt = True
            if {task["task_id"]: task for task in state["tasks"]["red"]}["go"]["status"] == "completed":
                break
        final = {task["task_id"]: task for task in state["tasks"]["red"]}
        self.assertEqual(issued, 1)
        self.assertTrue(saw_halt)
        self.assertEqual(final["go"]["status"], "completed")
        self.assertEqual(unit_of(state, "red-0")["position"]["xy"], ["2000", "500"])
        self.assertEqual(state["kills"]["red"], ["blue-0"])

    def test_legacy_rule_keeps_step_quantized_halt(self):
        state = minute_state()
        state["frozen"]["encounter_rule"] = "encounter-1.0"
        state["frozen_hash"] = engine.digest(state["frozen"])
        red_order = {"red-0": dict(action="move", destination=location(2000, 500))}
        for _ in range(5):
            state = tick_once(state, red=red_order)
        before = dict(position=unit_of(state, "red-0")["position"]["xy"],
                      energy=unit_of(state, "red-0")["energy"])
        state = tick_once(state, red=red_order)
        self.assertEqual(state["step_halts"], ["red-0"])
        self.assertEqual(unit_of(state, "red-0")["position"]["xy"], before["position"])
        self.assertEqual(unit_of(state, "red-0")["energy"], before["energy"])
        self.assertEqual(len(state["step_shots"]), 1)
        self.assertEqual(number(state["step_shots"][0]["amount"]), 16)


if __name__ == "__main__":
    unittest.main()
