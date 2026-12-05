"""把五点共同规划接入现有事务和快照；网络调用不持有数据库锁。"""

from copy import deepcopy
from datetime import datetime, timedelta
from threading import Lock
from uuid import uuid4
from psycopg.types.json import Jsonb

from backend.agent_model import MessageModel
from backend.demo_domain import host_only, require
from backend import fivepoint_engine as engine, fivepoint_service
from backend.fivepoint_planning import run_round, task_message_model
from backend.fivepoint_playback import can_prepare_round
from backend.fivepoint_round_worker import enqueue
from backend.runtime import utcnow, sha256
from backend.service import insert, HASH_VERSION


class FivepointCoordinator:
    """共同轮由数据库头及随机运行标识锁定；分支变化使晚到结果失效。"""

    def __init__(self, sandbox, model_factory=task_message_model):
        """复用已有连接与快照写入，测试可注入模型替身。"""
        self.sandbox = sandbox
        self.model_factory = model_factory
        self._progress_lock = Lock()
        self._progress = {}

    def decorate_view(self, game_id, view):
        """补充同一对局、分支及运行的公共角色状态，不暴露模型报告或配置。"""
        core = view.get('fivepoint')
        if not core or not core.get('planning_active'):
            return view
        with self._progress_lock:
            progress = self._progress.get(core.get('planning_run_id'))
            if (progress and progress['game_id'] == str(game_id)
                    and progress['branch_id'] == view['context']['branch_id']
                    and progress['step'] == core['step']):
                role = view.get('role')
                sides = ('red', 'blue') if role == 'host' else (role,) if role in ('red', 'blue') else ()
                core['agent_statuses'] = {side: deepcopy(progress['agents'].get(side, {})) for side in sides}
                core['agent_status_live'] = True
            else:
                core['agent_statuses'] = {}
                core['agent_status_live'] = False
        return view

    def report_status(self, run_id, side, role, status):
        """接收活动轮次的有限状态；轮次关闭后忽略迟到线程。"""
        if side not in ('red', 'blue') or role not in ('commander', 'recon', 'ground', 'support'):
            return
        if status not in ('running', 'succeeded', 'failed'):
            return
        with self._progress_lock:
            progress = self._progress.get(run_id)
            if progress:
                progress['agents'][side][role] = status

    def persist(self, connection, game, state):
        """在调用方事务内替换完整快照及自动存档，不覆盖旧帧。"""
        fivepoint_service.synchronize(state)
        snapshot_id, command_id = uuid4(), uuid4()
        host = connection.execute("SELECT id FROM game_members WHERE game_id=%s AND role='host'", (game['id'],)).fetchone()
        summary = dict(run_id=state['fivepoint'].get('planning_run', {}).get('run_id'), phase=state['fivepoint']['phase'])
        insert(connection, 'game_commands', dict(id=command_id, game_id=game['id'], origin_branch_id=game['active_branch_id'],
            actor_member_id=host['id'], request_key=uuid4(), request_hash=sha256(summary), hash_format_version=HASH_VERSION,
            command_type='fivepoint_planning', expected_control_revision=game['control_revision'], base_snapshot_id=game['head_snapshot_id'],
            request_payload=summary, source_kind='scheduler', execution_epoch=game['execution_epoch'], status='accepted'))
        self.sandbox._snapshot(connection, game['id'], game['active_branch_id'], snapshot_id, state,
                               game['snapshot_revision'] + 1, game['world_revision'] + 1, command_id)
        result = dict(branch_id=str(game['active_branch_id']), snapshot_id=str(snapshot_id), simulation_step=state['fivepoint']['step'])
        connection.execute("""UPDATE game_commands SET status='succeeded',result_branch_id=%s,result_snapshot_id=%s,
            result_payload=%s,completed_at=clock_timestamp(),updated_at=clock_timestamp() WHERE id=%s""",
                           (game['active_branch_id'], snapshot_id, Jsonb(result), command_id))
        connection.execute('UPDATE games SET head_snapshot_id=%s,control_revision=control_revision+1,updated_at=clock_timestamp() WHERE id=%s',
                           (snapshot_id, game['id']))
        connection.execute("""INSERT INTO game_saves(id,game_id,branch_id,snapshot_id,save_kind,source_command_id)
            VALUES (%s,%s,%s,%s,'auto',%s) ON CONFLICT (game_id,branch_id) WHERE save_kind='auto'
            DO UPDATE SET snapshot_id=EXCLUDED.snapshot_id,source_command_id=EXCLUDED.source_command_id,updated_at=clock_timestamp()""",
                           (uuid4(), game['id'], game['active_branch_id'], snapshot_id, command_id))
        insert(connection, 'game_events', dict(id=uuid4(), game_id=game['id'], branch_id=game['active_branch_id'], snapshot_id=snapshot_id,
            snapshot_revision=game['snapshot_revision'] + 1, command_id=command_id, event_index=0, fact_key=str(command_id),
            event_type='fivepoint_planning', simulation_step=state['fivepoint']['step'], visibility='public',
            payload=dict(title='共同规划状态更新', detail=summary['phase'], side='host', visibility='public')))

    def request(self, game_id, bearer, request):
        """主持人明确触发同一轮，冻结输入之前核对模式、配置与播放背压。"""
        with self.sandbox.settings.connect() as connection:
            principal = self.sandbox._principal(connection, bearer, game_id)
            host_only(principal['role'])
            game = self.sandbox._game(connection, game_id, lock=True)
            self.sandbox._check_context(game, principal, request.context.model_dump(mode='json'))
            state = deepcopy(game['state_payload'])
            require(fivepoint_service.enabled(state), 'FIVEPOINT_REQUIRED', '须先启用五点规则')
            core = state['fivepoint']
            require(core['phase'] == 'planning' and not core['pending_plans'], 'PLAN_BOUNDARY_INVALID', '须处于未处理的共同规划边界')
            require(not core.get('planning_run', {}).get('active'), 'PLANNING_BUSY', '本轮已经开始计算')
            previous = core.get('planning_run', {})
            require(previous.get('step') != core['step'] or previous.get('recovery_round') != core['recovery_round'],
                    'PLAN_ALREADY_COMPUTED', '本轮已经计算，不提供额外规划机会')
            require(can_prepare_round(core['step'], request.played_second, core.get('playback_origin_step', 0),
                                      automatic=core['frozen'].get('control_mode') == 'auto'),
                    'PLAYBACK_BACKPRESSURE', '等待观看端消费已确认结果')
            from backend.agent_service import AgentCoordinator
            configuration_reader = AgentCoordinator(self.sandbox)
            configurations = {side: configuration_reader.frozen_configuration(state, side)
                              for side in ('red', 'blue')}
            unavailable = [side for side, configuration in configurations.items() if not MessageModel.available(configuration)]
            if unavailable:
                sides = '、'.join('红方' if side == 'red' else '蓝方' for side in unavailable)
                configuration_message = sides + 'AI服务未就绪，请切换至对应席位核对冻结配置并补充API密钥；本次未启动规划，也未消耗本轮规划机会'
                require(False, 'MODEL_NOT_CONFIGURED', configuration_message, 409)
            run_id = str(uuid4())
            core['planning_errors'] = {}
            core['planning_run'] = dict(run_id=run_id, active=True, branch_id=str(game['active_branch_id']),
                                        step=core['step'], recovery_round=core['recovery_round'],
                                        execution_epoch=str(game['execution_epoch']), deadline=(utcnow() + timedelta(seconds=120)).isoformat(),
                                        agents={side: {role: 'queued' for role in ('commander', 'recon', 'ground', 'support')}
                                                for side in ('red', 'blue')})
            self.persist(connection, game, state)
            return dict(run_id=run_id, status='planning')

    def execute(self, game_id, run_id):
        """双边计算后复核运行标识、分支和执行代次，再共同提交或技术暂停。"""
        with self.sandbox.settings.connect() as connection:
            game = self.sandbox._game(connection, game_id)
            basis = deepcopy(game['state_payload']['fivepoint'])
        run = basis.get('planning_run', {})
        if run.get('run_id') != run_id or not run.get('active'):
            return
        remaining = max(0, (datetime.fromisoformat(run['deadline']) - utcnow()).total_seconds())
        from backend.agent_service import AgentCoordinator
        configuration_reader = AgentCoordinator(self.sandbox)
        configurations = {side: configuration_reader.frozen_configuration(game['state_payload'], side)
                          for side in ('red', 'blue')}
        with self._progress_lock:
            self._progress[run_id] = dict(game_id=str(game_id), branch_id=run['branch_id'], step=run['step'],
                agents={side: {role: 'queued' for role in ('commander', 'recon', 'ground', 'support')}
                        for side in ('red', 'blue')})
        try:
            result = (run_round(basis, configurations, self.model_factory, min(120, remaining),
                                on_status=lambda side, role, status: self.report_status(run_id, side, role, status))
                      if remaining > 0 else engine.fail_planning(basis, 'red', 'PLANNING_TIMEOUT'))
        finally:
            with self._progress_lock:
                agents = self._progress.pop(run_id)['agents']
                agents = {side: {role: ('interrupted' if status == 'running' else 'cancelled' if status == 'queued' else status)
                                 for role, status in roles.items()} for side, roles in agents.items()}
        with self.sandbox.settings.connect() as connection:
            game = self.sandbox._game(connection, game_id, lock=True)
            state = deepcopy(game['state_payload'])
            current = state.get('fivepoint', {})
            if (current.get('planning_run') != run or current.get('phase') != 'planning'
                    or current.get('pending_plans') or current.get('surrender')
                    or str(game['active_branch_id']) != run['branch_id'] or str(game['execution_epoch']) != run['execution_epoch']):
                return
            if result['phase'] == 'paused' and current['frozen'].get('control_mode', 'manual') == 'manual':
                current['planning_candidates'] = {
                    side: [{key: value for key, value in task.items() if key not in ('status', 'active_steps', 'completed_step', 'reason')}
                           for task in tasks] for side, tasks in result['tasks'].items()}
                current['planning_feedback'] = result['planning_feedback']
                current['planning_source'] = 'model'
                current['planning_errors'] = {}
                result = current
            result['planning_run'] = dict(run, active=False, agents=agents)
            state['fivepoint'] = result
            self.persist(connection, game, state)

    def advance_round(self, game_id, bearer, request):
        """只登记轮次执行任务，由独立进程推进并保存。"""
        return enqueue(self.sandbox, game_id, bearer, request)

    def recover_expired(self):
        """进程重启或工作线程中断后将过期轮置技术暂停，不重复调用或静默采用。"""
        with self.sandbox.settings.connect() as connection:
            rows = connection.execute("""SELECT games.id FROM games JOIN game_snapshots snapshots ON games.head_snapshot_id=snapshots.id
                WHERE snapshots.state_payload->'fivepoint'->'planning_run'->>'active'='true'
                AND (snapshots.state_payload->'fivepoint'->'planning_run'->>'deadline')::timestamptz < clock_timestamp()""").fetchall()
        for row in rows:
            with self.sandbox.settings.connect() as connection:
                game = self.sandbox._game(connection, row['id'], lock=True)
                state = deepcopy(game['state_payload'])
                core = state['fivepoint']
                run = core.get('planning_run', {})
                if core['phase'] == 'planning' and run.get('active') and datetime.fromisoformat(run['deadline']) < utcnow():
                    state['fivepoint'] = engine.fail_planning(core, 'red', 'PLANNING_INTERRUPTED')
                    state['fivepoint']['planning_run']['active'] = False
                    state['fivepoint']['planning_run']['agents'] = {
                        side: {role: 'interrupted' for role in ('commander', 'recon', 'ground', 'support')}
                        for side in ('red', 'blue')}
                    self.persist(connection, game, state)
