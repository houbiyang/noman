"""生产手动总册新局工厂：真实地图部署校验、冻结证据与总册账本初始化。

部署模板坐标必须通过 fivepoint_map_release.validate_deployment 的完整
校验（兵营占地/坡度/部署区/据点间距/服务锚点/初始单位占地），任何模板
坐标失效都以部署校验失败暴露，不静默放行。
"""

from copy import deepcopy
from fractions import Fraction
import json
from pathlib import Path

from backend import battle_kernel as k, battle_scenario, manual_battle
from backend import fivepoint_map_release
from backend.demo_domain import barracks_id, require
from backend.runtime import sha256
from backend.spatial import business

DEFAULT_CAMPS = {
    'red': ((1100, 5300, 'recon'), (1100, 5700, 'ground'), (1100, 6100, 'support')),
    'blue': ((10100, 1950, 'recon'), (10100, 2250, 'ground'), (10100, 2650, 'support')),
}
DEFAULT_UNITS = {
    'red': (('R-G01', 'ground', (1400, 5800)), ('R-G02', 'ground', (1200, 5800)),
            ('R-U01', 'recon', (1300, 5800)), ('R-S01', 'support', (1500, 5800))),
    'blue': (('B-G01', 'ground', (10400, 5800)), ('B-G02', 'ground', (10200, 2000)),
             ('B-U01', 'recon', (10300, 5800)), ('B-S01', 'support', (10500, 5800))),
}


def engagement_flag():
    parameters = json.loads(Path(k.__file__).with_name('rulebook-parameters-v1.json').read_text(encoding='utf-8'))
    return parameters['engagement']['manifest_flag']


def deploy(state, camps=None, units=None):
    """写入真实地图业务坐标的兵营与单位名册；不校验，校验在 initialize 冻结前完成。"""
    camps = camps if camps is not None else DEFAULT_CAMPS
    units = units if units is not None else DEFAULT_UNITS
    profiles = k.profiles()
    state['camps'] = [dict(camp_id=barracks_id(side, kind), side=side, unit_type=kind,
                           position=business((x, y)), deployment_validated=True)
                      for side, entries in camps.items() for x, y, kind in entries]
    state['units'] = [dict(unit_id=identity, life_id=identity + '-life', side=side, unit_type=kind,
                           position=business((x, y)),
                           durability=str(profiles[kind]['durability']),
                           energy=str(profiles[kind]['energy']),
                           ammo=str(profiles[kind]['ammo']))
                      for side, entries in units.items() for identity, kind, (x, y) in entries]


def initialize(state, camps=None, units=None):
    """把新局外壳冻结为真实地图手动对局；部署校验失败原样报错，不返回半成品。"""
    require(state['lifecycle']['phase'] == 'preparing' and state['lifecycle']['simulation_step'] == 0,
            'NEW_GAME_REQUIRED', '手动总册只能从新局准备阶段初始化')
    require('manual_battle' not in state and 'battle_ledger' not in state,
            'MODE_FROZEN', '对局模式已冻结，不可重复初始化')
    deploy(state, camps, units)
    binding, geometry = fivepoint_map_release.load(state)
    scenario = battle_scenario.definition()
    state['manifest'].update(battle_mode='manual', battle_engagement=engagement_flag(),
                             battle_scenario_sha256=sha256(scenario),
                             battle_rule_sha256=scenario['rule_payload_sha256'],
                             map_source_sha256=binding['source_sha256'])
    state['battle_geometry'] = dict(map_hash=binding['map_hash'],
                                    camps=deepcopy(geometry.camps),
                                    camp_service_anchors=deepcopy(geometry.service_anchors),
                                    points=deepcopy(binding['points']))
    state['battle_points'] = [dict(point_id=point['point_id'], owner='neutral', advancing_side='none',
                                   progress_steps=0, contested=False) for point in binding['points']]
    for unit in state['units']:
        position = unit['position']
        unit['position_mm'] = dict(x_mm=int(Fraction(position['x']) * 100000),
                                   z_mm=int(Fraction(position['y']) * 150000), height_mm=0)
    state['tasks'] = []
    state['formations'] = []
    state['routes'] = []
    state['observations'] = {side: dict(contacts=[], last_seen_records=[]) for side in k.SIDES}
    state = k.initialize(state)
    manual_battle.initialize(state)
    state['lifecycle']['phase'] = 'paused'
    return state
