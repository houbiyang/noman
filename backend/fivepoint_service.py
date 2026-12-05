"""五点执行器与既有事务、席位、存档和角色视图的适配，不覆盖历史演示局。"""

from copy import deepcopy
import json

from backend import fivepoint_engine as engine, fivepoint_task_inbox, fivepoint_residence, fivepoint_tasks
from backend.fivepoint_clock import SETTLEMENT_SECONDS, next_step, step_span
from backend.fivepoint_parameters import VERSION, TERRAIN_VERSION, STEP_SECONDS, DURATION_SECONDS, PLAN_SECONDS, UNIT_PROFILES, RuleViolation, number, segment_cost
from backend.demo_domain import require, host_only
from backend.runtime import ServiceError
from backend.fivepoint_planning import FAILURE_MESSAGES
from backend.spatial import meters, business


# 两个发布摘要对应同一份地图和几何实现，仅三个兵种的基础速度不同。
PREVIOUS_SPEED_MAP_HASH = '364146acaf151e5bf3c8841e2d6b3993238a03a056e7170d2c9b8ec116c38338'
UPDATED_SPEED_MAP_HASH = '07272a60308e9a9f2385bf402569832b0124bf5081a90d58deabde9491937796'
TEN_SECOND_MAP_HASH = '61e20cc3620650683f030cb77598ae17558d64872cc1c06f2425abc8f1d2e86c'
PREVIOUS_SPEEDS = dict(recon=800, ground=400, support=300)


def with_current_speeds(core: dict) -> dict:
    """只在生成新规则步时升级已核实的旧版，保留原快照及其速度。"""
    if core['frozen']['map_hash'] not in (PREVIOUS_SPEED_MAP_HASH, UPDATED_SPEED_MAP_HASH):
        return core
    engine.validate(core)
    boundary = (core['step'] + 11) // 12 * 12
    frozen = dict(core['frozen'], map_hash=TEN_SECOND_MAP_HASH, ten_second_from_step=boundary)
    return dict(core, frozen=frozen, frozen_hash=engine.digest(frozen))


def enabled(state: dict) -> bool:
    """只有显式冻结五点版本的快照走新链路。"""
    return state["manifest"].get("fivepoint_version") == VERSION and "fivepoint" in state


def preparing(state: dict) -> bool:
    """判断明确选择当前总册、尚未冻结的准备局，不将旧局自动升级。"""
    return state['manifest'].get('requested_rule_version') == VERSION and not enabled(state)


def clear_preparation_plans(state: dict) -> None:
    """准备阶段不持久化旧版固定分工，也不将其作为待采用模型候选。"""
    for plan in state['decisions']['plans'].values():
        plan.update(status='not_requested', source='none', priority='', recon_assignment='',
                    ground_assignment='', support_assignment='', resource_limit=0)


def guard_preparation(state: dict, kind: str) -> None:
    """准备总册时禁止旧规划、旧计分和旧开战链路混入。"""
    if preparing(state):
        allowed = ('place_barracks', 'spawn_from_barracks', 'delete_unit', 'set_ready',
                   'movement_order', 'advance_deployment_movement', 'set_preparation',
                   'enable_fivepoint', 'create_save', 'restore_save', 'archive_match')
        require(kind in allowed, 'FIVEPOINT_PREPARATION_REQUIRED', '当前使用五点总册，请完成准备后冻结规则，不能执行旧版开战、规划或计分命令')


def preparation_view(state: dict) -> dict:
    """返回当前已选规则及实际发布阻塞，不把准备阶段声明为已运行战斗。"""
    from backend.fivepoint_map_release import status
    release = status()
    return dict(rule_version=VERSION, terrain_version=TERRAIN_VERSION, phase='preparing',
                step_seconds=SETTLEMENT_SECONDS, duration_seconds=DURATION_SECONDS, plan_seconds=PLAN_SECONDS,
                point_count=5, map_ready=bool(release.get('release_ready')),
                map_blockers=release.get('blockers', []), map_release_status=release.get('status'),
                map_hash=release.get('map_hash'))


def published_map(state: dict):
    """加载经真实几何验收的地图，并核对本局部署或已冻结地图身份。"""
    from backend.fivepoint_map_release import load
    from backend.fivepoint_runtime_cache import cached_geometry
    if state.get('fivepoint', {}).get('frozen', {}).get('map_hash') in (PREVIOUS_SPEED_MAP_HASH, UPDATED_SPEED_MAP_HASH):
        state = dict(state, fivepoint=with_current_speeds(state['fivepoint']))
    binding, geometry = load(state)
    return binding, cached_geometry(geometry)


def place_initial_units(state: dict, camp: dict, units: list[dict]) -> None:
    """将同一兵营的待部署单位放到预设初始槽位，整批通过现有地图校验后才写入。"""
    from backend.fivepoint_map_release import footprint, intersects, load, rectangle

    camp_state = dict(state, camps=[camp], units=[])
    load(camp_state)
    if not units:
        return

    center_x, center_z = meters(camp['position'])
    default_extent = state['manifest']['spatial_profile']['camp_half_extent_m']
    first_row = camp.get('half_extent_m', default_extent) + 15
    neighboring_footprints = [rectangle(meters(item['position']), item.get('half_extent_m', default_extent))
                              for item in state['camps'] if item['side'] == camp['side']
                              and item['camp_id'] != camp['camp_id'] and item.get('position')]
    for forward_x, forward_z in ((0, 1), (0, -1), (1, 0), (-1, 0)):
        candidates = []
        for unit in units:
            slot = int(unit['unit_id'][-2:]) - 1
            across = (slot % 4 - 1.5) * 10
            forward = first_row + slot // 4 * 10
            target = (center_x + forward_x * forward - forward_z * across,
                      center_z + forward_z * forward + forward_x * across)
            if not all(0 <= coordinate <= 12000 for coordinate in target):
                break
            shape = footprint(target, target, 4 if unit['unit_type'] == 'support' else 3)
            if any(intersects(shape, neighbor) for neighbor in neighboring_footprints):
                break
            candidates.append(dict(unit, position=business(target)))
        if len(candidates) != len(units):
            continue
        try:
            load(dict(camp_state, units=candidates))
        except ServiceError as error:
            if error.code != 'FIVEPOINT_DEPLOYMENT_INVALID':
                raise
            continue
        for unit, candidate in zip(units, candidates):
            unit.update(position=candidate['position'], movement_departed=True, status='已预部署 · 待命')
        return
    raise ServiceError(422, 'FIVEPOINT_INITIAL_SLOT_UNAVAILABLE', '兵营附近的预设初始部署位未通过校验，请调整兵营位置')


