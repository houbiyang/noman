"""五点存档时间编号沿用五秒单位，规则结算间隔由对局冻结的切换点决定。"""

from backend.fivepoint_parameters import STEP_SECONDS


SETTLEMENT_SECONDS = 10


def step_span(core, step=None):
    """返回从指定已提交时刻到下一结算时刻跨过的存档编号数。"""
    origin = core['frozen'].get('ten_second_from_step')
    current = core['step'] if step is None else step
    return SETTLEMENT_SECONDS // STEP_SECONDS if origin is not None and current >= origin else 1


def next_step(core):
    """取得下一个真实结算帧的存档编号。"""
    return core['step'] + step_span(core)
