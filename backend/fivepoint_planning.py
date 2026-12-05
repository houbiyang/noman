"""五点共同规划：冻结双方私有输入、共享整轮期限、一次修复和原子共同采用。"""

from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from functools import partial
import json
import logging
import re
from threading import Lock
from time import monotonic

from pydantic import ValidationError

from backend import fivepoint_engine as engine
from backend.agent_model import MessageModel
from backend.contracts import FivepointBranch, FivepointOrder, FivepointPosition, FivepointTargetArea, FivepointTask
from backend.fivepoint_messages import (
    CommanderInput, CommanderReport, GroupFacts, ProposalRef, RequestingInput, RequestingReport,
    RequestReply, RoundView, SupportInput, SupportReport, TaskReport,
)
from backend.fivepoint_parameters import DURATION_SECONDS, PLAN_SECONDS, UNIT_PROFILES, number, require
from backend.fivepoint_tasks import accept_independent
from backend.runtime import ServiceError


FAILURE_MESSAGES = {
    'MODEL_OUTPUT_TRUNCATED': '模型输出达到上限，任务 JSON 被截断',
    'MODEL_REQUEST_FAILED': '模型请求失败或超时',
    'MODEL_TIMEOUT': '等待模型服务响应超时',
    'MODEL_NETWORK_ERROR': '模型网络连接失败或传输中断',
    'MODEL_HTTP_ERROR': '模型服务返回 HTTP 错误',
    'MODEL_RESPONSE_INVALID': '模型接口响应格式无效',
    'MODEL_OUTPUT_INVALID': '任务格式修复机会已用尽',
    'MODEL_BUDGET_EXCEEDED': '本方本轮用量预算已耗尽',
    'MODEL_NOT_CONFIGURED': '本方模型地址、名称或密钥未就绪',
    'MODEL_INPUT_TOO_LARGE': '模型输入超过长度限制',
    'MODEL_RESPONSE_TOO_LARGE': '模型响应超过长度限制',
    'PLANNING_TIMEOUT': '共同规划超过本轮时限',
    'PLANNING_FAILED': '规划执行异常，请查看服务端运行记录',
}


task_message_model = partial(MessageModel, direct_json=True)
JSON_FENCE = re.compile(r'```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```', re.IGNORECASE | re.DOTALL)
REPORT_LOCATION_NAMES = {
    name for model in (RequestingReport, SupportReport, RequestReply, ProposalRef, FivepointTask,
                       FivepointBranch, FivepointOrder, FivepointPosition, FivepointTargetArea)
    for name in model.model_fields
} | {'ProposalRef', 'FivepointTask'}


class ReportFormatError(ValueError):
    """可记录的任务格式诊断，仅包含固定说明、契约字段和数组位置。"""


def unique_fields(pairs):
    """拒绝重复键，避免模型正文与后端实际读取的值产生歧义。"""
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ReportFormatError('JSON 对象中存在重复字段')
        fields[key] = value
    return fields


def normalize_task_integer(value):
    """将计时字段中的十进制整数字符串转为整数，其余类型交给契约校验。"""
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,4}', value.strip()):
        return int(value)
    return value


def normalize_report(report, output_type, empty_request_array, reports):
    """整理能唯一解释的报告格式，再交给原角色契约检查。"""
    if isinstance(report, list):
        report = {'tasks': report}
    if not isinstance(report, dict) or 'tasks' not in report:
        return report
    for field in ('tasks', 'supply_requests', 'request_responses'):
        if isinstance(report.get(field), dict):
            report[field] = [report[field]]
    if empty_request_array and report.get(empty_request_array) is None:
        report[empty_request_array] = []
    if output_type is SupportReport and isinstance(report.get('request_responses'), list):
        for reply in report['request_responses']:
            if isinstance(reply, dict) and reply.get('status') in ('deferred', 'unavailable'):
                reply.setdefault('task_id', None)
    if not isinstance(report['tasks'], list):
        return report
    for index, task in enumerate(report['tasks']):
        if output_type is CommanderReport and isinstance(task, str):
            matching_groups = [group for group, candidates in reports.items()
                               for candidate in candidates if candidate['task_id'] == task]
            if len(matching_groups) == 1:
                report['tasks'][index] = {'from_group': matching_groups[0], 'task_id': task}
                continue
            raise ReportFormatError(f'字段 tasks.{index} 的任务编号无法唯一匹配本方本轮建议')
        if isinstance(task, dict):
            for field in ('duration_steps', 'deadline_second'):
                if field in task:
                    task[field] = normalize_task_integer(task[field])
            order = task.get('order')
            if isinstance(order, dict) and 'duration_steps' in order:
                duration = normalize_task_integer(order.pop('duration_steps'))
                if 'duration_steps' in task and (type(task['duration_steps']) is not type(duration)
                                                 or task['duration_steps'] != duration):
                    raise ReportFormatError(f'字段 tasks.{index}.duration_steps 与 order.duration_steps 冲突')
                task['duration_steps'] = duration
    return report


