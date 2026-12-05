"""冻结地图的三角面适配器；规则占地、射线及路径不读取旧测试网格。"""

from copy import deepcopy
from fractions import Fraction
import heapq
import json
import math

from backend.fivepoint_geometry import RuleGeometry, distance, union_length
from backend.fivepoint_parameters import UNIT_PROFILES, TERRAIN_FACTORS, number, require, segment_cost
from backend.fivepoint_routes import integrate
from backend.fivepoint_surfaces import SurfaceIndex, _interval


def area(polygon):
    """返回凸多边形的有向面积。"""
    if not polygon:
        return 0
    origin = polygon[0]
    shifted = [(point[0] - origin[0], point[1] - origin[1]) for point in polygon]
    return math.fsum(first[0] * last[1] - last[0] * first[1]
                     for first, last in zip(shifted, shifted[1:] + shifted[:1])) / 2


def positive_area(polygon):
    """剔除浮点裁剪产生的零宽残片；误差界来自坐标ULP，不使用厘米容差填补缺口。"""
    if len(polygon) < 3:
        return False
    scale = max(1, *(abs(value) for point in polygon for value in point))
    perimeter = math.fsum(math.dist(first, last) for first, last in zip(polygon, polygon[1:] + polygon[:1]))
    return abs(area(polygon)) > max(1e-12, math.ulp(scale) * perimeter * 8)


def clip(polygon, first, last, inside=True):
    """按有向边裁剪凸多边形，保留完整占地而非仅测试若干采样点。"""
    def signed(point):
        return ((last[0] - first[0]) * (point[1] - first[1])
                - (last[1] - first[1]) * (point[0] - first[0])) * (1 if inside else -1)

    result = []
    for origin, destination in zip(polygon, polygon[1:] + polygon[:1]):
        initial, final = signed(origin), signed(destination)
        if initial >= 0:
            result.append(origin)
        if (initial < 0 <= final) or (final < 0 <= initial):
            ratio = initial / (initial - final)
            result.append(tuple(left + (right - left) * ratio for left, right in zip(origin, destination)))
    return result


def subtract(polygon, mask):
    """返回凸遮罩外的完整多边形片段及交集，保留薄障碍和细小支撑缺口。"""
    if area(mask) < 0:
        mask = list(reversed(mask))
    if any(max(point[index] for point in polygon) < min(point[index] for point in mask)
           or max(point[index] for point in mask) < min(point[index] for point in polygon) for index in (0, 1)):
        return [polygon], []
    overlap = polygon
    for first, last in zip(mask, mask[1:] + mask[:1]):
        overlap = clip(overlap, first, last)
        if not positive_area(overlap):
            return [polygon], []
    remainder, outside = polygon, []
    for first, last in zip(mask, mask[1:] + mask[:1]):
        if len(remainder) < 3:
            break
        rejected = clip(remainder, first, last, False)
        if positive_area(rejected):
            outside.append(rejected)
        remainder = clip(remainder, first, last)
    return outside, remainder


def hull(points):
    """构造确定性凸包，用于整段扫掠占地。"""
    ordered = sorted(set(points))

    def cross(first, middle, last):
        return ((middle[0] - first[0]) * (last[1] - first[1])
                - (middle[1] - first[1]) * (last[0] - first[0]))

    chains = []
    for candidates in (ordered, list(reversed(ordered))):
        chain = []
        for point in candidates:
            while len(chain) >= 2 and cross(chain[-2], chain[-1], point) <= 0:
                chain.pop()
            chain.append(point)
        chains.extend(chain[:-1])
    return chains


def footprint(start, end, radius):
    """用外接64边形覆盖圆形及胶囊扫掠，占地误差向外且不足5毫米。

    Args:
        start: 起点米制平面坐标。
        end: 终点米制平面坐标，停驻时与起点相同。
        radius: 已包含规则安全余量的半径，最大为4米。

    Returns:
        覆盖完整圆盘或整段胶囊的凸多边形；不会通过内接采样放行障碍。
    """
    outer = radius / math.cos(math.pi / 64)
    return hull([(point[0] + outer * math.cos(index * math.tau / 64),
                  point[1] + outer * math.sin(index * math.tau / 64))
                 for point in (start, end) for index in range(64)])


def rectangle(center, half_width, half_length=None):
    """构造完整兵营或轴对齐部署区占地。"""
    half_length = half_width if half_length is None else half_length
    return [(center[0] - half_width, center[1] - half_length),
            (center[0] + half_width, center[1] - half_length),
            (center[0] + half_width, center[1] + half_length),
            (center[0] - half_width, center[1] + half_length)]


