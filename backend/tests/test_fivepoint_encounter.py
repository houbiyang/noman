"""五点局“移动中相遇”规则验收：先停后打，交战结束继续原任务。

测试使用显式平面几何，只验收时序与账本；真实地图上的闭环见
test_fivepoint_encounter_real_map.py。
"""

import unittest

from backend import fivepoint_engine as engine
from backend.fivepoint_parameters import ENCOUNTER_RULE, number
from backend.tests.test_fivepoint_engine import FixtureGeometry, location


def unit_of(state, identity):
    return next(unit for unit in state["units"] if unit["unit_id"] == identity)


def encounter_state(red_xy=(0.0, 500.0), blue_xy=(750.0, 500.0), red_kinds=("ground",), blue_kinds=("ground",)):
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
    return engine.initialize(rosters, points, camps, "fixture-only", FixtureGeometry(), 60)


def tick_once(state, red=None, blue=None):
    """处理规划边界后提交一个完整步。"""
    if state["phase"] == "planning":
        state = engine.submit_plan(state, "red", red or {}, state["step"])
        state = engine.submit_plan(state, "blue", blue or {}, state["step"])
    return engine.advance(state, FixtureGeometry(), state["step"], f"encounter-{state['step']}")


class EncounterHaltTests(unittest.TestCase):
    """移动中相遇：进入射程先停下，再按冷却与弹药开火。"""

    def test_encounter_rule_frozen_with_new_games(self):
        state = encounter_state()
        self.assertEqual(state["frozen"]["encounter_rule"], ENCOUNTER_RULE)
        self.assertEqual(engine.digest(state["frozen"]), state["frozen_hash"])

    def test_mover_halts_at_range_then_fires_without_spending_move_energy(self):
        state = encounter_state(blue_xy=(825, 500))
        red_order = {"red-0": dict(action="move", destination=location(2000, 500))}
        tracked = []
        for _ in range(8):
            before = dict(position=unit_of(state, "red-0")["position"]["xy"],
                          energy=unit_of(state, "red-0")["energy"])
            state = tick_once(state, red=red_order)
            tracked.append((before, state))
        # 前五步距敌超过600米射程，正常移动且不开火
        for index in range(5):
            _, snap = tracked[index]
            self.assertEqual(snap["step_halts"], [])
            self.assertEqual(snap["step_shots"], [])
        self.assertNotEqual(tracked[0][0]["position"], unit_of(tracked[4][1], "red-0")["position"]["xy"])
        # 第六步进入射程：停下、不耗移动能源、立即开火
        before, state = tracked[5]
        self.assertEqual(state["step_halts"], ["red-0"])
        self.assertEqual(unit_of(state, "red-0")["position"]["xy"], before["position"])
        self.assertEqual(unit_of(state, "red-0")["energy"], before["energy"])
        shots = state["step_shots"]
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]["source_id"], "red-0")
        self.assertEqual(shots[0]["target_id"], "blue-0")
        self.assertEqual(number(shots[0]["amount"]), 16)
        self.assertEqual(shots[0]["ammo_after"], 59)
        self.assertEqual(unit_of(state, "blue-0")["hp"], "84")
        self.assertEqual(unit_of(state, "red-0")["next_fire"], state["step"] * 5 + 10)
        # 冷却步保持停住且不开火，冷却结束继续开火
        before_cool = dict(position=unit_of(state, "red-0")["position"]["xy"])
        cool, state = tracked[6], tick_once(state, red=red_order)
        state = tick_once(state, red=red_order)
        self.assertEqual(cool[1]["step_halts"], ["red-0"])
        self.assertEqual(cool[1]["step_shots"], [])
        self.assertEqual(state["step_halts"], ["red-0"])
        self.assertEqual(unit_of(state, "red-0")["position"]["xy"], before_cool["position"])
        self.assertEqual(len(state["step_shots"]), 1)
        self.assertEqual(unit_of(state, "blue-0")["hp"], "68")

    def test_old_games_without_encounter_key_keep_moving(self):
        state = encounter_state()
        state["frozen"].pop("encounter_rule")
        state["frozen_hash"] = engine.digest(state["frozen"])
        red_order = {"red-0": dict(action="move", destination=location(2000, 500))}
        previous = None
        for _ in range(12):
            previous = unit_of(state, "red-0")["position"]["xy"]
            state = tick_once(state, red=red_order)
            self.assertEqual(state["step_halts"], [])
            self.assertEqual(state["step_shots"], [])
            self.assertNotEqual(unit_of(state, "red-0")["position"]["xy"], previous)

    def test_empty_ammo_never_halts(self):
        state = encounter_state()
        state["ledger"]["red"]["lost"]["ammo"] = "60"
        unit_of(state, "red-0")["ammo"] = 0
        red_order = {"red-0": dict(action="move", destination=location(2000, 500))}
        for _ in range(12):
            state = tick_once(state, red=red_order)
            self.assertEqual(state["step_halts"], [])
        self.assertEqual(unit_of(state, "red-0")["position"]["xy"][0], "600")

    def test_support_and_recon_never_halt(self):
        state = encounter_state(red_kinds=("support", "recon"), blue_xy=(750.0, 500.0))
        red_order = {identity: dict(action="move", destination=location(2000, 500))
                     for identity in ("red-0", "red-1")}
        for _ in range(12):
            state = tick_once(state, red=red_order)
            self.assertEqual(state["step_halts"], [])
            self.assertEqual(state["step_shots"], [])

    def test_both_sides_halt_and_mutually_destroy(self):
        state = encounter_state(red_xy=(0.0, 500.0), blue_xy=(1200.0, 500.0))
        red_order = {"red-0": dict(action="move", destination=location(2000, 500))}
        blue_order = {"blue-0": dict(action="move", destination=location(-2000, 500))}
        for _ in range(40):
            if state["phase"] == "finished":
                break
            state = tick_once(state, red=red_order, blue=blue_order)
        self.assertEqual(state["phase"], "finished")
        self.assertEqual(unit_of(state, "red-0")["retired"], "destroyed")
        self.assertEqual(unit_of(state, "blue-0")["retired"], "destroyed")
        self.assertIn("blue-0", state["kills"]["red"])
        self.assertIn("red-0", state["kills"]["blue"])
        self.assertTrue(state["step_shots"])
        sources = {shot["source_id"] for shot in state["step_shots"]}
        self.assertLessEqual({"red-0", "blue-0"}, sources)

    def test_mover_resumes_original_move_task_after_combat(self):
        state = encounter_state(blue_kinds=("ground", "ground"))
        unit_of(state, "blue-1")["position"] = location(3000, 500)
        tasks = [dict(task_id="go", unit_id="red-0", order=dict(action="move", destination=location(2000, 500)),
                      depends_on=[])]
        issued = 0
        halted_steps, saw_retired = 0, False
        for _ in range(90):
            if state["phase"] == "finished":
                break
            if state["phase"] == "planning":
                if issued == 0:
                    state = engine.submit_plan(state, "red", {}, state["step"], tasks=tasks)
                    issued += 1
                else:
                    state = engine.submit_plan(state, "red", {}, state["step"], decision="reject")
                state = engine.submit_plan(state, "blue", {}, state["step"])
            previous = unit_of(state, "red-0")["position"]["xy"]
            state = engine.advance(state, FixtureGeometry(), state["step"], f"resume-{state['step']}")
            own_tasks = {task["task_id"]: task for task in state["tasks"]["red"]}
            if state["step_halts"] == ["red-0"]:
                halted_steps += 1
                self.assertEqual(unit_of(state, "red-0")["position"]["xy"], previous)
                self.assertEqual(own_tasks["go"]["status"], "running")
            if unit_of(state, "blue-0")["retired"] == "destroyed" and not saw_retired:
                saw_retired = True
                self.assertIn("blue-0", state["kills"]["red"])
            if own_tasks["go"]["status"] == "completed":
                break
        final = {task["task_id"]: task for task in state["tasks"]["red"]}
        self.assertEqual(issued, 1)
        self.assertGreater(halted_steps, 5)
        self.assertTrue(saw_retired)
        self.assertEqual(final["go"]["status"], "completed")
        self.assertEqual(unit_of(state, "red-0")["position"]["xy"], ["2000", "500"])
        self.assertEqual(state["kills"]["red"], ["blue-0"])


if __name__ == "__main__":
    unittest.main()
