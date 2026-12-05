"""从持久化任务领取五点轮次，离开写事务计算后一次提交完整结果。"""

from copy import deepcopy
import logging
from threading import Event, Thread
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from backend import fivepoint_service, fivepoint_task_inbox
from backend.demo_domain import host_only, require
from backend.fivepoint_clock import next_step, step_span
from backend.fivepoint_playback import can_prepare_round
from backend.runtime import ServiceError, sha256, utcnow
from backend.service import HASH_VERSION, SandboxService, insert


JOB_PREFIX = 'fivepoint-round:'
LOGGER = logging.getLogger(__name__)


def subject(game):
    """绑定任务到不可变输入快照；切换分支或更换对局头会产生新任务身份。"""
    return f"{JOB_PREFIX}{game['id']}:{game['head_snapshot_id']}"


def current_job(connection, game):
    """只读当前输入对应的活动任务或最后一次失败。"""
    return connection.execute("""SELECT id,status,error_payload FROM background_jobs
        WHERE job_type='execute_command' AND subject_key=%s
        ORDER BY (status IN ('queued','running')) DESC,created_at DESC,id DESC LIMIT 1""",
        (subject(game),)).fetchone()


def command_values(game, member_id, command_id, base_snapshot_id, expected_revision):
    """为每个规则步构造可独立追溯的原有命令记录。"""
    return dict(id=command_id, game_id=game['id'], origin_branch_id=game['active_branch_id'],
                actor_member_id=member_id, request_key=command_id, request_hash=sha256(dict(command_id=str(command_id))),
                hash_format_version=HASH_VERSION, command_type='advance_step', expected_control_revision=expected_revision,
                base_snapshot_id=base_snapshot_id, request_payload={}, source_kind='scheduler',
                execution_epoch=game['execution_epoch'], status='accepted')


def enqueue(sandbox, game_id, bearer, request):
    """保存轮次任务及首步命令；该接口不运行规则引擎。"""
    with sandbox.settings.connect() as connection:
        principal = sandbox._principal(connection, bearer, game_id)
        game = sandbox._game(connection, game_id, lock=True)
        sandbox._check_context(game, principal, request.context.model_dump(mode='json'))
        if principal['role'] != 'host':
            state = game['state_payload']
            require(principal['role'] in ('red', 'blue') and fivepoint_task_inbox.enabled(state.get('fivepoint', {})),
                    'ROLE_FORBIDDEN', '此席位只能同步运行中的任务对局', 403)
            require(state['fivepoint']['phase'] == 'running', 'POINT_PAUSED', '等待主持人开始对局')
            last = current_job(connection, game)
            require(not last or last['status'] != 'failed', 'POINT_RETRY', '等待主持人重试本段')
            principal = sandbox._principal(connection, state['lifecycle']['controller_session_id'], game_id, scheduler=True)
        host_only(principal['role'])
        return enqueue_locked(connection, game, principal, request.played_second)


def schedule_minute(sandbox, connection, basis, principal):
    """没有主持人轮询时仍填充允许的缓存；失败留给显式重试。"""
    game = sandbox._game(connection, str(basis['id']), lock=True)
    state = game['state_payload']
    core = state.get('fivepoint', {})
    if (not fivepoint_task_inbox.enabled(core) or core['phase'] != 'running'
            or state['lifecycle'].get('controller_session_id') != str(principal['session_id'])
            or current_job(connection, game)):
        return False
    row = connection.execute("""SELECT MAX((payload->>'played_second')::integer) AS played FROM background_jobs
        WHERE game_id=%s AND branch_id=%s AND subject_key LIKE %s""",
        (game['id'], game['active_branch_id'], JOB_PREFIX + '%')).fetchone()
    origin = core.get('playback_origin_step', 0)
    played = max(origin * 5, row['played'] or 0)
    if not can_prepare_round(core['step'], played, origin):
        return False
    enqueue_locked(connection, game, principal, played)
    return True