def enable(state: dict, actor: str, control_mode='manual', configurations=None, persistent_tasks=False) -> None:
    """主持人在准备阶段显式冻结当前名册与已发布地图，失败不会改变原局。"""
    host_only(actor)
    require(state["lifecycle"]["phase"] == "preparing" and not enabled(state),
            "PREPARATION_REQUIRED", "只能在准备阶段首次启用五点规则")
    require("coordination" not in state, "RULE_MODE_CONFLICT", "已有协同测试规则，须另开五点对局")
    require(all(state['lifecycle']['ready'].values()), 'WAITING_READY', '双方须确认初始配置后才能冻结五点对局')
    require(not persistent_tasks or control_mode == 'manual', 'POINT_MODE', '持续任务仅适用于五点手动对局')
    binding, geometry = published_map(state)
    rosters = {side: [dict(unit_id=unit["unit_id"], unit_type=unit["unit_type"],
                          position=dict(xy=list(meters(unit["position"])), layer=binding["deployment_layer"]))
                      for unit in state["units"] if unit["side"] == side] for side in ("red", "blue")}
    camps = [dict(camp_id=camp["camp_id"], side=camp["side"], unit_type=camp["unit_type"],
                  position=dict(xy=list(meters(camp["position"])), layer=binding["deployment_layer"])) for camp in state["camps"]]
    try:
        core = engine.initialize(rosters, binding["points"], camps, binding["map_hash"], geometry, binding["capacity_per_side"])
    except RuleViolation as error:
        raise ServiceError(422, error.code, str(error)) from error
    state["fivepoint"] = core
    core['point_relays'] = {side: {} for side in engine.SIDES}
    core['frozen']['camp_service_anchors'] = deepcopy(getattr(geometry, 'service_anchors', []))
    core['frozen']['control_mode'] = control_mode
    core['frozen']['ten_second_from_step'] = 0
    if control_mode == 'manual':
        core['frozen']['task_submission'] = 'unit-v1'
        core['frozen']['point_clock'] = 'residence-v1'
        core['frozen']['encounter_rule'] = engine.ENCOUNTER_RULE_MINUTE
        core['phase'] = 'paused'
    core['frozen']['ai_configurations'] = deepcopy(configurations or {})
    core['frozen_hash'] = engine.digest(core['frozen'])
    state["manifest"]["fivepoint_version"] = VERSION
    state["manifest"].pop("victory_rules", None)
    state.pop("victory", None)
    state["routes"] = []
    synchronize(state)


def synchronize(state: dict) -> None:
    """把核心状态投影到既有快照外壳，旧模型展示值不能回写权威账户。"""
    core = state["fivepoint"]
    phase = {"planning": "awaiting_confirmation", "technical_pause": "paused"}.get(core["phase"], core["phase"])
    state["lifecycle"].update(simulation_step=core["step"], phase=phase, deadline_step=720,
                              step_minutes=step_span(core) * STEP_SECONDS / 60, step_seconds=step_span(core) * STEP_SECONDS,
                              elapsed_seconds=core["step"] * STEP_SECONDS)
    if phase != "running":
        state["lifecycle"]["controller_session_id"] = None
    existing = {unit["unit_id"]: unit for unit in state["units"]}
    for unit in core["units"]:
        projected = existing[unit["unit_id"]]
        projected.update(position=business(tuple(float(engine.number(value)) for value in unit["position"]["xy"])),
                         durability=float(engine.number(unit["hp"])), energy=float(engine.number(unit["energy"])),
                         supply=unit["ammo"], availability="available" if engine.alive(unit) else "destroyed",
                         flight_state=unit['flight'],
                         resource_cargo=deepcopy(unit['cargo']), low_energy_reason=unit.get('energy_guard', {}).get('reason'),
                         status="已退场" if not engine.alive(unit) else "五点规则 · " + unit["flight"])
    state["scores"] = dict(available=True, winner=core["result"]["winner"] if core["result"] else None,
                           reason=core["result"]["reason"] if core["result"] else "五点对局进行中")


