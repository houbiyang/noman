"""生产手动执行器与真实地图新局工厂验收。

验收内容：
- 新局工厂在真实发布地图上冻结部署证据（兵营/服务锚点/据点/单位毫米坐标）；
- 执行器接受冻结对局并投影兵营；位置与业务坐标精确互逆；
- 真实地图射线：坦克 500 米弹道、50 米服务通路、900 米内互视；
- 真实地图上完整结算一轮 60 秒：蓝方坦克沿道路西进，能量按账本扣减。

地图发布复用 fivepoint_map_release 的进程内缓存；首个用例首次加载会触发
完整发布验收（约 100 秒），属预期行为。
"""

from copy import deepcopy
from fractions import Fraction
import unittest

from backend import battle_kernel as k, manual_battle, manual_game
from backend.battle_execution import Executor
from backend.battle_map_adapter import ProductionGeometry
from backend.demo_domain import initial_state, map_manifest


def unit_of(state, identity):
    return next(unit for unit in state["units"] if unit["unit_id"] == identity)


class ProductionAdapterTests(unittest.TestCase):
    """真实发布地图上的工厂与执行器闭环；共享一次发布加载。"""

    @classmethod
    def setUpClass(cls):
        cls.base = initial_state("manual-scenario-production", "manual-rule-production", "patrol")
        cls.base["manifest"]["map_source_sha256"] = map_manifest()["source_file_sha256"]
        cls.base = manual_game.initialize(cls.base)

    def test_position_and_display_roundtrip(self):
        geometry = ProductionGeometry()
        mm = geometry.position(dict(x="14", y="38.66666"))
        self.assertEqual(mm, dict(x_mm=1_400_000, z_mm=5_799_999, height_mm=0))
        display = geometry.display_position(dict(x_mm=140_000_000, z_mm=5_800_000, height_mm=0))
        self.assertEqual(display["x"], "1400.000000000")
        self.assertEqual(display["y"], "38.666666667")

    def test_factory_freezes_real_map(self):
        state = deepcopy(self.base)
        k.validate(state)
        manual_battle.validate(state)
        self.assertEqual(state["lifecycle"]["phase"], "paused")
        self.assertEqual(state["manifest"]["battle_mode"], "manual")
        self.assertEqual(state["manifest"]["battle_engagement"], manual_game.engagement_flag())
        self.assertTrue(state["manifest"]["battle_scenario_sha256"] and state["manifest"]["battle_rule_sha256"])
        frozen = state["battle_geometry"]
        self.assertTrue(frozen["map_hash"])
        self.assertEqual(len(frozen["camps"]), 6)
        self.assertTrue(frozen["camp_service_anchors"])
        self.assertEqual(len(frozen["points"]), 5)
        self.assertEqual(len(state["battle_points"]), 5)
        for unit in state["units"]:
            self.assertIn("position", unit)
            self.assertIn("position_mm", unit)
            self.assertIn("air_state", unit)
        for point in state["battle_points"]:
            self.assertEqual(point["owner"], "neutral")

    def test_executor_supports_frozen_game_and_projects_camps(self):
        engine = Executor(ProductionGeometry())
        self.assertTrue(engine.supports(deepcopy(self.base)))
        camps = engine.geometry.camps(deepcopy(self.base))
        self.assertEqual(len(camps), 6)
        by_id = {camp["camp_id"]: camp for camp in camps}
        red_ground = by_id["R-CAMP-infantry"]["position_mm"]
        self.assertEqual((red_ground["x_mm"], red_ground["z_mm"]), (1_100_000, 5_700_000))
        blue_ground = by_id["B-CAMP-infantry"]["position_mm"]
        self.assertEqual((blue_ground["x_mm"], blue_ground["z_mm"]), (10_100_000, 2_250_000))
        for camp in camps:
            self.assertEqual(camp["position_mm"].keys(), dict(x_mm=0, z_mm=0, height_mm=0).keys())
            self.assertIsInstance(camp["position_mm"]["height_mm"], int)

    def test_executor_rejects_unfrozen_or_mismatched_maps(self):
        engine = Executor(ProductionGeometry())
        missing = deepcopy(self.base)
        missing.pop("battle_geometry")
        self.assertFalse(engine.supports(missing))
        mismatched = deepcopy(self.base)
        mismatched["manifest"]["map_source_sha256"] = "0" * 64
        self.assertFalse(engine.supports(mismatched))

    def test_real_map_rays_fire_service_and_observation(self):
        engine = Executor(ProductionGeometry())
        self.assertTrue(engine.supports(deepcopy(self.base)))
        geometry = engine.geometry
        state = deepcopy(self.base)
        tank = unit_of(state, "R-G01")
        enemy = unit_of(state, "B-G01")
        service = unit_of(state, "R-S01")
        # 同一条 z=5800 道路：B-G01 放到 500 米外，R-S01 放到 50 米外。
        enemy["position_mm"] = dict(x_mm=1_900_000, z_mm=5_800_000, height_mm=0)
        service["position_mm"] = dict(x_mm=1_450_000, z_mm=5_800_000, height_mm=0)
        self.assertTrue(geometry.fire_clear(deepcopy(tank), deepcopy(enemy)))
        self.assertTrue(geometry.fire_clear(deepcopy(enemy), deepcopy(tank)))
        self.assertTrue(geometry.service_clear(deepcopy(service), deepcopy(tank)))
        visible = geometry.observe(deepcopy(state), start_positive=frozenset(), stable_observers=frozenset())
        self.assertIn("B-G01", visible["red"])
        self.assertIn("R-G01", visible["blue"])
        # 超出 600 米射程必须拒绝开火。
        far = deepcopy(enemy)
        far["position_mm"] = dict(x_mm=2_600_000, z_mm=5_800_000, height_mm=0)
        self.assertFalse(geometry.fire_clear(deepcopy(tank), far))

    def test_single_round_blue_advance_on_real_map(self):
        state = deepcopy(self.base)
        round_number = state["manual_battle"]["round_number"]
        before = dict(unit_of(state, "B-G01")["position_mm"])
        intent = dict(unit_id="B-G01", life_id="B-G01-life",
                      movement=dict(action="move", position=dict(x="100", y="38.666666667"), waypoints=[]))
        state = manual_battle.draft(state, "blue", dict(round_number=round_number, intents=[intent]))
        state = manual_battle.submit(state, "blue", dict(round_number=round_number))
        state = manual_battle.submit(state, "red", dict(round_number=round_number))
        after, record = manual_battle.settle(state, "host", dict(round_number=round_number),
                                             Executor(ProductionGeometry()))
        self.assertEqual(len(record["frames"]), 12)
        self.assertEqual(after["battle_ledger"]["elapsed_seconds"], 60)
        self.assertEqual(after["manual_battle"]["round_number"], round_number + 1)
        self.assertEqual(after["manual_battle"]["stage"], "planning")
        self.assertEqual(after["lifecycle"]["phase"], "paused")
        moved = dict(unit_of(after, "B-G01")["position_mm"])
        self.assertLess(moved["x_mm"], before["x_mm"], "蓝方坦克应沿道路向西移动")
        displacement = ((before["x_mm"] - moved["x_mm"]) ** 2 + (before["z_mm"] - moved["z_mm"]) ** 2) ** .5
        self.assertGreater(displacement, 350_000)
        self.assertLessEqual(displacement, 400_500)
        energy = k.number(unit_of(after, "B-G01")["energy"])
        self.assertLess(energy, 100)
        self.assertGreater(energy, 80)
        self.assertIsNone(after["battle_result"])


if __name__ == "__main__":
    unittest.main()
