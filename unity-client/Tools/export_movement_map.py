"""从当前已发布几何导出独立、可追溯的移动测试区域，不修改显示地图。"""

import base64
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import sys
import zlib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from backend.fivepoint_map_release import SOURCE_FILES, add_road_access, digest, status
from backend.fivepoint_map_runtime import PublishedMapGeometry
from backend.fivepoint_route_graph import detour_segments, road_grade_offsets, short_crossings
from backend.spatial import height, segment_distance


def build_navigation(definition_raw: bytes, geometry_raw: bytes, road_access_raw: bytes | None = None,
                     route_graph: dict | None = None) -> dict:
    """从发布数据构建语义网格；桥下结构与桥面通行层分开判定。"""
    definition = json.loads(definition_raw)
    geometry = json.loads(geometry_raw)
    road_access = json.loads(road_access_raw) if road_access_raw is not None else None
    definition_with_access = add_road_access(definition, road_access)
    cell = 5
    columns, rows = int(definition['width'] / cell), int(definition['length'] / cell)
    grid = bytearray([1]) * (columns * rows)
    bridge_surfaces = {}
    # 编码为未知、坚实地、农田、疏林、密林、水域、建筑、泥地、道路、桥面、碎石路。
    names = ['unknown', 'open', 'field', 'sparse_forest', 'dense_forest', 'water', 'obstacle', 'mud', 'road', 'bridge', 'gravel']

    def paint(part, value, elevated=False):
        """按三角形实际投影采样区域；建筑投影保守覆盖与网格相交的包围单元。"""
        vertices, triangles = part['vertices'], part['triangles']
        for offset in range(0, len(triangles), 3):
            corners = [vertices[triangles[offset + i] * 3:triangles[offset + i] * 3 + 3] for i in range(3)]
            if elevated:
                center = (sum(p[0] for p in corners) / 3, sum(p[2] for p in corners) / 3)
                if max(p[1] for p in corners) - height(definition, center) < 0.5:
                    continue
            min_column = max(0, math.floor(min(p[0] for p in corners) / cell))
            max_column = min(columns - 1, math.floor(max(p[0] for p in corners) / cell))
            min_row = max(0, math.floor(min(p[2] for p in corners) / cell))
            max_row = min(rows - 1, math.floor(max(p[2] for p in corners) / cell))
            if min_column > max_column or min_row > max_row:
                continue
            first, second, third = [(p[0], p[2]) for p in corners]
            cross = lambda start, end, point: (end[0]-start[0])*(point[1]-start[1])-(end[1]-start[1])*(point[0]-start[0])
            for row in range(min_row, max_row + 1):
                for column in range(min_column, max_column + 1):
                    point = ((column + .5) * cell, (row + .5) * cell)
                    signs = [cross(first, second, point), cross(second, third, point), cross(third, first, point)]
                    if elevated or not (min(signs) < -0.001 and max(signs) > 0.001):
                        index = row * columns + column
                        # 桥墩顶面与桥面齐平，不是桥面上的障碍；护栏和高于桥面的实体仍阻挡。
                        deck = bridge_surfaces.get(index)
                        if elevated and deck is not None and max(p[1] for p in corners) <= deck + .001:
                            continue
                        grid[index] = value

    def paint_lane(start, end, width, value, deck_height=None):
        """把已验证的新铺面栅格化，桥下设施仍按桥面高程分层。"""
        sections = max(1, math.ceil(math.dist(start, end) / 64))
        for section in range(sections):
            first = tuple(left + (right - left) * section / sections for left, right in zip(start, end))
            last = tuple(left + (right - left) * (section + 1) / sections for left, right in zip(start, end))
            low_x, low_z = (max(0, math.floor((min(left, right) - width / 2) / cell)) for left, right in zip(first, last))
            high_x = min(columns - 1, math.floor((max(first[0], last[0]) + width / 2) / cell))
            high_z = min(rows - 1, math.floor((max(first[1], last[1]) + width / 2) / cell))
            for row in range(low_z, high_z + 1):
                for column in range(low_x, high_x + 1):
                    point = ((column + .5) * cell, (row + .5) * cell)
                    if segment_distance(point, first, last) > width / 2:
                        continue
                    index = row * columns + column
                    grid[index] = value
                    if deck_height is not None:
                        bridge_surfaces[index] = deck_height

    parts = geometry['parts']
    for layer, materials, value in [('farmland', {'FieldGreen', 'FieldGold'}, 2), ('scrub', {'ForestFloor'}, 4),
                                     ('landscape', {'Mud'}, 7), ('water', {'Water'}, 5)]:
        for part in parts:
            if part['layer'] == layer and part['material'] in materials:
                paint(part, value)
    # 林缘三十米为测试疏林，内部保留密林；这是一条显式测试标注政策。
    forests = bytes(grid)
    for index, value in enumerate(forests):
        if value != 4:
            continue
        column, row = index % columns, index // columns
        if any(0 <= column + dx < columns and 0 <= row + dz < rows
               and forests[(row + dz) * columns + column + dx] != 4
               for dx, dz in ((-6, 0), (6, 0), (0, -6), (0, 6))):
            grid[index] = 3
    for part in parts:
        if part['layer'] == 'routes' and part['material'] in ('Asphalt', 'Gravel', 'Paving'):
            paint(part, 10 if part['material'] == 'Gravel' else 8)
    nodes = {node['id']: (node['x'], node['z']) for node in definition_with_access['nodes']}
    for road in definition_with_access['roads'][len(definition['roads']):]:
        paint_lane(nodes[road['startId']], nodes[road['endId']], road['width'], 8)
    for _, width, points in detour_segments(road_access):
        for first, last in zip(points, points[1:]):
            paint_lane(first, last, width, 8)
    for road in definition['roads']:
        if not road['isBridge']:
            continue
        paint_lane(nodes[road['startId']], nodes[road['endId']], road['width'], 9, road['surfaceHeight'])
    crossings = list(short_crossings(road_access))
    for _, first, last, width, deck_height, end_height in crossings:
        sections = max(1, math.ceil(math.dist(first, last) / cell))
        for index in range(sections):
            start = tuple(left + (right - left) * index / sections for left, right in zip(first, last))
            end = tuple(left + (right - left) * (index + 1) / sections for left, right in zip(first, last))
            paint_lane(start, end, width, 9, deck_height + (end_height - deck_height) * (index + .5) / sections)
    building_layers = {'settlement', 'logistics', 'facilities', 'central_village', 'village'}
    for part in parts:
        if part['layer'] in building_layers and part['material'] not in ('Asphalt', 'Gravel', 'Paving', 'Marking', 'Grass'):
            paint(part, 6, elevated=True)
    output = dict(schema_version='qinglan-movement-map-v1', map_id=definition['mapId'],
                  source_sha256=hashlib.sha256(definition_raw).hexdigest(), geometry_sha256=hashlib.sha256(geometry_raw).hexdigest(),
                  cell_m=cell, columns=columns, rows=rows, terrain_names=names,
                  conversion_policy='published-geometry-layered-bridges-v2',
                  policies=dict(unclassified_ground='explicit_test_firm_ground', forest_edge_m=30,
                                building_envelope='elevated_triangle_aabb_cells',
                                bridge_obstacles='only_geometry_above_deck_0.001m',
                                air='playable_boundary_no_restricted_zones'),
                  no_fly_polygons=[], grid_sha256=hashlib.sha256(grid).hexdigest(),
                  grid_zlib_base64=base64.b64encode(zlib.compress(grid, 9)).decode(),
                  counts={names[key]: value for key, value in sorted(Counter(grid).items())})
    if road_access_raw is not None:
        output['road_access_sha256'] = hashlib.sha256(road_access_raw).hexdigest()
        output['short_crossings'] = [dict(start=first, end=last, width=width, height=deck_height, end_height=end_height)
                                     for _, first, last, width, deck_height, end_height in crossings]
        offsets = road_grade_offsets(road_access, definition)
        output['grade_offsets'] = [[*point, offset] for point, offset in offsets.items()]
        if route_graph is not None:
            if (route_graph['source_sha256'] != output['source_sha256'] or route_graph['geometry_sha256'] != output['geometry_sha256']
                    or route_graph.get('road_access_sha256') != output['road_access_sha256']):
                raise ValueError('部署试走的道路图与当前地图资源版本不一致')
            widths = {road['id']: road['width'] for road in definition_with_access['roads']}
            access_width = route_graph.get('access_repair', {}).get('width_m', 20)
            output['road_nodes'] = route_graph['route_nodes']
            output['roads'] = [dict(id=edge['id'], startId=edge['start'], endId=edge['end'],
                                    width=widths.get(edge['id'].removeprefix('detour:').split(':', 1)[0], access_width))
                               for edge in route_graph['route_edges']]
    return output


