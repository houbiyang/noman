"""隔离验证发布、实际三角面适配与冻结，不把合成场景称为青岚实机验收。"""

from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import fivepoint_engine, fivepoint_service
from backend.fivepoint_map_release import (SCHEMA, SOURCE_FILES, REPORT_FILE, VERSION, TERRAIN_VERSION,
    digest, write_json, publish, status, load, validate_semantics, _VERIFIED)
from backend.fivepoint_map_runtime import PublishedMapGeometry, rectangle, footprint, subtract, area, ray_triangle
from backend.runtime import ServiceError
from backend.fivepoint_parameters import number
from backend.spatial import business


def fixture():
    """提供明确授权的对称平面，所有语义均显式声明且只写临时目录。"""
    definition = dict(mapId='release-test-only', contentHash='release-test-only', width=6000, length=4000,
                      nodes=[], roads=[])
    geometry = dict(mapId=definition['mapId'], contentHash=definition['contentHash'], parts=[
        dict(name='flat', layer='terrain', material='GroundLow', vertices=[0, 0, 0, 6000, 0, 0, 6000, 0, 4000, 0, 0, 4000],
             triangles=[0, 1, 2, 0, 2, 3])])
    coordinates = [(2000, 3000), (2000, 1000), (4000, 3000), (4000, 1000), (3000, 2000)]
    layout = dict(schemaVersion=1, coordinateUnit='meter', baseMapId=definition['mapId'],
                  baseMapContentHash=definition['contentHash'], points=[
        dict(id=f'P-{index:02}', name=f'测试点{index}', x=point[0], z=point[1], radius=250,
             initialOwner='neutral', kind='capture', support='ground', areaPolicy='circle')
        for index, point in enumerate(coordinates, 1)])
    deployment = [dict(side=side, polygon=rectangle((500 if side == 'red' else 5500, 2000), 400, 600)) for side in ('red', 'blue')]
    nodes = [dict(id=side, xy=[500 if side == 'red' else 5500, 2000]) for side in ('red', 'blue')]
    nodes += [dict(id='capture:' + point['id'], xy=[point['x'], point['z']]) for point in layout['points']]
    semantics = dict(schema_version=SCHEMA, rule_version=VERSION, terrain_version=TERRAIN_VERSION,
        map_id=definition['mapId'], support_layers=[dict(part_id='flat', terrain='open', priority=0)],
        solid_parts=[], forest_regions=[], bridge_layers=[], point_surfaces=[dict(point_id=point['id'],
        name=point['name'], xy=[point['x'], point['z']], radius_m=250, layer='ground') for point in layout['points']],
        deployment_regions=deployment, corridors=[dict(id='test-authorized-region', polygon=rectangle((3000, 2000), 3000, 2000))],
        route_nodes=nodes, route_edges=[dict(id=side + point['id'], start=side, end='capture:' + point['id'])
                                     for side in ('red', 'blue') for point in layout['points']],
        camp_service_regions=deepcopy(deployment), docking_surfaces=deepcopy(deployment),
        service_policy='region_intersect_legal_continuous_ground', docking_policy='region_intersect_legal_ground',
        fairness=dict(relative_tolerance=.05, absolute_seconds=5), capacity_per_side=30)
    return definition, geometry, layout, semantics


