"""正式地图执行缓存；不修改地图发布身份、通行判定及资源规则。"""

from collections import OrderedDict
from copy import copy
from functools import lru_cache
from fractions import Fraction
import heapq
import json
import math
from threading import RLock

from backend.fivepoint_geometry import distance
from backend.fivepoint_map_runtime import PublishedMapGeometry, footprint, subtract
from backend.fivepoint_parameters import UNIT_PROFILES
from backend.fivepoint_parameters import segment_cost as calculate_segment_cost
from backend.fivepoint_surfaces import SurfaceIndex


segment_cost = lru_cache(maxsize=32768)(calculate_segment_cost)
_NAMESPACES = OrderedDict()
_LOCK = RLock()


class BoundedCache:
    """缓存确定性查询，限制条数并串行保护同一地图的缓存填充。"""

    def __init__(self, capacity):
        """记录容量上限，不缓存动态单位碰撞或结算结果。"""
        self.capacity, self.values, self.lock = capacity, OrderedDict(), RLock()

    def resolve(self, key, calculate):
        """命中时复用包括不可达在内的结果，未命中才执行原几何计算。"""
        with self.lock:
            if key in self.values:
                self.values.move_to_end(key)
                return self.values[key]
            value = calculate()
            self.values[key] = value
            if len(self.values) > self.capacity:
                self.values.popitem(last=False)
            return value


class FaceBoundsIndex:
    """复用静态面的水平外框，查询只排除与占地分离的面。"""

    def __init__(self, buckets, corners):
        """保存原分桶及按编号取顶点的方法，按需索引访问过的空间桶。"""
        self.buckets, self.corners = buckets, corners
        self.cells = BoundedCache(512)

    def _cell_faces(self, cell):
        """为一个空间桶中的实体面预计算水平边界，并保留原始面编号。"""
        bounds = []
        for identity in self.buckets.get(cell, ()):
            first, middle, last = self.corners(identity)
            bounds.append((identity, min(first[0], middle[0], last[0]), max(first[0], middle[0], last[0]),
                           min(first[2], middle[2], last[2]), max(first[2], middle[2], last[2])))
        return bounds

    def query(self, cells, lower, upper):
        """按原顺序返回与占地外框相交的面，边界接触和零宽墙也交给原检查。"""
        identities = set()
        for cell in cells:
            faces = self.cells.resolve(cell, lambda: self._cell_faces(cell))
            identities.update(identity for identity, west, east, south, north in faces
                              if east >= lower[0] and west <= upper[0] and north >= lower[1] and south <= upper[1])
        return sorted(identities)


class FootprintSurfaces(SurfaceIndex):
    """仅供占地裁剪查找支撑三角面，保持原有候选顺序。"""

    def _candidates(self, lower, upper):
        """相离的支撑面无法裁剪出交集，边界相接仍执行精确裁剪。"""
        return [self.triangles[identity] for identity in self.bounds.query(self._cells(lower, upper), lower, upper)]


class FootprintGeometry(PublishedMapGeometry):
    """沿用完整占地裁剪，只提前排除平面包围盒分离的静态实体。"""

    def _solid_candidates(self, lower, upper):
        """使用实体面外框筛选占地候选，保留零宽墙及与边界接触的实体。"""
        cells = self.surfaces._cells(lower, upper)
        return [self.solid_faces[identity] for identity in self.solid_bounds.query(cells, lower, upper)]


