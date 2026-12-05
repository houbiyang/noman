"""隔离 PostgreSQL 与真实 HTTP 的五点接入验收；几何替身仅用于事务和权限测试。"""

from copy import deepcopy
import json
import unittest
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from backend.demo_domain import initial_state, barracks_id
from backend import fivepoint_service
from backend.runtime import ServiceError
from backend.spatial import business
from backend.tests import test_service as legacy_service_tests
from backend.tests.test_fivepoint_engine import FixtureGeometry, fixture, plan, step


def configured_state(*arguments):
    """建立测试专用完整三营名册，不写生产地图或现有对局。"""
    state = initial_state(*arguments)
    state["camps"] = [dict(camp_id=barracks_id(side, kind), side=side, unit_type=kind,
                           position=business((1000 if side == "red" else 11000, 1000)), deployment_validated=True)
                      for side in ("red", "blue") for kind in ("recon", "ground", "support")]
    for unit in state["units"]:
        unit["position"] = business((100 if unit["side"] == "red" else 600, 100))
    return state


def configured_distant_blue(*arguments):
    """蓝军远离红方出发线，避免移动遇敌规则让红方在途中停下。"""
    state = configured_state(*arguments)
    for unit in state["units"]:
        if unit["side"] == "blue":
            unit["position"] = business((6000, 5000))
    return state


def binding(_state):
    """替换地图发布入口，不把人工测试场景标为真实青岚地图通过。"""
    return dict(map_hash="fixture-only", capacity_per_side=60, deployment_layer="ground",
                points=[dict(point_id=f"point-{index}", xy=[100 + index * 2000, 100], layer="ground") for index in range(5)]), FixtureGeometry()


class PlanningRetryTests(unittest.TestCase):
    """验证主持人从技术暂停恢复共同规划。"""

    def test_retry_continues_from_exhausted_save_at_same_step(self):
        """从旧版已重试两次的局面继续，失败后仍可再次恢复。"""
        core = fixture()
        core.update(phase='technical_pause', recovery_round=2, step=48)
        state = dict(fivepoint=core, lifecycle={}, units=[dict(unit_id=item['unit_id']) for item in core['units']])
        for expected in range(3, 13):
            fivepoint_service.apply(state, 'host', 'retry_fivepoint_planning', {}, str(uuid4()))
            self.assertEqual(state['fivepoint']['recovery_round'], expected)
            self.assertEqual(state['fivepoint']['step'], 48)
            self.assertEqual(state['fivepoint']['phase'], 'planning')
            with self.assertRaises(ServiceError):
                fivepoint_service.apply(state, 'host', 'retry_fivepoint_planning', {}, str(uuid4()))
            state['fivepoint'] = fivepoint_service.engine.fail_planning(state['fivepoint'], 'red', 'MODEL_TIMEOUT')


class ReconProjectionTests(unittest.TestCase):
    """核对播放帧中单机发现、共享情报及失视后的历史记录。"""

    def test_recon_samples_are_private_and_follow_the_played_step(self):
        """同一帧区分两架飞机的发现，旧帧和其他席位不补造观察来源。"""
        core = fixture(("recon", "recon", "ground"))
        units = {unit["unit_id"]: unit for unit in core["units"]}
        units["red-0"]["flight"] = units["red-1"]["flight"] = "airborne"
        units["red-1"]["position"]["xy"] = [3000, 0]
        units["blue-1"]["position"]["xy"] = [3100, 0]
        first = step(plan(core))

        def view(frame, side):
            return fivepoint_service.projection(dict(fivepoint=frame), side)

        red = view(first, "red")
        self.assertEqual([sample["contact_ids"] for sample in red["recon_samples"]],
                         [["blue-0", "blue-2"], ["blue-1"]])
        self.assertTrue(all(sample["observing"] for sample in red["recon_samples"]))
        self.assertTrue(all(not sample["observing"] for sample in view(first, "blue")["recon_samples"]))
        self.assertNotIn("recon_samples", view(first, "host"))
        previous = deepcopy(first)
        next(unit for unit in first["units"] if unit["unit_id"] == "red-1")["flight"] = "docked"
        next(unit for unit in first["units"] if unit["unit_id"] == "blue-1")["position"]["xy"] = [6000, 0]
        second = view(step(first), "red")
        self.assertFalse(second["recon_samples"][1]["observing"])
        self.assertEqual(second["recon_samples"][1]["contact_ids"], [])
        lost = next(contact for contact in second["display_contacts"] if contact["unit_id"] == "blue-1")
        self.assertEqual((lost["current"], lost["x"], lost["observed_second"]), (False, 3100, 5))
        self.assertEqual(view(previous, "red"), red)
        del previous["recon_samples"]
        self.assertNotIn("recon_samples", view(previous, "red"))


class FieldDeliveryProjectionTests(unittest.TestCase):
    """核对同一播放步双方扣账、席位可见性和旧快照兼容。"""

    def play_step(self, core):
        """运行规则步及正式回放记录器，保存实际完成的交付。"""
        recorder = fivepoint_service.MovementRecorder(FixtureGeometry())
        frame = step(core, recorder)
        frame['field_deliveries'] = recorder.deliveries(core, frame)
        return frame

    def test_deliveries_follow_actual_transfers_and_played_frame(self):
        """两边同时交付，红方两步补足三发，蓝方只收到半点能源。"""
        core = fixture()
        engine = fivepoint_service.engine
        by_id = {unit['unit_id']: unit for unit in core['units']}
        engine.spend(core, by_id['red-0'], 'ammo', 3)
        engine.spend(core, by_id['blue-2'], 'energy', '1/2')
        red = {'red-1': dict(action='service', target_id='red-0', category='ammo', balance=60)}
        blue = {'blue-1': dict(action='service', target_id='blue-2', category='energy', balance=100)}
        core = plan(core, red, blue)

        def deliveries(frame, role):
            return fivepoint_service.projection(dict(fivepoint=frame), role)['field_deliveries']

        self.assertEqual(deliveries(core, 'host'), [])
        first = self.play_step(core)
        red_receipt = dict(side='red', source_id='red-1', target_id='red-0', category='ammo', amount='2')
        blue_receipt = dict(side='blue', source_id='blue-1', target_id='blue-2', category='energy', amount='1/2')
        self.assertEqual(deliveries(first, 'red'), [red_receipt])
        self.assertEqual(deliveries(first, 'blue'), [blue_receipt])
        self.assertCountEqual(deliveries(first, 'host'), [red_receipt, blue_receipt])
        second = self.play_step(json.loads(json.dumps(first)))
        self.assertEqual(deliveries(second, 'host'), [dict(red_receipt, amount='1')])
        self.assertEqual(deliveries(self.play_step(second), 'host'), [])
        self.assertEqual(deliveries(first, 'red'), [red_receipt])

    def test_repair_receipt_tracks_material_after_damage(self):
        """存活时用材料修复，目标同一步退场时不产生补给回执。"""
        for hp, delivered in ((20, ['2']), (16, [])):
            with self.subTest(hp=hp):
                core = fixture()
                core['units'][0]['hp'] = str(hp)
                core = plan(core, {'red-1': dict(action='service', target_id='red-0', category='hp', balance=100)},
                            {'blue-0': dict(action='attack', target_id='red-0')})
                frame = self.play_step(core)
                self.assertEqual([item['amount'] for item in frame['field_deliveries'] if item['category'] == 'hp'], delivered)

    def test_approach_then_supply(self):
        """保障车从范围外接近，在抵达后完整停车的一步才交付。"""
        core = fixture()
        truck = core['units'][1]
        truck['position']['xy'] = [110, 0]
        fivepoint_service.engine.spend(core, core['units'][0], 'ammo', 2)
        tasks = [dict(task_id='approach', unit_id='red-1',
                      order=dict(action='move', destination=dict(xy=[90, 0], layer='ground'))),
                 dict(task_id='supply', unit_id='red-1', depends_on=['approach'],
                      order=dict(action='service', target_id='red-0', category='ammo', amount=2))]
        core = fivepoint_service.engine.submit_plan(core, 'red', {}, 0, tasks=tasks)
        core = fivepoint_service.engine.submit_plan(core, 'blue', {}, 0)
        arrived = self.play_step(core)
        self.assertEqual(arrived['field_deliveries'], [])
        self.assertEqual(arrived['units'][1]['position']['xy'], ['90', '0'])
        served = self.play_step(arrived)
        self.assertEqual([item['amount'] for item in served['field_deliveries']], ['2'])
        self.assertEqual(served['units'][0]['ammo'], 60)


