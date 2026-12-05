"""从现有地形三角面编制修复后的正式通行几何，不移动建筑、桥梁、五点或部署。"""

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path

from backend.fivepoint_delivery import PROJECT_ROOT, MAP_FOLDER
from backend.fivepoint_map_runtime import area, clip, positive_area, subtract, rectangle
from backend.fivepoint_surfaces import SurfaceIndex


NAVIGATION_FILE = 'backend/fivepoint-navigation.json'
SCHEMA = 'qinglan-fivepoint-navigation-v1'
GENERATOR_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def split(polygon, first, last):
    """沿真实接缝切开整个多边形，两侧均保留，不用高程采样猜测缺口。"""
    return [piece for piece in (clip(polygon, first, last), clip(polygon, first, last, False)) if positive_area(piece)]


def build(definition_raw, geometry_raw, points_raw, access=None, road_access_raw=None):
    """生成同源且连续的规则支撑面，去除路面与农田的绘制抬升造成的物理台阶。

    Args:
        definition_raw: 保持原样的显示地图定义字节。
        geometry_raw: 包含已修复桥头的原始发布三角面字节。
        points_raw: 保持原样的五点布局字节。

    Returns:
        显式、可验收的正式通行几何与源摘要；不改动原显示文件或玩家数据。
    """
    definition, geometry = json.loads(definition_raw), json.loads(geometry_raw)
    from backend.fivepoint_map_release import add_road_access, corridor, road_junctions, source_annotations
    from backend.fivepoint_route_graph import (detour_segments, road_grade_delta, road_grade_offsets,
                                             short_crossings)
    road_access = json.loads(road_access_raw) if road_access_raw is not None else None
    if road_access_raw is not None:
        definition = add_road_access(definition, road_access)
    grade_offsets = road_grade_offsets(road_access, definition)
    if grade_offsets:
        step_x = definition['width'] / (definition['heightColumns'] - 1)
        step_z = definition['length'] / (definition['heightRows'] - 1)
    nodes = {node['id']: (node['x'], node['z']) for node in definition['nodes']}
    bridges = []
    def bridge_profile(identity, first, last, width, height, end_height=None):
        """把已有桥与新增短桥转成同一有限范围的接坡参数。"""
        length = math.dist(first, last)
        direction = tuple((right - left) / length for left, right in zip(first, last))
        return dict(id=identity, first=first, last=last, length=length, direction=direction,
                    normal=(-direction[1], direction[0]), half_width=width / 2, height=height,
                    end_height=height if end_height is None else end_height)

    for road in definition['roads']:
        if road['isBridge']:
            bridges.append(bridge_profile(road['id'], nodes[road['startId']], nodes[road['endId']],
                                          road['width'], road['surfaceHeight']))
    crossings = list(short_crossings(road_access))
    bridges.extend(bridge_profile(*crossing) for crossing in crossings)
    source_ground = [part for part in geometry['parts'] if part['layer'] == 'terrain'
                     and part['material'] in ('GroundLow', 'GroundHigh')]
    source_index = SurfaceIndex(source_ground)
    profiles = []
    for route in (access or {}).get('routes', []):
        lengths = [math.dist(first, last) for first, last in zip(route['xy'], route['xy'][1:])]
        endpoints = [source_index.at(*point) for point in (route['xy'][0], route['xy'][-1])]
        if not all(endpoints):
            raise ValueError('接入道路端点缺少原始实际地形支撑：' + route['id'])
        heights = [max(surface['height'] for surface in candidates) for candidates in endpoints]
        for index, point in enumerate((route['xy'][0], route['xy'][-1])):
            for bridge in bridges:
                if math.dist(point, bridge['first']) < .01:
                    heights[index] = bridge['height']
                elif math.dist(point, bridge['last']) < .01:
                    heights[index] = bridge['end_height']
        profiles.append(dict(route=route, lengths=lengths, total=sum(lengths), heights=heights))
    height_cache = {}

    def repaired_height(record, point):
        """桥面保持配置高程，桥头按连续权重回接实际地形平面。"""
        base = source_index._height(record, point)
        key = tuple(round(value, 8) for value in point)
        if key in height_cache:
            return height_cache[key]
        result = base
        for bridge in bridges:
            offset = tuple(value - origin for value, origin in zip(point, bridge['first']))
            along = sum(value * direction for value, direction in zip(offset, bridge['direction']))
            across = abs(sum(value * normal for value, normal in zip(offset, bridge['normal'])))
            ratio = max(0, min(1, along / bridge['length']))
            deck = bridge['height'] + (bridge['end_height'] - bridge['height']) * ratio
            if 0 <= along <= bridge['length'] and across <= bridge['half_width']:
                return deck
            approach = max(0., 1 - max(-along, along - bridge['length'], 0.) / 100)
            lateral = max(0., 1 - max(across - bridge['half_width'], 0.) / 100)
            weight = min(approach, lateral)
            if weight:
                result = base + (deck - base) * weight
        nearest_profile = None
        for profile in profiles:
            elapsed, closest = 0., None
            for first, last, length in zip(profile['route']['xy'], profile['route']['xy'][1:], profile['lengths']):
                delta = tuple(right - left for left, right in zip(first, last))
                ratio = max(0., min(1., sum((value - origin) * direction for value, origin, direction in zip(point, first, delta)) / length ** 2))
                projection = tuple(value + direction * ratio for value, direction in zip(first, delta))
                separation = math.dist(point, projection)
                if closest is None or separation < closest[0]:
                    closest = separation, elapsed + length * ratio
                elapsed += length
            if nearest_profile is None or closest[0] < nearest_profile[0]:
                nearest_profile = closest[0], closest[1], profile
        if nearest_profile:
            separation, along, profile = nearest_profile
            # 完整道路所在的50米原地形三角面均纳入整平核心，避免只整平中线。
            margin = max(85, access['width_m'] / 2 + 6)
            weight = max(0., min(1., 1 - (separation - margin) / access['grading_blend_m']))
            if weight:
                target = profile['heights'][0] + (profile['heights'][1] - profile['heights'][0]) * along / profile['total']
                result = result * (1 - weight) + target * weight
        if grade_offsets:
            result += road_grade_delta(point, grade_offsets, step_x, step_z)
        height_cache[key] = result
        return result

    buffers = defaultdict(lambda: dict(vertices=[], triangles=[], support_triangles=[]))

    def append(material, polygon, record):
        """在同一已冻结平面上三角化，重叠分类面共享相同高度。"""
        if not positive_area(polygon):
            return
        if area(polygon) < 0:
            polygon = list(reversed(polygon))
        target = buffers[material]
        offset = len(target['vertices']) // 3
        for point in polygon:
            target['vertices'].extend((point[0], source_index._height(record, point), point[1]))
        target['triangles'].extend(index for ordinal in range(1, len(polygon) - 1)
                                   for index in (offset, offset + ordinal, offset + ordinal + 1))
        target['support_triangles'].extend([record['triangle']] * (len(polygon) - 2))

    canonical_parts = []
    vertices, triangles = [], []
    for record in source_index.triangles:
        pieces = [[(point[0], point[2]) for point in record['corners']]]
        for bridge in bridges:
            along_values = [sum((point[index] - bridge['first'][index]) * bridge['direction'][index] for index in (0, 1))
                            for point in pieces[0]]
            across_values = [sum((point[index] - bridge['first'][index]) * bridge['normal'][index] for index in (0, 1))
                             for point in pieces[0]]
            if (max(along_values) < -100 or min(along_values) > bridge['length'] + 100
                    or max(across_values) < -bridge['half_width'] - 100 or min(across_values) > bridge['half_width'] + 100):
                continue
            for along in (-100, 0, bridge['length'], bridge['length'] + 100):
                origin = tuple(value + direction * along for value, direction in zip(bridge['first'], bridge['direction']))
                last = tuple(value + normal for value, normal in zip(origin, bridge['normal']))
                pieces = [fragment for piece in pieces for fragment in split(piece, origin, last)]
            for across in (-bridge['half_width'] - 100, -bridge['half_width'], bridge['half_width'], bridge['half_width'] + 100):
                origin = tuple(value + normal * across for value, normal in zip(bridge['first'], bridge['normal']))
                last = tuple(value + direction for value, direction in zip(origin, bridge['direction']))
                pieces = [fragment for piece in pieces for fragment in split(piece, origin, last)]
        for polygon in pieces:
            offset = len(vertices) // 3
            for point in polygon:
                vertices.extend((point[0], repaired_height(record, point), point[1]))
            triangles.extend(index for ordinal in range(1, len(polygon) - 1)
                             for index in (offset, offset + ordinal, offset + ordinal + 1))
    canonical = dict(name='rule_ground_open', layer='rule_ground', material='open', vertices=vertices, triangles=triangles)
    canonical_parts.append(canonical)
    index = SurfaceIndex(canonical_parts)

    def paint(material, polygon):
        """将地表掩码与全部相交的共同支撑三角面精确裁剪，消除不同细分的路口重叠高差。"""
        if area(polygon) < 0:
            polygon = list(reversed(polygon))
        lower = tuple(min(point[axis] for point in polygon) for axis in (0, 1))
        upper = tuple(max(point[axis] for point in polygon) for axis in (0, 1))
        for record in index._candidates(lower, upper):
            triangle = [(point[0], point[2]) for point in record['corners']]
            intersection = subtract(polygon, triangle)[1]
            append(material, intersection, record)

    # 既有分类掩码保留；绘制用的0.04/0.12/0.32米抬升不再变成通行台阶。
    annotations, _ = source_annotations(geometry['parts'])
    parts = {part['name']: part for part in geometry['parts']}
    for annotation in annotations:
        if annotation['terrain'] == 'open' and parts[annotation['part_id']]['layer'] in ('terrain', 'landscape'):
            continue
        part = parts[annotation['part_id']]
        material = annotation['terrain']
        if part['layer'] == 'routes':
            continue
        for offset in range(0, len(part['triangles']), 3):
            polygon = [(part['vertices'][identity * 3], part['vertices'][identity * 3 + 2])
                       for identity in part['triangles'][offset:offset + 3]]
            if positive_area(polygon):
                paint(material, polygon)
    def pave(first, last, width):
        """短分段裁剪，避免细长路段的外包矩形查询覆盖无关地形。"""
        count = max(1, math.ceil(math.dist(first, last) / 64))
        for ordinal in range(count):
            start = tuple(left + (right - left) * ordinal / count for left, right in zip(first, last))
            end = tuple(left + (right - left) * (ordinal + 1) / count for left, right in zip(first, last))
            paint('road', corridor(start, end, width))

    for road in definition['roads']:
        pave(nodes[road['startId']], nodes[road['endId']], road['width'])
    for _, first, last, width, _, _ in crossings:
        pave(first, last, width)
    for identity, half_width in road_junctions(definition['roads']).items():
        paint('road', rectangle(nodes[identity], half_width))
    for route in (access or {}).get('routes', []):
        for point in route['xy']:
            paint('road', rectangle(point, access['width_m'] / 2))
        for first, last in zip(route['xy'], route['xy'][1:]):
            pave(first, last, access['width_m'])
    for _, width, points in detour_segments(road_access):
        for point in points:
            paint('road', rectangle(point, width / 2))
        for first, last in zip(points, points[1:]):
            pave(first, last, width)
    result_parts = canonical_parts + [dict(name='rule_ground_' + material + '_overlay', layer='rule_ground', material=material, **buffer)
                                      for material, buffer in sorted(buffers.items())]
    result = dict(schema_version=SCHEMA, map_id=definition['mapId'],
                generator_sha256=GENERATOR_SHA256,
                source_sha256=hashlib.sha256(definition_raw).hexdigest(), geometry_sha256=hashlib.sha256(geometry_raw).hexdigest(),
                points_sha256=hashlib.sha256(points_raw).hexdigest(),
                repair_policy='common_actual_support_triangles_bridge_height_preserved_v1', parts=result_parts,
                preserved=dict(buildings=True, bridges=True, points=True, player_deployment=True),
                bridge_profiles=[dict(road_id=bridge['id'], deck_height_m=bridge['height'],
                                      deck_end_height_m=bridge['end_height'], approach_m=100) for bridge in bridges])
    if road_access_raw is not None:
        result['road_access_sha256'] = hashlib.sha256(road_access_raw).hexdigest()
    return result


def main():
    """只写新的正式通行文件，不覆盖显示定义、显示网格或玩家快照。"""
    argparse.ArgumentParser(description=__doc__).parse_args()
    folder = PROJECT_ROOT / MAP_FOLDER
    access_path = PROJECT_ROOT / 'backend/fivepoint-access-repair.json'
    access = json.loads(access_path.read_bytes()) if access_path.exists() else None
    road_access_path = folder / 'road-access.json'
    result = build(*[(folder / name).read_bytes() for name in ('map-definition.json', 'map-geometry.json', 'capture-points.json')],
                   access=access, road_access_raw=road_access_path.read_bytes() if road_access_path.exists() else None)
    if access:
        result['access_sha256'] = hashlib.sha256(access_path.read_bytes()).hexdigest()
    from backend.fivepoint_map_release import write_json
    write_json(PROJECT_ROOT / NAVIGATION_FILE, result)
    print(json.dumps(dict(parts=len(result['parts']), triangles=sum(len(part['triangles']) // 3 for part in result['parts']),
                          output=NAVIGATION_FILE), ensure_ascii=False))


if __name__ == '__main__':
    main()