def decode_report(content, output_type, *, normalize=False, empty_request_array=None, reports=None):
    """按当前角色契约一次校验完整对象。"""
    if not isinstance(content, str):
        raise ReportFormatError('模型未返回文本')
    if normalize:
        content = content.strip().removeprefix('\ufeff').strip()
        if fence := JSON_FENCE.fullmatch(content):
            content = fence[1]
    result = json.loads(content, object_pairs_hook=unique_fields)
    if normalize:
        result = normalize_report(result, output_type, empty_request_array, reports or {})
    try:
        output_type.model_validate_json(json.dumps(result, allow_nan=False), strict=True)
    except ValidationError as error:
        issue = error.errors(include_input=False, include_context=False, include_url=False)[0]
        field = '.'.join(str(part) if isinstance(part, int) or part in REPORT_LOCATION_NAMES else '未知字段'
                         for part in issue['loc'])[:120]
        raise ReportFormatError(f'字段 {field or "报告根节点"} 未通过校验（{issue["type"]}）') from error
    return result


def decode_tasks(content, *, requests=None, eligible=None, normalize=False) -> list:
    """先验证整份消息的 JSON 结构，成功后才发布补给请求。"""
    result = decode_report(content, RequestingReport if requests is not None else TaskReport, normalize=normalize,
                           empty_request_array='supply_requests' if requests is not None and not eligible else None)
    if requests is not None:
        entries = result.get('supply_requests', [])
        if not isinstance(entries, list) or len(entries) > len(eligible):
            raise ReportFormatError('补给请求须对应本组的实际缺口')
        selected = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict) or entry not in eligible or entry in selected:
                raise ReportFormatError(f'字段 supply_requests.{index} 重复或不在本组可选范围内')
            selected.append(entry)
        requests[:] = selected
    return result['tasks']


def check_request_responses(report, requests, unit_ids):
    """逐条匹配实际请求；关联的服务建议仍需在签发后交由裁判校验。"""
    pending = {(entry['unit_id'], entry['category']) for group in requests.values() for entry in group}
    tasks = report['tasks']
    for index, reply in enumerate(report['request_responses']):
        path = f'request_responses.{index}'
        key = reply['unit_id'], reply['category']
        if key not in pending:
            raise ReportFormatError(f'字段 {path} 对应的请求重复或不存在')
        pending.remove(key)
        if reply['status'] == 'proposed':
            matches = [item for item in tasks if item['task_id'] == reply['task_id']]
            if len(matches) != 1:
                raise ReportFormatError(f'字段 {path}.task_id 必须引用本次报告中唯一的服务任务')
            order = matches[0]['order']
            if (matches[0]['unit_id'] not in unit_ids or order['action'] != 'service'
                    or (order.get('target_id'), order.get('category')) != key):
                raise ReportFormatError(f'字段 {path}.task_id 引用的服务单位、对象或类别不匹配')
        else:
            if reply['task_id'] is not None:
                raise ReportFormatError(f'字段 {path}.task_id 在暂缓或无法处理时必须为 null')
            if any(item['order']['action'] == 'service' and
                   (item['order'].get('target_id'), item['order'].get('category')) == key for item in tasks):
                raise ReportFormatError(f'字段 {path} 已有匹配的服务建议，须答复 proposed 并引用任务编号')
    if pending:
        raise ReportFormatError('request_responses 须覆盖每一条实际请求')