class PointRelayTests(unittest.TestCase):
    """通过正式推进和席位投影验证接力、存档及回放。"""

    def advance(self, state):
        """以隔离地图替换已发布几何，其他结算及回执使用正式入口。"""
        with patch.object(fivepoint_service, 'published_map', return_value=({}, FixtureGeometry())):
            fivepoint_service.apply(state, 'host', 'advance_step', {}, str(uuid4()))
        return fivepoint_service.projection(state, 'red')['point_relays']

    def test_relay_receipts_restore_and_privacy(self):
        """早于飞越的维修不算接力；复读旧帧不显示后续交付。"""
        core = fixture()
        ground, _, drone = core['units'][:3]
        ground['hp'] = '93'
        orders = {'red-1': dict(action='service', target_id='red-0', category='hp', balance=100),
                  'red-2': dict(action='takeoff')}
        state = dict(fivepoint=plan(core, orders), units=deepcopy(core['units']), lifecycle={})
        self.assertNotIn('point_relays', fivepoint_service.projection(state, 'red'))
        self.assertEqual(self.advance(state), [])
        old = deepcopy(state)
        expected = dict(point_id='point-0', recon_id=drone['unit_id'], recon_second=10,
                        ground_id=ground['unit_id'], ground_second=10, support_id='red-1',
                        support_second=10, category='hp', amount='2')
        self.assertEqual(self.advance(state), [expected])
        self.assertEqual(self.advance(json.loads(json.dumps(state))), [expected])
        self.assertEqual(fivepoint_service.projection(old, 'red')['point_relays'], [])
        self.assertEqual(fivepoint_service.projection(state, 'blue')['point_relays'], [])
        self.assertNotIn('point_relays', fivepoint_service.projection(state, 'host'))

    def test_handoff_follows_actual_receiver_after_restore(self):
        """同点多车时记录实际收件人，读档后接续配送并保留早先的飞越时间。"""
        core = fixture(('ground', 'support', 'recon', 'ground'))
        core['units'][2]['flight'] = 'airborne'
        core['units'][1]['position']['xy'] = [110, 0]
        fivepoint_service.engine.spend(core, core['units'][3], 'energy', 1)
        tasks = [dict(task_id='arrive', unit_id='red-1',
                      order=dict(action='move', destination=dict(xy=[90, 0], layer='ground'))),
                 dict(task_id='deliver', unit_id='red-1', depends_on=['arrive'],
                      order=dict(action='service', target_id='red-3', category='energy', amount=1))]
        core = fivepoint_service.engine.submit_plan(core, 'red', {}, 0, tasks=tasks)
        core = fivepoint_service.engine.submit_plan(core, 'blue', {}, 0)
        state = dict(fivepoint=core, units=deepcopy(core['units']), lifecycle={})
        first, = self.advance(state)
        self.assertEqual(first['ground_id'], 'red-0')
        self.assertNotIn('support_id', first)
        second, = self.advance(json.loads(json.dumps(state)))
        self.assertEqual((second['ground_id'], second['support_id'], second['amount']), ('red-3', 'red-1', '1'))
        self.assertEqual((second['recon_second'], second['ground_second'], second['support_second']), (5, 10, 10))

    def test_different_point_and_zero_delivery_do_not_complete(self):
        """飞越其他据点和库存没有实际转移都不能替代本点交付。"""
        core = fixture()
        drone = core['units'][2]
        drone.update(flight='airborne', position=dict(xy=[2000, 0], layer='ground'))
        orders = {'red-1': dict(action='service', target_id='red-0', category='energy', balance=100)}
        state = dict(fivepoint=plan(core, orders), units=deepcopy(core['units']), lifecycle={})
        remote = self.advance(state)
        self.assertEqual(remote, [dict(point_id='point-1', recon_id='red-2', recon_second=5)])
        state['fivepoint']['units'][2]['position']['xy'] = [0, 0]
        records = {item['point_id']: item for item in self.advance(state)}
        self.assertEqual(records['point-1'], remote[0])
        self.assertEqual(records['point-0']['ground_id'], 'red-0')
        self.assertNotIn('support_id', records['point-0'])


class IdleMinuteTests(unittest.TestCase):
    """逐帧比较稳定待命区间与原规则的完整快照。"""

    def test_speed_change_preserves_previous_frame(self):
        """换速生成新状态，历史帧的速度及冻结标识可独立重放。"""
        core = fixture()
        core['frozen']['map_hash'] = fivepoint_service.PREVIOUS_SPEED_MAP_HASH
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        previous = deepcopy(core)
        updated = fivepoint_service.with_current_speeds(core)
        fivepoint_service.engine.validate(updated)
        self.assertEqual(core, previous)
        self.assertIs(fivepoint_service.with_current_speeds(updated), updated)
        for kind, old_speed, new_speed in [('ground', 400, 600), ('support', 300, 450), ('recon', 800, 1200)]:
            unit = dict(unit_id='example', unit_type=kind, supply=0)
            for frame, speed in [(core, old_speed), (updated, new_speed)]:
                view = fivepoint_service.enrich([unit.copy()], frame['frozen']['map_hash'])[0]
                self.assertEqual(view['attributes']['speed_m_per_minute'], speed)
                self.assertEqual(view['attributes']['speed_m_per_step'], speed / 12)

    def check_round_frames(self, core, expected_full_steps):
        """经过正式轮次执行入口，对照单步规则逐帧检查事件、状态及地图加载次数。"""
        from unittest.mock import Mock
        from backend.fivepoint_round_worker import FivepointRoundWorker

        state = dict(fivepoint=core, units=deepcopy(core['units']), lifecycle={})
        reference = deepcopy(state)
        if fivepoint_service.fivepoint_task_inbox.enabled(core):
            fivepoint_service.fivepoint_task_inbox.apply_inputs(reference['fivepoint'], [])
        game = dict(id=uuid4(), active_branch_id=uuid4(), head_snapshot_id=uuid4(),
                    state_payload=state, snapshot_revision=0, world_revision=0)
        sandbox = Mock()

        def snapshot(game_id, branch_id, snapshot_id, frame, revision, world_revision, command_id, kind):
            return dict(id=snapshot_id, state_payload=frame, command_id=command_id)

        sandbox._snapshot_values.side_effect = snapshot
        geometry = FixtureGeometry()
        with patch.object(fivepoint_service, 'published_map', return_value=({}, geometry)) as load_map, patch.object(
                fivepoint_service, 'apply', wraps=fivepoint_service.apply) as full_step:
            frames = FivepointRoundWorker(sandbox)._compute(game, dict(command_id=uuid4(), payload={}), Event(), Event())
        self.assertEqual(load_map.call_count, 2)
        self.assertEqual(full_step.call_count, expected_full_steps)
        self.assertEqual(len(frames), 12)
        for _, frame, event in frames:
            expected_event = fivepoint_service.apply(reference, 'host', 'advance_step', {},
                                                     str(frame['command_id']), geometry=geometry)
            self.assertEqual(expected_event, event)
            self.assertEqual(reference, frame['state_payload'])
        self.assertEqual(reference['lifecycle']['elapsed_seconds'], 60)
        return reference['fivepoint']

    def test_automatic_idle_minute_matches_each_frame_and_returns_to_planning(self):
        """从已采用方案的待命状态开始，验证每帧内容和下一轮规划边界。"""
        core = plan(fixture(blue_x=3000), red={'red-0': dict(action='wait')})
        core['frozen']['control_mode'] = 'auto'
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        core['points'][0]['owner'] = 'red'
        # 首步初始化据点状态，第二步确认稳定，剩余十帧只累计时间和收益。
        self.assertEqual(self.check_round_frames(core, 2)['phase'], 'planning')

    def test_both_modes_produce_the_same_travel_samples(self):
        """对照单单位和多单位的每帧状态，检查所有移动任务及轮末阶段。"""
        for mode in ('manual', 'auto'):
            for movers in (1, 2, 7):
                with self.subTest(mode=mode, movers=movers):
                    core = fixture(('ground',) * movers, blue_x=9000)
                    for points in (core['points'], core['frozen']['points']):
                        for index, point in enumerate(points):
                            point['xy'] = [4000 + index * 500, 0]
                    core['frozen']['control_mode'] = mode
                    if mode == 'manual':
                        core['frozen'].update(task_submission='unit-v1', point_clock='residence-v1')
                    core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
                    tasks = [dict(task_id=f'move-{index}', unit_id=f'red-{index}',
                                  order=dict(action='move', destination=dict(xy=[3000, 0], layer='ground')))
                             for index in range(movers)]
                    core = fivepoint_service.engine.submit_plan(core, 'red', {}, 0, tasks=tasks)
                    core = fivepoint_service.engine.submit_plan(core, 'blue', {}, 0)
                    if mode == 'manual':
                        core['phase'] = 'running'
                    result = self.check_round_frames(core, 1 if movers == 1 else 12)
                    self.assertEqual(set(result['movement_traces']), {task['unit_id'] for task in tasks})
                    self.assertEqual(result['phase'], 'running' if mode == 'manual' else 'planning')

    def test_move_receipt_finishes_at_arrival(self):
        """纯移动在轨迹到达时结束；帧末只负责发布记录。"""
        core = fixture(('ground',), blue_x=3000)
        for point in (core['points'][0], core['frozen']['points'][0]):
            point.update(point_id='P-01', xy=[10, 0])
        core['frozen'].update(task_submission='unit-v1', point_clock='residence-v1')
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        core = plan(core)
        core['phase'] = 'running'
        tasks = fivepoint_service.point_plan_tasks(core, 'red', [dict(unit_id='red-0', text='去P-01')], 'move')
        from backend import fivepoint_task_inbox
        fivepoint_task_inbox.apply_inputs(core, [dict(task_id='move', side='red', unit_id='red-0',
                                                     task_text='去P-01', effective_second=0,
                                                     unit_tasks=fivepoint_service.fivepoint_tasks.validate_tasks(
                                                         core, 'red', tasks))])
        state = dict(fivepoint=core, units=deepcopy(core['units']), lifecycle={})
        fivepoint_service.apply(state, 'host', 'advance_step', {}, 'first', geometry=FixtureGeometry())
        self.assertEqual([(event['kind'], event['second']) for event in state['fivepoint']['events']
                          if event['kind'] in ('task_arrived', 'task_ended')],
                         [('task_arrived', 1), ('task_ended', 1)])


    def test_quiet_travel_frames_match_full_rules(self):
        """对照逐帧权威结果，验证一次下令、两分钟移动的全部回放字段。"""
        class NoReturnEstimate(FixtureGeometry):
            def service_energy_cost(self, unit, own_view):
                raise AssertionError('移动不应查询当前位置的返程路线')

            def movement_service_energy_cost(self, unit, movement, own_view):
                raise AssertionError('移动不应查询沿途的返程路线')

        core = fixture(('ground',), blue_x=9000)
        for points in (core['points'], core['frozen']['points']):
            for index, point in enumerate(points):
                point.update(point_id=f'P-0{index + 1}', xy=[4000 + index * 500, 0])
        core['frozen'].update(task_submission='unit-v1', point_clock='residence-v1')
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        tasks = fivepoint_service.point_plan_tasks(core, 'red', [dict(unit_id='red-0', text='去P-05占点')], 'order')
        core = fivepoint_service.engine.submit_plan(core, 'red', {}, 0, tasks=tasks)
        core = fivepoint_service.engine.submit_plan(core, 'blue', {}, 0)
        core['phase'] = 'running'
        state = dict(fivepoint=core, units=deepcopy(core['units']), lifecycle={})
        reference = deepcopy(state)
        geometry = NoReturnEstimate()
        for index in range(24):
            request = str(index)
            fivepoint_service.apply(reference, 'host', 'advance_step', {}, request, geometry=geometry)
            if index % 12 == 0:
                fivepoint_service.apply(state, 'host', 'advance_step', {}, request, geometry=geometry)
                interval = fivepoint_service.uninterrupted_travel(state['fivepoint'], 55)
                self.assertIsNotNone(interval)
            else:
                self.assertIsNotNone(fivepoint_service.travel_sample(state, request, geometry, interval))
            self.assertEqual(reference, state)

    def test_idle_frames_match_rules_through_time_limit(self):
        core = plan(fixture(blue_x=3000))
        core['phase'] = 'running'
        core['frozen']['task_submission'] = 'unit-v1'
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        core['step'] = 708
        core['points'][0]['owner'] = 'red'
        state = dict(fivepoint=core, units=deepcopy(core['units']), lifecycle={})
        geometry = FixtureGeometry()
        fivepoint_service.apply(state, 'host', 'advance_step', {}, 'initial', geometry=geometry)
        reference = deepcopy(state)
        self.assertTrue(fivepoint_service.idle_orders(state['fivepoint']))
        for step_number in range(710, 721):
            request_id = str(step_number)
            fivepoint_service.apply(reference, 'host', 'advance_step', {}, request_id, geometry=geometry)
            fivepoint_service.advance_idle_frame(state, request_id)
            self.assertEqual(state, reference)


    def test_stopped_part_of_arrival_frame_counts_once_after_restore(self):
        """十米平路在1秒到达，30秒连续驻留于31秒完成，剩余4秒计分。"""
        core = fixture(('ground',), blue_x=3000)
        core['points'][0]['xy'] = [10, 0]
        core['frozen']['points'][0]['xy'] = [10, 0]
        core['frozen'].update(task_submission='unit-v1', point_clock='residence-v1')
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        commands = [dict(unit_id='red-0', text='去P-01占点')]
        core['points'][0]['point_id'] = core['frozen']['points'][0]['point_id'] = 'P-01'
        core['frozen_hash'] = fivepoint_service.engine.digest(core['frozen'])
        tasks = fivepoint_service.point_plan_tasks(core, 'red', commands, 'first-task')
        core = fivepoint_service.engine.submit_plan(core, 'red', {}, 0, tasks=tasks)
        core = fivepoint_service.engine.submit_plan(core, 'blue', {}, 0)
        core['phase'] = 'running'
        state = dict(fivepoint=core, units=deepcopy(core['units']), lifecycle={})
        geometry = FixtureGeometry()
        for index in range(7):
            fivepoint_service.apply(state, 'host', 'advance_step', {}, str(index), geometry=geometry)
            if index == 0:
                private = fivepoint_service.projection(state, 'red')
                self.assertEqual(private['points'][0]['residence_seconds'], 4)
                self.assertNotIn('residence_seconds', fivepoint_service.projection(state, 'blue')['points'][0])
                state = json.loads(json.dumps(state))
        core = state['fivepoint']
        events = [(event['kind'], event['second']) for event in core['events']
                  if event['kind'] in ('task_arrived', 'point_captured') and event.get('side') == 'red']
        self.assertEqual(events, [('task_arrived', 1), ('point_captured', 31)])
        self.assertEqual(core['control_bonus_seconds']['red'], '4')
        self.assertEqual(core['points'][0]['owner'], 'red')
        self.assertEqual(core['tasks']['red'][-1]['status'], 'completed')


    def test_point_transit_between_two_outside_positions_interrupts_residence(self):
        """蓝方在帧内经过据点后离开；其余时间才可计分或重新驻留。"""
        from backend import fivepoint_residence
        core = fixture(('ground',), blue_x=-500)
        core['step'] = 18
        ground = core['units'][1]
        ground['position']['xy'] = [-500, 0]
        core['points'][0].update(candidate='red', progress=25)
        trace = dict(points=[[-500, 0], [500, 0]], offsets=['0', '5'])
        after = deepcopy(core)
        after['step'] += 1
        after['units'][1]['position']['xy'] = [500, 0]
        after['movement_traces'] = {ground['unit_id']: trace}
        fivepoint_residence.settle(core, after, FixtureGeometry())
        self.assertIsNone(after['points'][0]['owner'])
        self.assertEqual(after['residence_carry']['point-0'], '5/4')
        self.assertFalse(after['points'][0]['contested'])
        core['points'][0].update(owner='red', candidate=None, progress=0)
        fivepoint_residence.settle(core, after, FixtureGeometry())
        self.assertEqual(after['control']['red'], 0)
        self.assertEqual(after['control_bonus_seconds']['red'], '5/2')


