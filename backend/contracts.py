"""现有 Unity 功能对应的严格输入契约；演示扩展不授予正式作战能力。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, model_validator


Role = Literal["host", "red", "blue"]
Side = Literal["red", "blue"]
UnitType = Literal["recon", "ground", "support"]
TaskType = Literal["patrol", "escort", "protect", "evacuate"]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class StrictModel(BaseModel):
    """拒绝客户端提交未声明字段。"""

    model_config = ConfigDict(extra="forbid")


class CreateGame(StrictModel):
    """创建本机对局外壳；选择总册时先准备，正式执行仍须通过地图发布校验。"""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    task_type: TaskType = "patrol"
    is_demo: StrictBool
    spatial_test: StrictBool = False
    unit_interactions: StrictBool = False
    victory_mode: Literal["none", "war_goals", "qinglan_control"] = "none"
    ruleset: Literal['qinglan-fivepoint-custom-v1.1'] | None = None
    manual_battle: StrictBool = False
    scenario_version_id: UUID | None = None
    rule_version_id: UUID | None = None


class SessionRequest(StrictModel):
    """由独立引导权限签发一个席位，不一次返回三方凭据。"""

    role: Role


class StateContext(StrictModel):
    """签名上下文只表达依据，不代替 Bearer 身份。"""

    game_id: UUID
    branch_id: UUID
    snapshot_id: UUID
    context_token: str = Field(min_length=1, max_length=4096)


class CommandRequest(StrictModel):
    """统一变更入口；载荷再按类型进行严格验证。"""

    context: StateContext
    command_type: str = Field(min_length=1, max_length=60)
    payload: dict


class EmptyPayload(StrictModel):
    """无业务参数的命令。"""


class ArmyQuantities(StrictModel):
    """演示配置的数量限制来自现有 Unity，不能充当正式兵力上限。"""

    recon: StrictInt = Field(ge=1, le=10)
    ground: StrictInt = Field(ge=1, le=10)
    support: StrictInt = Field(ge=1, le=10)


class ConfigureArmy(StrictModel):
    """完整替换本方演示编制数量。"""

    side: Side
    quantities: ArmyQuantities


class Position(StrictModel):
    """固定演示业务坐标，以十进制字符串传递。"""

    x: str = Field(min_length=1, max_length=32)
    y: str = Field(min_length=1, max_length=32)
    coordinate_system_id: Literal["unity-demo-120x80-v1"] = "unity-demo-120x80-v1"


class DeployArmy(StrictModel):
    """重布置本方某类演示单位，不作为正式兵营部署协议。"""

    side: Side
    unit_type: UnitType
    quantity: StrictInt = Field(ge=1, le=10)
    position: Position


class SpawnFromBarracks(StrictModel):
    """准备阶段从本方指定兵种兵营新增测试单位。"""

    side: Side
    unit_type: UnitType
    quantity: StrictInt = Field(ge=1, le=10)


class MoveUnit(StrictModel):
    """记录现有演示的机动目标，不接收坐标以外的权威能力字段。"""

    unit_id: str = Field(min_length=1, max_length=40)
    position: Position


class MovementOrder(StrictModel):
    """按版本化测试规则安排移动；部署试走使用独立资源和推进入口。"""

    unit_id: str = Field(min_length=1, max_length=40)
    mode: Literal["move", "fast_move", "reverse_move", "stop_move", "return_to_barracks", "reset_test_energy",
                  "deploy_start", "transfer_test_energy"] = "move"
    position: Position | None = None
    waypoints: list[Position] = Field(default_factory=list, max_length=7)
    formation: StrictBool = False
    target_unit_id: str | None = Field(default=None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def validate_test_transfer(self):
        """限定测试能源交接仅接收两个单位编号。"""
        if self.mode == "transfer_test_energy":
            if not self.target_unit_id or self.position or self.waypoints or self.formation:
                raise ValueError("测试能源交接只接受供方和接收单位编号")
        elif self.target_unit_id is not None:
            raise ValueError("只有测试能源交接可以指定接收单位")
        return self


class DeploymentMovementStep(StrictModel):
    """仅推进指定单位的部署试走，不推进对局时钟或消耗正式能源。"""

    unit_id: str = Field(min_length=1, max_length=40)
    formation: StrictBool = False


class PlaceBarracks(StrictModel):
    """保存本方指定兵种的兵营位置，已有单位保持原位置。"""

    side: Side
    unit_type: UnitType
    position: Position


class DeleteUnit(StrictModel):
    """仅删除当前席位有权管理的单个单位。"""

    unit_id: str = Field(min_length=1, max_length=40)


class TestPreparation(StrictModel):
    """整体配置测试兵营和三类单位；空位置表示撤销兵营。"""

    side: Side
    position: Position | None = None
    quantities: ArmyQuantities
    preview_token: str | None = Field(default=None, max_length=4096)


class PreparationPreview(StrictModel):
    """绑定当前上下文的测试准备预览。"""

    context: StateContext
    preparation: TestPreparation


class ReadyPayload(StrictModel):
    """本方准备状态。"""

    ready: StrictBool


class TaskPayload(StrictModel):
    """主持人在准备阶段选择既有四类任务模板。"""

    task_type: TaskType


class DemoPlanChanges(StrictModel):
    """映射现有 Unity 文本分工的演示契约，与正式结构化动作分开。"""

    priority: ShortText | None = None
    recon_assignment: ShortText | None = None
    ground_assignment: ShortText | None = None
    support_assignment: ShortText | None = None
    resource_limit: StrictInt | None = Field(default=None, ge=0, le=20)


class ReviewProposal(StrictModel):
    """本方建议的唯一最终处理。"""

    proposal_id: UUID
    decision: Literal["approve", "modify_approve", "reject"]
    changes: DemoPlanChanges = Field(default_factory=DemoPlanChanges)


class Condition(StrictModel):
    """四类现有事件；当前后端只登记其演示事实。"""

    condition_type: Literal["equipment_fault", "communication_outage", "weather_change", "task_change"]
    target_unit_id: str = Field(min_length=1, max_length=40)


class ConditionPreview(StrictModel):
    """预览绑定当前会话、输入与上下文。"""

    context: StateContext
    condition: Condition


class TriggerCondition(StrictModel):
    """只能采用同输入且未过期的预览。"""

    condition: Condition
    preview_token: str = Field(min_length=1, max_length=4096)


class SavePayload(StrictModel):
    """多个独立手动存档，不按名称覆盖。"""

    display_name: str | None = Field(default=None, max_length=80)


class ArchivePayload(StrictModel):
    """档案名称不得为空白；省略时由服务端生成。"""

    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] | None = None


class RestorePayload(StrictModel):
    """读档仅引用后端已提交的存档标识。"""

    save_id: UUID


class ExitPayload(SavePayload):
    """退出前必须先暂停，保存失败不能回报退出成功。"""

    choice: Literal["save_and_exit", "without_save"]


class GoalDecision(StrictModel):
    """每阶段六个稳定目标，各方完成与否独立登记，不等同任意击杀。"""
    goal_id: Literal["capture-1", "capture-2", "capture-3", "destroy-1", "destroy-2", "destroy-3"]
    red_completed: StrictBool
    blue_completed: StrictBool
    evidence: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class SettleGoalStage(StrictModel):
    stage: StrictInt = Field(ge=1, le=3)
    goals: list[GoalDecision] = Field(min_length=6, max_length=6)
    evidence: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class FivepointPosition(StrictModel):
    """五点规则米制坐标，明确绑定支撑层，不复用显示偏移。"""

    xy: tuple[Annotated[float, Field(ge=0, le=12000, allow_inf_nan=False)],
              Annotated[float, Field(ge=0, le=12000, allow_inf_nan=False)]]
    layer: str = Field(min_length=1, max_length=80)


class FivepointTargetArea(StrictModel):
    """固定中心、支撑层和半径的选敌授权，不扩大射手自身射程。"""

    center: FivepointPosition
    radius: Annotated[float, Field(gt=0, le=12000, allow_inf_nan=False)]


class FivepointOrder(StrictModel):
    """仅允许已实现动作字段，具体兵种、服务互斥与时刻由执行器检查。"""

    action: Literal["wait", "move", "attack", "move_attack", "takeoff", "land", "service", "camp", "observe", "capture", "hold", "patrol"]
    destination: FivepointPosition | None = None
    waypoints: list[FivepointPosition] | None = Field(default=None, min_length=2, max_length=100)
    target_id: str | None = Field(default=None, min_length=1, max_length=40)
    target_area: FivepointTargetArea | None = None
    category: Literal["energy", "ammo", "hp"] | None = None
    amount: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    balance: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    camp_id: str | None = Field(default=None, min_length=1, max_length=80)
    balances: dict[str, Annotated[float, Field(ge=0, allow_inf_nan=False)]] | None = None


class FivepointBranch(StrictModel):
    """单位预授权补给序列；每步检查条件，禁止分支增加推理轮。"""

    condition: Literal['low_energy', 'ammo_empty']
    orders: list[FivepointOrder] = Field(min_length=1, max_length=20)


class FivepointTask(StrictModel):
    """单个有完成条件和前置依赖的五点任务，不接收完成状态或得分。"""

    task_id: str = Field(min_length=1, max_length=80)
    unit_id: str = Field(min_length=1, max_length=40)
    order: FivepointOrder
    depends_on: list[str] = Field(default_factory=list, max_length=1000)
    duration_steps: StrictInt | None = Field(default=None, ge=1, le=720)
    deadline_second: StrictInt | None = Field(default=None, ge=5, le=3600, multiple_of=5)
    target_point_id: str | None = Field(default=None, min_length=1, max_length=80)
    branches: list[FivepointBranch] = Field(default_factory=list, max_length=2)


class FivepointPointCommand(StrictModel):
    """玩家为本方出场单位填写的一条公开据点指令。"""

    unit_id: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=300)


class SubmitFivepointPlan(StrictModel):
    """同一共同规划边界的本方方案；空动作字典是显式待命方案。"""

    expected_step: StrictInt = Field(ge=0, le=708, multiple_of=12)
    decision: Literal["adopt", "reject"] = "adopt"
    use_candidate: StrictBool = False
    cancel_task_ids: list[str] = Field(default_factory=list, max_length=1000)
    orders: dict[str, FivepointOrder] = Field(default_factory=dict, max_length=1000)
    tasks: list[FivepointTask] | None = Field(default=None, max_length=1000)
    point_commands: list[FivepointPointCommand] | None = Field(default=None, min_length=1, max_length=1000)


class EnableFivepoint(StrictModel):
    """准备阶段冻结操作模式，默认保留本方人工确认。"""

    control_mode: Literal['manual', 'auto'] = 'manual'
    persistent_tasks: StrictBool = False
    preflight_token: str | None = Field(default=None, min_length=1, max_length=2048)


class FivepointPlanningRequest(StrictModel):
    """主持人启动共同计算；播放位置只用于背压，不能写入战斗时钟。"""

    context: StateContext
    played_second: StrictInt = Field(default=0, ge=0, le=3600, multiple_of=5)


class UnitOrder(StrictModel):
    unit_id: ShortText
    life_id: ShortText
    action: Literal["recon", "attack", "resupply", "repair", "dock", "barracks", "stop"]
    target_id: ShortText | None = None
    target_life_id: ShortText | None = None
    position: Position | None = None
    resource: Literal["energy", "ammo"] = "energy"


PAYLOAD_MODELS = {
    "enable_fivepoint": EnableFivepoint, "submit_fivepoint_plan": SubmitFivepointPlan,
    "retry_fivepoint_planning": EmptyPayload, "abort_fivepoint": EmptyPayload,
    "unit_order": UnitOrder, "enable_unit_interactions": EmptyPayload,
    "movement_order": MovementOrder, "advance_deployment_movement": DeploymentMovementStep,
    "place_barracks": PlaceBarracks, "spawn_from_barracks": SpawnFromBarracks, "delete_unit": DeleteUnit,
    "settle_goal_stage": SettleGoalStage, "surrender": EmptyPayload, "archive_match": ArchivePayload,
    "set_preparation": TestPreparation,
    "configure_army": ConfigureArmy, "deploy_army": DeployArmy, "move_unit": MoveUnit,
    "set_ready": ReadyPayload, "set_tasks": TaskPayload, "review_proposal": ReviewProposal,
    "trigger_condition": TriggerCondition, "create_save": SavePayload, "restore_save": RestorePayload,
    "complete_exit": ExitPayload,
    **{name: EmptyPayload for name in ("start_game", "pause", "continue", "advance_step", "begin_exit", "reload_demo_plan")},
}


class KnowledgeQuery(StrictModel):
    """只允许问题与明确版本；禁止注入阵营、地址、历史和世界状态。"""

    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=2000)]
    knowledge_version: Annotated[str, StringConstraints(pattern=r"^(?:conquest-v1-[0-9]{8}(?:-[a-z0-9-]+)?|qinglan-fivepoint-custom-v1\.1)$", max_length=100)]
