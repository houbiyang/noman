"""验证真实交点、重复点归并和公开绕行区，不用图论假连接跨过地图检查。"""

import unittest

from backend.fivepoint_route_graph import apply_detours, node_routes


class RouteGraphTests(unittest.TestCase):
    """输入二维路段仅编译拓扑，通行资格仍由发布适配器验证。"""

    def fixture(self):
        """构造道路交叉但原标记不共享节点的情形。"""
        return dict(route_nodes=[dict(id='west', xy=[0, 5]), dict(id='east', xy=[10, 5]),
                                dict(id='south', xy=[5, 0]), dict(id='north', xy=[5, 10]),
                                dict(id='capture:P-01', xy=[5, 5]), dict(id='alias', xy=[5, 5])],
                    route_edges=[dict(id='horizontal', start='west', end='east'), dict(id='vertical', start='south', end='north'),
                                 dict(id='alias-edge', start='alias', end='north')],
                    deployment_regions=[dict(side='red', polygon=[(0, 0), (2, 0), (2, 10), (0, 10)])],
                    corridors=[dict(id='horizontal', polygon=[(0, 4), (10, 4), (10, 6), (0, 6)])])

    def test_actual_intersection_and_aliases_share_capture_node(self):
        result = node_routes(self.fixture())
        nodes = {node['id']: node for node in result['route_nodes']}
        center = [node for node in nodes.values() if node['xy'] == [5, 5]]
        self.assertEqual([node['id'] for node in center], ['capture:P-01'])
        neighbors = {edge['end'] if edge['start'] == 'capture:P-01' else edge['start']
                     for edge in result['route_edges'] if 'capture:P-01' in (edge['start'], edge['end'])}
        self.assertEqual(len(neighbors), 4)
        self.assertTrue(any(node['xy'] == [2, 5] for node in nodes.values()))

    def test_closed_direct_connection_is_replaced_with_explicit_detour(self):
        fixture = self.fixture()
        access = dict(closed_regions=[[(3, 4), (7, 4), (7, 6), (3, 6)]], width_m=1,
                      routes=[dict(id='detour', xy=[(3, 5), (5, 7), (7, 5)])])
        result = node_routes(fixture, access)
        nodes = {node['id']: node['xy'] for node in result['route_nodes']}
        for edge in result['route_edges']:
            if edge['id'].startswith('horizontal'):
                center = [(left + right) / 2 for left, right in zip(nodes[edge['start']], nodes[edge['end']])]
                self.assertFalse(3 < center[0] < 7 and 4 < center[1] < 6)
        self.assertTrue(any(edge['id'].startswith('access:detour') for edge in result['route_edges']))
        self.assertEqual(result['access_repair'], access)

    def test_local_detour_connects_the_existing_junctions(self):
        graph = apply_detours(self.fixture(), dict(detours=[
            dict(edgeId='horizontal', width=12, points=[dict(x=0, z=5), dict(x=5, z=7), dict(x=10, z=5)])
        ]))
        edges = {edge['id']: edge for edge in graph['route_edges']}
        self.assertNotIn('horizontal', edges)
        self.assertEqual(edges['detour:horizontal:0']['start'], 'west')
        self.assertEqual(edges['detour:horizontal:0']['end'], edges['detour:horizontal:1']['start'])
        self.assertEqual(edges['detour:horizontal:1']['end'], 'east')
        self.assertIn('vertical', edges)

    def test_detour_reuses_existing_edges_in_either_direction(self):
        fixture = self.fixture()
        fixture['route_edges'].extend([
            dict(id='north-to-west', start='north', end='west'),
            dict(id='east-to-north', start='east', end='north'),
        ])
        graph = apply_detours(fixture, dict(detours=[
            dict(edgeId='horizontal', width=12, points=[dict(x=0, z=5), dict(x=5, z=10), dict(x=10, z=5)])
        ]))
        identities = {edge['id'] for edge in graph['route_edges']}
        self.assertNotIn('horizontal', identities)
        self.assertFalse(any(identity.startswith('detour:horizontal:') for identity in identities))
        self.assertTrue({'north-to-west', 'east-to-north'} <= identities)


if __name__ == '__main__':
    unittest.main()