def intersects(first, second):
    """检查两个凸区域是否有非零面积交集。"""
    return positive_area(subtract(first, second)[1])


def near_segment(record, start, end, radius):
    """剔除长对角线包围盒内远离扫掠的面，仅加速候选检索，不放宽几何条件。"""
    corners = record['corners']
    if _interval(start, end, corners) is not None:
        return True

    def squared(point, first, last):
        delta = tuple(right - left for left, right in zip(first, last))
        denominator = sum(value * value for value in delta)
        ratio = max(0, min(1, sum((value - left) * direction for value, left, direction in zip(point, first, delta)) / denominator)) if denominator else 0
        return sum((value - left - direction * ratio) ** 2 for value, left, direction in zip(point, first, delta))

    polygon = [(point[0], point[2]) for point in corners]
    return (any(squared(point, start, end) <= radius ** 2 for point in polygon)
            or any(squared(point, first, last) <= radius ** 2 for point in (start, end)
                   for first, last in zip(polygon, polygon[1:] + polygon[:1])))


def ray_triangle(start, end, corners):
    """对整条三维射线执行三角面求交；不以离散射线采样替代薄墙检测。"""
    direction = tuple(last - first for first, last in zip(start, end))
    edge_first = tuple(last - first for first, last in zip(corners[0], corners[1]))
    edge_last = tuple(last - first for first, last in zip(corners[0], corners[2]))

    def cross(left, right):
        return (left[1] * right[2] - left[2] * right[1], left[2] * right[0] - left[0] * right[2],
                left[0] * right[1] - left[1] * right[0])

    def dot(left, right):
        return sum(first * last for first, last in zip(left, right))

    normal = cross(direction, edge_last)
    determinant = dot(edge_first, normal)
    offset = tuple(first - last for first, last in zip(start, corners[0]))
    if abs(determinant) < 1e-12:
        # 共面且投影相交时保守判为遮挡，不让沿墙射线穿透。
        face_normal = cross(edge_first, edge_last)
        if abs(dot(offset, face_normal)) > 1e-9 or not any(face_normal):
            return False
        dropped = max(range(3), key=lambda index: abs(face_normal[index]))
        axes = [index for index in range(3) if index != dropped]
        projected = [[point[axes[0]], 0, point[axes[1]]] for point in corners]
        return _interval(tuple(start[index] for index in axes), tuple(end[index] for index in axes), projected) is not None
    inverse = 1 / determinant
    first_weight = dot(offset, normal) * inverse
    if not 0 <= first_weight <= 1:
        return False
    second_normal = cross(offset, edge_first)
    second_weight = dot(direction, second_normal) * inverse
    if second_weight < 0 or first_weight + second_weight > 1:
        return False
    ratio = dot(edge_last, second_normal) * inverse
    return 0 < ratio < 1


def support_seams(pieces, index):
    """核对完整占地内相接支撑片的公共边高差，防止中心连续而轮廓跨越断层。"""
    lines = {}
    for polygon, record in pieces:
        for first, last in zip(polygon, polygon[1:] + polygon[:1]):
            delta = tuple(right - left for left, right in zip(first, last))
            length = math.hypot(*delta)
            if length <= 1e-10:
                continue
            direction = tuple(value / length for value in delta)
            if direction[0] < 0 or (direction[0] == 0 and direction[1] < 0):
                direction = tuple(-value for value in direction)
            normal = (-direction[1], direction[0])
            key = (round(normal[0], 7), round(normal[1], 7),
                   round(sum(value * component for value, component in zip(first, normal)), 7))
            interval = sorted(sum(value * component for value, component in zip(point, direction)) for point in (first, last))
            for other_interval, other_record in lines.get(key, []):
                lower, upper = max(interval[0], other_interval[0]), min(interval[1], other_interval[1])
                if upper - lower <= 1e-9 or record is other_record:
                    continue
                origin = sum(value * component for value, component in zip(first, direction))
                for along in (lower, upper):
                    point = tuple(value + component * (along - origin) for value, component in zip(first, direction))
                    gap = abs(index._height(record, point) - index._height(other_record, point))
                    if gap > .01:
                        return dict(code='SURFACE_DISCONTINUITY', xy=point, height_gap_m=gap)
            lines.setdefault(key, []).append((interval, record))
    return None


