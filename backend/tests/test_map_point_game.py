"""隔离验证地图小游戏在多个席位及请求重试时的真实状态。"""
import tempfile
import unittest
from math import dist
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from backend.map_point_game import MapPointGame, PointInput, interpret
from backend.runtime import ServiceError


class GameMap:
    """提供可预测的游戏路段，让测试不依赖本机地图发布。"""
    def route(self, start, end, kind, side):
        return [dict(start=start, end=end, length=dist(start, end), terrain='road', longitudinal=0, cross=0)]


class MapPointGameTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.game = MapPointGame(Path(folder.name))
        self.branch = uuid4()
        self.geometry = GameMap()
        self.points = [dict(point_id=f'P-{number:02d}', xy=(100 + 20 * number, 300)) for number in range(1, 6)]

    def read(self, second, side='red', text=None, identity=None, request=None):
        unit_id = side + '-1'
        unit = dict(unit_id=unit_id, side=side, unit_type='ground', energy=10,
                    position=dict(x=1, y=2), durability=100)
        view = dict(fivepoint=dict(control_mode='manual', phase='planning'), context=dict(
            game_id='test', branch_id=str(self.branch)), role=side, units=[unit])
        cmd = PointInput(unit_id=identity or unit_id, text=text, branch_id=self.branch,
                         request_id=request or uuid4()) if text else None
        with patch('backend.map_point_game.time.time', return_value=second):
            return self.game.access(view, cmd, lambda: (dict(points=self.points), self.geometry))

    def test_move_capture_and_persist(self):
        self.assertEqual(self.read(0, text='去 P-05')['actors'][0]['remaining'], 15)
        moving = self.read(5)['actors'][0]
        self.assertAlmostEqual(moving['x'], 100 + 100 / 3)
        self.assertAlmostEqual(moving['energy'], 10 - .8 / 3)
        self.assertFalse(self.read(40)['points'][4]['owner'])
        request = uuid4()
        self.read(40, text='占领五号点', request=request)
        self.assertEqual(self.read(55, text='占领五号点', request=request)['points'][4]['progress'], 15)
        self.assertEqual(self.read(70)['points'][4]['owner'], 'red')
        self.assertGreater(self.read(75, 'host')['red'], 0)
        self.assertEqual(self.read(75, 'blue')['actors'], [])

    def test_contest_and_neutralization(self):
        self.read(0, text='去P-05占点')
        self.assertEqual(self.read(45)['points'][4]['owner'], 'red')
        self.read(45, 'blue', '去五号点占点')
        self.assertTrue(self.read(65)['points'][4]['contested'])
        self.read(65, text='前往P-01')
        self.assertFalse(self.read(95)['points'][4]['owner'])
        self.assertEqual(self.read(125)['points'][4]['owner'], 'blue')

    def test_uses_surface_cost_and_does_not_arrive_on_energy_shortfall(self):
        self.points[4]['xy'] = (1600, 300)
        self.geometry.route = lambda start, end, kind, side: [
            dict(start=start, end=(200, 300), length=100, terrain='field', longitudinal=0, cross=0),
            dict(start=(200, 300), end=end, length=1400, terrain='road', longitudinal=0, cross=0)]
        moving = self.read(0, text='去P-05占点')['actors'][0]
        self.assertEqual(moving['remaining'], 30)
        result = self.read(100)
        self.assertFalse(result['actors'][0]['reached'])
        self.assertAlmostEqual(result['actors'][0]['energy'], 8.4)
        self.assertFalse(result['points'][4]['owner'])

    def test_scope_and_language(self):
        self.assertEqual(interpret('让选中的单位去占领五号点。'), ('P-05', True))
        for text in ('不要去P-05', '去P-01再去P-02', '去P-06'):
            with self.assertRaises(ServiceError):
                interpret(text)
        with self.assertRaises(ServiceError):
            self.read(0, 'host', '去P-05')
        with self.assertRaises(ServiceError):
            self.read(0, 'red', '去P-05', 'blue-1')
        self.read(0, text='去P-02')
        self.branch = uuid4()
        self.assertIsNone(self.read(20))
