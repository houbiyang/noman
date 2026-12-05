"""现有 Unity 演示功能的 HTTP 入口，默认只监听本机。"""

from asyncio import timeout
from contextlib import asynccontextmanager
import argparse
import logging
from multiprocessing import get_context
from threading import Event, Thread
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Request, Path
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
import psycopg
import uvicorn

from backend.contracts import CommandRequest, ConditionPreview, CreateGame, SessionRequest, PreparationPreview, KnowledgeQuery
from backend.knowledge import KnowledgeGateway
from backend.retrieval_models import RetrievalModels
from backend.demo_domain import map_manifest
from backend.runtime import Settings, ServiceError, initialize_runtime
from backend.service import SandboxService
from backend.agent_contracts import AgentConfiguration, AgentRunRequest, ModelConnectionTest, ModelCredentialUpdate, RollCallRequest
from backend.warehouse_delivery import DeliveryRequest
from backend.map_point_game import MapPointGame, PointInput
from backend.agent_service import AgentCoordinator
from backend.agent_graph import AGENT_RUNTIME_REVISION
from backend.contracts import FivepointPlanningRequest
from backend.fivepoint_coordinator import FivepointCoordinator
from backend.fivepoint_round_worker import run_worker
from backend.battle_contracts import BattlePreflightRequest
from backend.battle_preflight import BattlePreflight
from backend.battle_execution import Executor
from backend.battle_map_adapter import ProductionGeometry


