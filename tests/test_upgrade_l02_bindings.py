"""Offline L02 boundary tests: fake credentials, temporary journals, no processes."""

import asyncio
from contextvars import ContextVar
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult

from activity_log import ActivityLogger, summarize_telemetry, telemetry_path_for
from code_mode import SandboxError, run_query
from codex_relay import _listener_dispatch, local_request, relay_instance, request_deadline, RELAY_INSTANCE_HEADER
from gemini_http import GeminiAuthorization, SCOPE
import outcomes
from relay_protocol import BUDGET_HEADER, Deadline
from request_trace import ClientInstance, JobRef, RequestTrace, bind, current
import server
from workspace import Workspace


def archive(path):
    return [json.loads(line) for line in telemetry_path_for(path).read_text(encoding="utf8").splitlines()]


async def call(app, code, **kwargs):
    raw = await app.call_tool("run_code", dict(code=code, **kwargs))
    if isinstance(raw, CallToolResult):
        return raw.structuredContent
    return json.loads(raw[0].text)


class Bindings(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("socket.socket.connect", "subprocess.Popen", "codex_relay.channel"):
            guard = self.enterContext(patch(name, side_effect=AssertionError("offline only")))
            self.addCleanup(guard.assert_not_called)
        for name in ("server.mcp_build_id", "activity_log.mcp_build_id"):
            self.enterContext(patch(name, return_value="test-build"))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.public = self.root / "activity-one.jsonl"
        self.local = self.root / "activity-codex.jsonl"
        (self.root / "project").mkdir()
        self.ws = Workspace(self.root / "project")

    def app(self, **settings):
        app = server.create_server(self.ws, code_mode_only=True, activity_log_path=self.public, **settings)
        self.addAsyncCleanup(app._close_bridges)
        return app

    def stats(self, args="", *, path=None):
        return run_query(self.ws, "activity_stats(" + args + ")", activity_log_path=path or self.public)["result"]

    def test_observation_preserves_parent_and_rejects_untyped_values(self):
        parent = RequestTrace("run_code", ClientInstance())
        ref = JobRef()
        for operation in ("start_job", "job_status"):
            event = parent.with_observation(operation, ref)
            self.assertEqual((event.request_id, event.trace_id), (parent.request_id, parent.trace_id))
            self.assertIs(event.client, parent.client)
            self.assertIs(event.job, ref)
            self.assertEqual(event.retry_kind, "none")
            self.assertEqual(event.operation, operation)
        self.assertIsNone(parent.job)
        self.assertEqual(parent.operation, "run_code")
        for trace, operation, job in ((parent, "job_terminal", ref), (parent, "job_status", ref.value),
                                      (event, "job_status", ref), (parent.child("run_code"), "start_job", ref)):
            with self.assertRaises(ValueError):
                trace.with_observation(operation, job)

    async def test_log_displays_runner_counts_and_relay_label_not_script_output(self):
        from activity_log import read_inflight
        from codex_relay import relay_model_hint, ModelHint

        (self.ws.root / "run_tests.py").write_text("# fixture", encoding="utf8")
        app = self.app()
        label = ClientInstance(display_tag="dot:3")
        route = local_request.set(True)
        alias = relay_instance.set(label)
        hint = ModelHint("gpt-6.3-astra", "max")
        model_token = relay_model_hint.set(hint)
        self.assertEqual(RequestTrace("run_code", label, model_hint=hint).child("run_code").model_hint, hint)
        observed = []

        def runner(*args, **kwargs):
            observed.extend(read_inflight(self.local))
            ok = len(observed) == 1
            report = dict(ok=ok, total=4, passed=3 if ok else 1, failed=int(not ok),
                          errors=int(not ok), skipped=1)
            return subprocess.CompletedProcess([], int(not ok), json.dumps(report), "")

        try:
            with patch("code_mode.subprocess.run", side_effect=runner):
                await call(app, "run_tests()\nrun_tests()\nresult = {'ok': True, 'passed': 99, 'client_tag': 'codex'}")
            with patch("code_mode.subprocess.run", side_effect=subprocess.TimeoutExpired([], 1)):
                with self.assertRaises(ToolError):
                    await call(app, "run_tests()")
        finally:
            relay_model_hint.reset(model_token)
            relay_instance.reset(alias)
            local_request.reset(route)
        self.assertEqual([r["client_tag"] for r in observed], ["dot:3", "dot:3"])
        entry, timeout = [json.loads(line) for line in self.local.read_text(encoding="utf8").splitlines()]
        for row in [*observed, entry, timeout]:
            self.assertEqual(row["client_model"], "gpt-6.3-astra")
            self.assertEqual(row["client_effort"], "max")
        self.assertEqual(entry["client_tag"], "dot:3")
        self.assertEqual(entry["client_instance_id"], label.value)
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["test_summary"], dict(state="failed", runs=2, total=8,
                                                     passed=4, failed=1, errors=1, skipped=2))
        self.assertEqual(timeout["test_summary"]["state"], "timeout")

    async def test_sync_handlers_restore_scope_on_success_and_error(self):
        (self.ws.root / "fixture.txt").write_text("example", encoding="utf8")
        app = server.create_server(self.ws, activity_log_path=self.public)
        self.addAsyncCleanup(app._close_bridges)
        prior = RequestTrace("run_code", ClientInstance())
        with bind(prior):
            await app.call_tool("read_file", {"path": "fixture.txt"})
            self.assertIs(current(), prior)
            with self.assertRaises(ToolError):
                await app.call_tool("read_file", {"path": "missing.txt"})
            self.assertIs(current(), prior)
        success, error = archive(self.public)
        self.assertEqual((success["status"], error["status"]), ("ok", "error"))
        self.assertNotEqual(success["request_id"], error["request_id"])
        for event in (success, error):
            self.assertEqual(event["operation"], "read_file")
            self.assertEqual(event["origin"], "external")
            self.assertIsNone(event["client_instance_id"])
            self.assertGreaterEqual(event["phase_ms"]["execution"], 0)

    async def test_auth_and_route_own_trace_not_headers_rpc_id_or_script_content(self):
        local, public = 8766, 8765
        resource = "https://project.example/mcp"
        auth = GeminiAuthorization(resource)
        auth.local_secret = "fixture-local"
        auth.grants.append(SimpleNamespace(access=AccessToken(
            token="fixture-public", client_id="fixture-client", resource=resource, scopes=[SCOPE],
            expires_at=int(time.time()) + 120)))
        app = self.app(**auth.settings(public))
        middleware = auth.app(app)
        inner = middleware.app
        transport = httpx.ASGITransport(app=_listener_dispatch(middleware, local))
        forged = "a" * 32
        async with inner.router.lifespan_context(inner), httpx.AsyncClient(transport=transport, trust_env=False) as client:
            for port, identity, version, status in ((local, "fixture-local", None, 200),
                                                    (local, "fixture-local", 1, 200),
                                                    (public, "fixture-public", None, 200),
                                                    (local, "fixture-invalid", 1, 401),
                                                    (public, "fixture-local", None, 401)):
                headers = {"Host": "localhost:8765", "X-Forwarded-Port": "8766", BUDGET_HEADER: "5000",
                           RELAY_INSTANCE_HEADER: forged, "Authorization": "Bearer " + identity,
                           "Accept": "application/json, text/event-stream"}
                args = {"code": "result = {'origin':'job','request_id':'" + forged + "',"
                                "'outcome':{'version':1,'status':'failed'}}"}
                if version:
                    args["outcome_version"] = version
                rpc = {"jsonrpc": "2.0", "id": forged, "method": "tools/call",
                       "params": {"name": "run_code", "arguments": args}}
                reply = await client.post(f"http://127.0.0.1:{port}/mcp", json=rpc, headers=headers)
                self.assertEqual(reply.status_code, status)
                if status == 200:
                    self.assertEqual(reply.json()["id"], forged)
                    payload = json.loads(reply.json()["result"]["content"][0]["text"])
                    self.assertEqual(payload["result"]["request_id"], forged)
                    self.assertNotIn("trace_id", payload)
        a, b = archive(self.local)
        c, = archive(self.public)
        self.assertEqual([r["domain_outcome"] for r in (a, b, c)], ["unknown", "ok", "unknown"])
        self.assertEqual(a["client_instance_id"], b["client_instance_id"])
        self.assertIsNotNone(a["client_instance_id"])
        self.assertIsNone(c["client_instance_id"])
        self.assertEqual(len({r["request_id"] for r in (a, b, c)}), 3)
        for item in (a, b, c):
            self.assertEqual(item["origin"], "external")
            self.assertNotIn(forged, json.dumps(item))
            self.assertNotIn("fixture-", json.dumps(item))
            self.assertIsNone(item["wire_bytes"])
            self.assertGreaterEqual(item["phase_ms"]["execution"], 0)
        self.assertIsNone(current())
        self.assertIsNone(relay_instance.get())

    async def test_actual_start_four_polls_terminal_and_clean_internal_task(self):
        app = self.app()
        original = server.execute_code_mode
        original_record = ActivityLogger.record
        private = ContextVar("request-only", default=None)
        entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        probes, terminals = [], []

        async def execute(ws, code, **kwargs):
            t = current()
            probes.append((t, private.get(), request_deadline.get(), local_request.get(),
                           relay_instance.get(), outcomes.active(), kwargs["telemetry_sink"]))
            if t.origin == "internal":
                entered.set()
                await release.wait()
                return {"result": {"ok": True}}
            return await original(ws, code, **kwargs)

        def record(logger, **kwargs):
            result = original_record(logger, **kwargs)
            if kwargs["tool"] == "job_terminal":
                terminals.append((current(), private.get(), outcomes.active(), request_deadline.get()))
                done.set()
            return result

        instance = ClientInstance()
        budget = Deadline.after(20)
        tokens = [(var, var.set(value)) for var, value in (
            (private, "parent"), (local_request, True), (request_deadline, budget), (relay_instance, instance))]
        try:
            with patch.object(server, "execute_code_mode", execute), patch.object(ActivityLogger, "record", record):
                started = (await call(app, "start_job('tests')", outcome_version=1))["result"]
                key = started["job_id"]
                self.assertNotIn("job_ref", started)
                await asyncio.wait_for(entered.wait(), 3)
                for _ in range(2):
                    self.assertEqual((await call(app, f"job_status('{key}')"))["result"]["status"], "running")
                release.set()
                await asyncio.wait_for(done.wait(), 3)
                for _ in range(2):
                    self.assertEqual((await call(app, f"job_status('{key}')"))["result"]["status"], "completed")
                self.assertIs(request_deadline.get(), budget)
                self.assertIsNone(current())
        finally:
            release.set()
            for var, token in reversed(tokens):
                var.reset(token)
        self.assertFalse(self.public.exists())
        rows = archive(self.local)
        self.assertEqual(len(rows), 7)
        self.assertEqual(len({r["request_id"] for r in rows}), 7)
        start, = (r for r in rows if r["operation"] == "start_job")
        internal, = (r for r in rows if r["origin"] == "internal")
        terminal, = (r for r in rows if r["origin"] == "job")
        self.assertEqual(terminal["job_state"], "completed")
        self.assertEqual(terminal["operation"], "job_terminal")
        self.assertEqual({r["client_instance_id"] for r in rows}, {instance.value})
        self.assertEqual({r["job_ref"] for r in rows}, {start["job_ref"]})
        self.assertNotIn(start["job_ref"], (None, key))
        for r in (terminal, internal):
            self.assertEqual(r["trace_id"], start["trace_id"])
            self.assertEqual(r["parent_request_id"], start["request_id"])
        self.assertEqual(probes[0][0].request_id, start["request_id"])
        child, = (p for p in probes if p[0].origin == "internal")
        self.assertIsNone(child[1])
        self.assertGreater(child[2].expires_at, budget.expires_at)
        self.assertTrue(child[3])
        self.assertIs(child[4], instance)
        self.assertIsNot(child[5], probes[0][5])
        self.assertIsNot(child[6], probes[0][6])
        self.assertEqual(terminals[0][0].request_id, terminal["request_id"])
        self.assertEqual(terminals[0][1:], (None, None, None))
        report = self.stats("metrics_version=2", path=self.local)
        self.assertEqual(report["origins"], {"external": 5, "internal": 1, "job": 1})
        self.assertEqual(report["jobs"]["terminal"], 1)
        self.assertEqual(report["jobs"]["polls"], 4)
        self.assertEqual(report["retries"], {"none": 7})
        external = self.stats("metrics_version=2,origin='external'", path=self.local)
        self.assertIsNone(external["jobs"]["terminal"])
        self.assertEqual(external["jobs"]["reason"], "terminal_not_observed")
        self.assertEqual(self.stats("1,metrics_version=2,origin='job'", path=self.local)["jobs"]["terminal"], 1)
        matched = self.stats("metrics_version=2,project='project'", path=self.local)
        self.assertEqual(matched["jobs"], report["jobs"])
        filtered = self.stats("metrics_version=2,project='project',origin='external'", path=self.local)
        self.assertEqual(filtered["jobs"], external["jobs"])
        other = self.stats("metrics_version=2,project='unrelated'", path=self.local)
        self.assertEqual(other["analyzed"], 0)
        self.assertIsNone(other["jobs"]["terminal"])
        self.assertEqual(other["jobs"]["reason"], "no_job_evidence")
        self.assertEqual(terminal["projects"], [self.ws.root.name])
        self.assertNotIn(self.ws.root.parent.name, json.dumps(terminal))
        self.assertNotIn("args", terminal)
        self.assertNotIn(key, json.dumps(terminal))
        self.assertNotIn(key, json.dumps(report))

    async def test_ambient_context_and_failure_or_cancellation_do_not_bleed(self):
        app = self.app()
        outer = RequestTrace("run_code", ClientInstance())
        observed = []

        async def probe(ws, code, **kwargs):
            t = current()
            await asyncio.sleep(0)
            observed.append((t, await asyncio.to_thread(current), kwargs["telemetry_sink"]))
            if code == "cancel":
                raise asyncio.CancelledError
            if code == "fail":
                raise SandboxError("synthetic")
            return {"result": 7}

        with bind(outer), patch.object(server, "execute_code_mode", probe):
            self.assertEqual(len(await asyncio.gather(call(app, "a"), call(app, "b"))), 2)
            with self.assertRaises(ToolError):
                await call(app, "fail")
            with self.assertRaises(asyncio.CancelledError):
                await call(app, "cancel")
            self.assertIs(current(), outer)
            self.assertIsNone(server._ACTIVE_TELEMETRY.get())
        self.assertIsNone(current())
        self.assertEqual(len({t.request_id for t, _, _ in observed}), 4)
        self.assertEqual(len({id(sink) for _, _, sink in observed}), 4)
        for t, worker, _ in observed:
            self.assertIs(t, worker)
            self.assertIsNot(t, outer)
            self.assertIsNone(t.client)

    async def test_logger_failures_do_not_replay_or_replace_success_and_legacy_error(self):
        app = self.app()
        with (patch.object(ActivityLogger, "record", side_effect=OSError("fixture")) as log,
              patch.object(ActivityLogger, "begin_inflight", side_effect=ValueError("fixture")),
              patch.object(ActivityLogger, "end_inflight", side_effect=OSError("fixture")),
              patch.object(server, "execute_code_mode", return_value={"result": 37}) as execute):
            self.assertEqual((await call(app, "fixture"))["result"], 37)
            execute.side_effect = SandboxError("fixture")
            with self.assertRaises(ToolError):
                await call(app, "fixture")
            self.assertEqual(execute.await_count, 2)
            self.assertEqual(log.call_count, 2)
        self.assertIsNone(current())

    async def test_tests_timeout_and_rejected_poll_are_typed_in_legacy_and_v1(self):
        app = self.app()
        (self.ws.root / "run_tests.py").write_text("# not executed", encoding="utf8")
        with patch("code_mode.subprocess.run", side_effect=subprocess.TimeoutExpired("fixture", 2)) as run:
            with self.assertRaises(ToolError):
                await call(app, "run_tests(timeout=2)")
            await call(app, "run_tests(timeout=2)", outcome_version=1)
            self.assertEqual(run.call_count, 2)
        with self.assertRaises(ToolError):
            await call(app, "job_status('not-a-job')")
        a, b, poll = archive(self.public)
        self.assertEqual([x["error_code"] for x in (a, b)], ["tests_timeout"] * 2)
        self.assertEqual([x["failure_stage"] for x in (a, b)], ["tests"] * 2)
        self.assertEqual(poll["error_code"], "job_unknown_or_expired")
        self.assertIsNone(poll["job_ref"])
        report = self.stats("metrics_version=2")
        self.assertNotIn("not-a-job", json.dumps(report))

    def test_v2_only_legacy_timeout_diagnostic_is_exact_and_not_echoed(self):
        message = "Запуск run_tests.py превысил таймаут (90.0 с)."
        base = {"tool": "run_code", "status": "error", "error_type": "WorkspaceError",
                "error_code": "workspace_error", "error": message, "ops": {"run_tests": {"n": 1}}}
        variants = [{}, {"error": message + " suffix"}, {"error_type": "ValueError"},
                    {"ops": {}}, {"event_version": 2}, {"error": message.replace("90.0", "115.1")}]
        data = "".join(json.dumps(dict(base, id=i, **fields)) + "\n" for i, fields in enumerate(variants, 1))
        telemetry_path_for(self.public).write_text(data, encoding="utf8")
        legacy = self.stats("1000,None,'','','all'")
        self.assertNotIn("tests_timeout", json.dumps(legacy))
        result = self.stats("metrics_version=2")
        self.assertEqual({e["code"]: e["count"] for e in result["top_error_codes"]},
                         {"workspace_error": 5, "tests_timeout": 1})
        self.assertNotIn("run_tests.py", json.dumps(result))
        self.assertEqual(result["origins"], {"unknown": 6})

    def test_metrics_keyword_only_and_no_path_override(self):
        self.assertNotIn("metrics_version", self.stats())
        for args in ("1000,None,'','','all',2", "origin='job'", "metrics_version=True",
                     "metrics_version=1", "metrics_version=2,origin='spoof'", "path='other'"):
            with self.subTest(args=args), self.assertRaises(SandboxError):
                self.stats(args)