class MovementTraceTests(unittest.TestCase):
    """验证已确认折线保留转弯，且不会向对方泄露本方轨迹。"""

    def test_committed_trace_keeps_corner_and_filters_roles(self):
        """从实际能源消耗截取路线，排除尚未行驶的后半段。"""
        class CornerGeometry:
            """只返回固定折线的隔离几何替身。"""
            def move(self, *arguments):
                """模拟已确认走过十五米的结算结果。"""
                return dict(moved=True, energy='0.12', position=dict(xy=[10, 5], layer='ground'))

            def route(self, *arguments):
                """保留十米处的直角转弯。"""
                return [dict(start=[0, 0], end=[10, 0], length=10, terrain='road', longitudinal=0, cross=0),
                        dict(start=[10, 0], end=[10, 20], length=20, terrain='road', longitudinal=0, cross=0)]

        recorder = fivepoint_service.MovementRecorder(CornerGeometry())
        unit = dict(unit_id='red-ground', side='red', unit_type='ground', position=dict(xy=[0, 0], layer='ground'))
        result = recorder.move(unit, dict(xy=[10, 20], layer='ground'), 5, 100, 1, [])
        self.assertEqual(result['position']['xy'], [10, 5])
        self.assertEqual(recorder.traces[unit['unit_id']]['points'], [[0, 0], [10, 0], [10, 5]])
        self.assertEqual(recorder.traces[unit['unit_id']]['offsets'], ['0', '1', '3/2'])
        state = dict(fivepoint=dict(step=1, movement_traces=recorder.traces))
        self.assertEqual(fivepoint_service.movement_paths(state, 'blue'), [])
        for role in ('red', 'host'):
            path = fivepoint_service.movement_paths(state, role)[0]
            self.assertEqual(path['trace_sequence'], 1)
            self.assertEqual(path['points'], [dict(x=0, z=0), dict(x=10, z=0), dict(x=10, z=5)])
        self.assertEqual(fivepoint_service.movement_paths(dict(fivepoint=dict(step=0)), 'red'), [])

    def test_rejected_movement_has_no_committed_trace(self):
        """移动试算通过而能源守卫拒绝时，不播放未发生的位移。"""
        recorder = fivepoint_service.MovementRecorder(object())
        recorder.traces = {'red-ground': dict(side='red', points=[[0, 0], [10, 5]])}
        core = dict(units=[dict(unit_id='red-ground', position=dict(xy=['0', '0']))])
        self.assertEqual(recorder.committed(core), {})
        core['units'][0]['position']['xy'] = ['10', '5']
        self.assertEqual(recorder.committed(core), recorder.traces)


class FivepointServiceBase(unittest.TestCase):
    """复用既有测试库生命周期，不继承或重复执行整套旧演示测试。"""

    setUpClass = classmethod(legacy_service_tests.CurrentFeatureTests.setUpClass.__func__)
    cleanup_database = classmethod(legacy_service_tests.CurrentFeatureTests.cleanup_database.__func__)
    command = legacy_service_tests.CurrentFeatureTests.command
    view = legacy_service_tests.CurrentFeatureTests.view

    configured_state = staticmethod(configured_state)

    def setUp(self):
        """只在当前测试生命周期注入几何；所有 HTTP 写入仍经过实际事务和身份校验。"""
        self.initial_patch = patch("backend.service.initial_state", side_effect=self.configured_state)
        self.initial_patch.start()
        self.addCleanup(self.initial_patch.stop)
        self.geometry_patch = patch.object(fivepoint_service, "published_map", side_effect=binding)
        self.geometry_patch.start()
        self.addCleanup(self.geometry_patch.stop)
        legacy_service_tests.CurrentFeatureTests.setUp(self)
        for side in ("red", "blue"):
            self.command("set_ready", dict(ready=True), side)


    def open_historical_manual_game(self):
        """载入旧人工局初始快照，验证已有对局仍能按原规则继续。"""
        enable = fivepoint_service.enable

        def load_snapshot(state, *args, **kwargs):
            enable(state, *args, **kwargs)
            core = state['fivepoint']
            frozen = core['frozen']
            frozen.pop('ten_second_from_step')
            frozen.pop('task_submission')
            frozen.pop('point_clock')
            frozen['encounter_rule'] = fivepoint_service.engine.ENCOUNTER_RULE
            core['frozen_hash'] = fivepoint_service.engine.digest(frozen)
            core['phase'] = 'planning'
            fivepoint_service.synchronize(state)

        with patch.object(fivepoint_service, 'enable', side_effect=load_snapshot):
            self.command('enable_fivepoint')