def create_app(settings: Settings, web_port: int = 18766) -> FastAPI:
    """以显式配置构造应用，导入不会建库、创建对局或启动线程。"""
    service = SandboxService(settings, battle_executor=Executor(ProductionGeometry()))
    agents = AgentCoordinator(service)
    point_game = MapPointGame(agents.config_root)
    fivepoint_planner = FivepointCoordinator(service)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        """启动既有节奏及独立轮次进程，关闭时停止接受新工作。"""
        stopped = Event()
        process_context = get_context('spawn')
        round_stopped = process_context.Event() if settings.scheduler_enabled else None
        round_notification = process_context.Event() if settings.scheduler_enabled else None
        application.state.fivepoint_round_notification = round_notification

        def playback():
            """每个节奏重新读取数据库，不缓存可写状态或旧控制依据。"""
            while not stopped.wait(settings.demo_tick_seconds):
                try:
                    fivepoint_planner.recover_expired()
                    service.tick()
                except (psycopg.Error, ServiceError) as error:
                    logging.getLogger(__name__).error("后台播放暂未提交：%s", type(error).__name__)

        worker = Thread(target=playback, name="sandbox-playback", daemon=True)
        round_worker = None
        if settings.scheduler_enabled:
            round_worker = process_context.Process(target=run_worker, args=(settings, round_stopped, round_notification),
                                                   name='sandbox-fivepoint-round', daemon=True)
            round_worker.start()
            worker.start()
        try:
            yield
        finally:
            stopped.set()
            if worker.is_alive():
                worker.join(timeout=1)
            if round_worker is not None:
                round_stopped.set()
                round_notification.set()
                await run_in_threadpool(round_worker.join, 2)
                if round_worker.is_alive():
                    round_worker.terminate()
                    await run_in_threadpool(round_worker.join, 2)

    app = FastAPI(title="穹图沙盘与多智能体后端", version="1.1.0", lifespan=lifespan,
                  description="演示与协同测试、持久化及角色隔离；模型按红蓝配置调用，正式交战尚未实现。")
    app.state.service = service
    app.state.agents = agents
    app.state.fivepoint_planner = fivepoint_planner
    app.state.knowledge = KnowledgeGateway()
    app.state.models = RetrievalModels()
    agents.models = app.state.models
    agents.knowledge = app.state.knowledge
    connection_run = str(uuid4())
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        """标记本次服务运行，拒绝旧工作台连接提交的请求。"""
        expected_run = request.headers.get("X-Qiongtu-Run")
        if expected_run is not None and expected_run != connection_run:
            response = JSONResponse(status_code=409, content=dict(error=dict(
                code="CONNECTION_RUN_CHANGED", message="程序已重启，请重新连接当前对局")))
        else:
            response = await call_next(request)
        response.headers["X-Qiongtu-Run"] = connection_run
        response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(CORSMiddleware, allow_origins=[f"http://127.0.0.1:{web_port}", f"http://localhost:{web_port}"],
                       allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Bootstrap-Key", "X-Qiongtu-Run"],
                       expose_headers=["X-Qiongtu-Run"])

    @app.get("/api/v1/connection-run")
    def current_connection_run():
        """供工作台在自动恢复席位之前检查服务是否重启。"""
        return dict(run_id=connection_run)

    @app.exception_handler(ServiceError)
    async def business_error(request: Request, error: ServiceError):
        return JSONResponse(status_code=error.status, content={"error": {"code": error.code, "message": error.message}})

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, error: RequestValidationError):
        return JSONResponse(status_code=422, content={"error": {"code": "INPUT_INVALID", "message": "参数类型、范围或字段不符合接口契约"}})

    @app.exception_handler(psycopg.Error)
    async def database_error(request: Request, error: psycopg.Error):
        logging.getLogger(__name__).error("数据库请求未完成：%s", type(error).__name__)
        return JSONResponse(status_code=503, content={"error": {"code": "DATABASE_UNAVAILABLE", "message": "数据库暂未完成请求，请按原请求键核对结果"}})

    def bearer(authorization: Annotated[str | None, Header()] = None) -> str:
        """只接受请求头中的席位令牌。"""
        if not authorization or not authorization.startswith("Bearer ") or not authorization[7:].strip():
            raise ServiceError(401, "SESSION_REQUIRED", "请提供有效席位 Bearer 凭据")
        return authorization[7:]

    def bootstrap(x_bootstrap_key: Annotated[str, Header()] = "") -> None:
        service.bootstrap(x_bootstrap_key)

    token = Annotated[str, Depends(bearer)]
    request_key = Annotated[UUID, Header(alias="Idempotency-Key")]

    @app.get("/api/v1/health")
    def health():
        result = service.health()
        result['agent_orchestration']['runtime_revision'] = AGENT_RUNTIME_REVISION
        return JSONResponse(status_code=200 if result["database_ready"] else 503, content=result)

    @app.get("/api/v1/bootstrap/games", dependencies=[Depends(bootstrap)])
    def bootstrap_history(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.history(offset=offset, limit=limit)

    @app.post("/api/v1/games", dependencies=[Depends(bootstrap)])
    def create_game(body: CreateGame, idempotency_key: request_key):
        result, replayed = service.create_game(body, idempotency_key)
        return JSONResponse(status_code=200 if replayed else 201, content=jsonable_encoder(dict(**result, replayed=replayed)))

    @app.get("/api/v1/game-creations/{creation_key}", dependencies=[Depends(bootstrap)])
    def creation(creation_key: UUID):
        return service.creation(creation_key)

    @app.post("/api/v1/bootstrap/games/{game_id}/sessions", dependencies=[Depends(bootstrap)])
    def issue_session(game_id: UUID, body: SessionRequest):
        return service.issue_session(str(game_id), body.role)

    @app.get("/api/v1/session")
    def current_session(access_token: token):
        return service.session(access_token)

    @app.delete("/api/v1/session")
    def revoke_session(access_token: token):
        return service.revoke_session(access_token)

    @app.get("/api/v1/games")
    def history(access_token: token, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.history(bearer=access_token, offset=offset, limit=limit)

    @app.get("/api/v1/maps/current")
    def current_map(access_token: token):
        service.session(access_token)
        return map_manifest()

    @app.post("/api/v1/games/{game_id}/knowledge/query")
    async def knowledge_query(game_id: UUID, body: KnowledgeQuery, access_token: token):
        # psycopg 为同步调用，在工作线程完成短事务，不阻塞异步事件循环。
        try:
            async with timeout(60):
                principal = await run_in_threadpool(service.knowledge_principal, str(game_id), access_token)
                configuration = await run_in_threadpool(agents.load_configuration, principal['side'])
                return await app.state.models.retrieve(principal, body.question, body.knowledge_version,
                                                       configuration, app.state.knowledge)
        except TimeoutError as error:
            raise ServiceError(504, "KNOWLEDGE_TIMEOUT", "知识检索整体超时") from error

    @app.get('/api/v1/games/{game_id}/battle/rounds')
    def battle_rounds(game_id: UUID, access_token: token):
        return service.battle_rounds(str(game_id), access_token)

    @app.get('/api/v1/games/{game_id}/battle/rounds/{round_number}')
    def battle_round(game_id: UUID, round_number: Annotated[int, Path(ge=1, le=60)], access_token: token):
        return service.battle_rounds(str(game_id), access_token, round_number)

    @app.post('/api/v1/games/{game_id}/battle/preflight')
    async def battle_preflight(game_id: UUID, body: BattlePreflightRequest, access_token: token):
        """只读双方开战检查；不启用、迁移或推进现有对局。"""
        return await BattlePreflight(service, agents, app.state.models).run(str(game_id), access_token, body)

    @app.get("/api/v1/games/{game_id}/view")
    def view(game_id: UUID, access_token: token):
        return fivepoint_planner.decorate_view(str(game_id), service.view(str(game_id), access_token))

    @app.post("/api/v1/games/{game_id}/map-point-game")
    def play_point_game(game_id: UUID, body: PointInput, access_token: token):
        """使用当前阵营席位提交独立占点游戏输入。"""
        return service.point_game_input(str(game_id), access_token, point_game, body)

    @app.get("/api/v1/games/{game_id}/routes")
    def routes(game_id: UUID, access_token: token, unit_type: str = Query(..., min_length=1, max_length=20),
               from_node_id: str = Query(..., min_length=1, max_length=40), to_node_id: str = Query(..., min_length=1, max_length=40)):
        return service.routes(str(game_id), access_token, unit_type, from_node_id, to_node_id)

    @app.post("/api/v1/games/{game_id}/preparation/preview")
    def preparation_preview(game_id: UUID, body: PreparationPreview, access_token: token):
        return service.preview_preparation(str(game_id), access_token, body.context.model_dump(mode="json"),
                                           body.preparation.model_dump(mode="json", exclude_none=True))

    @app.get("/api/v1/games/{game_id}/preparation/receipt-preview")
    def preparation_receipt_preview(game_id: UUID, access_token: token, unit_id: str = Query(..., min_length=1, max_length=64)):
        """返回当前席位请求的显示测试回执，逐次读取且禁止缓存。"""
        receipt = service.preparation_receipt_preview(str(game_id), access_token, unit_id)
        return JSONResponse(receipt, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/games/{game_id}/proposals/{proposal_id}")
    def proposal(game_id: UUID, proposal_id: UUID, access_token: token):
        return service.proposal(str(game_id), proposal_id, access_token)

    @app.post("/api/v1/games/{game_id}/conditions/preview")
    def preview(game_id: UUID, body: ConditionPreview, access_token: token):
        return service.preview_condition(str(game_id), access_token, body.context.model_dump(mode="json"), body.condition.model_dump(mode="json"))

    @app.post("/api/v1/games/{game_id}/commands")
    def command(game_id: UUID, body: CommandRequest, idempotency_key: request_key, access_token: token):
        result, status = service.command(str(game_id), access_token, idempotency_key, body)
        return JSONResponse(status_code=status, content=jsonable_encoder(result))

    @app.post('/api/v1/games/{game_id}/fivepoint/planning', status_code=202)
    def plan_fivepoint(game_id: UUID, body: FivepointPlanningRequest, access_token: token, background_tasks: BackgroundTasks):
        """启动冻结的双方共同规划；主持人不提交或读取私有任务正文。"""
        result = fivepoint_planner.request(str(game_id), access_token, body)
        background_tasks.add_task(fivepoint_planner.execute, str(game_id), result['run_id'])
        return result

    @app.get('/api/v1/games/{game_id}/fivepoint/map-release')
    def fivepoint_map_release(game_id: UUID, access_token: token):
        """返回当前正式地图发布状态及逐项验收证据，不读取双方私有模型配置。"""
        return service.fivepoint_map_release(str(game_id), access_token)

    @app.post('/api/v1/games/{game_id}/fivepoint/map-release')
    def publish_fivepoint_map(game_id: UUID, access_token: token):
        """主持人在准备阶段发布固定来源地图；验收失败返回409且不冻结对局。"""
        report = service.fivepoint_map_release(str(game_id), access_token, publish=True)
        return JSONResponse(status_code=200 if report.get('release_ready') else 409, content=report)

    @app.get('/api/v1/games/{game_id}/fivepoint/frame')
    def fivepoint_frame(game_id: UUID, access_token: token, simulation_step: int = Query(ge=0, le=720)):
        """所有面板共用一个完整步的本方投影，不重新执行历史规则。"""
        return service.replay(str(game_id), access_token, simulation_step=simulation_step, playback=True)

    @app.get('/api/v1/games/{game_id}/fivepoint/round-frames')
    def fivepoint_round_frames(game_id: UUID, access_token: token, branch_id: UUID, from_step: int = Query(ge=0, le=720)):
        """读取一轮已确认步骤，供客户端在本地逐步播放。"""
        return service.fivepoint_round_frames(str(game_id), access_token, branch_id, from_step)

    @app.get('/api/v1/games/{game_id}/fivepoint/dispatch-history')
    def fivepoint_dispatch_history(game_id: UUID, access_token: token, branch_id: UUID):
        """返回当前分支的本方已签发轮次历史。"""
        return service.fivepoint_dispatch_history(str(game_id), access_token, branch_id)

    @app.post('/api/v1/games/{game_id}/fivepoint/advance-round', status_code=202)
    def advance_fivepoint_round(game_id: UUID, body: FivepointPlanningRequest, access_token: token):
        """登记已共同采用的一轮并立即返回，结果由独立进程提交。"""
        result = fivepoint_planner.advance_round(str(game_id), access_token, body)
        notification = getattr(app.state, 'fivepoint_round_notification', None)
        if notification is not None:
            notification.set()
        return result

    @app.get("/api/v1/games/{game_id}/commands/by-request")
    def receipt_by_request(game_id: UUID, origin_branch_id: UUID, request_key: UUID, access_token: token):
        return service.receipt(str(game_id), access_token, origin_branch_id=origin_branch_id, request_key=request_key)

    @app.get("/api/v1/games/{game_id}/commands/{command_id}")
    def receipt(game_id: UUID, command_id: UUID, access_token: token):
        return service.receipt(str(game_id), access_token, command_id=command_id)

    @app.get("/api/v1/games/{game_id}/saves")
    def saves(game_id: UUID, access_token: token, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.saves(str(game_id), access_token, offset, limit)

    @app.get("/api/v1/games/{game_id}/events")
    def events(game_id: UUID, access_token: token, limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None, max_length=4096)):
        return service.events(str(game_id), access_token, limit, cursor)

    @app.get("/api/v1/games/{game_id}/replay")
    def replay(game_id: UUID, access_token: token, snapshot_id: UUID | None = None, branch_id: UUID | None = None,
               simulation_step: int | None = Query(None, ge=0, le=720)):
        return service.replay(str(game_id), access_token, snapshot_id=snapshot_id, branch_id=branch_id, simulation_step=simulation_step)

    @app.get("/api/v1/games/{game_id}/archives")
    def archives(game_id: UUID, access_token: token, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
                 search: str = Query("", max_length=80), phase: str = Query("all", pattern="^(all|active|finished)$")):
        return service.archives(str(game_id), access_token, offset=offset, limit=limit, search=search, phase=phase)

    @app.get("/api/v1/games/{game_id}/archives/{archive_id}")
    def archive(game_id: UUID, archive_id: UUID, access_token: token):
        return service.archives(str(game_id), access_token, archive_id=archive_id)

    @app.get("/api/v1/games/{game_id}/result")
    def result(game_id: UUID, access_token: token):
        return service.result(str(game_id), access_token)

    @app.post('/api/v1/games/{game_id}/agents/roll-call')
    def roll_call(game_id: UUID, body: RollCallRequest, access_token: token):
        """使用当前席位的模型对本方单位执行地图点名测试。"""
        return agents.roll_call(str(game_id), access_token, body.task)

    @app.post('/api/v1/games/{game_id}/agents/warehouse-delivery')
    def warehouse_delivery(game_id: UUID, body: DeliveryRequest, access_token: token):
        """提交一笔普通物资配送测试，返回本方支援智能体选车后的仓库回执。"""
        return agents.warehouse_delivery(str(game_id), access_token, body.task)

    @app.get('/api/v1/games/{game_id}/agents/configuration')
    def agent_configuration(game_id: UUID, access_token: token):
        """读取当前席位的非秘密配置，红蓝相互隔离。"""
        return agents.configuration(str(game_id), access_token)

    @app.post('/api/v1/games/{game_id}/agents/configuration')
    def save_agent_configuration(game_id: UUID, body: AgentConfiguration, access_token: token):
        """将本方模型、密钥和四角色策略保存到本机私有配置。"""
        return agents.save_configuration(str(game_id), access_token, body)

    @app.post('/api/v1/games/{game_id}/agents/models/test')
    async def test_agent_model(game_id: UUID, body: ModelConnectionTest, access_token: token):
        """显式同意费用后，独立测试本方草稿；无游戏或配置写入。"""
        principal = await run_in_threadpool(agents.principal, str(game_id), access_token)
        saved = await run_in_threadpool(agents.load_configuration, principal['role'])
        saved_configuration = getattr(saved, body.kind)
        if body.kind == 'model' and body.configuration.uses_local_ollama:
            body.configuration.api_key = body.configuration.credential_ref = ''
        elif not body.configuration.api_key.strip() and saved_configuration.api_key:
            if body.configuration.base_url != saved_configuration.base_url:
                raise ServiceError(422, 'MODEL_CREDENTIAL_REQUIRED', '接口地址已更改，请填写该接口的 API 密钥')
            body.configuration.api_key = saved_configuration.api_key
        return await app.state.models.test(principal['role'], body, scope=str(agents.config_root))

    @app.post('/api/v1/games/{game_id}/agents/credentials')
    def save_agent_credential(game_id: UUID, body: ModelCredentialUpdate, access_token: token):
        """仅向本机私有配置保存本方密钥，不修改本局冻结参数或发起模型调用。"""
        return agents.save_credential(str(game_id), access_token, body)

    @app.get('/api/v1/games/{game_id}/agents/runs')
    def agent_runs(game_id: UUID, access_token: token):
        """读取本方有界的运行历史和检查点状态。"""
        return agents.runs(str(game_id), access_token)

    @app.post('/api/v1/games/{game_id}/agents/runs', status_code=202)
    def request_agent_run(game_id: UUID, body: AgentRunRequest, access_token: token, idempotency_key: request_key,
                          background_tasks: BackgroundTasks):
        """登记请求后在后台执行，网络调用不持有对局锁。"""
        result, replayed = agents.request(str(game_id), access_token, idempotency_key, body)
        if not replayed:
            background_tasks.add_task(agents.execute, result['run_id'])
        return dict(result, replayed=replayed)

    @app.get('/api/v1/games/{game_id}/agents/runs/{run_id}')
    def agent_run(game_id: UUID, run_id: UUID, access_token: token):
        """查询本方单次运行，不暴露对方运行存在性。"""
        return agents.get(str(game_id), access_token, str(run_id))

    @app.post('/api/v1/games/{game_id}/agents/runs/{run_id}/cancel')
    def cancel_agent_run(game_id: UUID, run_id: UUID, access_token: token):
        """撤销本方分析资格，晚到响应不能发布方案。"""
        return agents.cancel(str(game_id), access_token, str(run_id))

    @app.post('/api/v1/games/{game_id}/agents/runs/{run_id}/resume', status_code=202)
    def resume_agent_run(game_id: UUID, run_id: UUID, access_token: token, background_tasks: BackgroundTasks):
        """显式恢复有效检查点，不重调已成功的兵种报告。"""
        result = agents.resume(str(game_id), access_token, str(run_id))
        background_tasks.add_task(agents.execute, str(run_id))
        return result

    return app


def main() -> None:
    """显式初始化后启动 HTTP；不安装依赖或自动创建业务对局。"""
    parser = argparse.ArgumentParser(description="启动现有功能演示后端")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--web-port", type=int, default=18766, help="配套的本机网页端口")
    parser.add_argument("--initialize", action="store_true", help="显式登记当前演示版本及本机签名配置")
    parser.add_argument("--no-scheduler", action="store_true")
    arguments = parser.parse_args()
    if not 1 <= arguments.web_port <= 65535:
        parser.error("网页端口必须在 1 至 65535 之间")
    if arguments.initialize:
        initialize_runtime()
    settings = Settings.from_local()
    if arguments.no_scheduler:
        from dataclasses import replace
        settings = replace(settings, scheduler_enabled=False)
    if arguments.initialize:
        SandboxService(settings).seed_versions()
    uvicorn.run(create_app(settings, web_port=arguments.web_port), host="127.0.0.1", port=arguments.port, access_log=False)


if __name__ == "__main__":
    main()
