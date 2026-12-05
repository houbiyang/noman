"""随机隔离PG/HTTP权限与无写入审计；不启动用户现有对局。"""
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from uuid import uuid4
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import database, fivepoint_service, rulebook
from backend.agent_service import AgentCoordinator
from backend.contracts import CreateGame
from backend.demo_domain import map_manifest
from backend.fivepoint_parameters import VERSION
from backend.main import create_app
from backend.runtime import ServiceError, Settings
from backend.service import SandboxService
from backend.spatial import business
from backend.tests.test_fivepoint_service import binding
from backend.tests.test_model_connections import configuration


class PreflightDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database_name = 'qiongtu_preflight_test_' + uuid4().hex
        database.execute('postgres', f"CREATE DATABASE {database.identifier(cls.database_name)} TEMPLATE template0 ENCODING 'UTF8';")
        cls.addClassCleanup(cls.cleanup_database)
        database.apply_migrations(cls.database_name)
        database.configure_privileges(cls.database_name)
        config = json.loads(database.APPLICATION_CONFIG_PATH.read_text(encoding='utf-8'))
        config['database'] = cls.database_name
        cls.settings = Settings(config, 'preflight-test-signing', 'preflight-test-bootstrap', False)
        cls.service = SandboxService(cls.settings)
        cls.service.seed_versions()
        cls.game_id = cls.service.create_game(CreateGame(title='开战只读检查隔离验证', is_demo=True), uuid4())[0]['game_id']
        cls.path = f'/api/v1/games/{cls.game_id}/battle/preflight'
        cls.client = TestClient(create_app(cls.settings))
        cls.addClassCleanup(cls.client.close)
        cls.headers = {role: {'Authorization': 'Bearer ' + cls.service.issue_session(cls.game_id, role)['access_token']}
                       for role in ('host', 'red', 'blue')}

    @classmethod
    def cleanup_database(cls):
        if not cls.database_name.startswith('qiongtu_preflight_test_') or len(cls.database_name.rsplit('_', 1)[-1]) != 32:
            raise RuntimeError('测试数据库名称保护失败')
        database.execute('postgres', f'DROP DATABASE {database.identifier(cls.database_name)};')

    def snapshot(self):
        with self.settings.connect() as connection:
            return {t: connection.execute(f'SELECT * FROM {t} ORDER BY id').fetchall()
                    for t in ('rule_versions', 'scenario_versions', 'games', 'game_snapshots', 'game_commands',
                              'game_events', 'game_saves', 'access_sessions')}

    def test_authorization_is_required_before_reading_or_probing_models(self):
        for role in (None, 'red', 'blue'):
            with self.subTest(role=role):
                response = self.client.post(self.path, headers=self.headers.get(role, {}), json={'mode': 'agent'})
                self.assertEqual(response.status_code, 401 if role is None else 403)
        response = self.client.post(f'/api/v1/games/{uuid4()}/battle/preflight', headers=self.headers['host'], json={'mode': 'manual'})
        self.assertEqual(response.status_code, 404)

    def test_core_checks_use_real_registration_but_do_not_activate_legacy_game(self):
        before = self.snapshot()
        with patch('backend.fivepoint_map_release.status', return_value={'release_ready': False}):
            response = self.client.post(self.path, headers=self.headers['host'], json={'mode': 'manual'})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        facts = {c['key']: c for c in result['checks']}
        for key in ('backend_database', 'rulebook', 'capacity', 'map'):
            self.assertEqual(facts[key]['status'], 'passed', key)
        self.assertEqual(facts['deployment']['status'], 'failed')
        self.assertEqual(facts['battle_engine']['status'], 'failed')
        self.assertEqual(facts['battle_scenario']['status'], 'failed')
        self.assertFalse(result['ready'])
        self.assertFalse(result['can_start'])
        self.assertFalse(result['manual_fallback_available'])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_source_failure_is_reported_without_overwriting_versions(self):
        before = self.snapshot()
        with patch.object(rulebook, 'definition', side_effect=ValueError('PRIVATE SOURCE ERROR')):
            response = self.client.post(self.path, headers=self.headers['host'], json={'mode': 'manual'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(next(c for c in response.json()['checks'] if c['key'] == 'rulebook')['status'], 'failed')
        self.assertNotIn('PRIVATE SOURCE', response.text)
        self.assertFalse(response.json()['ready'])
        self.assertEqual(before, self.snapshot())

    def test_concurrent_repeated_read_only_checks_do_not_write(self):
        before = self.snapshot()
        def once(_):
            response = self.client.post(self.path, headers=self.headers['host'], json={'mode': 'manual'})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(once, range(3)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])
        self.assertEqual(before, self.snapshot())

    def test_paid_probe_requires_explicit_consent(self):
        before = self.snapshot()
        response = self.client.post(self.path, headers=self.headers['host'], json={'mode': 'agent', 'probe_ai': True})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(before, self.snapshot())

    def prepare_fivepoint(self):
        """用正常席位命令部署隔离局，几何和发布报告均使用明确的测试夹具。"""
        game = self.service.create_game(CreateGame(title='开战事务隔离验证', is_demo=True,
                                                   spatial_test=True, ruleset=VERSION), uuid4())[0]
        game_id = game['game_id']
        path = f'/api/v1/games/{game_id}'
        headers = {role: {'Authorization': 'Bearer ' + self.service.issue_session(game_id, role)['access_token']}
                   for role in ('host', 'red', 'blue')}

        def view(role='host'):
            response = self.client.get(path + '/view', headers=headers[role])
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def command(command_type, payload, role='host', context=None, key=None, authorization=None):
            return self.client.post(path + '/commands', headers=dict(authorization or headers[role],
                                    **{'Idempotency-Key': str(key or uuid4())}),
                                    json=dict(command_type=command_type, context=context or view(role)['context'], payload=payload))

        report = dict(release_ready=True, rule_version=VERSION, map_hash='fixture-only', blockers=[],
                      sources=dict(definition=map_manifest()['source_file_sha256']))
        self.enterContext(patch('backend.fivepoint_map_release.status', return_value=report))
        self.enterContext(patch.object(fivepoint_service, 'published_map', side_effect=binding))
        with patch('backend.fivepoint_map_release.load'):
            for side, start_x, z in (('red', 1100, 3300), ('blue', 10300, 1700)):
                for index, kind in enumerate(('recon', 'ground', 'support')):
                    placed = command('place_barracks', dict(side=side, unit_type=kind,
                                     position=business((start_x + index * 200, z))), side)
                    self.assertEqual(placed.status_code, 200, placed.text)
                spawned = command('spawn_from_barracks', dict(side=side, unit_type='ground', quantity=1), side)
                self.assertEqual(spawned.status_code, 200, spawned.text)
                ready = command('set_ready', dict(ready=True), side)
                self.assertEqual(ready.status_code, 200, ready.text)
        return game_id, path, headers, view, command

    def test_manual_start_freezes_once_and_opens_the_first_submission_boundary(self):
        game_id, path, headers, view, command = self.prepare_fivepoint()
        before = self.snapshot()
        unavailable = ServiceError(503, 'AGENT_CONFIGURATION_INVALID', '模型配置异常')
        with patch.object(AgentCoordinator, 'load_configuration', side_effect=unavailable):
            response = self.client.post(path + '/battle/preflight', headers=headers['host'], json={'mode': 'manual'})
            self.assertEqual(response.status_code, 200, response.text)
            checked = response.json()
            self.assertTrue(checked['can_start'])
            self.assertEqual(before, self.snapshot())
            basis = view()['context']
            self.assertEqual(checked['context_token'], basis['context_token'])
            payload = dict(control_mode='manual', preflight_token=checked['preflight_token'])
            wrong_mode = command('enable_fivepoint', dict(payload, control_mode='auto'))
            self.assertEqual(wrong_mode.status_code, 409, wrong_mode.text)
            self.assertEqual(view()['context'], basis)
            side = command('enable_fivepoint', payload, 'red')
            self.assertEqual(side.status_code, 403, side.text)
            other_host = {'Authorization': 'Bearer ' + self.service.issue_session(game_id, 'host')['access_token']}
            wrong_host = command('enable_fivepoint', payload, authorization=other_host)
            self.assertEqual(wrong_host.status_code, 409, wrong_host.text)

            unready = command('set_ready', dict(ready=False), 'red')
            self.assertEqual(unready.status_code, 200, unready.text)
            stale = command('enable_fivepoint', payload)
            self.assertEqual(stale.json()['error']['code'], 'BATTLE_PREFLIGHT_STALE')
            blocked = self.client.post(path + '/battle/preflight', headers=headers['host'], json={'mode': 'manual'})
            self.assertFalse(blocked.json()['can_start'])
            ready_again = command('set_ready', dict(ready=True), 'red')
            self.assertEqual(ready_again.status_code, 200, ready_again.text)
            fresh = self.client.post(path + '/battle/preflight', headers=headers['host'], json={'mode': 'manual'}).json()
            basis = view()['context']
            payload['preflight_token'] = fresh['preflight_token']
            key = uuid4()
            start = command('enable_fivepoint', payload, context=basis, key=key)
            self.assertEqual(start.status_code, 200, start.text)
            replay = command('enable_fivepoint', payload, context=basis, key=key)
            self.assertTrue(replay.json()['replayed'])
            self.assertEqual(replay.json()['result'], start.json()['result'])
        opened = view()['fivepoint']
        self.assertEqual((opened['phase'], opened['step'], opened['control_mode']), ('paused', 0, 'manual'))
        self.assertTrue(opened['persistent_tasks'])
        self.assertFalse(opened['waiting_sides'])

    def test_agent_start_requires_probe_and_rechecks_the_frozen_configuration(self):
        _, path, headers, view, command = self.prepare_fivepoint()
        model = configuration()
        probe = AsyncMock(return_value={'success': True})
        with patch.object(AgentCoordinator, 'load_configuration', return_value=model), \
                patch.object(self.client.app.state.models, 'test', probe):
            def inspect(probe_ai):
                response = self.client.post(path + '/battle/preflight', headers=headers['host'],
                                            json=dict(mode='agent', probe_ai=probe_ai, acknowledge_cost=probe_ai))
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

            self.assertFalse(inspect(False)['can_start'])
            probe.assert_not_awaited()
            checked = inspect(True)
            self.assertTrue(checked['can_start'])
            self.assertEqual(probe.await_count, 6)
            original_model = model.model.model
            model.model.model = 'changed-after-check'
            payload = dict(control_mode='auto', preflight_token=checked['preflight_token'])
            changed = command('enable_fivepoint', payload)
            self.assertEqual(changed.json()['error']['code'], 'BATTLE_AI_CONFIGURATION_CHANGED')
            model.model.model = original_model
            self.assertEqual(view()['context']['context_token'], checked['context_token'])
            start = command('enable_fivepoint', payload)
            self.assertEqual(start.status_code, 200, start.text)
            self.assertEqual(probe.await_count, 6)
        opened = view()['fivepoint']
        self.assertEqual((opened['phase'], opened['step'], opened['control_mode']), ('planning', 0, 'auto'))