class CachedPublishedMapGeometry(PublishedMapGeometry):
    """隔离地图、兵营和服务锚点，跨规则步复用静态查询。"""

    def _camp_passage_view(self, side):
        """移动时仅将对方营区作为障碍，其他查询继续使用完整营区名单。"""
        if side is None:
            return self
        blocking_camps = [camp for camp in self.camps if camp.get('side') != side]
        if len(blocking_camps) == len(self.camps):
            return self
        geometry = copy(self)
        geometry.camps = blocking_camps
        return geometry


    def _zone_bounds(self, side):
        """按发布顺序预计算本方部署区和通行区的包围盒。"""
        zones = [zone for zone in self.semantics['deployment_regions'] if zone['side'] == side]
        bounds = []
        for zone in zones + self.semantics['corridors']:
            polygon = zone['polygon']
            horizontal, depth = zip(*polygon)
            bounds.append((min(horizontal), max(horizontal), min(depth), max(depth), polygon))
        return bounds

    def _authorized(self, polygon, side):
        """先排除与占地包围盒分离的区域，再按发布顺序精确裁剪其余区域。"""
        horizontal, depth = zip(*polygon)
        left, right = min(horizontal), max(horizontal)
        bottom, top = min(depth), max(depth)
        pending = [polygon]
        bounds = self._shared['zones'].resolve(side, lambda: self._zone_bounds(side))
        for west, east, south, north, mask in bounds:
            if east < left or right < west or north < bottom or top < south:
                continue
            pending = [piece for remaining in pending for piece in subtract(remaining, mask)[0]]
            if not pending:
                return True
        return False

    def trace(self, start, end, kind, side, *, authorized=True, block_camps=True, diagnostics=None):
        """按方向、阵营及通行选项分别缓存扫掠；诊断请求始终执行原检查。"""
        if diagnostics is not None:
            geometry = self._camp_passage_view(side) if block_camps else self
            return PublishedMapGeometry.trace(geometry, start, end, kind, side, authorized=authorized,
                                              block_camps=block_camps, diagnostics=diagnostics)
        key = (tuple(start), tuple(end), kind, side, authorized, block_camps)
        def calculate():
            # 长连线先检查中段的完整占地，失败时省去前半段的逐段地形裁剪。
            if authorized and math.dist(start, end) > 256:
                count = math.ceil(float(distance(start, end)) / 64)
                middle = count // 2
                first = tuple(left + (right - left) * middle / count for left, right in zip(start, end))
                last = tuple(left + (right - left) * (middle + 1) / count for left, right in zip(start, end))
                # 恰在分块阈值的浮点接缝仍由原执行器递归决定最终占地。
                if float(distance(first, last)) <= 64:
                    swept = footprint(first, last, UNIT_PROFILES[kind]['radius'] + 1)
                    if not self._authorized(swept, side):
                        return None
            geometry = self._camp_passage_view(side) if block_camps else self
            return PublishedMapGeometry.trace(geometry, start, end, kind, side, authorized=authorized,
                                              block_camps=block_camps)
        return self._shared['trace'].resolve(key, calculate)

    def edge(self, identity, kind, side=None):
        """按阵营缓存道路通行结果，同一营区对双方的通行权限不同。"""
        return self._shared['edge'].resolve(
            (identity, kind, side),
            lambda: PublishedMapGeometry.edge(self._camp_passage_view(side), identity, kind))

    def passage_cost(self, identity, kind, passage):
        """精确累计固定道路成本，正反方向沿用原执行器相同的坡度成本。"""
        def calculate():
            """仅合并原成本，不使用浮点近似或改变路径优先级。"""
            costs = [segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross']) for item in passage]
            return dict(seconds=sum((item['seconds'] for item in costs), Fraction(0)),
                        energy=sum((item['energy'] for item in costs), Fraction(0)))
        return self._shared['cost'].resolve((identity, kind), calculate)

    def service_energy_cost(self, unit, own_view):
        """按实际服务兵营集合隔离返航成本，保留原能源守卫全部判断。"""
        original = super().service_energy_cost
        camps = json.dumps(own_view.get('camps', []), sort_keys=True, separators=(',', ':'))
        key = (tuple(unit['position']['xy']), unit['side'], unit['unit_type'], unit.get('flight'), camps)
        def calculate():
            """原执行器的局部缓存不得混用不同服务兵营集合。"""
            self.service_cache = {}
            if unit['unit_type'] not in ('ground', 'support') or len(self.service_anchors) < 2:
                return original(unit, own_view)
            camps_by_id = {camp['camp_id']: camp for camp in own_view.get('camps', [])}
            if any(self.can_service(camp, unit) for camp in camps_by_id.values()):
                return Fraction(0)
            origin = tuple(float(Fraction(str(value))) for value in unit['position']['xy'])
            candidates = []
            for anchor in self.service_anchors:
                camp = camps_by_id.get(anchor['camp_id'])
                if camp is not None and distance(anchor['xy'], camp['position']['xy']) <= 100:
                    radius = math.dist(origin, anchor['xy'])
                    candidates.append((radius, tuple(anchor['xy'])))
            best = None
            rate = UNIT_PROFILES[unit['unit_type']]['cost']
            for radius, endpoint in sorted(candidates):
                # 最快地表上的直线距离给出能耗下界，保留毫米舍入余量。
                if best is not None and radius - .001 > float(best * 1000 / rate):
                    break
                route = self.route(origin, endpoint, unit['unit_type'], unit['side'])
                if route is not None:
                    energy = sum((segment_cost(unit['unit_type'], item['terrain'], item['length'],
                                               item['longitudinal'], item['cross'])['energy'] for item in route), Fraction(0))
                    best = energy if best is None else min(best, energy)
            return best
        return self._shared['service'].resolve(key, calculate)

    def movement_route(self, unit, destination, cursor):
        """从已确认的端点接回冻结路线，地图和任务改变时从实际位置重新规划。"""
        here = tuple(float(Fraction(str(value))) for value in unit['position']['xy'])
        goal = tuple(float(Fraction(str(value))) for value in destination['xy'])
        kind, side = unit['unit_type'], unit['side']
        source, index, prefix_size = here, 0, 1
        segments = None
        if (cursor and cursor['position'] == unit['position'] and cursor['destination'] == destination
                and cursor['map_hash'] == self.map_hash):
            original = [part for part in self.route(tuple(cursor['source']), goal, kind, side) or []
                        if float(part['length']) > 0]
            index = cursor['index']
            if original and 0 <= index < len(original):
                waypoint = original[index]['end']
                prefix = [] if here == tuple(waypoint) else self.trace(here, waypoint, kind, side)
                if prefix is not None:
                    source = tuple(cursor['source'])
                    prefix = [part for part in prefix if float(part['length']) > 0]
                    prefix_size = len(prefix)
                    segments = prefix + original[index + 1:]
        if segments is None:
            source, index, prefix_size = here, 0, 1
            route = self.route(here, goal, kind, side)
            segments = None if route is None else [part for part in route if float(part['length']) > 0]
        # 此副本只用于本次移动；能源守卫及其他单位始终查询自己的路线。
        movement = copy(self)
        movement._selected_route = ((here, goal, kind, side), segments)
        checkpoint = dict(source=list(source), index=index, destination=destination, map_hash=self.map_hash)
        return movement, checkpoint, prefix_size

    def route(self, start, end, kind, side):
        """在同一冻结地图中跨步复用路线，按方向、兵种及阵营隔离。"""
        key = (tuple(start), tuple(end), kind, side)
        selected = getattr(self, '_selected_route', None)
        if selected is not None and selected[0] == key:
            return selected[1]
        return self._shared['route'].resolve(key, lambda: self._route(start, end, kind, side))

    def _connections(self, point, kind, side):
        """在同一地图与部署下复用精确坐标对应的连接，空结果也可复用。"""
        key = (tuple(point), kind, side)
        return self._shared['connections'].resolve(key, lambda: self._find_connections(point, kind, side))

    def _find_connections(self, point, kind, side):
        """按原有顺序查找并核验该端点的所有候选连接。"""
        return {identity: segments for identity in self._candidate_ids(point, side)
                if (segments := self.trace(point, self.nodes[identity]['xy'], kind, side)) is not None}

    def _candidate_ids(self, point, side):
        """复用相同坐标的静态候选编号，几何连通性仍按方向分别核验。"""
        return self._shared['candidates'].resolve((tuple(point), side), lambda: self._find_candidate_ids(point, side))

    def _find_candidate_ids(self, point, side):
        """按距离、区域和邻近边收集候选，保持确定性次序。"""
        nearest = sorted(self.nodes.values(), key=lambda node: (math.dist(point, node['xy']), node['id']))[:12]
        identities = {node['id'] for node in nearest}
        zones = [zone['polygon'] for zone in self.semantics['deployment_regions']
                 if zone['side'] == side and self._inside(point, zone['polygon'])]
        identities.update(node['id'] for node in self.nodes.values() if any(self._inside(node['xy'], zone) for zone in zones))
        for edge in self.edges.values():
            first, last = self.nodes[edge['start']]['xy'], self.nodes[edge['end']]['xy']
            delta = tuple(right - left for left, right in zip(first, last))
            squared = sum(value * value for value in delta)
            ratio = max(0, min(1, sum((value - left) * direction for value, left, direction in zip(point, first, delta)) / squared)) if squared else 0
            if sum((value - left - direction * ratio) ** 2 for value, left, direction in zip(point, first, delta)) <= 24 ** 2:
                identities.update((edge['start'], edge['end']))
        return tuple(sorted(identities))

    def _route(self, start, end, kind, side):
        """保持原寻路次序及精确分数成本，只复用静态边的累计成本。"""
        cache_key = (tuple(start), tuple(end), kind, side)
        if cache_key in self.route_cache:
            return self.route_cache[cache_key]

        def completed(value):
            if len(self.route_cache) >= 512:
                self.route_cache.pop(next(iter(self.route_cache)))
            self.route_cache[cache_key] = value
            return value

        direct = self.trace(start, end, kind, side)
        end_candidates = frozenset(self._candidate_ids(end, side))
        queue = []
        if direct is None:
            start_connections = self._connections(start, kind, side).items()
        else:
            costs = [segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross']) for item in direct]
            travel_time = sum(item['seconds'] for item in costs)
            heapq.heappush(queue, (travel_time, sum(item['energy'] for item in costs), (), '\uffffgoal', direct))
            # 最快地表系数为一。即使全程在最快地表，绕经节点仍较慢时无需裁剪其接入段。
            # 毫米余量保留接缝舍入及等成本候选，最终并列顺序仍由原优先队列决定。
            limit = float(travel_time * UNIT_PROFILES[kind]['speed'] / 60) + .001
            candidates = (identity for identity in self._candidate_ids(start, side)
                          if math.dist(start, self.nodes[identity]['xy']) + math.dist(self.nodes[identity]['xy'], end) <= limit)
            start_connections = ((identity, segments) for identity in candidates
                                 if (segments := self.trace(start, self.nodes[identity]['xy'], kind, side)) is not None)
        for identity, segments in start_connections:
            costs = [segment_cost(kind, segment['terrain'], segment['length'], segment['longitudinal'], segment['cross']) for segment in segments]
            heapq.heappush(queue, (sum(item['seconds'] for item in costs), sum(item['energy'] for item in costs), (identity,), identity, segments))
        visited = set()
        while queue:
            elapsed, energy, path, identity, segments = heapq.heappop(queue)
            if identity == '\uffffgoal':
                return completed(segments)
            if identity in visited:
                continue
            visited.add(identity)
            # 搜索实际到达候选节点后，才核验它与终点的双向连接。
            if identity in end_candidates and self.trace(end, self.nodes[identity]['xy'], kind, side) is not None:
                final = self.trace(self.nodes[identity]['xy'], end, kind, side)
                if final is not None:
                    costs = [segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross']) for item in final]
                    heapq.heappush(queue, (elapsed + sum(item['seconds'] for item in costs), energy + sum(item['energy'] for item in costs),
                                          path + ('goal',), '\uffffgoal', segments + final))
            for target, edge_id in sorted(self.graph[identity]):
                if target in visited:
                    continue
                passage = self.edge(edge_id, kind, side)
                if passage is None:
                    continue
                if self.edges[edge_id]['start'] != identity:
                    passage = [dict(item, start=item['end'], end=item['start']) for item in reversed(passage)]
                costs = [self.passage_cost(edge_id, kind, passage)]
                heapq.heappush(queue, (elapsed + sum(item['seconds'] for item in costs), energy + sum(item['energy'] for item in costs),
                                      path + (edge_id,), target, segments + passage))
        return completed(None)


def cached_geometry(geometry):
    """包装已验收几何；缓存身份同时包含发布实例、地图、兵营和服务锚点。"""
    if type(geometry) is not PublishedMapGeometry:
        return geometry
    key = (geometry.map_hash, id(geometry.surfaces),
           json.dumps(geometry.camps, sort_keys=True, separators=(',', ':')),
           json.dumps(geometry.service_anchors, sort_keys=True, separators=(',', ':')))
    with _LOCK:
        if key not in _NAMESPACES:
            _NAMESPACES[key] = dict(trace=BoundedCache(2048), edge=BoundedCache(4096),
                                    cost=BoundedCache(4096), service=BoundedCache(512), route=BoundedCache(512),
                                    connections=BoundedCache(128), candidates=BoundedCache(256), zones=BoundedCache(2))
            if len(_NAMESPACES) > 4:
                _NAMESPACES.popitem(last=False)
        _NAMESPACES.move_to_end(key)
        shared = _NAMESPACES[key]
    result = copy(geometry)
    result.__class__ = CachedPublishedMapGeometry
    result._shared = shared
    # 分层地表采样和其他几何查询继续使用原索引；只替换占地裁剪使用的候选集合。
    if type(geometry.surfaces) is SurfaceIndex:
        footprints = copy(geometry)
        footprints.__class__ = FootprintGeometry
        footprints.surfaces = copy(geometry.surfaces)
        footprints.surfaces.__class__ = FootprintSurfaces
        with _LOCK:
            if 'surface_bounds' not in shared:
                triangles = geometry.surfaces.triangles
                shared['surface_bounds'] = FaceBoundsIndex(geometry.surfaces.buckets, lambda identity: triangles[identity]['corners'])
                shared['solid_bounds'] = FaceBoundsIndex(geometry.solid_buckets, geometry.solid_faces.__getitem__)
        footprints.surfaces.bounds = shared['surface_bounds']
        footprints.solid_bounds = shared['solid_bounds']
        result.covered = footprints.covered
    result.route_cache = {}
    result.service_cache = {}
    return result
