"""验证正式通行网格修复，不以忽略桥头或删除建筑达到验收。"""

from copy import deepcopy
import json
import unittest

from backend.fivepoint_navigation_repair import build
from backend.fivepoint_map_release import source_annotations
from backend.fivepoint_map_runtime import PublishedMapGeometry, footprint
from backend.fivepoint_parameters import RuleViolation


class NavigationRepairTests(unittest.TestCase):
    """使用明确抬升的道路和两条交叉路，验证共享真实支撑面的修复。"""

    def setUp(self):
        """构造50米细分原地形以及完全独立的绘制道路数据。"""
        vertices, triangles = [], []
        for row in range(20):
            for column in range(20):
                offset = len(vertices) // 3
                for horizontal, depth in ((column * 50, row * 50), ((column + 1) * 50, row * 50),
                                          ((column + 1) * 50, (row + 1) * 50), (column * 50, (row + 1) * 50)):
                    vertices.extend((horizontal, 20, depth))
                triangles.extend((offset, offset + 1, offset + 2, offset, offset + 2, offset + 3))
        self.definition = dict(mapId='repair-fixture-only', contentHash='repair-fixture-only', width=1000, length=1000,
            heightColumns=21, heightRows=21,
            nodes=[dict(id='west', x=100, z=500), dict(id='bridge-west', x=400, z=500), dict(id='bridge-east', x=600, z=500),
                   dict(id='east', x=900, z=500), dict(id='north', x=200, z=900), dict(id='south', x=200, z=100)],
            roads=[dict(id='west-road', startId='west', endId='bridge-west', isBridge=False, width=32, surfaceHeight=0),
                   dict(id='bridge', startId='bridge-west', endId='bridge-east', isBridge=True, width=32, surfaceHeight=22),
                   dict(id='east-road', startId='bridge-east', endId='east', isBridge=False, width=32, surfaceHeight=0),
                   dict(id='crossing', startId='south', endId='north', isBridge=False, width=24, surfaceHeight=0)])
        self.geometry = dict(mapId=self.definition['mapId'], contentHash=self.definition['contentHash'], parts=[
            dict(name='ground', layer='terrain', material='GroundLow', vertices=vertices, triangles=triangles),
            dict(name='raised-road', layer='routes', material='Asphalt',
                 vertices=[100, 20.32, 484, 400, 20.32, 484, 400, 20.32, 516, 100, 20.32, 516], triangles=[0, 1, 2, 0, 2, 3])])

    def repair(self):
        """不写磁盘，生成规则修复几何并保留原显示资产对照。"""
        return build(json.dumps(self.definition).encode(), json.dumps(self.geometry).encode(), b'{}')

    def runtime(self, navigation):
        """使用实际正式适配器检查修复结果，测试专用范围显式授权。"""
        geometry = deepcopy(self.geometry)
        geometry['parts'].extend(navigation['parts'])
        annotations, solids = source_annotations(geometry['parts'])
        semantics = dict(support_layers=annotations, solid_parts=solids, forest_regions=[],
            bridge_layers=[dict(id='bridge', polygon=[(400, 484), (600, 484), (600, 516), (400, 516)])],
            route_nodes=[], route_edges=[], deployment_regions=[],
            corridors=[dict(polygon=[(0, 0), (1000, 0), (1000, 1000), (0, 1000)])], docking_surfaces=[])
        return PublishedMapGeometry(self.definition, geometry, semantics, 'repair-fixture-only')

    def test_road_cap_and_intersection_have_continuous_full_footprint(self):
        runtime = self.runtime(self.repair())
        self.assertIsNotNone(runtime.trace((90, 500), (290, 500), 'support', 'red'))
        self.assertIsNotNone(runtime.trace((200, 450), (200, 550), 'support', 'red'))
        self.assertTrue(runtime.covered(footprint((200, 500), (200, 500), 4), 'support'))

    def test_bridge_and_both_approaches_preserve_deck_elevation(self):
        navigation = self.repair()
        runtime = self.runtime(navigation)
        for horizontal in (400, 450, 500, 550, 600):
            self.assertAlmostEqual(runtime.surface((horizontal, 500))['height'], 22)
        diagnostics = {}
        self.assertIsNotNone(runtime.trace((250, 500), (750, 500), 'support', 'red', diagnostics=diagnostics), diagnostics)

    def test_display_assets_and_locations_are_unchanged(self):
        original = deepcopy((self.definition, self.geometry))
        navigation = self.repair()
        self.assertEqual((self.definition, self.geometry), original)
        self.assertTrue(all(navigation['preserved'].values()))
        self.assertEqual(navigation['bridge_profiles'][0]['deck_height_m'], 22)

    def test_local_grading_and_sloped_crossing_share_continuous_height(self):
        access = dict(mapId=self.definition['mapId'], connections=[],
                      grading=[dict(x=150, z=600, offset=1)],
                      crossings=[dict(id='new-bridge', roadId='crossing', width=12,
                                      start=dict(x=200, z=700), end=dict(x=200, z=800),
                                      height=20, endHeight=24)])
        navigation = build(json.dumps(self.definition).encode(), json.dumps(self.geometry).encode(), b'{}',
                           road_access_raw=json.dumps(access).encode())
        runtime = self.runtime(navigation)
        self.assertAlmostEqual(runtime.surface((150, 600))['height'], 21)
        self.assertAlmostEqual(runtime.surface((200, 750))['height'], 22)
        self.assertAlmostEqual(runtime.surface((200, 800))['height'], 24)
        self.assertIsNotNone(runtime.trace((200, 690), (200, 810), 'support', 'red'))

    def test_overlay_cannot_forge_its_common_support_plane(self):
        navigation = self.repair()
        overlay = next(part for part in navigation['parts'] if part.get('support_triangles'))
        overlay['vertices'][1] += .01
        with self.assertRaises(RuleViolation) as error:
            self.runtime(navigation)
        self.assertEqual(error.exception.code, 'FIVEPOINT_SUPPORT_INVALID')


if __name__ == '__main__':
    unittest.main()
