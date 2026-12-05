"""为本机地图页面准备一个可复用对局，每次只返回所选席位的会话。"""

import hashlib
import json
import os
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from backend import database
from backend.fivepoint_parameters import VERSION


class WebLaunchError(RuntimeError):
    """只携带可公开的启动失败信息，不包含凭据或上游原始响应。"""

    def __init__(self, message: str, status: int = 503):
        """保留本机 HTTP 服务可以公开的状态码。"""
        super().__init__(message)
        self.status = status


class LocalRedirectBlocker(HTTPRedirectHandler):
    """禁止本机接口将携带凭据的请求重定向到其他地址。"""

    def redirect_request(self, request, response, code, message, headers, new_url):
        """拒绝跟随任何重定向，由调用方按接入失败处理。"""
        return None


class LocalWebLaunch:
    """通过已有受控接口创建对局、复用会话，并将引导密钥留在服务端。"""

    def __init__(self, project_root: Path, port: int = 18080):
        """绑定本项目、本机后端端口及线程互斥，拒绝由页面指定任意接口。"""
        self.project_root = project_root
        self.base_url = f"http://127.0.0.1:{port}/api/v1"
        self.lock = Lock()

    def request(self, method: str, path: str, body=None, *, token=None, bootstrap=False, request_key=None):
        """调用已有权限接口，网络失败时不重建对局、不输出私有响应。"""
        headers = {"Content-Type": "application/json"}
        if bootstrap:
            headers["X-Bootstrap-Key"] = (database.LOCAL_ROOT / "bootstrap-key").read_text(encoding="utf-8-sig").strip()
        if token:
            headers["Authorization"] = "Bearer " + token
        if request_key:
            headers["Idempotency-Key"] = request_key
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = Request(self.base_url + path, payload, headers, method=method)
        opener = build_opener(ProxyHandler({}), LocalRedirectBlocker())
        with opener.open(request, timeout=8) as response:
            return json.load(response)

    def save(self, path: Path, record: dict):
        """先保护临时文件，再原子替换记录，避免半写入和凭据进入静态目录。"""
        temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
        database.write_private_json(temporary, record)
        os.replace(temporary, path)

    def session(self, role: str, map_hash: str, capture_layout_sha256: str | None = None) -> dict:
        """为当前地图复用同一对局，仅签发或复用请求角色自身的会话。"""
        if role not in ("red", "blue", "host"):
            raise WebLaunchError("请选择有效角色")
        try:
            with self.lock:
                path, layout_hash = self._record_path(map_hash, capture_layout_sha256)
                if path.exists():
                    record = json.loads(path.read_text(encoding="utf-8"))
                else:
                    record = self._new_record(map_hash, layout_hash)
                    self.save(path, record)
                return self._open_session(record, role, lambda: self.save(path, record))
        except (OSError, URLError, ValueError, KeyError, TypeError) as error:
            raise WebLaunchError("本机后端暂不可用，请等待服务恢复后重试") from error

    def start_new_game(self, game_id: str, bearer: str, map_hash: str, capture_layout_sha256: str) -> dict:
        """核对当前对局的主持人，等新局可接入后再切换本机入口。"""
        try:
            with self.lock:
                path, layout_hash = self._record_path(map_hash, capture_layout_sha256)
                if not path.exists():
                    raise WebLaunchError("当前对局已变化，请重新接入后再试", 409)
                record = json.loads(path.read_text(encoding="utf-8"))
                current = self.request("GET", "/session", token=bearer)
                if current["game_id"] != game_id or current["role"] != "host":
                    raise WebLaunchError("请使用当前对局的主持人席位开始新对局", 403)
                if record.get("previous_game_id") == game_id:
                    return self._open_session(record, "host", lambda: self.save(path, record))
                if record.get("game_id") != game_id:
                    raise WebLaunchError("当前对局已变化，请重新接入后再试", 409)
                if "next_game" not in record:
                    record["next_game"] = dict(self._new_record(map_hash, layout_hash), previous_game_id=game_id)
                    self.save(path, record)
                candidate = record["next_game"]
                launch = self._open_session(candidate, "host", lambda: self.save(path, record))
                self.save(path, candidate)
                return launch
        except (OSError, URLError, ValueError, KeyError, TypeError) as error:
            raise WebLaunchError("新对局暂未接入，请重试") from error

    def _record_path(self, map_hash: str, capture_layout_sha256: str | None) -> tuple[Path, str]:
        """核对资源版本，并定位对应当前对局记录。"""
        definition_path = self.project_root / "unity-client/Assets/Sandbox/Resources/Maps/QinglanValley/map-definition.json"
        definition = json.loads(definition_path.read_text(encoding="utf-8"))
        if map_hash != definition["contentHash"]:
            raise WebLaunchError("地图版本已变化，请刷新最新地图页面")
        layout_path = definition_path.with_name("capture-points.json")
        layout_hash = hashlib.sha256(layout_path.read_bytes()).hexdigest() if layout_path.exists() else "legacy"
        if layout_path.exists() and capture_layout_sha256 != layout_hash:
            raise WebLaunchError("据点版本已变化，请刷新最新地图页面")
        return database.LOCAL_ROOT / ("web-launch-fivepoint-v1-" + map_hash + "-" + layout_hash + ".json"), layout_hash

    @staticmethod
    def _new_record(map_hash: str, layout_hash: str) -> dict:
        """绑定创建请求和地图版本，供接入失败时重试。"""
        return dict(map_hash=map_hash, capture_layout_sha256=layout_hash, creation_request_key=str(uuid4()),
                    creation_payload=dict(title="青岚五点总册对局", is_demo=True, spatial_test=True,
                                          ruleset=VERSION), sessions={})

    def _open_session(self, record: dict, role: str, persist) -> dict:
        """沿用已保存的创建键与席位，避免重复创建。"""
        if not record.get("game_id"):
            game = self.request("POST", "/games", record["creation_payload"], bootstrap=True,
                                request_key=record["creation_request_key"])
            record["game_id"] = game["game_id"]
            persist()
        game_id = record["game_id"]
        session = record["sessions"].get(role)
        if session:
            try:
                current = self.request("GET", "/session", token=session["access_token"])
                if current["game_id"] != game_id or current["role"] != role:
                    raise WebLaunchError("已保存会话与请求角色不一致")
            except HTTPError as error:
                if error.code not in (401, 403):
                    raise
                session = None
        if session is None:
            session = self.request("POST", f"/bootstrap/games/{game_id}/sessions", dict(role=role), bootstrap=True)
            record["sessions"][role] = session
            persist()
        return dict(api_url=self.base_url, game_id=game_id, role=role, access_token=session["access_token"])