class FivepointServiceTests(FivepointServiceBase):

    def test_roll_call_is_scoped_to_seat_and_does_not_advance_game(self):
        """通过实际 HTTP 校验模型输入、阵营隔离、错误响应和对局快照。"""
        self.enable()
        before = self.view()
        endpoint = self.path + '/agents/roll-call'
        task = '让本方单位依次报到'
        with patch('backend.agent_model.MessageModel.complete') as model:
            denied = self.client.post(endpoint, headers=self.headers['host'], json=dict(task=task))
            self.assertEqual(denied.status_code, 403)
            model.assert_not_called()
            for side in ('red', 'blue'):
                own = [unit['unit_id'] for unit in before['units'] if unit['side'] == side]
                model.return_value = (dict(content=json.dumps(dict(action='roll_call', unit_ids=own[::-1]))), {})
                reply = self.client.post(endpoint, headers=self.headers[side], json=dict(task=task))
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertEqual(reply.json()['unit_ids'], own[::-1])
                self.assertEqual(reply.json()['side'], side)
                message = json.loads(model.call_args.args[0][-1]['content'])
                self.assertEqual(message['task'], task)
                self.assertEqual(set(message['roster']), set(own))
            invalid = self.client.post(endpoint, headers=self.headers['red'], json=dict(task=task))
            self.assertEqual(invalid.status_code, 502)
            self.assertEqual(self.view()['context'], before['context'])

    def enable(self):
        """显式从准备阶段启用新版本，再由双方独立采用空方案。"""
        self.open_historical_manual_game()
        self.command("submit_fivepoint_plan", dict(expected_step=0, decision="reject"), "red")
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), "blue")

    def test_real_map_gate_rejects_without_mutating_game(self):
        """隔离复现未发布状态；不能假定当前开发地图永远未发布。"""
        from backend.fivepoint_map_release import _VERIFIED
        self.geometry_patch.stop()
        before = self.view()
        with patch.dict(_VERIFIED, {}, clear=True), patch('backend.fivepoint_map_release.status', return_value=dict(
                release_ready=False, blockers=['隔离测试：地图未完成发布'])):
            response = self.command("enable_fivepoint", expected=409)
        self.assertEqual(response["error"]["code"], "FIVEPOINT_MAP_NOT_RELEASED")
        self.assertEqual(self.view()["context"], before["context"])

    def test_map_publication_permissions_and_failed_report_preserve_game(self):
        """地图发布仅主持人可请求，失败报告不改变部署、准备或快照依据。"""
        from backend.fivepoint_parameters import VERSION
        response = self.client.post('/api/v1/games', headers=dict(self.bootstrap, **{'Idempotency-Key': str(uuid4())}),
                                    json=dict(title='地图发布接口隔离验证', is_demo=True, ruleset=VERSION, spatial_test=True))
        self.assertEqual(response.status_code, 201, response.text)
        path = '/api/v1/games/' + response.json()['game_id']
        headers = {}
        for role in ('host', 'red', 'blue'):
            session = self.client.post('/api/v1/bootstrap/games/' + response.json()['game_id'] + '/sessions',
                                       headers=self.bootstrap, json=dict(role=role))
            headers[role] = {'Authorization': 'Bearer ' + session.json()['access_token']}
        before = self.client.get(path + '/view', headers=headers['host']).json()
        report = dict(release_ready=False, blockers=['实际道路接坡未通过'],
                      checks=[dict(id='roads', passed=False, message='实际道路接坡未通过')])
        with patch('backend.fivepoint_map_release.publish', return_value=report) as publisher:
            for role in ('red', 'blue'):
                denied = self.client.post(path + '/fivepoint/map-release', headers=headers[role])
                self.assertEqual(denied.status_code, 403, denied.text)
            publisher.assert_not_called()
            failed = self.client.post(path + '/fivepoint/map-release', headers=headers['host'])
            self.assertEqual(failed.status_code, 409, failed.text)
            self.assertEqual(failed.json(), report)
        after = self.client.get(path + '/view', headers=headers['host']).json()
        self.assertEqual(before['context'], after['context'])
        self.assertEqual(before['clock'], after['clock'])
        with patch('backend.fivepoint_map_release.status', return_value=report):
            for role in ('host', 'red', 'blue'):
                result = self.client.get(path + '/fivepoint/map-release', headers=headers[role])
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json(), report)

    def test_barracks_units_are_placed_before_ready(self):
        """确认初始落位、旧待命单位迁移和非法落位整批回滚。"""
        from backend.fivepoint_parameters import VERSION

        response = self.client.post('/api/v1/games', headers=dict(self.bootstrap, **{'Idempotency-Key': str(uuid4())}),
                                    json=dict(title='初始部署隔离验证', is_demo=True, ruleset=VERSION, spatial_test=True))
        self.assertEqual(response.status_code, 201, response.text)
        self.game_id = response.json()['game_id']
        self.path = '/api/v1/games/' + self.game_id
        seat = self.client.post('/api/v1/bootstrap/games/' + self.game_id + '/sessions',
                                headers=self.bootstrap, json=dict(role='red'))
        self.assertEqual(seat.status_code, 200, seat.text)
        self.headers['red'] = {'Authorization': 'Bearer ' + seat.json()['access_token']}
        selected_camp = dict(side='red', unit_type='ground', position=dict(x='10.9', y='26.2'))
        before_camps = self.view('red')['context']
        invalid_camp = ServiceError(422, 'FIVEPOINT_DEPLOYMENT_INVALID', '隔离夹具拒绝兵营占地')
        with patch('backend.fivepoint_map_release.load', side_effect=invalid_camp):
            denied_camp = self.command('place_barracks', selected_camp, 'red', expected=422)
        self.assertEqual(denied_camp['error']['code'], 'FIVEPOINT_DEPLOYMENT_INVALID')
        self.assertEqual(self.view('red')['context'], before_camps)

        def change_head_during_validation(_state):
            """模拟选址期间另一个请求更新当前快照。"""
            self.command('set_ready', dict(ready=False), 'red')

        with patch('backend.fivepoint_map_release.load', side_effect=change_head_during_validation):
            stale_camp = self.command('place_barracks', selected_camp, 'red', expected=409)
        self.assertEqual(stale_camp['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(self.view('red')['camps'], [])

        def verify_placement_lock(_state):
            """几何校验期间，其他连接仍能立即锁定此对局。"""
            with self.settings.connect() as connection:
                connection.execute("SELECT id FROM games WHERE id=%s FOR NO KEY UPDATE NOWAIT", (self.game_id,)).fetchone()

        with patch('backend.fivepoint_map_release.load', side_effect=verify_placement_lock) as validate_camp:
            for kind, (x, y) in {'recon': ('10.3', '26.2'), 'ground': ('10.9', '26.2'), 'support': ('10.3', '26.7')}.items():
                request_key = str(uuid4())
                body = dict(context=self.view('red')['context'], command_type='place_barracks',
                            payload=dict(side='red', unit_type=kind, position=dict(x=x, y=y)))
                submitted = self.command('place_barracks', role='red', body=body, key=request_key)
                validation_count = validate_camp.call_count
                replay = self.command('place_barracks', role='red', body=body, key=request_key)
                self.assertEqual(replay['command_id'], submitted['command_id'])
                self.assertTrue(replay['replayed'])
                self.assertEqual(validate_camp.call_count, validation_count)
            self.assertEqual(validate_camp.call_count, 3)

        payload = dict(side='red', unit_type='ground', quantity=2)
        with patch('backend.fivepoint_map_release.load') as validate_slots:
            self.command('spawn_from_barracks', payload, 'red')
        checked = validate_slots.call_args.args[0]['units']
        before = self.view('red')
        self.assertEqual(len(checked), 2)
        self.assertTrue(all(not unit['in_barracks'] for unit in before['units']))
        self.assertEqual([unit['position'] for unit in before['units']], [unit['position'] for unit in checked])
        self.assertNotEqual(before['units'][0]['position'], before['units'][1]['position'])

        def reject_slots(sample):
            """允许兵营占地，专门拒绝本次新增单位的初始位置。"""
            if sample['units']:
                raise ServiceError(422, 'FIVEPOINT_DEPLOYMENT_INVALID', '隔离夹具拒绝初始位置')

        with patch('backend.fivepoint_map_release.load', side_effect=reject_slots):
            rejected = self.command('spawn_from_barracks', payload, 'red', expected=422)
        self.assertEqual(rejected['error']['code'], 'FIVEPOINT_INITIAL_SLOT_UNAVAILABLE')
        self.assertEqual(self.view('red')['context'], before['context'])
        self.assertEqual(self.view('red')['units'], before['units'])

        with patch.object(fivepoint_service, 'place_initial_units'):
            self.command('spawn_from_barracks', dict(payload, quantity=1), 'red')
        self.assertTrue(self.view('red')['units'][-1]['in_barracks'])
        with patch('backend.fivepoint_map_release.load'):
            self.command('place_barracks', selected_camp, 'red')
        after = self.view('red')
        self.assertTrue(all(not unit['in_barracks'] for unit in after['units']))
        self.assertEqual(after['units'][:2], before['units'])
        self.command('set_ready', dict(ready=True), 'red')
        self.assertTrue(self.view('red')['clock']['ready']['red'])

    def test_common_barrier_permissions_and_legacy_commands(self):
        self.command("enable_fivepoint", role="red", expected=403)
        self.open_historical_manual_game()
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), expected=403)
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), "red")
        self.command("advance_step", expected=409)
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), "blue")
        self.command("advance_step")
        self.assertEqual(self.view()["clock"]["elapsed_seconds"], 5)
        self.command("delete_unit", dict(unit_id="R-G01"), expected=409)
        self.assertEqual(self.view("red")["units"][1]["attributes"]["damage"], 16)

    def test_fivepoint_rejects_legacy_single_side_analysis(self):
        """五点局不能绕过共同边界启动旧三点单方规划，也不产生后台模型调用。"""
        self.command('enable_fivepoint')
        agents = self.client.app.state.agents
        with patch.object(agents, 'execute') as execute:
            response = self.client.post(self.path + '/agents/runs',
                headers=dict(self.headers['red'], **{'Idempotency-Key': str(uuid4())}),
                json=dict(context=self.view('red')['context']))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['error']['code'], 'FIVEPOINT_COMMON_PLANNING_REQUIRED')
        execute.assert_not_called()

    def test_fivepoint_model_configuration_remains_frozen(self):
        """本方读取的是开局冻结配置，不能通过工作台修改当前规则局模型。"""
        from backend.agent_contracts import AgentConfiguration
        configuration = AgentConfiguration()
        configuration.model.model = 'frozen-model-fixture'
        self.client.post(self.path + '/agents/configuration', headers=self.headers['red'], json=configuration.model_dump())
        self.command('enable_fivepoint')
        changed = configuration.model_copy(deep=True)
        changed.model.model = 'next-game-fixture'
        response = self.client.post(self.path + '/agents/configuration', headers=self.headers['red'], json=changed.model_dump())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['error']['code'], 'MODEL_CONFIGURATION_FROZEN')
        current = self.client.get(self.path + '/agents/configuration', headers=self.headers['red']).json()
        self.assertTrue(current['configuration_frozen'])
        self.assertEqual(current['configuration']['model']['model'], 'frozen-model-fixture')

    def configure_credential_fixture(self):
        """建立一方缺失密钥的冻结配置，使用虚构端点且不发起网络调用。"""
        from backend.agent_contracts import AgentConfiguration
        from backend import database
        from backend.runtime import sha256
        agents = self.client.app.state.agents
        self.assertTrue(self.database_name.startswith('qiongtu_api_test_'))
        self.assertEqual(agents.config_root.resolve(), (database.LOCAL_ROOT / 'agents' / sha256(self.database_name)[:16]).resolve())
        for side in ('red', 'blue'):
            (agents.config_root / (side + '.json')).unlink(missing_ok=True)
        for side in ('red', 'blue'):
            configuration = AgentConfiguration()
            configuration.model.enabled = True
            configuration.model.base_url = 'https://model-fixture.example/v1'
            configuration.model.model = 'frozen-credential-fixture'
            configuration.model.api_key = 'red-test-credential' if side == 'red' else ''
            response = self.client.post(self.path + '/agents/configuration', headers=self.headers[side], json=configuration.model_dump())
            self.assertEqual(response.status_code, 200, response.text)
        self.open_historical_manual_game()

    def test_missing_model_credential_is_actionable_and_does_not_start_round(self):
        """缺少蓝方凭据时返回业务拒绝，不能被客户端误认为后端仍在处理。"""
        self.configure_credential_fixture()
        before = self.view()
        planner = self.client.app.state.fivepoint_planner
        with patch.object(planner, 'execute') as execute:
            response = self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                                        json=dict(context=before['context'], played_second=0))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['error']['code'], 'MODEL_NOT_CONFIGURED')
        self.assertIn('蓝方', response.json()['error']['message'])
        self.assertIn('API密钥', response.json()['error']['message'])
        execute.assert_not_called()
        self.assertEqual(self.view()['context'], before['context'])
        self.assertFalse(self.view()['fivepoint']['planning_active'])

    def test_frozen_credential_update_preserves_world_and_other_side(self):
        """仅补充蓝方私有密钥，快照、冻结摘要、红方凭据及模型参数均保持不变。"""
        self.configure_credential_fixture()
        before = self.view()
        agents = self.client.app.state.agents
        red_before = agents.load_configuration('red').model_dump()
        response = self.client.post(self.path + '/agents/credentials', headers=self.headers['blue'],
                                    json=dict(kind='model', api_key='blue-test-credential'))
        self.assertEqual(response.status_code, 200, response.text)
        current = response.json()
        self.assertTrue(current['configured'])
        self.assertTrue(current['configuration_frozen'])
        self.assertEqual(current['configuration']['model']['api_key'], '')
        self.assertNotIn('blue-test-credential', response.text)
        self.assertEqual(current['configuration']['model']['model'], 'frozen-credential-fixture')
        self.assertEqual(agents.load_configuration('blue').model.api_key, 'blue-test-credential')
        self.assertEqual(agents.load_configuration('red').model_dump(), red_before)
        after = self.view()
        before.pop('observed_at', None)
        after.pop('observed_at', None)
        self.assertEqual(after, before)

    def test_frozen_credential_update_rejects_host_and_parameter_changes(self):
        """主持人不能代读代写私有凭据，密钥接口也不能夹带模型参数。"""
        self.configure_credential_fixture()
        before = self.view()
        response = self.client.post(self.path + '/agents/credentials', headers=self.headers['host'],
                                    json=dict(api_key='not-saved-fixture'))
        self.assertEqual(response.status_code, 403, response.text)
        response = self.client.post(self.path + '/agents/credentials', headers=self.headers['blue'],
                                    json=dict(api_key='not-saved-fixture', model='changed-model'))
        self.assertEqual(response.status_code, 422, response.text)
        response = self.client.post(self.path + '/agents/credentials', headers=self.headers['blue'], json=dict(api_key='   '))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertFalse(self.client.app.state.agents.load_configuration('blue').model.api_key)
        after = self.view()
        before.pop('observed_at', None)
        after.pop('observed_at', None)
        self.assertEqual(after, before)

    def test_frozen_credential_update_rejects_active_planning(self):
        """正在共同规划时不替换该轮线程使用的凭据。"""
        self.configure_credential_fixture()
        planner = self.client.app.state.fivepoint_planner
        with patch.object(planner, 'execute'), patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            response = self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                                        json=dict(context=self.view()['context'], played_second=0))
        self.assertEqual(response.status_code, 202, response.text)
        response = self.client.post(self.path + '/agents/credentials', headers=self.headers['blue'], json=dict(api_key='not-saved-fixture'))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['error']['code'], 'PLANNING_BUSY')
        self.assertFalse(self.client.app.state.agents.load_configuration('blue').model.api_key)

    def test_point_relay_in_live_and_replay_views(self):
        """从双方正式指令到网页所读的回放响应，核对参与者、交付数量和播放时刻。"""
        initialize = fivepoint_service.engine.initialize

        def damaged_vehicle(*args, **kwargs):
            """为测试提供需要维修的接应单位。"""
            core = initialize(*args, **kwargs)
            ground = next(unit for unit in core['units'] if unit['unit_type'] == 'ground' and unit['side'] == 'red')
            ground['hp'] = '93'
            return core

        with patch.object(fivepoint_service.engine, 'initialize', side_effect=damaged_vehicle):
            self.open_historical_manual_game()
        units = self.view('red')['units']
        own = {kind: next(unit['unit_id'] for unit in units if unit['unit_type'] == kind and unit['side'] == 'red')
               for kind in ('recon', 'ground', 'support')}
        orders = {own['recon']: dict(action='takeoff'), own['support']: dict(
            action='service', target_id=own['ground'], category='hp', balance=100)}
        self.command('submit_fivepoint_plan', dict(expected_step=0, orders=orders), 'red')
        self.command('submit_fivepoint_plan', dict(expected_step=0, orders={}), 'blue')
        self.command('advance_step')
        self.command('advance_step')
        complete, = self.view('red')['fivepoint']['point_relays']
        self.assertEqual((complete['ground_id'], complete['support_id'], complete['amount']),
                         (own['ground'], own['support'], '2'))
        self.assertEqual(self.view('blue')['fivepoint']['point_relays'], [])
        earlier = self.client.get(self.path + '/fivepoint/frame?simulation_step=1', headers=self.headers['red'])
        self.assertEqual(earlier.status_code, 200, earlier.text)
        self.assertEqual(earlier.json()['fivepoint']['point_relays'], [])
        later = self.client.get(self.path + '/fivepoint/frame?simulation_step=2', headers=self.headers['red'])
        self.assertEqual(later.status_code, 200, later.text)
        self.assertEqual(later.json()['fivepoint']['point_relays'], [complete])

    def test_step_duplicate_and_restore_branch_isolation(self):
        self.enable()
        saved = self.command("create_save")["result"]["save_id"]
        request = dict(context=self.view()["context"], command_type="advance_step", payload={})
        key = str(uuid4())
        first = self.command("advance_step", body=request, key=key)
        repeated = self.command("advance_step", body=request, key=key)
        self.assertEqual(first["command_id"], repeated["command_id"])
        self.assertTrue(repeated["replayed"])
        old_context = deepcopy(self.view()["context"])
        self.command("restore_save", dict(save_id=saved))
        self.assertEqual(self.view()["clock"]["simulation_step"], 0)
        self.assertNotEqual(self.view()["context"]["branch_id"], old_context["branch_id"])
        self.command("advance_step", body=dict(context=old_context, command_type="advance_step", payload={}), expected=409)
        self.command("advance_step")
        self.assertEqual(self.view()["clock"]["simulation_step"], 1)

    def test_sixty_first_step_and_replay_persist(self):
        self.enable()
        for index in range(61):
            if index and index % 12 == 0:
                for side in ("red", "blue"):
                    self.command("submit_fivepoint_plan", dict(expected_step=index, orders={}), side)
            self.command("advance_step")
        self.assertEqual(self.view()["clock"]["simulation_step"], 61)
        forbidden = self.client.get(self.path + "/replay?simulation_step=61", headers=self.headers["red"])
        self.assertEqual(forbidden.status_code, 403)
        response = self.client.get(self.path + "/replay?simulation_step=61", headers=self.headers["host"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["fivepoint"]["second"], 305)
        self.command("surrender", role="red")
        self.command("advance_step")
        replay = self.client.get(self.path + "/replay?simulation_step=61", headers=self.headers["red"])
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertNotIn("blue", replay.json()["resources"])

    def test_surrender_final_archive_and_result(self):
        self.enable()
        self.command("surrender", role="red")
        self.command("advance_step")
        result = self.client.get(self.path + "/result", headers=self.headers["blue"])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["result"]["winner"], "blue")
        archives = self.client.get(self.path + "/archives", headers=self.headers["red"])
        self.assertEqual(archives.status_code, 200, archives.text)
        self.assertEqual(len(archives.json()["items"]), 1)

    def test_task_plan_is_private_persisted_and_completed_by_rules(self):
        self.open_historical_manual_game()
        tasks = [dict(task_id="wait-first", unit_id="R-G01", order=dict(action="wait"), duration_steps=1),
                 dict(task_id="observe-next", unit_id="R-G01", order=dict(action="observe"), depends_on=["wait-first"])]
        self.command("submit_fivepoint_plan", dict(expected_step=0, tasks=tasks), "red")
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), "blue")
        saved = self.command("create_save")["result"]["save_id"]
        self.command("advance_step")
        own_tasks = self.view("red")["fivepoint"]["own_tasks"]
        self.assertEqual([task["status"] for task in own_tasks], ["completed", "waiting"])
        self.assertEqual(self.view("blue")["fivepoint"]["own_tasks"], [])
        self.command("restore_save", dict(save_id=saved))
        self.assertEqual(self.view("red")["fivepoint"]["own_tasks"][0]["status"], "queued")
        self.command("advance_step")
        self.command("advance_step")
        self.assertEqual(self.view("red")["fivepoint"]["own_tasks"][1]["completed_step"], 2)

    def test_client_cannot_forge_completion_or_enemy_tasks(self):
        self.open_historical_manual_game()
        initial_context = self.view()["context"]
        forged = dict(task_id="forged", unit_id="R-G01", order=dict(action="wait"), duration_steps=1, status="completed")
        self.command("submit_fivepoint_plan", dict(expected_step=0, tasks=[forged]), "red", expected=422)
        forged.pop("status")
        forged["unit_id"] = "B-G01"
        self.command("submit_fivepoint_plan", dict(expected_step=0, tasks=[forged]), "red", expected=409)
        self.assertEqual(self.view()["context"], initial_context)

    def test_tank_shot_is_published_once_in_its_settled_frame(self):
        """验证射程内交战、冷却、弹药权限和已保存的逐步回放。"""
        self.open_historical_manual_game()
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={
            "R-G01": dict(action="attack", target_id="B-G01")}), "red")
        self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), "blue")
        self.command("advance_step")
        view = self.view("red")
        shot, = view["attack_events"]
        target = next(unit for unit in view["contacts"] if unit["unit_id"] == "B-G01")
        source = next(unit for unit in view["units"] if unit["unit_id"] == "R-G01")
        self.assertEqual((shot["at"], shot["amount"], shot["hp_after"], shot["ammo_after"]), (5, 16, 84, 59))
        self.assertEqual((shot["source"]["life_id"], shot["target"]["life_id"]), (source["life_id"], target["life_id"]))
        self.assertEqual((source["ammo"], target["durability"]), (59, 84))
        self.assertEqual(shot["target"]["position"]["x"], target["position"]["x"])
        self.assertEqual(self.view()["attack_events"], [shot])
        self.assertNotIn("ammo_after", self.view("blue")["attack_events"][0])
        self.command("advance_step")
        self.assertEqual(self.view()["attack_events"], [])
        response = self.client.get(self.path + "/fivepoint/frame?simulation_step=1", headers=self.headers["red"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["attack_events"], [shot])

    def test_hidden_shooter_does_not_reveal_a_projectile_to_target_seat(self):
        """受击方只看到本方耐久变化，失视时不显示来袭弹迹或射手位置。"""
        with patch.object(FixtureGeometry, "can_observe", lambda geometry, observer, target: observer["side"] == "red"):
            self.open_historical_manual_game()
            self.command("submit_fivepoint_plan", dict(expected_step=0, orders={
                "R-G01": dict(action="attack", target_id="B-G01")}), "red")
            self.command("submit_fivepoint_plan", dict(expected_step=0, orders={}), "blue")
            self.command("advance_step")
        blue = self.view("blue")
        self.assertEqual(blue["attack_events"], [])
        self.assertEqual(blue["contacts"], [])
        self.assertEqual(next(unit["durability"] for unit in blue["units"] if unit["unit_id"] == "B-G01"), 84)
        self.assertEqual(len(self.view("red")["attack_events"]), 1)

    def test_playback_frame_is_private_and_does_not_reveal_future(self):
        self.enable()
        self.command('advance_step')
        response = self.client.get(self.path + '/fivepoint/frame?simulation_step=0', headers=self.headers['red'])
        self.assertEqual(response.status_code, 200, response.text)
        frame = response.json()
        self.assertEqual(frame['fivepoint']['second'], 0)
        self.assertTrue(all(unit['side'] == 'red' for unit in frame['units']))
        self.assertIsNone(frame['fivepoint']['result'])
        self.assertEqual(self.client.get(self.path + '/fivepoint/frame?simulation_step=2', headers=self.headers['red']).status_code, 409)

    def test_auto_round_commits_both_plans_and_blocks_human_orders(self):
        from backend.tests.test_fivepoint_completion import PlanningCompletionTests
        model, _ = PlanningCompletionTests().model_factory()
        self.command('enable_fivepoint', dict(control_mode='auto'))
        planner = self.client.app.state.fivepoint_planner
        with patch.object(planner, 'model_factory', model), patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            response = self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                                        json=dict(context=self.view()['context'], played_second=0))
        self.assertEqual(response.status_code, 202, response.text)
        view = self.view('red')
        self.assertEqual(view['fivepoint']['phase'], 'paused')
        self.assertEqual(view['fivepoint']['planning_source'], 'model')
        self.assertEqual(len(view['fivepoint']['own_tasks']), 1)
        self.assertNotIn('planning_feedback', self.view()['fivepoint'])
        self.command('submit_fivepoint_plan', dict(expected_step=0), 'red', expected=409)
        self.command('advance_step')
        self.assertEqual(self.view('red')['fivepoint']['own_tasks'][0]['status'], 'completed')

    def test_manual_model_candidates_require_both_reviews_and_no_extra_round(self):
        from backend.tests.test_fivepoint_completion import PlanningCompletionTests
        model, _ = PlanningCompletionTests().model_factory()
        self.open_historical_manual_game()
        planner = self.client.app.state.fivepoint_planner
        with patch.object(planner, 'model_factory', model), patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            response = self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                                        json=dict(context=self.view()['context'], played_second=0))
            self.assertEqual(response.status_code, 202, response.text)
            repeated = self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                                        json=dict(context=self.view()['context'], played_second=0))
            self.assertEqual(repeated.status_code, 409, repeated.text)
        self.assertEqual(self.view()['fivepoint']['phase'], 'planning')
        red_plan = self.view('red')['fivepoint']
        for side in ('red', 'blue', 'host'):
            statuses = self.view(side)['fivepoint']['agent_statuses']
            self.assertEqual(set(statuses), {'red', 'blue'} if side == 'host' else {side})
            self.assertTrue(all(set(roles) == {'commander', 'recon', 'ground', 'support'}
                                and set(roles.values()) == {'succeeded'} for roles in statuses.values()))
        self.assertEqual(json.loads(red_plan['planning_candidate_json']), red_plan['planning_candidate'])
        self.assertNotIn('planning_candidate_json', self.view()['fivepoint'])
        self.assertNotIn('B-G01', red_plan['planning_candidate_json'])
        self.command('submit_fivepoint_plan', dict(expected_step=0, use_candidate=True), 'red')
        self.assertEqual(self.view()['fivepoint']['phase'], 'planning')
        self.command('submit_fivepoint_plan', dict(expected_step=0, decision='reject'), 'blue')
        self.assertEqual(self.view()['fivepoint']['phase'], 'paused')
        self.command('advance_step')
        self.assertEqual(self.view('red')['fivepoint']['own_tasks'][0]['status'], 'completed')

    def test_round_production_stops_at_boundary_and_buffer_limit(self):
        from backend.fivepoint_round_worker import FivepointRoundWorker
        self.enable()
        worker = FivepointRoundWorker(self.service)
        for boundary in (0, 12):
            if boundary:
                for side in ('red', 'blue'):
                    self.command('submit_fivepoint_plan', dict(expected_step=boundary), side)
            response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                        json=dict(context=self.view()['context'], played_second=0))
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(self.view()['fivepoint']['step'], boundary)
            self.assertEqual(self.view()['fivepoint']['round_job_status'], 'queued')
            duplicate = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                         json=dict(context=self.view()['context'], played_second=0))
            self.assertEqual(duplicate.json()['job_id'], response.json()['job_id'])
            self.assertTrue(worker.run_once(Event()))
            self.assertEqual(self.view()['fivepoint']['step'], boundary + 12)
        for side in ('red', 'blue'):
            self.command('submit_fivepoint_plan', dict(expected_step=24), side)
        response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                    json=dict(context=self.view()['context'], played_second=0))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.view()['fivepoint']['step'], 24)
        branch = self.view()['context']['branch_id']
        frames = self.client.get(self.path + f'/fivepoint/round-frames?branch_id={branch}&from_step=1',
                                 headers=self.headers['red'])
        self.assertEqual(frames.status_code, 200, frames.text)
        self.assertEqual([frame['fivepoint']['step'] for frame in frames.json()['frames']], list(range(1, 13)))
        self.assertTrue(all(frame['role'] == 'red' and not frame['fivepoint']['result']
                            for frame in frames.json()['frames']))

    def test_round_progress_visible_before_snapshots_commit(self):
        """执行期间可以读取每个实际阶段，作业完成后清除临时进度。"""
        from backend.fivepoint_round_worker import FivepointRoundWorker
        from backend.tests.test_fivepoint_completion import PlanningCompletionTests
        self.command('enable_fivepoint', dict(control_mode='auto'))
        planner = self.client.app.state.fivepoint_planner
        model, _ = PlanningCompletionTests().model_factory()
        with patch.object(planner, 'model_factory', model), patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            self.assertEqual(self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                json=dict(context=self.view()['context'], played_second=0)).status_code, 202)
        response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                    json=dict(context=self.view()['context'], played_second=0))
        self.assertEqual(response.status_code, 202, response.text)
        worker = FivepointRoundWorker(self.service)
        compute, commit = worker._compute, worker._commit
        stages = []

        def check_progress(game, job, cancelled, stopping, report):
            def observe(stage, step_end_second=0):
                report(stage, step_end_second)
                row = self.view('red')['fivepoint']['round_calculations'][-1]
                stages.append((row['status'], row['calculation_stage'], row['step_end_second']))
            return compute(game, job, cancelled, stopping, observe)

        def check_save(*args):
            stages.append(self.view()['fivepoint']['round_calculations'][-1]['calculation_stage'])
            return commit(*args)

        with patch.object(worker, '_compute', side_effect=check_progress), patch.object(worker, '_commit', side_effect=check_save):
            self.assertTrue(worker.run_once(Event()))
        self.assertEqual(stages, [('simulating', 'map', 0)] + [('simulating', 'step', second) for second in range(10, 61, 10)]
                         + [('simulating', 'verify', 0), 'save'])
        branch = self.view()['context']['branch_id']
        response = self.client.get(self.path + f'/fivepoint/round-frames?branch_id={branch}&from_step=2', headers=self.headers['red'])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([frame['fivepoint']['second'] for frame in response.json()['frames']], list(range(10, 61, 10)))
        final = self.view()['fivepoint']['round_calculations'][-1]
        self.assertEqual(final['status'], 'completed')
        self.assertNotIn('calculation_stage', final)

    def test_round_commit_rolls_back_if_a_step_cannot_be_saved(self):
        """整轮保存中途失败时，已发送的步骤与控制头一起回滚。"""
        from backend import fivepoint_round_worker
        from backend.runtime import ServiceError
        self.enable()
        basis = self.view()['context']
        response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                    json=dict(context=basis, played_second=0))
        self.assertEqual(response.status_code, 202, response.text)
        insert_record = fivepoint_round_worker.insert

        def fail_second_event(connection, table, values):
            """第一步写入已进入事务，第二步事件触发失败。"""
            if table == 'game_events' and values['simulation_step'] == 2:
                raise ServiceError(500, 'TEST_BATCH_INTERRUPTED', '测试中断批量保存')
            return insert_record(connection, table, values)

        worker = fivepoint_round_worker.FivepointRoundWorker(self.service)
        with patch.object(fivepoint_round_worker, 'insert', side_effect=fail_second_event):
            self.assertTrue(worker.run_once(Event()))
        self.assertEqual(self.view()['context']['snapshot_id'], basis['snapshot_id'])
        self.assertEqual(self.view()['fivepoint']['round_job_status'], 'failed')
        with self.settings.connect() as connection:
            count = connection.execute('SELECT count(*) FROM game_snapshots WHERE game_id=%s AND simulation_step>0',
                                       (self.game_id,)).fetchone()['count']
            self.assertEqual(count, 0)
        retry = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                 json=dict(context=basis, played_second=0))
        self.assertEqual(retry.status_code, 202, retry.text)
        self.assertTrue(worker.run_once(Event()))
        self.assertEqual(self.view()['fivepoint']['step'], 12)

    def test_spawned_worker_rejects_a_round_superseded_by_pause(self):
        """独立进程能接管待处理任务，暂停后的旧输入不能继续推进。"""
        from dataclasses import replace
        from time import monotonic, sleep
        from fastapi.testclient import TestClient
        from backend.main import create_app
        self.enable()
        response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                    json=dict(context=self.view()['context'], played_second=0))
        self.assertEqual(response.status_code, 202, response.text)
        self.command('pause')
        paused = self.view()['context']['snapshot_id']
        with TestClient(create_app(replace(self.settings, scheduler_enabled=True))):
            deadline = monotonic() + 15
            status = 'queued'
            while monotonic() < deadline:
                with self.settings.connect() as connection:
                    row = connection.execute('SELECT status,error_payload FROM background_jobs WHERE id=%s',
                                             (response.json()['job_id'],)).fetchone()
                status = row['status']
                if status == 'failed':
                    break
                sleep(0.15)
            self.assertEqual(status, 'failed')
            self.assertEqual(row['error_payload']['code'], 'STATE_CONFLICT')
            self.assertEqual(self.view()['context']['snapshot_id'], paused)
            self.assertEqual(self.view()['fivepoint']['step'], 0)

    def test_expired_and_restored_planning_cannot_publish_late_results(self):
        from backend.contracts import FivepointPlanningRequest
        self.open_historical_manual_game()
        planner = self.client.app.state.fivepoint_planner
        token = self.headers['host']['Authorization'][7:]
        with patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            requested = planner.request(self.game_id, token, FivepointPlanningRequest(context=self.view()['context']))
        saved = self.command('create_save')['result']['save_id']
        self.command('restore_save', dict(save_id=saved))
        self.assertEqual(self.view()['fivepoint']['phase'], 'technical_pause')
        planner.execute(self.game_id, requested['run_id'])
        self.assertEqual(self.view()['fivepoint']['phase'], 'technical_pause')
        self.command('retry_fivepoint_planning')
        with patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            planner.request(self.game_id, token, FivepointPlanningRequest(context=self.view()['context']))
        with self.settings.connect() as connection:
            game = self.service._game(connection, self.game_id, lock=True)
            state = deepcopy(game['state_payload'])
            state['fivepoint']['planning_run']['deadline'] = '2000-01-01T00:00:00+00:00'
            planner.persist(connection, game, state)
        planner.recover_expired()
        self.assertEqual(self.view()['fivepoint']['phase'], 'technical_pause')

    def test_full_720_step_model_workflow_restore_replay_and_archive(self):
        """测试几何和消息替身完成60轮持久化闭环，不计为真实地图或付费模型验收。"""
        from backend.tests.test_fivepoint_completion import PlanningCompletionTests
        from backend.fivepoint_round_worker import FivepointRoundWorker
        model, seen = PlanningCompletionTests().model_factory()
        self.command('enable_fivepoint', dict(control_mode='auto'))
        planner = self.client.app.state.fivepoint_planner
        worker = FivepointRoundWorker(self.service)
        with patch.object(planner, 'model_factory', model), patch('backend.fivepoint_coordinator.MessageModel.available', return_value=True):
            for boundary in range(0, 720, 12):
                if boundary == 360:
                    saved = self.command('create_save')['result']['save_id']
                    previous_branch = self.view()['context']['branch_id']
                    self.command('restore_save', dict(save_id=saved))
                    self.assertNotEqual(self.view()['context']['branch_id'], previous_branch)
                    self.assertEqual(self.view()['fivepoint']['playback_origin_step'], 360)
                response = self.client.post(self.path + '/fivepoint/planning', headers=self.headers['host'],
                                            json=dict(context=self.view()['context'], played_second=1800 if boundary >= 360 else 0))
                self.assertEqual(response.status_code, 202, response.text)
                response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                            json=dict(context=self.view()['context'], played_second=1800 if boundary >= 360 else 0))
                self.assertEqual(response.status_code, 202, response.text)
                self.assertTrue(worker.run_once(Event()))
                self.assertEqual(self.view()['fivepoint']['step'], boundary + 12)
        self.assertEqual(len(seen), 480)
        self.assertEqual(self.view()['fivepoint']['step'], 720)
        result = self.client.get(self.path + '/result', headers=self.headers['red']).json()['result']
        self.assertEqual(result['reason'], 'time_limit')
        self.assertEqual(result['winner'], 'red')
        self.assertEqual(result['scores']['red']['control'], '833/60')
        self.assertEqual(result['scores']['red']['resource'], '30')
        self.assertEqual(result['scores']['blue']['total'], '30')
        for side in ('red', 'blue', 'host'):
            archives = self.client.get(self.path + '/archives', headers=self.headers[side]).json()['items']
            self.assertEqual(len(archives), 1)
            self.assertEqual(archives[0]['simulation_step'], 720)
        frame = self.client.get(self.path + '/fivepoint/frame?simulation_step=718', headers=self.headers['red']).json()
        self.assertIsNone(frame['fivepoint']['result'])
        self.assertEqual(frame['fivepoint']['second'], 3590)


