"""五点持续任务的驻留计时，在轨迹确认后按实际停车时刻累计占点。"""

from bisect import bisect_left, bisect_right
from fractions import Fraction
from math import sqrt

from backend import fivepoint_engine as engine
from backend.fivepoint_parameters import CONTROL_CAPACITY, SIDES, STEP_SECONDS, number


def occupancy(unit, point, trace, geometry, seconds=STEP_SECONDS):
    """返回本帧内进入圆形据点的区间，以及其中停车驻留的区间。"""
    if unit['unit_type'] == 'recon' or not engine.alive(unit) or number(unit['energy']) <= 0:
        return []
    if not trace:
        return [(0, seconds, True)] if geometry.in_point(unit, point) else []
    center = tuple(map(number, point['xy']))
    radius = number(point.get('radius_m', 250))
    offsets = list(map(number, trace['offsets']))
    vertices = [tuple(map(number, xy)) for xy in trace['points']]
    result = []
    for first, last, begin, end in zip(vertices, vertices[1:], offsets, offsets[1:]):
        if begin >= end or any(max(first[axis], last[axis]) < center[axis] - radius or
                               min(first[axis], last[axis]) > center[axis] + radius for axis in (0, 1)):
            continue
        delta = tuple(right - left for left, right in zip(first, last))
        relative = tuple(value - origin for value, origin in zip(first, center))
        squared = sum(value * value for value in delta)
        if not squared:
            continue
        projection = sum(value * direction for value, direction in zip(relative, delta))
        discriminant = projection ** 2 - squared * (sum(value * value for value in relative) - radius ** 2)
        if discriminant <= 0:
            continue
        root = number(sqrt(float(discriminant)))
        enter, leave = max(0, (-projection - root) / squared), min(1, (-projection + root) / squared)
        if enter >= leave:
            continue
        middle = tuple(float(origin + direction * (enter + leave) / 2) for origin, direction in zip(first, delta))
        layer = geometry.layer_at(middle) if hasattr(geometry, 'layer_at') else unit['position']['layer']
        if geometry.in_point(dict(unit, position=dict(xy=middle, layer=layer)), point):
            result.append((begin + (end - begin) * enter, begin + (end - begin) * leave, False))
    if offsets[-1] < seconds:
        location = tuple(map(float, vertices[-1]))
        layer = geometry.layer_at(location) if hasattr(geometry, 'layer_at') else unit['position']['layer']
        if geometry.in_point(dict(unit, position=dict(xy=location, layer=layer)), point):
            result.append((offsets[-1], seconds, True))
    return result


def nearby_units(points, units, *, traces=None, endpoints=None):
    """按据点横坐标索引筛选与单位轨迹包围盒相交的据点，保留折线中途经过的区域。"""
    centers = sorted((number(point['xy'][0]), number(point['xy'][1]), number(point.get('radius_m', 250)),
                      point['point_id']) for point in points)
    horizontal = [center[0] for center in centers]
    margin = max((center[2] for center in centers), default=0)
    nearby = {}
    for unit in units:
        if unit['unit_type'] == 'recon':
            continue
        identity = unit['unit_id']
        positions = [unit['position']['xy']]
        if traces and identity in traces:
            positions.extend(traces[identity]['points'])
        if endpoints and identity in endpoints:
            positions.append(endpoints[identity]['position']['xy'])
        eastings, northings = zip(*((number(x), number(y)) for x, y in positions))
        left, right, bottom, top = min(eastings), max(eastings), min(northings), max(northings)
        first, last = bisect_left(horizontal, left - margin), bisect_right(horizontal, right + margin)
        for x, y, radius, point_id in centers[first:last]:
            if x + radius >= left and x - radius <= right and y + radius >= bottom and y - radius <= top:
                nearby.setdefault(point_id, []).append(unit)
    return nearby


