"""验证双边角色状态的来源、顺序和隔离，不连接真实模型或业务数据库。"""

from copy import deepcopy
import json
from threading import Lock
import unittest

from backend.agent_contracts import AgentConfiguration
from backend import fivepoint_engine as engine
from backend.fivepoint_coordinator import FivepointCoordinator
from backend.fivepoint_messages import CommanderReport
from backend.fivepoint_planning import check_request_responses, decode_report, decode_tasks, expand_commander_tasks, run_round
from backend.runtime import ServiceError
from backend.fivepoint_service import projection
from backend.tests import test_fivepoint_completion as planning_fixtures
from backend.tests.test_fivepoint_engine import fixture


class AgentStatusTests(unittest.TestCase):
    """角色状态仅包含有限枚举，不能由公共接口读取私有报告。"""

    def test_auto_round_normalizes_model_reports_without_extra_calls(self):
        """验证可确定的格式差异能通过同一轮规划和任务采用流程。"""
        state = fixture()
        state['frozen']['control_mode'] = 'auto'
        state['frozen_hash'] = engine.digest(state['frozen'])
        for unit in state['units']:
            if unit['unit_type'] == 'recon':
                engine.spend(state, unit, 'energy', 3)

        class FormattingModel:
            """模拟各角色使用不同但含义明确的 JSON 写法。"""
            def __init__(self, configuration):
                pass

            def complete(self, messages, tools, remaining_tokens):
                payload = json.loads(messages[1]['content'])
                role = payload['role']
                if role == 'recon':
                    demand = payload['eligible_requests'][0]
                    task = planning_fixtures.task('idle', demand['unit_id'], duration_steps='1')
                    report = dict(tasks=task, supply_requests=demand)
                    return {'content': '```json\n' + json.dumps(report) + '\n```'}, {'total_tokens': 1}
                if role == 'support':
                    demand = payload['supply_requests']['recon'][0]
                    report = dict(tasks=[], request_responses=dict(demand, status='deferred'))
                elif role == 'commander':
                    report = ['idle']
                else:
                    report = dict(tasks=[])
                return {'content': json.dumps(report)}, {'total_tokens': 1}

        result = run_round(state, {side: AgentConfiguration() for side in ('red', 'blue')}, FormattingModel)
        self.assertEqual(result['phase'], 'paused')
        for side in ('red', 'blue'):
            self.assertEqual(result['planning_feedback'][side]['calls'], 4)
            self.assertEqual(result['planning_feedback'][side]['repairs'], 0)
            dispatch = result['last_dispatch'][side]
            self.assertEqual(dispatch['proposal_refs'], [dict(index=0, from_group='recon', task_id='idle')])
            self.assertIsNone(dispatch['request_responses'][0]['task_id'])
            self.assertEqual(dispatch['accepted'][0]['duration_steps'], 1)

    def test_unknown_task_reference_keeps_only_safe_failure_detail(self):
        """未知任务编号不得被采用，诊断只记录字段位置。"""
        state = fixture()
        state['frozen']['control_mode'] = 'auto'
        state['frozen_hash'] = engine.digest(state['frozen'])
        corrections = []

        class InvalidReferenceModel:
            """模拟总指挥两次均引用不存在的编号。"""
            def __init__(self, configuration):
                pass

            def complete(self, messages, tools, remaining_tokens):
                payload = json.loads(messages[1]['content'])
                if payload['role'] == 'commander' and payload['view']['units'][0]['side'] == 'red':
                    corrections.append(payload['format_error'])
                    return {'content': '{"tasks":["private-unrecognized-id"]}'}, {'total_tokens': 1}
                return {'content': '{"tasks":[]}'}, {'total_tokens': 1}

        result = run_round(state, {side: AgentConfiguration() for side in ('red', 'blue')}, InvalidReferenceModel)
        self.assertEqual(result['phase'], 'technical_pause')
        self.assertEqual(result['pending_tasks'], {})
        self.assertEqual(len(corrections), 2)
        self.assertIn('tasks.0', corrections[1])
        error = projection({'fivepoint': result}, 'host')['agent_errors']['red']['commander']
        self.assertEqual(error['code'], 'MODEL_OUTPUT_INVALID')
        self.assertIn('tasks.0', error['message'])
        self.assertNotIn('private-unrecognized-id', json.dumps(result))

    def test_ground_report_moves_misplaced_duration_to_second_task(self):
        """复现坦克报告第二项的持续步数错层，并核对冲突和越界时仍会拒绝。"""
        first = planning_fixtures.task('first')
        second = dict(task_id='second', unit_id='red-1', order=dict(action='wait', duration_steps='2'))

        def decode(second_task):
            body = json.dumps(dict(tasks=[first, second_task], supply_requests=[]))
            return decode_tasks(body, requests=[], eligible=[], normalize=True)

        expected = [first, planning_fixtures.task('second', 'red-1', duration_steps=2)]
        self.assertEqual(decode(second), expected)
        self.assertEqual(decode(dict(second, duration_steps=2)), expected)
        with self.assertRaisesRegex(ValueError, r'tasks\.1\.duration_steps.*冲突'):
            decode(dict(second, duration_steps=3))
        for invalid in (True, 0, 721, '两步'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, r'tasks\.1\.duration_steps'):
                decode(dict(second, order=dict(action='wait', duration_steps=invalid)))

    def test_normalization_rejects_ambiguous_or_incomplete_reports(self):
        """重复键、含歧义的裸编号和缺失的实际请求均不能通过。"""
        repeated = dict(recon=[dict(task_id='idle')], ground=[dict(task_id='idle')])
        with self.assertRaisesRegex(ValueError, '无法唯一匹配'):
            decode_report('{"tasks":["idle"]}', CommanderReport, normalize=True, reports=repeated)
        with self.assertRaisesRegex(ValueError, '存在重复字段'):
            decode_tasks('```json\n{"tasks":[],"tasks":[]}\n```', normalize=True)
        with self.assertRaisesRegex(ValueError, 'supply_requests'):
            decode_tasks('{"tasks":[]}', normalize=True, requests=[],
                         eligible=[dict(unit_id='test', category='energy')])

    def test_reply_must_match_request_and_reference_must_be_unambiguous(self):
        """拒绝虚构的任务引用、未处理的请求及错误的服务关联。"""
        demand = dict(unit_id='client', category='energy')
        requests = dict(recon=[demand], ground=[])
        order = dict(task_id='serve', unit_id='provider', order=dict(action='service', target_id='client', category='energy'))
        reply = dict(demand, status='proposed', task_id='serve')
        check_request_responses(dict(tasks=[order], request_responses=[reply]), requests, {'provider'})
        for entries in ([], [reply, reply], [dict(reply, task_id='other')], [dict(reply, category='hp')]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                check_request_responses(dict(tasks=[order], request_responses=entries), requests, {'provider'})
        ref = dict(from_group='support', task_id='serve')
        for candidates in ([], [order, order]):
            with self.assertRaises(ValueError):
                expand_commander_tasks([ref], dict(support=candidates))

    def test_auto_supply_report_and_adopted_tasks_are_private(self):
        """请求经过本方保障与指挥，回执以裁判接受的任务为准，两方不能互读。"""
        state = fixture()
        state['frozen']['control_mode'] = 'auto'
        state['frozen_hash'] = engine.digest(state['frozen'])
        for unit in state['units']:
            if unit['unit_type'] == 'recon':
                engine.spend(state, unit, 'energy', 3)
            if unit['unit_type'] == 'ground':
                unit['ammo'] -= 1
        received = []
        inputs = {}

        class ReportingModel:
            """返回等待任务，侦察角色可上报能源缺口。"""
            def __init__(self, configuration):
                pass

            def complete(self, messages, tools, remaining_tokens=None):
                payload = json.loads(messages[1]['content'])
                result = {'tasks': []}
                inputs[payload['role']] = payload
                if 'eligible_requests' in payload:
                    result['supply_requests'] = payload['eligible_requests']
                if payload['role'] == 'recon':
                    result['tasks'] = [planning_fixtures.task('idle', payload['eligible_requests'][0]['unit_id'])]
                if payload['role'] == 'support':
                    result['request_responses'] = [dict(entry, status='deferred', task_id=None)
                                                   for entries in payload['supply_requests'].values() for entry in entries]
                if 'supply_requests' in payload:
                    received.append(payload['supply_requests']['recon'][0]['unit_id'])
                if payload.get('reports') is not None:
                    result['tasks'] = [dict(from_group='recon', task_id='idle')]
                return {'content': json.dumps(result)}, {'total_tokens': 1}

        result = run_round(state, {side: AgentConfiguration() for side in ('red', 'blue')}, ReportingModel)
        self.assertEqual(result['phase'], 'paused')
        common = {'role', 'view', 'policy', 'format_error', 'feedback', 'round_number', 'remaining_seconds'}
        self.assertEqual(set(inputs), {'commander', 'support', 'recon', 'ground'})
        for role in ('recon', 'ground'):
            self.assertEqual(set(inputs[role]), common | {'eligible_requests'})
        self.assertEqual(set(inputs['support']), common | {'supply_requests'})
        self.assertEqual(set(inputs['commander']), common | {'supply_requests', 'reports', 'request_responses'})
        self.assertEqual(set(inputs['commander']['reports']), {'recon', 'ground', 'support'})
        self.assertNotIn('route_remainder', inputs['recon']['view']['units'][0])
        for side in ('red', 'blue'):
            view = projection({'fivepoint':result}, side)
            record = json.loads(view['dispatch_json'])
            requester = record['supply_requests']['recon'][0]['unit_id']
            self.assertEqual(record['request_responses'][0]['status'], 'deferred')
            self.assertEqual(record['proposal_refs'], [dict(index=0, from_group='recon', task_id='idle')])
            self.assertEqual(record['commander'][0], record['reports']['recon'][0])
            self.assertTrue(requester.startswith(side))
            self.assertEqual(received.count(requester), 2)
            self.assertEqual(set(record['reports']), {'recon','ground','support'})
            self.assertTrue(any(entry['category'] == 'ammo' for entry in record['supply_requests']['ground']))
            self.assertTrue(all(entry['category'] != 'ammo' for entry in record['supply_requests']['recon']))
            self.assertEqual(record['accepted'][0]['task_id'], view['own_tasks'][0]['task_id'])
        self.assertNotIn('dispatch_json', projection({'fivepoint':result}, 'host'))

    def test_commander_length_and_ground_timeout_survive_projection(self):
        """同轮两个故障分别保留原因，截断标记只展示给可见席位。"""
        for has_text in (False, True):
            class FailedReply:
                """按请求内容模拟故障，重复截断用于覆盖修复耗尽路径。"""
                def __init__(self, configuration):
                    """接受测试配置。"""

                def complete(self, messages, tools, remaining_tokens):
                    """返回固定空报告或脱敏异常。"""
                    payload = json.loads(messages[1]['content'])
                    side = payload['view']['units'][0]['side']
                    if side == 'red' and payload['reports'] is not None:
                        error = ServiceError(422, 'MODEL_OUTPUT_TRUNCATED', 'private-provider-secret')
                        error.has_output_text = has_text
                        error.usage = dict(total_tokens=10)
                        raise error
                    if side == 'blue' and '游戏的ground。' in messages[0]['content']:
                        raise ServiceError(503, 'MODEL_TIMEOUT', 'private-provider-secret')
                    return dict(content='{"tasks":[]}'), dict(total_tokens=1)

            state = run_round(fixture(), {side: AgentConfiguration() for side in ('red', 'blue')}, FailedReply)
            self.assertEqual(state['phase'], 'technical_pause')
            errors = projection({'fivepoint': state}, 'host')['agent_errors']
            self.assertEqual(errors['blue']['ground']['code'], 'MODEL_TIMEOUT')
            self.assertEqual(errors['red']['commander']['code'], 'MODEL_OUTPUT_TRUNCATED')
            self.assertIn('返回了正文' if has_text else '没有正文', errors['red']['commander']['message'])
            self.assertNotIn('private-provider-secret', str(state))
            self.assertNotIn('red', projection({'fivepoint': state}, 'blue')['agent_errors'])

    def test_truncation_reports_every_failed_role_without_response_text(self):
        """双边异常持久化固定错误码，主持人与本方看到安全原因。"""
        class TruncatedModel:
            """模拟服务端截断，不调用外部接口。"""
            def __init__(self, configuration):
                """接受共同规划的模型配置。"""

            def complete(self, *arguments):
                """异常正文故意含秘密，验证它不会进入快照。"""
                raise ServiceError(422, 'MODEL_OUTPUT_TRUNCATED', 'private-provider-secret')

        result = run_round(fixture(), {side: AgentConfiguration() for side in ('red', 'blue')}, TruncatedModel)
        self.assertEqual(result['phase'], 'technical_pause')
        self.assertNotIn('private-provider-secret', str(result))
        for side in ('red', 'blue'):
            self.assertEqual(result['planning_errors'][side],
                             {role: 'MODEL_OUTPUT_TRUNCATED' for role in ('recon', 'ground', 'support')})
        result['planning_run'] = dict(step=0, recovery_round=0)
        for viewer in ('red', 'blue', 'host'):
            visible = projection({'fivepoint': result}, viewer)['agent_errors']
            self.assertEqual(set(visible), {'red', 'blue'} if viewer == 'host' else {viewer})
            self.assertIn('被截断', next(iter(visible.values()))['support']['message'])
        result['phase'] = 'planning'
        result['recovery_round'] = 1
        self.assertEqual(projection({'fivepoint': result}, 'red')['agent_errors'], {'red': {}})

    def test_each_role_reports_real_start_and_finish_before_commander(self):
        """总指挥必须等本方三个兵种返回后才进入运行状态。"""
        model, _ = planning_fixtures.PlanningCompletionTests().model_factory()
        events, lock = [], Lock()

        def record(side, role, status):
            """记录安全状态与其发生顺序，不存储模型正文。"""
            with lock:
                events.append((side, role, status))

        result = run_round(fixture(), {side: AgentConfiguration() for side in ('red', 'blue')},
                           model, on_status=record)
        self.assertEqual(result['phase'], 'paused')
        self.assertEqual(len(events), 16)
        for side in ('red', 'blue'):
            for role in ('commander', 'recon', 'ground', 'support'):
                self.assertLess(events.index((side, role, 'running')), events.index((side, role, 'succeeded')))
            commander = events.index((side, 'commander', 'running'))
            self.assertTrue(all(events.index((side, role, 'succeeded')) < commander
                                for role in ('recon', 'ground', 'support')))

    def test_failed_provider_reports_status_without_private_exception(self):
        """接口异常只生成失败枚举，不公开服务正文。"""
        class FailedModel:
            """故意返回私有异常的隔离模型替身。"""
            def __init__(self, configuration):
                """接受模型接口约定，不读取任何凭据。"""

            def complete(self, *arguments):
                """禁止真实网络调用，抛出测试专用错误。"""
                raise ValueError('private-provider-secret')

        events = []
        result = run_round(fixture(), {side: AgentConfiguration() for side in ('red', 'blue')},
                           FailedModel, on_status=lambda *event: events.append(event))
        self.assertEqual(result['phase'], 'technical_pause')
        self.assertTrue(any(event[2] == 'failed' for event in events))
        self.assertNotIn('private-provider-secret', str(events))

    def test_live_status_is_bound_to_game_branch_and_run(self):
        """相同运行标识也不能跨对局、分支或共同边界回填。"""
        coordinator = FivepointCoordinator(None)
        coordinator._progress['run-current'] = dict(game_id='game-current', branch_id='branch-current', step=12,
            agents={'red': {'recon':'running'}, 'blue': {'commander':'queued'}})
        original = dict(role='host', context=dict(branch_id='branch-current'), fivepoint=dict(
            planning_active=True, planning_run_id='run-current', step=12))
        view = coordinator.decorate_view('game-current', deepcopy(original))
        self.assertTrue(view['fivepoint']['agent_status_live'])
        self.assertEqual(view['fivepoint']['agent_statuses']['red']['recon'], 'running')
        for role in ('red', 'blue'):
            own_view = deepcopy(original)
            own_view['role'] = role
            self.assertEqual(set(coordinator.decorate_view('game-current', own_view)['fivepoint']['agent_statuses']), {role})
        for game_id, branch_id, run_id, step in [
                ('other-game', 'branch-current', 'run-current', 12),
                ('game-current', 'old-branch', 'run-current', 12),
                ('game-current', 'branch-current', 'old-run', 12),
                ('game-current', 'branch-current', 'run-current', 24)]:
            view = deepcopy(original)
            view['context']['branch_id'] = branch_id
            view['fivepoint'].update(planning_run_id=run_id, step=step)
            self.assertEqual(coordinator.decorate_view(game_id, view)['fivepoint']['agent_statuses'], {})
        coordinator._progress.clear()
        coordinator.report_status('run-current', 'red', 'recon', 'succeeded')
        self.assertEqual(coordinator._progress, {})

    def test_public_projection_only_contains_status_enumerations(self):
        """普通席位只读取本方，主持人读取双方；状态不含私有报告。"""
        state = fixture()
        state['planning_run'] = dict(run_id='round', step=0, recovery_round=0, active=False,
            agents={side: dict(commander='succeeded', recon='running', ground='failed', support='queued',
                               private_report='private-report') for side in ('red', 'blue')})
        for role in ('red', 'blue', 'host'):
            view = projection({'fivepoint':state}, role)
            self.assertEqual(set(view['agent_statuses']), {'red', 'blue'} if role == 'host' else {role})
            self.assertTrue(all(len(statuses) == 4 for statuses in view['agent_statuses'].values()))
            self.assertNotIn('private-report', str(view['agent_statuses']))
        state['step'] = 12
        self.assertEqual(projection({'fivepoint':state}, 'host')['agent_statuses'], {'red':{}, 'blue':{}})


if __name__ == '__main__':
    unittest.main()