class MovementRecorder:
    """为地图回放记录本步行进折线和野外补给双方。"""

    def __init__(self, geometry, route_cursors=None):
        """复用冻结地图，只在持续任务模式下保存已提交的路线游标。"""
        self.geometry, self.traces = geometry, {}
        self.route_cursors = route_cursors
        self.next_cursors = {}
        self.field_requests = {}
        self.blocked_moves = set()

    def __getattr__(self, name):
        """地形、占点和服务查询继续交给原地图执行器。"""
        return getattr(self.geometry, name)

    def service_energy_cost(self, unit, own_view):
        """五点对局只采用固定能源预留，当前位置不追加返程路线预算。"""
        return 0

    def movement_service_energy_cost(self, unit, movement, own_view):
        """行进途中同样不追加返程预算，实际位移仍按原地图扣能。"""
        return 0

    def can_service(self, source, target):
        """沿用原地图校验，只记录通过现场检查的野外供需双方。"""
        allowed = self.geometry.can_service(source, target)
        if allowed and 'unit_id' in source:
            self.field_requests[source['unit_id']] = target['unit_id']
        return allowed

    def deliveries(self, before, after):
        """用完整步前后的车载库存扣账生成回执，排除死亡损失和零交付。"""
        previous = {unit['unit_id']: unit for unit in before['units']}
        receipts = []
        for source in after['units']:
            identity = source['unit_id']
            if identity not in self.field_requests or not engine.alive(source):
                continue
            for cargo, balance in source['cargo'].items():
                amount = number(previous[identity]['cargo'][cargo]) - number(balance)
                if amount > 0:
                    receipts.append(dict(side=source['side'], source_id=identity, target_id=self.field_requests[identity],
                                         category='hp' if cargo == 'material' else cargo, amount=str(amount)))
        return receipts

    def committed(self, core):
        """排除能源守卫拒绝的试算轨迹，只保留结算后实际抵达的终点。"""
        positions = {unit['unit_id']: unit['position']['xy'] for unit in core['units']}
        return {identity: trace for identity, trace in self.traces.items()
                if identity in positions
                and tuple(map(number, trace['points'][-1])) == tuple(map(number, positions[identity]))
                and tuple(map(number, trace['points'][0])) != tuple(map(number, positions[identity]))}

    def move(self, unit, destination, seconds, available_energy, reserve_factor, units):
        """按原规则执行移动，并按实际消耗能源截取批准路线前缀。"""
        geometry = self.geometry
        checkpoint = None
        if self.route_cursors is not None and unit['unit_type'] != 'recon' and hasattr(geometry, 'movement_route'):
            geometry, checkpoint, prefix_size = geometry.movement_route(unit, destination, self.route_cursors.get(unit['unit_id']))
        result = geometry.move(unit, destination, seconds, available_energy, reserve_factor, units)
        if not result['moved']:
            origin = unit['position']
            at_target = (origin['layer'] == destination['layer'] and
                         tuple(map(number, origin['xy'])) == tuple(map(number, destination['xy'])))
            if not at_target and result.get('remainder', '0') in (0, '0'):
                self.blocked_moves.add(unit['unit_id'])
            return result
        origin, endpoint = unit['position']['xy'], result['position']['xy']
        points, energy_used = [list(origin)], [number(0)]
        total_energy = number(result['energy'])
        if unit['unit_type'] != 'recon' and hasattr(geometry, 'route'):
            segments = geometry.route(tuple(float(number(value)) for value in origin),
                                      tuple(float(number(value)) for value in destination['xy']),
                                      unit['unit_type'], unit['side'])
            remaining = number(result['energy'])
            for index, segment in enumerate(segments or []):
                cost = segment_cost(unit['unit_type'], segment['terrain'], segment['length'],
                                    segment['longitudinal'], segment['cross'])['energy']
                if cost >= remaining:
                    if checkpoint is not None:
                        checkpoint['index'] += max(0, index + 1 - prefix_size)
                        checkpoint['position'] = result['position']
                        self.next_cursors[unit['unit_id']] = checkpoint
                    break
                if cost:
                    points.append(list(segment['end']))
                    energy_used.append(total_energy - remaining + cost)
                remaining -= cost
        points.append(list(endpoint))
        energy_used.append(total_energy)
        profile = UNIT_PROFILES[unit['unit_type']]
        # 耗时和能耗采用相同地形系数，比例由单位基础参数确定。
        seconds_per_energy = number(60000) / (profile['speed'] * profile['cost'])
        previous = unit.get('route_remainder', '0')
        carry = number(0)
        if isinstance(previous, str) and previous.startswith('{'):
            remainder = json.loads(previous)
            target = dict(xy=[str(number(value)) for value in destination['xy']], layer=destination['layer'])
            if remainder.get('destination') == json.dumps(target, sort_keys=True):
                carry = number(remainder['seconds'])
        offsets = [str(min(number(seconds), max(number(0), cost * seconds_per_energy - carry))) for cost in energy_used]
        self.traces[unit['unit_id']] = dict(side=unit['side'], points=points, offsets=offsets)
        return result


def record_arrivals(core: dict, previous_step: int) -> None:
    """以已确认轨迹的终点时间记录本方移动任务实际到达时刻。"""
    start = previous_step * STEP_SECONDS
    for side, tasks in core['tasks'].items():
        for task in tasks:
            if task['order']['action'] != 'move' or task.get('completed_step') != core['step']:
                continue
            trace = core['movement_traces'].get(task['unit_id'])
            offset = number(trace['offsets'][-1]) if trace else 0
            core['events'].append(dict(kind='task_arrived', unit_id=task['unit_id'], side=side,
                                       task_id=task['task_id'], second=float(start + offset)))


def record_task_endings(before: dict, after: dict) -> None:
    """只在原任务由执行转为结束的帧登记一次最终原因。"""
    old = {task['task_id']: task['status'] for tasks in before['tasks'].values() for task in tasks}
    grouped = {}
    for tasks in after['tasks'].values():
        for task in tasks:
            grouped.setdefault(task['unit_id'], []).append(task)
    for identity, assignment in after.get('unit_assignments', {}).items():
        tasks = grouped.get(identity, [])
        if not tasks or all(old.get(task['task_id']) in fivepoint_tasks.TERMINAL for task in tasks):
            continue
        reason = None
        if all(task['status'] == 'completed' for task in tasks):
            reason = 'completed'
        elif any(task.get('reason') == 'unit_retired' for task in tasks):
            reason = 'unit_retired'
        elif after['result'] is not None:
            reason = 'match_ended'
        elif all(task['status'] in fivepoint_tasks.TERMINAL for task in tasks):
            reason = 'failed'
        if reason:
            second = after['step'] * STEP_SECONDS
            if reason == 'completed':
                # 回执对应整条任务，复合任务取最后一个完成条件的时刻。
                final_tasks = [task for task in tasks if old.get(task['task_id']) != 'completed']
                stamps = []
                for task in final_tasks:
                    stamp = next((event['second'] for event in reversed(after['events'][len(before.get('events', [])):])
                                  if (event['kind'] == 'task_arrived' and event.get('task_id') == task['task_id'])
                                  or (task['order']['action'] == 'capture' and event['kind'] == 'point_captured'
                                      and event.get('point_id') == task['target_point_id']
                                      and event.get('side') == assignment['side'])), second)
                    stamps.append(stamp)
                second = max(stamps, default=second)
            after['events'].append(dict(kind='task_ended', task_id=assignment['task_id'], unit_id=identity,
                                        side=assignment['side'], reason=reason, second=second))


