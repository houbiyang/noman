"""默认交战自动开火测试：空闲定义、自动选敌、同步伤害与旧版对局回归。"""
from copy import deepcopy
from unittest import TestCase

from backend import battle_kernel as k, battle_replay, manual_battle
from backend.battle_execution import Executor, Motion
from backend.tests.test_battle_execution import FixtureGeometry, attack, lock, order, resupply
from backend.tests.test_battle_kernel import fire, fixture, points, spend, unit


def flag():
    return k._parameters()['engagement']['manifest_flag']


def auto_fixture():
    state = fixture()
    state['manifest'] = dict(battle_engagement=flag())
    return state


def engage_state():
    state = fixture()
    state['manifest'] = dict(battle_mode='manual', battle_rule_sha256='1' * 64,
                             battle_scenario_sha256='2' * 64, battle_engagement=flag())
    state['observations'] = {s: dict(contacts=[deepcopy(u) for u in state['units'] if u['side'] != s])
                             for s in k.SIDES}
    state['battle_points'] = points()
    manual_battle.initialize(state)
    return state


class AutoFireKernelTests(TestCase):
    def test_manifest_flag_required_for_auto_fire(self):
        state = fixture()
        _, shots = fire(state, auto_ids={'red-ground-0'})
        self.assertEqual(shots, [])
        self.assertEqual(unit(state, side='red')['ammo'], '60')

    def test_idle_auto_fire_uses_stationary_weapon_values(self):
        state = auto_fixture(); red = unit(state, side='red')
        after, shots = fire(state, auto_ids={red['unit_id']})
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]['source_id'], red['unit_id'])
        self.assertEqual(shots[0]['target_id'], 'blue-recon-0')
        self.assertEqual(shots[0]['damage'], '16')
        self.assertEqual(unit(after, side='red')['ammo'], '59')
        self.assertEqual(unit(after, side='red')['energy'], '100')
        self.assertEqual(unit(after, side='red')['next_fire_seconds'], 15)
        self.assertEqual(unit(after, 'recon')['durability'], '24')
        k.validate(after)

    def test_out_of_range_auto_candidate_does_not_fire(self):
        state = auto_fixture(); red = unit(state, side='red')
        red['position_mm']['x_mm'] = 1800000
        after, shots = fire(state, auto_ids={red['unit_id']})
        self.assertEqual(shots, [])
        self.assertEqual(unit(after, side='red')['ammo'], '60')

    def test_support_and_recon_never_auto_fire(self):
        state = auto_fixture()
        _, shots = fire(state, auto_ids={'red-support-0', 'red-recon-0'})
        self.assertEqual(shots, [])

    def test_ammo_and_energy_gates(self):
        state = auto_fixture(); red = unit(state, side='red')
        spend(state, red, 'ammo', 60)
        _, shots = fire(state, auto_ids={red['unit_id']})
        self.assertEqual(shots, [])
        state = auto_fixture(); red = unit(state, side='red')
        spend(state, red, 'energy', 100)
        positive = {u['unit_id'] for u in state['units'] if k.number(u['energy']) > 0} | {red['unit_id']}
        _, shots = fire(state, auto_ids={red['unit_id']}, start_positive=positive)
        self.assertEqual(shots, [])

    def test_explicit_task_precedence_single_shot(self):
        state = auto_fixture(); blue = unit(state)
        target = unit(state, 'support', 'red')
        blue['task'] = dict(action='attack', target_id=target['unit_id'], target_life_id=target['life_id'])
        after, shots = fire(state, auto_ids={blue['unit_id']})
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]['target_id'], target['unit_id'])
        self.assertEqual(unit(after, 'support', 'red')['durability'], '64')

    def test_service_receiver_not_auto(self):
        state = auto_fixture(); red = unit(state, side='red')
        after, shots = fire(state, auto_ids={red['unit_id']}, receivers={red['unit_id']})
        self.assertEqual(shots, [])
        self.assertEqual(unit(after, side='red')['ammo'], '60')

    def test_mutual_auto_fire_is_simultaneous(self):
        state = auto_fixture()
        state['units'] = [u for u in state['units'] if u['unit_type'] == 'ground']
        state.pop('battle_ledger')
        state = k.initialize(state)
        state['manifest'] = dict(battle_engagement=flag())
        for u in state['units']:
            u['durability'] = '16'
        after, shots = fire(state, auto_ids={u['unit_id'] for u in state['units']})
        self.assertEqual(len(shots), 2)
        self.assertTrue(all(u['retired'] for u in after['units']))
        self.assertEqual(after['battle_ledger']['red']['kills'], '10')
        self.assertEqual(after['battle_ledger']['blue']['kills'], '10')
        k.validate(after)

    def test_cooldown_shared_with_explicit_and_gate(self):
        state = auto_fixture(); red = unit(state, side='red')
        after, first = fire(state, auto_ids={red['unit_id']}, seconds=5)
        self.assertEqual(len(first), 1)
        after['battle_ledger']['elapsed_seconds'] = 5
        _, second = fire(after, auto_ids={red['unit_id']}, seconds=10)
        self.assertEqual(second, [])
        after['battle_ledger']['elapsed_seconds'] = 10
        _, third = fire(after, auto_ids={red['unit_id']}, seconds=15)
        self.assertEqual(len(third), 1)

    def halt(self, state, *, contacts=None, fire_clear=lambda *_: True):
        if contacts is None:
            contacts = {s: {u['unit_id'] for u in state['units'] if u['side'] != s} for s in k.SIDES}
        return k.engagement_halt(state, contacts=contacts, fire_clear=fire_clear)

    def test_halt_clears_movement_when_enemy_in_range(self):
        state = auto_fixture(); red = unit(state, side='red')
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        after, halted = self.halt(state)
        self.assertEqual(halted, [red['unit_id']])
        self.assertIsNone(unit(after, side='red')['movement'])
        self.assertEqual(unit(after, side='red')['position_mm']['x_mm'], 1100000)
        k.validate(after)

    def test_halt_requires_manifest_flag(self):
        state = fixture(); red = unit(state, side='red')
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        after, halted = self.halt(state)
        self.assertEqual(halted, [])
        self.assertIsNotNone(unit(after, side='red')['movement'])

    def test_halt_out_of_range_or_blocked_keeps_moving(self):
        state = auto_fixture(); red = unit(state, side='red')
        red['position_mm']['x_mm'] = 1800000
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        _, halted = self.halt(state)
        self.assertEqual(halted, [])
        state = auto_fixture(); red = unit(state, side='red')
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        _, halted = self.halt(state, fire_clear=lambda *_: False)
        self.assertEqual(halted, [])
        _, halted = self.halt(state, contacts={s: set() for s in k.SIDES})
        self.assertEqual(halted, [])

    def test_halt_ignores_units_with_task_or_not_ready(self):
        state = auto_fixture(); blue = unit(state)
        blue['movement'] = dict(action='move', position=dict(x='20', y='20'))
        blue['task'] = dict(action='attack', target_id='red-ground-0', target_life_id='red-ground-0-life')
        _, halted = self.halt(state)
        self.assertEqual(halted, [])
        state = auto_fixture(); red = unit(state, side='red')
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        spend(state, red, 'ammo', 60)
        _, halted = self.halt(state)
        self.assertEqual(halted, [])
        state = auto_fixture(); red = unit(state, side='red')
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        red['next_fire_seconds'] = 10
        _, halted = self.halt(state)
        self.assertEqual(halted, [])
        state = auto_fixture(); red = unit(state, 'support', 'red')
        red['movement'] = dict(action='move', position=dict(x='20', y='20'))
        _, halted = self.halt(state)
        self.assertEqual(halted, [])


