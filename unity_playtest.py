"""Bounded Play Mode checks over ProjectFilesScene v1. No eval, input injection or implicit stop.

'plan' is local. 'observe' samples an existing Play session; it never owns it.
'run' uses a single-use editor lease and the editor's own cleanup watchdog.
The private isolated driver for synthetic input is not installed in production.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import math
import re
import secrets
import time

import outcomes
from project_scopes import normalize_rel_path, scope_root_key
from unity_editor import EditorIdentity, matches_editor_context, parse_editor_state, parse_project_identity
from unity_scene_api import _ok, _page, _scene

# Not controlled by the request, a manifest, an environment variable or an editor reply.
_OWNED_PLAY_VERIFIED = False
_TRANSITIONS = ("appeared", "removed", "changed", "moved", "rigidbody_moved")
_COLLIDER_TYPES = ("BoxCollider", "SphereCollider", "CapsuleCollider", "MeshCollider",
                   "TerrainCollider", "CharacterController", "WheelCollider")
_TRACE = re.compile(r"(?:^|[/\\( ])([A-Za-z0-9_.-]{1,90}\.cs):([1-9][0-9]{0,7})\b")


class _Blocked(Exception):
    pass


def _require(condition, code="UNITY_PLAY_EVIDENCE_INVALID"):
    if not condition:
        raise _Blocked(code)


def _input(condition):
    if not condition:
        raise ValueError("Invalid Unity playtest. Use exact scene object paths, typed checks and bounded options.")


def _path(value):
    _input(isinstance(value, str) and 1 <= len(value) <= 200 and value.isprintable()
           and normalize_rel_path(value) == value and all(p.strip() == p for p in value.split("/")))
    return value


def _number(v):
    return type(v) in (float, int) and -1e12 <= v <= 1e12


def _steps(checks, actions):
    _input(isinstance(checks, (list, tuple)) and 1 <= len(checks) <= 12
           and isinstance(actions, (list, tuple)) and len(actions) <= 4)
    result, inputs = [], []
    for row in checks:
        _input(isinstance(row, dict))
        op = row.get("op")
        _input(op in (*_TRANSITIONS, "exists", "active", "component", "value",
                      "collider", "collider_state", "animator_state"))
        step = dict(op=op, path=_path(row.get("path")))
        if op == "collider_state":
            component, field = row.get("component"), row.get("field")
            _input(component in _COLLIDER_TYPES and field in ("enabled", "is_trigger"))
            step.update(component=component, field=field)
        if op == "animator_state":
            layer, state = row.get("layer"), row.get("state")
            _input(type(layer) is int and 0 <= layer <= 31
                   and isinstance(state, str) and 3 <= len(state) <= 180 and state.isprintable()
                   and "." in state and all(part and part.strip() == part for part in state.split(".")))
            step.update(layer=layer, state=state)
        if op in ("value", "changed", "component"):
            name = row.get("component")
            _input(isinstance(name, str) and len(name) <= 80 and name.isidentifier())
            step["component"] = name
        if op in ("value", "changed"):
            key = row.get("property")
            _input(isinstance(key, str) and len(key) <= 100 and all(k.isidentifier() for k in key.split(".")))
            step["property"] = key
        if op not in _TRANSITIONS:
            expected = row.get("equals")
            _input(type(expected) is bool or (op == "value" and _number(expected)))
            step["equals"] = expected
        if op in ("moved", "rigidbody_moved"):
            distance = row.get("minimum")
            _input(_number(distance) and 0 < distance <= 1e6)
            step["minimum"] = distance
        _input(row.keys() == step.keys())
        result.append(step)
    for row in actions:
        _input(isinstance(row, dict) and row.get("op") in ("click", "impulse"))
        action = dict(op=row["op"], path=_path(row.get("path")))
        if row["op"] == "impulse":
            v = row.get("vector")
            _input(isinstance(v, (list, tuple)) and len(v) == 3 and
                   all(_number(x) and abs(x) <= 100 for x in v) and any(v))
            action["vector"] = list(v)
        _input(row.keys() == action.keys())
        inputs.append(action)
    return result, inputs


def _query(index, step):
    query = dict(key=str(index), path=step["path"], offset=0, limit=2, fields=[])
    op = step["op"]
    if op in ("component", "value", "changed", "rigidbody_moved"):
        query["fields"].append("components")
    if op in ("moved", "rigidbody_moved"):
        query["fields"].append("position")
    if op in ("collider", "collider_state"):
        query["fields"].append("colliders")
    if op == "animator_state":
        query["fields"].append("animator_state")
        query.update(animatorLayer=step["layer"], animatorState=step["state"])
    if "property" in step:
        query["fields"].append("inspection")
        query.update(inspectComponent=step["component"], properties=[step["property"]])
    return query


def _property(item, step):
    info = item["inspection"]
    if not info or item["components"].count(step["component"]) != 1 or len(info["properties"]) != 1:
        return None
    field = info["properties"][0]
    if not field["available"]:
        return None
    value, kind = field.get("value"), field["kind"]
    if ((kind == "Boolean" and type(value) is bool)
            or (kind in ("Integer", "Enum") and type(value) is int and _number(value))
            or (kind == "Float" and _number(value))):
        return kind, value
    return None


def _verdict(step, a, b):
    """Use path membership, not a claim that a missing object was destroyed."""
    op = step["op"]
    row = dict(step, verified=False, passed=None)
    if len(b) > 1 or (op in _TRANSITIONS and len(a) > 1):
        return dict(row, code="UNITY_PLAY_AMBIGUOUS")
    if op in ("appeared", "removed"):
        row.update(before=bool(a), after=bool(b))
        passed = (bool(a), bool(b)) == (op == "removed", op == "appeared")
    elif op == "exists":
        row["actual"] = bool(b)
        passed = bool(b) is step["equals"]
    elif not b or (op in _TRANSITIONS and not a):
        return dict(row, code="UNITY_PLAY_TARGET_MISSING")
    elif op in _TRANSITIONS and a[0]["id"] != b[0]["id"]:
        return dict(row, code="UNITY_PLAY_OBJECT_CHANGED")
    elif op in ("moved", "rigidbody_moved"):
        if op == "rigidbody_moved" and any(
                "Rigidbody" not in obj["components"] or not obj["activeInHierarchy"] for obj in (a[0], b[0])):
            return dict(row, code="UNITY_PLAY_RIGIDBODY_MISSING")
        row.update(distance=math.dist(a[0]["position"], b[0]["position"]), basis="world_displacement")
        passed = row["distance"] >= step["minimum"]
    elif op == "collider_state":
        hits = [c for c in b[0]["colliders"] if c["type"] == step["component"]]
        if not hits:
            return dict(row, code="UNITY_PLAY_COLLIDER_UNAVAILABLE")
        if len(hits) != 1:
            return dict(row, code="UNITY_PLAY_COMPONENT_AMBIGUOUS")
        actual = hits[0]["trigger" if step["field"] == "is_trigger" else "enabled"]
        row.update(actual=actual, basis="collider_component_flag")
        passed = actual is step["equals"]
    elif op == "animator_state":
        observed = b[0]["animator_state"]
        if observed is None:
            return dict(row, code="UNITY_PLAY_ANIMATOR_UNAVAILABLE")
        actual = observed["matches"]
        row.update(actual=actual, basis="animator_current_state")
        passed = actual is step["equals"]
    elif op in ("value", "changed"):
        last = _property(b[0], step)
        first = _property(a[0], step) if op == "changed" else None
        if not last or (op == "changed" and (not first or first[0] != last[0])):
            return dict(row, code="UNITY_PLAY_PROPERTY_UNAVAILABLE")
        row["actual"] = last[1]
        if op == "changed":
            row["before"] = first[1]
            passed = first[1] != last[1]
        else:
            passed = (type(last[1]) is bool) == (type(step["equals"]) is bool) and last[1] == step["equals"]
    else:
        if op == "component":
            value = step["component"] in b[0]["components"]
        elif op == "collider":
            value = b[0]["activeInHierarchy"] and any(c["enabled"] for c in b[0]["colliders"])
        else:
            value = b[0]["activeInHierarchy"]
        row["actual"] = value
        passed = value is step["equals"]
    return dict(row, verified=True, passed=passed)


def _console_report(sample, identity):
    _require(sample.instance_id in (None, identity.instance) and sample.project_root in (None, identity.root),
             "UNITY_PLAY_CONTEXT_MISMATCH")
    result = dict(available=sample.ok, complete=sample.ok and sample.complete,
                  scope="editor_error_sample_not_attributed_to_scenario", errors=[])
    if sample.ok:
        for raw in sample.entries[:8]:
            entry = raw if isinstance(raw, dict) else {"message": raw}
            message = entry.get("message") or entry.get("text")
            stack = entry.get("stackTrace") or entry.get("stacktrace")
            trace = stack[:3000] if isinstance(stack, str) else ""
            result["errors"].append(dict(
                message=outcomes._diagnostic(message[:1200], 180),
                stack_present=bool(trace),
                frames=[dict(file=f, line=int(n)) for f, n in _TRACE.findall(trace)[:4]],
            ))
    return result


def _publish(report):
    code = report.get("code")
    failed = report["status"] == "failed"
    incomplete = code is not None or report["status"] != "passed"
    verification = "failed" if failed else "incomplete" if incomplete else "passed"
    outcomes.verify("unity.playtest", state=verification, required=True)
    issue = None
    if code:
        issue = outcomes.Issue(code, "verify", "error", "inspect_first",
                               "Inspect Play state, scope and evidence. Do not replay actions or stop an unowned session.")
    effect = report["effect"]
    status = "unknown" if effect == "unknown" else "failed" if failed else "partial" if incomplete else "ok"
    outcomes.record("unity.playtest", state=status, effect=effect, issue=issue)
    report.update(passed=not incomplete, check_before_retry=effect != "none")
    return report


def build_playtest_api(*, resolve, readonly, check, call, fresh, console, bounded=nullcontext, fatal=(),
                       driver=None, clock=time.monotonic, sleep=time.sleep, editor_lifecycle=False, request_deadline=None):
    """The driver, if installed by the host, must atomically enforce lease + deadline on every effect."""

    def playtest(checks, *, project, scene, mode="plan", timeout=25, interval_ms=200, actions=(), frames=0):
        """Plan (default), observe existing Play, or mode='run' to start, check and exit an owned Play session.
        Use exact object paths and a single open scene. Live run requires ProjectFilesScene.cs and no actions/frames."""
        _input(isinstance(project, str) and 0 < len(project) <= 512 and project.strip() == project
               and project.isprintable())
        _input(mode in ("plan", "observe", "run") and type(timeout) is int and 1 <= timeout <= 90
               and type(interval_ms) is int and 1 <= interval_ms <= 2000
               and type(frames) is int and 0 <= frames <= 4 and interval_ms < timeout * 1000)
        steps, inputs = _steps(checks, actions)
        ws = resolve(project, path="Assets")
        _scene(ws, scene)
        check()
        enabled = editor_lifecycle or (_OWNED_PLAY_VERIFIED and driver is not None)
        report = dict(version=1, mode=mode, scene=scene, run_enabled=enabled, effect="none",
                      actions_enabled=enabled and not editor_lifecycle, status="planned", ready=False, observed=False, started=False, stopped=False,
                      restored=None, checks=[], actions=[], frames=[], console=None)
        if mode == "plan":
            report.update(checks=steps, actions=inputs, requested_frames=frames, timeout=timeout,
                          interval_ms=interval_ms, requires_owned_session=bool(inputs or frames), passed=None)
            return report
        owned = mode == "run"
        if (owned and not enabled) or (not owned and (inputs or frames)):
            report.update(status="blocked", code="UNITY_PLAY_SESSION_UNVERIFIED" if owned
                          else "UNITY_PLAY_OWNERSHIP_REQUIRED")
            return _publish(report)

        if owned and editor_lifecycle and (inputs or frames):
            report.update(status="blocked", code="UNITY_PLAY_ACTIONS_UNSUPPORTED")
            return _publish(report)

        deadline = clock() + timeout
        if request_deadline:
            deadline = min(deadline, request_deadline() - .15)
        editor_id = None
        identity = None
        nonce = None
        generation = 0
        queries = [_query(i, step) for i, step in enumerate(steps)]

        def gate():
            _require(clock() < deadline, "UNITY_PLAY_TIMEOUT")
            check()
            _require(not readonly(ws) and not ws.active_scope().is_file_excluded(scene.casefold()),
                     "UNITY_PLAY_ACCESS_DENIED")

        def pause(seconds):
            until = clock() + seconds
            while True:
                gate()
                remaining = until - clock()
                if remaining <= 0:
                    return
                sleep(min(.05, remaining, max(0, deadline - clock())))

        def context(*, edit=False, wait=False):
            nonlocal identity
            gate()
            # The generic MCP state cache can remain at "playmode_transition"
            # throughout Play. A fresh, editor-local lease check binds the process,
            # active scene and actual Play state even with domain reload disabled.
            if owned and editor_lifecycle and report["started"] is True and not edit:
                lifecycle("status", "playing")
                return
            current = parse_project_identity(fresh("mcpforunity://project/info", deadline), ws)
            _require(current, "UNITY_PLAY_CONTEXT_MISMATCH")
            for attempt in range(4 if wait or (edit and editor_lifecycle) else 1):
                gate()
                start = clock()
                raw = fresh("mcpforunity://editor/state", deadline)
                data = raw.get("data", raw)
                if (edit and editor_lifecycle and attempt < 3
                        and data.get("staleness", {}).get("is_stale") is True):
                    pause(.35)
                    continue
                # editor_state@2 publishes the instance under unity. project/info can
                # omit it. Validate the project root separately on every observation.
                unity = data.get("unity", {})
                _require(isinstance(unity, dict), "UNITY_PLAY_CONTEXT_MISMATCH")
                _ok(unity)
                nested = unity.get("instance_id")
                if nested is not None:
                    _require(isinstance(nested, str) and nested and nested.strip() == nested
                             and raw.get("instance_id", nested) == nested, "UNITY_PLAY_CONTEXT_MISMATCH")
                    raw = dict(raw, instance_id=nested)
                state = parse_editor_state(raw, now=start)
                resolved = EditorIdentity(current.root, current.instance or state.instance)
                _require(state.current(now=clock(), max_age=5) and state.instance
                         and state.instance == resolved.instance and (identity is None or resolved == identity)
                         and state.scene_path == scene and matches_editor_context(ws, resolved, state),
                         "UNITY_PLAY_CONTEXT_MISMATCH")
                identity = resolved
                editor = data.get("editor", {})
                play = editor.get("play_mode", {})
                ready = data.get("advice", {})
                _require(isinstance(ready, dict), "UNITY_PLAY_NOT_READY")
                compilation = editor.get("compilation", {})
                _require(isinstance(compilation, dict) and all(
                    src.get(k, False) is False for src in (raw, data, editor, play, compilation)
                    for k in ("is_paused", "isPaused", "is_compiling", "isCompiling", "is_updating",
                              "isUpdating", "timed_out", "cancelled", "check_before_retry")
                ), "UNITY_PLAY_NOT_READY")
                if owned and editor_lifecycle:
                    _require(all(data.get(k, {}).get(flag, False) is False for k, flag in (
                        ("compilation", "is_compiling"), ("compilation", "is_domain_reload_pending"),
                        ("assets", "is_updating"), ("tests", "is_running"))), "UNITY_PLAY_NOT_READY")
                if edit:
                    _require(state.stable_edit, "UNITY_PLAY_EDIT_REQUIRED")
                    return
                if (state.mode == "play" and state.changing is False and play.get("is_paused") is False
                        and ready.get("ready_for_tools", True) is True):
                    return
                if wait and (state.changing or state.mode == "play" or owned):
                    pause(.1)
                else:
                    break
            raise _Blocked("UNITY_PLAY_NOT_READY")

        def snapshot():
            nonlocal generation
            body = dict(assets=(ws.root / "Assets").as_posix(), scene=scene, refresh=True, queries=queries)
            if owned and editor_lifecycle:
                body["playLease"] = nonce
            encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
            _require(len(encoded.encode("utf-16-le")) <= 64000)
            gate()
            reply = call("execute_custom_tool", dict(tool_name="project_files_scene", parameters={"request": encoded}))
            gate()
            _ok(reply)
            _require(reply.get("success") is True)
            data = reply.get("data")
            _ok(data)
            gen = data.get("generation")
            _require(type(data.get("version")) is int and data["version"] == 1 and data.get("scene") == scene
                     and data.get("playing") is True and data.get("rebuilt") is True
                     and all(data.get(k, True) is True for k in ("is_playing", "isPlaying"))
                     and all(data.get(k, False) is False for k in
                             ("is_changing", "isChanging", "is_paused", "isPaused", "is_compiling", "isCompiling"))
                     and type(gen) is int and gen > generation)
            for key in ("project_root", "projectRoot", "assets"):
                if key in data:
                    expected = ws.root / "Assets" if key == "assets" else ws.root
                    _require(isinstance(data[key], str) and scope_root_key(data[key]) == scope_root_key(expected))
            _require(all(data.get(k, identity.instance) == identity.instance for k in ("instance_id", "instanceId")))
            rows = data.get("results")
            _require(isinstance(rows, list) and len(rows) == len(queries))
            objects, paths, ids, inspections, animators = [], {}, {}, {}, {}
            for row, query in zip(rows, queries):
                _require(isinstance(row, dict) and row.get("key") == query["key"])
                page = _page(row, query)
                items = page["objects"]
                # Two checks of one path must describe the same objects in this RPC.
                signature = (page["matched"], tuple(obj["id"] for obj in items))
                _require(paths.setdefault(query["path"], signature) == signature)
                for obj in items:
                    _require(obj["active"] or not obj["activeInHierarchy"])
                    known = ids.setdefault(obj["id"], {})
                    for key, value in obj.items():
                        if key not in ("inspection", "animator_state"):
                            _require(known.setdefault(key, value) == value)
                    if "animator_state" in query["fields"]:
                        key = (obj["id"], query["animatorLayer"], query["animatorState"])
                        value = obj["animator_state"]
                        _require(animators.setdefault(key, value) == value)
                        # At most one of the requested full paths can match the same layer.
                        if value is not None and value["matches"]:
                            layer = key[:2]
                            _require(animators.setdefault(layer, key[2]) == key[2])
                    if "inspection" in query["fields"]:
                        # The map is local to this verified scene/instance and generation.
                        # Distinguish an absent record, an unavailable value, and typed JSON.
                        component, (prop,) = query["inspectComponent"], query["properties"]
                        info = obj["inspection"]
                        fields = info["properties"] if info else []
                        field = fields[0] if fields else None
                        stamp = None if field is None else (
                            field["available"], field["kind"], "value" in field,
                            json.dumps(field.get("value"), sort_keys=True, allow_nan=False),
                        )
                        key = (identity.root, identity.instance, scene, obj["id"], component, prop)
                        _require(inspections.setdefault(key, stamp) == stamp)
                objects.append(items)
            generation = gen
            return objects

        def lifecycle(action, expected):
            nonlocal editor_id
            gate()
            assets = (ws.root / "Assets").as_posix()
            payload = dict(action=action, scene=scene, assets=assets, lease=nonce, editor=editor_id)
            if action == "start":
                duration = int((deadline - clock()) * 1000)
                _require(duration >= 500, "UNITY_PLAY_TIMEOUT")
                payload["durationMs"] = duration
            reply = call("execute_custom_tool", dict(tool_name="project_files_playtest",
                                                   parameters={"request": json.dumps(payload)}))
            _ok(reply)
            data = reply["data"]
            _ok(data)
            editor = data.get("editor")
            _require(reply.get("success") is True and type(data.get("version")) is int and data["version"] == 1
                     and data.get("lease") == nonce and data.get("scene") == scene
                     and scope_root_key(data["assets"]) == scope_root_key(assets)
                     and isinstance(editor, str) and re.fullmatch("[0-9a-f]{32}", editor)
                     and editor_id in (None, editor), "UNITY_PLAY_OWNERSHIP_UNKNOWN")
            editor_id = editor
            _require(data.get("phase") in ((expected,) if isinstance(expected, str) else expected), "UNITY_PLAY_NOT_READY" if action == "prepare"
                     else "UNITY_PLAY_OWNERSHIP_UNKNOWN")
            return data

        def wait_transition(playing):
            # Probe a read-only resource during reconnect. The Unity plugin may
            # cache is_changing=True for the whole game. Only the editor's current
            # receipt for this exact lease can prove a completed transition.
            target = "playing" if playing else "ended"
            intermediate = ("queued", "starting", "entering") if playing else ("finishing", "stopping", "exiting")
            pause(1)
            while True:
                pause(.45)
                try:
                    raw = fresh("mcpforunity://project/info", deadline)
                except fatal:
                    raise
                except InterruptedError:
                    raise
                except (RuntimeError, ValueError, OSError):
                    continue
                current = parse_project_identity(raw, ws)
                if current is None:
                    continue
                _require(current.root == identity.root and current.instance in (None, identity.instance),
                         "UNITY_PLAY_CONTEXT_MISMATCH")
                proof = lifecycle("status", (target, "busy", *intermediate))
                if proof["phase"] == target:
                    return proof

        def receipt(result, expected):
            _ok(result)
            _require(result.get("lease") == nonce and result.get("scene") == scene
                     and result.get("instance") == identity.instance and result.get("root") == identity.root
                     and result.get(expected) is True,
                     "UNITY_PLAY_OWNERSHIP_UNKNOWN")
            return result

        def measure():
            nonlocal nonce
            if owned:
                context(edit=True)
                nonce = secrets.token_hex(16)
                if editor_lifecycle:
                    prepared = lifecycle("prepare", "prepared")
                    report.update(scene_dirty_before=prepared.get("dirty"), roots_before=prepared.get("roots"))
                    report.update(started=None, effect="unknown")
                    lifecycle("start", "queued")
                    wait_transition(True)
                    report.update(started=True, effect="applied", state_source="editor_lease")
                else:
                    start_isolated()
            if not (owned and editor_lifecycle):
                context(wait=True)
            report["ready"] = True
            before = snapshot()
            context()
            for index, action in enumerate(inputs):
                gate()
                report["effect"] = "unknown"
                ack = receipt(driver.perform(nonce, index, action, deadline), "applied")
                _require(type(ack.get("index")) is int and ack["index"] == index and ack.get("op") == action["op"])
                report["effect"] = "applied"
                report["actions"].append(dict(index=index, op=action["op"], applied=True))
                context()
            for i in range(max(1, frames)):
                pause(interval_ms / 1000 / max(1, frames))
                if frames:
                    context()
                    gate()
                    frame = receipt(driver.capture(nonce, i, deadline), "attached")
                    slot = frame.get("image")
                    _require(type(slot) is int and 1 <= slot <= 6
                             and (not report["frames"] or slot > report["frames"][-1])
                             and type(frame.get("index")) is int and frame["index"] == i)
                    report["frames"].append(slot)
            context()
            after = snapshot()
            context()
            report.update(observed=True, generation=generation, basis="two_play_snapshots",
                          checks=[_verdict(step, a, b) for step, a, b in zip(steps, before, after)])
            gate()
            _, sample = console(dict(action="get", count="8", types=["error"],
                                     include_stacktrace=True, format="detailed"))
            context()
            report["console"] = _console_report(sample, identity)
            if any(c["passed"] is False for c in report["checks"]):
                report.update(status="failed", code="UNITY_PLAY_ASSERTION_FAILED")
            elif not all(c["verified"] for c in report["checks"]):
                report.update(status="incomplete", code="UNITY_PLAY_CHECK_INCOMPLETE")
            elif not report["console"]["complete"] or report["console"]["errors"]:
                report.update(status="incomplete", code="UNITY_PLAY_CONSOLE_REVIEW")
            else:
                report.update(status="passed")

        def start_isolated():
            # reserve must independently verify the disposable project, exclusive
            # ownership and explicit user authority. Never accept an API-side flag.
            gate()
            proof = receipt(driver.reserve(ws, scene, identity, nonce, deadline), "isolated")
            _require(proof.get("authorized") is True and proof.get("exclusive") is True
                     and proof.get("clean") is True, "UNITY_PLAY_AUTHORITY_REQUIRED")
            gate()
            report.update(started=None, effect="unknown")
            receipt(driver.start(nonce, deadline), "started")
            report.update(started=True, effect="applied")

        with bounded(deadline):
            try:
                try:
                    measure()
                finally:
                    # Never guess whether start succeeded. A host watchdog, not an
                    # expired/cancelled client request, owns abandoned test sessions.
                    if report["started"] is True:
                        report.update(stopped=None, restored=None)
                        context()
                        gate()
                        if editor_lifecycle:
                            lifecycle("finish", "finishing")
                            cleanup = wait_transition(False)
                            report.update(scene_dirty_after=cleanup.get("dirty"), roots_after=cleanup.get("roots"))
                            report["stopped"] = True
                            _require(cleanup.get("dirty") is report["scene_dirty_before"]
                                     and cleanup.get("roots") == report["roots_before"],
                                     "UNITY_PLAY_RESTORE_UNVERIFIED")
                        else:
                            cleanup = receipt(driver.finish(nonce, deadline), "stopped")
                            report["stopped"] = True
                            context(edit=True)
                        report["restored"] = cleanup.get("restored") is True
                        _require(report["restored"], "UNITY_PLAY_RESTORE_UNVERIFIED")
                    gate()
            except fatal:
                raise
            except Exception as exc:
                timed_out = isinstance(exc, TimeoutError) or clock() >= deadline
                code = ("UNITY_PLAY_TIMEOUT" if timed_out else
                        "UNITY_PLAY_CANCELLED" if isinstance(exc, InterruptedError) else
                        str(exc) if isinstance(exc, _Blocked) else "UNITY_PLAY_EVIDENCE_INVALID")
                if report["started"] is True and report["stopped"] is not True:
                    report["effect"] = "unknown"
                report.update(status="incomplete" if report["ready"] or report["effect"] != "none" else "blocked",
                              code=code)
        return _publish(report)

    return {"playtest": playtest}