def record_point_relays(core: dict, geometry) -> None:
    """按完整步为各方登记公开据点接力，每点依次记录飞越、接应和实际交付。"""
    records = core.setdefault('point_relays', {side: {} for side in engine.SIDES})
    second = core['step'] * STEP_SECONDS
    for side in engine.SIDES:
        participants = sorted((unit for unit in core['units'] if unit['side'] == side and engine.alive(unit)),
                              key=lambda unit: unit['unit_id'])
        samples = core.get('recon_samples', {}).get(side, {})
        drones = [unit for unit in participants if samples.get(unit['unit_id'], {}).get('observing')]
        vehicles = [unit for unit in participants if unit['unit_type'] == 'ground']
        receipts = {item['target_id']: item for item in core['field_deliveries']
                    if item['side'] == side and item['category'] in ('energy', 'hp') and number(item['amount']) > 0}
        for point in core['points']:
            relay = records[side].get(point['point_id'])
            if relay is None:
                radius = number(point.get('radius_m', 250))
                for drone in drones:
                    offsets = [number(value) - number(center) for value, center in zip(drone['position']['xy'], point['xy'])]
                    if sum(offset * offset for offset in offsets) <= radius * radius:
                        relay = dict(point_id=point['point_id'], recon_id=drone['unit_id'], recon_second=second)
                        records[side][point['point_id']] = relay
                        break
            if relay is None or 'support_id' in relay:
                continue
            present = [unit['unit_id'] for unit in vehicles if geometry.in_point(unit, point)]
            if not present:
                continue
            previous = relay.get('ground_id')
            receiver = previous if previous in present else present[0]
            if receiver not in receipts:
                receiver = next((identity for identity in present if identity in receipts), receiver)
            if receiver != previous:
                relay.update(ground_id=receiver, ground_second=second)
            receipt = receipts.get(receiver)
            if receipt:
                relay.update(support_id=receipt['source_id'], support_second=second,
                             category=receipt['category'], amount=receipt['amount'])


def movement_paths(state: dict, role: str) -> list:
    """只返回本方已确认轨迹，主持人可读取双方；旧快照返回空列表。"""
    core = state['fivepoint']
    return [dict(unit_id=identity, route_id='fivepoint-' + identity, trace_sequence=core['step'],
                 mode='move', status='committed', deployment_test=False,
                 offsets=[float(number(value)) for value in trace.get('offsets', [])],
                 points=[dict(x=float(number(point[0])), z=float(number(point[1]))) for point in trace['points']])
            for identity, trace in core.get('movement_traces', {}).items()
            if role == 'host' or trace['side'] == role]


def point_plan_tasks(core: dict, side: str, commands: list, task_id=None) -> list:
    """把本方人工指令转换为已有的单位任务，使用本局单位和公开据点。"""
    from backend.map_point_game import interpret
    points = {point['point_id']: point for point in core['points']}
    units = {unit['unit_id']: unit for unit in core['units'] if unit['side'] == side}
    tasks, assigned = [], set()
    for command in commands:
        identity = command['unit_id']
        unit = units.get(identity)
        require(unit is not None and engine.alive(unit) and number(unit['energy']) > 0,
                'POINT_UNIT', '请选择本方有能源的在场单位')
        require(identity not in assigned, 'POINT_DUPLICATE', '一个单位在本轮只能指定一项指令')
        assigned.add(identity)
        text = command['text'].strip()
        prefix = task_id or f"point-{core['step']}-{identity}"
        manual = fivepoint_task_inbox.enabled(core)
        if manual and text.startswith('补充能源 '):
            target = units.get(text.removeprefix('补充能源 ').strip())
            require(unit['unit_type'] == 'support' and target is not None and target is not unit and engine.alive(target),
                    'SERVICE_INVALID', '请用补给车选择其他本方在场单位')
            tasks.append(dict(task_id=prefix, unit_id=identity, order=dict(
                action='service', category='energy', target_id=target['unit_id'], balance=100)))
            continue
        observe = manual and text in ('侦察', '原地侦察')
        if observe:
            require(unit['unit_type'] == 'recon', 'POINT_INELIGIBLE', '原地侦察需选择无人机')
        else:
            point_id, capture = interpret(text)
            point = points.get(point_id)
            require(point is not None, 'POINT_UNKNOWN', '当前地图没有这个据点')
            require(not capture or unit['unit_type'] != 'recon', 'POINT_INELIGIBLE', '占点需选择地面单位')
        prerequisites = []
        if unit['unit_type'] == 'recon' and unit['flight'] == 'docked':
            tasks.append(dict(task_id=prefix + '-depart', unit_id=identity, order=dict(action='takeoff')))
            prerequisites.append(prefix + '-depart')
        if observe:
            tasks.append(dict(task_id=prefix, unit_id=identity, depends_on=prerequisites, order=dict(action='observe')))
            continue
        tasks.append(dict(task_id=prefix, unit_id=identity, depends_on=prerequisites,
                          order=dict(action='move', destination=dict(xy=point['xy'], layer=point['layer']))))
        if capture:
            tasks.append(dict(task_id=prefix + '-capture', unit_id=identity, depends_on=[prefix],
                              target_point_id=point_id, order=dict(action='capture')))
    return tasks


def idle_orders(core: dict) -> bool:
    """仅当全场待命、没有计时任务或空中耗能时，允许复用已结算的静止区间。"""
    from backend.fivepoint_tasks import TERMINAL
    return (core['phase'] in ('paused', 'running') and not core['surrender']
            and (fivepoint_task_inbox.enabled(core) or core['frozen'].get('control_mode') == 'auto')
            and not any(core['visible'].values())
            and all(order['action'] == 'wait' for orders in core['plans'].values() for order in orders.values())
            and all(task['status'] in TERMINAL for tasks in core.get('tasks', {}).values() for task in tasks)
            and all(unit['flight'] in ('ground', 'docked') for unit in core['units'] if engine.alive(unit)))