def enqueue_locked(connection, game, principal, played_second):
    """持有对局锁时一次冻结段输入及观看位置。"""
    state = game['state_payload']
    require(fivepoint_service.enabled(state), 'FIVEPOINT_REQUIRED', '须先启用五点规则')
    core = state['fivepoint']
    require(core['phase'] in ('paused', 'running') and core['result'] is None,
            'PLAN_BOUNDARY_INVALID', '须先共同采用当前轮方案')
    require(can_prepare_round(core['step'], played_second, core.get('playback_origin_step', 0),
                              automatic=core['frozen'].get('control_mode') == 'auto'),
            'PLAYBACK_BACKPRESSURE', '下一轮已在缓存中，请先播放当前轮')
    if fivepoint_task_inbox.enabled(core):
        require(core['phase'] == 'running', 'POINT_PAUSED', '主持人尚未开始或已暂停对局')
    active = current_job(connection, game)
    if active and active['status'] in ('queued', 'running'):
        return dict(job_id=str(active['id']), status=active['status'])
    job_id, command_id = uuid4(), uuid4()
    insert(connection, 'game_commands', command_values(
        game, principal['member_id'], command_id, game['head_snapshot_id'], game['control_revision']))
    inputs = fivepoint_task_inbox.latest(connection, game, through_second=core['step'] * 5) if fivepoint_task_inbox.enabled(core) else []
    insert(connection, 'background_jobs', dict(
        id=job_id, job_type='execute_command', subject_key=subject(game), game_id=game['id'],
        branch_id=game['active_branch_id'], command_id=command_id, execution_epoch=game['execution_epoch'],
        status='queued', payload=dict(session_id=str(principal['session_id']), member_id=str(principal['member_id']),
            played_second=played_second, unit_inputs=inputs, start_step=core['step'], head_snapshot_id=str(game['head_snapshot_id']), control_revision=game['control_revision']),
        attempt_count=0, claim_generation=0, available_at=utcnow()))
    return dict(job_id=str(job_id), status='queued')


