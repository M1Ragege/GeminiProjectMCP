"""Small opt-in release benchmark of an already-running Project Files MCP.

Run from the repo root with its own environment, for example:
    .venv/Scripts/python.exe -X utf8 -B tests/test_release_benchmark_harness.py --live
Uses the shipped stdio relay and SDK; never launches or restarts the MCP service.
Import/unittest does not connect to any service. No arbitrary code or file input.
For an owner-performed restart, run immediately before other workloads with
--owner-restarted --concurrency 1; service/OS cold state is still not verified.

Serial and parallel cohorts run identical read-only requests. Each bounded
parallel wave starts at a barrier across independent SDK/relay sessions, so
the measurement is client-observed, not proof of server-internal scheduling.
The first observed read and two warmup waves are excluded from the samples.
p95 uses nearest rank (at n=12, it is the maximum). Bytes are UTF-8 MCP
TextContent bytes, not tokens or wire bytes. No latency pass/fail thresholds.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import sys
from time import perf_counter_ns
import unittest

PROJECT = "GeminiProjectMCP"
DEFAULT_SAMPLES = 12
WARMUPS = 2
CALL_TIMEOUT = 8.0
CASES = {
    "readme-read24": ("run_code", {
        "project": PROJECT,
        "code": "result = read_file('README.md', start_line=1, line_count=24)",
    }),
    "workspace-info": ("workspace_info", {}),
    "narrow-csharp": ("run_code", {
        "project": "Lesorub",
        "code": "result = search_text('MonoBehaviour', path='Assets/Scripts', "
                "glob='*.cs', max_matches=5, max_bytes=524288)",
    }),
}


@dataclass(frozen=True)
class Sample:
    ms: float
    text_bytes: int
    digest: str | None = None
    error: str | None = None


class ProtocolIssue(Exception):
    """An allowlisted, non-sensitive benchmark diagnostic."""


def elapsed(start):
    return (perf_counter_ns() - start) / 1_000_000


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def stats(values):
    values = sorted(values)
    if not values:
        return {"n": 0, "p50": None, "p95": None}
    return {
        "n": len(values),
        "p50": round(statistics.median(values), 3),
        "p95": round(values[math.ceil(len(values) * 0.95) - 1], 3),
    }


def decoded(reply, name):
    texts = [item.text for item in reply.content if item.type == "text"]
    size = sum(len(text.encode("utf-8")) for text in texts)
    if reply.isError:
        return None, size, "mcp_error"
    if len(texts) != 1:
        return None, size, "unexpected_text_blocks"
    try:
        payload = json.loads(texts[0])
    except (ValueError, RecursionError):
        return None, size, "invalid_json"
    if not isinstance(payload, dict):
        return None, size, "unexpected_shape"
    if name == "run_code":
        meta = payload.get("stats")
        if not isinstance(meta, dict) or meta.get("write_ops", 0) != 0:
            return None, size, "unexpected_effect_or_stats"
        if "result" not in payload:
            return None, size, "missing_result"
        payload = payload["result"]
    elif "build" not in payload:
        return None, size, "missing_workspace_build"
    return payload, size, None


async def timed_request(session, name, args):
    started = perf_counter_ns()
    try:
        reply = await asyncio.wait_for(session.call_tool(name, args), CALL_TIMEOUT)
    except TimeoutError:
        return Sample(elapsed(started), 0, error="timeout"), None
    except Exception:
        # Do not print exception or response text, which can carry local paths.
        return Sample(elapsed(started), 0, error="transport_error"), None
    ms = elapsed(started)
    value, size, error = decoded(reply, name)
    return Sample(ms, size, digest(value) if error is None else None, error), value


async def run_wave(lanes):
    """Execute one cohort wave, recording a shared client-side launch barrier."""
    barrier = asyncio.Event()
    arrivals = [asyncio.Event() for _ in lanes]

    async def one(arrived, lane):
        arrived.set()
        await barrier.wait()
        return await lane()

    tasks = [asyncio.create_task(one(ready, lane)) for ready, lane in zip(arrivals, lanes)]
    try:
        await asyncio.gather(*(ready.wait() for ready in arrivals))
        started = perf_counter_ns()
        barrier.set()
        values = await asyncio.gather(*tasks)
        return values, elapsed(started)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def summarize(samples, wave_ms):
    good = [sample for sample in samples if sample.error is None]
    failures = {}
    for sample in samples:
        if sample.error is not None:
            failures[sample.error] = failures.get(sample.error, 0) + 1
    return {
        "attempts": len(samples),
        "errors": failures,
        "latency_ms": stats([s.ms for s in good]),
        "text_bytes": stats([s.text_bytes for s in good]),
        "wave_ms": stats(wave_ms),
        "successful_per_second_in_waves": round(1000 * len(good) / sum(wave_ms), 1)
            if wave_ms and sum(wave_ms) else None,
    }


async def measure(lanes, n):
    serial, parallel = [], []
    serial_wave_ms, parallel_wave_ms = [], []
    width = len(lanes)

    async def collect(active, records, times):
        values, wall = await run_wave(active)
        records.extend(values)
        times.append(wall)
        return all(s.error is None for s in values)

    # Warm each lane twice, separately from the timing cohorts.
    for _ in range(WARMUPS):
        warm, _ = await run_wave(lanes)
        if any(s.error is not None for s in warm):
            return {"complete": False, "warmup": summarize(warm, [])}

    async def serial_block():
        for _ in range(width):
            if not await collect(lanes[:1], serial, serial_wave_ms):
                return False
        return True

    async def parallel_block():
        return await collect(lanes, parallel, parallel_wave_ms)

    for index in range(n // width):
        if width == 1:
            order = (serial_block,)
        elif index % 2:
            order = (parallel_block, serial_block)
        else:
            order = (serial_block, parallel_block)
        valid = True
        for block in order:
            if not await block():
                valid = False
                break
        if not valid:
            break
    hashes = sorted({s.digest for s in serial + parallel if s.digest is not None})
    return {
        "complete": len(serial) == n and (width == 1 or len(parallel) == n)
                    and all(s.error is None for s in serial + parallel),
        "same_result": len(hashes) == 1,
        "result_digest": hashes[0] if len(hashes) == 1 else None,
        "serial": summarize(serial, serial_wave_ms),
        "parallel": summarize(parallel, parallel_wave_ms) if width > 1 else None,
    }


def reported_cold(owner_restarted):
    return {
        "client": "fresh_sdk_relay_initialize_against_shared_endpoint",
        "owner_restart_reported": owner_restarted,
        "server_cold_verified": False,
        "os_cache_state_verified": False,
    }


def scope_build(data, projects, read_only):
    build = data.get("build")
    if not isinstance(build, dict) or not isinstance(build.get("running"), str) or not build["running"]:
        raise ProtocolIssue("missing_running_build")
    entries = data.get("projects")
    if not isinstance(entries, list):
        raise ProtocolIssue("missing_project_scope")
    for name in projects:
        if sum(isinstance(entry, dict) and entry.get("name") == name for entry in entries) != 1:
            raise ProtocolIssue("project_not_unambiguous")
    if read_only and data.get("read_only") is not True:
        raise ProtocolIssue("readonly_session_not_confirmed")
    return {"running": build["running"], "reload_needed": build.get("reload_needed")}


async def live(opts):
    # Lazy import: normal unittest discovery cannot initialize a client.
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # The script can also be executed from source in memory for QA.
    filename = globals().get("__file__", "<stdin>")
    root = Path.cwd() if filename == "<stdin>" else Path(filename).resolve().parents[1]
    argv = ["-X", "utf8", "-B", str(root / "codex_relay.py")]
    if opts.read_only:
        argv.append("--read-only")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if not local_appdata:
        raise ProtocolIssue("local_windows_environment_required")
    params = StdioServerParameters(
        command=sys.executable, args=argv, cwd=str(root),
        env={"LOCALAPPDATA": local_appdata},
    )
    required = {PROJECT} | {args.get("project", PROJECT) for _, args in (CASES[c] for c in opts.cases)}
    cold_init_ms, sessions, starts, rows = [], [], [], {}
    workspace_args = []
    first_workspace_ms = []
    async with AsyncExitStack() as stack:
        for _ in range(opts.concurrency):
            started = perf_counter_ns()
            reader, writer = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(reader, writer))
            await asyncio.wait_for(session.initialize(), CALL_TIMEOUT)
            cold_init_ms.append(elapsed(started))
            catalog = await asyncio.wait_for(session.list_tools(), CALL_TIMEOUT)
            ws_tool = next((t for t in catalog.tools if t.name == "workspace_info"), None)
            if ws_tool is None or not any(t.name == "run_code" for t in catalog.tools):
                raise ProtocolIssue("mcp_api_unavailable")
            ws_args = {"compact": True} if "compact" in ws_tool.inputSchema.get("properties", {}) else {}
            first, data = await timed_request(session, "workspace_info", ws_args)
            if first.error:
                raise ProtocolIssue("first_workspace_" + first.error)
            build = scope_build(data, required, opts.read_only)
            if opts.expect_build and build["running"] != opts.expect_build:
                raise ProtocolIssue("unexpected_running_build")
            if starts and build["running"] != starts[0]["running"]:
                raise ProtocolIssue("mixed_running_builds")
            discovered, _ = await timed_request(session, "run_code", {
                "project": PROJECT, "code": "result = available_apis(effective=True)",
            })
            if discovered.error:
                raise ProtocolIssue("api_discovery_" + discovered.error)
            workspace_args.append(ws_args)
            first_workspace_ms.append(first.ms)
            starts.append(build)
            sessions.append(session)

        for case in opts.cases:
            tool, args = CASES[case]
            first, _ = await timed_request(sessions[0], tool, args)
            if first.error:
                rows[case] = {"first_before_warmup": first.__dict__, "complete": False}
                break

            def make_lane(session):
                async def lane():
                    sample, _ = await timed_request(session, tool, args)
                    return sample
                return lane

            row = await measure([make_lane(session) for session in sessions], opts.samples)
            row["first_before_warmup"] = {
                "ms": round(first.ms, 3), "text_bytes": first.text_bytes, "error": None,
            }
            row["same_as_first"] = row.get("result_digest") == first.digest
            rows[case] = row
            if not all(row.get(k) for k in ("complete", "same_result", "same_as_first")):
                break
        ends = []
        for session, ws_args in zip(sessions, workspace_args):
            after, data = await timed_request(session, "workspace_info", ws_args)
            if after.error:
                ends.append({"error": after.error})
            else:
                ends.append(scope_build(data, required, opts.read_only))
    stable = all(end.get("running") == starts[0]["running"] for end in ends)
    return {
        "format": 1, "build_before": starts, "build_after": ends,
        "same_running_build": stable, "session": "read-only" if opts.read_only else "standard",
        "cold": reported_cold(opts.owner_restarted),
        "fresh_relay_initialize_ms": stats(cold_init_ms),
        "first_workspace_after_list_ms": stats(first_workspace_ms),
        "samples_per_cohort": opts.samples, "warmup_waves": WARMUPS,
        "max_concurrent_sessions": opts.concurrency, "cases": rows,
        "ok": stable and set(rows) == set(opts.cases) and all(
            row.get("complete") and row.get("same_result") and row.get("same_as_first")
            for row in rows.values()
        ),
    }


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true", help="opt in to local MCP reads")
    parser.add_argument("--case", action="append", choices=CASES, dest="cases")
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 3, 4), default=2)
    parser.add_argument("--samples", type=int, choices=range(4, 25), default=DEFAULT_SAMPLES)
    parser.add_argument("--read-only", action="store_true", help="use the local restricted relay")
    parser.add_argument("--expect-build", help="fail before sampling if running build differs")
    parser.add_argument("--owner-restarted", action="store_true",
                        help="annotation only: owner reported a prior restart; cold is unverified")
    opts = parser.parse_args(argv)
    opts.cases = list(dict.fromkeys(opts.cases or ("readme-read24", "workspace-info")))
    if len(opts.cases) > 2:
        parser.error("select at most two lightweight cases")
    if opts.samples % opts.concurrency:
        parser.error("samples must be a multiple of concurrency")
    if opts.owner_restarted and opts.concurrency != 1:
        parser.error("a reported restart can only be annotated with a single SDK session")
    return opts


class ReleaseMetricsTests(unittest.IsolatedAsyncioTestCase):
    def test_nearest_rank_and_observational_cold_labels(self):
        self.assertEqual(stats(range(1, 13)), {"n": 12, "p50": 6.5, "p95": 12})
        self.assertEqual(stats([]), {"n": 0, "p50": None, "p95": None})
        self.assertFalse(reported_cold(False)["owner_restart_reported"])
        self.assertFalse(reported_cold(True)["server_cold_verified"])

    def test_utf8_bytes_and_stable_result_not_stats(self):
        from types import SimpleNamespace
        raw = '{"stats":{"write_ops":0},"result":{"b":2,"a":"\u044f"}}'
        reply = SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=raw)])
        value, size, error = decoded(reply, "run_code")
        self.assertEqual(size, len(raw.encode("utf-8")))
        self.assertGreater(size, len(raw))
        self.assertIsNone(error)
        self.assertEqual(digest(value), digest({"a": "\u044f", "b": 2}))

    async def test_wave_lanes_overlap_without_timing_threshold(self):
        both_entered = asyncio.Event()
        entered = []

        async def lane(index):
            entered.append(index)
            if len(entered) == 2:
                both_entered.set()
            await both_entered.wait()
            return index

        observed, _ = await asyncio.wait_for(run_wave([lambda: lane(1), lambda: lane(2)]), 3)
        self.assertEqual(observed, [1, 2])

    async def test_calibrated_cohorts_have_equal_sample_counts(self):
        called = [0, 0]

        async def lane(index):
            called[index] += 1
            return Sample(1, 4, digest=digest("same"))

        outcome = await measure([lambda: lane(0), lambda: lane(1)], 8)
        self.assertTrue(outcome["complete"])
        self.assertTrue(outcome["same_result"])
        self.assertEqual(outcome["serial"]["latency_ms"]["n"], 8)
        self.assertEqual(outcome["parallel"]["latency_ms"]["n"], 8)
        self.assertEqual(outcome["parallel"]["wave_ms"]["n"], 4)
        self.assertEqual(called, [14, 6])

    async def test_stop_after_first_sampled_error_without_retry(self):
        count = 0

        async def lane():
            nonlocal count
            count += 1
            return Sample(1, 0, error="mcp_error") if count > WARMUPS else Sample(1, 4, digest="ok")

        outcome = await measure([lane], 4)
        self.assertEqual(count, WARMUPS + 1)
        self.assertFalse(outcome["complete"])
        self.assertEqual(outcome["serial"]["errors"], {"mcp_error": 1})

    def test_cli_has_bounded_fixture_choices(self):
        opts = arguments(["--live", "--concurrency", "1", "--owner-restarted"])
        self.assertEqual(opts.cases, ["readme-read24", "workspace-info"])
        self.assertFalse(reported_cold(opts.owner_restarted)["server_cold_verified"])


def main(argv=None):
    try:
        output = asyncio.run(live(arguments(argv)))
    except ProtocolIssue as exc:
        output = {"ok": False, "error": str(exc)}
    except Exception:
        output = {"ok": False, "error": "sdk_transport_or_benchmark_error"}
    print(json.dumps(output, ensure_ascii=True, sort_keys=True))
    return 0 if output["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
