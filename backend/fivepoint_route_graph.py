"""在共同真实支撑面上拆分道路交点及部署区边界，避免图中漏接合法道路。"""

from copy import deepcopy
import math

from backend.fivepoint_map_runtime import rectangle


def road_grade_offsets(configuration, definition):
    """读取米制高度网格上的局部挖填量，限制范围并拒绝重复顶点。"""
    offsets = {}
    step_x = definition['width'] / (definition['heightColumns'] - 1) if (configuration or {}).get('grading') else 1
    step_z = definition['length'] / (definition['heightRows'] - 1) if (configuration or {}).get('grading') else 1
    for vertex in (configuration or {}).get('grading', []):
        horizontal, depth, delta = (vertex[key] for key in ('x', 'z', 'offset'))
        if (not all(type(value) in (float, int) and math.isfinite(value) for value in (horizontal, depth, delta))
                or not 0 < horizontal < definition['width'] or not 0 < depth < definition['length']
                or horizontal % step_x or depth % step_z or abs(delta) > 18
                or (horizontal, depth) in offsets):
            raise ValueError('道路局部接坡高度顶点无效')
        offsets[horizontal, depth] = delta
    return offsets


def road_grade_delta(point, offsets, step_x, step_z):
    """沿原始地形的同一对角线插值接坡，未编制的顶点位移为零。"""
    lower_x, lower_z = math.floor(point[0] / step_x) * step_x, math.floor(point[1] / step_z) * step_z
    horizontal, vertical = (point[0] - lower_x) / step_x, (point[1] - lower_z) / step_z
    low = offsets.get((lower_x, lower_z), 0)
    high = offsets.get((lower_x + step_x, lower_z + step_z), 0)
    if vertical >= horizontal:
        return low * (1 - vertical) + offsets.get((lower_x, lower_z + step_z), 0) * (vertical - horizontal) + high * horizontal
    return low * (1 - horizontal) + offsets.get((lower_x + step_x, lower_z), 0) * (horizontal - vertical) + high * vertical


def short_crossings(configuration):
    """读取在既有道路上跨过支流的桥面和两端接坡。"""
    for crossing in (configuration or {}).get('crossings', []):
        identity, width, height = (crossing[key] for key in ('id', 'width', 'height'))
        end_height = crossing.get('endHeight', height)
        start, end = ((crossing[key]['x'], crossing[key]['z']) for key in ('start', 'end'))
        if (not isinstance(identity, str) or not identity
                or not all(type(value) in (float, int) and math.isfinite(value)
                           for value in (*start, *end, width, height, end_height))
                or not 10 <= width <= 32 or min(height, end_height) <= 0 or start == end
                or abs(end_height - height) > math.dist(start, end) * .18):
            raise ValueError('短桥的位置、尺寸或高程无效：' + str(identity))
        yield identity, start, end, width, height, end_height


def detour_segments(configuration):
    """读取同一份显示和通行配置中的改线路段。"""
    for detour in (configuration or {}).get('detours', []):
        identity, width = detour['edgeId'], detour['width']
        points = [(point['x'], point['z']) for point in detour['points']]
        if (not isinstance(identity, str) or not identity or not 10 <= width <= 32 or len(points) < 3
                or any(not all(type(value) in (int, float) and math.isfinite(value) for value in point) for point in points)
                or any(first == last for first, last in zip(points, points[1:]))):
            raise ValueError('局部改线路段的身份、宽度或坐标无效：' + str(identity))
        yield identity, width, points


def apply_detours(semantics, configuration):
    """替换已确认受阻的边，并保留调整前后共用的路口。"""
    from backend.fivepoint_map_release import corridor

    nodes = {node['id']: node for node in semantics['route_nodes']}
    at = {tuple(node['xy']): identity for identity, node in nodes.items()}
    edges = {edge['id']: edge for edge in semantics['route_edges']}
    pairs = {frozenset((edge['start'], edge['end'])) for edge in edges.values()}
    for identity, width, points in detour_segments(configuration):
        original = edges.pop(identity, None)
        if (original is None or points[0] != tuple(nodes[original['start']]['xy'])
                or points[-1] != tuple(nodes[original['end']]['xy'])):
            raise ValueError('局部改线起点或终点与原道路不符：' + identity)
        previous = original['start']
        pairs.remove(frozenset((original['start'], original['end'])))
        for index, (first, last) in enumerate(zip(points, points[1:])):
            segment = f'detour:{identity}:{index}'
            following = at.setdefault(last, segment + ':node')
            nodes.setdefault(following, dict(id=following, xy=list(last)))
            pair = frozenset((previous, following))
            if pair not in pairs:
                pairs.add(pair)
                edges[segment] = dict(id=segment, start=previous, end=following)
                semantics['corridors'].append(dict(id=segment, polygon=corridor(first, last, width)))
                semantics['corridors'].append(dict(id=segment + ':turn', polygon=rectangle(last, width / 2)))
            previous = following
        semantics['corridors'].append(dict(id=f'detour:{identity}:start', polygon=rectangle(points[0], width / 2)))
    semantics['route_edges'], semantics['route_nodes'] = list(edges.values()), list(nodes.values())
    return semantics