class AutoFireExecutionTests(TestCase):
    def setUp(self):
        self.geometry = FixtureGeometry()
        self.engine = Executor(self.geometry)
        self.state = engage_state()

    def settle(self, state):
        return manual_battle.settle(state, 'host',
                                    dict(round_number=state['manual_battle']['round_number']), self.engine)

    def shots(self, record):
        return [e for f in record['frames'] for e in f['events'] if e['kind'] == 'shot']

    def test_idle_auto_fire_whole_round_and_hit_events(self):
        after, record = self.settle(lock(self.state))
        self.assertEqual(len(self.shots(record)), 12)
        self.assertEqual(len([e for f in record['frames'] for e in f['events'] if e['kind'] == 'hit']), 12)
        self.assertEqual(unit(after)['ammo'], '54')
        self.assertEqual(unit(after, side='red')['ammo'], '54')
        self.assertEqual(unit(after)['energy'], '100')
        self.assertTrue(unit(after, 'recon')['retired'])
        self.assertTrue(unit(after, 'recon', 'red')['retired'])
        self.assertEqual(unit(after, 'support')['durability'], '32')
        self.assertEqual(unit(after, 'support', 'red')['durability'], '32')
        k.validate(after)
        battle_replay.validate_record(record)

    def test_old_rule_version_manifest_has_no_auto_fire(self):
        self.state['manifest'].pop('battle_engagement')
        after, record = self.settle(lock(self.state))
        self.assertEqual(self.shots(record), [])
        self.assertEqual(unit(after)['ammo'], '60')
        self.assertEqual(unit(after, side='red')['ammo'], '60')

    def test_moving_ground_halts_then_fires_when_enemy_in_range(self):
        def move(s, motions, kwargs):
            u = unit(s, side='red')
            if not u.get('movement'):
                return motions
            end = dict(u['position_mm'], x_mm=u['position_mm']['x_mm'] + 1000)
            motions[u['unit_id']] = Motion(trace=(deepcopy(u['position_mm']), end),
                                           segments=(dict(length_mm='1000', grade='0', surface='road'),))
            return motions
        self.geometry.mover = move
        item = order(self.state, side='red', movement=dict(action='move', position=dict(x='20', y='20')))
        after, record = self.settle(lock(self.state, [], [item]))
        self.assertEqual(len(self.shots(record)), 12)
        self.assertEqual(unit(after, side='red')['ammo'], '54')
        self.assertEqual(unit(after, side='red')['position_mm']['x_mm'], 1100000)
        self.assertIsNone(unit(after, side='red')['movement'])
        k.validate(after)

    def test_moving_out_of_range_keeps_moving_and_does_not_fire(self):
        unit(self.state, side='red')['position_mm']['x_mm'] = 3000000
        def move(s, motions, kwargs):
            u = unit(s, side='red')
            if not u.get('movement'):
                return motions
            end = dict(u['position_mm'], x_mm=u['position_mm']['x_mm'] + 1000)
            motions[u['unit_id']] = Motion(trace=(deepcopy(u['position_mm']), end),
                                           segments=(dict(length_mm='1000', grade='0', surface='road'),))
            return motions
        self.geometry.mover = move
        item = order(self.state, side='red', movement=dict(action='move', position=dict(x='20', y='20')))
        after, record = self.settle(lock(self.state, [], [item]))
        shots = self.shots(record)
        self.assertEqual(len(shots), 6)
        self.assertTrue(all(s['source_id'] == 'blue-ground-0' for s in shots))
        self.assertEqual(unit(after, side='red')['ammo'], '60')
        self.assertEqual(unit(after, side='red')['position_mm']['x_mm'], 3012000)
        self.assertIsNotNone(unit(after, side='red')['movement'])
        k.validate(after)

    def test_service_receiver_idle_blocked_whole_round(self):
        after, record = self.settle(lock(self.state, [resupply(self.state, quantity='100')]))
        self.assertEqual(len(self.shots(record)), 6)
        self.assertEqual(unit(after)['ammo'], '60')
        self.assertEqual(unit(after, side='red')['ammo'], '54')
        self.assertTrue(unit(after, 'recon')['retired'])
        k.validate(after)

    def test_explicit_attack_still_works_with_engagement_enabled(self):
        after, record = self.settle(lock(self.state, [attack(self.state)], [attack(self.state, 'red')]))
        self.assertEqual(len(self.shots(record)), 12)
        self.assertEqual(unit(after)['ammo'], '54')
        self.assertEqual(unit(after, side='red')['ammo'], '54')
        self.assertEqual(unit(after)['durability'], '4')
        self.assertEqual(unit(after, side='red')['durability'], '4')
        k.validate(after)


if __name__ == '__main__':
    import unittest
    unittest.main()
