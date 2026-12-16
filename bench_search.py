"""Benchmark search_text (standard + files_only) and unity_resolve_guids across backends."""

from __future__ import annotations

import argparse
import os
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import unity_index  # noqa: E402
import workspace  # noqa: E402

_META_GUID_RE = re.compile(rb"(?:^|[\r\n])guid:[ \t]*([0-9a-fA-F]{32})(?=[ \t\r\n]|$)")
_BUILTIN_SAMPLE_GUIDS = (
    "0000000000000000e000000000000000",  # Resources/unity_builtin_extra
    "0000000000000000f000000000000000",  # Library/unity default resources
)
_MISSING_SAMPLE_GUIDS = (
    "deadbeefdeadbeefdeadbeefdeadbeef",
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
)


def _fmt_speedup(base_ms: float, fast_ms: float) -> str:
    if fast_ms <= 0.0 or base_ms <= 0.0:
        return "n/a"
    return f"{base_ms / fast_ms:.2f}x"


def _collect_sample_guids(project_root: Path, max_guids: int) -> list[str]:
    """Collect a deterministic batch of real .meta GUIDs + builtin/missing/invalid cases."""
    cap = max(10, min(int(max_guids), 500))
    # Reserve slots for 2 builtin + 2 missing + 1 duplicate + 1 invalid
    real_target = max(1, cap - 6)
    assets_dir = project_root / "Assets"
    scan_root = assets_dir if assets_dir.is_dir() else project_root

    found_real: list[str] = []
    seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d.casefold() not in {".git", ".mcp_trash", "library", "temp", "obj", "logs", "builds"}
        )
        filenames.sort()
        for fname in filenames:
            if not fname.endswith(".meta"):
                continue
            fpath = Path(dirpath) / fname
            try:
                with fpath.open("rb") as fh:
                    head = fh.read(2048)
            except OSError:
                continue
            m = _META_GUID_RE.search(head)
            if not m:
                continue
            g = m.group(1).decode("ascii").lower()
            if g not in seen:
                seen.add(g)
                found_real.append(g)
                if len(found_real) >= real_target:
                    break
        if len(found_real) >= real_target:
            break

    batch: list[str] = list(found_real)
    batch.extend(_BUILTIN_SAMPLE_GUIDS)
    batch.extend(_MISSING_SAMPLE_GUIDS)
    if found_real:
        batch.append(found_real[0])  # duplicate to test deduplication
    batch.append("not-a-valid-guid")
    return batch[:cap]


