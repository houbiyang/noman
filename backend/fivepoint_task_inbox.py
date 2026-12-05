"""五点手动对局的据点任务收件箱，复用事务命令表保存回执。"""

from backend import fivepoint_tasks
from backend.demo_domain import require
from backend.fivepoint_parameters import RuleViolation
from backend.runtime import ServiceError


def enabled(core):
    """旧存档缺少标志时使用原有的整方方案。"""
    return core.get('frozen', {}).get('task_submission') == 'unit-v1'


def queue(connection, game, side, command_id, payload, *, previous_in_batch=None):
    """在对局锁内分配接收顺序；分钟任务已锁定时将新输入排到下一边界。"""
    from backend.fivepoint_round_worker import current_job
    from backend.fivepoint_service import point_plan_tasks
    core = game['state_payload']['fivepoint']
    require(side in ('red', 'blue') and enabled(core), 'POINT_ROLE', '请使用本方持续任务席位', 403)
    require(core['result'] is None and core['phase'] in ('paused', 'running'),
            'POINT_PHASE', '当前无法提交据点任务')
    commands = payload.get('point_commands') or []
    require(len(commands) == 1 and not payload.get('orders') and payload.get('tasks') is None
            and payload.get('decision', 'adopt') == 'adopt' and not payload.get('cancel_task_ids')
            and not payload.get('use_candidate'), 'POINT_INPUT', '每次只提交一个单位的据点任务或取消指令')
    command = commands[0]
    identity, text = command['unit_id'], command['text'].strip()
    require(any(unit['side'] == side and unit['unit_id'] == identity for unit in core['units']),
            'POINT_UNIT', '请选择本方在场单位')
    tasks = []
    if text != '取消任务':
        try:
            tasks = fivepoint_tasks.validate_tasks(core, side, point_plan_tasks(core, side, commands, str(command_id)))
        except RuleViolation as error:
            raise ServiceError(422, error.code, str(error)) from error
    if previous_in_batch is None:
        job = current_job(connection, game)
        locked = job and job['status'] in ('queued', 'running')
        effective = (core['step'] // 12 + 1) * 12 if locked else core['step']
        require(effective < 720, 'POINT_FINISHED', '最后一分钟已开始，已无可用的任务边界')
        effective_second = effective * 5
        sequence = connection.execute("""SELECT COALESCE(MAX((result_payload->>'task_sequence')::bigint),0)+1 AS n
            FROM game_commands WHERE game_id=%s AND origin_branch_id=%s AND result_payload ? 'task_sequence'""",
            (game['id'], game['active_branch_id'])).fetchone()['n']
    else:
        effective_second = previous_in_batch['effective_second']
        sequence = previous_in_batch['task_sequence'] + 1
    return dict(task_id=str(command_id), unit_id=identity, side=side, task_text=text, task_sequence=sequence,
                effective_second=effective_second, unit_tasks=tasks, branch_id=str(game['active_branch_id']),
                snapshot_id=str(game['head_snapshot_id']))


def latest(connection, game, *, through_second=None, side=None):
    """按分支、席位和边界筛选后取各单位最后接受的输入，锁段时与提交共用对局锁。"""
    clauses = ["game_id=%s", "origin_branch_id=%s", "result_payload ? 'task_sequence'", "status='succeeded'"]
    values = [game['id'], game['active_branch_id']]
    if through_second is not None:
        clauses.append("(result_payload->>'effective_second')::integer <= %s")
        values.append(through_second)
    if side is not None:
        clauses.append("result_payload->>'side'=%s")
        values.append(side)
    rows = connection.execute("""SELECT DISTINCT ON (result_payload->>'unit_id') result_payload
        FROM game_commands WHERE """ + ' AND '.join(clauses) + """
        ORDER BY result_payload->>'unit_id',(result_payload->>'task_sequence')::bigint DESC""", values).fetchall()
    inherited = {}
    for item in game['state_payload']['fivepoint'].get('restored_inputs', []):
        if ((side is None or item['side'] == side)
                and (through_second is None or item['effective_second'] <= through_second)):
            inherited[item['unit_id']] = item
    for row in rows:
        item = row['result_payload']
        inherited[item['unit_id']] = item
    return list(inherited.values())


def check_service_targets(connection, game, side, receipt):
    """在提交边界检查接收者的未完成任务，避免冲突的人工清单阻塞下一段结算。"""
    core = game['state_payload']['fivepoint']
    orders = {}
    for task in core['tasks'][side]:
        if task['status'] not in fivepoint_tasks.TERMINAL:
            orders.setdefault(task['unit_id'], []).append(task['order'])
    applied = core.get('unit_assignments', {})
    for item in [*latest(connection, game, through_second=receipt['effective_second'], side=side), receipt]:
        identity = item['unit_id']
        if applied.get(identity, {}).get('task_id') != item['task_id']:
            orders[identity] = [task['order'] for task in item['unit_tasks']]
    receivers = set()
    for sequence in orders.values():
        for order in sequence:
            if order['action'] != 'service':
                continue
            target = order['target_id']
            require(target not in receivers, 'SERVICE_CONFLICT', f'{target} 已有补给车，请只保留一个补给来源')
            require(all(item['action'] in ('wait', 'observe', 'hold', 'capture') for item in orders.get(target, [])),
                    'SERVICE_CONFLICT', f'{target} 有冲突任务，请先结束或取消该单位的任务再补给')
            receivers.add(target)


def apply_inputs(core, receipts):
    """只替换指定单位的任务；同一回执再次出现时保留任务执行进度。"""
    assignments = core.setdefault('unit_assignments', {})
    for receipt in receipts:
        side, identity = receipt['side'], receipt['unit_id']
        if assignments.get(identity, {}).get('task_id') == receipt['task_id']:
            continue
        core.get('route_cursors', {}).pop(identity, None)
        old = assignments.get(identity)
        second = core['step'] * 5
        if old and any(task['unit_id'] == identity and task['status'] not in fivepoint_tasks.TERMINAL
                       for task in core['tasks'][side]):
            core['events'].append(dict(kind='task_cancelled' if not receipt['unit_tasks'] else 'task_replaced',
                                       task_id=old['task_id'], unit_id=identity, side=side, second=second,
                                       command_id=receipt['task_id']))
        core['events'].append(dict(kind='task_started' if receipt['unit_tasks'] else 'unit_idle',
                                   task_id=receipt['task_id'], unit_id=identity, side=side, second=second))
        core['tasks'][side] = [task for task in core['tasks'][side] if task['unit_id'] != identity]
        core['tasks'][side].extend(receipt['unit_tasks'])
        core['plans'][side].pop(identity, None)
        assignments[identity] = {key: receipt[key] for key in
                                 ('task_id', 'unit_id', 'side', 'task_text', 'effective_second')}
