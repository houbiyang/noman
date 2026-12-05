"""只读检查五点开局依赖，为当前主持人和对局状态签发开局凭证。"""
from __future__ import annotations

import asyncio
from datetime import timedelta
import hmac
import time

from starlette.concurrency import run_in_threadpool

from backend import battle_capacity, fivepoint_map_release, fivepoint_service, rulebook
from backend.agent_contracts import AgentConfiguration, ModelConnectionTest
from backend.demo_domain import require
from backend.map_catalog import current_map, validate as validate_map
from backend.retrieval_models import endpoint_ready
from backend.runtime import ServiceError, canonical, sha256, utcnow


def configuration_stamp(settings, configurations):
    """绑定实际检查过的配置，凭证只携带带密钥的摘要，不携带配置或凭据。"""
    value = {side: configuration.model_dump(mode='json') for side, configuration in configurations.items()}
    return hmac.digest(settings.signing_key.encode(), canonical(value).encode(), 'sha256').hex()


def check(key, category, name, passed, message, *, status=None):
    return dict(key=key, category=category, name=name,
                status=status or ('passed' if passed else 'failed'), message=message)


def summarize(checks, mode):
    """手动仅可绕过AI失败，不可绕过DB、来源、场景和执行器门禁。"""
    core = [c for c in checks if c['category'] != 'ai']
    core_ok = bool(core) and all(c['status'] == 'passed' for c in core)
    ai = [c for c in checks if c['category'] == 'ai']
    ai_ok = bool(ai) and all(c['status'] in ('passed', 'not_required') for c in ai)
    ai_failed = any(c['status'] == 'failed' for c in ai)
    return dict(ready=core_ok and (mode == 'manual' or ai_ok),
                manual_fallback_available=core_ok and ai_failed,
                read_only=True)