class PublishedMapGeometry(RuleGeometry):
    """仅消费发布器编译的明确地表、走廊、林区和实际三角面。"""

    def __init__(self, definition, geometry, semantics, map_hash):
        """建立运行时索引，未知材质不会继承底层开阔地权限。"""
        self.definition, self.semantics, self.map_hash = definition, semantics, map_hash
        self.parts = {part['name']: part for part in geometry['parts']}
        self.annotations = {item['part_id']: item for item in semantics['support_layers']}
        self.surfaces = SurfaceIndex([self.parts[identity] for identity in self.annotations])
        self.records = {(record['part'], record['triangle']): record for record in self.surfaces.triangles}
        for record in self.surfaces.triangles:
            part = self.parts[record['part']]
            parents = part.get('support_triangles')
            if parents is None:
                continue
            require(type(parents) is list and len(parents) == len(part['triangles']) // 3,
                    'FIVEPOINT_SUPPORT_INVALID', '修复地表的共同支撑面索引不完整')
            identity = parents[record['triangle']]
            parent = self.records.get(('rule_ground_open', identity)) if type(identity) is int else None
            require(parent is not None and all(abs(point[1] - self.surfaces._height(parent, (point[0], point[2]))) <= 1e-7
                                               for point in record['corners']),
                    'FIVEPOINT_SUPPORT_INVALID', '地表顶点不在声明的共同实际支撑平面上')
            # 裁剪形成的极窄三角面沿用已核验的原平面，避免病态行列式放大舍入误差。
            record['gradient'], record['grade'] = parent['gradient'], parent['grade']
        # 竖直墙投影会退化，必须另存其原始三维面，不能由地表索引过滤后丢失。
        self.solid_faces = []
        self.solid_buckets = {}
        for identity in semantics['solid_parts']:
            part = self.parts[identity]
            for offset in range(0, len(part['triangles']), 3):
                corners = [part['vertices'][index * 3:index * 3 + 3] for index in part['triangles'][offset:offset + 3]]
                face_id = len(self.solid_faces)
                self.solid_faces.append(corners)
                lower = (min(point[0] for point in corners), min(point[2] for point in corners))
                upper = (max(point[0] for point in corners), max(point[2] for point in corners))
                for cell in self.surfaces._cells(lower, upper):
                    self.solid_buckets.setdefault(cell, []).append(face_id)
        self.camps = []
        self.service_anchors = []
        self.forest_buckets = {}
        for region in semantics['forest_regions']:
            for polygon in region['polygons']:
                lower = tuple(min(point[index] for point in polygon) for index in (0, 1))
                upper = tuple(max(point[index] for point in polygon) for index in (0, 1))
                for cell in self.surfaces._cells(lower, upper):
                    self.forest_buckets.setdefault(cell, []).append((region['id'], polygon))
        self.graph = {node['id']: [] for node in semantics['route_nodes']}
        self.nodes = {node['id']: node for node in semantics['route_nodes']}
        self.edges = {}
        self.edge_cache = {}
        self.edge_errors = {}
        self.route_cache = {}
        self.service_cache = {}
        for edge in semantics['route_edges']:
            self.edges[edge['id']] = edge
            self.graph[edge['start']].append((edge['end'], edge['id']))
            self.graph[edge['end']].append((edge['start'], edge['id']))

    def verify(self, map_hash):
        """验证冻结身份；源文件改动由发布器重载时产生不同摘要并拒绝旧局。"""
        require(map_hash == self.map_hash, 'FIVEPOINT_MAP_CHANGED', '当前地图与开局冻结版本不一致')

    def layer_at(self, point):
        """使用显式桥面有限矩形分层，不按最近高度跳层。"""
        for layer in self.semantics['bridge_layers']:
            if self._inside(point, layer['polygon']):
                return layer['id']
        return 'ground'

    @staticmethod
    def _inside(point, polygon):
        """包含凸多边形边界，区域需在发布时验证为逆时针凸区域。"""
        return all((last[0] - first[0]) * (point[1] - first[1])
                   - (last[1] - first[1]) * (point[0] - first[0]) >= -1e-10
                   for first, last in zip(polygon, polygon[1:] + polygon[:1]))

    def _record_layer(self, record, point):
        """桥面仅接受发布道路面，河床不作为桥面的低成本替代。"""
        layer = self.layer_at(point)
        return layer == 'ground' or self.annotations[record['part']]['terrain'] == 'road'

    def surface(self, point):
        """依据显式覆盖优先级取支撑面；同优先级冲突时拒绝。"""
        candidates = [record for record in self.surfaces.at(*point)
                      if self._record_layer(record, point)]
        if not candidates:
            return None
        priority = max(self.annotations[item['part']]['priority'] for item in candidates)
        candidates = [item for item in candidates if self.annotations[item['part']]['priority'] == priority]
        if max(item['height'] for item in candidates) - min(item['height'] for item in candidates) > .01:
            return None
        return max(candidates, key=lambda item: (item['height'], item['part'], item['triangle']))

    def forest(self, point):
        """查询独立森林覆盖，脚下道路不会自动裁掉头顶林区。"""
        return {identity for cell in self.surfaces._cells(point, point)
                for identity, polygon in self.forest_buckets.get(cell, ()) if self._inside(point, polygon)}

    def _solid_candidates(self, lower, upper):
        """返回查询矩形内的全部三维实体面，包含投影为线段的墙。"""
        identities = {identity for cell in self.surfaces._cells(lower, upper)
                      for identity in self.solid_buckets.get(cell, ())}
        return [self.solid_faces[identity] for identity in sorted(identities)]

    def covered(self, polygon, kind, *, maximum_grade=None, camp=False, docking=False, sweep=None, diagnostics=None):
        """裁剪完整占地，检查所有相交地表、坡度、静态实体及支撑缺口。"""
        def reject(code, **details):
            if diagnostics is not None:
                diagnostics.update(code=code, **details)
            return False

        if not polygon or any(not (0 <= point[0] <= self.definition['width']
                                   and 0 <= point[1] <= self.definition['length']) for point in polygon):
            return reject('OUTSIDE_MAP')
        lower = tuple(min(point[index] for point in polygon) for index in (0, 1))
        upper = tuple(max(point[index] for point in polygon) for index in (0, 1))
        if (camp or docking) and any(intersects(polygon, mask) for cell in self.surfaces._cells(lower, upper)
                                    for _, mask in self.forest_buckets.get(cell, ())):
            return reject('FOREST_STOP_BLOCKED')
        pending = [polygon]
        records = sorted(self.surfaces._candidates(lower, upper),
                         key=lambda item: (-self.annotations[item['part']]['priority'], item['part'], item['triangle']))
        support_pieces = []
        for record in records:
            if sweep and not near_segment(record, sweep[0], sweep[1], sweep[2] / math.cos(math.pi / 64)):
                continue
            mask = [(point[0], point[2]) for point in record['corners']]
            following = []
            for piece in pending:
                rejected, overlap = subtract(piece, mask)
                following.extend(rejected)
                if not positive_area(overlap):
                    continue
                terrain = self.annotations[record['part']]['terrain']
                center = tuple(sum(point[index] for point in overlap) / len(overlap) for index in (0, 1))
                if not self._record_layer(record, center):
                    following.append(overlap)
                    continue
                if self.layer_at(center) != 'ground':
                    terrain = 'bridge'
                allowed = ('open', 'gravel') if camp else ('road', 'gravel', 'open', 'field') if docking else TERRAIN_FACTORS[kind]
                grade = maximum_grade if maximum_grade is not None else (.35 if kind == 'ground' else .2)
                actual_grade = record['grade']
                if sweep and (length := math.dist(sweep[0], sweep[1])):
                    direction = tuple((last - first) / length for first, last in zip(sweep[0], sweep[1]))
                    gradient = record['gradient']
                    actual_grade = max(abs(sum(left * right for left, right in zip(gradient, direction))),
                                       abs(gradient[0] * direction[1] - gradient[1] * direction[0]))
                if terrain not in allowed:
                    return reject('TERRAIN_BLOCKED', terrain=terrain, part=record['part'], xy=center)
                if actual_grade > grade:
                    return reject('SLOPE_BLOCKED', grade=actual_grade, limit=grade, part=record['part'], xy=center)
                if (camp or docking) and self.forest(center):
                    return reject('FOREST_STOP_BLOCKED', xy=center)
                support_pieces.append((overlap, record))
            pending = following
            if not pending:
                break
        if pending or not support_pieces:
            return reject('SUPPORT_GAP', uncovered_area_m2=sum(abs(area(piece)) for piece in pending))
        if seam := support_seams(support_pieces, self.surfaces):
            return reject(**seam)
        for corners in self._solid_candidates(lower, upper):
            projection = hull([(point[0], point[2]) for point in corners])
            for piece, support in support_pieces:
                if any(max(point[index] for point in piece) < min(point[axis] for point in corners)
                       or max(point[axis] for point in corners) < min(point[index] for point in piece)
                       for index, axis in ((0, 0), (1, 2))):
                    continue
                # 与实体实际相交的局部支撑面比较，不能拿桥头低处高程阻挡桥下墩柱。
                if all(point[1] <= self.surfaces._height(support, (point[0], point[2])) + .001 for point in corners):
                    continue
                if len(projection) >= 3 and intersects(piece, projection):
                    overlap = subtract(piece, projection)[1]
                    first, middle, last = corners
                    determinant = ((middle[0] - first[0]) * (last[2] - first[2])
                                   - (last[0] - first[0]) * (middle[2] - first[2]))
                    if abs(determinant) > 1e-12:
                        gradient = (((middle[1] - first[1]) * (last[2] - first[2])
                                     - (last[1] - first[1]) * (middle[2] - first[2])) / determinant,
                                    ((middle[0] - first[0]) * (last[1] - first[1])
                                     - (last[0] - first[0]) * (middle[1] - first[1])) / determinant)
                        solid = dict(corners=corners, gradient=gradient)
                        if all(self.surfaces._height(solid, point) <= self.surfaces._height(support, point) + .001 for point in overlap):
                            continue
                    return reject('STATIC_OBSTACLE', obstacle_bounds=[min(point[0] for point in corners), min(point[2] for point in corners),
                                                                     max(point[0] for point in corners), max(point[2] for point in corners)])
                if len(projection) == 2:
                    # 零厚度墙仍需阻挡完整占地；使用线段与凸占地求交。
                    triangles = [[point[0], 0, point[1]] for point in piece]
                    if any(_interval(projection[0], projection[1], [triangles[0], triangles[index], triangles[index + 1]]) is not None
                           for index in range(1, len(triangles) - 1)):
                        return reject('STATIC_WALL')
        return True

    def _authorized(self, polygon, side):
        """部署区及批准走廊的区域并集必须覆盖完整扫掠，不开放全图越野。"""
        masks = [zone['polygon'] for zone in self.semantics['deployment_regions'] if zone['side'] == side]
        masks += [corridor['polygon'] for corridor in self.semantics['corridors']]
        pending = [polygon]
        for mask in masks:
            pending = [piece for remaining in pending for piece in subtract(remaining, mask)[0]]
            if not pending:
                return True
        return False

    def trace(self, start, end, kind, side, *, authorized=True, block_camps=True, diagnostics=None):
        """核验完整扫掠和真实分段地表，返回同一时间预算所需的路线片段。"""
        # 对长路线的完整胶囊分块求并集，逐块仍检查全部面积，不是中心采样。
        length = float(distance(start, end))
        if length > 64:
            count = math.ceil(length / 64)
            segments = []
            previous = None
            for index in range(count):
                first = tuple(left + (right - left) * index / count for left, right in zip(start, end))
                last = tuple(left + (right - left) * (index + 1) / count for left, right in zip(start, end))
                chunk = self.trace(first, last, kind, side, authorized=authorized, block_camps=block_camps, diagnostics=diagnostics)
                if chunk is None:
                    return None
                if chunk:
                    support = self.surface(first)
                    if support is None or (previous is not None and abs(previous - support['height']) > .01):
                        if diagnostics is not None:
                            diagnostics.update(code='SURFACE_DISCONTINUITY', xy=first)
                        return None
                    previous = self.surface(last)
                    previous = previous['height'] if previous else None
                segments.extend(chunk)
            return segments
        swept = footprint(start, end, UNIT_PROFILES[kind]['radius'] + 1)
        if not self.covered(swept, kind, sweep=(start, end, UNIT_PROFILES[kind]['radius'] + 1), diagnostics=diagnostics):
            return None
        if authorized and not self._authorized(swept, side):
            if diagnostics is not None:
                diagnostics.update(code='OUTSIDE_CORRIDOR')
            return None
        if block_camps and any(intersects(swept, rectangle(camp['position']['xy'], 30)) for camp in self.camps):
            if diagnostics is not None:
                diagnostics.update(code='CAMP_OBSTACLE')
            return None
        lower = tuple(min(left, right) for left, right in zip(start, end))
        upper = tuple(max(left, right) for left, right in zip(start, end))
        intersections = [(record, interval) for record in self.surfaces._candidates(lower, upper)
                         if (interval := _interval(start, end, record['corners'])) is not None]
        breaks = sorted({0., 1., *(value for _, interval in intersections for value in interval)})
        length = float(distance(start, end))
        segments, previous = [], None
        for enter, leave in zip(breaks, breaks[1:]):
            if leave - enter <= 1e-12:
                continue
            point = tuple(left + (right - left) * (enter + leave) / 2 for left, right in zip(start, end))
            support = self.surface(point)
            if support is None:
                if diagnostics is not None:
                    diagnostics.update(code='SUPPORT_AMBIGUOUS', xy=point)
                return None
            record = self.records[support['part'], support['triangle']]
            first = tuple(left + (right - left) * enter for left, right in zip(start, end))
            last = tuple(left + (right - left) * leave for left, right in zip(start, end))
            height = self.surfaces._height(record, first)
            if previous is not None and abs(height - previous) > .01:
                if diagnostics is not None:
                    diagnostics.update(code='SURFACE_DISCONTINUITY', xy=first, height_gap_m=abs(height - previous))
                return None
            previous = self.surfaces._height(record, last)
            gradient = record['gradient']
            direction = tuple((right - left) / length for left, right in zip(start, end)) if length else (1, 0)
            longitudinal = abs(sum(left * right for left, right in zip(gradient, direction)))
            cross = abs(gradient[0] * direction[1] - gradient[1] * direction[0])
            terrain = self.annotations[record['part']]['terrain'] if self.layer_at(point) == 'ground' else 'bridge'
            segments.append(dict(start=first, end=last, length=str(length * (leave - enter)),
                                 terrain=terrain, longitudinal=str(longitudinal), cross=str(cross)))
        return segments if segments or not length else None

    def edge(self, identity, kind):
        """缓存经完整扫掠验证的静态道路，拒绝不能连续接坡的图论连线。"""
        key = identity, kind
        if key not in self.edge_cache:
            edge = self.edges[identity]
            first, last = self.nodes[edge['start']], self.nodes[edge['end']]
            details = {}
            self.edge_cache[key] = self.trace(first['xy'], last['xy'], kind, 'red', authorized=False, block_camps=False, diagnostics=details)
            if details:
                self.edge_errors[key] = details
        result = self.edge_cache[key]
        if result is not None and self.camps:
            edge = self.edges[identity]
            first, last = self.nodes[edge['start']]['xy'], self.nodes[edge['end']]['xy']
            swept = footprint(first, last, UNIT_PROFILES[kind]['radius'] + 1)
            if any(intersects(swept, rectangle(camp['position']['xy'], 30)) for camp in self.camps):
                return None
        return result

    def route(self, start, end, kind, side):
        """按时间、能源和稳定路径标识搜索批准道路，不将直线当作默认路线。"""
        cache_key = (tuple(start), tuple(end), kind, side)
        if cache_key in self.route_cache:
            return self.route_cache[cache_key]

        def completed(value):
            if len(self.route_cache) >= 512:
                self.route_cache.pop(next(iter(self.route_cache)))
            self.route_cache[cache_key] = value
            return value

        direct = self.trace(start, end, kind, side)
        candidates = {}
        for label, point in (('start', start), ('end', end)):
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
            nearest = [self.nodes[identity] for identity in sorted(identities)]
            candidates[label] = {node['id']: segments for node in nearest
                                 if (segments := self.trace(point, node['xy'], kind, side)) is not None}
        queue = []
        if direct is not None:
            costs = [segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross']) for item in direct]
            heapq.heappush(queue, (sum(item['seconds'] for item in costs), sum(item['energy'] for item in costs), (), '\uffffgoal', direct))
        for identity, segments in candidates['start'].items():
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
            if identity in candidates['end']:
                final = self.trace(self.nodes[identity]['xy'], end, kind, side)
                if final is not None:
                    costs = [segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross']) for item in final]
                    heapq.heappush(queue, (elapsed + sum(item['seconds'] for item in costs), energy + sum(item['energy'] for item in costs),
                                          path + ('goal',), '\uffffgoal', segments + final))
            for target, edge_id in sorted(self.graph[identity]):
                if target in visited:
                    continue
                passage = self.edge(edge_id, kind)
                if passage is None:
                    continue
                if self.edges[edge_id]['start'] != identity:
                    passage = [dict(item, start=item['end'], end=item['start']) for item in reversed(passage)]
                costs = [segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross']) for item in passage]
                heapq.heappush(queue, (elapsed + sum(item['seconds'] for item in costs), energy + sum(item['energy'] for item in costs),
                                      path + (edge_id,), target, segments + passage))
        return completed(None)

    def _ray(self, observer, target):
        """从双方真实支撑面上方2米核对地形、桥体及建筑遮挡。"""
        first, last = [tuple(float(number(value)) for value in item['position']['xy']) for item in (observer, target)]
        supports = [self.surface(point) for point in (first, last)]
        if not all(supports):
            return False
        start, end = ((point[0], surface['height'] + 2, point[1]) for point, surface in zip((first, last), supports))
        lower = tuple(min(left, right) for left, right in zip(first, last))
        upper = tuple(max(left, right) for left, right in zip(first, last))
        faces = self._solid_candidates(lower, upper) + [item['corners'] for item in self.surfaces._candidates(lower, upper)]
        return not any(ray_triangle(start, end, corners) for corners in faces)

    def recon_range(self, observer):
        """从冻结林区边界读取无人机在此位置的规则半径，供观察和回放共用。"""
        center = tuple(float(number(value)) for value in observer['position']['xy'])
        return 1000 if self.forest(center) else UNIT_PROFILES['recon']['vision']

    def can_observe(self, observer, target):
        """执行兵种视距、无人机森林深入段及真实三维遮挡。"""
        kind = observer['unit_type']
        if kind == 'recon' and observer.get('flight') != 'airborne':
            return False
        first, last = [tuple(float(number(value)) for value in item['position']['xy']) for item in (observer, target)]
        reach = self.recon_range(observer) if kind == 'recon' else UNIT_PROFILES[kind]['vision']
        separation = distance(first, last)
        if separation > reach:
            return False
        if kind == 'recon' and reach == UNIT_PROFILES['recon']['vision'] and (target_regions := self.forest(last)):
            intervals = []
            for region in self.semantics['forest_regions']:
                if region['id'] not in target_regions:
                    continue
                for polygon in region['polygons']:
                    corners = [[point[0], 0, point[1]] for point in polygon]
                    intervals.extend(interval for index in range(1, len(corners) - 1)
                                     if (interval := _interval(first, last, [corners[0], corners[index], corners[index + 1]])) is not None)
            forest_meters = separation * union_length([(number(enter), number(leave)) for enter, leave in intervals])
            # 三角形交点来自浮点裁剪，仅消除六百米端点的浮点舍入误差。
            if forest_meters > 600 and not math.isclose(forest_meters, 600, rel_tol=0, abs_tol=1e-9):
                return False
        return self._ray(observer, target)

    def can_fire(self, shooter, target):
        """坦克分别执行600/800米射程和弹道检查，树林不作为实体挡弹。"""
        reach = 800 if target['unit_type'] == 'recon' and target.get('flight') != 'docked' else 600
        return (shooter['unit_type'] == 'ground' and distance(shooter['position']['xy'], target['position']['xy']) <= reach
                and self._ray(shooter, target))

    def in_point(self, unit, point):
        """要求完整合法驻留、正确支撑层和圆内中心，桥下不参与桥面计分。"""
        location = tuple(float(number(value)) for value in unit['position']['xy'])
        return (unit['unit_type'] in TERRAIN_FACTORS and distance(location, point['xy']) <= point.get('radius_m', 250)
                and unit['position']['layer'] == point['layer'] == self.layer_at(location)
                and self.covered(footprint(location, location, UNIT_PROFILES[unit['unit_type']]['radius'] + 1),
                                 unit['unit_type'], maximum_grade=.1))

    def can_service(self, source, target):
        """同时检查100米、同层连续面、完整停驻与连接遮挡。"""
        first, last = [tuple(float(number(value)) for value in item['position']['xy']) for item in (source, target)]
        if distance(first, last) > 100 or source['position']['layer'] != target['position']['layer']:
            return False
        for item, point in ((source, first), (target, last)):
            camp = 'camp_id' in item
            shape = rectangle(point, 30) if camp else footprint(point, point, UNIT_PROFILES[item['unit_type']]['radius'] + 1)
            docking = item['unit_type'] == 'recon' and not camp
            if not self.covered(shape, 'support' if docking else item['unit_type'],
                                maximum_grade=.05 if docking or camp else .1, camp=camp, docking=docking):
                return False
        return self.trace(first, last, 'support', source['side'], authorized=False, block_camps=False) is not None

    def can_dock(self, unit, units):
        """起降面、森林、坡度、静态占地及当前敌方地面完整占地一并检查。"""
        point = tuple(float(number(value)) for value in unit['position']['xy'])
        shape = footprint(point, point, 3)
        return (unit['position']['layer'] == self.layer_at(point) == 'ground'
                and any(not subtract(shape, item['polygon'])[0] for item in self.semantics['docking_surfaces'])
                and self.covered(shape, 'support', maximum_grade=.05, docking=True)
                and not any(other['side'] != unit['side'] and other.get('retired') is None
                            and other.get('flight') != 'airborne' and distance(point, other['position']['xy'])
                            <= 3 + UNIT_PROFILES[other['unit_type']]['radius'] for other in units))

    def service_energy_cost(self, unit, own_view):
        """计算到本方合法兵营服务锚点的路径成本；未知路线返回空值。"""
        point = tuple(float(number(value)) for value in unit['position']['xy'])
        cache_key = (point, unit['side'], unit['unit_type'], unit.get('flight'))
        if cache_key in self.service_cache:
            return self.service_cache[cache_key]
        if unit['unit_type'] != 'recon' or unit.get('flight') == 'docked':
            if any(self.can_service(camp, unit) for camp in own_view.get('camps', [])):
                self.service_cache[cache_key] = Fraction(0)
                return Fraction(0)
        costs = []
        for camp in own_view.get('camps', []):
            center = tuple(float(number(value)) for value in camp['position']['xy'])
            anchors = [item for item in self.service_anchors if item['camp_id'] == camp['camp_id']]
            for anchor in anchors:
                if distance(anchor['xy'], center) > 100:
                    continue
                if unit['unit_type'] == 'recon':
                    costs.append(distance(point, anchor['xy']) * Fraction(5, 1000) + distance(point, anchor['xy']) / 400 + Fraction(7, 6))
                elif (segments := self.route(point, anchor['xy'], unit['unit_type'], unit['side'])) is not None:
                    costs.append(sum(segment_cost(unit['unit_type'], item['terrain'], item['length'], item['longitudinal'], item['cross'])['energy']
                                     for item in segments))
        result = min(costs) if costs else None
        if len(self.service_cache) >= 256:
            self.service_cache.pop(next(iter(self.service_cache)))
        self.service_cache[cache_key] = result
        return result

    def movement_service_energy_cost(self, unit, movement, own_view):
        """使用合法反向路径给整段服务成本提供保守上界，不仅检查终点。"""
        initial = self.service_energy_cost(unit, own_view)
        endpoint = deepcopy(unit)
        endpoint['position'] = movement['position']
        final = self.service_energy_cost(endpoint, own_view)
        if initial is None or final is None:
            return None
        return max(initial, final) + number(movement['energy'])

    def move(self, unit, destination, seconds, available_energy, reserve_factor, units):
        """按完整已验证路径推进五秒，并保守截停敌方地面扫掠冲突。"""
        origin, target = [tuple(float(number(value)) for value in position['xy']) for position in (unit['position'], destination)]
        empty = dict(position=deepcopy(unit['position']), energy='0', moved=False, remainder='0')
        if destination['layer'] != self.layer_at(target):
            return empty
        if unit['unit_type'] == 'recon':
            if not all(0 <= point[0] <= self.definition['width'] and 0 <= point[1] <= self.definition['length'] for point in (origin, target)):
                return empty
            segments = [dict(start=origin, end=target, length=str(float(distance(origin, target))), terrain='open', longitudinal='0', cross='0')]
        else:
            segments = self.route(origin, target, unit['unit_type'], unit['side'])
            if segments is None:
                return empty
        signature = json.dumps(dict(xy=[str(number(value)) for value in destination['xy']], layer=destination['layer']), sort_keys=True)
        previous = unit.get('route_remainder', '0')
        previous = json.loads(previous) if isinstance(previous, str) and previous.startswith('{') else {}
        carry = number(previous.get('seconds', 0)) if previous.get('destination') == signature else Fraction(0)
        result = integrate(unit['unit_type'], segments, number(seconds) + carry, available_energy, reserve_factor)
        total_length = sum((number(item['length']) for item in segments), Fraction(0))
        reached = result['distance'] == total_length
        recorded = result['distance'] if reached else Fraction(result['distance'] * 1000 // 1, 1000)
        position = origin
        remaining, consumed, walked, last_cost = recorded, Fraction(0), [], None
        for segment in segments:
            length = min(remaining, number(segment['length']))
            if length <= 0:
                break
            ratio = float(length / number(segment['length'])) if number(segment['length']) else 0
            position = tuple(first + (last - first) * ratio for first, last in zip(segment['start'], segment['end']))
            cost = segment_cost(unit['unit_type'], segment['terrain'], length, segment['longitudinal'], segment['cross'])
            consumed += cost['energy']
            last_cost = segment_cost(unit['unit_type'], segment['terrain'], 1, segment['longitudinal'], segment['cross'])
            walked.append((segment['start'], position))
            remaining -= length
            if remaining <= 0:
                break
        if unit['unit_type'] != 'recon':
            for first, last in walked:
                swept = footprint(first, last, UNIT_PROFILES[unit['unit_type']]['radius'] + 1)
                for other in units:
                    if other['side'] == unit['side'] or other.get('retired') is not None or other.get('flight') == 'airborne':
                        continue
                    point = tuple(float(number(value)) for value in other['position']['xy'])
                    if intersects(swept, footprint(point, point, UNIT_PROFILES[other['unit_type']]['radius'])):
                        return empty
        snapped = tuple(round(value, 3) for value in position)
        if reached:
            snapped = tuple(number(value) for value in destination['xy'])
        elif unit['unit_type'] != 'recon' and walked and self.trace(walked[-1][0], snapped, unit['unit_type'], unit['side']) is None:
            return empty
        remainder = '0'
        if not reached and last_cost and result['distance'] > recorded:
            remainder = json.dumps(dict(destination=signature, seconds=str((result['distance'] - recorded) * last_cost['seconds'])), sort_keys=True)
        return dict(position=dict(xy=[str(value) for value in snapped], layer=self.layer_at(tuple(float(value) for value in snapped))),
                    energy=str(consumed), moved=recorded > 0, remainder=remainder)