class MapReleaseTests(unittest.TestCase):
    """正式入口的成功与拒绝均执行实际适配器，不替换为FixtureGeometry。"""

    def setUp(self):
        """建立每例独立文件和来源摘要，不读取或改动当前用户对局。"""
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.addCleanup(lambda: _VERIFIED.pop(str(self.root.resolve()), None))
        self.definition, self.geometry, self.layout, self.semantics = fixture()
        for identity, value in (('definition', self.definition), ('geometry', self.geometry), ('points', self.layout)):
            write_json(self.root / SOURCE_FILES[identity], value)
        self.semantics.update(source_sha256=self.hash('definition'), geometry_sha256=self.hash('geometry'), points_sha256=self.hash('points'))
        self.save_semantics()

    def hash(self, identity):
        """计算临时源文件的真实字节摘要。"""
        return digest((self.root / SOURCE_FILES[identity]).read_bytes())

    def save_semantics(self):
        """按同一正式写入方法保存候选。"""
        write_json(self.root / SOURCE_FILES['semantics'], self.semantics)

    def state(self):
        """构造合法完整编制，并保持双方部署远离全部计分区。"""
        camps = [dict(camp_id=side + '-' + kind, side=side, unit_type=kind,
                      position=business((500 if side == 'red' else 5500, 1750 + index * 250)))
                 for side in ('red', 'blue') for index, kind in enumerate(('recon', 'ground', 'support'))]
        units = [dict(unit_id=side + '-' + kind, side=side, unit_type=kind,
                      position=business((650 if side == 'red' else 5350, 1750 + index * 250)))
                 for side in ('red', 'blue') for index, kind in enumerate(('recon', 'ground', 'support'))]
        return dict(manifest=dict(requested_rule_version=VERSION, map_source_sha256=self.hash('definition')),
                    lifecycle=dict(phase='preparing', ready=dict(red=True, blue=True)), camps=camps, units=units)

    def runtime(self):
        """建立未发布几何，用于检查不能被报告布尔值替代的基础约束。"""
        return PublishedMapGeometry(self.definition, self.geometry, self.semantics, 'test-only')

    def test_recon_display_radius_and_observed_forest_boundary(self):
        """使用合成林区，核对回放半径、林内目标深入边界和出林恢复。"""
        self.semantics['forest_regions'] = [dict(id='test-forest', polygons=[
            [[1000, 100], [3500, 100], [3500, 900], [1000, 900]]])]
        geometry = self.runtime()
        drone = dict(unit_type='recon', flight='airborne', position=dict(xy=[500, 500]))
        target = dict(position=dict(xy=[1600, 500]))
        self.assertEqual(geometry.recon_range(drone), 1400)
        self.assertTrue(geometry.can_observe(drone, target))
        target['position']['xy'][0] = 1600.000001
        self.assertFalse(geometry.can_observe(drone, target))
        drone['position']['xy'][0] = 1100
        self.assertEqual(geometry.recon_range(drone), 1000)
        target['position']['xy'][0] = 2100
        self.assertTrue(geometry.can_observe(drone, target))
        target['position']['xy'][0] = 2101
        self.assertFalse(geometry.can_observe(drone, target))
        drone['position']['xy'][0] = 500
        self.assertEqual(geometry.recon_range(drone), 1400)

    def test_real_adapter_can_publish_freeze_and_advance(self):
        report = publish(self.root)
        self.assertTrue(report['release_ready'], report['blockers'])
        self.assertTrue(status(self.root)['release_ready'])
        state = self.state()
        with patch.object(fivepoint_service, 'published_map', side_effect=lambda state: load(state, self.root)):
            fivepoint_service.enable(state, 'host')
        core = state['fivepoint']
        self.assertEqual(core['phase'], 'paused')
        self.assertEqual(core['frozen']['task_submission'], 'unit-v1')
        self.assertEqual(core['step'], 0)
        self.assertEqual(len(core['frozen']['camp_service_anchors']), 48)
        _, geometry = load(dict(state, fivepoint=core), self.root)
        advanced = fivepoint_engine.advance(core, geometry, 0, 'actual-adapter-test')
        self.assertEqual(advanced['step'], 2)
        fivepoint_engine.validate(advanced)

    def test_boolean_semantics_do_not_publish(self):
        self.semantics['support_layers'] = True
        self.save_semantics()
        report = publish(self.root)
        self.assertFalse(report['release_ready'])
        self.assertIn('不能用布尔值', report['blockers'][0])

    def test_source_digest_changes_invalidate_publication(self):
        self.assertTrue(publish(self.root)['release_ready'])
        self.geometry['parts'][0]['vertices'][1] = 100
        write_json(self.root / SOURCE_FILES['geometry'], self.geometry)
        self.assertEqual(status(self.root)['status'], 'stale')
        with self.assertRaises(ServiceError) as error:
            load(self.state(), self.root)
        self.assertEqual(error.exception.code, 'FIVEPOINT_MAP_NOT_RELEASED')

    def test_edited_report_cannot_bypass_geometry_validation(self):
        self.semantics['support_layers'][0]['terrain'] = 'water'
        self.save_semantics()
        report = publish(self.root)
        self.assertFalse(report['release_ready'])
        report['release_ready'] = True
        write_json(self.root / REPORT_FILE, report)
        with self.assertRaises(ServiceError):
            load(self.state(), self.root)

    def test_failed_deployment_preserves_player_state(self):
        self.assertTrue(publish(self.root)['release_ready'])
        state = self.state()
        state['camps'][0]['position'] = business((2000, 3000))
        original = deepcopy(state)
        with self.assertRaises(ServiceError) as error:
            load(state, self.root)
        self.assertEqual(error.exception.code, 'FIVEPOINT_DEPLOYMENT_INVALID')
        self.assertEqual(state, original)

    def test_complete_footprint_rejects_thin_obstacle(self):
        runtime = self.runtime()
        shape = footprint((100, 100), (200, 100), 4)
        self.assertTrue(runtime.covered(shape, 'support'))
        self.geometry['parts'].append(dict(name='thin-wall', layer='settlement', material='Brick',
            vertices=[150, 0, 99.9, 150, 10, 99.9, 150, 10, 100.1], triangles=[0, 1, 2]))
        self.semantics['solid_parts'].append('thin-wall')
        self.assertFalse(self.runtime().covered(shape, 'support'))

    def test_polygon_cut_preserves_holes_between_samples(self):
        outside, overlap = subtract(rectangle((0, 0), 10), rectangle((.123, .456), .0001))
        self.assertGreater(sum(abs(area(piece)) for piece in outside), 399)
        self.assertAlmostEqual(abs(area(overlap)), .00000004, places=10)

    def test_coplanar_and_crossing_wall_block_rays(self):
        wall = [(150, 0, 90), (150, 10, 90), (150, 10, 110)]
        self.assertTrue(ray_triangle((100, 5, 99), (200, 5, 99), wall))
        self.assertTrue(ray_triangle((150, 5, 80), (150, 5, 120), wall))
        self.assertFalse(ray_triangle((100, 15, 99), (200, 15, 99), wall))

    def test_bridge_layer_cannot_use_ground_surface(self):
        self.semantics['bridge_layers'] = [dict(id='bridge-test', polygon=rectangle((100, 100), 20))]
        runtime = self.runtime()
        self.assertIsNone(runtime.surface((100, 100)))
        unit = dict(unit_type='ground', position=dict(xy=[100, 100], layer='ground'))
        self.assertFalse(runtime.in_point(unit, dict(xy=[100, 100], layer='bridge-test')))

    def test_bridge_pier_below_local_deck_does_not_block_low_approach(self):
        """桥头低处不能让远处齐平桥墩被误判为桥面上方障碍。"""
        self.geometry['parts'][0]['vertices'] = [0, 0, 0, 6000, 0, 0, 6000, 0, 4000, 0, 0, 4000]
        self.geometry['parts'].append(dict(name='ramp', layer='routes', material='Asphalt',
            vertices=[50, 20, 80, 140, 22, 80, 140, 22, 120, 50, 20, 120], triangles=[0, 1, 2, 0, 2, 3]))
        self.semantics['support_layers'].append(dict(part_id='ramp', terrain='road', priority=500))
        self.geometry['parts'].append(dict(name='deck', layer='routes', material='Asphalt',
            vertices=[140, 22, 80, 220, 22, 80, 220, 22, 120, 140, 22, 120], triangles=[0, 1, 2, 0, 2, 3]))
        self.semantics['support_layers'].append(dict(part_id='deck', terrain='road', priority=500))
        self.geometry['parts'].append(dict(name='pier', layer='facilities', material='Battle_Concrete',
            vertices=[160, 22, 90, 164, 22, 90, 164, 22, 110, 160, 22, 110], triangles=[0, 1, 2, 0, 2, 3]))
        self.semantics['solid_parts'].append('pier')
        runtime = self.runtime()
        self.assertTrue(runtime.covered(footprint((100, 100), (200, 100), 4), 'support'))
        self.geometry['parts'][-1]['vertices'][1] = 23
        self.assertFalse(self.runtime().covered(footprint((100, 100), (200, 100), 4), 'support'))

    def test_crossing_surfaces_with_real_height_conflict_are_rejected(self):
        self.geometry['parts'].append(dict(name='overlapping', layer='terrain', material='GroundHigh',
            vertices=[0, .02, 0, 6000, .02, 0, 6000, .02, 4000, 0, .02, 4000], triangles=[0, 1, 2, 0, 2, 3]))
        self.semantics['support_layers'].append(dict(part_id='overlapping', terrain='open', priority=0))
        runtime = self.runtime()
        diagnostics = {}
        self.assertIsNone(runtime.trace((100, 100), (200, 100), 'support', 'red', diagnostics=diagnostics))
        self.assertEqual(diagnostics['code'], 'SUPPORT_AMBIGUOUS')

    def test_direct_movement_uses_actual_time_and_energy_budget(self):
        runtime = self.runtime()
        unit = dict(unit_id='red-tank', side='red', unit_type='ground', retired=None,
                    position=dict(xy=[100, 100], layer='ground'), flight='ground')
        moved = runtime.move(unit, dict(xy=[200, 100], layer='ground'), 5, 100, 1, [])
        self.assertTrue(moved['moved'])
        self.assertEqual(number(moved['position']['xy'][0]), Fraction(265, 2))
        self.assertEqual(number(moved['energy']), Fraction(2, 5))
        consumed = number(moved['energy'])
        for _ in range(2):
            unit.update(position=moved['position'], route_remainder=moved['remainder'])
            moved = runtime.move(unit, dict(xy=[200, 100], layer='ground'), 5, 100, 1, [])
            consumed += number(moved['energy'])
        self.assertEqual(number(moved['position']['xy'][0]), Fraction(395, 2))
        self.assertEqual(consumed, Fraction(6, 5))

    def test_missing_sources_have_actionable_report(self):
        (self.root / SOURCE_FILES['semantics']).unlink()
        report = publish(self.root)
        self.assertFalse(report['release_ready'])
        self.assertIn('backend/fivepoint-map.json', report['blockers'][0])


if __name__ == '__main__':
    unittest.main()
