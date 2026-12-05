"""五点自动对抗的模型消息契约，独立于存档和界面投影。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.agent_contracts import AgentPolicy
from backend.contracts import FivepointBranch, FivepointOrder, FivepointTask, StrictModel


class SupplyRequest(StrictModel):
    """只传递请求单位和资源类别。"""

    unit_id: str
    category: Literal['energy', 'hp', 'ammo']


class TaskReport(StrictModel):
    """保障与指挥的输出。"""

    tasks: list[FivepointTask] = Field(max_length=1000)


class RequestingReport(TaskReport):
    """侦察与坦克的输出，空请求也必须显式提交。"""

    supply_requests: list[SupplyRequest]


class RequestReply(SupplyRequest):
    """每个请求对应一个建议服务任务，或一个有限枚举的暂缓原因。"""

    status: Literal['proposed', 'deferred', 'unavailable']
    task_id: str | None


class SupportReport(TaskReport):
    request_responses: list[RequestReply]


class ProposalRef(StrictModel):
    """按原组与任务编号准确引用已经通过格式校验的建议。"""

    from_group: Literal['recon', 'ground', 'support']
    task_id: str


class CommanderReport(StrictModel):
    tasks: list[ProposalRef | FivepointTask] = Field(max_length=1000)


class ObservationReceipt(StrictModel):
    unit_id: str
    observing: bool
    contact_count: int


class TaskReceipt(StrictModel):
    task_id: str
    unit_id: str
    status: str
    reason: str | None
    action: str
    target_point_id: str | None
    position_changed_since_dispatch: bool | None
    at_destination: bool | None


class GroupFacts(StrictModel):
    observations: list[ObservationReceipt]
    receipts: list[TaskReceipt]


class RequestsByGroup(StrictModel):
    """始终保留两个上报组的独立请求列表。"""

    recon: list[SupplyRequest]
    ground: list[SupplyRequest]


class ReportsByGroup(StrictModel):
    """指挥接收的三个已校验报告中的任务列表。"""

    recon: list[FivepointTask]
    ground: list[FivepointTask]
    support: list[FivepointTask]


Number = int | float | str


class Position(BaseModel):
    """保留规则原始坐标精度及所属图层。"""

    xy: list[Number] = Field(min_length=2, max_length=2)
    layer: str


class Resources(BaseModel):
    energy: Number
    ammo: Number
    material: Number


class VisibleUnit(BaseModel):
    unit_id: str
    unit_type: str
    position: Position
    hp: Number


class OwnUnit(VisibleUnit):
    side: str
    energy: Number
    ammo: Number
    cargo: Resources
    flight: str
    retired: str | None


class Contact(VisibleUnit):
    observed_second: int


class Point(Position):
    point_id: str
    owner: str | None
    name: str | None = None
    radius_m: Number | None = None
    candidate: str | None = None
    progress: Number | None = None


class Camp(BaseModel):
    camp_id: str
    unit_type: str
    side: str
    position: Position


class Baseline(Resources):
    count: int
    value: Number


class Score(BaseModel):
    control: Number
    destruction: Number
    resources: Resources
    resource: Number
    total: Number


class PreviousOrder(FivepointOrder):
    """执行引擎会把剩余额写成分数字符串，已完成时可为零。"""

    amount: Number | None = None


class PreviousBranch(FivepointBranch):
    """历史分支中的动作也使用结算后的只读值。"""

    orders: list[PreviousOrder]


class PreviousTask(FivepointTask):
    """读取已执行任务，筛除仅供引擎推进使用的内部状态。"""

    model_config = ConfigDict(extra='ignore')
    order: PreviousOrder
    branches: list[PreviousBranch] = Field(default_factory=list)
    status: str
    reason: str | None = None


class RoundView(StrictModel):
    """共同轮固定的本方视图字段，记录集合沿用规则引擎的席位投影。"""

    step: int
    second: int
    phase: str
    rule_version: str
    units: list[OwnUnit]
    contacts: list[Contact]
    history: dict[str, Contact]
    points: list[Point]
    camps: list[Camp]
    baselines: dict[Literal['red', 'blue'], Baseline]
    own_tasks: list[PreviousTask]
    public_control: dict[Literal['red', 'blue'], Number]
    own_score: Score
    own_resources: Resources


class GroupInput(StrictModel):
    """每次调用均提供同一组公共字段，包括首次调用的空纠错信息。"""

    view: RoundView
    policy: AgentPolicy
    format_error: str | None
    round_number: int
    remaining_seconds: int


class RequestingInput(GroupInput):
    """侦察和坦克只接收本组允许上报的请求选项。"""

    role: Literal['recon', 'ground']
    eligible_requests: list[SupplyRequest]
    feedback: GroupFacts


class SupportInput(GroupInput):
    """保障接收已校验的两组请求。"""

    role: Literal['support']
    supply_requests: RequestsByGroup
    feedback: GroupFacts


class CommanderInput(GroupInput):
    """指挥接收三个组的报告以及两组请求。"""

    role: Literal['commander']
    reports: ReportsByGroup
    supply_requests: RequestsByGroup
    feedback: dict[Literal['recon', 'ground', 'support'], GroupFacts]
    request_responses: list[RequestReply]