def settle(before, after, geometry):
    """在进入、离开、停车和取得归属的时刻分别累计驻留和得分。"""
    start = before['step'] * STEP_SECONDS
    seconds = (after['step'] - before['step']) * STEP_SECONDS
    old_points = {point['point_id']: point for point in before['points']}
    following = {}
    credit = {side: number(before.get('control_bonus_seconds', {}).get(side, 0)) for side in SIDES}
    endpoints = {unit['unit_id']: unit for unit in after['units']}
    nearby = nearby_units(after['points'], before['units'], traces=after['movement_traces'], endpoints=endpoints)
    for point in after['points']:
        identity = point['point_id']
        old = old_points[identity]
        owner, candidate = old['owner'], old['candidate']
        candidates = nearby.get(identity)
        if not candidates:
            if owner:
                credit[owner] += seconds
            if candidate or point.get('contested') is not False or point['progress'] or point['owner'] != owner:
                point.update(owner=owner, candidate=None, progress=0, contested=False)
            continue
        progress = old['progress'] + number(before.get('residence_carry', {}).get(identity, 0))
        intervals = []
        for unit in candidates:
            trace = after['movement_traces'].get(unit['unit_id'])
            intervals.extend((begin, end, stopped, unit['side'])
                             for begin, end, stopped in occupancy(unit, point, trace, geometry, seconds))
        boundaries = sorted({0, seconds, *(stamp for interval in intervals for stamp in interval[:2])})
        for begin, end in zip(boundaries, boundaries[1:]):
            duration = end - begin
            present = {side for enter, leave, _, side in intervals if enter < end and leave > begin}
            residents = {side for enter, leave, stopped, side in intervals if stopped and enter < end and leave > begin}
            side = next(iter(residents)) if len(present) == 1 and residents else None
            if owner and present <= {owner}:
                credit[owner] += duration
            if side is None or side == owner:
                candidate, progress = None, 0
                continue
            progress = duration + (progress if side == candidate else 0)
            candidate = side
            if progress >= 30:
                progress -= 30
                owner = None if owner else side
                after['events'].append(dict(kind='point_neutralized' if owner is None else 'point_captured',
                                            point_id=identity, side=side, second=float(start + end - progress)))
                if owner == side:
                    credit[side] += progress
                    candidate, progress = None, 0
                elif not progress:
                    candidate = None
        whole = int(progress // STEP_SECONDS) * STEP_SECONDS
        # 界面争夺状态沿用该时刻的权威端点，瞬间死亡或耗尽能源不影响先前时间。
        endpoint = {unit['side'] for unit in (endpoints[item['unit_id']] for item in candidates) if engine.alive(unit)
                    and number(unit['energy']) > 0 and geometry.in_point(unit, point)}
        point.update(owner=owner, candidate=candidate, progress=whole,
                     contested=len(endpoint) > 1 or bool(owner and endpoint - {owner}))
        if progress > whole:
            following[identity] = str(progress - whole)
    for side in SIDES:
        steps = int(credit[side] // STEP_SECONDS)
        after['control'][side] = before['control'][side] + steps
        credit[side] -= steps * STEP_SECONDS
    owners = {point['point_id']: point['owner'] for point in after['points']}
    for side, tasks in after['tasks'].items():
        for task in tasks:
            if task['order']['action'] != 'capture':
                continue
            captured = owners[task['target_point_id']] == side
            if captured and task['status'] == 'running':
                task.update(status='completed', completed_step=after['step'], reason='rule_condition_met')
            elif not captured and task.get('completed_step') == after['step']:
                task.pop('completed_step', None)
                task.update(status='running', reason=None)
                if task.get('deadline_second', 3601) <= after['step'] * STEP_SECONDS:
                    task.update(status='failed', reason='deadline_reached')
    after['residence_carry'] = following
    after['control_bonus_seconds'] = {side: str(value) for side, value in credit.items()}


def scores(core):
    """把不足一个旧规则步的实际控制收益计入公开占点分和最终总分。"""
    values = engine.evaluate(core)
    for side, seconds in core.get('control_bonus_seconds', {}).items():
        bonus = number(seconds) * Fraction(70, CONTROL_CAPACITY * STEP_SECONDS)
        values[side]['control'] += bonus
        values[side]['total'] += bonus
    return values


def finish(core):
    """为自然终局和投降保存同一份含部分秒收益的比分。"""
    outcome = core.get('result')
    if outcome is None:
        return
    values = scores(core)
    outcome['scores'] = engine.encode(values)
    if outcome['reason'] in ('time_limit', 'mutual_elimination'):
        rank = {side: (values[side]['total'], values[side]['control']) for side in SIDES}
        outcome['winner'] = None if rank['red'] == rank['blue'] else max(SIDES, key=rank.get)
