"""在独立的双仓场景中运行一笔饮用水配送测试，并保存实际库存回执。"""

import sqlite3
from contextlib import closing
from typing import Literal
from uuid import uuid4

from pydantic import Field, TypeAdapter, ValidationError

from backend.contracts import StrictModel
from backend.runtime import ServiceError, canonical


class DeliveryRequest(StrictModel):
    """输入当前席位的中文配送任务。"""

    task: str = Field(min_length=1, max_length=300)


class Dispatch(StrictModel):
    """支援角色可以选择配送车和申请数量，库存由执行器维护。"""

    action: Literal['deliver']
    vehicle: Literal['配送车01', '配送车02']
    boxes: int = Field(gt=0, le=100000, strict=True)


class Decline(StrictModel):
    """任务不完整或与配送场景不符时给出具体原因。"""

    action: Literal['decline']
    reason: str = Field(min_length=1, max_length=160)


ORDER = TypeAdapter(Dispatch | Decline)
CAPACITIES = {'配送车01': 4, '配送车02': 8}
STARTING_STOCK = 12


def run_delivery(model, policy, task):
    """用本方支援策略选车，按单车单趟容量实际装车、卸货并核对库存。"""
    if not task.strip():
        raise ServiceError(422, 'DELIVERY_EMPTY', '请输入配送任务')
    instruction = ('你是当前席位的支援智能体，负责独立仓储测试。A仓发货、B仓收货，货物只有饮用水。'
                   '每单只能派一辆车行驶一趟。按用户原始申请箱数派车，即使超出库存或载重也不要改写申请量。'
                   '在满足要求的车辆中优先选小车，装不下时选择容量最大的车。'
                   '数量须明确为正整数。无关任务、其他货物、反向运输或信息不足时选择decline。'
                   '仅返回符合此结构的JSON：' + canonical(ORDER.json_schema()))
    message, _ = model.complete([dict(role='system', content=instruction),
                                 dict(role='user', content=canonical(dict(task=task, support_policy=policy.model_dump(),
                                                                          vehicle_capacity=CAPACITIES,
                                                                          available_boxes=STARTING_STOCK)))], [])
    try:
        order = ORDER.validate_json(message.get('content') or '')
    except (TypeError, ValidationError) as error:
        raise ServiceError(502, 'DELIVERY_ORDER_INVALID', '支援智能体返回的派车指令无效，未执行配送') from error
    if isinstance(order, Decline):
        raise ServiceError(422, 'DELIVERY_DECLINED', order.reason)

    inventory = {'A': STARTING_STOCK, 'B': 0}
    before = inventory.copy()
    load = min(order.boxes, inventory['A'], CAPACITIES[order.vehicle])
    inventory['A'] -= load
    inventory['B'] += load
    delivered = inventory['B'] - before['B']
    reasons = []
    if order.boxes > before['A']:
        reasons.append('发货仓库存不足')
    if order.boxes > CAPACITIES[order.vehicle]:
        reasons.append('所选车辆单趟载重不足')
    return dict(status='已完成' if delivered == order.boxes else '部分完成', vehicle=order.vehicle,
                requested=order.boxes, delivered=delivered, reason='，'.join(reasons),
                source_before=before['A'], source_after=inventory['A'],
                destination_before=before['B'], destination_after=inventory['B'])


def record_delivery(directory, game_id, task, receipt):
    """在独立的本机测试账本中提交整笔回执，写入成功后返回记录编号。"""
    run_id = str(uuid4())
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / 'warehouse-deliveries.sqlite3')) as connection, connection:
        connection.execute('CREATE TABLE IF NOT EXISTS deliveries (run_id TEXT PRIMARY KEY, game_id TEXT NOT NULL, '
                           'task TEXT NOT NULL, receipt TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)')
        connection.execute('INSERT INTO deliveries(run_id, game_id, task, receipt) VALUES (?, ?, ?, ?)',
                           (run_id, game_id, task, canonical(receipt)))
    return run_id
