"""运行隔离地图上的八角色待命自检，无需服务、数据库或模型凭据。"""

from copy import deepcopy
import json
from threading import Lock
import unittest

from backend.agent_contracts import AgentConfiguration, AgentPolicy
from backend.fivepoint_planning import run_round
from backend.tests.test_fivepoint_engine import FixtureGeometry, fixture, step
from backend.tests.test_fivepoint_tasks import task


SIDES = ('red', 'blue')
UNIT_ROLES = ('recon', 'ground', 'support')
ROLES_BY_MARKER = dict(enumerate(UNIT_ROLES, start=1))


class WaitOnlyGeometry(FixtureGeometry):
    """保留测试地图，隔离自检期间的观察、交战和占点效果。"""

    def can_observe(self, observer, target):
        """待命自检不生成观察结果。"""
        return False

    def can_fire(self, shooter, target):
        """待命自检不生成交战结果。"""
        return False

    def in_point(self, unit, point):
        """待命自检不产生占点状态。"""
        return False

    def move(self, *arguments, **options):
        """任何调用移动的回归都使自检失败。"""
        raise AssertionError('待命自检不应调用移动')


class WaitOnlyModel:
    """模拟模型只为各角色提供固定待命回复。"""

    def __init__(self, configuration):
        """接受编排接口传入的测试配置，无需初始化网络客户端。"""

    def complete(self, messages, tools, remaining_tokens=None):
        """兵种角色各返回一条待命任务，总指挥原样汇总。"""
        payload = json.loads(messages[1]['content'])
        if payload['reports'] is not None:
            tasks = [entry for role in UNIT_ROLES for entry in payload['reports'][role]]
        else:
            role = ROLES_BY_MARKER[payload['policy']['planning_horizon_steps']]
            unit = next(item for item in payload['view']['units'] if item['unit_type'] == role)
            tasks = [task('wait-' + role, unit['unit_id'])]
        return {'content': json.dumps({'tasks': tasks})}, {'total_tokens': 1}


class AgentWaitEntryTests(unittest.TestCase):
    """验证两方八角色返回和六个测试单位的执行回执。"""

    def test_eight_roles_return_and_all_units_finish_wait(self):
        """同一批待命任务经过入队和执行后，所有单位保留初始位置。"""
        state = fixture()
        original = deepcopy(state)
        positions = {unit['unit_id']: unit['position'] for unit in original['units']}
        configurations = {side: AgentConfiguration(**{
            role: AgentPolicy(planning_horizon_steps=marker) for marker, role in ROLES_BY_MARKER.items()
        }) for side in SIDES}
        results, guard = {}, Lock()

        def record(side, role, status):
            """安全记录并行角色的最终状态。"""
            with guard:
                results[side, role] = status

        planned = run_round(state, configurations, WaitOnlyModel, on_status=record)
        self.assertEqual(state, original)
        self.assertEqual(results, {(side, role): 'succeeded'
                                  for side in SIDES for role in ('commander', *UNIT_ROLES)})
        queued = [entry for side in SIDES for entry in planned['tasks'][side]]
        self.assertCountEqual([entry['unit_id'] for entry in queued], list(positions))
        self.assertTrue(all(entry['status'] == 'queued' and entry['order']['action'] == 'wait' for entry in queued))

        settled = step(planned, WaitOnlyGeometry())
        completed = [entry for side in SIDES for entry in settled['tasks'][side]]
        self.assertCountEqual([entry['task_id'] for entry in completed], [entry['task_id'] for entry in queued])
        self.assertTrue(all(entry['status'] == 'completed' and entry['completed_step'] == 1 for entry in completed))
        self.assertEqual({unit['unit_id']: unit['position'] for unit in settled['units']}, positions)
        print('\n隔离地图自检通过：8 个角色返回，6 个测试单位完成待命，位置保持原样。', flush=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