def expand_commander_tasks(items, reports):
    """在原顺序内展开本方本轮建议引用，并记录对应的签发位置。"""
    expanded, sources = [], []
    for index, item in enumerate(items):
        if 'from_group' in item:
            matched = [task for task in reports[item['from_group']] if task['task_id'] == item['task_id']]
            if len(matched) != 1:
                raise ReportFormatError(f'字段 tasks.{index}.task_id 必须对应本方本轮本组唯一的任务编号')
            sources.append(dict(index=index, **item))
            item = matched[0]
        expanded.append(item)
    if sources:
        identities = [item['task_id'] for item in expanded]
        if any(identities.count(ref['task_id']) != 1 for ref in sources):
            raise ReportFormatError('引用后的任务编号与其他签发项重复')
    return expanded, sources


def task_receipt(task, unit, previous_positions):
    """比较签发与本轮两个端点；无历史时保持未知，不据此推断途中路线。"""
    changed = arrived = None
    if task.order.action == 'move' and task.order.destination is not None:
        def position_key(position):
            return position.layer, tuple(number(value) for value in position.xy)
        current = position_key(unit.position)
        arrived = current == position_key(task.order.destination)
        previous = previous_positions.get(unit.unit_id)
        if previous:
            changed = current != (previous['layer'], tuple(number(value) for value in previous['xy']))
    return dict(task_id=task.task_id, unit_id=task.unit_id, status=task.status, reason=task.reason,
                action=task.order.action, target_point_id=task.target_point_id,
                position_changed_since_dispatch=changed, at_destination=arrived)