def node_routes(semantics, access=None):
    """编译公开道路及接入变更，所有二维交点仍须逐段通过三角面和层连接检查。"""
    result = deepcopy(semantics)
    original_nodes = {node['id']: node for node in result['route_nodes']}
    segments = []
    closed = (access or {}).get('closed_regions', [])
    for edge in result['route_edges']:
        first, last = original_nodes[edge['start']]['xy'], original_nodes[edge['end']]['xy']
        if math.dist(first, last) <= 1e-8:
            continue
        intervals = [(0., 1.)]
        for polygon in closed:
            cuts = []
            for lower, upper in intervals:
                start = tuple(left + (right - left) * lower for left, right in zip(first, last))
                end = tuple(left + (right - left) * upper for left, right in zip(first, last))
                from backend.fivepoint_surfaces import _interval
                corners = [[point[0], 0, point[1]] for point in polygon]
                crossings = [interval for ordinal in range(1, len(corners) - 1)
                             if (interval := _interval(start, end, [corners[0], corners[ordinal], corners[ordinal + 1]])) is not None]
                if not crossings:
                    cuts.append((lower, upper))
                    continue
                enter = min(interval[0] for interval in crossings)
                leave = max(interval[1] for interval in crossings)
                if enter > 1e-10:
                    cuts.append((lower, lower + (upper - lower) * enter))
                if leave < 1 - 1e-10:
                    cuts.append((lower + (upper - lower) * leave, upper))
            intervals = cuts
        for ordinal, (lower, upper) in enumerate(intervals):
            start = tuple(left + (right - left) * lower for left, right in zip(first, last))
            end = tuple(left + (right - left) * upper for left, right in zip(first, last))
            segments.append(dict(id=edge['id'] + ':' + str(ordinal), start=start, end=end))
    for route in (access or {}).get('routes', []):
        for ordinal, (first, last) in enumerate(zip(route['xy'], route['xy'][1:])):
            segments.append(dict(id='access:' + route['id'] + ':' + str(ordinal), start=first, end=last))
    ratios = [{0., 1.} for _ in segments]

    def cross(left, right):
        return left[0] * right[1] - left[1] * right[0]

    for index, first in enumerate(segments):
        start, end = first['start'], first['end']
        direction = tuple(right - left for left, right in zip(start, end))
        for other_index in range(index + 1, len(segments)):
            other = segments[other_index]
            origin, destination = other['start'], other['end']
            following = tuple(right - left for left, right in zip(origin, destination))
            offset = tuple(right - left for left, right in zip(start, origin))
            determinant = cross(direction, following)
            if abs(determinant) > 1e-10:
                along, across = cross(offset, following) / determinant, cross(offset, direction) / determinant
                if -1e-10 <= along <= 1 + 1e-10 and -1e-10 <= across <= 1 + 1e-10:
                    ratios[index].add(max(0., min(1., along)))
                    ratios[other_index].add(max(0., min(1., across)))
            elif abs(cross(offset, direction)) <= 1e-6:
                for point in (origin, destination):
                    parameter = sum((value - left) * delta for value, left, delta in zip(point, start, direction)) / sum(value * value for value in direction)
                    if 0 <= parameter <= 1:
                        ratios[index].add(parameter)
                for point in (start, end):
                    parameter = sum((value - left) * delta for value, left, delta in zip(point, origin, following)) / sum(value * value for value in following)
                    if 0 <= parameter <= 1:
                        ratios[other_index].add(parameter)
        # 所有部署区边界都形成明确起跑节点，不能只挑原有道路标记算公平。
        for zone in result['deployment_regions']:
            for origin, destination in zip(zone['polygon'], zone['polygon'][1:] + zone['polygon'][:1]):
                following = tuple(right - left for left, right in zip(origin, destination))
                determinant = cross(direction, following)
                if abs(determinant) <= 1e-10:
                    continue
                offset = tuple(right - left for left, right in zip(start, origin))
                along, across = cross(offset, following) / determinant, cross(offset, direction) / determinant
                if 0 < along < 1 and 0 <= across <= 1:
                    ratios[index].add(along)
    nodes, aliases, edges, pairs = {}, {}, [], set()
    for node in result['route_nodes']:
        key = tuple(round(value, 6) for value in node['xy'])
        if key not in aliases or node['id'].startswith('capture:P-') and ':entry:' not in node['id']:
            aliases[key] = node['id']
    for segment, breaks in zip(segments, ratios):
        ordered = sorted(breaks)
        for ordinal, (lower, upper) in enumerate(zip(ordered, ordered[1:])):
            endpoints = []
            for ratio in (lower, upper):
                point = tuple(round(left + (right - left) * ratio, 6) for left, right in zip(segment['start'], segment['end']))
                identity = aliases.setdefault(point, 'junction:' + ':'.join(str(value) for value in point))
                nodes[identity] = dict(id=identity, xy=list(point))
                endpoints.append(identity)
            if endpoints[0] == endpoints[1] or tuple(sorted(endpoints)) in pairs:
                continue
            pairs.add(tuple(sorted(endpoints)))
            edges.append(dict(id=segment['id'] + ':segment:' + str(ordinal), start=endpoints[0], end=endpoints[1]))
    result['route_nodes'], result['route_edges'] = list(nodes.values()), edges
    if access:
        corridors = []
        for corridor in result['corridors']:
            pieces = [corridor['polygon']]
            from backend.fivepoint_map_runtime import subtract
            for mask in closed:
                pieces = [piece for current in pieces for piece in subtract(current, mask)[0]]
            corridors.extend(dict(id=corridor['id'] + ':' + str(index), polygon=piece) for index, piece in enumerate(pieces))
        from backend.fivepoint_map_release import corridor
        for route in access['routes']:
            corridors.extend(dict(id='access:' + route['id'] + ':turn:' + str(index),
                                  polygon=rectangle(point, access['width_m'] / 2)) for index, point in enumerate(route['xy']))
            corridors.extend(dict(id='access:' + route['id'] + ':' + str(index), polygon=corridor(first, last, access['width_m']))
                             for index, (first, last) in enumerate(zip(route['xy'], route['xy'][1:])))
        result['corridors'] = corridors
        result['access_repair'] = deepcopy(access)
    return result