class FivepointRoundWorker:
    """单个执行者串行消费任务，租约代次隔离重启前的执行者。"""

    def __init__(self, sandbox):
        """复用连接配置及正式快照校验。"""
        self.sandbox = sandbox
        self.owner = str(uuid4())

    def claim(self):
        """领取一份待执行或租约过期的轮次任务。"""
        with self.sandbox.settings.connect() as connection:
            return connection.execute("""WITH candidate AS (
                SELECT id FROM background_jobs
                WHERE job_type='execute_command' AND subject_key LIKE %s AND
                ((status='queued' AND available_at<=clock_timestamp()) OR
                 (status='running' AND lease_until<=clock_timestamp()))
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE background_jobs AS jobs SET status='running',lease_owner=%s,result_payload=NULL,
                    lease_until=clock_timestamp()+interval '60 seconds',
                    claim_generation=claim_generation+1,attempt_count=attempt_count+1,updated_at=clock_timestamp()
                FROM candidate WHERE jobs.id=candidate.id RETURNING jobs.*""", (JOB_PREFIX + '%', self.owner)).fetchone()

    def _renew(self, job, finished, cancelled):
        """计算期间独立续租，发现快照已切换时通知执行循环。"""
        while not finished.wait(10):
            try:
                with self.sandbox.settings.connect() as connection:
                    renewed = connection.execute("""UPDATE background_jobs AS jobs
                        SET lease_until=clock_timestamp()+interval '60 seconds',updated_at=clock_timestamp()
                        FROM games WHERE jobs.id=%s AND jobs.status='running' AND jobs.claim_generation=%s
                        AND jobs.lease_owner=%s AND jobs.lease_until>clock_timestamp()
                        AND games.id=jobs.game_id AND games.head_snapshot_id=%s
                        AND games.control_revision=%s AND games.execution_epoch=jobs.execution_epoch""",
                        (job['id'], job['claim_generation'], self.owner,
                         job['payload']['head_snapshot_id'], job['payload']['control_revision'])).rowcount
                if not renewed:
                    cancelled.set()
                    return
            except psycopg.Error as error:
                LOGGER.warning('轮次任务续租暂未完成：%s', type(error).__name__)

    def _check_input(self, game, job):
        """核对轮次输入；状态过期时旧计算不能进入持久化。"""
        basis = job['payload']
        require(game['active_branch_id'] == job['branch_id'] and game['execution_epoch'] == job['execution_epoch']
                and str(game['head_snapshot_id']) == basis['head_snapshot_id']
                and game['control_revision'] == basis['control_revision'],
                'STATE_CONFLICT', '对局已暂停、读档或变更，本轮结果已失效')

    def _compute(self, game, job, cancelled, stopping, report=None):
        """复用现有单步规则，每次从上一步结果接续并准备历史快照。"""
        state = game['state_payload']
        state = dict(state, fivepoint=fivepoint_service.with_current_speeds(state['fivepoint']))
        if report:
            report('map')
        _, geometry = fivepoint_service.published_map(state)
        stable = False
        travel = None
        if fivepoint_task_inbox.enabled(state['fivepoint']):
            state = deepcopy(state)
            fivepoint_task_inbox.apply_inputs(state['fivepoint'], deepcopy(job['payload'].get('unit_inputs', [])))
        initial_step = state['fivepoint']['step']
        end_step = min(720, (initial_step // 12 + 1) * 12)
        records = []
        base_snapshot = game['head_snapshot_id']
        for offset in range((end_step - initial_step) // step_span(state['fivepoint'])):
            require(not cancelled.is_set() and not stopping.is_set(),
                    'STATE_CONFLICT', '轮次执行已中断')
            if report:
                report('step', next_step(state['fivepoint']) * 5)
            # 普通推进会返回独立的规则状态；仅复制回写的外壳，历史快照继续持有旧值。
            # 待命快进会原地记账；带旧交互账本的快照校验也会写入外壳，须完整隔离。
            if not stable and 'unit_interactions' not in state and 'manual_battle' not in state:
                state = dict(state, lifecycle=dict(state['lifecycle']), units=[dict(unit) for unit in state['units']])
            else:
                state = deepcopy(state)
            command_id = job['command_id'] if not records else uuid4()
            if stable:
                event = fivepoint_service.advance_idle_frame(state, str(command_id))
            else:
                event = fivepoint_service.travel_sample(state, str(command_id), geometry, travel) if travel else None
            if event is None:
                before = state['fivepoint']
                idle = fivepoint_service.idle_orders(before)
                event = fivepoint_service.apply(state, 'host', 'advance_step', {}, str(command_id), geometry=geometry)
                after = state['fivepoint']
                stable = (idle and fivepoint_service.idle_orders(after) and before['points'] == after['points']
                          and all(point['candidate'] is None for point in after['points']))
                travel = (fivepoint_service.uninterrupted_travel(after, (end_step - after['step']) * 5)
                          if not stable and after['step'] < end_step else None)
            snapshot = self.sandbox._snapshot_values(game['id'], game['active_branch_id'], uuid4(), state,
                game['snapshot_revision'] + offset + 1, game['world_revision'] + offset + 1, command_id,
                'final' if state['lifecycle']['phase'] == 'finished' else 'command')
            records.append((base_snapshot, snapshot, event))
            base_snapshot = snapshot['id']
            if state['fivepoint']['result'] is not None:
                break
        if report:
            report('verify')
        fivepoint_service.published_map(state)
        return records

    def _commit(self, job, records, stopping, compute_seconds):
        """在一次结果事务里保存每步记录并指向轮末，失败则全部回滚。"""
        with self.sandbox.settings.connect() as connection:
            game = self.sandbox._game(connection, str(job['game_id']), lock=True)
            self._check_input(game, job)
            self.sandbox._principal(connection, job['payload']['session_id'], str(job['game_id']), scheduler=True)
            active = connection.execute("""SELECT id FROM background_jobs WHERE id=%s AND status='running'
                AND lease_owner=%s AND claim_generation=%s AND lease_until>clock_timestamp() FOR UPDATE""",
                (job['id'], self.owner, job['claim_generation'])).fetchone()
            require(active and not stopping.is_set(), 'ROUND_LEASE_EXPIRED', '轮次执行权已失效')
            branch = game['active_branch_id']
            # 在同一事务中发送轮内写入，避免逐条等待网络往返。
            with connection.pipeline():
                for offset, (base_snapshot, snapshot, event) in enumerate(records):
                    command_id = snapshot['source_command_id']
                    if offset:
                        insert(connection, 'game_commands', command_values(game, job['payload']['member_id'],
                            command_id, base_snapshot, game['control_revision'] + offset))
                    insert(connection, 'game_snapshots', snapshot)
                    result = dict(branch_id=str(branch), snapshot_id=str(snapshot['id']),
                                  simulation_step=snapshot['simulation_step'], save_id=None, is_demo=True)
                    connection.execute("""UPDATE game_commands SET status='succeeded',result_branch_id=%s,
                        result_snapshot_id=%s,result_payload=%s,completed_at=clock_timestamp(),updated_at=clock_timestamp()
                        WHERE id=%s""", (branch, snapshot['id'], Jsonb(result), command_id))
                    insert(connection, 'game_events', dict(id=uuid4(), game_id=game['id'], branch_id=branch,
                        snapshot_id=snapshot['id'], snapshot_revision=snapshot['revision'], command_id=command_id,
                        event_index=0, fact_key=str(command_id), event_type='advance_step',
                        simulation_step=snapshot['simulation_step'], visibility=event['visibility'], payload=event))
            final = records[-1][1]
            connection.execute("""UPDATE games SET head_snapshot_id=%s,control_revision=control_revision+%s,
                updated_at=clock_timestamp() WHERE id=%s""", (final['id'], len(records), game['id']))
            connection.execute("""INSERT INTO game_saves(id,game_id,branch_id,snapshot_id,save_kind,source_command_id)
                VALUES (%s,%s,%s,%s,'auto',%s) ON CONFLICT (game_id,branch_id) WHERE save_kind='auto'
                DO UPDATE SET snapshot_id=EXCLUDED.snapshot_id,source_command_id=EXCLUDED.source_command_id,
                    updated_at=clock_timestamp()""", (uuid4(), game['id'], branch, final['id'], final['source_command_id']))
            if final['phase'] == 'finished':
                insert(connection, 'game_saves', dict(id=uuid4(), game_id=game['id'], branch_id=branch,
                    snapshot_id=final['id'], save_kind='final', source_command_id=final['source_command_id']))
                final_game = self.sandbox._game(connection, str(game['id']))
                for member in connection.execute("SELECT id AS member_id,role FROM game_members WHERE game_id=%s",
                                                 (game['id'],)).fetchall():
                    self.sandbox._archive(connection, final_game, member, None, True)
            connection.execute("""UPDATE background_jobs SET status='succeeded',lease_owner=NULL,lease_until=NULL,
                result_payload=%s,updated_at=clock_timestamp() WHERE id=%s""",
                (Jsonb(dict(completed_steps=len(records), snapshot_id=str(final['id']),
                            start_second=job['payload']['start_step'] * 5, end_second=final['simulation_step'] * 5,
                            compute_seconds=compute_seconds)), job['id']))

    def _fail(self, job, error):
        """只有仍持有该领取代次的执行者可登记失败，避免误覆盖成功结果。"""
        public = dict(code=error.code, message=str(error), http_status=error.status) if isinstance(error, ServiceError) else dict(
            code='ROUND_EXECUTION_FAILED', message='轮次计算或保存失败，请重试', http_status=500)
        with self.sandbox.settings.connect() as connection:
            changed = connection.execute("""UPDATE background_jobs SET status='failed',error_payload=%s,
                lease_owner=NULL,lease_until=NULL,updated_at=clock_timestamp() WHERE id=%s
                AND status='running' AND lease_owner=%s AND claim_generation=%s AND lease_until>clock_timestamp()""",
                (Jsonb(public), job['id'], self.owner, job['claim_generation'])).rowcount
            if changed:
                connection.execute("""UPDATE game_commands SET status='failed',error_payload=%s,
                    completed_at=clock_timestamp(),updated_at=clock_timestamp() WHERE id=%s""",
                    (Jsonb(public), job['command_id']))

    def run_once(self, stopping):
        """领取并处理一项任务，供独立进程运行及隔离数据库验收。"""
        job = self.claim()
        if not job:
            return False
        finished, cancelled = Event(), Event()
        heartbeat = Thread(target=self._renew, args=(job, finished, cancelled), daemon=True)
        heartbeat.start()
        try:
            with self.sandbox.settings.connect() as connection:
                game = self.sandbox._game(connection, str(job['game_id']))
                self._check_input(game, job)
                self.sandbox._principal(connection, job['payload']['session_id'], str(job['game_id']), scheduler=True)
                connection.commit()
                connection.autocommit = True

                basis = fivepoint_service.with_current_speeds(game['state_payload']['fivepoint'])
                settlement_seconds = step_span(basis) * 5

                def report(stage, step_end_second=0):
                    """独立提交当前执行阶段，旧执行者不能更新已换代的作业。"""
                    try:
                        connection.execute("""UPDATE background_jobs SET result_payload=%s
                            WHERE id=%s AND status='running' AND lease_owner=%s AND claim_generation=%s
                            AND lease_until>clock_timestamp()""",
                            (Jsonb(dict(calculation_stage=stage, step_end_second=step_end_second, step_seconds=settlement_seconds)),
                             job['id'], self.owner, job['claim_generation']))
                    except psycopg.Error as error:
                        LOGGER.debug('轮次进度未更新：%s', type(error).__name__)

                started = perf_counter()
                records = self._compute(game, job, cancelled, stopping, report)
                compute_seconds = perf_counter() - started
                if not stopping.is_set():
                    report('save')
            if not stopping.is_set():
                self._commit(job, records, stopping, compute_seconds)
        except Exception as error:
            if not stopping.is_set():
                LOGGER.warning('轮次执行未提交：%s', getattr(error, 'code', type(error).__name__))
                self._fail(job, error)
        finally:
            finished.set()
            heartbeat.join()
        return True


def run_worker(settings, stopping, notification=None):
    """在独立 Python 进程持续处理已登记任务。"""
    worker = FivepointRoundWorker(SandboxService(settings))
    while not stopping.is_set():
        if notification is not None:
            notification.clear()
        try:
            if worker.run_once(stopping):
                continue
        except psycopg.Error as error:
            LOGGER.warning('轮次任务连接暂不可用：%s', type(error).__name__)
        # 通知只负责唤醒，定时扫描仍能发现进程中断前登记的任务。
        (notification if notification is not None else stopping).wait(3)