def advance_idle_frame(state: dict, command_id: str) -> dict:
    """在已确认的稳定区间生成兼容回放帧，只累计时间、既有占点收益和观察时间戳。"""
    core = state['fivepoint']
    previous = core['step']
    span = step_span(core)
    core['step'] += span
    for point in core['points']:
        if point['owner'] and not point['contested']:
            core['control'][point['owner']] += span
    for side, visible in core['visible'].items():
        for identity in visible:
            core['history'][side][identity]['observed_second'] = core['step'] * STEP_SECONDS
    core['processed_steps'].append(dict(request_id=command_id, expected_step=previous))
    if core['step'] * STEP_SECONDS % PLAN_SECONDS == 0 and not fivepoint_task_inbox.enabled(core):
        core['phase'] = 'planning'
    engine.finish(core)
    if core['frozen'].get('point_clock') == 'residence-v1':
        fivepoint_residence.finish(core)
    engine.validate(core)
    synchronize(state)
    return dict(title="规则步已提交", detail="移动、观察、交战、服务、占点和终局已原子结算",
                side='host', visibility='public', private_plan=False)


def uninterrupted_travel(core, remaining_seconds):
    """在一次完整结算后确认本段只有一个地面移动任务，且行程与其他阵营相隔足够远。"""
    if (core['phase'] not in ('paused', 'running') or core['surrender']
            or (core['frozen'].get('point_clock') != 'residence-v1' and core['frozen'].get('control_mode') != 'auto')
            or any(core['visible'].values()) or any(point['candidate'] for point in core['points'])
            or core.get('blocked_moves') or core.get('step_halts') or core.get('step_shots') or core.get('field_deliveries')):
        return None
    active = [task for tasks in core.get('tasks', {}).values() for task in tasks if task['status'] not in fivepoint_tasks.TERMINAL]
    running = [task for task in active if task['status'] == 'running']
    if len(running) != 1:
        return None
    task = running[0]
    identity, order = task['unit_id'], task['order']
    if (order['action'] != 'move' or task.get('branches') or 'duration_steps' in task
            or any(other is not task and (other['unit_id'] != identity or task['task_id'] not in other.get('depends_on', []))
                   for other in active)
            or any(item.get('deadline_second', DURATION_SECONDS + 1) <= core['step'] * STEP_SECONDS + remaining_seconds
                   for item in active)
            or [item for plan in core['plans'].values() for item in plan.items()] != [(identity, order)]):
        return None
    units = [unit for unit in core['units'] if engine.alive(unit)]
    mover = next(unit for unit in units if unit['unit_id'] == identity)
    if (mover['unit_type'] == 'recon' or any(unit['flight'] not in ('ground', 'docked') for unit in units)
            or identity not in core.get('movement_traces', {})):
        return None
    if fivepoint_residence.nearby_units(core['points'], [unit for unit in units if unit is not mover]):
        return None
    origin = tuple(map(number, mover['position']['xy']))
    # 用全图单位参数的上界证明区间隔离；随后每条实际折线仍须落在这个包围范围内。
    travel = number(UNIT_PROFILES[mover['unit_type']]['speed']) * remaining_seconds / 60 + 1
    separation = travel + max(profile['vision'] for profile in UNIT_PROFILES.values()) + 1
    if any(max(abs(number(value) - start) for value, start in zip(unit['position']['xy'], origin)) <= separation
           for unit in units if unit['side'] != mover['side']):
        return None
    return identity, origin, travel


def travel_sample(state, command_id, geometry, interval):
    """生成隔离移动区间的兼容回放采样。碰到据点、到达、预算变化或阻塞即交回完整规则。"""
    core = state['fivepoint']
    identity, origin, limit = interval
    unit = next(item for item in core['units'] if item['unit_id'] == identity)
    side = unit['side']
    destination = core['plans'][side][identity]['destination']
    route_cursors = core.get('route_cursors', {}) if core['frozen'].get('point_clock') == 'residence-v1' else None
    recorder = MovementRecorder(geometry, route_cursors)
    if next_step(core) >= DURATION_SECONDS // STEP_SECONDS:
        return None
    trigger = number(30)
    budget = number(unit['energy']) - trigger
    if budget <= 0:
        return None
    motion = recorder.move(deepcopy(unit), destination, step_span(core) * STEP_SECONDS, budget, number(1), core['units'])
    trace = recorder.traces.get(identity)
    if not trace or not motion['moved'] or tuple(map(number, motion['position']['xy'])) == tuple(map(number, destination['xy'])):
        return None
    if any(abs(number(value) - start) > limit for point in trace['points'] for value, start in zip(point, origin)):
        return None
    if fivepoint_residence.nearby_units(core['points'], [unit], traces=recorder.traces):
        return None
    cost = number(motion['energy'])
    if not 0 <= cost <= budget:
        return None
    # 只复制当前采样会改变的字段。段首及以前所有回放帧均可独立校验和重放。
    moved = dict(unit, position=motion['position'], route_remainder=str(motion.get('remainder', 0)),
                 energy_guard=dict(reason='ready', trigger=engine.encode(trigger), second=next_step(core) * STEP_SECONDS))
    ledger = dict(core['ledger'])
    ledger[side] = dict(ledger[side], consumed=dict(ledger[side]['consumed']))
    tasks = dict(core['tasks'])
    tasks[side] = [dict(task, active_steps=task['active_steps'] + 1) if task['unit_id'] == identity and task['status'] == 'running'
                   else task for task in tasks[side]]
    updated = dict(core, units=[moved if item is unit else item for item in core['units']], ledger=ledger, tasks=tasks,
                   control=dict(core['control']), processed_steps=list(core['processed_steps']), movement_traces=recorder.traces)
    if route_cursors is not None:
        cursors = dict(route_cursors)
        cursors.pop(identity, None)
        cursors.update(recorder.next_cursors)
        updated['route_cursors'] = cursors
    engine.spend(updated, moved, 'energy', cost)
    state['fivepoint'] = updated
    return advance_idle_frame(state, command_id)


