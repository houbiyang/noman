"""验证执行缓存的结果等价、身份隔离及容量，不替代真实地图验收。"""

from copy import copy
import math
import unittest
from unittest.mock import patch

from backend.fivepoint_map_runtime import PublishedMapGeometry, rectangle
from backend.fivepoint_runtime_cache import BoundedCache, cached_geometry
from backend.fivepoint_surfaces import SurfaceIndex


def fixture_geometry():
    """创建只有四个道路节点的隔离地图，沿用正式寻路算法。"""
    geometry = PublishedMapGeometry.__new__(PublishedMapGeometry)
    geometry.map_hash, geometry.surfaces = 'cache-fixture', object()
    geometry.camps, geometry.service_anchors = [], []
    geometry.semantics = dict(deployment_regions=[])
    geometry.nodes = {str(index): dict(id=str(index), xy=[index * 10, 0]) for index in range(4)}
    geometry.edges = {str(index): dict(start=str(index), end=str(index + 1)) for index in range(3)}
    geometry.graph = {identity: [] for identity in geometry.nodes}
    for identity, edge in geometry.edges.items():
        geometry.graph[edge['start']].append((edge['end'], identity))
        geometry.graph[edge['end']].append((edge['start'], identity))
    geometry.route_cache, geometry.service_cache = {}, {}
    geometry.edge_cache, geometry.edge_errors = {}, {}
    return geometry


def short_trace(geometry, start, end, kind, side, **options):
    """替身只允许十一米内的短连接，迫使路线经过道路图。"""
    length = math.dist(start, end)
    if length > 11:
        return None
    return [dict(start=tuple(start), end=tuple(end), length=str(length),
                 terrain='road', longitudinal='0', cross='0')]


