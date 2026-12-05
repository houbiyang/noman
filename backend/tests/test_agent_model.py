"""验证官方兼容消息协议的工具续轮，不联网、不使用真实模型密钥。"""

from copy import deepcopy
from io import BytesIO
import json
import unittest
from urllib.error import URLError
from unittest.mock import patch

from backend.agent_contracts import AgentConfiguration, AgentReport
from backend.agent_model import MessageModel
from backend.runtime import ServiceError


class AgentModelTests(unittest.TestCase):
    """从下一轮实际消息与公开结果验证协议，避免推理上下文丢失或外泄。"""

    def test_prompt_explains_action_constraints_missing_from_json_schema(self):
        """模型须获得动作互斥条件，不能仅依赖未包含校验器逻辑的 JSON Schema。"""
        model = MessageModel(AgentConfiguration())
        toolset = type('EmptyTools', (), {'schemas': []})()
        response = dict(content=json.dumps(dict(summary='约束提示验证', suggested_tasks=[])))
        with patch.object(model, 'complete', return_value=(response, {})) as complete:
            model.analyze('recon', {}, toolset, AgentReport, lambda: None)
        instructions = complete.call_args.args[0][0]['content']
        self.assertIn('move 的 position 与 target_point_id 必须且只能填写一个', instructions)
        self.assertIn('observe、capture、hold、resupply、wait 均不得填写 position', instructions)
        self.assertIn('capture、hold 必须填写 target_point_id', instructions)
        self.assertIn('resupply 必须填写 target_unit_id', instructions)
        self.assertIn('hold、wait 的 duration_steps 不得超过 timeout_steps', instructions)

    def test_tool_round_preserves_reasoning_without_publishing_it(self):
        """工具调用历史须带回原始推理字段，公开报告与工具记录不包含该字段。"""
        configuration = AgentConfiguration()
        model = MessageModel(configuration)
        requests = []
        responses = [
            (dict(content=None, reasoning_content='测试专用续轮上下文', tool_calls=[dict(id='tool-1', type='function',
                function=dict(name='read_state', arguments='{}'))]), dict(total_tokens=5)),
            (dict(content=json.dumps(dict(summary='测试结构化报告', suggested_tasks=[]))), dict(total_tokens=7)),
        ]

        class ToolFixture:
            """只返回测试状态，不访问沙盘或外部服务。"""

            schemas = [dict(type='function', function=dict(name='read_state', parameters=dict(type='object', properties={})))]

            def call(self, name, arguments):
                """验证模型工具参数并返回稳定夹具。"""
                self_test.assertEqual((name, arguments), ('read_state', {}))
                return dict(source='test_fixture')

        def complete(messages, tools, remaining_tokens=None):
            """保留每轮发送时的消息快照，避免后续列表修改影响断言。"""
            requests.append(deepcopy(messages))
            return responses[len(requests) - 1]

        self_test = self
        with patch.object(model, 'complete', side_effect=complete):
            result = model.analyze('recon', dict(source='test_fixture'), ToolFixture(), AgentReport, lambda: None)
        assistant_message = next(message for message in requests[1] if message['role'] == 'assistant')
        self.assertEqual(assistant_message['reasoning_content'], '测试专用续轮上下文')
        self.assertEqual(result['usage']['total_tokens'], 12)
        self.assertNotIn('测试专用续轮上下文', json.dumps(result, ensure_ascii=False))

    def test_invalid_task_is_corrected_within_existing_call_budget(self):
        """将契约错误反馈给模型修正，保留思考续轮字段并累计两次用量。"""
        model = MessageModel(AgentConfiguration())
        invalid = dict(summary='非法观察坐标', suggested_tasks=[dict(task_id='observe-test',
            unit_id='R-U01', action='observe', position=dict(x='25', y='44'))])
        valid = dict(summary='原地观察', suggested_tasks=[dict(task_id='observe-test',
            unit_id='R-U01', action='observe')])
        responses = [(dict(content=json.dumps(invalid), reasoning_content='隔离测试思考'), dict(total_tokens=11)),
                     (dict(content=json.dumps(valid)), dict(total_tokens=7))]
        toolset = type('EmptyTools', (), {'schemas': []})()
        with patch.object(model, 'complete', side_effect=responses) as complete:
            result = model.analyze('recon', {}, toolset, AgentReport, lambda: None)
        self.assertEqual(result['model_calls'], 2)
        self.assertEqual(result['usage']['total_tokens'], 18)
        self.assertNotIn('position', result['output']['suggested_tasks'][0])
        messages = complete.call_args.args[0]
        self.assertEqual(messages[-2]['reasoning_content'], '隔离测试思考')
        self.assertIn('suggested_tasks.0', messages[-1]['content'])
        self.assertIn('只有移动动作接受目标坐标', messages[-1]['content'])
        self.assertNotIn('隔离测试思考', json.dumps(result, ensure_ascii=False))

    def test_invalid_output_stops_at_existing_model_call_limit(self):
        """修正失败后按配置停止，不越过次数预算，也不产生可采用输出。"""
        configuration = AgentConfiguration()
        configuration.recon.max_model_calls = 2
        model = MessageModel(configuration)
        toolset = type('EmptyTools', (), {'schemas': []})()
        with patch.object(model, 'complete', return_value=(dict(content='{}'), {})) as complete:
            with self.assertRaises(ServiceError) as caught:
                model.analyze('recon', {}, toolset, AgentReport, lambda: None)
        self.assertEqual(caught.exception.code, 'MODEL_OUTPUT_INVALID')
        self.assertEqual(complete.call_count, 2)

    def test_official_reasoning_parameters_are_sent_without_fixed_temperature(self):
        """Kimi 类接口可使用完成 token 参数并省略固定采样温度，既有接口仍保留默认参数。"""
        for official in (False, True):
            with self.subTest(official=official):
                configuration = AgentConfiguration()
                configuration.model.enabled = True
                configuration.model.base_url = 'http://127.0.0.1:1/v1'
                configuration.model.model = 'explicit-test-fixture'
                if official:
                    configuration.model.temperature = None
                    configuration.model.output_token_parameter = 'max_completion_tokens'
                    configuration.model.reasoning_effort = 'low'
                response = dict(choices=[dict(message=dict(content='{}'), finish_reason='stop')])
                with patch('backend.agent_model.build_opener') as opener:
                    opener.return_value.open.return_value = BytesIO(json.dumps(response).encode('utf-8'))
                    MessageModel(configuration).complete([dict(role='user', content='测试')], [])
                payload = json.loads(opener.return_value.open.call_args.args[0].data)
                if official:
                    self.assertNotIn('temperature', payload)
                    self.assertNotIn('max_tokens', payload)
                    self.assertEqual(payload['max_completion_tokens'], 2048)
                    self.assertEqual(payload['reasoning_effort'], 'low')
                else:
                    self.assertEqual(payload['temperature'], 0.2)
                    self.assertEqual(payload['max_tokens'], 2048)
                    self.assertNotIn('reasoning_effort', payload)

    def test_direct_api_key_is_used_without_environment_variable(self):
        """直接填写的密钥可以完成连接，不要求同名环境变量存在。"""
        configuration = AgentConfiguration()
        configuration.model.enabled = True
        configuration.model.base_url = 'https://api.deepseek.com'
        configuration.model.model = 'explicit-test-fixture'
        configuration.model.api_key = 'direct-test-secret'
        response = dict(choices=[dict(message=dict(content='{}'), finish_reason='stop')])
        with patch.dict('os.environ', {}, clear=True), patch('backend.agent_model.build_opener') as opener:
            opener.return_value.open.return_value = BytesIO(json.dumps(response).encode('utf-8'))
            MessageModel(configuration).complete([dict(role='user', content='测试')], [])
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.headers['Authorization'], 'Bearer direct-test-secret')

    def test_truncated_response_is_reported_as_budget_failure(self):
        """模型耗尽输出上限时明确报错，不把半个结构化对象当作可采用结果。"""
        configuration = AgentConfiguration()
        configuration.model.enabled = True
        configuration.model.base_url = 'http://127.0.0.1:1/v1'
        configuration.model.model = 'explicit-test-fixture'
        response = dict(choices=[dict(message=dict(content='{'), finish_reason='length')], usage=dict(total_tokens=2100))
        with patch('backend.agent_model.build_opener') as opener:
            opener.return_value.open.return_value = BytesIO(json.dumps(response).encode('utf-8'))
            with self.assertRaises(ServiceError) as caught:
                MessageModel(configuration).complete([dict(role='user', content='测试')], [])
        self.assertEqual(caught.exception.code, 'MODEL_OUTPUT_TRUNCATED')
        self.assertEqual(caught.exception.usage, dict(total_tokens=2100))
        self.assertIs(caught.exception.has_output_text, True)

    def test_request_failure_explains_timeout_and_network_failure(self):
        """模型请求失败时区分超时与网络连接失败，且不暴露底层异常正文。"""
        configuration = AgentConfiguration()
        configuration.model.enabled = True
        configuration.model.base_url = 'http://127.0.0.1:1/v1'
        configuration.model.model = 'explicit-test-fixture'
        for failure, expected in ((TimeoutError('private timeout'), 'MODEL_TIMEOUT'),
                                  (URLError(TimeoutError('private timeout')), 'MODEL_TIMEOUT'),
                                  (URLError('private network detail'), 'MODEL_NETWORK_ERROR')):
            with self.subTest(expected=expected), patch('backend.agent_model.build_opener') as opener:
                opener.return_value.open.side_effect = failure
                with self.assertRaises(ServiceError) as caught:
                    MessageModel(configuration).complete([dict(role='user', content='测试')], [])
            self.assertEqual(caught.exception.code, expected)
            opener.return_value.open.assert_called_once()
            self.assertNotIn('private', caught.exception.message)

    def test_deepseek_final_round_requests_json_without_changing_tool_protocol(self):
        """DeepSeek 最终输出启用 JSON 模式，工具续轮和其他兼容接口保持原协议。"""
        tool_schema = dict(type='function', function=dict(name='read_state',
            parameters=dict(type='object', properties={})))
        for endpoint, tools in (('https://api.deepseek.com', []),
                                ('https://api.deepseek.com/v1', [tool_schema]),
                                ('http://127.0.0.1:1/v1', [])):
            with self.subTest(endpoint=endpoint, tools=bool(tools)):
                configuration = AgentConfiguration()
                configuration.model.enabled = True
                configuration.model.base_url = endpoint
                configuration.model.model = 'explicit-test-fixture'
                configuration.model.credential_ref = 'DEEPSEEK_API_KEY' if endpoint.startswith('https:') else ''
                response = dict(choices=[dict(message=dict(content='{}'), finish_reason='stop')])
                with patch.dict('os.environ', {'DEEPSEEK_API_KEY': 'test-only-placeholder'}), patch('backend.agent_model.build_opener') as opener:
                    opener.return_value.open.return_value = BytesIO(json.dumps(response).encode('utf-8'))
                    MessageModel(configuration).complete([dict(role='user', content='仅返回 JSON 对象')], tools)
                payload = json.loads(opener.return_value.open.call_args.args[0].data)
                if endpoint == 'https://api.deepseek.com':
                    self.assertEqual(payload['response_format'], dict(type='json_object'))
                else:
                    self.assertNotIn('response_format', payload)


if __name__ == '__main__':
    unittest.main()