def apply(state: dict, actor: str, kind: str, payload: dict, command_id: str, *, geometry=None) -> dict:
    """在既有对局事务锁内执行新命令；权限、依据和幂等仍由统一入口检查。"""
    core = state["fivepoint"]
    event = dict(title="五点规则操作已提交", detail="", side=actor, visibility="public", private_plan=False)
    try:
        if kind == "submit_fivepoint_plan":
            require(actor in ("red", "blue"), "ROLE_FORBIDDEN", "主持人不能代替双方提交方案", 403)
            require(core['frozen'].get('control_mode', 'manual') == 'manual', 'AUTONOMOUS_MODE', '自动模式禁止人工改令')
            require(not core.get('planning_run', {}).get('active'), 'PLANNING_BUSY', '共同规划尚未完成')
            if payload.get('point_commands') is not None:
                require(payload.get('decision', 'adopt') == 'adopt' and not payload.get('use_candidate')
                        and not payload['orders'] and payload.get('tasks') is None,
                        'PLAN_FORMAT_CONFLICT', '据点方案不能与其他方案一同提交')
                payload = dict(payload, tasks=point_plan_tasks(core, actor, payload['point_commands']))
            if payload.get('use_candidate'):
                require(payload.get('decision', 'adopt') == 'adopt' and not payload['orders'] and payload.get('tasks') is None,
                        'PLAN_FORMAT_CONFLICT', '采用模型候选不能同时传入其他动作')
                candidate = core.get('planning_candidates', {}).get(actor)
                require(candidate is not None, 'PLAN_CANDIDATE_MISSING', '本轮没有本方模型候选')
                payload = dict(payload, tasks=candidate)
            state["fivepoint"] = engine.submit_plan(core, actor, payload["orders"], payload["expected_step"],
                                                   payload.get('tasks'), payload.get('decision', 'adopt'), payload.get('cancel_task_ids', []))
            state['fivepoint'].get('planning_candidates', {}).pop(actor, None)
            event.update(title="本方方案已处理", visibility=actor, private_plan=True)
        elif kind == "surrender":
            require(actor in ("red", "blue"), "ROLE_FORBIDDEN", "只能提交本方投降", 403)
            state["fivepoint"] = engine.request_surrender(core, actor)
            event.update(title="本方投降已登记", visibility=actor)
        elif kind == "advance_step":
            host_only(actor)
            core = with_current_speeds(core)
            if geometry is None:
                _, geometry = published_map(state)
            route_cursors = core.get('route_cursors', {}) if core['frozen'].get('point_clock') == 'residence-v1' else None
            recorder = MovementRecorder(geometry, route_cursors)
            state["fivepoint"] = engine.advance(core, recorder, core["step"], command_id)
            if fivepoint_task_inbox.enabled(core) and state['fivepoint']['phase'] == 'planning':
                state['fivepoint']['phase'] = core['phase']
            state['fivepoint']['movement_traces'] = recorder.committed(state['fivepoint'])
            state['fivepoint']['field_deliveries'] = recorder.deliveries(core, state['fivepoint'])
            if route_cursors is not None:
                saved = dict(route_cursors)
                for identity in state['fivepoint']['movement_traces']:
                    saved.pop(identity, None)
                    if identity in recorder.next_cursors:
                        saved[identity] = recorder.next_cursors[identity]
                state['fivepoint']['route_cursors'] = saved
            if fivepoint_task_inbox.enabled(core):
                state['fivepoint']['blocked_moves'] = sorted(recorder.blocked_moves)
                if state['fivepoint']['step'] > core['step']:
                    record_arrivals(state['fivepoint'], core['step'])
                    if core['frozen'].get('point_clock') == 'residence-v1':
                        fivepoint_residence.settle(core, state['fivepoint'], geometry)
                if core['frozen'].get('point_clock') == 'residence-v1':
                    fivepoint_residence.finish(state['fivepoint'])
                record_task_endings(core, state['fivepoint'])
            if state['fivepoint']['step'] > core['step']:
                record_point_relays(state['fivepoint'], geometry)
            event.update(title="规则步已提交", detail="移动、观察、交战、服务、占点和终局已原子结算")
        elif kind in ("pause", "begin_exit", "continue"):
            host_only(actor)
            require(core["result"] is None, "GAME_FINISHED", "已结束对局不可继续")
            if kind == "continue":
                require(core["phase"] == "paused", "WAITING_CONFIRMATION", "须等待双方共同采用方案")
                core["phase"] = "running"
            elif core["phase"] == "running":
                core["phase"] = "paused"
            event.update(title="播放状态已更新")
        elif kind == "retry_fivepoint_planning":
            host_only(actor)
            require(core['phase'] == 'technical_pause', 'PHASE_INVALID', '共同规划技术暂停时才可重试')
            # 主持人每次重试都有独立的规划序号，旧存档可从已记录的次数继续。
            state['fivepoint'] = dict(core, phase='planning', pending_plans={}, pending_tasks={},
                                      recovery_round=core['recovery_round'] + 1)
            event.update(title="共同规划恢复已开始")
        elif kind == "abort_fivepoint":
            host_only(actor)
            state["fivepoint"] = engine.technical_abort(core)
            event.update(title="对局已技术中止", detail="不产生竞技胜者")
        else:
            raise ServiceError(409, "FIVEPOINT_COMMAND_FORBIDDEN", "五点规则局不能执行旧演示命令")
        engine.validate(state["fivepoint"])
    except RuleViolation as error:
        raise ServiceError(409, error.code, str(error)) from error
    synchronize(state)
    return event


