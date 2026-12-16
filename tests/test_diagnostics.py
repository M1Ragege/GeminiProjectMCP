import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from tempfile import TemporaryDirectory
import time
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.auth.provider import RefreshToken
from mcp.shared.auth import OAuthClientInformationFull
from starlette.testclient import TestClient

from code_mode import SandboxError, run_code
from diagnostics import (
    DiagnosticError,
    DiagnosticService,
    ProjectRegistry,
    validate_grant_candidate,
)
from gemini_http import GOOGLE_CALLBACKS, GeminiAuthorization, SCOPE
from server import client_configuration, create_server
from workspace import (
    Workspace,
    WorkspaceError,
    is_sensitive_directory,
    is_sensitive_file_name,
)


SERVER = Path(__file__).resolve().parent.parent / "server.py"
TEST_DIR = Path(__file__).resolve().parent


def _output(result):
    return result.structuredContent or json.loads(result.content[0].text)


def _temp_dir(prefix: str) -> TemporaryDirectory:
    default_tmp = Path(tempfile.gettempdir()).resolve()
    if is_sensitive_directory(default_tmp):
        return TemporaryDirectory(prefix=prefix, dir=TEST_DIR)
    return TemporaryDirectory(prefix=prefix)


class SecretFilteringAndRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _temp_dir(prefix="diag-registry-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.perm_root = self.base / "MyProject"
        self.perm_root.mkdir()
        (self.perm_root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

        self.logs_root = self.base / "AppLogs"
        self.logs_root.mkdir()
        (self.logs_root / "crash.log").write_text("ERROR: GPU device lost\n", encoding="utf-8")
        (self.logs_root / ".env").write_text("SECRET_TOKEN=supersecret\n", encoding="utf-8")
        (self.logs_root / ".env.example").write_text("SECRET_TOKEN=changeme\n", encoding="utf-8")
        (self.logs_root / "private.key").write_text("PRIVATE KEY DATA\n", encoding="utf-8")
        (self.logs_root / "oauth.dpapi").write_text("ENCRYPTED\n", encoding="utf-8")
        (self.logs_root / "Login Data").write_text("SQLITE\n", encoding="utf-8")
        (self.logs_root / "Cookies").write_text("COOKIES\n", encoding="utf-8")
        (self.logs_root / ".ssh").mkdir()
        (self.logs_root / ".ssh" / "id_rsa").write_text("SSHKEY\n", encoding="utf-8")

    def test_sensitive_path_and_filename_filters(self):
        self.assertTrue(is_sensitive_directory(Path(r"C:\Windows\System32")))
        self.assertTrue(is_sensitive_directory(Path(r"C:\Windows\Temp\anything")))
        self.assertTrue(is_sensitive_directory(Path(r"C:\Users\Me\AppData\Local\Google\Chrome\User Data\Default")))
        self.assertTrue(is_sensitive_directory(Path(r"C:\Users\Me\.ssh")))
        self.assertTrue(is_sensitive_directory(Path(r"C:\Users\Me\AppData\Local\GeminiProjectMCP")))
        self.assertFalse(is_sensitive_directory(Path(r"C:\Projects\MyGame\Builds\Windows")))
        self.assertFalse(is_sensitive_directory(self.logs_root))

        for secret_name in (".env", ".env.local", "token.dpapi", "cert.pem", "id_rsa", "Login Data", "Cookies", "client_secret_1.json"):
            with self.subTest(secret_name=secret_name):
                self.assertTrue(is_sensitive_file_name(secret_name))
        for safe_name in (".env.example", "crash.log", "settings.json", "output.txt"):
            with self.subTest(safe_name=safe_name):
                self.assertFalse(is_sensitive_file_name(safe_name))

    def test_workspace_filter_secrets_hides_and_blocks_secrets(self):
        ws = Workspace(self.logs_root, filter_secrets=True)
        entries = [e["name"] for e in ws.list_files(".", 0, depth=2)["entries"]]
        self.assertIn("crash.log", entries)
        self.assertIn(".env.example", entries)
        for hidden in (".env", "private.key", "oauth.dpapi", "Login Data", "Cookies", ".ssh"):
            self.assertNotIn(hidden, entries)

        walked = ws.walk_files(".", "*")
        self.assertEqual(set(walked), {"crash.log", ".env.example"})

        # search_text never matches inside hidden secret files
        hits = ws.search_text(".", "supersecret", "*")
        self.assertEqual(hits["matches"], [])
        log_hits = ws.search_text(".", "GPU device lost", "*")
        self.assertEqual(len(log_hits["matches"]), 1)

        # Direct reads of sensitive files/dirs raise WorkspaceError
        for blocked in (".env", "private.key", "oauth.dpapi", "Login Data", "Cookies", ".ssh/id_rsa"):
            with self.subTest(blocked=blocked):
                with self.assertRaises(WorkspaceError):
                    ws.read(blocked, 1, 20)

        # Allowed files still read normally
        self.assertIn("GPU device lost", ws.read("crash.log", 1, 20)["text"])
        self.assertIn("changeme", ws.read(".env.example", 1, 20)["text"])

    def test_validate_grant_candidate_blocks_broad_sensitive_and_invalid_paths(self):
        with self.assertRaises(DiagnosticError):
            validate_grant_candidate("relative/folder")
        with self.assertRaises(DiagnosticError):
            validate_grant_candidate(str(self.logs_root / "crash.log"))
        with self.assertRaises(DiagnosticError):
            validate_grant_candidate(str(self.base / "missing_dir"))
        # Drive root blocked
        drive_root = Path(self.base.anchor)
        with self.assertRaises(DiagnosticError):
            validate_grant_candidate(str(drive_root))
        # User profile root blocked
        with self.assertRaises(DiagnosticError):
            validate_grant_candidate(str(Path.home()))
        # Sensitive directory blocked
        with self.assertRaises(DiagnosticError):
            validate_grant_candidate(str(self.logs_root / ".ssh"))
        # Valid app folder accepted
        self.assertEqual(validate_grant_candidate(str(self.logs_root)), self.logs_root.resolve())

    def test_project_registry_grants_ttl_limits_and_revoke(self):
        now = [1000.0]
        registry = ProjectRegistry(
            Workspace(self.perm_root),
            default_read_only=False,
            max_session_grants=2,
            clock=lambda: now[0],
        )

        # Permanent project is writable, cannot be revoked
        perm_entry = registry.resolve("MyProject")
        self.assertFalse(perm_entry.read_only)
        self.assertFalse(perm_entry.temporary)
        with self.assertRaises(DiagnosticError):
            registry.revoke("MyProject")

        # Grant temporary read-only folder with 10 min TTL
        grant = registry.grant(self.logs_root, reason="Check crash log", ttl_minutes=10)
        self.assertTrue(grant.read_only)
        self.assertTrue(grant.temporary)
        self.assertTrue(registry.is_read_only(grant.workspace))
        self.assertEqual(len(registry.entries()), 2)

        desc = registry.describe()
        temp_desc = next(item for item in desc if item["name"] == "AppLogs")
        self.assertTrue(temp_desc["temporary"])
        self.assertTrue(temp_desc["read_only"])
        self.assertEqual(temp_desc["reason"], "Check crash log")
        self.assertEqual(temp_desc["expires_in_seconds"], 600)

        # Enforce max_session_grants=2
        extra1 = self.base / "Extra1"
        extra2 = self.base / "Extra2"
        extra1.mkdir()
        extra2.mkdir()
        registry.grant(extra1, ttl_minutes=5)
        with self.assertRaises(DiagnosticError):
            registry.grant(extra2, ttl_minutes=5)

        # Revoke frees slot
        revoked = registry.revoke("Extra1")
        self.assertTrue(revoked["revoked"])
        self.assertFalse(registry.revoke("NonExistent")["revoked"])
        registry.grant(extra2, ttl_minutes=5)

        # TTL expiration prunes expired grants automatically
        now[0] += 601.0
        self.assertEqual([e.name for e in registry.entries()], ["MyProject"])

    def test_project_registry_assigns_unique_aliases_on_name_collision(self):
        dup_a = self.base / "WorkspaceA" / "GeminiProjectMCP"
        dup_b = self.base / "Local" / "GeminiProjectMCP"
        dup_a.mkdir(parents=True)
        dup_b.mkdir(parents=True)
        registry = ProjectRegistry((Workspace(dup_a), Workspace(dup_b)))

        described = registry.describe()
        aliases = [item.get("alias") for item in described]
        self.assertEqual(aliases, ["GeminiProjectMCP (WorkspaceA)", "GeminiProjectMCP (Local)"])
        self.assertEqual(registry.resolve("GeminiProjectMCP (WorkspaceA)").root, dup_a.resolve())
        self.assertEqual(registry.resolve("GeminiProjectMCP (Local)").root, dup_b.resolve())
        with self.assertRaises(WorkspaceError) as ctx:
            registry.resolve("GeminiProjectMCP")
        self.assertIn("GeminiProjectMCP (Local)", str(ctx.exception))
        with self.assertRaises(WorkspaceError) as missing_ctx:
            registry.resolve("")
        self.assertIn("Available:", str(missing_ctx.exception))


class DiagnosticServiceAndCodeModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = _temp_dir(prefix="diag-service-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.perm_root = self.base / "WorkApp"
        self.perm_root.mkdir()
        (self.perm_root / "main.py").write_text("STATUS = 'ok'\n", encoding="utf-8")

        # Simulated searchable disk area
        self.scan_root = self.base / "FakeDisk"
        (self.scan_root / "Vendor" / "GameLogs").mkdir(parents=True)
        (self.scan_root / "Vendor" / "GameLogs" / "error.log").write_text("FATAL: shader failed\n", encoding="utf-8")
        (self.scan_root / "Vendor" / "GameLogs" / ".env").write_text("API_KEY=hidden\n", encoding="utf-8")
        (self.scan_root / "Google" / "Chrome" / "User Data" / "GameLogs").mkdir(parents=True)
        (self.scan_root / "node_modules" / "GameLogs").mkdir(parents=True)
        (self.scan_root / ".ssh" / "GameLogs").mkdir(parents=True)

        self.registry = ProjectRegistry(Workspace(self.perm_root), default_read_only=False)
        self.prompt_calls: list[tuple[Path, str, int]] = []
        self.approve_next = True

        def fake_confirm(path: Path, reason: str, ttl: int) -> bool:
            self.prompt_calls.append((path, reason, ttl))
            return self.approve_next

        self.service = DiagnosticService(
            self.registry,
            confirm_callback=fake_confirm,
            search_roots_provider=lambda _scope: [(self.scan_root, 5)],
            disks_provider=lambda: [
                {"drive": "C:\\", "type": "fixed", "total_gb": 500.0, "used_gb": 460.0, "free_gb": 40.0, "used_percent": 92.0, "low_space": True},
            ],
            memory_provider=lambda: ({"total_mb": 32768.0, "available_mb": 12000.0, "used_percent": 63}, 14.5),
            processes_provider=lambda: [
                {"pid": 100, "name": "python.exe", "memory_mb": 120.5, "threads": 8},
                {"pid": 200, "name": "Unity.exe", "memory_mb": 2048.0, "threads": 42},
                {"pid": 300, "name": "notepad.exe", "memory_mb": 12.0, "threads": 2},
            ],
            ports_provider=lambda: [
                {"protocol": "TCP", "address": "127.0.0.1", "port": 8765, "pid": 100, "process": "python.exe"},
                {"protocol": "TCP", "address": "127.0.0.1", "port": 8080, "pid": 200, "process": "Unity.exe"},
            ],
            event_logs_provider=lambda log, levels, hours, max_fetch: [
                {"time": "2026-12-01T07:00:00Z", "level": "Error", "id": 1000, "source": "UnityCrash", "message": "x" * 700},
                {"time": "2026-12-01T06:00:00Z", "level": "Error", "id": 1001, "source": "OtherSvc", "message": "minor failure"},
            ],
        )

    def test_find_folders_skips_sensitive_and_dependency_dirs(self):
        res = self.service.find_folders("GameLogs")
        paths = [m["path"] for m in res["matches"]]
        expected = str((self.scan_root / "Vendor" / "GameLogs").resolve())
        self.assertEqual(paths, [expected])
        self.assertFalse(res["matches"][0]["already_authorized"])

        glob_res = self.service.find_folders("*Logs")
        self.assertEqual([m["path"] for m in glob_res["matches"]], [expected])

    def test_request_folder_access_validates_before_prompt_and_handles_deny_approve(self):
        # Sensitive directory must fail BEFORE invoking confirm callback
        chrome_dir = self.scan_root / "Google" / "Chrome" / "User Data" / "GameLogs"
        with self.assertRaises(DiagnosticError):
            self.service.request_folder_access(str(chrome_dir), reason="steal")
        self.assertEqual(self.prompt_calls, [])

        logs_dir = self.scan_root / "Vendor" / "GameLogs"
        self.approve_next = False
        denied = self.service.request_folder_access(str(logs_dir), reason="Inspect crash")
        self.assertFalse(denied["approved"])
        self.assertEqual(len(self.prompt_calls), 1)
        self.assertEqual(len(self.registry.entries()), 1)

        self.approve_next = True
        granted = self.service.request_folder_access(str(logs_dir), reason="Inspect crash", ttl_minutes=30)
        self.assertTrue(granted["approved"])
        self.assertFalse(granted["already_authorized"])
        self.assertTrue(granted["read_only"])
        self.assertTrue(granted["temporary"])
        self.assertEqual(granted["project"]["name"], "GameLogs")
        self.assertEqual(len(self.prompt_calls), 2)

        # Second request for same folder does NOT re-prompt
        again = self.service.request_folder_access(str(logs_dir), reason="Inspect again")
        self.assertTrue(again["approved"])
        self.assertTrue(again["already_authorized"])
        self.assertEqual(len(self.prompt_calls), 2)

    def test_system_probes_validate_filter_and_truncate(self):
        info = self.service.get_sys_info()
        self.assertEqual(info["memory"]["used_percent"], 63)
        self.assertTrue(info["disks"][0]["low_space"])

        procs = self.service.list_processes(sort_by="memory", limit=2)
        self.assertEqual([p["name"] for p in procs["processes"]], ["Unity.exe", "python.exe"])
        filtered_procs = self.service.list_processes(name="unity")
        self.assertEqual(filtered_procs["matched"], 1)

        ports = self.service.list_ports(port=8765)
        self.assertEqual(ports["matched"], 1)
        self.assertEqual(ports["ports"][0]["process"], "python.exe")

        events = self.service.read_event_logs(log="Application", level="Error", source="unity")
        self.assertEqual(events["count"], 1)
        self.assertTrue(events["events"][0]["message"].endswith("…"))
        self.assertLessEqual(len(events["events"][0]["message"]), 600)

        with self.assertRaises(DiagnosticError):
            self.service.read_event_logs(log="Security")
        with self.assertRaises(DiagnosticError):
            self.service.list_processes(sort_by="invalid")

    async def test_run_code_diag_workflow_grants_reads_blocks_writes_and_enforces_limits(self):
        script = """
import diag

sys_state = diag.sys_info()
found = diag.find_folders("GameLogs")
target_path = found["matches"][0]["path"]
grant = diag.request_folder_access(target_path, reason="Check shader crash")

logs = get_project(grant["project"]["root"])
log_text = logs.read_text("error.log")
secret_blocked = False
try:
    logs.read_text(".env")
except WorkspaceError:
    secret_blocked = True

# Permanent project remains writable
work = get_project("WorkApp")
wv = work.read_version("main.py")
edit_res = work.replace_text("main.py", wv["sha256"], "STATUS = 'ok'", "STATUS = 'checked'")

result = {
    "low_space": sys_state["disks"][0]["low_space"],
    "granted": grant["approved"],
    "logs_read_only": logs.read_only,
    "log_has_fatal": "shader failed" in log_text,
    "secret_blocked": secret_blocked,
    "work_written": edit_res["written"],
    "projects_count": len(list_projects()),
}
"""
        reply = await run_code(
            None,
            script,
            registry=self.registry,
            diagnostics=self.service,
            diag_error_type=DiagnosticError,
        )
        self.assertEqual(
            reply["result"],
            {
                "low_space": True,
                "granted": True,
                "logs_read_only": True,
                "log_has_fatal": True,
                "secret_blocked": True,
                "work_written": True,
                "projects_count": 2,
            },
        )
        self.assertEqual(reply["stats"]["diag_calls"], 3)
        self.assertEqual(reply["stats"]["write_ops"], 1)

        # Writing to temporary diagnostic grant raises SandboxError even inside try/except Exception
        blocked_write = """
try:
    create_file("evil.txt", "nope", project="GameLogs")
except Exception:
    result = "swallowed"
"""
        with self.assertRaises(SandboxError) as ctx:
            await run_code(
                None,
                blocked_write,
                registry=self.registry,
                diagnostics=self.service,
                diag_error_type=DiagnosticError,
            )
        self.assertIn("read-only", str(ctx.exception))

        # dry_run=True blocks request_folder_access & revoke_folder_access
        with self.assertRaises(SandboxError):
            await run_code(
                None,
                'diag.revoke_folder_access("GameLogs")',
                registry=self.registry,
                diagnostics=self.service,
                dry_run=True,
                diag_error_type=DiagnosticError,
            )

        # max_diag_calls limit cannot be bypassed
        with self.assertRaises(SandboxError):
            await run_code(
                None,
                'diag.disks()\ndiag.disks()\ndiag.disks()',
                registry=self.registry,
                diagnostics=self.service,
                max_diag_calls=2,
                diag_error_type=DiagnosticError,
            )

    def test_http_mcp_dynamic_grant_read_block_write_and_revoke_without_restart(self):
        public = "https://pc.example/mcp"
        callback = f"https://{sorted(GOOGLE_CALLBACKS)[0]}/r/diag-test"
        auth = GeminiAuthorization(public)
        client_info = OAuthClientInformationFull(
            client_id="gemini-diag", redirect_uris=[callback], token_endpoint_auth_method="none",
        )
        refresh = RefreshToken(
            token=secrets.token_urlsafe(32), client_id=client_info.client_id,
            scopes=[SCOPE], expires_at=int(time.time()) + 3600,
        )
        issued = auth.issue_access(client_info, refresh, [SCOPE])
        server = create_server(
            Workspace(self.perm_root),
            diagnostic_service=self.service,
            **auth.settings(8765),
        )
        headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {issued.access_token}",
        }
        with TestClient(auth.app(server), base_url="http://127.0.0.1:8765") as http:
            init = http.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            })
            self.assertEqual(init.status_code, 200, init.text)
            headers["MCP-Protocol-Version"] = init.json()["result"]["protocolVersion"]

            def call(name, arguments=None, *, expect_error=False):
                reply = http.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments or {}},
                })
                self.assertEqual(reply.status_code, 200, reply.text)
                decoded = reply.json()["result"]
                if expect_error:
                    self.assertTrue(decoded.get("isError", False), reply.text)
                    return decoded["content"][0]["text"]
                self.assertFalse(decoded.get("isError", False), reply.text)
                return decoded.get("structuredContent") or json.loads(decoded["content"][0]["text"])

            info = call("workspace_info")
            self.assertTrue(info["diagnostic_mode"])
            self.assertEqual(len(info["projects"]), 1)

            probe = call("pc_diagnostics", {"check": "ports", "port": 8080})
            self.assertEqual(probe["matched"], 1)

            found = call("find_folders", {"query": "GameLogs"})
            target = found["matches"][0]["path"]
            granted = call("request_folder_access", {"path": target, "reason": "Read crash log"})
            self.assertTrue(granted["approved"])

            # Immediately readable without restart!
            info2 = call("workspace_info")
            self.assertEqual(len(info2["projects"]), 2)
            read_res = call("read_file", {"path": "error.log", "project": "GameLogs"})
            self.assertIn("shader failed", read_res["text"])

            # Direct MCP write tools reject temporary read-only grant
            err_msg = call("create_file", {"path": "x.txt", "text": "no", "project": "GameLogs"}, expect_error=True)
            self.assertIn("read-only", err_msg)

            # Revoke removes access immediately
            revoked = call("revoke_folder_access", {"project": "GameLogs"})
            self.assertTrue(revoked["revoked"])
            call("read_file", {"path": "error.log", "project": "GameLogs"}, expect_error=True)


class DiagnosticStdioCliTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = _temp_dir(prefix="diag-stdio-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        (self.root / "note.txt").write_text("hello\n", encoding="utf-8")

    def _server(self, *flags):
        return stdio_client(StdioServerParameters(
            command=sys.executable,
            args=["-B", str(SERVER), "--root", str(self.root), *flags],
        ))

    async def test_diagnostic_mode_cli_exposes_expected_tools_in_hybrid_and_code_mode(self):
        cfg = client_configuration(Workspace(self.root), "claude-code", diagnostic_mode=True)
        self.assertIn("--diagnostic-mode", cfg["mcpServers"]["project-files"]["args"])

        async with self._server("--diagnostic-mode", "--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertTrue(
                    {"find_folders", "request_folder_access", "revoke_folder_access", "pc_diagnostics", "run_code"}.issubset(names)
                )
                info = _output(await client.call_tool("workspace_info"))
                self.assertTrue(info["diagnostic_mode"])
                self.assertTrue(info["read_only"])

        async with self._server("--diagnostic-mode", "--code-mode") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                names = {item.name for item in (await client.list_tools()).tools}
                self.assertEqual(names, {"workspace_info", "view_image", "run_code"})
                info = _output(await client.call_tool("workspace_info"))
                self.assertTrue(info["diagnostic_mode"])
                self.assertTrue(info["code_mode"])