def _run_search_case(
    target_root: Path,
    *,
    title: str,
    query: str | list[str],
    rel_path: str,
    glob_pattern: str,
    max_matches: int,
    max_per_file: int | None,
    files_only: bool,
    repeats: int,
) -> None:
    print(f"\n=== {title} ===")
    print(
        f"Project: {target_root} | path={rel_path!r} | glob={glob_pattern!r} | "
        f"max_matches={max_matches} | files_only={files_only}"
    )
    print("-" * 110)

    results_by_mode: dict[str, dict[str, Any]] = {}
    timings_by_mode: dict[str, tuple[float, float]] = {}

    for mode in ("rust", "ripgrep", "python"):
        os.environ["MCP_SEARCH_BACKEND"] = mode
        os.environ.pop("MCP_DISABLE_RG", None)
        workspace.reset_ripgrep_cache()
        ws = workspace.Workspace(target_root)

        info = workspace.search_backend_info()
        active_backend = str(info.get("backend", "?"))
        if mode == "rust" and not info.get("rust_available"):
            print(f"{mode:7s} | SKIPPED (native _mcp_fastcore.search_files not installed)")
            continue
        if mode == "ripgrep" and not info.get("rg_available"):
            print(f"{mode:7s} | SKIPPED (rg executable not found)")
            continue

        t0 = time.perf_counter()
        r_cold = ws.search_text(
            rel_path,
            query,
            glob_pattern,
            max_matches=max_matches,
            max_per_file=max_per_file,
            files_only=files_only,
        )
        dt_cold_ms = (time.perf_counter() - t0) * 1000.0

        warm_samples: list[float] = []
        r_warm = r_cold
        for _ in range(max(1, repeats)):
            t1 = time.perf_counter()
            r_warm = ws.search_text(
                rel_path,
                query,
                glob_pattern,
                max_matches=max_matches,
                max_per_file=max_per_file,
                files_only=files_only,
            )
            warm_samples.append((time.perf_counter() - t1) * 1000.0)
        dt_warm_ms = statistics.median(warm_samples)

        results_by_mode[mode] = r_warm
        timings_by_mode[mode] = (dt_cold_ms, dt_warm_ms)

        extra = ""
        if files_only:
            files_cnt = len(r_warm.get("files") or ())
            total_m = int(r_warm.get("total_matches") or 0)
            rust_fo_tag = ""
            if mode == "rust":
                rust_fo_tag = f" native_fo={'yes' if info.get('rust_files_only') else 'FALLBACK'}"
            extra = (
                f" | files={files_cnt:4d} | total_matches={total_m:5d}"
                f" | trunc={str(bool(r_warm.get('truncated'))):5s}{rust_fo_tag}"
            )
        else:
            extra = (
                f" | hits={len(r_warm.get('matches') or ()):4d}"
                f" | trunc={str(bool(r_warm.get('truncated'))):5s}"
            )

        print(
            f"{mode:7s} (active={active_backend:7s}) | "
            f"cold={dt_cold_ms:7.2f} ms | warm_med={dt_warm_ms:7.2f} ms | "
            f"visited={int(r_warm.get('visited') or 0):4d}{extra}"
        )

    if "rust" in timings_by_mode:
        r_cold_ms, r_warm_ms = timings_by_mode["rust"]
        bits: list[str] = []
        if "python" in timings_by_mode:
            p_cold_ms, p_warm_ms = timings_by_mode["python"]
            bits.append(
                f"vs python: cold {_fmt_speedup(p_cold_ms, r_cold_ms)}, "
                f"warm {_fmt_speedup(p_warm_ms, r_warm_ms)}"
            )
        if "ripgrep" in timings_by_mode:
            g_cold_ms, g_warm_ms = timings_by_mode["ripgrep"]
            bits.append(
                f"vs ripgrep: cold {_fmt_speedup(g_cold_ms, r_cold_ms)}, "
                f"warm {_fmt_speedup(g_warm_ms, r_warm_ms)}"
            )
        if bits:
            print("Speedup (rust): " + " | ".join(bits))

    if files_only and len(results_by_mode) >= 2:
        modes = list(results_by_mode.keys())
        base_mode = modes[0]
        base_res = results_by_mode[base_mode]
        base_map = {
            m["path"]: (m.get("line"), m.get("count"), m.get("query"))
            for m in (base_res.get("matches") or ())
        }
        all_ok = True
        for other_mode in modes[1:]:
            other_res = results_by_mode[other_mode]
            other_map = {
                m["path"]: (m.get("line"), m.get("count"), m.get("query"))
                for m in (other_res.get("matches") or ())
            }
            if base_map != other_map:
                all_ok = False
                only_base = sorted(set(base_map) - set(other_map))[:3]
                only_other = sorted(set(other_map) - set(base_map))[:3]
                diffs = [
                    (k, base_map[k], other_map[k])
                    for k in sorted(set(base_map) & set(other_map))
                    if base_map[k] != other_map[k]
                ][:3]
                print(
                    f"Parity note ({base_mode} vs {other_mode}): "
                    f"files={len(base_map)} vs {len(other_map)}, "
                    f"total={base_res.get('total_matches')} vs {other_res.get('total_matches')}, "
                    f"only_{base_mode}={only_base}, only_{other_mode}={only_other}, diffs={diffs}"
                )
        if all_ok:
            print(
                f"Parity OK across {', '.join(modes)}: "
                f"{len(base_map)} files, {base_res.get('total_matches')} total_matches."
            )


