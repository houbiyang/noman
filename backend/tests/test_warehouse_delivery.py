"""验证独立配送测试的派车契约、库存守恒及回执记录。"""

import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from backend.agent_contracts import AgentPolicy
from backend.runtime import ServiceError
from backend.warehouse_delivery import record_delivery, run_delivery


class WarehouseDeliveryTests(unittest.TestCase):
    """固定模型响应，单独检查执行器与库存账本。"""

    def execute(self, order):
        """让配送执行器读取一条指定的模型回执。"""
        model = Mock()
        model.complete.return_value = ({'content': json.dumps(order, ensure_ascii=False)}, {})
        return run_delivery(model, AgentPolicy(), '从 A 仓向 B 仓配送饮用水')

    def test_delivery_and_receipt(self):
        """实际入库等于出库，保存后的记录可按编号核对。"""
        result = self.execute(dict(action='deliver', vehicle='配送车01', boxes=3))
        self.assertEqual((result['status'], result['source_after'], result['destination_after']), ('已完成', 9, 3))
        with TemporaryDirectory() as folder:
            path = Path(folder)
            run_id = record_delivery(path, '本地测试', '配送三箱饮用水', result)
            connection = sqlite3.connect(path / 'warehouse-deliveries.sqlite3')
            try:
                saved = connection.execute('SELECT receipt FROM deliveries WHERE run_id=?', (run_id,)).fetchone()
                self.assertEqual(json.loads(saved[0]), result)
            finally:
                connection.close()

    def test_capacity_and_stock(self):
        """量大于运力及库存时保留申请量，库存只按实交数量变化。"""
        result = self.execute(dict(action='deliver', vehicle='配送车02', boxes=15))
        self.assertEqual((result['status'], result['requested'], result['delivered']), ('部分完成', 15, 8))
        self.assertEqual(result['source_after'] + result['destination_after'], 12)

    def test_invalid_orders(self):
        """拒收无效派车指令，也保留智能体拒单的原因。"""
        for order, code in [
            (dict(action='deliver', vehicle='未知车辆', boxes=3), 'DELIVERY_ORDER_INVALID'),
            (dict(action='deliver', vehicle='配送车01', boxes=-1), 'DELIVERY_ORDER_INVALID'),
            (dict(action='deliver', vehicle='配送车01', boxes=3, delivered=3), 'DELIVERY_ORDER_INVALID'),
            (dict(action='decline', reason='请指定箱数'), 'DELIVERY_DECLINED'),
        ]:
            with self.subTest(order=order), self.assertRaises(ServiceError) as caught:
                self.execute(order)
            self.assertEqual(caught.exception.code, code)
