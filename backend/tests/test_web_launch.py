"""验证自动接入的创建幂等、席位隔离和过期恢复，不连接业务数据库。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from backend.web_launch import LocalWebLaunch, WebLaunchError


class WebLaunchTests(TestCase):
    """使用隔离私有目录和受控接口替身检查接入流程。"""

    def setUp(self):
        """准备最小地图身份和独立记录目录，不读取项目凭据。"""
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        resources = self.root / "unity-client/Assets/Sandbox/Resources/Maps/QinglanValley"
        resources.mkdir(parents=True)
        self.map_hash = "1" * 64
        (resources / "map-definition.json").write_text(json.dumps(dict(contentHash=self.map_hash)), encoding="utf-8")
        self.local = self.root / "private"
        self.local.mkdir()
        self.patch_local = patch("backend.web_launch.database.LOCAL_ROOT", self.local)
        self.patch_local.start()
        self.addCleanup(self.patch_local.stop)
        self.patch_write = patch("backend.web_launch.database.write_private_json",
                                 side_effect=lambda path, value: path.write_text(json.dumps(value), encoding="utf-8"))
        self.patch_write.start()
        self.addCleanup(self.patch_write.stop)
        self.provider = LocalWebLaunch(self.root)
        self.calls = []
        self.fail_creation = False
        self.expired = False
        self.issued = 0
        self.games = {}
        self.sessions = {}

        def request(method, path, body=None, **options):
            """记录接口顺序，模拟丢失创建响应和单席位会话。"""
            self.calls.append((method, path, dict(options, body=body)))
            if path == "/games":
                game_id = self.games.setdefault(options["request_key"], "test-game" if not self.games else f"test-game-{len(self.games) + 1}")
                if self.fail_creation:
                    self.fail_creation = False
                    raise URLError("模拟响应丢失")
                return dict(game_id=game_id)
            if path.endswith("/sessions"):
                self.issued += 1
                token = f"test-{body['role']}-{self.issued}"
                self.sessions[token] = dict(game_id=path.split("/")[-2], role=body["role"], access_token=token)
                return self.sessions[token]
            if path == "/session":
                if self.expired:
                    self.expired = False
                    raise HTTPError("http://127.0.0.1/session", 401, "expired", {}, None)
                return self.sessions[options["token"]]
            raise AssertionError("出现未声明的接口")

        self.provider.request = request

    def test_capture_revision_binds_session_and_rejects_stale_client(self):
        import hashlib
        layout = self.root / "unity-client/Assets/Sandbox/Resources/Maps/QinglanValley/capture-points.json"
        layout.write_text('{"version":"one"}')
        old = hashlib.sha256(layout.read_bytes()).hexdigest()
        with self.assertRaises(WebLaunchError):
            self.provider.session("red", self.map_hash)
        self.assertFalse(self.calls)
        self.provider.session("red", self.map_hash, old)
        layout.write_text('{"version":"two"}')
        with self.assertRaises(WebLaunchError):
            self.provider.session("red", self.map_hash, old)
        current = hashlib.sha256(layout.read_bytes()).hexdigest()
        self.provider.session("red", self.map_hash, current)
        self.assertEqual(sum(path == "/games" for _, path, _ in self.calls), 2)

    def test_refresh_reuses_game_and_selected_session(self):
        """重复打开复用同一对局及同一有效席位。"""
        first = self.provider.session("red", self.map_hash)
        second = self.provider.session("red", self.map_hash)
        self.assertEqual(first, second)
        self.assertEqual(sum(path == "/games" for _, path, _ in self.calls), 1)
        self.assertEqual(self.issued, 1)

    def test_creation_uses_current_fivepoint_ruleset(self):
        """新建接入对局必须选择当前五点总册，不携带旧版单位交互或计分模式。"""
        self.provider.session("red", self.map_hash)
        creation = next(options for method, path, options in self.calls if path == "/games")
        self.assertEqual(creation["body"]["ruleset"], "qinglan-fivepoint-custom-v1.1")
        self.assertTrue(creation["body"]["spatial_test"])
        self.assertNotIn("unit_interactions", creation["body"])
        self.assertNotIn("victory_mode", creation["body"])

    def test_roles_share_game_without_returning_other_tokens(self):
        """三个角色共用对局，但每次响应只包含所选角色凭据。"""
        results = [self.provider.session(role, self.map_hash) for role in ("red", "blue", "host")]
        self.assertEqual({result["game_id"] for result in results}, {"test-game"})
        self.assertEqual([result["role"] for result in results], ["red", "blue", "host"])
        self.assertTrue(all(set(result) == {"api_url", "game_id", "role", "access_token"} for result in results))
        self.assertEqual(sum(path == "/games" for _, path, _ in self.calls), 1)

    def test_uncertain_creation_reuses_original_key(self):
        """创建响应丢失后沿用原请求键，不产生新的创建意图。"""
        self.fail_creation = True
        with self.assertRaises(WebLaunchError):
            self.provider.session("red", self.map_hash)
        self.provider.session("red", self.map_hash)
        creation_keys = [options["request_key"] for _, path, options in self.calls if path == "/games"]
        self.assertEqual(len(creation_keys), 2)
        self.assertEqual(creation_keys[0], creation_keys[1])

    def test_expired_session_is_reissued_for_same_role(self):
        """过期仅替换当前角色会话，保留原对局。"""
        first = self.provider.session("blue", self.map_hash)
        self.expired = True
        second = self.provider.session("blue", self.map_hash)
        self.assertEqual(first["game_id"], second["game_id"])
        self.assertEqual(second["role"], "blue")
        self.assertNotEqual(first["access_token"], second["access_token"])

    def test_invalid_role_and_map_do_not_create_game(self):
        """无效角色或旧地图在发起任何创建请求之前被拒绝。"""
        for role, map_hash in (("admin", self.map_hash), ("red", "2" * 64)):
            with self.assertRaises(WebLaunchError):
                self.provider.session(role, map_hash)
        self.assertEqual(self.calls, [])

    def test_start_new_game_requires_host_and_moves_the_shared_entry(self):
        """仅当前主持人可创建，切换后红蓝接入新局，旧席位仍可核对。"""
        old_host = self.provider.session("host", self.map_hash)
        old_red = self.provider.session("red", self.map_hash)
        with self.assertRaisesRegex(WebLaunchError, "主持人"):
            self.provider.start_new_game(old_red["game_id"], old_red["access_token"], self.map_hash, "legacy")
        self.assertEqual(len(self.games), 1)
        new_host = self.provider.start_new_game(old_host["game_id"], old_host["access_token"], self.map_hash, "legacy")
        self.assertNotEqual(old_host["game_id"], new_host["game_id"])
        for role in ("red", "blue", "host"):
            self.assertEqual(self.provider.session(role, self.map_hash)["game_id"], new_host["game_id"])
        self.assertEqual(self.sessions[old_red["access_token"]]["game_id"], old_red["game_id"])
        retry = self.provider.start_new_game(old_host["game_id"], old_host["access_token"], self.map_hash, "legacy")
        self.assertEqual(retry, new_host)
        self.assertEqual(len(self.games), 2)

    def test_failed_new_game_keeps_old_entry_and_reuses_creation_key(self):
        """创建回执丢失时仍可接入旧局，重试使用已持久化的同一创建键。"""
        old_host = self.provider.session("host", self.map_hash)
        self.fail_creation = True
        with self.assertRaises(WebLaunchError):
            self.provider.start_new_game(old_host["game_id"], old_host["access_token"], self.map_hash, "legacy")
        self.assertEqual(self.provider.session("host", self.map_hash), old_host)
        new_host = self.provider.start_new_game(old_host["game_id"], old_host["access_token"], self.map_hash, "legacy")
        self.assertNotEqual(new_host["game_id"], old_host["game_id"])
        keys = [options["request_key"] for _, path, options in self.calls if path == "/games"]
        self.assertEqual(len(keys), 3)
        self.assertEqual(keys[1], keys[2])


class WorkbenchConnectionRunTests(TestCase):
    """连接运行标识在当前进程保持一致，重启后旧请求在访问数据库前被拒绝。"""

    def test_run_boundary_is_visible_to_the_local_workbench(self):
        from fastapi.testclient import TestClient
        from backend.main import create_app
        from backend.runtime import Settings

        settings = Settings({"database": "workbench-connection-fixture"}, "test-signing", "test-bootstrap", False)
        origin = "http://127.0.0.1:18766"
        path = "/api/v1/connection-run"
        with TestClient(create_app(settings)) as previous:
            run_id = previous.get(path).json()["run_id"]
            response = previous.get(path, headers={"Origin": origin, "X-Qiongtu-Run": run_id})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["X-Qiongtu-Run"], run_id)
            self.assertIn("X-Qiongtu-Run", response.headers["Access-Control-Expose-Headers"])
            preflight = previous.options(path, headers={"Origin": origin,
                "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "X-Qiongtu-Run"})
            self.assertEqual(preflight.status_code, 200)
        with TestClient(create_app(settings)) as restarted:
            response = restarted.get(path, headers={"Origin": origin, "X-Qiongtu-Run": run_id})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"]["code"], "CONNECTION_RUN_CHANGED")
            self.assertNotEqual(response.headers["X-Qiongtu-Run"], run_id)
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], origin)


if __name__ == "__main__":
    main()