def _run_unity_resolve_guids_bench(
    target_root: Path,
    *,
    max_guids: int,
    repeats: int,
) -> None:
    print("\n=== unity_resolve_guids (Rust vs Python) ===")
    guids = _collect_sample_guids(target_root, max_guids)
    unique_count = len({g.strip() for g in guids if g.strip()})
    print(
        f"Project: {target_root} | input_guids={len(guids)} (unique={unique_count}, "
        f"includes builtin + missing + duplicate + invalid)"
    )
    print("-" * 110)

    if len(guids) <= 4:
        print("No .meta files found under project root; skipping unity_resolve_guids benchmark.")
        return

    single_refresh_slice = guids[: min(15, len(guids))]
    lookup_iters = max(20, repeats * 10)
    single_lookup_iters = max(3, repeats)

    results_by_mode: dict[str, dict[str, Any]] = {}
    metrics_by_mode: dict[str, dict[str, float]] = {}

    for mode in ("rust", "python"):
        os.environ["MCP_UNITY_INDEX_BACKEND"] = mode
        unity_index.reset_unity_index_backend_cache()
        info = unity_index.unity_index_backend_info()
        if mode == "rust" and not info.get("rust_available"):
            print(f"{mode:7s} | SKIPPED (native _mcp_fastcore.UnityIndex not installed)")
            continue

        ws = workspace.Workspace(target_root)
        idx = ws._get_unity_index()

        # 1. Cold full index build
        t_ref0 = time.perf_counter()
        rep = idx.refresh()
        cold_refresh_ms = (time.perf_counter() - t_ref0) * 1000.0

        # 2. Batch resolve_guids WITH auto_refresh=True (incremental check + full batch lookup)
        batch_refresh_samples: list[float] = []
        batch_res: dict[str, Any] = {}
        for _ in range(max(1, repeats)):
            t0 = time.perf_counter()
            batch_res = ws.unity_resolve_guids(guids, auto_refresh=True)
            batch_refresh_samples.append((time.perf_counter() - t0) * 1000.0)
        batch_refresh_ms = statistics.median(batch_refresh_samples)

        # 3. Batch resolve_guids WITHOUT refresh (pure batch lookup)
        t0 = time.perf_counter()
        for _ in range(lookup_iters):
            ws.unity_resolve_guids(guids, auto_refresh=False)
        batch_lookup_ms = ((time.perf_counter() - t0) * 1000.0) / lookup_iters
        batch_us_per_guid = (batch_lookup_ms * 1000.0) / max(1, len(guids))

        # 4. Single-call loop resolve_guid WITHOUT refresh (FFI / Python call overhead comparison)
        t0 = time.perf_counter()
        for _ in range(single_lookup_iters):
            for g in guids:
                ws.unity_resolve_guid(g, auto_refresh=False)
        single_lookup_ms = ((time.perf_counter() - t0) * 1000.0) / single_lookup_iters

        # 5. Legacy single-call loop WITH auto_refresh=True (measured on slice, scaled to N)
        t0 = time.perf_counter()
        for g in single_refresh_slice:
            ws.unity_resolve_guid(g, auto_refresh=True)
        slice_ms = (time.perf_counter() - t0) * 1000.0
        est_single_refresh_ms = slice_ms * (len(guids) / max(1, len(single_refresh_slice)))

        results_by_mode[mode] = batch_res
        metrics_by_mode[mode] = {
            "cold_refresh_ms": cold_refresh_ms,
            "batch_refresh_ms": batch_refresh_ms,
            "batch_lookup_ms": batch_lookup_ms,
            "single_lookup_ms": single_lookup_ms,
            "est_single_refresh_ms": est_single_refresh_ms,
        }

        native_tag = ""
        if mode == "rust":
            native_tag = f" native_batch={'yes' if info.get('native_batch_resolve') else 'FALLBACK'}"
        print(
            f"{mode:7s} (v={info.get('version') or 'py':5s}{native_tag}) | "
            f"cold_idx={cold_refresh_ms:7.1f} ms ({rep.get('indexed_assets', 0)} assets) | "
            f"batch(refresh)={batch_refresh_ms:6.2f} ms | "
            f"batch(pure)={batch_lookup_ms:6.3f} ms ({batch_us_per_guid:5.2f} us/guid) | "
            f"loop(pure)={single_lookup_ms:6.3f} ms | "
            f"est_loop(refresh)={est_single_refresh_ms:7.1f} ms | "
            f"found={batch_res.get('found')}/{batch_res.get('total')}"
        )

    if "rust" in metrics_by_mode:
        rm = metrics_by_mode["rust"]
        print(
            "Batch vs loop (rust): "
            f"pure lookup {_fmt_speedup(rm['single_lookup_ms'], rm['batch_lookup_ms'])}, "
            f"with auto_refresh ~{_fmt_speedup(rm['est_single_refresh_ms'], rm['batch_refresh_ms'])}"
        )
    if "rust" in metrics_by_mode and "python" in metrics_by_mode:
        rm = metrics_by_mode["rust"]
        pm = metrics_by_mode["python"]
        print(
            "Speedup (rust vs python): "
            f"cold_idx {_fmt_speedup(pm['cold_refresh_ms'], rm['cold_refresh_ms'])} | "
            f"batch(refresh) {_fmt_speedup(pm['batch_refresh_ms'], rm['batch_refresh_ms'])} | "
            f"batch(pure) {_fmt_speedup(pm['batch_lookup_ms'], rm['batch_lookup_ms'])}"
        )

        # Parity check (ignoring 'backend' key)
        def _norm(res: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
            out: dict[str, tuple[Any, ...]] = {}
            for k, v in (res.get("results") or {}).items():
                out[k] = (
                    v.get("found"),
                    v.get("valid_guid"),
                    v.get("guid"),
                    v.get("path"),
                    v.get("kind"),
                    v.get("builtin"),
                )
            return out

        r_norm = _norm(results_by_mode["rust"])
        p_norm = _norm(results_by_mode["python"])
        if r_norm == p_norm and results_by_mode["rust"].get("found") == results_by_mode["python"].get("found"):
            print(
                f"Parity OK (rust vs python): {len(r_norm)} unique GUIDs, "
                f"found={results_by_mode['rust'].get('found')}, "
                f"missing={results_by_mode['rust'].get('missing')}."
            )
        else:
            mismatches = [
                (k, r_norm.get(k), p_norm.get(k))
                for k in sorted(set(r_norm) | set(p_norm))
                if r_norm.get(k) != p_norm.get(k)
            ][:5]
            print(f"PARITY MISMATCH (rust vs python): {mismatches}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Benchmark search_text (standard + files_only) and unity_resolve_guids on a Unity project."
    )
    parser.add_argument(
        "--root",
        default=os.environ.get("BENCH_PROJECT_ROOT", r"S:\Lesorub"),
        help=r"Target Unity project root (default: $BENCH_PROJECT_ROOT or S:\Lesorub).",
    )
    parser.add_argument(
        "--only",
        choices=("all", "search", "files-only", "guids"),
        default="all",
        help="Run only a specific benchmark section.",
    )
    parser.add_argument(
        "--max-matches",
        type=int,
        default=500,
        help="max_matches for search_text benchmarks (default: 500).",
    )
    parser.add_argument(
        "--guids",
        type=int,
        default=300,
        help="Number of GUIDs in the unity_resolve_guids batch (10..500, default: 300).",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=5,
        help="Warm measurement repeats for median timings (default: 5).",
    )
    args = parser.parse_args(argv)

    target_root = Path(args.root)
    if not target_root.exists():
        print(f"Target project path does not exist: {target_root}", file=sys.stderr)
        return 1

    multi_queries = ["void ", "public ", "SerializeField", "GetComponent", "Debug.Log"]
    single_query = "SerializeField"

    if args.only in ("all", "search"):
        _run_search_case(
            target_root,
            title="search_text standard (files_only=False, multi-query)",
            query=multi_queries,
            rel_path="Assets",
            glob_pattern="*.cs",
            max_matches=args.max_matches,
            max_per_file=20,
            files_only=False,
            repeats=args.repeats,
        )

    if args.only in ("all", "files-only"):
        _run_search_case(
            target_root,
            title="search_text files_only=True (single-query: 'SerializeField')",
            query=single_query,
            rel_path="Assets",
            glob_pattern="*.cs",
            max_matches=args.max_matches,
            max_per_file=None,
            files_only=True,
            repeats=args.repeats,
        )
        _run_search_case(
            target_root,
            title="search_text files_only=True (multi-query, 5 patterns)",
            query=multi_queries,
            rel_path="Assets",
            glob_pattern="*.cs",
            max_matches=args.max_matches,
            max_per_file=None,
            files_only=True,
            repeats=args.repeats,
        )

    if args.only in ("all", "guids"):
        _run_unity_resolve_guids_bench(
            target_root,
            max_guids=args.guids,
            repeats=args.repeats,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
