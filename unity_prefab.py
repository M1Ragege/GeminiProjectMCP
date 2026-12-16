"""Targeted Unity asset evidence. No project index refresh or editor needed.

Only an explicit asset set and its .meta files are examined. Unity YAML is not
a general interchange format: observations are never an exhaustive graph, an
authorization to write, or proof that an unseen reference is missing.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
import re

from project_scopes import scope_root_key
from unity_index import is_builtin_unity_guid, normalize_guid
from workspace import WorkspaceError


_TEXT = {".prefab", ".mat", ".unity", ".asset", ".anim", ".controller"}
_MODEL = {".fbx", ".obj", ".glb", ".gltf", ".blend", ".dae"}
_IMAGE = {".png", ".jpg", ".jpeg", ".tga", ".psd", ".exr", ".tif", ".tiff"}
_EXT = _TEXT | _MODEL | _IMAGE | {".cs", ".shader"}
_HEADER = re.compile(r"--- !u!([0-9]{1,10}) &(-?[0-9]{1,19})(?: stripped)? *")
_FID = re.compile(r"-?(?:0|[1-9][0-9]{0,18})")
_SHA = re.compile(r"[0-9a-f]{64}")
_POINTER = re.compile(
    r"(?:- )?(?:([A-Za-z_][A-Za-z0-9_.]{0,79}): *)?"
    r"\{ *fileID: *(-?[0-9]{1,19})(?:, *guid: *([a-fA-F0-9]{32})"
    r"(?:, *type: *[0-9]{1,3})?)? *\}")
# Unity wraps long flow pointers after the GUID. The full scene stream and
# bounded prefab reports share this exact two-line form, not general YAML.
_WRAPPED_POINTER_HEAD = re.compile(
    r"(?:- )?(?:[A-Za-z_][A-Za-z0-9_.]{0,79}: *)?"
    r"\{ *fileID: *-?[0-9]{1,19}, *guid: *[a-fA-F0-9]{32},")
_WRAPPED_POINTER_TAIL = re.compile(r"type: *[0-9]{1,3} *\}")
_SETTINGS = {
    "globalScale", "useFileScale", "useFileUnits", "importAnimation", "importBlendShapes",
    "materialImportMode", "materialLocation", "materialSearch", "addColliders",
    "importCameras", "importLights", "isReadable", "meshCompression", "generateSecondaryUV",
    "textureType", "sRGBTexture", "enableMipMap", "alphaIsTransparency", "maxTextureSize",
}
_FEATURE = {"23": "MeshRenderer", "33": "MeshFilter", "64": "MeshCollider", "65": "BoxCollider",
            "135": "SphereCollider", "136": "CapsuleCollider", "137": "SkinnedMeshRenderer",
            "205": "LODGroup", "21": "Material", "1001": "PrefabInstance"}
_MAX_CHARS = 262144
_MAX_EVENTS = 1024
_MAX_LINE_CHARS = 4096
# Two canonical byte scalars within Unity Mesh (class 43), not PPtrs or YAML records.
_MESH_HEX_PREFIX = re.compile(r"(?:  m_IndexBuffer|    _typelessdata): ([0-9a-fA-F]+)")
_MESH_HEX_FRAGMENT = re.compile(r"[0-9a-fA-F]+")
_FULL_SCENE_MAX_DOCUMENTS = 100_000
_FULL_SCENE_MAX_EVENTS = 262_144


def _digest(value, *, tick=None):
    if tick is None:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    # Fingerprint large but bounded collections without making a second, giant JSON string.
    digest = hashlib.sha256()
    batch = []
    for chunk in json.JSONEncoder(sort_keys=True, separators=(",", ":")).iterencode(value):
        batch.append(chunk)
        if len(batch) >= 4096:
            tick()
            digest.update("".join(batch).encode())
            batch.clear()
    if batch:
        digest.update("".join(batch).encode())
    tick()
    return digest.hexdigest()


def _path(path):
    if (not isinstance(path, str) or not 8 <= len(path) <= 240 or not path.startswith("Assets/")
            or re.search(r'[\\\x00-\x1f<>:"|?*~\ud800-\udfff]', path)
            or any(not part or part.endswith((" ", ".")) or part.startswith(".")
                   for part in path.split("/")) or _ext(path) not in _EXT):
        raise ValueError("Use a canonical supported path under Assets/ without aliases.")
    return path


def _ext(path):
    return "." + path.rsplit(".", 1)[-1].lower()


def _id(raw):
    return (_FID.fullmatch(raw) is not None and raw != "-0"
            and -(2**63) <= int(raw) < 2**63)


def _check_scope(scope, paths):
    if any(scope.is_file_excluded(p.casefold() + suffix) for p in paths for suffix in ("", ".meta")):
        raise WorkspaceError("Unity asset outside the selected project scope.")


def _plan_request(change, paths):
    if change is None:
        return None
    if not isinstance(change, dict) or not isinstance(change.get("op"), str):
        raise ValueError("Use a change dictionary with an op.")
    op = change["op"]
    expected = {"op"}
    if op in ("create_prefab", "create_variant"):
        expected.add("target")
        if _ext(_path(change.get("target"))) != ".prefab":
            raise ValueError("Expected a new Assets/...prefab target.")
        if change["target"].casefold() in {p.casefold() for p in paths}:
            raise ValueError("Never overwrite a source or consumer.")
    elif op == "model_update":
        expected.add("candidate")
        if (change.get("candidate") not in paths[1:] or _ext(paths[0]) not in _MODEL
                or _ext(paths[0]) != _ext(change["candidate"])):
            raise ValueError("Supply a same-format staged model in related.")
    elif op not in ("edit_prefab", "apply_overrides", "revert_overrides", "import_settings",
                    "materials", "collider", "lod_group"):
        raise ValueError("Unsupported asset operation.")
    if change.keys() != expected:
        raise ValueError("Unexpected asset plan arguments.")
    if op in ("edit_prefab", "apply_overrides", "revert_overrides") and _ext(paths[0]) != ".prefab":
        raise ValueError("Expected a .prefab source.")
    if op in ("create_prefab", "create_variant") and _ext(paths[0]) not in _MODEL | {".prefab"}:
        raise ValueError("Expected a prefab or imported model source.")
    return dict(change)


def _read_part(path, *, exists, read, info, text, issues, sample_details=None):
    if not exists(path):
        issues.add("not_available")
        return None, ""
    data = read(path, _MAX_CHARS) if text else info(path)
    if not isinstance(data, dict) or data.get("path") != path:
        issues.add("unversioned")
        return None, ""
    sha = data.get("sha256")
    versioned = isinstance(sha, str) and _SHA.fullmatch(sha) is not None
    streamed = text and _ext(path) == ".unity" and data.get("read_only_large") is True
    stream_limited = False
    if streamed:
        stream_limited = data.get("stream_limited")
        size = data.get("bytes")
        # A complete digest describes the bytes, not the scope of YAML evidence.
        # Never accept a purported full digest for a prefix-only read.
        if (type(stream_limited) is not bool or type(size) is not int or size <= 0
                or stream_limited == versioned or (stream_limited and sha is not None)):
            raise WorkspaceError("Invalid streamed Unity scene sample.")
    if not versioned:
        issues.add("unversioned")
        if not stream_limited:
            return None, ""
    if not text:
        return sha, ""
    if not isinstance(data.get("text"), str) or len(data["text"]) > _MAX_CHARS:
        raise WorkspaceError("Invalid asset reader response.")
    if streamed:
        issues.add("large_scene_sample")
        if stream_limited:
            issues.add("stream_byte_limit")
        if sample_details is not None:
            sample_details.update(mode="bounded_prefix", file_bytes=size,
                                  sampled_chars=len(data["text"]), full_sha256=versioned)
    if streamed or data.get("truncated") is not False:
        issues.add("truncated")
    if not data["text"] or "\x00" in data["text"]:
        issues.add("invalid_text")
        return sha, ""
    return sha, data["text"]


def _metadata(text, issues, tick):
    guids, settings, ids = [], {}, set()
    importer = None
    prev = ""
    for i, line in enumerate(text.splitlines()):
        if i % 128 == 0:
            tick()
        if len(line) > 4096:
            prev = ""
            issues.add("long_line")
            continue
        key, _, value = line.strip().partition(":")
        value = value.strip()
        if line.startswith("guid:"):
            guids.append(normalize_guid(value))
        elif line.startswith(("ModelImporter:", "TextureImporter:", "PrefabImporter:")):
            importer = key
        elif key in _SETTINGS and re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,10})?", value):
            settings.setdefault(key, value)
        elif _id(key) and value and _id(value) and i > 0 and prev == "- first:":
            if len(ids) < 256:
                ids.add(value)
            else:
                issues.add("id_limit")
        prev = line.strip()
    guid = guids[0] if len(guids) == 1 else None
    if not guid or is_builtin_unity_guid(guid):
        guid = None
        issues.add("invalid_guid")
    return guid, importer, settings, ids


class _YamlObserver:
    """One line at a time, retaining only bounded structural observations."""

    def __init__(self, index, issues, tick, *, streaming=False, wrapped_pointers=False):
        self.index, self.issues, self.tick = index, issues, tick
        self.streaming = streaming
        self.wrapped_pointers = streaming or wrapped_pointers
        self.docs, self.edges, self.overrides, self.features = {}, [], [], Counter()
        self.owner = self.cls = self.prop_target = self.collection = None
        self.lines = self.events = 0
        self.opaque_mesh_payload_lines = 0
        self.stopped = False
        self.wrapped_pointer = None

    def _stop(self, issue):
        self.issues.add(issue)
        self.stopped = True
        return False

    def _admit(self, *, document=False):
        if document and len(self.docs) >= _FULL_SCENE_MAX_DOCUMENTS:
            return self._stop("object_limit")
        if self.events >= _FULL_SCENE_MAX_EVENTS:
            return self._stop("event_limit")
        self.events += 1
        return True

    def line(self, line, *, opaque_mesh_payload=False):
        self.lines += 1
        n = self.lines
        if n % 128 == 1:
            self.tick()
        if self.wrapped_pointer is not None:
            head, indent, start = self.wrapped_pointer
            self.wrapped_pointer = None
            if (line is not None and len(line) <= _MAX_LINE_CHARS
                    and len(line) - len(line.lstrip(" ")) > indent
                    and _WRAPPED_POINTER_TAIL.fullmatch(line.strip())):
                return self._pointer(head + " " + line.strip(), start)
            self.issues.add("unknown_reference")
            self.prop_target = None
        if line is None or len(line) > _MAX_LINE_CHARS:
            if line is None and opaque_mesh_payload and self.streaming and self.cls == "43":
                # A complete, lexically checked byte scalar cannot add a document,
                # pointer or override. Do not decode geometry or lose its owner.
                self.opaque_mesh_payload_lines += 1
                return True
            self.issues.add("long_line")
            if self.streaming:
                # A skipped line could have been a document boundary.
                self.owner = self.cls = self.prop_target = self.collection = None
            return True
        if (not self.streaming
                and len(self.docs) + len(self.edges) + len(self.overrides) >= _MAX_EVENTS):
            return self._stop("event_limit")
        if line.startswith("---"):
            self.owner = self.cls = self.prop_target = self.collection = None
            header = _HEADER.fullmatch(line)
            if not header or not _id(header[2]) or header[2] == "0":
                self.issues.add("invalid_header")
                return True
            cls, owner = header.groups()
            duplicate = owner in self.docs
            if duplicate:
                self.issues.add("duplicate_file_id")
            if self.streaming and not self._admit(document=not duplicate):
                return False
            self.owner, self.cls = owner, cls
            self.docs[owner] = cls
            if cls in _FEATURE:
                self.features[_FEATURE[cls]] += 1
            return True
        if self.owner is None:
            return True
        stripped = line.strip()
        if self.cls == "1001" and stripped.startswith("propertyPath:"):
            prop = stripped.partition(":")[2].strip()
            if self.prop_target and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.\[\]]{0,119}", prop):
                if self.streaming and not self._admit():
                    return False
                self.overrides.append({
                    "asset": self.index, "instance": self.owner, "property": prop,
                    "target_guid": self.prop_target[0], "target_id": self.prop_target[1], "line": n,
                })
            else:
                self.issues.add("unknown_override")
            self.prop_target = None
            return True
        if stripped.endswith(":") and not stripped.startswith("- "):
            self.collection = stripped[:-1] if stripped in {"m_Materials:", "m_LODs:", "m_Component:"} else None
        if "fileID:" not in stripped:
            return True
        if self.wrapped_pointers and stripped.endswith(",") and _WRAPPED_POINTER_HEAD.fullmatch(stripped):
            self.wrapped_pointer = (stripped, len(line) - len(line.lstrip(" ")), n)
            return True
        return self._pointer(stripped, n)

    def _pointer(self, stripped, n):
        match = _POINTER.fullmatch(stripped)
        if not match or not _id(match[2]):
            self.issues.add("unknown_reference")
            self.prop_target = None
            return True
        field, fid, guid = match.groups()
        field = field or self.collection or "item"
        guid = guid.lower() if guid else ""
        if self.cls == "1001" and field == "target":
            self.prop_target = (guid, fid) if guid and fid != "0" else None
        if fid != "0":
            if self.streaming and not self._admit():
                return False
            self.edges.append((self.index, self.owner, field, guid, fid, n))
        return True

    def observations(self):
        if self.wrapped_pointer is not None:
            self.issues.add("unknown_reference")
        if not self.docs:
            self.issues.add("no_serialized_documents")
        return self.docs, self.edges, self.overrides, dict(self.features)


def _yaml(text, index, issues, tick, *, wrapped_pointers=False, text_clipped=False):
    observer = _YamlObserver(index, issues, tick, wrapped_pointers=wrapped_pointers)
    lines = text.splitlines()
    if wrapped_pointers and text_clipped and lines and not text.endswith(("\n", "\r")):
        # A prefix can end immediately after a valid-looking "type: 2}" but
        # before other source text on that line. Do not close a pointer with it.
        lines.pop()
    for line in lines:
        if not observer.line(line):
            break
    return observer.observations()


# Match str.splitlines() while keeping at most one bounded pending line.
_LINE_ENDS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_SCENE_OBSERVATION_GAPS = {
    "long_line", "invalid_header", "duplicate_file_id", "unknown_reference", "unknown_override",
    "no_serialized_documents", "object_limit", "event_limit",
}


class _SceneLines:
    def __init__(self, observer):
        self.observer = observer
        self.pending = ""
        self.hex_digits = None
        self.after_cr = False

    def _continue_oversized(self, body):
        if self.pending is not None:
            if self.observer.cls == "43":
                room = _MAX_LINE_CHARS - len(self.pending)
                prefix = self.pending + body[:room]
                match = _MESH_HEX_PREFIX.fullmatch(prefix)
                if match:
                    self.hex_digits = match.end(1) - match.start(1)
                    body = body[room:]
            self.pending = None
        if self.hex_digits is not None and body:
            # Verify every fragment including the closing fragment. Retain only
            # a digit count, never the payload beyond the ordinary line cap.
            if _MESH_HEX_FRAGMENT.fullmatch(body):
                self.hex_digits += len(body)
            else:
                self.hex_digits = None

    def _emit_line(self):
        if self.pending is not None:
            return self.observer.line(self.pending)
        opaque = self.hex_digits is not None and self.hex_digits % 2 == 0
        return self.observer.line(None, opaque_mesh_payload=opaque)

    def __call__(self, chunk):
        if self.after_cr and chunk.startswith("\n"):
            chunk = chunk[1:]
        self.after_cr = chunk.endswith("\r")
        for piece in chunk.splitlines(keepends=True):
            ended = piece[-1] in _LINE_ENDS
            body = piece.rstrip(_LINE_ENDS) if ended else piece
            if self.pending is None or len(self.pending) + len(body) > _MAX_LINE_CHARS:
                self._continue_oversized(body)
            else:
                self.pending += body
            if ended:
                if not self._emit_line():
                    return False
                self.pending = ""
                self.hex_digits = None
        return True

    def finish(self, complete):
        # A clipped final line is not an observed YAML record.
        if complete and not self.observer.stopped and self.pending != "":
            self._emit_line()
        return self.observer.observations()


def _read_scene_stream(path, index, *, exists, scan, issues, tick):
    observer = _YamlObserver(index, issues, tick, streaming=True)
    lines = _SceneLines(observer)
    if not exists(path):
        issues.add("not_available")
        return None, lines.finish(False), {}
    data = scan(path, lines)
    if not isinstance(data, dict) or data.get("path") != path:
        raise WorkspaceError("Invalid streamed Unity scene response.")
    size, scanned, sha = (data.get(key) for key in ("bytes", "scanned_bytes", "sha256"))
    complete, byte_limit = data.get("scan_complete"), data.get("stream_limited")
    versioned = isinstance(sha, str) and _SHA.fullmatch(sha) is not None
    if (type(size) is not int or type(scanned) is not int or not 0 <= scanned <= size
            or type(complete) is not bool or complete != (scanned == size)
            or type(byte_limit) is not bool or (byte_limit and complete)
            or (not complete and not byte_limit and not observer.stopped)
            or complete != versioned or (not complete and sha is not None)):
        raise WorkspaceError("Invalid streamed Unity scene response.")
    observations = lines.finish(complete)
    analyzed = complete and not bool(issues & _SCENE_OBSERVATION_GAPS)
    if byte_limit:
        issues.add("stream_byte_limit")
    if not complete:
        issues.update(("truncated", "unversioned"))
    scene_read = {
        "mode": "full_stream", "file_bytes": size, "scanned_bytes": scanned,
        "analyzed_lines": observer.lines, "full_sha256": versioned,
        "scan_complete": complete, "analysis_complete": analyzed,
    }
    if observer.opaque_mesh_payload_lines:
        scene_read["opaque_mesh_payload_lines"] = observer.opaque_mesh_payload_lines
    return sha, observations, scene_read


def _comparison(before, now):
    if before is None:
        return None
    if (not isinstance(before, dict) or before.keys() != now.keys()
            or before.get("scope") != now["scope"] or type(before.get("schema")) is not int
            or before["schema"] != 1 or type(before.get("limited")) is not bool):
        raise ValueError("Expected a v1 snapshot of the same project scope and ordered asset set.")
    fields = ("content", "metadata", "guids", "file_ids", "references", "overrides")
    for k in fields:
        if not isinstance(before[k], str) or not _SHA.fullmatch(before[k]):
            raise ValueError("Invalid baseline fingerprint.")
    return {"changed": [k for k in fields if before[k] != now[k]],
            "limited": before["limited"] or now["limited"],
            "evidence": "observed_only", "references_preserved": None}


def asset_report(path, *, workspace, exists, read, info, tick, related=(), baseline=None,
                 change=None, limit=40, full_scene=False, scan=None):
    """Read named assets only. Related files may be consumers or dependencies."""
    tick()
    if (not isinstance(related, (list, tuple)) or len(related) > 7
            or type(limit) is not int or not 1 <= limit <= 60):
        raise ValueError("Use 0..7 related assets and a limit of 1..60.")
    if type(full_scene) is not bool:
        raise ValueError("full_scene must be a bool.")
    paths = [_path(path)] + [_path(p) for p in related]
    if full_scene and (_ext(paths[0]) != ".unity" or not callable(scan)):
        raise ValueError("Full analysis requires one primary .unity scene and the scoped reader.")
    if len(set(p.casefold() for p in paths)) != len(paths):
        raise ValueError("Duplicate asset path.")
    request = _plan_request(change, paths)
    target = request.get("target") if request else None
    scope = workspace.active_scope()
    _check_scope(scope, paths + ([target] if target else []))
    scope_key = _digest([scope_root_key(workspace.root), scope.to_dict(), paths])
    assets, tables, asset_edges, asset_overrides = [None] * len(paths), [None] * len(paths), {}, {}
    by_guid = defaultdict(list)
    issues = set()
    # Full scans use only the bytes left after the other explicitly named assets
    # and sidecars. Report rows still follow the caller's exact asset order.
    order = (*range(1, len(paths)), 0) if full_scene else range(len(paths))
    for i in order:
        name = paths[i]
        tick()
        if workspace.active_scope() != scope:
            raise WorkspaceError("Unity scope changed during read.")
        own = set()
        ext = _ext(name)
        scene_sample = {}
        streaming = i == 0 and full_scene
        if not streaming:
            sha, text = _read_part(name, exists=exists, read=read, info=info, text=ext in _TEXT,
                                   issues=own, sample_details=scene_sample)
            text_clipped = "truncated" in own
        meta_sha, meta = _read_part(name + ".meta", exists=exists, read=read, info=info, text=True, issues=own)
        guid, importer, settings, imported_ids = _metadata(meta, own, tick)
        if guid:
            by_guid[guid].append(i)
        if streaming:
            scene_issues = set()
            sha, (docs, refs, mods, features), scene_sample = _read_scene_stream(
                name, i, exists=exists, scan=scan, issues=scene_issues, tick=tick,
            )
            own.update(scene_issues)
        else:
            docs, refs, mods, features = (
                _yaml(text, i, own, tick, wrapped_pointers=ext == ".prefab", text_clipped=text_clipped)
                if ext in _TEXT else ({}, [], [], {})
            )
        sources = sum(edge[2] == "m_SourcePrefab" for edge in refs)
        assets[i] = {
            "path": name, "guid": guid, "sha256": sha, "meta_sha256": meta_sha,
            "importer": importer, "settings_observed": settings, "features": features,
            "document_count": len(docs), "import_id_hints": sorted(imported_ids)[:8],
            "import_id_count": len(imported_ids), "source_prefabs": sources,
            "prefab_kind": "variant_or_nested" if sources else "unknown",
            "override_count": len(mods), "issues": sorted(own),
        }
        if scene_sample:
            assets[i]["large_scene_read"] = scene_sample
        issues.update(own)
        tables[i] = (docs, sorted(imported_ids))
        asset_edges[i], asset_overrides[i] = refs, mods
    if any(len(items) > 1 for items in by_guid.values()):
        issues.add("ambiguous_guid")

    def ordered(groups):
        for j in range(len(paths)):
            yield from groups[j]

    links, counts = [], Counter()
    incoming = 0
    rows = []
    for k, (index, owner, field, guid, fid, line) in enumerate(ordered(asset_edges)):
        if k % 128 == 0:
            tick()
        candidates = by_guid.get(guid, []) if guid else [index]
        match = candidates[0] if len(candidates) == 1 else None
        if match is None:
            state = ("ambiguous_guid" if candidates else
                     "builtin" if is_builtin_unity_guid(guid) else "outside_sample")
        elif fid in tables[match][0]:
            state = "document_observed"
        elif fid in tables[match][1]:
            state = "import_hint"
        else:
            state = "id_unverified"
        incoming += int(index != 0 and match == 0)
        counts[state] += 1
        rows.append((index, owner, field, guid, fid, state))
        if len(links) < limit:
            links.append({"asset": index, "owner": owner, "field": field, "guid": guid or None,
                          "file_id": fid, "line": line, "target_asset": match, "state": state})
    rows.sort()
    fingerprint_tick = tick if full_scene else None
    # Do not materialize a second array of override dictionaries for large scenes.
    override_sample = []
    if full_scene:
        override_digest = hashlib.sha256(b"[")
        for k, override in enumerate(ordered(asset_overrides)):
            if k % 128 == 0:
                tick()
            if len(override_sample) < limit:
                override_sample.append(override)
            if k:
                override_digest.update(b",")
            override_digest.update(json.dumps({a: b for a, b in override.items() if a != "line"},
                                              sort_keys=True, separators=(",", ":")).encode())
        override_digest.update(b"]")
        override_hash = override_digest.hexdigest()
    else:
        overrides = list(ordered(asset_overrides))
        override_sample = overrides[:limit]
        override_hash = _digest([{k: v for k, v in m.items() if k != "line"} for m in overrides])
    snapshot = {"schema": 1, "scope": scope_key, "limited": bool(issues),
                "content": _digest([a["sha256"] for a in assets]),
                "metadata": _digest([a["meta_sha256"] for a in assets]),
                "guids": _digest([a["guid"] for a in assets]),
                "file_ids": _digest(tables, tick=fingerprint_tick),
                "references": _digest(rows, tick=fingerprint_tick), "overrides": override_hash}
    comparison = _comparison(baseline, snapshot)
    report = {"coverage": "partial", "evidence": "named_files_only", "effect": "none",
              "assets": assets, "issues": sorted(issues), "references": links,
              "incoming_observed": incoming, "reference_counts": dict(counts),
              "overrides": override_sample,
              "truncated": (len(rows) > limit or sum(map(len, asset_overrides.values())) > limit
                            or any(a["import_id_count"] > 8 for a in assets)
                            or bool(issues & {"truncated", "long_line", "id_limit", "event_limit", "object_limit"})),
              "snapshot": snapshot, "comparison": comparison}
    if request:
        blockers = set(issues)
        blockers.add("requires_editor_preflight")
        if target and (exists(target) or exists(target + ".meta")):
            blockers.add("target_collision")
        if request["op"] == "model_update":
            blockers.add("requires_verified_subasset_map")
        if request["op"] in ("apply_overrides", "revert_overrides"):
            blockers.add("requires_exact_instance_and_property")
        if counts["id_unverified"] or counts["outside_sample"]:
            blockers.add("unresolved_references")
        if comparison and comparison["changed"]:
            blockers.add("baseline_changed")
        report["plan"] = {"request": request, "can_apply": False, "blockers": sorted(blockers),
                          "precondition": _digest(snapshot), "preserve_meta": True,
                          "affected": [paths[i] for i in sorted({0} | {
                              i for i, _, _, g, _, _ in ordered(asset_edges) if g and g == assets[0]["guid"]})]}
    tick()
    if workspace.active_scope() != scope:
        raise WorkspaceError("Unity scope changed during read.")
    return report


# No process-wide write switch, config lookup or implicit fallback to arbitrary C#.
# A plan is only usable in its originating invocation and isolated editor build.
_LAB = re.compile(r"S:/MCP-TestLab/ProjectFilesTest-[A-Za-z0-9_-]{1,48}", re.I | re.ASCII)
_STAGE = re.compile(r"Assets/ProjectFilesStaging/[A-Za-z][A-Za-z0-9_-]{0,63}\.(?:fbx|prefab)")
_KINDS = {"Regular", "Model", "Variant", "NotAPrefab"}


def _valid_guid(guid):
    return isinstance(guid, str) and normalize_guid(guid) == guid and not is_builtin_unity_guid(guid)


def _checked_hash(info, ws, path):
    data = info(ws, path)
    if (not isinstance(data, dict) or data.get("path") != path or type(data.get("bytes")) is not int
            or not 0 < data["bytes"] <= 8 * 1024 * 1024 or not isinstance(data.get("sha256"), str)
            or not _SHA.fullmatch(data["sha256"])):
        raise WorkspaceError("A stable, nonempty source and .meta of at most 8 MiB are required.")
    return data["sha256"]


def _editor_read(call, req):
    data = _reply(call, req)
    rows = data.get("rows")
    total, skipped = data.get("total"), data.get("skipped")
    if (data.get("kind") not in tuple(_KINDS) or not isinstance(rows, list)
            or type(total) is not int or not 1 <= total <= 2**31 - 1
            or type(skipped) is not int or not 0 <= skipped <= min(req["limit"], total)
            or len(rows) + skipped != min(req["limit"], total)
            or type(data.get("enabled")) is not bool
            or type(data.get("override_count")) is not int or not -1 <= data["override_count"] < 2**31
            or data.get("effect") != "none"):
        raise WorkspaceError("Invalid editor asset inventory.")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {"file_id", "type", "main"}
                or not isinstance(row["file_id"], str) or not _id(row["file_id"]) or row["file_id"] == "0"
                or row["file_id"] in seen or type(row["main"]) is not bool
                or not isinstance(row["type"], str) or not re.fullmatch(r"[A-Za-z0-9_]{1,96}", row["type"])):
            raise WorkspaceError("Invalid imported subasset identity.")
        seen.add(row["file_id"])
    mains = sum(r["main"] for r in rows)
    if mains > 1 or not rows or (total == len(rows) and mains != 1):
        raise WorkspaceError("No unambiguous editor asset evidence.")
    ticket = data.get("ticket")
    if req["operation"] == "preflight" and data["enabled"]:
        if not isinstance(ticket, str) or not re.fullmatch(r"[a-f0-9]{32}", ticket):
            raise WorkspaceError("Missing isolated editor preflight.")
    elif ticket not in (None, ""):
        raise WorkspaceError("Unexpected editor ticket.")
    return {"path": req["path"], "guid": data["guid"], "sha256": req["sha256"],
            "meta_sha256": req["meta_sha256"], "kind": data["kind"], "subassets": rows,
            "total": total, "skipped": skipped, "truncated": total > req["limit"],
            "override_count": None if data["override_count"] == -1 else data["override_count"],
            "coverage": "imported_objects_only" if total == len(rows) else "partial",
            "editor_scene": data.get("editor_scene"), "effect": "none"}, ticket


def _reply(call, req):
    raw = call("execute_custom_tool", {"tool_name": "project_files_asset", "parameters": {
        "request": json.dumps(req, separators=(",", ":"), ensure_ascii=True)}})
    data = raw.get("data") if isinstance(raw, dict) else None
    if (not isinstance(data, dict) or raw.get("success") is not True
            or raw.get("error") or raw.get("isError") or raw.get("is_error")
            or type(data.get("version")) is not int or data["version"] != 1
            or not _valid_guid(data.get("guid")) or data.get("error") or data.get("success", True) is not True
            or any(data.get(k) != req[k] for k in ("assets", "path", "operation", "sha256", "meta_sha256"))):
        raise WorkspaceError("Unverified ProjectFilesAsset response. Check the selected project and companion.")
    return data


def build_prefab_api(*, resolve, exists, info, readonly, call, tick, dry_run, write, lock):
    """Per-invocation API. Plans from previous calls, other roots or forged receipts cannot apply."""
    from secrets import token_hex
    import time
    import outcomes

    pending = {}

    def context(project, path, target=None):
        tick()
        ws = resolve(project)
        if dry_run or readonly(ws):
            raise WorkspaceError("Asset companion disabled for this context. Use unity_asset_report.")
        if _ext(_path(path)) not in _MODEL | _IMAGE | {".mat", ".prefab"}:
            raise ValueError("Expected a model, texture, material or prefab.")
        scope = ws.active_scope()
        _check_scope(scope, [path] + ([_path(target)] if target is not None else []))
        if target is not None:
            if (not path.endswith((".fbx", ".prefab")) or not _STAGE.fullmatch(target)
                    or not target.endswith(".prefab") or path.casefold() == target.casefold()):
                raise ValueError("Use an FBX/prefab source and a new target in Assets/ProjectFilesStaging/.")
            if exists(ws, target) or exists(ws, target + ".meta"):
                raise WorkspaceError("Destination or sidecar already exists.")
        if not exists(ws, path) or not exists(ws, path + ".meta"):
            raise WorkspaceError("Unavailable source or sidecar.")
        req = {"assets": (ws.root / "Assets").as_posix(), "path": path,
               "sha256": _checked_hash(info, ws, path), "meta_sha256": _checked_hash(info, ws, path + ".meta")}
        if ws.active_scope() != scope:
            raise WorkspaceError("Project scope changed.")
        return ws, scope, req

    def asset_inventory(path, *, limit=40, project=""):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Use a limit of 1..100.")
        ws, scope, req = context(project, path)
        report, _ = _editor_read(call, dict(req, operation="inventory", limit=limit))
        tick()
        if ws.active_scope() != scope or readonly(ws):
            raise WorkspaceError("Project scope changed.")
        return report

    def prefab_plan(path, target, *, variant=False, box_collider=False, lod_group=False, project=""):
        if target is None or any(type(v) is not bool for v in (variant, box_collider, lod_group)):
            raise ValueError("Provide a target and boolean prefab options.")
        ws, scope, req = context(project, path, target)
        options = {"target": target, "variant": variant, "box_collider": box_collider, "lod_group": lod_group}
        source, ticket = _editor_read(call, dict(req, operation="preflight", limit=100, **options))
        tick()
        if ws.active_scope() != scope or readonly(ws):
            raise WorkspaceError("Project scope changed.")
        blockers = []
        if not ticket:
            blockers.append("editor_write_disabled")
        active = source.get("editor_scene")
        if not (_LAB.fullmatch(ws.root.as_posix()) and scope.is_empty):
            if not active:
                blockers.append("isolated_lab_required")
            elif (not isinstance(active, str) or not active.startswith("Assets/") or not active.endswith(".unity")
                  or scope.is_file_excluded(active.casefold()) or (scope.unity_scenes and active not in scope.unity_scenes)):
                blockers.append("active_scene_out_of_scope")
        if source["coverage"] == "partial" or source["kind"] not in ("Regular", "Model", "Variant"):
            blockers.append("source_incomplete")
        proposal = {"path": path, **options, "guid": source["guid"], "sha256": req["sha256"],
                    "meta_sha256": req["meta_sha256"], "can_apply": not blockers, "blockers": blockers,
                    "effect": "none", "expires_in_seconds": 60}
        if not blockers:
            if len(pending) >= 8:
                raise WorkspaceError("Too many pending prefab plans.")
            nonce = token_hex(16)
            proposal["plan_id"] = nonce
            pending[nonce] = (ws, scope, dict(req, **options, guid=source["guid"], ticket=ticket),
                              frozenset(proposal), _digest(proposal), time.monotonic() + 60)
        return proposal

    def prefab_create(plan, *, confirm=False, project=""):
        if (confirm is not True or dry_run or not isinstance(plan, dict)
                or not isinstance(plan.get("plan_id"), str) or plan["plan_id"] not in pending):
            raise WorkspaceError("Explicit confirmation and a current, enabled prefab plan are required.")
        nonce = plan["plan_id"]
        original, scope, expected, keys, digest, expiry = pending.pop(nonce)
        # Compare only bounded primitives; never traverse arbitrary caller graphs.
        if (plan.keys() != keys
                or any(not (type(v) in (bool, int) or (isinstance(v, str) and len(v) <= 240)
                            or (type(v) is list and not v)) for v in plan.values())
                or digest != _digest(plan)):
            raise WorkspaceError("Edited prefab plan.")
        with lock():
            ws, current, req = context(project, expected["path"], expected["target"])
            if (ws is not original or scope != current or any(req[k] != expected[k] for k in req)
                    or time.monotonic() > expiry):
                raise WorkspaceError("Prefab preconditions changed.")
            write(ws)
        tick()
        target = expected["target"]
        command = dict(expected, operation="create", confirm=True, plan_id=nonce)
        try:
            data = _reply(call, command)
            tick()
            if (data.get("effect") != "created" or data.get("plan_id") != nonce
                    or data["guid"] != expected["guid"] or data.get("target") != target
                    or data.get("restored") is not True or ws.active_scope() != scope or readonly(ws)
                    or data.get("target_kind") != ("Variant" if expected["variant"] else "Regular")
                    or (expected["box_collider"] and data.get("box_collider") is not True)
                    or (expected["lod_group"] and (type(data.get("lod_count")) is not int or data["lod_count"] != 2))
                    or not _valid_guid(data.get("target_guid")) or data["target_guid"] == data["guid"]
                    or data.get("target_sha256") != _checked_hash(info, ws, target)
                    or data.get("target_meta_sha256") != _checked_hash(info, ws, target + ".meta")
                    or _checked_hash(info, ws, expected["path"]) != expected["sha256"]
                    or _checked_hash(info, ws, expected["path"] + ".meta") != expected["meta_sha256"]):
                raise WorkspaceError("Unverified prefab write.")
        except Exception:
            outcomes.record("unity.prefab_create", state="unknown", effect="unknown", issue=outcomes.Issue(
                "UNITY_PREFAB_UNCONFIRMED", "verify", "error", "inspect_first",
                "Inspect staging, sidecars and editor state before any new plan."))
            outcomes.verify("unity.prefab_create", state="incomplete", required=True)
            raise
        outcomes.record("unity.prefab_create", state="ok", effect="applied")
        outcomes.verify("unity.prefab_create", state="passed", required=True)
        return {"effect": "created", "target": target, "guid": data["target_guid"],
                "sha256": data["target_sha256"], "kind": data["target_kind"], "restored": True,
                "box_collider_added": expected["box_collider"], "lod_group_added": expected["lod_group"]}

    return {"asset_inventory": asset_inventory, "prefab_plan": prefab_plan, "prefab_create": prefab_create}
