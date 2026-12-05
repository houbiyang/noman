"""五点地图编译、发布验收和冻结绑定；失败报告与正式发布资格分开保存。"""

import argparse
from copy import deepcopy
from functools import lru_cache
import hashlib
import heapq
import json
import math
from pathlib import Path
from threading import RLock
from uuid import uuid4

from backend.capture_map import validate as validate_points
from backend.fivepoint_delivery import PROJECT_ROOT, MAP_FOLDER
from backend.fivepoint_map_audit import inspect_map, inspect_bridge_corridors
from backend.fivepoint_map_runtime import PublishedMapGeometry, area, rectangle, footprint, subtract, intersects
from backend.fivepoint_parameters import VERSION, TERRAIN_VERSION, RuleViolation, number, segment_cost
from backend.runtime import ServiceError, canonical
from backend.spatial import meters


SCHEMA = 'qinglan-fivepoint-map-v1'
REPORT_SCHEMA = 'qinglan-fivepoint-map-release-v1'
SEMANTICS_FILE = 'backend/fivepoint-map.json'
REPORT_FILE = 'backend/Verification/fivepoint-map-release.json'
_LOCK = RLock()
_VERIFIED = {}
SOURCE_FILES = dict(definition=MAP_FOLDER + '/map-definition.json', geometry=MAP_FOLDER + '/map-geometry.json',
                    points=MAP_FOLDER + '/capture-points.json', semantics=SEMANTICS_FILE,
                    navigation='backend/fivepoint-navigation.json', access='backend/fivepoint-access-repair.json',
                    road_access=MAP_FOLDER + '/road-access.json')
IMPLEMENTATION_FILES = [Path(__file__).with_name(name) for name in (
    'fivepoint_map_release.py', 'fivepoint_map_runtime.py', 'fivepoint_surfaces.py',
    'fivepoint_parameters.py', 'fivepoint_clock.py', 'fivepoint_routes.py', 'fivepoint_engine.py', 'fivepoint_navigation_repair.py', 'fivepoint_route_graph.py')]


def digest(raw):
    """计算实际文件字节摘要，不以文件名或声明的布尔值代替版本绑定。"""
    return hashlib.sha256(raw).hexdigest()


def fingerprint(root):
    """以文件身份变更失效索引缓存；冻结摘要仍依据实际文件字节计算。"""
    paths = [root / path for path in SOURCE_FILES.values()] + IMPLEMENTATION_FILES
    return tuple((str(path), path.stat().st_size, path.stat().st_mtime_ns) if path.exists() else (str(path), None, None)
                 for path in paths)