def assignment_status(core: dict, item: dict, unit: dict, tasks: list) -> str:
    """从当前播放帧提取本单位任务状态；停留原因只采用已记录的事实。"""
    if item['task_text'] == '取消任务':
        return '已取消 · 待命'
    if not engine.alive(unit):
        return '已终止 · 单位已退场'
    if tasks and all(task['status'] == 'completed' for task in tasks):
        return {'capture': '已完成占点', 'observe': '已完成侦察', 'service': '已完成补给'}.get(tasks[-1]['order']['action'], '已到达')
    if core['result'] is not None:
        return '已终止 · 对局结束'
    if any(task['status'] == 'failed' for task in tasks):
        return '任务失败'
    if unit['unit_id'] in core.get('step_halts', []):
        return '遭遇暂停'
    if number(unit['energy']) == 0:
        return '能源耗尽'
    order = core['plans'][unit['side']].get(unit['unit_id'], {})
    active = next((task['order']['action'] for task in tasks if task['status'] == 'running'), None)
    if active in ('observe', 'service', 'takeoff'):
        return {'observe': '侦察中', 'service': '执行补给任务', 'takeoff': '正在起飞'}[active]
    if order.get('action') == 'move':
        if unit['unit_id'] in core.get('movement_traces', {}):
            return '前往目标途中'
        guard = unit.get('energy_guard', {})
        if guard.get('second') == core['step'] * STEP_SECONDS:
            if guard['reason'] in ('low_energy', 'route_exceeds_reserve'):
                return '保留返程能源 · 暂停移动'
            if guard['reason'] in ('service_cost_unknown', 'route_service_unknown'):
                return '返程消耗待确认'
        if any(task['order']['action'] == 'move' and task['status'] == 'completed' for task in tasks):
            return '已到达 · 等待占点'
        return '路线受阻' if unit['unit_id'] in core.get('blocked_moves', []) else '本步未产生位移'
    return '占点中' if order.get('action') == 'capture' else '等待执行'


def projection(state: dict, role: str) -> dict:
    """供页面、存档档案及回放复用同一份席位投影，避免私有库存泄漏。"""
    core = state["fivepoint"]
    if role == "host":
        view = dict(step=core["step"], second=core["step"] * 5, phase=core["phase"], rule_version=VERSION,
                    points=deepcopy(core["points"]), result=deepcopy(core["result"]),
                    events=[dict(deepcopy(event), event_index=index) for index, event in enumerate(core['events'])],
                    public_control={side: str(engine.evaluate(core)[side]["control"]) for side in ("red", "blue")})
    else:
        view = engine.project(core, role)
        if 'point_relays' in core:
            view['point_relays'] = deepcopy(list(core['point_relays'][role].values()))
    if core['frozen'].get('point_clock') == 'residence-v1':
        values = fivepoint_residence.scores(core)
        view['public_control'] = {side: str(values[side]['control']) for side in engine.SIDES}
        if role in engine.SIDES:
            view['own_score'] = engine.encode(values[role])
        for point in view['points']:
            if 'progress' in point:
                point['residence_seconds'] = float(point['progress'] + number(core.get('residence_carry', {}).get(point['point_id'], 0)))
    view['field_deliveries'] = [deepcopy(delivery) for delivery in core.get('field_deliveries', [])
                                if role == 'host' or delivery['side'] == role]
    view['control_mode'] = core['frozen'].get('control_mode', 'manual')
    view['settlement_origin_step'] = core['frozen'].get('ten_second_from_step', -1)
    view['settlement_seconds'] = SETTLEMENT_SECONDS if view['settlement_origin_step'] >= 0 else STEP_SECONDS
    view['persistent_tasks'] = fivepoint_task_inbox.enabled(core)
    if view['persistent_tasks']:
        view['task_events'] = [event for event in view['events'] if event['kind'] in
                               ('task_started', 'task_cancelled', 'task_replaced', 'unit_idle', 'task_arrived', 'task_ended')][-100:]
        units = {unit['unit_id']: unit for unit in core['units']}
        tasks_by_unit = {}
        for tasks in core['tasks'].values():
            for task in tasks:
                tasks_by_unit.setdefault(task['unit_id'], []).append(task)
        view['unit_assignments'] = [
            dict(item, status_text=assignment_status(core, item, units[identity], tasks_by_unit.get(identity, [])))
            for identity, item in core.get('unit_assignments', {}).items() if role == 'host' or item['side'] == role]
    if role in ('red', 'blue'):
        dispatch = core.get('last_dispatch', {}).get(role)
        if dispatch and view['control_mode'] == 'auto':
            view['dispatch_json'] = json.dumps(dispatch, ensure_ascii=False, indent=2)
            labels = {'recon': '侦察组', 'ground': '坦克组', 'support': '保障组'}
            lines = [f"第 {dispatch['second']} 仿真秒签发。本方当时可见 {len(dispatch['observation']['contacts'])} 个对方单位。"]
            for group, label in labels.items():
                lines.append(f"{label}上报了 {len(dispatch['reports'][group])} 项建议任务。")
                for request in dispatch.get('supply_requests', {}).get(group, []):
                    service = '补能' if request['category'] == 'energy' else '维修'
                    lines.append(f"{request['unit_id']} 请求{service}，保障组与总指挥均已收到。")
            lines.append(f"总指挥提交 {len(dispatch['commander'])} 项任务，裁判采用 {len(dispatch['accepted'])} 项，拒绝 {len(dispatch['rejected'])} 项。")
            view['dispatch_summary'] = '\n'.join(lines)
        candidate = view.get('planning_candidate')
        view['planning_candidate_json'] = json.dumps(candidate, ensure_ascii=False, indent=2) if candidate is not None else None
    view['playback_origin_step'] = core.get('playback_origin_step', 0)
    view['planning_active'] = core.get('planning_run', {}).get('active', False)
    run = core.get('planning_run', {})
    view['planning_run_id'] = run.get('run_id')
    view['agent_status_second'] = run.get('step', core['step']) * 5
    current_boundary = (core['phase'] != 'planning' or
                        (run.get('step') == core['step'] and run.get('recovery_round') == core['recovery_round']))
    statuses = run.get('agents', {}) if current_boundary else {}
    allowed = ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')
    visible_sides = ('red', 'blue') if role == 'host' else (role,)
    view['agent_statuses'] = {side: {agent: status for agent, status in statuses.get(side, {}).items()
                                   if agent in ('commander', 'recon', 'ground', 'support') and status in allowed}
                              for side in visible_sides}
    view['agent_status_live'] = False
    failures = core.get('planning_errors', {}) if current_boundary else {}
    failure_details = core.get('planning_error_details', {}) if current_boundary else {}
    def failure_message(side, agent, code):
        """将已保存的格式诊断与截断标记投影给有权限的席位。"""
        detail = failure_details.get(side, {}).get(agent)
        if code == 'MODEL_OUTPUT_INVALID' and isinstance(detail, str):
            return detail
        if code == 'MODEL_OUTPUT_TRUNCATED':
            if detail is False:
                return '模型达到输出长度上限，返回的消息中没有正文'
            if detail is True:
                return '模型返回了正文并报告输出达到长度上限，本次结果未采用'
        return FAILURE_MESSAGES[code]

    view['agent_errors'] = {side: {agent: dict(code=code, message=failure_message(side, agent, code))
                                  for agent, code in failures.get(side, {}).items()
                                  if agent in ('commander', 'recon', 'ground', 'support')
                                  and isinstance(code, str) and code in FAILURE_MESSAGES}
                           for side in visible_sides}
    view['planning_source'] = core.get('planning_source', 'none')
    current_contacts = {contact['unit_id'] for contact in view.get('contacts', [])}
    if role in ('red', 'blue') and role in core.get('recon_samples', {}):
        view['recon_samples'] = [dict(sample, contact_ids=[identity for identity in sample['contact_ids']
                                                           if identity in current_contacts])
                                 for sample in core['recon_samples'][role].values()]
    view['display_contacts'] = [dict(unit_id=contact['unit_id'], unit_type=contact['unit_type'],
        x=float(engine.number(contact['position']['xy'][0])), z=float(engine.number(contact['position']['xy'][1])),
        hp=contact.get('hp'), observed_second=contact['observed_second'], current=contact['unit_id'] in current_contacts)
        for contact in view.get('history', {}).values()]
    view['planning_completed'] = (core.get('planning_run', {}).get('step') == core['step']
                                  and core.get('planning_run', {}).get('recovery_round') == core['recovery_round']
                                  and not view['planning_active'])
    view["waiting_sides"] = [side for side in ("red", "blue") if core["phase"] == "planning" and side not in core["pending_plans"]]
    return view