class FivepointClockServiceTests(FivepointServiceBase):
    """蓝军远离红方出发线，官方时钟验收不受移动遇敌规则影响。"""

    configured_state = staticmethod(configured_distant_blue)

    def test_manual_scout_and_energy_service_share_one_batch(self):
        """通过正常提交、分钟结算和本方视图验证无坐标任务，并拒绝错误兵种和对象。"""
        from backend.fivepoint_round_worker import FivepointRoundWorker
        with patch.object(fivepoint_service, 'published_map', side_effect=binding):
            self.command('enable_fivepoint')
        units = self.view('red')['units']
        def own(kind):
            return next(unit['unit_id'] for unit in units if unit['side'] == 'red' and unit['unit_type'] == kind)
        scout = dict(unit_id=own('recon'), text='原地侦察')
        supply = dict(unit_id=own('support'), text='补充能源 ' + own('ground'))
        def submit(commands, expected=200):
            return self.command('submit_fivepoint_plan', dict(expected_step=0, point_commands=commands),
                                'red', expected=expected)
        submit([dict(scout, unit_id=own('ground'))], expected=409)
        submit([dict(supply, text='补充能源 B-G01')], expected=409)
        submit([scout, dict(supply, text='补充能源 ' + scout['unit_id'])], expected=409)
        self.assertEqual(self.view('red')['fivepoint']['pending_assignments'], [])
        self.assertEqual(submit([scout, supply])['result']['received_count'], 2)
        self.command('continue')
        self.assertEqual(self.service.tick(), 1)
        self.assertTrue(FivepointRoundWorker(self.service).run_once(Event()))
        self.command('pause')
        assignments = self.view('red')['fivepoint']['unit_assignments']
        self.assertEqual({item['unit_id']: item['status_text'] for item in assignments},
                         {scout['unit_id']: '已完成侦察', supply['unit_id']: '已完成补给'})

    def test_batch_point_commands_share_boundary_and_rollback_together(self):
        """核对多点清单整批接收、幂等、跨分钟改令和阵营隔离。"""
        from backend.fivepoint_round_worker import FivepointRoundWorker

        def points(state):
            layout, geometry = binding(state)
            for index, point in enumerate(layout['points'], 1):
                point['point_id'] = f'P-{index:02d}'
            return layout, geometry

        with patch.object(fivepoint_service, 'published_map', side_effect=points):
            self.command('enable_fivepoint')
        red = self.view('red')
        units = [unit['unit_id'] for unit in red['units'] if unit['side'] == 'red'][:2]
        commands = [dict(unit_id=identity, text=f'去 P-0{index}') for index, identity in enumerate(units, 1)]
        kind = 'submit_fivepoint_plan'
        def submit(items, expected=200):
            return self.command(kind, dict(expected_step=0, point_commands=items), 'red', expected=expected)

        submit([commands[0], commands[0]], expected=409)
        submit([commands[0], dict(unit_id='B-G01', text='去 P-02')], expected=409)
        self.assertEqual(self.view('red')['fivepoint']['pending_assignments'], [])
        key = str(uuid4())
        body = dict(context=red['context'], command_type=kind, payload=dict(expected_step=0, point_commands=commands))
        receipt = self.command(kind, body=body, role='red', key=key)['result']
        self.assertEqual(self.command(kind, body=body, role='red', key=key)['result'], receipt)
        self.assertEqual(receipt['received_count'], 2)
        self.assertEqual({item['effective_second'] for item in receipt['assignments']}, {0})
        self.assertEqual(len({item['task_id'] for item in receipt['assignments']}), 2)
        self.assertEqual(self.view('blue')['fivepoint']['pending_assignments'], [])
        self.command('continue')
        self.assertEqual(self.service.tick(), 1)
        queued = submit([dict(item, text='去 P-03') for item in commands])['result']
        self.assertEqual({item['effective_second'] for item in queued['assignments']}, {60})
        self.assertTrue(FivepointRoundWorker(self.service).run_once(Event()))
        self.command('pause')
        applied = self.view('red')['fivepoint']['unit_assignments']
        self.assertEqual({item['unit_id']: item['task_text'] for item in applied},
                         {item['unit_id']: item['text'] for item in commands})

    def test_unit_task_receipt_and_replacement_across_locked_minutes(self):
        """通过真实命令、调度和历史接口核对分钟锁段、重发和其他席位可见性。"""
        from backend.fivepoint_round_worker import FivepointRoundWorker
        def points(state):
            layout, geometry = binding(state)
            layout['points'][-1].update(point_id='P-05', xy=[1500, 100])
            return layout, geometry

        with patch.object(fivepoint_service, 'published_map', side_effect=points):
            self.command('enable_fivepoint')
        view = self.view('red')
        identity = next(unit['unit_id'] for unit in view['units'] if unit['unit_type'] == 'ground')
        kind = 'submit_fivepoint_plan'
        payload = dict(expected_step=0, point_commands=[dict(unit_id=identity, text='去P-05')])
        body = dict(context=view['context'], command_type=kind, payload=payload)
        key = str(uuid4())
        receipt = self.command(kind, role='red', body=body, key=key)['result']
        self.assertEqual(receipt['effective_second'], 0)
        self.assertEqual(self.command(kind, role='red', body=body, key=key)['result'], receipt)
        self.assertNotIn('unit_tasks', receipt)
        self.assertNotIn('task_sequence', receipt)
        receipt = self.command(kind, payload, 'red')['result']
        replay = self.command(kind, role='red', body=body, key=key)['result']
        self.assertEqual(replay['superseded_by'], receipt['task_id'])
        self.assertEqual(self.view('red')['context'], view['context'])
        self.assertEqual(self.view('blue')['fivepoint']['pending_assignments'], [])
        self.command(kind, payload, 'blue', expected=409)
        self.command('continue')
        self.assertEqual(self.service.tick(), 1)
        cancel = self.command(kind, dict(expected_step=0, point_commands=[dict(unit_id=identity, text='取消任务')]), 'red')['result']
        self.assertEqual(cancel['effective_second'], 60)
        worker = FivepointRoundWorker(self.service)
        self.assertTrue(worker.run_once(Event()))
        first = self.view('red')['fivepoint']
        self.assertEqual((first['phase'], first['second']), ('running', 60))
        self.assertEqual(first['unit_assignments'][0]['task_id'], receipt['task_id'])
        self.assertEqual(first['pending_assignments'][0]['task_id'], cancel['task_id'])
        self.assertEqual(self.service.tick(), 1)
        self.assertTrue(worker.run_once(Event()))
        final = self.view('red')['fivepoint']
        self.assertEqual(final['second'], 120)
        self.assertEqual(final['unit_assignments'][0]['task_id'], cancel['task_id'])
        self.assertEqual(final['unit_assignments'][0]['status_text'], '已取消 · 待命')
        cancelled = [event for event in final['events'] if event['kind'] == 'task_cancelled']
        self.assertEqual([(event['task_id'], event['second']) for event in cancelled], [(receipt['task_id'], 60)])
        self.assertEqual((final['pending_assignments'], final['own_tasks']), ([], []))
        self.assertEqual(self.service.tick(), 0)
        self.command('pause')
        self.assertEqual(self.view()['fivepoint']['phase'], 'paused')
        self.assertEqual(self.service.tick(), 0)
        self.command('continue')
        response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['red'],
                                    json=dict(context=self.view('red')['context'], played_second=120))
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(worker.run_once(Event()))
        self.assertEqual(self.view('red')['fivepoint']['second'], 180)
        timing = self.view()['fivepoint']['last_segment']
        self.assertEqual((timing['start_second'], timing['end_second']), (120, 180))
        self.assertGreater(timing['compute_seconds'], 0)
        self.assertNotIn('last_segment', self.view('blue')['fivepoint'])

    def test_worker_restart_keeps_one_task_moving_across_two_minutes(self):
        """首段被旧执行者领取后中断，新执行者从未提交的段首接管并连续走两分钟。"""
        from backend.fivepoint_round_worker import FivepointRoundWorker
        layout, geometry = binding(None)
        layout['points'][-1].update(point_id='P-05', xy=[1500, 100])
        with patch.object(fivepoint_service, 'published_map', return_value=(layout, geometry)):
            self.command('enable_fivepoint', dict(control_mode='manual', persistent_tasks=False))
        view = self.view('red')
        unit = next(item for item in view['units'] if item['unit_type'] == 'ground')
        receipt = self.command('submit_fivepoint_plan', dict(expected_step=0, point_commands=[
            dict(unit_id=unit['unit_id'], text='去 P-05')]), 'red')['result']
        self.command('continue')
        def enqueue(played):
            response = self.client.post(self.path + '/fivepoint/advance-round', headers=self.headers['host'],
                                        json=dict(context=self.view()['context'], played_second=played))
            self.assertEqual(response.status_code, 202, response.text)
            return response.json()['job_id']
        first_job = enqueue(0)
        job = FivepointRoundWorker(self.service).claim()
        self.assertEqual(str(job['id']), first_job)
        with self.settings.connect() as connection:
            connection.execute("UPDATE background_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                               (job['id'],))
        worker = FivepointRoundWorker(self.service)
        position = unit['position']
        for second in (60, 120):
            if second == 120:
                enqueue(60)
            self.assertTrue(worker.run_once(Event()))
            view = self.view('red')
            core = view['fivepoint']
            moved = next(item for item in view['units'] if item['unit_id'] == unit['unit_id'])
            self.assertNotEqual(moved['position'], position)
            self.assertEqual(core['second'], second)
            self.assertEqual(core['unit_assignments'][0]['task_id'], receipt['task_id'])
            self.assertEqual(sum(event['kind'] == 'task_started' for event in core['task_events']), 1)
            position = moved['position']
        with self.settings.connect() as connection:
            count = connection.execute("SELECT COUNT(*) AS count FROM game_snapshots WHERE game_id=%s AND simulation_step>0",
                                       (self.game_id,)).fetchone()['count']
        self.assertEqual(count, 12)

    def test_manual_save_keeps_only_tasks_accepted_before_save(self):
        """同一快照的两个存档各自恢复当时的待生效任务，后续改令不能穿越分支。"""
        self.command('enable_fivepoint', dict(control_mode='manual', persistent_tasks=True))
        identity = next(unit['unit_id'] for unit in self.view('red')['units'] if unit['unit_type'] == 'ground')
        empty = self.command('create_save')['result']['save_id']
        payload = dict(expected_step=0, point_commands=[dict(unit_id=identity, text='取消任务')])
        receipt = self.command('submit_fivepoint_plan', payload, 'red')['result']
        saved = self.command('create_save')['result']
        self.assertNotIn('saved_task_inputs', saved)
        self.command('submit_fivepoint_plan', payload, 'red')
        self.command('restore_save', dict(save_id=saved['save_id']))
        self.assertEqual([item['task_id'] for item in self.view('red')['fivepoint']['pending_assignments']],
                         [receipt['task_id']])
        self.assertEqual(self.view('blue')['fivepoint']['pending_assignments'], [])
        self.command('restore_save', dict(save_id=empty))
        self.assertEqual(self.view('red')['fivepoint']['pending_assignments'], [])

    def test_named_point_commands_share_the_official_match_clock(self):
        """核对玩家录入、双方提交、五秒结算及历史帧共用同一份位置和资源。"""
        def game_binding(state):
            layout, geometry = binding(state)
            layout['points'][-1].update(point_id='P-05', xy=[140, 100])
            return layout, geometry

        with patch.object(fivepoint_service, 'published_map', side_effect=game_binding):
            self.open_historical_manual_game()
        before = self.view('red')
        self.assertNotIn('map_point_game', before)
        unit = next(item for item in before['units'] if item['unit_type'] == 'ground')
        request = dict(unit_id=unit['unit_id'], text='去五号点占点')
        self.command('submit_fivepoint_plan', dict(expected_step=0, point_commands=[request, request]), 'red', expected=409)
        self.command('submit_fivepoint_plan', dict(expected_step=0, point_commands=[request]), 'red')
        pending = self.view('red')
        self.assertEqual(pending['fivepoint']['waiting_sides'], ['blue'])
        self.assertEqual(pending['units'], before['units'])
        self.command('submit_fivepoint_plan', dict(expected_step=0), 'blue')
        self.command('advance_step')
        latest = self.view('red')
        moved = next(item for item in latest['units'] if item['unit_id'] == unit['unit_id'])
        self.assertNotEqual(moved['position'], unit['position'])
        self.assertLess(moved['energy'], unit['energy'])
        self.assertEqual(moved['durability'], unit['durability'])
        self.assertEqual(latest['fivepoint']['second'], 5)
        frame = self.client.get(self.path + '/fivepoint/frame?simulation_step=1', headers=self.headers['red']).json()
        for field in ('units', 'movement_paths', 'attack_events'):
            self.assertEqual(frame[field], latest[field])
        for _ in range(7):
            self.command('advance_step')
        final = self.view('red')['fivepoint']
        self.assertEqual(next(point for point in final['points'] if point['point_id'] == 'P-05')['owner'], 'red')
        self.assertTrue(all(task['status'] == 'completed' for task in final['own_tasks']))


if __name__ == "__main__":
    unittest.main()