def write_json(path, value):
    """同目录原子替换发布文件，写入中断不会留下半份可加载地图。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def corridor(start, end, width):
    """构造显式有限道路走廊；端部余量只用于几何接缝，不代替地表检查。"""
    delta = (end[0] - start[0], end[1] - start[1])
    length = math.hypot(*delta)
    if not length:
        return rectangle(start, width / 2)
    normal = (-delta[1] / length * width / 2, delta[0] / length * width / 2)
    return [(start[0] - normal[0], start[1] - normal[1]), (end[0] - normal[0], end[1] - normal[1]),
            (end[0] + normal[0], end[1] + normal[1]), (start[0] + normal[0], start[1] + normal[1])]


def add_road_access(definition, access):
    """把设施入口接到现有可见道路节点，保持底图及桥梁身份。"""
    if access is None:
        return definition
    if not isinstance(access, dict) or access.get('mapId') != definition['mapId'] or not isinstance(access.get('connections'), list):
        raise ValueError('设施道路接入与地图版本不一致')
    nodes = {node['id']: node for node in definition['nodes']}
    roads = {road['id']: road for road in definition['roads']}
    for connection in access['connections']:
        identity, start_id = connection['id'], connection['startId']
        horizontal, depth, width = (connection[key] for key in ('x', 'z', 'width'))
        start = nodes.get(start_id)
        if (not isinstance(identity, str) or not identity or identity in nodes or identity in roads
                or start is None or not all(type(value) in (int, float) and math.isfinite(value)
                                            for value in (horizontal, depth, width))
                or not 0 < horizontal < definition['width'] or not 0 < depth < definition['length']
                or width < 10 or (horizontal, depth) == (start['x'], start['z'])):
            raise ValueError('设施道路接入坐标、宽度或节点无效：' + str(identity))
        nodes[identity] = dict(id=identity, x=horizontal, z=depth)
        roads[identity] = dict(id=identity, startId=start_id, endId=identity, isBridge=False, width=width, surfaceHeight=0)
    return dict(definition, nodes=list(nodes.values()), roads=list(roads.values()))


def road_junctions(roads):
    """使用相接路段中最窄的宽度填平端部接缝，桥面接缝沿用独立接坡。"""
    widths, bridge_nodes = {}, set()
    for road in roads:
        for identity in (road['startId'], road['endId']):
            widths[identity] = min(widths.get(identity, road['width']), road['width'])
            if road['isBridge']:
                bridge_nodes.add(identity)
    return {identity: width / 2 for identity, width in widths.items() if identity not in bridge_nodes}


def crossing_layers(road_access):
    """记录短桥的有限桥面，桥下地表仍沿用原地图。"""
    from backend.fivepoint_route_graph import short_crossings
    return [dict(id='bridge-deck:crossing:' + identity, road_id=identity, polygon=corridor(start, end, width))
            for identity, start, end, width, _, _ in short_crossings(road_access)]


def forest_regions(parts):
    """将显式林底面按共顶点合并为连通覆盖，不从树木颜色或旧30米网格推断。"""
    polygons, parents, vertices = [], [], {}

    def root(identity):
        while parents[identity] != identity:
            parents[identity] = parents[parents[identity]]
            identity = parents[identity]
        return identity

    for part in parts:
        if part['layer'] != 'scrub' or part['material'] != 'ForestFloor':
            continue
        for offset in range(0, len(part['triangles']), 3):
            polygon = [(part['vertices'][index * 3], part['vertices'][index * 3 + 2])
                       for index in part['triangles'][offset:offset + 3]]
            if abs(area(polygon)) <= 1e-12:
                continue
            if area(polygon) < 0:
                polygon.reverse()
            identity = len(polygons)
            polygons.append(polygon)
            parents.append(identity)
            for point in polygon:
                key = tuple(round(value, 8) for value in point)
                if key in vertices:
                    parents[root(identity)] = root(vertices[key])
                else:
                    vertices[key] = identity
    groups = {}
    for identity, polygon in enumerate(polygons):
        groups.setdefault(root(identity), []).append(polygon)
    return [dict(id=f'forest-{index:04}', polygons=polygons) for index, polygons in enumerate(groups.values())]


def source_annotations(parts):
    """保留当前地图明确的地表和实体角色，缺失标注不能回落成底层草地。"""
    supports, solids = [], []
    repaired = any(part['layer'] == 'rule_ground' for part in parts)
    buildings = {'settlement', 'logistics', 'facilities', 'central_village', 'village'}
    for part in parts:
        layer, material = part['layer'], part['material']
        terrain, priority = None, 0
        if layer == 'rule_ground':
            terrain = material
            priority = {'open': 0, 'field': 100, 'dense_forest': 150, 'sparse_forest': 150,
                        'water': 200, 'mud': 200, 'gravel': 300, 'road': 500}[material]
        elif layer in ('terrain', 'landscape') and material in ('GroundLow', 'GroundHigh'):
            terrain = 'open'
        elif layer == 'farmland' and material in ('FieldGreen', 'FieldGold'):
            terrain, priority = 'field', 100
        elif layer == 'scrub' and material == 'ForestFloor':
            terrain, priority = 'dense_forest', 150
        elif material in ('Water', 'Mud') and layer in ('water', 'landscape', 'terrain'):
            terrain, priority = material.lower(), 200
        elif layer in buildings | {'routes'} and material in ('Asphalt', 'Paving', 'Gravel', 'Grass'):
            terrain = {'Asphalt': 'road', 'Paving': 'road', 'Gravel': 'gravel', 'Grass': 'open'}[material]
            priority = 500 if layer == 'routes' else 300
        elif layer in buildings and material != 'Marking':
            solids.append(part['name'])
        if terrain and (not repaired or layer == 'rule_ground'):
            supports.append(dict(part_id=part['name'], terrain=terrain, priority=priority))
    return supports, solids


def build_semantics(definition_raw, geometry_raw, points_raw, navigation=None, access=None, road_access_raw=None):
    """编制可审阅的候选规则地图；生成候选不表示通过验收或修改显示资产。"""
    definition, geometry, layout = map(json.loads, (definition_raw, geometry_raw, points_raw))
    if navigation:
        geometry['parts'].extend(navigation['parts'])
    validate_points(layout, definition)
    road_access = json.loads(road_access_raw) if road_access_raw is not None else None
    if road_access_raw is not None:
        definition = add_road_access(definition, road_access)
    supports, solids = source_annotations(geometry['parts'])
    nodes = {node['id']: dict(id=node['id'], xy=[node['x'], node['z']]) for node in definition['nodes']}
    edges = [dict(id=road['id'], start=road['startId'], end=road['endId']) for road in definition['roads']]
    corridors = [dict(id=road['id'], polygon=corridor(nodes[road['startId']]['xy'], nodes[road['endId']]['xy'], road['width']))
                 for road in definition['roads']]
    corridors.extend(dict(id='turn:' + identity, polygon=rectangle(nodes[identity]['xy'], half_width))
                     for identity, half_width in road_junctions(definition['roads']).items())
    bridges = []
    for road in definition['roads']:
        if road['isBridge']:
            bridges.append(dict(id='bridge-deck:bridge:' + road['id'], road_id=road['id'],
                                polygon=corridor(nodes[road['startId']]['xy'], nodes[road['endId']]['xy'], road['width'])))
    points = []
    for point in layout['points']:
        location = [point['x'], point['z']]
        identity = 'capture:' + point['id']
        nodes[identity] = dict(id=identity, xy=location)
        layer = 'bridge-deck:bridge:' + point['bridgeRoadId'] if point['support'] == 'bridge_deck' else 'ground'
        points.append(dict(point_id=point['id'], name=point['name'], xy=location, layer=layer, radius_m=point['radius']))
        corridors.append(dict(id=identity + ':turn', polygon=rectangle(location, 5)))
        # 接入走廊是此次地图编制的明确新增规则区域，仍须通过完整实际三角面验收。
        nearest = sorted(definition['roads'], key=lambda road: _road_distance(location, road, nodes))[:2]
        for ordinal, road in enumerate(nearest):
            first, last = nodes[road['startId']]['xy'], nodes[road['endId']]['xy']
            projection = _projection(location, first, last)
            entry_id = identity + ':entry:' + str(ordinal)
            nodes[entry_id] = dict(id=entry_id, xy=list(projection))
            edges.append(dict(id=entry_id, start=identity, end=entry_id))
            for endpoint in (road['startId'], road['endId']):
                edges.append(dict(id=entry_id + ':' + endpoint, start=entry_id, end=endpoint))
            corridors.append(dict(id=entry_id, polygon=corridor(location, projection, 20)))
    deployment = [dict(side=zone['side'], polygon=rectangle(((zone['minX'] + zone['maxX']) / 2,
                                                           (zone['minZ'] + zone['maxZ']) / 2),
                                                          (zone['maxX'] - zone['minX']) / 2, (zone['maxZ'] - zone['minZ']) / 2))
                  for zone in definition['deploymentZones']]
    result = dict(schema_version=SCHEMA, rule_version=VERSION, terrain_version=TERRAIN_VERSION,
                map_id=definition['mapId'], source_sha256=digest(definition_raw), geometry_sha256=digest(geometry_raw),
                points_sha256=digest(points_raw),
                policies=dict(base_ground='approved_open_policy_2026-11-15', forest='published_forest_floor_connected_dense',
                              task_access='two_nearest_roads_20m_explicit_candidate', unknown='forbidden',
                              footprint='circumscribed_64_sides_maximum_outward_error_0.005m'),
                support_layers=supports, solid_parts=solids, forest_regions=forest_regions(geometry['parts']),
                bridge_layers=bridges + crossing_layers(road_access), point_surfaces=points, deployment_regions=deployment,
                corridors=corridors, route_nodes=list(nodes.values()), route_edges=edges,
                camp_service_regions=deepcopy(deployment), docking_surfaces=deepcopy(deployment),
                service_policy='region_intersect_legal_continuous_ground',
                docking_policy='region_intersect_legal_ground',
                fairness=dict(relative_tolerance=.05, absolute_seconds=5), capacity_per_side=30)
    if navigation:
        result['navigation_policy'] = navigation['repair_policy']
        from backend.fivepoint_route_graph import node_routes
        result = node_routes(result, access)
    if road_access_raw is not None:
        from backend.fivepoint_route_graph import apply_detours
        result = apply_detours(result, road_access)
        result['road_access_sha256'] = digest(road_access_raw)
    return result


def _projection(point, first, last):
    """返回有限路段的正交投影，不延长道路越过正式端点。"""
    delta = tuple(right - left for left, right in zip(first, last))
    squared = sum(value * value for value in delta)
    ratio = max(0, min(1, sum((value - start) * direction for value, start, direction in zip(point, first, delta)) / squared)) if squared else 0
    return tuple(start + direction * ratio for start, direction in zip(first, delta))


def _road_distance(point, road, nodes):
    """仅用于编制候选接入，不作为正式路线或可达性证明。"""
    projection = _projection(point, nodes[road['startId']]['xy'], nodes[road['endId']]['xy'])
    return math.dist(point, projection), road['id']


def require_navigation(navigation, definition, hashes):
    """正式修复网格必须绑定原始显示三角面和五点布局，不能替换成未注明来源的平面。"""
    if (navigation.get('schema_version') != 'qinglan-fivepoint-navigation-v1'
            or navigation.get('map_id') != definition['mapId']
            or any(navigation.get(field) != hashes[source] for field, source in
                   (('source_sha256', 'definition'), ('geometry_sha256', 'geometry'), ('points_sha256', 'points')))
            or navigation.get('repair_policy') != 'common_actual_support_triangles_bridge_height_preserved_v1'
            or navigation.get('generator_sha256') != digest(Path(__file__).with_name('fivepoint_navigation_repair.py').read_bytes())
            or not navigation.get('parts')):
        raise ValueError('正式通行修复网格的来源、策略或地表数据不一致')


def validate_semantics(definition, geometry, layout, semantics, hashes, road_access=None):
    """严格检查结构和来源引用，禁止用true或非空字符串充当地图语义。"""
    def demand(condition, message):
        if not condition:
            raise ValueError(message)

    demand(isinstance(semantics, dict) and semantics.get('schema_version') == SCHEMA, '规则地图格式无效')
    demand(semantics.get('rule_version') == VERSION and semantics.get('terrain_version') == TERRAIN_VERSION,
           '规则或地形版本不一致')
    demand(definition['mapId'] == geometry['mapId'] == semantics.get('map_id')
           and definition['contentHash'] == geometry['contentHash'], '显示地图与规则地图身份不一致')
    demand(all(semantics.get(field) == hashes[source] for field, source in
               (('source_sha256', 'definition'), ('geometry_sha256', 'geometry'), ('points_sha256', 'points'))),
           '规则地图未绑定当前显示定义、三角面或五点配置摘要')
    validate_points(layout, definition)
    for field in ('support_layers', 'solid_parts', 'forest_regions', 'bridge_layers', 'point_surfaces',
                  'deployment_regions', 'corridors', 'route_nodes', 'route_edges', 'camp_service_regions', 'docking_surfaces'):
        demand(type(semantics.get(field)) is list, field + '必须提供明确列表，不能用布尔值代替')
    parts = {part['name']: part for part in geometry['parts']}
    demand(len(parts) == len(geometry['parts']), '发布三角面标识重复')
    annotations = semantics['support_layers']
    demand(bool(annotations) and all(isinstance(item, dict) and item.get('part_id') in parts
           and item.get('terrain') in ('open', 'field', 'road', 'gravel', 'sparse_forest', 'dense_forest', 'water', 'mud', 'unknown')
           and type(item.get('priority')) is int for item in annotations), '支撑面引用、分类或覆盖优先级无效')
    demand(len({item['part_id'] for item in annotations}) == len(annotations), '支撑面不能重复标注')
    demand(all(type(identity) is str and identity in parts for identity in semantics['solid_parts']), '实体面引用不存在')
    demand(not set(semantics['solid_parts']).intersection(item['part_id'] for item in annotations), '实体面不能同时标为可行地表')
    expected_supports, expected_solids = source_annotations(geometry['parts'])
    demand(sorted(annotations, key=lambda item: item['part_id']) == sorted(expected_supports, key=lambda item: item['part_id'])
           and sorted(semantics['solid_parts']) == sorted(expected_solids), '地表或实体标注遗漏，或与当前资产明确分类不一致')

    def position(value):
        return (isinstance(value, (tuple, list)) and len(value) == 2 and
                all(type(coordinate) in (int, float) and math.isfinite(coordinate) for coordinate in value))

    def polygon(value):
        if not isinstance(value, (tuple, list)) or len(value) < 3 or not all(position(point) for point in value) or area(value) <= 0:
            return False
        return all((middle[0] - first[0]) * (last[1] - middle[1]) - (middle[1] - first[1]) * (last[0] - middle[0]) >= 0
                   for first, middle, last in zip(value, value[1:] + value[:1], value[2:] + value[:2]))

    for field in ('bridge_layers', 'deployment_regions', 'corridors', 'docking_surfaces', 'camp_service_regions'):
        demand(all(isinstance(item, dict) and polygon(item.get('polygon')) for item in semantics[field]), field + '包含无效凸区域')
    demand({item.get('side') for item in semantics['deployment_regions']} == {'red', 'blue'}, '双方部署区不完整')
    demand(all(isinstance(region, dict) and isinstance(region.get('id'), str) and type(region.get('polygons')) is list
               and bool(region['polygons']) and all(polygon(mask) for mask in region['polygons'])
               for region in semantics['forest_regions']), '森林连通区域无效')
    demand(len({item['id'] for item in semantics['forest_regions']}) == len(semantics['forest_regions']), '森林连通区域标识重复')
    demand(canonical(semantics['forest_regions']) == canonical(forest_regions(geometry['parts'])), '森林覆盖或连通分组与发布林底几何不一致')
    expected_bridges = [dict(id='bridge-deck:bridge:' + road['id'], road_id=road['id'],
                            polygon=corridor(next([node['x'], node['z']] for node in definition['nodes'] if node['id'] == road['startId']),
                                             next([node['x'], node['z']] for node in definition['nodes'] if node['id'] == road['endId']), road['width']))
                        for road in definition['roads'] if road['isBridge']]
    demand(canonical(semantics['bridge_layers']) == canonical(expected_bridges + crossing_layers(road_access)),
           '桥面层缺失或其有限区域与显示桥梁不一致')
    nodes = semantics['route_nodes']
    demand(bool(nodes) and all(isinstance(node, dict) and isinstance(node.get('id'), str) and position(node.get('xy')) for node in nodes), '路线节点无效')
    identities = {node['id'] for node in nodes}
    demand(len(identities) == len(nodes), '路线节点标识重复')
    edges = semantics['route_edges']
    demand(bool(edges) and all(isinstance(edge, dict) and isinstance(edge.get('id'), str) and edge.get('start') in identities
                              and edge.get('end') in identities and edge['start'] != edge['end'] for edge in edges), '路线边引用无效')
    demand(len({edge['id'] for edge in edges}) == len(edges), '路线边标识重复')
    expected = {point['id']: point for point in layout['points']}
    demand(len(semantics['point_surfaces']) == 5, '必须明确五个计分点有效面')
    for point in semantics['point_surfaces']:
        original = expected.get(point.get('point_id'))
        demand(original is not None and point.get('xy') == [original['x'], original['z']]
               and point.get('radius_m') == 250 and point.get('layer') ==
               ('ground' if original['support'] == 'ground' else 'bridge-deck:bridge:' + original['bridgeRoadId']),
               '五点位置、半径或支撑层与当前显示配置不符')
    demand(len({point['point_id'] for point in semantics['point_surfaces']}) == 5, '计分点标识重复')
    demand(type(semantics.get('capacity_per_side')) is int and 1 <= semantics['capacity_per_side'] <= 30, '地图容量须在当前软件已声明范围内')
    demand(semantics.get('fairness') == dict(relative_tolerance=.05, absolute_seconds=5), '公平验收容差必须沿用当前总册')
    for anchor in semantics['camp_service_regions']:
        demand(anchor.get('side') in ('red', 'blue'), '服务区域归属无效')
    demand(semantics.get('service_policy') == 'region_intersect_legal_continuous_ground'
           and semantics.get('docking_policy') == 'region_intersect_legal_ground', '服务及起降区域须与实际合法地表取交集')


def check_geometry(definition, geometry, semantics, map_hash, road_access=None):
    """执行真实地图验收，任何失败均返回可定位证据，不用历史演示结果替代。"""
    runtime = PublishedMapGeometry(definition, geometry, semantics, map_hash)
    checks = []
    side_names = dict(red='红方', blue='蓝方')
    kind_names = dict(ground='坦克', support='保障车')

    def check(identity, passed, message, **details):
        checks.append(dict(id=identity, passed=bool(passed), message=message, **details))

    audit = inspect_map(definition, geometry)
    bridges = inspect_bridge_corridors(definition, geometry)
    check('bridge_approaches', audit['geometry_ready'] and all(item['passed'] for item in bridges),
          '三座桥六端接坡及九条连续线检查', endpoints=audit['bridge_ends'], corridors=bridges)
    from backend.fivepoint_route_graph import short_crossings
    for identity, first, last, _, _, _ in short_crossings(road_access):
        length = math.dist(first, last)
        direction = tuple((right - left) / length for left, right in zip(first, last))
        start = tuple(value - delta * 105 for value, delta in zip(first, direction))
        end = tuple(value + delta * 105 for value, delta in zip(last, direction))
        for kind in ('ground', 'support'):
            details = {}
            passage = runtime.trace(start, end, kind, 'red', authorized=False, block_camps=False, diagnostics=details)
            check('crossing:' + identity + ':' + kind, bool(passage), identity + kind_names[kind] + '桥面和两端接坡',
                  failure=details)
    for point in semantics['point_surfaces']:
        for kind in ('ground', 'support'):
            location = point['xy']
            valid = runtime.layer_at(location) == point['layer'] and runtime.covered(
                footprint(location, location, 3 if kind == 'ground' else 4), kind, maximum_grade=.1)
            check('point:' + point['point_id'] + ':' + kind, valid,
                  point['point_id'] + ('坦克' if kind == 'ground' else '保障车') + '完整合法驻留面', xy=location)
    point_pairs = [(first, last) for index, first in enumerate(semantics['point_surfaces']) for last in semantics['point_surfaces'][index + 1:]]
    check('point_separation', all(math.dist(first['xy'], last['xy']) > 500 for first, last in point_pairs), '五点有效区域互不重叠')
    # 先验证每条真实道路；路网连通不能只检查图中存在边。
    accepted = {}
    for kind in ('ground', 'support'):
        accepted[kind] = {identity: runtime.edge(identity, kind) for identity in sorted(runtime.edges)}
        invalid = [identity for identity, passage in accepted[kind].items() if passage is None]
        compiled = semantics.get('navigation_policy') == 'common_actual_support_triangles_bridge_height_preserved_v1'
        components = []
        remaining = set(runtime.graph)
        while remaining:
            queue = [min(remaining)]
            remaining.remove(queue[0])
            for identity in queue:
                for neighbor, edge in runtime.graph[identity]:
                    if neighbor in remaining and accepted[kind][edge] is not None:
                        remaining.remove(neighbor)
                        queue.append(neighbor)
            components.append(sorted(queue))
        failed_detours = [identity for identity in invalid if identity.startswith('detour:')]
        check('roads:' + kind, not failed_detours and (compiled or not invalid), kind_names[kind] + '逐段完整扫掠与接坡',
              invalid_edges=invalid, total_edges=len(accepted[kind]), passable_edges=len(accepted[kind]) - len(invalid),
              connected_components=sorted(components, key=lambda component: (-len(component), component[0])),
              all_roads_passable=not invalid and len(components) == 1)
        checks[-1]['closed_edges'] = invalid if compiled else []
        checks[-1]['failures'] = [dict(edge_id=identity, **runtime.edge_errors.get((identity, kind), {})) for identity in invalid]
    # 部署区与路网交界的节点必须由地图编制明确提供；不把兵营位置当作公平起跑线。
    travel_times = {}
    for kind in ('ground', 'support'):
        for side in ('red', 'blue'):
            origins = [node for node in semantics['route_nodes'] if any(
                zone['side'] == side and runtime._inside(node['xy'], zone['polygon']) for zone in semantics['deployment_regions'])]
            elapsed, queue = {}, []
            for node in origins:
                heapq.heappush(queue, (0., node['id']))
            while queue:
                seconds, identity = heapq.heappop(queue)
                if identity in elapsed:
                    continue
                elapsed[identity] = seconds
                for target, edge_id in runtime.graph[identity]:
                    passage = accepted[kind][edge_id]
                    if passage is None or target in elapsed:
                        continue
                    cost = sum(float(segment_cost(kind, item['terrain'], item['length'], item['longitudinal'], item['cross'])['seconds']) for item in passage)
                    heapq.heappush(queue, (seconds + cost, target))
            for point in semantics['point_surfaces']:
                seconds = elapsed.get('capture:' + point['point_id'])
                travel_times[kind, side, point['point_id']] = seconds
                check('route:' + kind + ':' + side + ':' + point['point_id'], seconds is not None,
                      side_names[side] + kind_names[kind] + '至' + point['point_id'] + '进出路线', seconds=seconds)
                if point['point_id'] in (('P-01', 'P-02') if side == 'red' else ('P-03', 'P-04')):
                    count = independent_approaches(runtime, accepted[kind], {node['id'] for node in origins}, 'capture:' + point['point_id'])
                    check('independent:' + kind + ':' + side + ':' + point['point_id'], count >= 2,
                          side_names[side] + kind_names[kind] + '至' + point['point_id'] + '两条独立接近路线', independent_routes=count)
        for first, last in (('P-01', 'P-03'), ('P-02', 'P-04'), ('P-05', 'P-05')):
            red, blue = travel_times[kind, 'red', first], travel_times[kind, 'blue', last]
            passed = red is not None and blue is not None and abs(red - blue) <= max(5, min(red, blue) * .05)
            check('fairness:' + kind + ':' + first, passed, kind_names[kind] + '双方对应点最快到达时间公平验收', red_seconds=red, blue_seconds=blue)
    check('camp_service_regions', {item['side'] for item in semantics['camp_service_regions']} == {'red', 'blue'}, '双方明确的合法服务锚点')
    for side in ('red', 'blue'):
        # 区域为候选面与合法实际地表的交集；记录至少一处完整起降占地的证据。
        candidates = [node['xy'] for node in semantics['route_nodes'] if any(
            region.get('side') == side and runtime._inside(node['xy'], region['polygon']) for region in semantics['docking_surfaces'])]
        legal = next((point for point in candidates if runtime.covered(footprint(point, point, 3), 'support', maximum_grade=.05, docking=True)), None)
        check('docking_surfaces:' + side, legal is not None, side_names[side] + '完整合法无人机起降占地', xy=legal)
    return checks, runtime


def validate_deployment(state, runtime, points):
    """冻结前逐局检查玩家部署；失败不移动单位、不改兵营或确认状态。"""
    failures, camps, service_anchors = [], [], []
    for camp in state['camps']:
        point = meters(camp['position'])
        shape = rectangle(point, 30)
        valid = (runtime.layer_at(point) == 'ground' and runtime.covered(shape, 'support', maximum_grade=.05, camp=True)
                 and any(zone['side'] == camp['side'] and not subtract(shape, zone['polygon'])[0]
                         for zone in runtime.semantics['deployment_regions']))
        if not valid:
            failures.append(camp['camp_id'] + '：兵营完整占地、5%坡度或部署区校验失败')
        if any(math.dist(point, objective['xy']) <= 350 for objective in points):
            failures.append(camp['camp_id'] + '：100米服务区与计分区相交')
        camps.append(dict(camp_id=camp['camp_id'], side=camp['side'], unit_type=camp['unit_type'],
                          position=dict(xy=list(point), layer='ground')))
    for index, camp in enumerate(camps):
        if any(intersects(rectangle(camp['position']['xy'], 30), rectangle(other['position']['xy'], 30)) for other in camps[index + 1:]):
            failures.append(camp['camp_id'] + '：兵营占地相互重叠')
        anchors = []
        for offset in ((45, 0), (-45, 0), (0, 45), (0, -45), (50, 50), (-50, 50), (50, -50), (-50, -50)):
            center = camp['position']['xy']
            point = tuple(left + right for left, right in zip(center, offset))
            shape = footprint(point, point, 4)
            if (any(region['side'] == camp['side'] and not subtract(shape, region['polygon'])[0] for region in runtime.semantics['camp_service_regions'])
                    and runtime.covered(shape, 'support', maximum_grade=.05, docking=True)
                    and runtime.trace(center, point, 'support', camp['side'], authorized=False, block_camps=False) is not None):
                anchors.append(dict(camp_id=camp['camp_id'], side=camp['side'], xy=list(point)))
        if not anchors:
            failures.append(camp['camp_id'] + '：100米内没有合法服务锚点')
        service_anchors.extend(anchors)
    for unit in state['units']:
        point = meters(unit['position'])
        kind = unit['unit_type']
        shape = footprint(point, point, 4 if kind == 'support' else 3)
        valid = (runtime.layer_at(point) == 'ground' and runtime._authorized(shape, unit['side'])
                 and any(zone['side'] == unit['side'] and not subtract(shape, zone['polygon'])[0]
                         for zone in runtime.semantics['deployment_regions'])
                 and runtime.covered(shape, 'support' if kind == 'recon' else kind,
                                     maximum_grade=.05 if kind == 'recon' else .1, docking=kind == 'recon')
                 and not any(intersects(shape, rectangle(camp['position']['xy'], 30)) for camp in camps))
        if not valid:
            failures.append(unit['unit_id'] + '：完整初始占地、停靠面或静态阻挡校验失败')
    if failures:
        raise ServiceError(422, 'FIVEPOINT_DEPLOYMENT_INVALID', '；'.join(failures))
    runtime = deepcopy_runtime(runtime)
    runtime.camps = camps
    runtime.service_anchors = service_anchors
    return runtime


def independent_approaches(runtime, passages, origins, destination):
    """用节点拆分检验两条不共享中间瓶颈的接入路径，不将平行重复边计数两次。"""
    capacities = {}

    def connect(first, last, capacity):
        capacities[first, last] = capacity
        capacities.setdefault((last, first), 0)

    source, sink = ('source', ''), ('sink', '')
    for identity in runtime.nodes:
        connect(('in', identity), ('out', identity), 2 if identity in origins or identity == destination else 1)
    for identity in origins:
        connect(source, ('in', identity), 2)
    connect(('out', destination), sink, 2)
    for identity, segments in passages.items():
        if segments is None:
            continue
        edge = runtime.edges[identity]
        connect(('out', edge['start']), ('in', edge['end']), 1)
        connect(('out', edge['end']), ('in', edge['start']), 1)
    flow = 0
    while flow < 2:
        predecessors, pending = {source: None}, [source]
        for first in pending:
            for (origin, target), capacity in capacities.items():
                if origin == first and capacity > 0 and target not in predecessors:
                    predecessors[target] = first
                    pending.append(target)
            if sink in predecessors:
                break
        if sink not in predecessors:
            break
        target = sink
        while predecessors[target] is not None:
            origin = predecessors[target]
            capacities[origin, target] -= 1
            capacities[target, origin] += 1
            target = origin
        flow += 1
    return flow


def deepcopy_runtime(runtime):
    """共享只读大地图索引，仅隔离本局兵营，防止不同对局互相污染。"""
    from copy import copy
    result = copy(runtime)
    result.camps = []
    result.service_anchors = []
    result.route_cache = {}
    result.service_cache = {}
    result.edge_cache = runtime.edge_cache
    result.edge_errors = runtime.edge_errors
    return result


def publish(root=PROJECT_ROOT):
    """核验固定路径的候选地图并原子保存报告；不接受HTTP传入任意文件路径。"""
    root = Path(root)
    with _LOCK:
        before = fingerprint(root)
        missing = [identity for identity, path in SOURCE_FILES.items() if identity not in ('navigation', 'access', 'road_access')
                   and not (root / path).is_file()]
        if missing:
            report = dict(schema_version=REPORT_SCHEMA, rule_version=VERSION, release_ready=False,
                          checks=[dict(id='file:' + identity, passed=False, message='缺少' + SOURCE_FILES[identity]) for identity in missing])
        else:
            raw = {identity: (root / path).read_bytes() for identity, path in SOURCE_FILES.items() if (root / path).is_file()}
            hashes = {identity: digest(value) for identity, value in raw.items()}
            compiler = {path.name: digest(path.read_bytes()) for path in IMPLEMENTATION_FILES}
            map_hash = digest(canonical(dict(rule_version=VERSION, terrain_version=TERRAIN_VERSION, sources=hashes,
                                            compiler=compiler)).encode('utf-8'))
            report = dict(schema_version=REPORT_SCHEMA, rule_version=VERSION, terrain_version=TERRAIN_VERSION,
                          map_hash=map_hash, sources=hashes, compiler=compiler, release_ready=False, checks=[])
            try:
                definition, geometry, layout, semantics = [json.loads(raw[key]) for key in ('definition', 'geometry', 'points', 'semantics')]
                road_access = json.loads(raw['road_access']) if 'road_access' in raw else None
                if semantics.get('road_access_sha256') != hashes.get('road_access'):
                    raise ValueError('规则路网与设施道路接入版本不一致')
                if 'navigation' in raw:
                    navigation = json.loads(raw['navigation'])
                    require_navigation(navigation, definition, hashes)
                    if navigation.get('road_access_sha256') != hashes.get('road_access'):
                        raise ValueError('通行网格与设施道路接入版本不一致')
                    if 'access' in raw and navigation.get('access_sha256') != hashes['access']:
                        raise ValueError('通行网格与公开接入道路修复版本不一致')
                    if 'access' in raw and canonical(semantics.get('access_repair')) != canonical(json.loads(raw['access'])):
                        raise ValueError('路线权限与公开接入道路修复版本不一致')
                    geometry['parts'].extend(navigation['parts'])
                elif semantics.get('navigation_policy'):
                    raise ValueError('声明修复策略但缺少正式通行网格，拒绝发布')
                validate_semantics(definition, geometry, layout, semantics, hashes, road_access)
                checks, runtime = check_geometry(definition, geometry, semantics, map_hash, road_access)
                report['checks'] = [dict(id='semantics', passed=True, message='规则语义、森林连通、三角面角色及来源摘要一致')] + checks
                report['release_ready'] = all(check['passed'] for check in checks)
                report['road_network_ready'] = all(check['all_roads_passable'] for check in checks if check['id'].startswith('roads:'))
                if fingerprint(root) != before:
                    report['release_ready'] = False
                    report['checks'].append(dict(id='sources_changed', passed=False, message='验收期间地图文件发生变化，请重新发布'))
                if report['release_ready']:
                    binding = dict(map_hash=map_hash, deployment_layer='ground', capacity_per_side=semantics['capacity_per_side'],
                                   points=deepcopy(semantics['point_surfaces']), source_sha256=hashes['definition'])
                    _VERIFIED[str(root.resolve())] = (before, binding, runtime)
            except (ValueError, KeyError, TypeError, RuleViolation, ServiceError) as error:
                report['checks'].append(dict(id='map_validation', passed=False, message=str(error)))
        report['blockers'] = [item['message'] for item in report['checks'] if not item['passed']]
        if not report['release_ready']:
            _VERIFIED.pop(str(root.resolve()), None)
        report['fingerprint'] = [list(item) for item in before]
        write_json(root / REPORT_FILE, report)
        return report


@lru_cache(maxsize=4)
def _read_status(path, modified, size):
    """缓存只读报告，避免工作台三秒轮询重复加载百万三角面。"""
    try:
        value = json.loads(Path(path).read_bytes())
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}


def status(root=PROJECT_ROOT):
    """提供公开地图发布状态，不包含当前对局私有名册或部署坐标。"""
    root = Path(root)
    path = root / REPORT_FILE
    if not path.exists():
        return dict(release_ready=False, blockers=['当前地图尚未执行正式发布验收'], checks=[], status='not_published')
    stamp = path.stat()
    report = deepcopy(_read_status(str(path), stamp.st_mtime_ns, stamp.st_size))
    current = [list(item) for item in fingerprint(root)]
    if report.get('schema_version') != REPORT_SCHEMA or report.get('fingerprint') != current:
        return dict(release_ready=False, blockers=['地图、五点配置或规则语义已变化，需要重新执行发布验收'], checks=[], status='stale')
    report.pop('fingerprint', None)
    report['status'] = 'released' if report.get('release_ready') else 'rejected'
    return report


def load(state, root=PROJECT_ROOT):
    """正式冻结和每步执行共用同一验证入口，不能通过修改报告的布尔值绕过。"""
    root = Path(root)
    with _LOCK:
        key = str(root.resolve())
        cached = _VERIFIED.get(key)
        if not cached or cached[0] != fingerprint(root):
            report = status(root)
            if report.get('release_ready'):
                report = publish(root)
            if not report.get('release_ready'):
                raise ServiceError(409, 'FIVEPOINT_MAP_NOT_RELEASED', '地图发布未通过：' + '；'.join(report['blockers']))
            cached = _VERIFIED.get(key)
        _, binding, runtime = cached
        if state['manifest'].get('map_source_sha256') != binding['source_sha256']:
            raise ServiceError(409, 'FIVEPOINT_MAP_CHANGED', '本局底图与已发布规则地图不一致')
        if 'fivepoint' in state:
            runtime.verify(state['fivepoint']['frozen']['map_hash'])
            geometry = deepcopy_runtime(runtime)
            geometry.camps = deepcopy(state['fivepoint']['frozen']['camps'])
            geometry.service_anchors = deepcopy(state['fivepoint']['frozen'].get('camp_service_anchors', []))
        else:
            geometry = validate_deployment(state, runtime, binding['points'])
        return deepcopy(binding), geometry


def main():
    """提供候选编制和正式发布命令；候选生成绝不隐式启用当前对局。"""
    parser = argparse.ArgumentParser(description='编制并验收当前五点规则地图')
    parser.add_argument('--prepare', action='store_true', help='从当前发布三角面编制候选规则文件，已有文件不覆盖')
    parser.add_argument('--rebuild', action='store_true', help='明确重新编制规则候选，接入已修复的正式通行网格和公开道路调整')
    parser.add_argument('--publish', action='store_true', help='执行真实几何、通路和公平验收并保存发布报告')
    parser.add_argument('--require-all-roads', action='store_true', help='任何道路禁行或路网断开时以失败退出')
    options = parser.parse_args()
    if options.prepare or options.rebuild:
        path = PROJECT_ROOT / SEMANTICS_FILE
        if path.exists() and not options.rebuild:
            raise SystemExit('候选规则文件已存在，拒绝覆盖人工编制内容')
        folder = PROJECT_ROOT / MAP_FOLDER
        navigation_path, access_path, road_access_path = (PROJECT_ROOT / SOURCE_FILES[key]
                                                          for key in ('navigation', 'access', 'road_access'))
        navigation = json.loads(navigation_path.read_bytes()) if navigation_path.exists() else None
        access = json.loads(access_path.read_bytes()) if access_path.exists() else None
        candidate = build_semantics(*[(folder / name).read_bytes() for name in ('map-definition.json', 'map-geometry.json', 'capture-points.json')],
                                    navigation=navigation, access=access,
                                    road_access_raw=road_access_path.read_bytes() if road_access_path.exists() else None)
        write_json(path, candidate)
    result = publish() if options.publish else status()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    ready = result.get('release_ready') and (not options.require_all_roads or result.get('road_network_ready'))
    raise SystemExit(0 if ready else 1)


if __name__ == '__main__':
    main()
