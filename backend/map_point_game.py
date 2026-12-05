"""原地图上的独立占点小游戏。移动仅关联游戏图标和五个命名点位。"""
import json
import math
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from uuid import UUID

from pydantic import Field

from backend.contracts import StrictModel
from backend.demo_domain import require
from backend.fivepoint_parameters import CONTROL_CAPACITY, segment_cost
from backend.spatial import meters


class PointInput(StrictModel):
    """用席位、分支和请求号绑定一次游戏输入。"""
    unit_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=300)
    branch_id: UUID
    request_id: UUID


def interpret(text):
    """识别单一目标的中文移动或占点表达，拒绝歧义和复合动作。"""
    words = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text).upper()).rstrip('。.!！')
    match = re.fullmatch(r'(?:请)?(?:让|把|将)?(?:我方|本方)?(?:这[个辆枚]|选中的|当前选中的)?(?:单位|棋子|角色|车辆)?'
                         r'(?:前往|前进到|移动到|移动至|移到|移至|去|到|前往到)?'
                         r'(占领|占据|占点|占下)?(?:据点)?(?:P-?0?([1-5])|([一二三四五1-5])号(?:据)?点)'
                         r'(?:号点)?(占点|占领|并占领|并占点|进行占点)?', words)
    require(match is not None, 'POINT_TEXT', '请指定一个点，例如“去P-05”或“去五号点占点”', 422)
    digit = match[2] or match[3]
    number = int(digit) if digit.isdigit() else '一二三四五'.index(digit) + 1
    return f'P-{number:02d}', bool(match[1] or match[4])


def initial(now):
    """以第一次指令为本局游戏时钟的起点。"""
    return dict(start=now, step=0, actors={}, control=dict(red=0, blue=0),
                points=[dict(point_id=f'P-{index:02d}', owner='', candidate='', progress=0, contested=False)
                        for index in range(1, 6)])


def point_trip(unit, previous, destination, geometry, now):
    """按虚构地图发布的路段计算小游戏位置、时间和消耗。"""
    origin = tuple(previous['end']) if previous else meters(unit['position'])
    target = tuple(float(value) for value in destination['xy'])
    kind = unit['unit_type']
    energy = previous['energy'] if previous else float(unit['energy'])
    if origin == target:
        route = []
    elif kind == 'recon':
        route = [dict(start=origin, end=target, length=math.dist(origin, target), terrain='open',
                      longitudinal=0, cross=0)]
    else:
        route = geometry.route(origin, target, kind, unit['side'])
    require(route is not None, 'POINT_ROUTE', '发布地图上未找到通往该据点的合法路线')
    legs = []
    elapsed = spent = 0.
    end = origin
    for segment in route:
        cost = segment_cost(kind, segment['terrain'], segment['length'], segment['longitudinal'], segment['cross'])
        if spent + float(cost['energy']) > energy:
            break
        elapsed += float(cost['seconds'])
        spent += float(cost['energy'])
        end = tuple(segment['end'])
        legs.append(dict(x=end[0], z=end[1], at=elapsed, spent=spent))
    require(not route or legs, 'POINT_ENERGY', '当前能源不足以走完下一段合法路段')
    reached = math.dist(end, target) < .001
    return dict(origin=origin, end=end, legs=legs, started=now, arrival=now + elapsed, reached=reached,
                initial_energy=energy, energy=max(0., energy - spent))


def current_actor(actor, now):
    """同一累计路段同时给出当前坐标、能源和供客户端插值的剩余路段。"""
    elapsed = max(0., now - actor['started'])
    x, z = actor['origin']
    at = spent = 0.
    for index, leg in enumerate(actor['legs']):
        if elapsed < leg['at']:
            ratio = (elapsed - at) / (leg['at'] - at)
            current_spent = spent + ratio * (leg['spent'] - spent)
            trace = []
            for upcoming in actor['legs'][index:]:
                offset = upcoming['at'] - elapsed
                trace.append(dict(x=upcoming['x'], z=upcoming['z'], seconds=offset))
                if offset >= 5:
                    break
            return dict(unit_id=actor['unit_id'], target=actor['target'], remaining=actor['arrival'] - now,
                        x=x + ratio * (leg['x'] - x), z=z + ratio * (leg['z'] - z),
                        trace=trace,
                        energy=max(0., actor['initial_energy'] - current_spent), reached=False)
        x, z, at, spent = leg['x'], leg['z'], leg['at'], leg['spent']
    return dict(unit_id=actor['unit_id'], target=actor['target'], remaining=0, x=x, z=z,
                energy=actor['energy'], reached=actor['reached'])