def plan_side(view: dict, configuration, model_factory, deadline: float, on_status=None, on_failure=None,
              dispatch_mode=False, samples=None, previous_dispatch=None) -> dict:
    """三个兵种角色并行提出任务，总指挥汇总；全方仅共用一次格式修复机会。"""
    lock = Lock()
    accounting = dict(repairs=0, calls=0, tokens=0)
    # 通过 JSON 入口兼容旧快照的坐标数组，严格筛选本次允许送入模型的字段。
    round_view = (RoundView.model_validate_json(json.dumps({key: view[key] for key in RoundView.model_fields},
                                                          allow_nan=False), strict=True) if dispatch_mode else None)
    requests = {'recon': [], 'ground': []}
    request_responses, sources = [], []
    facts = {}
    if dispatch_mode:
        previous_positions = {unit['unit_id']: unit['position'] for unit in
                              (previous_dispatch or {}).get('observation', {}).get('units', []) if unit.get('position')}
        units = {unit.unit_id: unit for unit in round_view.units}
        for group in ('recon', 'ground', 'support'):
            own_ids = {unit.unit_id for unit in round_view.units if unit.unit_type == group}
            facts[group] = GroupFacts(
                observations=[dict(unit_id=identity, observing=sample['observing'], contact_count=len(sample['contact_ids']))
                              for identity, sample in (samples or {}).items() if identity in own_ids],
                receipts=[task_receipt(task, units[task.unit_id], previous_positions)
                          for task in round_view.own_tasks if task.unit_id in own_ids])

    def invoke(role, reports=None):
        """每次请求使用剩余时间和总预算，响应晚到时丢弃且不再调用模型。"""
        instructions = (
            '你是虚构青岚五点游戏的' + role + '。仅依据本方合法视图提出任务，不修改世界状态。'
            '任务在每60仿真秒共同采用，执行步长为10个仿真秒；范围攻击和补给分支须明确授权。'
            '未知路线不能推断为可通行；历史敌情不代表当前可见。不得输出分数或任务完成状态。'
            '兵种角色仅为本方同名 unit_type 的单位提出任务，总指挥汇总本方三个报告。'
            '只规划当前60秒内必要的任务，避免重复任务。任务ID简短，省略不适用的可选字段，保留所属角色的必填字段。'
            'duration_steps 与 deadline_second 属于任务，和 order 同级。wait须提供duration_steps；'
            'hold、patrol、范围attack须提供duration_steps或deadline_second。'
            '保障车有库存且友军有缺口时，检查能否提交service任务：用target_id指定友军，category选energy、ammo或hp，'
            'amount（累计交付）与balance（目标余额）只填一个。弹药只补坦克，维修扣材料。双方须整步停驻在同一合法服务面、'
            '相距不超过100米，无人机须已停靠；每车每步仅一个目标一种资源，10秒最多4点。接收者不能同时移动、开火或提供服务。'
            '尚未到位时，先安排可确认的接近或停靠任务，用depends_on让补给从双方到位后的下一步开始。'
            '先确定可在输出预算内完整返回的精简方案，简短推理，不复述规则或逐字段解释；必须完整闭合JSON。'
            '仅输出一个 JSON 对象，禁止代码围栏、注释、重复字段及前后说明。'
        )
        if dispatch_mode:
            instructions += '共同目标是按本局冻结的胜负与计分规则取得胜利；任务采用与最终得分由规则执行器判定。'
        eligible = None
        policy = getattr(configuration, role)
        if dispatch_mode:
            role_view = round_view
            if role != 'commander':
                group_units = {unit.unit_id for unit in round_view.units if unit.unit_type == role}
                role_view = round_view.model_copy(update={'own_tasks': [task for task in round_view.own_tasks
                                                                        if task.unit_id in group_units]})
            common = dict(role=role, view=role_view, policy=policy, format_error=None,
                          round_number=view['second'] // PLAN_SECONDS + 1,
                          remaining_seconds=DURATION_SECONDS - view['second'])
            if role in requests:
                eligible = [dict(unit_id=unit['unit_id'], category=category) for unit in view['units']
                            if unit['unit_type'] == role and unit['retired'] is None
                            for category in (('energy', 'hp', 'ammo') if role == 'ground' else ('energy', 'hp'))
                            if number(unit[category]) < UNIT_PROFILES[role][category]]
                envelope = RequestingInput(**common, eligible_requests=eligible, feedback=facts[role])
                instructions += 'supply_requests 必须是数组，从 eligible_requests 原样选择，无需求时返回空数组。'
            elif role == 'support':
                envelope = SupportInput(**common, supply_requests=requests, feedback=facts[role])
                instructions += 'request_responses 对每条请求答复一次：proposed 引用本次服务任务，deferred 或 unavailable 的 task_id 为 null。'
            else:
                envelope = CommanderInput(**common, reports=reports, supply_requests=requests,
                                          feedback=facts, request_responses=request_responses)
                instructions += '原样采用建议时仅填 {"from_group":"组名","task_id":"原编号"}；新增或修改时给出完整任务。'
            payload = envelope.model_dump(mode='json', exclude_unset=True)
            payload['policy'] = policy.model_dump()
        else:
            payload = dict(view=view, reports=reports, policy=policy.model_dump())
        output_type = RequestingReport if eligible is not None else TaskReport
        example = dict(tasks=[], supply_requests=[]) if eligible is not None else dict(tasks=[])
        if dispatch_mode and role == 'support':
            output_type, example = SupportReport, dict(tasks=[], request_responses=[])
        elif dispatch_mode and role == 'commander':
            output_type = CommanderReport
        instructions += ('无任务且无请求时的完整返回示例：' + json.dumps(example) +
                         '。整个回复必须符合 JSON Schema：' + json.dumps(output_type.model_json_schema(), ensure_ascii=False, separators=(',', ':')))
        messages = [dict(role='system', content=instructions),
                    dict(role='user', content=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))]
        while True:
            remaining = deadline - monotonic()
            require(remaining > 0, 'PLANNING_TIMEOUT', '共同规划已超时')
            request_configuration = configuration.model_copy(deep=True)
            request_configuration.model.timeout_seconds = min(configuration.model.timeout_seconds, remaining)
            with lock:
                remaining_tokens = configuration.max_total_tokens - accounting['tokens']
                require(remaining_tokens > 0, 'MODEL_BUDGET_EXCEEDED', '本轮用量预算已经耗尽')
                accounting['calls'] += 1
            truncation = None
            try:
                message, usage = model_factory(request_configuration).complete(messages, [], remaining_tokens)
            except ServiceError as error:
                if error.code != 'MODEL_OUTPUT_TRUNCATED':
                    raise
                usage = getattr(error, 'usage', {})
                # 未返回可靠用量时无法判断剩余预算，保留失败而不追加调用。
                if not usage.get('total_tokens'):
                    raise
                truncation = error
                message = {}
            require(monotonic() <= deadline, 'PLANNING_TIMEOUT', '共同规划响应晚到')
            with lock:
                accounting['tokens'] += usage.get('total_tokens', 0)
                require(accounting['tokens'] <= configuration.max_total_tokens, 'MODEL_BUDGET_EXCEEDED', '本轮用量超过预算')
            try:
                if output_type is SupportReport:
                    report = decode_report(message.get('content'), output_type, normalize=True,
                                           empty_request_array='request_responses' if not any(requests.values()) else None)
                    check_request_responses(report, requests, {unit.unit_id for unit in round_view.units if unit.unit_type == role})
                    request_responses[:] = report['request_responses']
                    return report['tasks']
                if output_type is CommanderReport:
                    report = decode_report(message.get('content'), output_type, normalize=True, reports=reports)
                    tasks, references = expand_commander_tasks(report['tasks'], reports)
                    sources[:] = references
                    return tasks
                return decode_tasks(message.get('content'), requests=requests[role] if eligible is not None else None,
                                    eligible=eligible, normalize=True)
            except (ValueError, TypeError, RecursionError) as invalid:
                if isinstance(invalid, ReportFormatError):
                    detail = str(invalid)
                elif isinstance(invalid, json.JSONDecodeError):
                    detail = f'JSON 语法无效（第 {invalid.lineno} 行，第 {invalid.colno} 列）'
                else:
                    detail = '模型输出无法解析为任务报告'
                with lock:
                    if accounting['repairs'] and truncation is not None:
                        raise truncation
                    if accounting['repairs']:
                        error = ServiceError(422, 'MODEL_OUTPUT_INVALID', '本轮格式修复机会已经用尽')
                        error.format_detail = detail
                        raise error from invalid
                    accounting['repairs'] += 1
                correction = ('上次输出超出预算被截断。请减少任务数量，每个单位只给出当前最必要的一项任务，'
                              '总指挥直接选取兵种报告中必要且无冲突的任务，不展开逐项分析。'
                              '省略不适用的可选字段，保留必填字段，确保在输出上限内返回完整JSON。' if truncation is not None
                              else '正文未通过任务报告校验。' + detail + '。')
                correction += '请按原输出契约重新返回完整对象。'
                if dispatch_mode:
                    payload['format_error'] = correction
                    messages[1] = dict(role='user', content=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
                else:
                    messages.append(dict(role='user', content=correction))

    def complete(role, reports=None):
        """只上报角色运行状态，不上报模型内容、用量或私有报告。"""
        if on_status:
            on_status(role, 'running')
        try:
            tasks = invoke(role, reports)
        except Exception as error:
            code = getattr(error, 'code', 'PLANNING_FAILED')
            code = code if code in FAILURE_MESSAGES else 'PLANNING_FAILED'
            detail = getattr(error, 'format_detail', None) if code == 'MODEL_OUTPUT_INVALID' else getattr(error, 'has_output_text', None)
            logging.getLogger(__name__).warning('五点角色规划失败：role=%s code=%s', role, code)
            if on_failure:
                on_failure(role, code, detail)
            if on_status:
                on_status(role, 'failed')
            raise
        if on_status:
            on_status(role, 'succeeded')
        return tasks

    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='fivepoint-role')
    try:
        first_roles = ('recon', 'ground') if dispatch_mode else ('recon', 'ground', 'support')
        pending = {role: pool.submit(complete, role) for role in first_roles}
        _, unfinished = wait(pending.values(), timeout=max(0, deadline - monotonic()))
        require(not unfinished, 'PLANNING_TIMEOUT', '兵种规划超时')
        reports = {role: future.result() for role, future in pending.items()}
        if dispatch_mode:
            reports['support'] = complete('support')
        tasks = complete('commander', reports)
        return dict(tasks=tasks, reports=reports, supply_requests=requests, **accounting,
                    group_feedback={role: item.model_dump() for role, item in facts.items()},
                    request_responses=request_responses, proposal_refs=sources)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def run_round(state: dict, configurations: dict, model_factory=task_message_model, budget_seconds=120, on_status=None) -> dict:
    """从同一冻结时刻生成双方方案；任一失败均不采用，迟到线程无状态写入能力。"""
    require(state['phase'] == 'planning' and not state['pending_plans'] and state['step'] % 12 == 0,
            'PLAN_BOUNDARY_INVALID', '共同规划边界无效')
    require(set(configurations) == {'red', 'blue'} and 0 < budget_seconds <= 120,
            'PLANNING_CONFIGURATION_INVALID', '必须配置双方且整轮预算不超过120秒')
    basis = deepcopy(state)
    basis['planning_errors'] = {}
    basis.pop('planning_error_details', None)
    failures, failure_details, failure_lock = {}, {}, Lock()

    def record_failure(side, role, code, detail):
        """记录脱敏的格式诊断或截断时的正文标记。"""
        with failure_lock:
            failures.setdefault(side, {})[role] = code
            if (code == 'MODEL_OUTPUT_TRUNCATED' and isinstance(detail, bool)
                    or code == 'MODEL_OUTPUT_INVALID' and isinstance(detail, str)):
                failure_details.setdefault(side, {})[role] = detail
        message = '五点共同轮角色错误：side=%s role=%s code=%s'
        if code == 'MODEL_OUTPUT_INVALID' and isinstance(detail, str):
            logging.getLogger(__name__).warning(message + ' detail=%s', side, role, code, detail)
        else:
            logging.getLogger(__name__).warning(message, side, role, code)

    def failed_round(side, code):
        """冻结已收到的角色错误，迟到线程不能修改本轮结果。"""
        result = engine.fail_planning(basis, side, code)
        with failure_lock:
            result['planning_errors'] = deepcopy(failures)
            if failure_details:
                result['planning_error_details'] = deepcopy(failure_details)
        return result

    views = {side: engine.project(basis, side) for side in ('red', 'blue')}
    deadline = monotonic() + budget_seconds
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='fivepoint-side')
    try:
        futures = {side: pool.submit(plan_side, views[side], configurations[side].model_copy(deep=True), model_factory, deadline,
                                    (lambda role, status, side=side: on_status(side, role, status)) if on_status else None,
                                    lambda role, code, detail, side=side: record_failure(side, role, code, detail),
                                    dispatch_mode=basis['frozen'].get('control_mode') == 'auto',
                                    samples=basis.get('recon_samples', {}).get(side),
                                    previous_dispatch=basis.get('last_dispatch', {}).get(side))
                   for side in ('red', 'blue')}
        _, unfinished = wait(futures.values(), timeout=max(0, deadline - monotonic()))
        if unfinished:
            return failed_round(next(side for side in futures if futures[side] in unfinished), 'PLANNING_TIMEOUT')
        proposals = {}
        for side, future in futures.items():
            try:
                proposals[side] = future.result()
            except Exception as error:
                # 不将模型原始内容或服务异常正文写入双方可见错误。
                logging.getLogger(__name__).warning('五点共同规划失败：%s', type(error).__name__)
                return failed_round(side, 'PLANNING_FAILED')
        result = basis
        feedback = {}
        dispatch = {}
        for side in ('red', 'blue'):
            accepted, rejected = accept_independent(basis, side, proposals[side]['tasks'])
            result = engine.submit_plan(result, side, {}, basis['step'], tasks=accepted)
            if basis['frozen'].get('control_mode') == 'auto':
                view = views[side]
                dispatch[side] = dict(message_version=2, second=view['second'],
                    observation={key: view[key] for key in ('units', 'contacts', 'points', 'own_resources',
                                                            'public_control', 'own_score')},
                    reports=proposals[side]['reports'], supply_requests=proposals[side]['supply_requests'],
                    group_feedback=proposals[side]['group_feedback'], request_responses=proposals[side]['request_responses'],
                    proposal_refs=proposals[side]['proposal_refs'],
                    commander=proposals[side]['tasks'],
                    accepted=accepted, rejected=rejected)
            feedback[side] = dict(rejected=rejected, calls=proposals[side]['calls'],
                                  tokens=proposals[side]['tokens'], repairs=proposals[side]['repairs'])
        result['planning_feedback'] = feedback
        if dispatch:
            result['last_dispatch'] = dispatch
        result['planning_source'] = 'model'
        return result
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