class BattlePreflight:
    def __init__(self, service, agents, models):
        self.service, self.agents, self.models = service, agents, models

    @staticmethod
    def _checks(connection, state):
        """核对准备阶段、规则登记和发布报告，逐局部署几何由冻结命令复核。"""
        checks = []
        lifecycle = state['lifecycle']
        preparing = lifecycle['phase'] == 'preparing'
        sides_ready = all(lifecycle['ready'].get(side) is True for side in ('red', 'blue'))
        checks.append(check('backend_database', 'core', '后端与数据库读取', True, '已核对主持人席位及对局状态。'))
        checks.append(check('deployment', 'core', '双方部署确认', preparing and sides_ready,
                            '红蓝双方已确认初始配置。' if preparing and sides_ready else
                            '请由红蓝双方分别确认初始配置。' if preparing else '当前对局已离开部署阶段。'))
        for key, name, module in (('rulebook', '总册来源与数据库登记', rulebook),
                                  ('capacity', '软件容量声明与数据库登记', battle_capacity)):
            try:
                value = module.definition()
                row = connection.execute('SELECT definition,payload_sha256 FROM rule_versions WHERE id=%s',
                                         (module.identity(value),)).fetchone()
                valid = row is not None and row['payload_sha256'] == sha256(value) and row['definition'] == value
                checks.append(check(key, 'core', name, valid, '本机来源与数据库登记一致。' if valid else '登记缺失或内容不一致。'))
            except (ValueError, OSError, KeyError, TypeError):
                checks.append(check(key, 'core', name, False, '本机规则来源或清单校验失败，需先审阅版本。'))
        try:
            validate_map(current_map())
            release = fivepoint_map_release.status()
            checks.append(check('map', 'core', '当前地图数据', True, '地图文件结构校验通过。'))
        except (ValueError, OSError, KeyError, TypeError):
            release = {}
            checks.append(check('map', 'core', '当前地图数据', False, '当前地图或发布报告读取失败。'))
        map_hash = release.get('map_hash')
        map_ready = release.get('release_ready') is True and bool(map_hash)
        checks.append(check('battle_engine', 'core', '五点地图与轮次执行', map_ready,
                            '发布报告有效，开局时复核本局部署。' if map_ready else
                            '当前地图发布未通过或报告已失效，请先完成地图发布验收。'))
        scenario_ready = (fivepoint_service.preparing(state) and 'coordination' not in state
                          and state['manifest'].get('map_source_sha256') == (release.get('sources') or {}).get('definition'))
        checks.append(check('battle_scenario', 'core', '五点总册准备局', scenario_ready and map_ready,
                            '本局使用当前已发布的五点地图。' if scenario_ready and map_ready else
                            '请选择使用当前地图版本的五点总册准备局。'))
        return checks, map_hash

    def _local(self, game_id, bearer):
        """授权后读取当前状态，网络请求前释放连接。"""
        with self.service.settings.connect() as connection:
            principal = self.service._principal(connection, bearer, game_id)
            require(principal['role'] == 'host', 'BATTLE_HOST_REQUIRED', '请切换主持人视角执行双方开战检查', 403)
            game = self.service._game(connection, game_id)
            checks, map_hash = self._checks(connection, game['state_payload'])
            return checks, self.service._context(game, principal), str(principal['session_id']), map_hash

    @classmethod
    def start_configurations(cls, service, agents, connection, game, principal, payload):
        """在命令事务内复核凭证、锁定的对局头及依赖，返回要冻结的模型配置和地图摘要。"""
        require(principal['role'] == 'host', 'BATTLE_HOST_REQUIRED', '请使用主持人席位开始战斗', 403)
        approval = service.settings.verify(payload['preflight_token'], 'battle-start')
        context = service._context(game, principal)
        require(approval['context_token'] == context['context_token']
                and approval['session_id'] == str(principal['session_id'])
                and approval['control_mode'] == payload['control_mode'],
                'BATTLE_PREFLIGHT_STALE', '席位、部署状态或模式已变化，请重新检查开战依赖')
        checks, map_hash = cls._checks(connection, game['state_payload'])
        blocker = next((item for item in checks if item['status'] != 'passed'), None)
        require(blocker is None, 'BATTLE_PREFLIGHT_STALE', blocker['message'] if blocker else '')
        require(map_hash == approval['map_hash'], 'BATTLE_PREFLIGHT_STALE', '地图发布版本已变化，请重新检查开战依赖')
        if payload['control_mode'] == 'auto':
            configurations = {side: agents.load_configuration(side) for side in ('red', 'blue')}
            require(configuration_stamp(service.settings, configurations) == approval['configuration_stamp'],
                    'BATTLE_AI_CONFIGURATION_CHANGED', '双方模型配置已变化，请重新检查开战依赖')
            require(all(endpoint_ready(model) for configuration in configurations.values()
                        for model in (configuration.model, configuration.embedding, configuration.rerank) if model.enabled),
                    'BATTLE_AI_CONFIGURATION_CHANGED', '双方模型凭据已不可用，请重新检查开战依赖')
        else:
            configurations = {side: AgentConfiguration() for side in ('red', 'blue')}
        return {side: agents.without_secrets(value) for side, value in configurations.items()}, map_hash

    async def _model(self, side, kind, configuration, request, budget=8):
        key, name = side + '_' + kind, ('蓝方' if side == 'blue' else '红方') + {'model': '消息模型', 'embedding': '向量模型', 'rerank': '重排模型'}[kind]
        try:
            config = getattr(configuration, kind)
            if not config.enabled:
                optional = kind != 'model'
                return check(key, 'ai', name, False,
                    '未启用，此模型不是当前配置的依赖。' if optional else '未启用消息模型，不能运行Agent对抗。',
                    status='not_required' if optional else 'failed')
            if not endpoint_ready(config):
                return check(key, 'ai', name, False, '接口、模型标识或服务端凭据未配置完整。')
            if not request.probe_ai:
                return check(key, 'ai', name, False, '已配置但未联网验证；不能视作连通成功。', status='not_tested')
            if budget <= 0:
                return check(key, 'ai', name, False, '本方检查时间预算耗尽，未发送此请求；不自动重试。')
            # 同方复用既有模型测试互斥锁，依次请求；红蓝并发，总预算每方8秒。
            async with asyncio.timeout(budget):
                result = await self.models.test(side, ModelConnectionTest(kind=kind, configuration=config,
                                               acknowledge_cost=True), scope=str(self.agents.config_root))
            if result.get('success') is not True:
                return check(key, 'ai', name, False, '模型未返回有效连通结果；不自动重试。')
            return check(key, 'ai', name, True, '本次真实接口请求成功；不代表未来规划必定成功。')
        except TimeoutError:
            return check(key, 'ai', name, False, '接口8秒内未完成；远端可能已计费，不自动重试。')
        except ServiceError:
            return check(key, 'ai', name, False, '接口请求未完成或格式不兼容；远端用量可能已产生，不自动重试。')
        except (ValueError, OSError, KeyError, TypeError):
            return check(key, 'ai', name, False, '模型配置无效；未保存或改写任何配置。')

    async def _side_models(self, side, configuration, request):
        deadline = time.monotonic() + 8
        results = []
        for kind in ('model', 'embedding', 'rerank'):
            results.append(await self._model(side, kind, configuration, request, deadline - time.monotonic()))
        return results

    async def run(self, game_id, bearer, request):
        checks, initial_context, initial_session, initial_map = await run_in_threadpool(self._local, game_id, bearer)
        configurations = {}
        jobs = []
        for side in ('blue', 'red'):
            try:
                configuration = await run_in_threadpool(self.agents.load_configuration, side)
            except (ServiceError, ValueError, OSError, KeyError, TypeError):
                checks.append(check(side + '_configuration', 'ai', '蓝方模型配置' if side == 'blue' else '红方模型配置',
                                    False, '模型配置读取失败；未泄漏地址、密钥或私有建议。'))
                continue
            configurations[side] = configuration
            jobs.append(self._side_models(side, configuration, request))
        for results in await asyncio.gather(*jobs):
            checks.extend(results)
        core, context, session_id, map_hash = await run_in_threadpool(self._local, game_id, bearer)
        if (context, session_id, map_hash) != (initial_context, initial_session, initial_map):
            core.append(check('preflight_state', 'core', '开战检查依据', False, '检查期间对局状态或地图已变化，请重新检查。'))
        checks = core + [item for item in checks if item['category'] == 'ai']
        summary = summarize(checks, request.mode)
        token = None
        if summary['ready']:
            agent_mode = request.mode == 'agent'
            token = self.service.settings.sign(dict(kind='battle-start', context_token=context['context_token'],
                session_id=session_id, map_hash=map_hash, control_mode='auto' if agent_mode else 'manual',
                configuration_stamp=configuration_stamp(self.service.settings, configurations) if agent_mode else None,
                expires_at=int((utcnow() + timedelta(minutes=5)).timestamp())))
        return dict(mode=request.mode, checks=checks, can_start=token is not None, preflight_token=token,
                    context_token=context.get('context_token'), **summary)