def advance(state, now):
    """每五秒判一次完整驻留，先中和再易主；保存点步用于占点计分。"""
    target = min(720, int(max(0, now - state['start']) // 5))
    for step in range(state['step'] + 1, target + 1):
        boundary = state['start'] + step * 5
        for point in state['points']:
            occupants = [actor for actor in state['actors'].values() if actor['eligible'] and actor['reached']
                         and actor['energy'] > 0
                         and actor['target'] == point['point_id'] and actor['arrival'] <= boundary]
            present = {actor['side'] for actor in occupants}
            owner = point['owner']
            point['contested'] = len(present) > 1 or bool(owner and present - {owner})
            side = next(iter(present)) if len(present) == 1 else ''
            if side and side != owner and any(actor['capture'] and actor['arrival'] <= boundary - 5
                                               for actor in occupants):
                point['progress'] = point['progress'] + 5 if point['candidate'] == side else 5
                point['candidate'] = side
                if point['progress'] == 30:
                    point.update(owner='' if owner else side, candidate='', progress=0)
            else:
                point.update(candidate='', progress=0)
            if owner and point['owner'] == owner and not present - {owner}:
                state['control'][owner] += 1
    state['step'] = max(state['step'], target)


class MapPointGame:
    """按对局及分支保存小游戏，所有席位按同一个服务器时钟读取。"""
    def __init__(self, directory):
        self.path = directory / 'map-point-game-v2.sqlite3'

    def access(self, view, command=None, map_loader=None):
        mode = view.get('fivepoint') or {}
        if mode.get('control_mode') != 'manual':
            require(command is None, 'POINT_MODE', '请进入人工模式')
            return None
        if command is None and not self.path.exists():
            return None
        context = view['context']
        key = context['game_id'] + '/' + context['branch_id']
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS games (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS receipts (game TEXT, id TEXT, input TEXT, PRIMARY KEY(game,id))')
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT data FROM games WHERE id=?', (key,)).fetchone()
            if not row and command is None:
                return None
            now = time.time()
            state = json.loads(row[0]) if row else initial(now)
            advance(state, now)
            if command is not None:
                role = view['role']
                require(str(command.branch_id) == context['branch_id'], 'POINT_BRANCH', '对局分支已变化，请重新选择')
                require(role in ('red', 'blue'), 'POINT_SIDE', '请切换到本方席位', 403)
                signature = json.dumps([role, command.unit_id, command.text])
                previous = db.execute('SELECT input FROM receipts WHERE game=? AND id=?',
                                      (key, str(command.request_id))).fetchone()
                require(not previous or previous[0] == signature, 'POINT_REQUEST', '请求编号已使用')
                if not previous:
                    require(mode['phase'] != 'finished' and state['step'] < 720, 'POINT_FINISHED', '本局已结束')
                    unit = next((unit for unit in view['units'] if unit['unit_id'] == command.unit_id
                                 and unit['side'] == role and unit.get('position') and not unit.get('in_barracks')
                                 and unit.get('durability', 0) > 0), None)
                    require(unit is not None, 'POINT_UNIT', '请在地图上点选本方已出场的单位')
                    target, capture = interpret(command.text)
                    old = state['actors'].get(command.unit_id)
                    require(not old or old['arrival'] <= now, 'POINT_MOVING', '当前单位正在移动，请在抵达后再提交')
                    eligible = unit['unit_type'] != 'recon' and (old['energy'] if old else float(unit['energy'])) > 0
                    require(not capture or eligible, 'POINT_INELIGIBLE', '占点需选择有能源的地面单位')
                    # 求路允许长时间运行，释放存储锁，让各席位继续读取已提交的状态。
                    db.commit()
                    binding, geometry = map_loader()
                    destination = next(point for point in binding['points'] if point['point_id'] == target)
                    trip = point_trip(unit, old, destination, geometry, now)
                    db.execute('BEGIN IMMEDIATE')
                    row = db.execute('SELECT data FROM games WHERE id=?', (key,)).fetchone()
                    fresh = time.time()
                    state = json.loads(row[0]) if row else initial(fresh)
                    advance(state, fresh)
                    duplicate = db.execute('SELECT input FROM receipts WHERE game=? AND id=?',
                                           (key, str(command.request_id))).fetchone()
                    require(not duplicate or duplicate[0] == signature, 'POINT_REQUEST', '请求编号已使用')
                    require(state['step'] < 720, 'POINT_FINISHED', '本局已结束')
                    if not duplicate:
                        require(state['actors'].get(command.unit_id) == old,
                                'POINT_CHANGED', '该单位已有新的命令，请刷新后再试')
                        # 以求路完成时为起点，审查路线的时间不算行进时间。
                        trip.update(started=fresh, arrival=fresh + (trip['arrival'] - now))
                        state['actors'][command.unit_id] = dict(unit_id=command.unit_id, side=role,
                            target=target, capture=capture, eligible=eligible, **trip)
                        db.execute('INSERT INTO receipts VALUES(?,?,?)', (key, str(command.request_id), signature))
                    now = fresh
            data = json.dumps(state, separators=(',', ':'))
            if not row or data != row[0]:
                db.execute('INSERT OR REPLACE INTO games VALUES(?,?)', (key, data))
            visible = {unit['unit_id'] for unit in view['units']}
            return dict(version=2, points=state['points'], actors=[current_actor(actor, now)
                        for actor in state['actors'].values() if actor['unit_id'] in visible],
                        red=70 * state['control']['red'] / CONTROL_CAPACITY,
                        blue=70 * state['control']['blue'] / CONTROL_CAPACITY)
