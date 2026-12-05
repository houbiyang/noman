"""生产手动模式执行器的真实地图适配器。

把五点发布链路的已验收三角面几何适配到总册手动轮次 Geometry 协议：
路径、射线、占地、停靠与观察全部来自 backend/fivepoint_map_release 的运行时，
不提供合成回退。本局冻结的地图摘要、兵营、服务锚点与据点由新局工厂在开局时
冻结（与五点 frozen 同一模式）；战中单位位置变化不会触发部署区复检。
"""

from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import json

from backend import battle_kernel as k
from backend import fivepoint_map_release
from backend.battle_execution import Geometry, Motion
from backend.demo_domain import require
from backend.runtime import sha256

FIVE_TO_BATTLE_TERRAIN = {
    'road': 'road', 'bridge': 'bridge', 'gravel': 'gravel', 'open': 'open',
    'field': 'field', 'sparse_forest': 'sparse_forest',
}
RECON_FLIGHT_HEIGHT_MM = 30000


def _meters_of(position_mm):
    """账本毫米位置到五点米坐标；账本由业务坐标精确放大，逆变换无舍入。"""
    return (Fraction(position_mm['x_mm']) / 1000, Fraction(position_mm['z_mm']) / 1000)


def _mm_of(x_m, z_m, height_mm=0):
    return dict(x_mm=int(round(float(x_m) * 1000)), z_mm=int(round(float(z_m) * 1000)), height_mm=height_mm)