class RuntimeCacheTests(unittest.TestCase):
    """缓存不能改变最短路选择、阵营权限或不可达结果。"""

    def test_camp_passage_depends_on_moving_side(self):
        """在同一路段交替检查双方，验证进营、出营、营内移动和穿营道路的权限。"""
        from backend.tests.test_fivepoint_map_release import fixture

        definition, mesh, _, semantics = fixture()
        center = (500, 2000)
        semantics['route_nodes'] = [dict(id='west', xy=(450, 2000)), dict(id='east', xy=(550, 2000))]
        semantics['route_edges'] = [dict(id='crossing', start='west', end='east')]
        for owner, visitor in [('red', 'blue'), ('blue', 'red')]:
            original = PublishedMapGeometry(definition, mesh, semantics, 'camp-passage')
            original.camps = [dict(side=owner, position=dict(xy=center))]
            geometry = cached_geometry(original)
            for kind in ('ground', 'support'):
                for side in (visitor, owner, visitor):
                    with self.subTest(owner=owner, kind=kind, side=side):
                        for start, end in [((450, 2000), center), (center, (550, 2000)), (center, (510, 2000))]:
                            self.assertEqual(geometry.trace(start, end, kind, side) is not None, side == owner)
                        self.assertEqual(geometry.edge('crossing', kind, side) is not None, side == owner)
            self.assertEqual(geometry.camps, original.camps)

    def test_route_is_exactly_equal_in_both_directions(self):
        """不同方向、兵种、阵营和不可达目标均与原算法逐段一致。"""
        for start, end in [((-1, 0), (31, 0)), ((31, 0), (-1, 0)), ((-1, 0), (31, 100))]:
            for kind in ('ground', 'support'):
                for side in ('red', 'blue'):
                    with self.subTest(start=start, end=end, kind=kind, side=side):
                        original = fixture_geometry()
                        cached = cached_geometry(original)
                        with patch.object(PublishedMapGeometry, 'trace', short_trace):
                            expected = original.route(start, end, kind, side)
                            self.assertEqual(cached.route(start, end, kind, side), expected)
                            with patch.object(PublishedMapGeometry, 'trace', side_effect=AssertionError('重复计算')):
                                self.assertEqual(cached_geometry(original).route(start, end, kind, side), expected)

    def test_routes_from_different_starts_reuse_only_matching_candidates(self):
        """起点变化时复用同一终点的静态编号，跨阵营重新筛选。"""
        original = fixture_geometry()
        shared_end = (31, 0)
        visited = []
        with patch.object(PublishedMapGeometry, 'trace', short_trace):
            for start, kind, side in [((-1, 0), 'ground', 'red'), ((1, 0), 'ground', 'red'),
                                      ((1, 0), 'support', 'red'), ((1, 0), 'ground', 'blue')]:
                cached = cached_geometry(original)
                with patch.object(cached, '_find_candidate_ids', wraps=cached._find_candidate_ids) as lookup:
                    self.assertEqual(cached.route(start, shared_end, kind, side),
                                     original.route(start, shared_end, kind, side))
                    visited.extend(call.args for call in lookup.call_args_list)
        self.assertEqual([args for args in visited if args[0] == shared_end],
                         [(shared_end, 'red'), (shared_end, 'blue')])

    def test_unreachable_start_skips_unused_end_connections(self):
        """没有可展开节点时直接结束，避免遍历终点邻接几何。"""
        cached = cached_geometry(fixture_geometry())
        with patch.object(PublishedMapGeometry, 'trace', return_value=None) as trace:
            self.assertIsNone(cached.route((-100, 0), (31, 0), 'ground', 'red'))
            self.assertFalse(any(call.args[0] == (31, 0) for call in trace.call_args_list))

    def test_end_connection_still_requires_both_directions(self):
        """终点连接任一方向不成立时，延迟查询与原算法同样返回不可达。"""
        end = (35, 0)
        for forbidden in [((30, 0), end), (end, (30, 0))]:
            def directional_trace(geometry, start, destination, kind, side, **options):
                if (tuple(start), tuple(destination)) == forbidden:
                    return None
                return short_trace(geometry, start, destination, kind, side, **options)

            original = fixture_geometry()
            with self.subTest(forbidden=forbidden), patch.object(PublishedMapGeometry, 'trace', directional_trace):
                self.assertIsNone(original.route((-1, 0), end, 'ground', 'red'))
                self.assertIsNone(cached_geometry(original).route((-1, 0), end, 'ground', 'red'))

    def test_footprint_keeps_boundary_wall_and_excludes_distant_faces(self):
        """跨桶薄墙和恰好接触外框的面保留编号顺序，远离占地的同桶面被排除。"""
        original = fixture_geometry()
        original.surfaces = SurfaceIndex([])
        original.solid_faces = [
            [(126, 0, 10), (128, 0, 11), (128, 3, 12)],
            [(128, 0, 10), (128, 3, 10), (128, 3, 14)],
            [(140, 0, 10), (140, 1, 12), (141, 0, 12)]]
        original.solid_buckets = {(0, 0): [0], (1, 0): [0, 1, 2]}
        with patch.object(PublishedMapGeometry, 'covered',
                          lambda geometry, lower, upper: geometry._solid_candidates(lower, upper)):
            cached = cached_geometry(original)
            self.assertEqual(cached.covered((127, 11), (128, 12)), original.solid_faces[:2])
            self.assertEqual(cached.covered((130, 11), (131, 12)), [])
        self.assertEqual(cached._solid_candidates((130, 11), (131, 12)), original.solid_faces)

    def test_indexed_coverage_matches_clear_ground_wall_and_support_gap(self):
        """同一空间桶中的可通行地表、薄墙与支撑缺口逐项比对原始诊断。"""
        from backend.tests.test_fivepoint_map_release import fixture
        definition, geometry, _, semantics = fixture()
        geometry['parts'][0]['vertices'] = [0, 0, 0, 180, 0, 0, 180, 0, 180, 0, 0, 180]
        geometry['parts'].append(dict(name='wall', vertices=[150, 0, 90, 150, 10, 90, 150, 10, 110],
                                      triangles=[0, 1, 2]))
        semantics['solid_parts'].append('wall')
        original = PublishedMapGeometry(definition, geometry, semantics, 'coverage-test')
        cached = cached_geometry(original)
        for center, expected in [((130, 100), True), ((150, 100), False), ((180, 100), False)]:
            shape = rectangle(center, 3)
            with self.subTest(center=center):
                reference, indexed = {}, {}
                self.assertEqual(original.covered(shape, 'support', diagnostics=reference), expected)
                self.assertEqual(cached.covered(shape, 'support', diagnostics=indexed), expected)
                self.assertEqual(indexed, reference)

    def test_zone_bounds_preserve_union_boundaries_and_gaps(self):
        """跨区拼接、薄缝、边缘接触以及不同席位均与逐区域裁剪一致。"""
        original = fixture_geometry()
        original.semantics = dict(
            deployment_regions=[dict(side='red', polygon=rectangle((0, 0), 1))],
            corridors=[dict(polygon=rectangle((2, 0), 1)), dict(polygon=rectangle((4.001, 0), 1))])
        cached = cached_geometry(original)
        for side in ('red', 'blue'):
            for center in [(1, 0), (3, 0), (0, 2), (20, 0)]:
                shape = rectangle(center, 1)
                with self.subTest(side=side, center=center):
                    self.assertEqual(cached._authorized(shape, side), original._authorized(shape, side))

    def test_long_trace_rejects_middle_gap_and_preserves_exact_checks(self):
        """中段缺口可提前拒绝；其余路径及诊断仍执行原几何核验。"""
        original = fixture_geometry()
        original.semantics['corridors'] = [dict(polygon=rectangle((0, 0), 80)),
                                          dict(polygon=rectangle((380, 0), 80))]
        cached = cached_geometry(original)
        with patch.object(PublishedMapGeometry, 'trace', return_value=None) as exact:
            self.assertIsNone(cached.trace((0, 0), (380, 0), 'ground', 'red'))
            exact.assert_not_called()
            cached.trace((0, 0), (380, 0), 'ground', 'red', diagnostics={})
            cached.trace((0, 0), (380, 0), 'ground', 'red', authorized=False)
            self.assertEqual(exact.call_count, 2)
        original = fixture_geometry()
        original.semantics['corridors'] = [dict(polygon=rectangle((190, 0), 250))]
        with patch.object(PublishedMapGeometry, 'trace', return_value=None) as exact:
            self.assertIsNone(cached_geometry(original).trace((0, 0), (380, 0), 'ground', 'red'))
            exact.assert_called_once()

    def test_cache_identity_includes_geometry_camps_and_anchors(self):
        """同图同部署可跨步复用，地图或冻结部署变化必须隔离。"""
        original = fixture_geometry()
        first = cached_geometry(original)
        self.assertIs(first._shared, cached_geometry(copy(original))._shared)
        for field, value in [('map_hash', 'other-map'), ('surfaces', object()),
                             ('camps', [dict(camp_id='changed')]),
                             ('service_anchors', [dict(camp_id='changed')])]:
            changed = copy(original)
            setattr(changed, field, value)
            self.assertIsNot(first._shared, cached_geometry(changed)._shared)

    def test_trace_options_and_diagnostics_are_not_mixed(self):
        """扫掠方向、阵营及权限参数分别缓存，诊断查询不读取缓存。"""
        geometry = cached_geometry(fixture_geometry())
        with patch.object(PublishedMapGeometry, 'trace', return_value=None) as original:
            geometry.trace((0, 0), (10, 0), 'ground', 'red')
            geometry.trace((0, 0), (10, 0), 'ground', 'red')
            self.assertEqual(original.call_count, 1)
            geometry.trace((0, 0), (10, 0), 'ground', 'blue')
            geometry.trace((10, 0), (0, 0), 'ground', 'red')
            geometry.trace((0, 0), (10, 0), 'ground', 'red', authorized=False)
            geometry.trace((0, 0), (10, 0), 'ground', 'red', block_camps=False)
            geometry.trace((0, 0), (10, 0), 'ground', 'red', diagnostics={})
            self.assertEqual(original.call_count, 6)

    def test_bounded_cache_evicts_and_keeps_unreachable_results(self):
        """缓存不可达结果，且达到容量后淘汰最久未使用项。"""
        cache = BoundedCache(2)
        cache.resolve('blocked', lambda: None)
        cache.resolve('first', lambda: 1)
        self.assertIsNone(cache.resolve('blocked', lambda: self.fail('不可达结果重复计算')))
        cache.resolve('second', lambda: 2)
        self.assertEqual(set(cache.values), {'blocked', 'second'})

    def test_resume_route_from_saved_position_and_replan_on_new_goal(self):
        """从存档读回毫米坐标后复用原路线，改令从实际位置新建路线。"""
        import json
        from backend.fivepoint_service import MovementRecorder
        geometry = cached_geometry(fixture_geometry())
        unit = dict(unit_id='red-ground', side='red', unit_type='ground', position=dict(xy=[0, 0], layer='ground'))
        goal = dict(xy=[30, 0], layer='ground')
        with patch.object(PublishedMapGeometry, 'trace', short_trace), patch.object(PublishedMapGeometry, 'layer_at', return_value='ground'):
            initial = MovementRecorder(geometry, {})
            move = initial.move(unit, goal, 1, 100, 1, [unit])
            checkpoint = json.loads(json.dumps(initial.next_cursors))
            self.assertTrue(move['moved'])
            unit['position'] = move['position']
            restored = MovementRecorder(geometry, checkpoint)
            with patch.object(geometry, '_route', side_effect=AssertionError('不应从新坐标重复寻整条路')):
                resumed = restored.move(unit, goal, 1, 100, 1, [unit])
            self.assertGreater(float(resumed['position']['xy'][0]), float(move['position']['xy'][0]))
            changed_goal = dict(xy=[0, 0], layer='ground')
            directed = MovementRecorder(geometry, checkpoint)
            self.assertTrue(directed.move(unit, changed_goal, 1, 100, 1, [unit])['moved'])
            self.assertEqual(directed.next_cursors['red-ground']['source'],
                             [float(value) for value in unit['position']['xy']])

    def test_cached_route_still_checks_current_enemy_collision(self):
        """静态路线命中缓存后，新进入道路的敌军仍能阻止本次移动。"""
        geometry = cached_geometry(fixture_geometry())
        unit = dict(unit_id='red-ground', side='red', unit_type='ground',
                    position=dict(xy=[0, 0], layer='ground'))
        destination = dict(xy=[10, 0], layer='ground')
        enemy = dict(unit_id='blue-ground', side='blue', unit_type='ground',
                     flight='ground', position=dict(xy=[5, 0], layer='ground'))
        with patch.object(PublishedMapGeometry, 'trace', short_trace), \
                patch.object(PublishedMapGeometry, 'layer_at', return_value='ground'):
            self.assertTrue(geometry.move(unit, destination, 5, 100, 1, [unit])['moved'])
            blocked = geometry.move(unit, destination, 5, 100, 1, [unit, enemy])
            self.assertFalse(blocked['moved'])
            self.assertEqual(blocked['position'], unit['position'])

    def test_service_lower_bound_skips_only_strictly_worse_anchors(self):
        """较近锚点不可达时继续查找；已知可达后忽略不可能更省能的远端。"""
        original = fixture_geometry()
        original.service_anchors = [dict(camp_id='camp', xy=[offset, 0]) for offset in (2, 5, 40)]
        unit = dict(side='red', unit_type='ground', flight='ground', position=dict(xy=[0, 0]))
        view = dict(camps=[dict(camp_id='camp', position=dict(xy=[0, 0]))])
        visited = []

        def route(start, end, kind, side):
            visited.append(end[0])
            return None if end[0] == 2 else short_trace(original, start, end, kind, side)

        with patch.object(original, 'can_service', return_value=False), patch.object(original, 'route', side_effect=route):
            reference = original.service_energy_cost(unit, view)
        geometry = cached_geometry(original)
        visited.clear()
        with patch.object(geometry, 'can_service', return_value=False), patch.object(geometry, 'route', side_effect=route):
            self.assertEqual(geometry.service_energy_cost(unit, view), reference)
            self.assertEqual(visited, [2, 5])

    def test_service_cache_does_not_mix_available_camps(self):
        """同一单位的不同服务兵营集合分别求值，空结果也保持隔离。"""
        geometry = cached_geometry(fixture_geometry())
        unit = dict(side='red', unit_type='ground', flight='ground', position=dict(xy=[0, 0]))
        with patch.object(PublishedMapGeometry, 'service_energy_cost', side_effect=[None, 10]) as original:
            self.assertIsNone(geometry.service_energy_cost(unit, dict(camps=[])))
            self.assertEqual(geometry.service_energy_cost(unit, dict(camps=[dict(camp_id='red-camp')])), 10)
            self.assertIsNone(geometry.service_energy_cost(unit, dict(camps=[])))
            self.assertEqual(original.call_count, 2)


if __name__ == '__main__':
    unittest.main()
