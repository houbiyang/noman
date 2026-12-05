"""青岚三兵种移动测试：版本化通行、模式、分段成本与部署试走。"""

import base64
from bisect import bisect_left
from copy import deepcopy
from functools import lru_cache
import hashlib
import heapq
import json
import math
from pathlib import Path
import zlib

from backend.demo_domain import require, reset_plan
from backend.fivepoint_parameters import UNIT_PROFILES
from backend.fivepoint_route_graph import road_grade_delta
from backend.runtime import ServiceError, sha256
from backend import spatial

FOLDER = Path(__file__).parent
MAX_GRID_VISITS = 6000
ROAD_INDEX_CELL = 128


def is_garrisoned(state, unit):
    """识别尚未出营的部署单位，兼容旧快照中没有出营标记的单位。"""
    return (state['lifecycle']['phase'] == 'preparing' and not unit.get('movement_departed')
            and not unit.get('movement_test_steps',0)
            and any(camp['camp_id']==unit.get('camp_id') and camp.get('position') for camp in state['camps']))


@lru_cache(maxsize=1)
def profile():
    """读取独立移动参数，不覆盖既有 S2 冻结配置。"""
    return json.loads((FOLDER / 'movement-test-profile.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def navigation():
    """核对语义网格完整性，保留发布时的源文件摘要。"""
    data = json.loads((FOLDER / 'movement-map.json').read_text(encoding='utf-8'))
    grid = zlib.decompress(base64.b64decode(data.pop('grid_zlib_base64')))
    require(len(grid) == data['columns'] * data['rows'] and hashlib.sha256(grid).hexdigest() == data['grid_sha256'],
            'MOVEMENT_MAP_INVALID', '移动测试地图完整性检查失败')
    if 'road_access_sha256' in data:
        road_access = spatial.MAP_PATH.with_name('road-access.json')
        require(road_access.is_file() and data['road_access_sha256'] == hashlib.sha256(road_access.read_bytes()).hexdigest(),
                'MOVEMENT_MAP_STALE', '移动测试路网与设施接入或短桥配置不一致')
    if 'road_passages' in data:
        from backend.fivepoint_map_release import status
        if status().get('map_hash') != data.get('road_passage_map_hash'):
            data.pop('road_passages')
    return data, grid


class Navigator:
    """为一次命令提供同一场景、规则与单位占地的完整通行检查。"""

    def __init__(self, state, unit, mode):
        """绑定当前地图及规则，当前单位所属兵营只开放出入口走廊。"""
        self.state, self.unit, self.mode = state, unit, mode
        self.data = spatial.map_data(state)
        self.meta, self.grid = navigation()
        require(self.meta['source_sha256'] == state['manifest']['map_source_sha256'],
                'MOVEMENT_MAP_STALE', '移动测试区域与当前地图不一致，请重新发布通行数据')
        self.rules = state.get('unit_interactions',{}).get('rules',{}).get('movement_profile') or profile()
        self.kind = unit['unit_type']
        self.parameters = self.rules['unit_profiles'][self.kind]
        self.cell, self.columns, self.rows = self.meta['cell_m'], self.meta['columns'], self.meta['rows']
        self.radius = self.parameters['radius_m'] + self.rules['safety_margin_m']
        self.cache = {}
        self.heights = {}
        self.grade_offsets = {(horizontal, depth): offset for horizontal, depth, offset in self.meta.get('grade_offsets', ())}
        if self.grade_offsets:
            self.step_x = self.data['width'] / (self.data['heightColumns'] - 1)
            self.step_z = self.data['length'] / (self.data['heightRows'] - 1)
        self.crossings = []
        for crossing in self.meta.get('short_crossings', ()):
            origin, end = crossing['start'], crossing['end']
            length = math.dist(origin, end)
            axis = tuple((last - first) / length for first, last in zip(origin, end))
            self.crossings.append((origin, axis, length, crossing['width'] / 2, crossing['height'],
                                   crossing.get('end_height', crossing['height'])))
        self.allowed_terrain = {index for index, name in enumerate(self.meta['terrain_names'])
                                if name in self.rules['terrain_factors'].get(self.kind, {})}
        self.camps = [(camp, spatial.meters(camp['position'])) for camp in state['camps'] if camp.get('position')]
        self.proven_roads = {}
        if self.kind != 'recon' and self.radius <= UNIT_PROFILES[self.kind]['radius'] + 1:
            self._index_published_roads()

    def _index_published_roads(self):
        """为空间邻域索引已通过对应兵种扫掠检查的有限道路。"""
        proofs = self.meta.get('road_passages')
        if not proofs:
            return
        nodes = {node['id']: tuple(node['xy']) for node in self.meta['road_nodes']}
        for road in self.meta['roads']:
            proof = proofs.get(road['id'])
            if not proof or self.kind not in proof['kinds'] or road['width'] < 2 * self.radius:
                continue
            start, end = (nodes[road[key]] for key in ('startId', 'endId'))
            direction = tuple(last - first for first, last in zip(start, end))
            length = math.hypot(*direction)
            span = (start, direction, length ** 2, tuple(record[0] for record in proof['records']), proof['records'])
            count = max(1, math.ceil(length / (ROAD_INDEX_CELL / 2)))
            cells = set()
            for index in range(count):
                bounds = [((origin + delta * index / count), (origin + delta * (index + 1) / count))
                          for origin, delta in zip(start, direction)]
                columns, rows = [range(math.floor((min(pair) - .00001) / ROAD_INDEX_CELL),
                                       math.floor((max(pair) + .00001) / ROAD_INDEX_CELL) + 1)
                                 for pair in bounds]
                cells.update((column, row) for column in columns for row in rows)
            for cell in cells:
                self.proven_roads.setdefault(cell, []).append(span)

    def _proven_road(self, start, end):
        """精确匹配预验收道路中心线的连续子段，其他点仍由原网格判定。"""
        cell = tuple(math.floor(value / ROAD_INDEX_CELL) for value in start)
        for origin, direction, squared, limits, records in self.proven_roads.get(cell, ()):
            points = []
            for point in (start, end):
                offset = tuple(value - reference for value, reference in zip(point, origin))
                ratio = max(0., min(1., sum(value * axis for value, axis in zip(offset, direction)) / squared))
                if math.hypot(*(value - axis * ratio for value, axis in zip(offset, direction))) > 1e-5:
                    break
                points.append(ratio)
            if len(points) == 2:
                return points[0], points[1], limits, records
        return None

    def terrain(self, point):
        """查询显式测试地表，越界返回未知。"""
        if not (0 <= point[0] < self.columns*self.cell and 0 <= point[1] < self.rows*self.cell):
            return 'unknown'
        return self.meta['terrain_names'][self.grid[int(point[1]/self.cell)*self.columns+int(point[0]/self.cell)]]

    def clear(self, point):
        """在单次寻路内复用同一占地检查，避免网格邻接搜索重复扫描。"""
        key=tuple(point)
        if key not in self.cache:
            self.cache[key]=self._clear(point)
        return self.cache[key]

    def _clear(self, point):
        """检查完整圆形占地与网格包络，空中执行独立的二维禁飞规则。"""
        if not (self.radius <= point[0] <= self.data['width']-self.radius
                and self.radius <= point[1] <= self.data['length']-self.radius):
            return False
        if self.kind == 'recon':
            for polygon in self.meta['no_fly_polygons']:
                inside = False
                previous = polygon[-1]
                for current in polygon:
                    if (current[1] > point[1]) != (previous[1] > point[1]) and point[0] < (previous[0]-current[0])*(point[1]-current[1])/(previous[1]-current[1])+current[0]:
                        inside = not inside
                    previous = current
                if inside:
                    return False
            return True
        if self.proven_roads and self._proven_road(point, point):
            return self._clear_camps(point)
        point_x, point_z = point
        column, row = int(point_x/self.cell), int(point_z/self.cell)
        radius_squared = self.radius*self.radius
        for dz in (-1, 0, 1):
            for dx in (-1, 0, 1):
                next_column, next_row = column+dx, row+dz
                if (0 <= next_column < self.columns and 0 <= next_row < self.rows
                        and self.grid[next_row*self.columns+next_column] in self.allowed_terrain):
                    continue
                left, top = next_column*self.cell, next_row*self.cell
                nearest_x = max(left, min(point_x, left+self.cell))
                nearest_z = max(top, min(point_z, top+self.cell))
                if (point_x-nearest_x)**2+(point_z-nearest_z)**2 < radius_squared:
                    return False
        return self._clear_camps(point)

    def _clear_camps(self, point):
        """检查本局动态兵营，发布道路只复用静态通行证据。"""
        for camp, center in self.camps:
            extent = camp.get('half_extent_m', 30)
            # 本单位兵营保留从中心到前方出入口的测试通道，其他占地始终阻挡。
            if camp['camp_id'] == self.unit.get('camp_id') and abs(point[0]-center[0]) <= self.radius and point[1] >= center[1]:
                continue
            if abs(point[0]-center[0]) < extent+self.radius and abs(point[1]-center[1]) < extent+self.radius:
                return False
        return True

    def grade(self, start, end):
        """原三座平桥沿用独立层，新桥按两端高程记录实际坡度。"""
        if self.terrain(start) == 'bridge' or self.terrain(end) == 'bridge':
            if not any(spatial.segment_distance(start, origin, tuple(value + length * direction for value, direction in zip(origin, axis))) <= half_width
                       or spatial.segment_distance(end, origin, tuple(value + length * direction for value, direction in zip(origin, axis))) <= half_width
                       for origin, axis, length, half_width, _, _ in self.crossings):
                return 0
        length = math.dist(start, end)
        return abs(self.height(end)-self.height(start))/length if length else 0

    def height(self, point):
        """在单次规划中复用道路与网格相同采样点的冻结高程。"""
        key = tuple(point)
        if key not in self.heights:
            altitude = spatial.height(self.data, point)
            for origin, axis, length, half_width, deck_height, end_height in self.crossings:
                offset_x, offset_z = (value - start for value, start in zip(point, origin))
                along = offset_x * axis[0] + offset_z * axis[1]
                across = abs(offset_z * axis[0] - offset_x * axis[1])
                distance = max(-along, along - length, across - half_width, 0)
                if distance < 100:
                    deck_height += (end_height - deck_height) * max(0, min(1, along / length))
                    altitude += (deck_height - altitude) * (1 - distance / 100)
                    break
            if self.grade_offsets:
                altitude += road_grade_delta(point, self.grade_offsets, self.step_x, self.step_z)
            self.heights[key] = altitude
        return self.heights[key]

    def segment(self, start, end, cost_only=False):
        """采样完整路径；搜索阶段只累计时间，最终路线保留完整证据。"""
        distance = math.dist(start, end)
        count = max(1, math.ceil(distance/(self.cell/2)))
        pieces = [] if not cost_only else None
        total_time = 0.0
        previous = tuple(start)
        start_x, start_z = previous
        delta_x, delta_z = end[0] - start_x, end[1] - start_z
        proof = self._proven_road(start, end) if self.proven_roads else None
        for index in range(1, count+1):
            point = (start_x + delta_x*index/count, start_z + delta_z*index/count)
            middle = ((previous[0]+point[0])/2, (previous[1]+point[1])/2)
            if proof is not None:
                if not self._clear_camps(point) or not self._clear_camps(middle):
                    return None
                first, last, limits, records = proof
                ratio = first + (last - first) * (index - .5) / count
                _, terrain, grade = records[bisect_left(limits, ratio)]
            else:
                if not self.clear(point) or not self.clear(middle):
                    return None
                terrain = 'air' if self.kind == 'recon' else self.terrain(middle)
                grade = 0 if self.kind == 'recon' else self.grade(previous, point)
            factor = 1 if self.kind == 'recon' else self.rules['terrain_factors'][self.kind].get(terrain, 0)
            slope = 1 if grade <= .10 else (.85 if self.kind == 'ground' else .70) if grade <= .20 else .60 if self.kind == 'ground' and grade <= .35 else 0
            if not factor or not slope:
                return None
            mode_speed, mode_energy = 1, 1
            if self.mode == 'fast_move' and (self.kind == 'recon' or terrain in ('road', 'bridge', 'gravel')):
                mode_speed, mode_energy = self.rules['fast_speed_factor'], self.rules['fast_energy_factors'][self.kind]
            elif self.mode == 'reverse_move':
                mode_speed, mode_energy = self.rules['reverse_speed_factors'][self.kind], self.rules['reverse_energy_factor']
            length = math.dist(previous, point)
            speed = self.parameters['speed_m_per_step']*factor*slope*mode_speed
            if cost_only:
                total_time += length/speed
            else:
                energy = self.parameters['energy_per_km']/1000*mode_energy/(factor*slope)
                pieces.append(dict(start=list(previous), end=list(point), length_m=length,
                                   speed_m_per_step=speed, energy_per_m=energy, terrain=terrain))
            previous = point
        return total_time if cost_only else pieces

    def path_cost(self, points):
        """只计算搜索边权，逐段使用与最终路线一致的通行判定。"""
        total_time = 0.0
        for start, end in zip(points, points[1:]):
            segment_time = self.segment(start, end, cost_only=True)
            if segment_time is None:
                return None
            total_time += segment_time
        return total_time

    def grid_path(self, start, end):
        """准备阶段试走耗尽常规搜索预算时，优先尝试靠近终点的网格。"""
        @lru_cache(maxsize=None)
        def edge_time(first, last):
            """在本次搜索及重试中复用同向路段的通行结果，包括不可通过的路段。"""
            return self.segment(first, last, cost_only=True)

        try:
            return self._search_grid(start, end, edge_time, heuristic_weight=1)
        except ServiceError as error:
            if error.code != 'ROUTE_SEARCH_LIMIT' or self.state['lifecycle']['phase'] != 'preparing':
                raise
        return self._search_grid(start, end, edge_time, heuristic_weight=2)

    def _search_grid(self, start, end, edge_time, heuristic_weight):
        """限制每次搜索的展开数量，所有候选边都使用同一套通行与耗时检查。"""
        origin = (int(start[0]/self.cell), int(start[1]/self.cell))
        destination = (int(end[0]/self.cell), int(end[1]/self.cell))
        center = lambda item: ((item[0]+.5)*self.cell, (item[1]+.5)*self.cell)
        queue = [(0, origin)]
        costs, parents, closed = {origin: 0}, {}, set()
        top_speed = self.parameters['speed_m_per_step'] * max(self.rules['terrain_factors'][self.kind].values())
        while queue:
            _, current = heapq.heappop(queue)
            if current in closed:
                continue
            if current == destination:
                chain = [tuple(end)]
                while current != origin:
                    current = parents[current]
                    if current != origin:
                        chain.append(center(current))
                chain.append(tuple(start)); chain.reverse()
                if self.segments(chain) is not None:
                    return chain
                return None
            closed.add(current)
            require(len(closed) <= MAX_GRID_VISITS, 'ROUTE_SEARCH_LIMIT', '单次移动超出局部搜索范围，请缩短目标距离或添加途经点分段测试')
            start_point = tuple(start) if current == origin else center(current)
            for dx, dz in ((-1,0),(0,-1),(0,1),(1,0),(-1,-1),(-1,1),(1,-1),(1,1)):
                next_cell = (current[0]+dx, current[1]+dz)
                if next_cell in closed or not (0 <= next_cell[0] < self.columns and 0 <= next_cell[1] < self.rows):
                    continue
                end_point = tuple(end) if next_cell == destination else center(next_cell)
                known_cost = costs.get(next_cell, math.inf)
                # 即使按最快地表行驶也无法改善已有代价时，跳过这一条边的采样。
                if costs[current] + math.dist(start_point, end_point) / top_speed >= known_cost + 1e-12:
                    continue
                segment_time = edge_time(start_point, end_point)
                if segment_time is None:
                    continue
                candidate = costs[current]+segment_time
                if candidate+1e-12 >= known_cost:
                    continue
                costs[next_cell], parents[next_cell] = candidate, current
                # 权重只影响候选节点的展开顺序，已走过的路段始终按实际耗时计费。
                heuristic = math.dist(end_point, end)/self.parameters['speed_m_per_step']
                heapq.heappush(queue, (candidate+heuristic_weight*heuristic, next_cell))
        return None

    def segments(self, points):
        """检查并拼接每个途经段，任何中段非法都会拒绝整条路线。"""
        pieces = []
        for start, end in zip(points, points[1:]):
            part = self.segment(start, end)
            if part is None:
                return None
            pieces.extend(part)
        merged = []
        for piece in pieces:
            if piece['length_m'] <= 1e-6:
                continue
            if merged:
                previous = merged[-1]
                same_rule = (previous['terrain'] == piece['terrain']
                             and abs(previous['speed_m_per_step']-piece['speed_m_per_step']) <= 1e-9
                             and abs(previous['energy_per_m']-piece['energy_per_m']) <= 1e-12)
                previous_direction = (previous['end'][0]-previous['start'][0], previous['end'][1]-previous['start'][1])
                current_direction = (piece['end'][0]-piece['start'][0], piece['end'][1]-piece['start'][1])
                same_line = (abs(previous_direction[0]*current_direction[1]-previous_direction[1]*current_direction[0]) <= 1e-7
                             and previous_direction[0]*current_direction[0]+previous_direction[1]*current_direction[1] > 0
                             and math.dist(previous['end'],piece['start']) <= 1e-6)
                if same_rule and same_line:
                    previous['end'] = list(piece['end'])
                    previous['length_m'] = math.dist(previous['start'], previous['end'])
                    continue
            merged.append(piece)
        return merged

    def road_path(self, start, end, required=True):
        """通过道路边投影接入道路图，校验桥梁和两端完整接入段。"""
        nodes = {node['id']: (node['x'], node['z']) for node in self.data['nodes']}
        if 'road_nodes' in self.meta:
            nodes = {node['id']: tuple(node['xy']) for node in self.meta['road_nodes']}
        graph = {key:[] for key in nodes}
        candidates = [[], []]
        for road in self.meta.get('roads', self.data['roads']):
            first, last = nodes[road['startId']], nodes[road['endId']]
            if road['width'] < 2*self.radius:
                continue
            # 道路几何只在搜索访问到对应边时校验，避免每条指令预扫整张地图。
            graph[road['startId']].append((road['endId'], None, [first,last]))
            graph[road['endId']].append((road['startId'], None, [last,first]))
            delta = (last[0]-first[0], last[1]-first[1])
            squared = sum(value*value for value in delta)
            for side, point in enumerate((start, end)):
                ratio = max(0,min(1,sum((point[axis]-first[axis])*delta[axis] for axis in (0,1))/squared))
                projected = tuple(first[axis]+ratio*delta[axis] for axis in (0,1))
                if math.dist(point,projected) <= self.rules['road_access_limit_m']:
                    access = self.segment(point,projected,cost_only=True)
                    if access is not None:
                        candidates[side].append((math.dist(point,projected),road,projected))
        if not all(candidates):
            require(not required, 'ROAD_ACCESS_UNAVAILABLE', '150 米内没有合法道路接入，请改用普通移动或重新选点')
            return None
        graph['@start'], graph['@end'] = [], []
        for side, label in ((0,'@start'),(1,'@end')):
            point = start if side == 0 else end
            for _, road, projected in sorted(candidates[side],key=lambda item:(item[0],item[1]['id']))[:8]:
                for node_id in (road['startId'],road['endId']):
                    points = [point,projected,nodes[node_id]]
                    cost = self.path_cost(points)
                    if cost is None:
                        continue
                    if side == 0:
                        graph[label].append((node_id,cost,points))
                    else:
                        graph[node_id].append((label,cost,list(reversed(points))))
        for _, first_road, first in candidates[0]:
            for _, last_road, last in candidates[1]:
                if first_road['id'] == last_road['id']:
                    points = [start,first,last,end]
                    cost = self.path_cost(points)
                    if cost is not None:
                        graph['@start'].append(('@end',cost,points))
        queue, costs, previous = [(0,'@start')], {'@start':0}, {}
        edge_costs={}
        while queue:
            cost, current = heapq.heappop(queue)
            if cost > costs[current]:
                continue
            if current == '@end':
                chunks = []
                while current != '@start':
                    current, points = previous[current]; chunks.append(points)
                return [point for chunk in reversed(chunks) for point in chunk]
            for next_id, weight, points in sorted(graph[current],key=lambda item:item[0]):
                if weight is None:
                    key=tuple(sorted((current,next_id)))
                    if key not in edge_costs:
                        edge_costs[key]=self.path_cost(points)
                    weight=edge_costs[key]
                    if weight is None:
                        continue
                if cost+weight < costs.get(next_id,math.inf)-1e-12:
                    costs[next_id],previous[next_id] = cost+weight,(current,points)
                    heapq.heappush(queue,(cost+weight,next_id))
        return None


def plan(state, unit, target, mode='move', waypoints=None):
    """生成含冻结参数、完整通行证据和分段成本的新移动测试路线。"""
    navigator = Navigator(state,unit,mode)
    start, end = spatial.meters(unit['position']), spatial.meters(target)
    require(navigator.clear(start), 'START_IMPASSABLE', '当前初始位置处于该兵种禁行区；部署阶段请先设置合法试走起点')
    require(navigator.clear(end), 'TARGET_IMPASSABLE', '目标位于该兵种禁行区、建筑占地或地图边界，请另选位置')
    points = [start]
    if mode == 'reverse_move':
        require(unit['unit_type'] != 'recon', 'MODE_UNAVAILABLE', '侦察无人机没有车辆倒车模式',422)
        require(not waypoints and math.dist(start,end) <= navigator.rules['reverse_limit_m']+.000001,
                'REVERSE_LIMIT', '倒车只允许 100 米内的单个直线目标')
        direction = math.degrees(math.atan2(end[0]-start[0],end[1]-start[1])) % 360
        heading = unit.get('heading_degrees',75 if unit['side']=='red' else 285)
        require(abs((direction-heading-180+180)%360-180) <= navigator.rules['reverse_angle_degrees'],
                'REVERSE_DIRECTION', '倒车目标须在车头后方 15 度范围内')
    for destination in [spatial.meters(value) for value in (waypoints or [])]+[end]:
        origin = points[-1]
        if unit['unit_type'] == 'recon' or mode == 'reverse_move':
            path = [origin,destination] if navigator.segment(origin,destination) is not None else None
        elif mode == 'fast_move':
            path = navigator.road_path(origin,destination)
        else:
            # 比较可验证直达与道路路线；缺少可用候选时执行完整局部搜索。
            direct = navigator.segment(origin,destination)
            road = navigator.road_path(origin, destination, required=False) if direct is None or math.dist(origin, destination) > 150 else None
            candidates = ([([origin,destination],direct)] if direct is not None else [])
            if road is not None:
                candidates.append((road,navigator.segments(road)))
            path = min(candidates,key=lambda candidate:(sum(piece['length_m']/piece['speed_m_per_step'] for piece in candidate[1]),
                sum(piece['length_m']*piece['energy_per_m'] for piece in candidate[1]),candidate[0]))[0] if candidates else navigator.grid_path(origin,destination)
        require(path is not None, 'ROUTE_UNAVAILABLE', '没有符合该兵种地表、坡度或宽度限制的完整路线')
        points.extend(path[1:])
    segments = navigator.segments(points)
    require(segments is not None, 'ROUTE_UNAVAILABLE', '路线接入或中间路段不可通行')
    energy = sum(piece['length_m']*piece['energy_per_m'] for piece in segments)
    available = unit.get('movement_test_energy',unit.get('energy',0)) if state['lifecycle']['phase']=='preparing' else unit.get('energy',0)
    require(energy <= available+.000001, 'MOVEMENT_ENERGY_INSUFFICIENT', '当前能源不足以完成整条路线，请缩短目标或重置测试能源')
    return dict(route_id=sha256(dict(unit_id=unit['unit_id'],start=start,target=target,mode=mode,points=points,
                                    map=navigator.meta['grid_sha256'],profile=navigator.rules)),
                unit_id=unit['unit_id'], points=[list(point) for point in points], segments=segments, segment_index=0,
                distance_m=round(sum(piece['length_m'] for piece in segments),6), traveled_m=0,
                estimated_steps=sum(piece['length_m']/piece['speed_m_per_step'] for piece in segments),
                estimated_energy=energy, movement_type='air' if unit['unit_type']=='recon' else 'ground',
                mode=mode,status='queued',test_only=True,deployment_test=state['lifecycle']['phase']=='preparing',
                movement_profile=deepcopy(navigator.rules),movement_map_sha256=navigator.meta['grid_sha256'],
                trace_sequence=0,last_trace=[])


def advance_unit(state, unit, active, deployment=False, distance_limit=None, time_fraction=1.0, energy_factor=1.0):
    """推进一份独立移动时间预算；部署试走只扣测试能源，不改变对局时钟。"""
    remaining = time_fraction
    current = spatial.meters(unit['position'])
    trace = [list(current)]
    energy_field = 'movement_test_energy' if deployment else 'energy'
    energy = unit.get(energy_field,unit.get('energy',0))
    if unit['durability'] <= 0:
        active['status']='blocked'; unit['status']='单位已经失效'; return
    moved = 0
    active['status']='moving'
    while remaining > 1e-10 and active['segment_index'] < len(active['segments']):
        piece = active['segments'][active['segment_index']]
        distance = math.dist(current,piece['end'])
        if distance < 1e-8:
            active['segment_index'] += 1; continue
        amount = min(distance,remaining*piece['speed_m_per_step'],energy/(piece['energy_per_m']*energy_factor) if piece['energy_per_m'] else math.inf,
                     distance_limit-moved if distance_limit is not None else math.inf)
        if amount <= 1e-9:
            if distance_limit is not None and moved >= distance_limit-1e-9:
                break
            active['status']='blocked'; unit['status']='移动能源耗尽'; break
        next_point = tuple(current[axis]+(piece['end'][axis]-current[axis])*amount/distance for axis in (0,1))
        radius = active['movement_profile']['unit_profiles'][unit['unit_type']]['radius_m']
        # Clip to the first swept-circle contact instead of rejecting the entire
        # minute's displacement when an obstacle is hundreds of metres ahead.
        safe_amount = amount
        if unit['unit_type'] != 'recon':
            direction = tuple((next_point[axis]-current[axis])/amount for axis in (0,1))
            for other in state['units']:
                if (other['unit_id']==unit['unit_id'] or other['unit_type']=='recon' or is_garrisoned(state,other)
                    or other['unit_id'] in active.get('formation_member_ids',())):
                    continue
                other_point=spatial.meters(other['position'])
                separation=radius+active['movement_profile']['unit_profiles'][other['unit_type']]['radius_m']+1
                offset=tuple(other_point[axis]-current[axis] for axis in (0,1))
                projection=sum(offset[axis]*direction[axis] for axis in (0,1))
                previous_distance=math.dist(current,other_point)
                if previous_distance < separation:
                    # Existing overlap may be resolved by moving away, never by
                    # crossing through the other unit to the opposite side.
                    if projection > 1e-9:
                        safe_amount=0
                    continue
                if projection <= 0:
                    continue
                perpendicular_squared=max(0,previous_distance**2-projection**2)
                if perpendicular_squared >= separation**2:
                    continue
                contact=projection-math.sqrt(separation**2-perpendicular_squared)
                safe_amount=min(safe_amount,max(0,contact-1e-4))
        blocked = safe_amount < amount-1e-9
        amount = safe_amount
        if amount > 1e-9:
            next_point=tuple(current[axis]+(piece['end'][axis]-current[axis])*amount/distance for axis in (0,1))
        else:
            active['status']='waiting'; unit['status']='前方受阻，等待通行'; break
        if active['mode'] != 'reverse_move':
            unit['heading_degrees']=round(math.degrees(math.atan2(next_point[0]-current[0],next_point[1]-current[1]))%360,6)
        current=next_point; trace.append(list(current))
        moved += amount; energy -= amount*piece['energy_per_m']*energy_factor; remaining -= amount/piece['speed_m_per_step']
        if blocked:
            active['status']='waiting'; unit['status']='前方受阻，等待通行'; break
        if amount >= distance-1e-8:
            active['segment_index'] += 1
    unit['position']=spatial.business(current)
    unit[energy_field]=round(max(0,energy),6)
    active['traveled_m']=round(active['traveled_m']+moved,6)
    active['last_trace']=trace; active['trace_sequence']+=1
    active['waiting_steps']=0 if moved else active.get('waiting_steps',0)+1
    if active['segment_index'] == len(active['segments']) or active['distance_m']-active['traveled_m'] <= 0.000001:
        active['segment_index']=len(active['segments'])
        active['traveled_m']=active['distance_m']
        unit['position']=spatial.business(tuple(active['points'][-1]))
        active['status']='arrived'; unit['status']='部署试走已到达' if deployment else '移动已到达'
    elif active['status'] not in ('waiting','blocked'):
        active['status']='moving'; unit['status']='部署试走中' if deployment else '沿规则路线移动'
    if deployment:
        unit['movement_test_steps']=unit.get('movement_test_steps',0)+1


def transfer_test_energy(state, actor, source_id, target_id):
    """在开局准备的原单位之间交接一笔部署试走能源。"""
    require(state['lifecycle']['phase'] == 'preparing', 'PHASE_CONFLICT', '只能在开局准备阶段交接测试能源')
    require(actor in ('red', 'blue'), 'SIDE_REQUIRED', '请使用红方或蓝方席位', 403)
    require(source_id != target_id, 'TEST_TRANSFER_SAME_UNIT', '请为供方和接收方选择不同单位', 422)
    own = {unit['unit_id']: unit for unit in state['units'] if unit['side'] == actor}
    source, target = own.get(source_id), own.get(target_id)
    require(source is not None and target is not None, 'UNIT_NOT_FOUND', '单位不存在或无权操作', 404)
    require(source['unit_type'] == 'support', 'TEST_TRANSFER_SUPPORT_REQUIRED', '供方必须是本方保障车', 422)
    for unit in (source, target):
        require(unit.get('position') and unit.get('durability', 0) > 0 and unit.get('energy') is not None
                and not is_garrisoned(state, unit), 'TEST_TRANSFER_UNIT_UNAVAILABLE', '双方单位须已经部署在地图上')
    require(not any(route['unit_id'] in (source_id, target_id) and route['status'] in ('queued', 'moving', 'waiting')
                    for route in state['routes']), 'TEST_TRANSFER_UNITS_MOVING', '请先停止双方的部署试走')

    source_before = source.get('movement_test_energy', source['energy'])
    target_before = target.get('movement_test_energy', target['energy'])
    space = round(max(0, target['energy'] - target_before), 6)
    require(space > 0, 'TEST_TRANSFER_TARGET_FULL', '接收单位的测试能源已满，可先用兵种移动测试消耗一部分')
    amount = round(min(source_before, space), 6)
    require(amount > 0, 'TEST_TRANSFER_EMPTY_SOURCE', '保障车的测试能源已耗尽')
    source_after = round(source_before - amount, 6)
    target_after = round(target_before + amount, 6)
    source['movement_test_energy'] = source_after
    target['movement_test_energy'] = target_after
    return dict(source_id=source_id, target_id=target_id, amount=amount,
                source_before=source_before, source_after=source_after,
                target_before=target_before, target_after=target_after)


def order(state, actor, payload, formation_member_ids=None):
    """统一处理部署与开局后的模式移动，权限和阶段均由服务端判断。"""
    require('spatial_profile' in state['manifest'],'SPATIAL_TEST_REQUIRED','此局未启用空间测试')
    require(state['lifecycle']['phase'] in ('preparing','paused','running'),'PHASE_CONFLICT','当前阶段不能安排移动')
    unit=next((value for value in state['units'] if value['unit_id']==payload['unit_id'] and (actor=='host' or value['side']==actor)),None)
    require(unit is not None,'UNIT_NOT_FOUND','单位不存在或无权操作',404)
    require(unit.get('durability') is not None and unit.get('energy') is not None,
            'PREPARATION_REQUIRED','请先完成兵营与编制资源配置')
    require(unit['durability']>0,'UNIT_UNAVAILABLE','单位已经失效')
    mode=payload['mode']
    if mode in ('stop_move','reset_test_energy'):
        if mode=='reset_test_energy':
            require(state['lifecycle']['phase']=='preparing','PHASE_CONFLICT','只有部署阶段可以重置试走能源')
            unit['movement_test_energy']=unit.get('energy',0); unit['movement_test_steps']=0
        state['routes']=[route for route in state['routes'] if route['unit_id']!=unit['unit_id']]
        unit['status']='部署试走已停止' if state['lifecycle']['phase']=='preparing' else '移动已停止'
        return unit
    target=payload.get('position')
    if mode=='deploy_start':
        require(state['lifecycle']['phase']=='preparing','PHASE_CONFLICT','只有部署阶段可以设置试走起点')
        require(target is not None,'TARGET_REQUIRED','请选择试走起点',422)
        navigator=Navigator(state,unit,'move')
        require(navigator.clear(spatial.meters(target)),'TARGET_IMPASSABLE','试走起点位于该兵种禁行区，请重新选择')
        state['routes']=[route for route in state['routes'] if route['unit_id']!=unit['unit_id']]
        unit['position']=spatial.business(spatial.meters(target)); unit['status']='部署试走起点已设置'
        unit['movement_departed']=True
        state['lifecycle']['ready'][unit['side']]=False; reset_plan(state,unit['side'])
        return unit
    if mode=='return_to_barracks':
        camp=next((value for value in state['camps'] if value['camp_id']==unit.get('camp_id') and value.get('position')),None)
        require(camp is not None,'CAMP_REQUIRED','没有有效的所属兵营接近点')
        center=spatial.meters(camp['position'])
        target=spatial.business((center[0],center[1]+camp.get('half_extent_m',30)+10))
        mode='move'
    require(target is not None,'TARGET_REQUIRED','请选择移动目标',422)
    candidate=deepcopy(unit)
    waypoints=list(payload.get('waypoints') or [])
    departing=is_garrisoned(state,unit)
    if departing:
        require(mode!='reverse_move','MODE_UNAVAILABLE','单位尚在兵营内，请先用普通或快速移动出营')
        camp=next(value for value in state['camps'] if value['camp_id']==unit['camp_id'])
        center=spatial.meters(camp['position'])
        candidate['position']=spatial.business(center)
        waypoints.insert(0,spatial.business((center[0],center[1]+camp.get('half_extent_m',30)+10)))
    active=plan(state,candidate,target,mode,waypoints)
    if formation_member_ids:
        active['formation_member_ids']=formation_member_ids
    if departing:
        unit['position']=candidate['position']
    unit['movement_departed']=True
    state['routes']=[route for route in state['routes'] if route['unit_id']!=unit['unit_id']]+[active]
    unit['status']='部署试走已排队' if active['deployment_test'] else '规则路线已排队'
    if active['deployment_test']:
        state['lifecycle']['ready'][unit['side']]=False
        reset_plan(state,unit['side'])
        advance_unit(state,unit,active,deployment=True)
    return unit


def route_prefix(active, distance):
    """沿已校验路线截取纵队成员的终点与分段，不重新猜测地形通行。"""
    remaining = distance
    segments = []
    for original in active['segments']:
        if remaining <= 1e-8:
            break
        piece = deepcopy(original)
        if piece['length_m'] > remaining:
            ratio = remaining / piece['length_m']
            piece['end'] = [piece['start'][axis] + (piece['end'][axis] - piece['start'][axis]) * ratio for axis in (0, 1)]
            piece['length_m'] = remaining
        segments.append(piece)
        remaining -= piece['length_m']
    points = [list(active['points'][0])]
    remaining = distance
    for start, end in zip(active['points'], active['points'][1:]):
        length = math.dist(start, end)
        if remaining >= length - 1e-8:
            points.append(list(end))
            remaining -= length
        else:
            ratio = remaining / length
            points.append([start[axis] + (end[axis] - start[axis]) * ratio for axis in (0, 1)])
            break
    return segments, points


def advance_formation(state, actor, leader_id, initial=False):
    """按路线前后间距推进整支部署纵队，每个成员分别记录位置与测试能源。"""
    require(state['lifecycle']['phase']=='preparing','PHASE_CONFLICT','集群试走仅允许在部署阶段使用')
    active_routes = sorted((route for route in state['routes'] if route.get('formation_leader_id')==leader_id),
                           key=lambda route:route['formation_slot'])
    require(active_routes and active_routes[0]['formation_slot']==0,'TEST_ROUTE_REQUIRED','没有待推进的集群试走路线')
    units = {unit['unit_id']:unit for unit in state['units']}
    leader = units[active_routes[0]['unit_id']]
    require(actor=='host' or leader['side']==actor,'ROLE_FORBIDDEN','只能操作本方集群',403)
    require(any(route['status'] in ('queued','moving','waiting') for route in active_routes),
            'TEST_ROUTE_REQUIRED','集群试走已经完成或停止')
    if not initial and active_routes[0]['status'] in ('queued','moving','waiting'):
        advance_unit(state,leader,active_routes[0],deployment=True)
    leader_progress = active_routes[0]['traveled_m']
    for active in active_routes[1:]:
        if active['status'] not in ('queued','moving','waiting'):
            continue
        unit = units[active['unit_id']]
        allowed = min(active['distance_m'], max(0,active['join_distance_m']+leader_progress
                                               -active['formation_slot']*active['formation_gap_m']))-active['traveled_m']
        if allowed <= 1e-8:
            continue
        advance_unit(state,unit,active,deployment=True,distance_limit=allowed)
        if active['traveled_m'] > 1e-8:
            unit['movement_departed']=True
    return leader, len(active_routes)


def order_formation(state, actor, payload):
    """以同兵营同兵种单位组成纵队，一次目标命令为每辆生成独立试走进度。"""
    require(state['lifecycle']['phase']=='preparing','PHASE_CONFLICT','集群试走仅允许在部署阶段使用')
    anchor = next((unit for unit in state['units'] if unit['unit_id']==payload['unit_id']
                   and (actor=='host' or unit['side']==actor)),None)
    require(anchor is not None,'UNIT_NOT_FOUND','单位不存在或无权操作',404)
    require(anchor.get('camp_id'),'CAMP_REQUIRED','集群单位须归属同一兵营')
    members = sorted((unit for unit in state['units'] if unit['side']==anchor['side']
                      and unit['unit_type']==anchor['unit_type'] and unit.get('camp_id')==anchor['camp_id']),
                     key=lambda unit:unit['unit_id'])
    if len(members)==1:
        return order(state,actor,payload),1
    mode = payload['mode']
    require(mode in ('move','fast_move','stop_move','return_to_barracks','reset_test_energy'),
            'MODE_UNAVAILABLE','该移动方式暂不支持集群试走',422)
    if mode in ('stop_move','reset_test_energy'):
        for member in members:
            order(state,actor,dict(payload,unit_id=member['unit_id']))
        return anchor,len(members)
    require(all(unit.get('durability',0)>0 and unit.get('energy') is not None for unit in members),
            'UNIT_UNAVAILABLE','集群中有单位缺少资源或已经失效')
    vanguard = anchor
    camp = next(item for item in state['camps'] if item['camp_id']==anchor['camp_id'])
    leader_start = deepcopy(camp['position'] if is_garrisoned(state,vanguard) else vanguard['position'])
    member_ids = [unit['unit_id'] for unit in members]
    order(state,actor,dict(payload,unit_id=vanguard['unit_id']),formation_member_ids=member_ids)
    leader_route = next(route for route in state['routes'] if route['unit_id']==vanguard['unit_id'])
    tail_clearance = camp.get('half_extent_m',30)+10 if any(is_garrisoned(state,unit) for unit in members if unit is not vanguard) else 0
    gap = min(35,(leader_route['distance_m']-tail_clearance)/(len(members)-1)) if len(members)>1 else 0
    require(len(members)==1 or gap>=8,'FORMATION_TARGET_TOO_CLOSE','目标距离不足，无法让全部单位排队出营')
    leader_route.update(formation_leader_id=anchor['unit_id'],formation_slot=0,formation_gap_m=gap,
                        join_distance_m=0)
    followers = [unit for unit in members if unit['unit_id']!=vanguard['unit_id']]
    for slot, follower in enumerate(followers,1):
        distance = leader_route['distance_m']-slot*gap
        prefix_segments,prefix_points = route_prefix(leader_route,distance)
        candidate = deepcopy(follower)
        departing = is_garrisoned(state,follower)
        if departing:
            candidate['position']=deepcopy(camp['position'])
        join = None
        if spatial.meters(candidate['position']) != spatial.meters(leader_start):
            join_waypoints = []
            if departing:
                center = spatial.meters(camp['position'])
                join_waypoints.append(spatial.business((center[0],center[1]+camp.get('half_extent_m',30)+10)))
            join = plan(state,candidate,leader_start,'move',join_waypoints)
        join_segments = join['segments'] if join else []
        segments = deepcopy(join_segments)+prefix_segments
        energy = sum(piece['length_m']*piece['energy_per_m'] for piece in segments)
        available = follower.get('movement_test_energy',follower.get('energy',0))
        require(energy<=available+.000001,'MOVEMENT_ENERGY_INSUFFICIENT',
                '集群中有单位的试走能源不足，请缩短目标或重置测试能源')
        points = (join['points'][:-1] if join else [])+prefix_points
        active = deepcopy(leader_route)
        active.update(unit_id=follower['unit_id'],route_id=sha256(dict(unit_id=follower['unit_id'],
            leader_route_id=leader_route['route_id'],slot=slot,start=candidate['position'])),
            points=points,segments=segments,segment_index=0,distance_m=round(sum(piece['length_m'] for piece in segments),6),
            traveled_m=0,estimated_steps=sum(piece['length_m']/piece['speed_m_per_step'] for piece in segments),
            estimated_energy=energy,status='queued',trace_sequence=0,last_trace=[],formation_leader_id=anchor['unit_id'],
            formation_slot=slot,formation_gap_m=gap,join_distance_m=sum(piece['length_m'] for piece in join_segments))
        if departing:
            follower['position']=deepcopy(camp['position'])
        state['routes']=[route for route in state['routes'] if route['unit_id']!=follower['unit_id']]+[active]
        follower['status']='集群部署试走已排队'
    advance_formation(state,actor,anchor['unit_id'],initial=True)
    return vanguard,len(members)