def combat_endpoint(unit: dict) -> dict:
    """从当前完整步的单位快照复制动画端点，五点局的单位永久退场且不会重生。"""
    return dict(unit_id=unit["unit_id"], life_id=unit.get("life_id") or unit["unit_id"],
                unit_type=unit["unit_type"], side=unit["side"], position=deepcopy(unit["position"]),
                docked=unit.get("flight_state") == "docked")


def attack_events(core: dict, units: dict, role: str) -> list:
    """按开火时的观察资格公开本步弹迹，弹药余量仅对射手本方和主持人可见。"""
    events = []
    second = core["step"] * STEP_SECONDS
    for shot in core.get("step_shots", []):
        source = units[shot["source_id"]]
        target = units[shot["target_id"]]
        if role not in ("host", source["side"]) and not (role == target["side"] and shot["witnessed_by_target"]):
            continue
        endpoint = combat_endpoint(target)
        endpoint["docked"] = shot["target_docked"]
        hp_after = number(shot["hp_after"])
        event = dict(event_id=f"fivepoint-{second}-{source['unit_id']}", at=second,
                     source=combat_endpoint(source), target=endpoint, amount=float(number(shot["amount"])),
                     hp_after=float(hp_after), lethal=hp_after == 0)
        if role in ("host", source["side"]):
            event["ammo_after"] = shot["ammo_after"]
        events.append(event)
    return events


def combat_contacts(contacts: list, units: dict) -> list:
    """为当前已观察到的敌军补齐 Unity 端点、阵营和耐久，保留原有米制观察坐标。"""
    result = []
    for contact in contacts:
        unit = units[contact["unit_id"]]
        endpoint = combat_endpoint(unit)
        endpoint["position"].update(contact["position"])
        endpoint.update(durability=float(number(contact["hp"])), flight_state=unit.get("flight_state"),
                        max_durability=UNIT_PROFILES[unit["unit_type"]]["hp"])
        result.append(contact | endpoint)
    return result


def enrich(units: list, map_hash=None, span=1) -> list:
    """五点单位展示采用实际冻结参数，不显示旧演示的防御或伤害设计参考值。"""
    for unit in units:
        profile = UNIT_PROFILES[unit["unit_type"]]
        speed = PREVIOUS_SPEEDS[unit["unit_type"]] if map_hash == PREVIOUS_SPEED_MAP_HASH else profile["speed"]
        unit.update(life_id=unit.get("life_id") or unit["unit_id"], ammo=unit["supply"], max_ammo=profile["ammo"],
                    max_durability=profile["hp"], docked=unit.get("flight_state") == "docked")
        unit["attributes"] = dict(vision_m=profile["vision"], damage=16 if unit["unit_type"] == "ground" else 0,
            defense_percent=0, attack_range_m=600 if unit["unit_type"] == "ground" else 0,
            reference_only=False, durability_known=True, energy_known=True, supply_known=True,
            max_health=profile["hp"], max_energy=100, max_supply=profile["ammo"],
            speed_m_per_step=speed * span / 12, speed_m_per_minute=speed,
            energy_per_km=profile["cost"], attack_interval_steps=2 // span, attack_supply_cost=1,
            service_range_m=100, service_amount=2 * span)
    return units