def export() -> None:
    """发布网格及源文件摘要，不修改显示地图或正式移动参数。"""
    folder = ROOT / 'unity-client/Assets/Sandbox/Resources/Maps/QinglanValley'
    road_access = folder / 'road-access.json'
    route_graph = ROOT / 'backend/fivepoint-map.json'
    definition_raw = (folder / 'map-definition.json').read_bytes()
    geometry_raw = (folder / 'map-geometry.json').read_bytes()
    semantics = json.loads(route_graph.read_bytes()) if route_graph.exists() else None
    output = build_navigation(definition_raw, geometry_raw, road_access.read_bytes() if road_access.exists() else None,
                              semantics)
    report = status(ROOT)
    if report.get('release_ready') and output.get('roads'):
        raw_navigation = (ROOT / SOURCE_FILES['navigation']).read_bytes()
        if (report['sources']['navigation'] != digest(raw_navigation)
                or report['sources']['semantics'] != digest(route_graph.read_bytes())):
            raise ValueError('部署试走不能复用不同版本的道路验收结果')
        geometry = json.loads(geometry_raw)
        geometry['parts'].extend(json.loads(raw_navigation)['parts'])
        runtime = PublishedMapGeometry(json.loads(definition_raw), geometry, semantics, report['map_hash'])
        blocked = {check['id']: set(check['invalid_edges']) for check in report['checks'] if 'invalid_edges' in check}
        passages = {}
        for edge in output['roads']:
            identity = edge['id']
            kinds = [kind for kind in ('ground', 'support') if identity not in blocked['roads:' + kind]]
            if not kinds:
                continue
            segments = runtime.edge(identity, kinds[-1])
            if not segments:
                raise ValueError('已发布道路缺少连续通行证据：' + identity)
            start, end = (runtime.nodes[edge[key]]['xy'] for key in ('startId', 'endId'))
            length = math.dist(start, end)
            records = []
            for segment in segments:
                ratio = min(1, math.dist(start, segment['end']) / length)
                grade = max(float(segment['longitudinal']), float(segment['cross']))
                records.append([ratio, segment['terrain'], grade])
            records[-1][0] = 1
            passages[identity] = dict(kinds=kinds, records=records)
        output['road_passages'] = passages
        output['road_passage_map_hash'] = report['map_hash']
    target = ROOT / 'backend/movement-map.json'
    target.write_text(json.dumps(output, ensure_ascii=False, separators=(',', ':'))+'\n', encoding='utf-8')
    print(json.dumps(dict(file=str(target), cells=output['columns'] * output['rows'], counts=output['counts']), ensure_ascii=False))


if __name__ == '__main__':
    export()