class ProductionGeometry(Geometry):
    """同一发布地图的共享运行时 + 逐局冻结证据；无地图即失败，不落回合成面。"""

    def __init__(self, root=None):
        self.root = root or fivepoint_map_release.PROJECT_ROOT
        self._current = None
        self._bound = {}

    def _frozen(self, state):
        frozen = state.get('battle_geometry')
        require(isinstance(frozen, dict) and bool(frozen.get('map_hash'))
                and isinstance(frozen.get('camps'), list) and isinstance(frozen.get('points'), list),
                'BATTLE_MAP_NOT_ACCEPTED', '本局缺少冻结地图摘要或兵营/据点证据')
        return frozen

    def _geometry(self, state):
        frozen = self._frozen(state)
        identity = json.dumps(dict(camps=frozen['camps'], anchors=frozen.get('camp_service_anchors', [])),
                              sort_keys=True, ensure_ascii=False)
        key = (frozen['map_hash'], sha256(identity))
        if key not in self._bound:
            synthetic = dict(manifest=dict(map_source_sha256=state['manifest']['map_source_sha256']),
                             fivepoint=dict(frozen=dict(map_hash=frozen['map_hash'], camps=deepcopy(frozen['camps']),
                                                        camp_service_anchors=deepcopy(frozen.get('camp_service_anchors', [])))))
            binding, geometry = fivepoint_map_release.load(synthetic, root=self.root)
            self._bound[key] = (binding, geometry)
        self._current = self._bound[key]
        return self._current

    def verify(self, state):
        report = fivepoint_map_release.status(self.root)
        require(report.get('release_ready') is True, 'BATTLE_MAP_NOT_ACCEPTED', '当前地图发布未通过或已失效', 503)
        frozen = self._frozen(state)
        require(state['manifest'].get('map_source_sha256') == (report.get('sources') or {}).get('definition'),
                'BATTLE_MAP_NOT_ACCEPTED', '本局底图与当前发布地图不一致', 503)
        require(frozen['map_hash'] == report['map_hash'],
                'BATTLE_MAP_NOT_ACCEPTED', '本局地图版本与发布版本不一致，请按发布流程重建对局', 503)
        self._geometry(state)

    def position(self, point):
        x, y = Fraction(point['x']), Fraction(point['y'])
        return _mm_of(x * 100, y * 150)

    def display_position(self, position_mm):
        return dict(x=format(Decimal(position_mm['x_mm']) / Decimal('100000'), '.9f'),
                    y=format(Decimal(position_mm['z_mm']) / Decimal('150000'), '.9f'))

    def _five_unit(self, geometry, unit):
        x_m, z_m = _meters_of(unit['position_mm'])
        return dict(unit_id=unit['unit_id'], side=unit['side'], unit_type=unit['unit_type'],
                    flight='airborne' if unit.get('air_state') == 'flying' else None,
                    retired=None if not unit.get('retired', False) else 'retired',
                    position=dict(xy=[str(x_m), str(z_m)], layer=geometry.layer_at((float(x_m), float(z_m))) or 'ground'))

    def _height_mm(self, geometry, x_m, z_m):
        support = geometry.surface((float(x_m), float(z_m)))
        return int(round(support['height'] * 1000)) if support else 0

    def motions(self, state, *, start_positive, service_locked, transitions):
        _, geometry = self._geometry(state)
        units = {unit['unit_id']: unit for unit in state['units'] if k.alive(unit)}
        result = {}
        for identity, unit in sorted(units.items()):
            start_mm = deepcopy(unit['position_mm'])
            movement = unit.get('movement') or {}
            if (identity not in start_positive or identity in service_locked or identity in transitions
                    or movement.get('action') != 'move' or not movement.get('position')):
                result[identity] = Motion(trace=(start_mm,))
                continue
            kind = unit['unit_type']
            start = _meters_of(start_mm)
            waypoints = [(Fraction(item['x']) * 100, Fraction(item['y']) * 150)
                         for item in movement.get('waypoints', [])]
            destination = (Fraction(movement['position']['x']) * 100, Fraction(movement['position']['y']) * 150)
            legs = [(tuple(float(value) for value in first), tuple(float(value) for value in last))
                    for first, last in zip([start] + waypoints, waypoints + [destination])]
            if kind == 'recon':
                segments = []
                for first, last in legs:
                    straight = ((last[0] - first[0]) ** 2 + (last[1] - first[1]) ** 2) ** .5
                    segments.append(dict(start=first, end=last, length=str(round(straight, 9)),
                                         terrain='air', longitudinal='0', cross='0'))
            else:
                segments = []
                for first, last in legs:
                    leg = geometry.route(first, last, kind, unit['side'])
                    if leg is None:
                        segments = None
                        break
                    segments.extend(leg)
            if segments is None:
                result[identity] = Motion(trace=(start_mm,))
                continue
            battle_segments = []
            for segment in segments:
                if segment['terrain'] == 'air':
                    surface, grade_squared = 'air', '0'
                else:
                    surface = FIVE_TO_BATTLE_TERRAIN.get(segment['terrain'])
                    require(surface is not None, 'BATTLE_SURFACE_INVALID', '路线出现未知地表：' + str(segment['terrain']))
                    grade_squared = str(max(Fraction(segment['longitudinal']), Fraction(segment['cross'])) ** 2)
                battle_segments.append(dict(surface=surface, length_mm=str(Fraction(segment['length']) * 1000),
                                            grade_squared=grade_squared))
            moving_attack = kind == 'ground' and (unit.get('task') or {}).get('action') in ('attack', 'attack_area')
            budget = k.segment_budget(kind, battle_segments, unit['energy'], moving_attack=moving_attack)
            covered = sum((Fraction(item) for item in budget['lengths_mm']), Fraction(0))
            total = sum((Fraction(segment['length_mm']) for segment in battle_segments), Fraction(0))
            if covered == 0:
                result[identity] = Motion(trace=(start_mm,))
                continue
            walked = [dict(segment, length_mm=actual)
                      for segment, actual in zip(battle_segments, budget['lengths_mm'])]
            trace = [start_mm]
            remaining = covered
            for segment in segments:
                length_mm = Fraction(segment['length']) * 1000
                step = min(remaining, length_mm)
                if step <= 0:
                    break
                ratio = float(step / length_mm)
                x_m = segment['start'][0] + (segment['end'][0] - segment['start'][0]) * ratio
                z_m = segment['start'][1] + (segment['end'][1] - segment['start'][1]) * ratio
                trace.append(_mm_of(x_m, z_m, self._height_mm(geometry, x_m, z_m)))
                remaining -= step
            result[identity] = Motion(trace=tuple(trace), segments=tuple(walked),
                                      progress=dict(remaining_seconds=budget['remaining_seconds']),
                                      finished=covered == total)
        return result

    def observe(self, state, *, start_positive, stable_observers):
        _, geometry = self._geometry(state)
        units = [unit for unit in state['units'] if k.alive(unit)]
        visible = {side: set() for side in k.SIDES}
        for observer in units:
            for target in units:
                if target['side'] == observer['side']:
                    continue
                if geometry.can_observe(self._five_unit(geometry, observer), self._five_unit(geometry, target)):
                    visible[observer['side']].add(target['unit_id'])
        return visible

    def capture(self, state, before, motions):
        _, geometry = self._geometry(state)
        points = {point['point_id']: point for point in self._frozen(state)['points']}
        presence = {point_id: {side: set() for side in k.SIDES} for point_id in points}
        for unit in state['units']:
            if not k.alive(unit) or unit['unit_type'] not in ('ground', 'support'):
                continue
            five = self._five_unit(geometry, unit)
            for point_id, point in points.items():
                if geometry.in_point(five, dict(xy=point['xy'], layer=point['layer'], radius_m=point.get('radius_m', 250))):
                    presence[point_id][unit['side']].add(unit['unit_id'])
        return presence, deepcopy(presence)

    def camps(self, state):
        _, geometry = self._geometry(state)
        result = []
        for camp in self._frozen(state)['camps']:
            x_m, z_m = (float(Fraction(str(value))) for value in camp['position']['xy'])
            result.append(dict(camp_id=camp['camp_id'], side=camp['side'],
                               position_mm=_mm_of(x_m, z_m, self._height_mm(geometry, x_m, z_m))))
        return result

    def fire_clear(self, source, target):
        require(self._current is not None, 'BATTLE_MAP_NOT_ACCEPTED', '执行器尚未绑定本局地图证据')
        geometry = self._current[1]
        return geometry.can_fire(self._five_unit(geometry, source), self._five_unit(geometry, target))

    def service_clear(self, source, target):
        require(self._current is not None, 'BATTLE_MAP_NOT_ACCEPTED', '执行器尚未绑定本局地图证据')
        geometry = self._current[1]
        return geometry.can_service(self._five_unit(geometry, source), self._five_unit(geometry, target))

    def flight_legal(self, unit, action):
        require(self._current is not None, 'BATTLE_MAP_NOT_ACCEPTED', '执行器尚未绑定本局地图证据')
        from backend.fivepoint_map_runtime import footprint, subtract
        geometry = self._current[1]
        x_m, z_m = _meters_of(unit['position_mm'])
        point = (float(x_m), float(z_m))
        if geometry.layer_at(point) != 'ground':
            return False, False
        shape = footprint(point, point, 3)
        dock = (any(not subtract(shape, item['polygon'])[0] for item in geometry.semantics['docking_surfaces'])
                and geometry.covered(shape, 'support', maximum_grade=.05, docking=True))
        return dock, True

    def landing_clear(self, unit, state):
        _, geometry = self._geometry(state)
        units = [self._five_unit(geometry, item) for item in state['units']]
        return geometry.can_dock(self._five_unit(geometry, unit), units)

    def flight_position(self, unit):
        require(self._current is not None, 'BATTLE_MAP_NOT_ACCEPTED', '执行器尚未绑定本局地图证据')
        geometry = self._current[1]
        x_m, z_m = _meters_of(unit['position_mm'])
        height = RECON_FLIGHT_HEIGHT_MM if unit['air_state'] == 'flying' else self._height_mm(geometry, x_m, z_m)
        return _mm_of(x_m, z_m, height)
