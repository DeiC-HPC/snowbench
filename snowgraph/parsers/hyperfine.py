import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from ..eligibility import ExclusionLog, check_run


# Static dataset metadata (size in GiB, file count) from snowbench.py precomputed stats
DATASET_META = {
    "s3_singleMedium": (0.22, 1),     # 220 MB ≈ 0.22 GiB
    # Updated to match provided ground-truth sizes
    "s3_testdata2": (66.4, 2106),
    "s3_testdata2_x3": (199.1, 6318),
    "s3_bigfile1": (9.8, 1),
    "s3_small": (5.6, 1000),          # 5.6 GB
    "s3_tiny": (0.052, 1000),         # 52 MB ≈ 0.052 GiB
    "s3_testdata3": (2.4, 50000),
    "s3_testdata1": (16.8, 1201),
    "s3_testdata4": (100.0, 1),
    # Download dataset aliases (same physical data, different test naming)
    # Values provided by user:
    # - bigfile-1 — 9.8 GB, 1 objects
    # - testdata1 — 16.8 GB, 1201 objects
    # - testdata2 — 66.4 GB, 2106 objects
    # - testdata2-x3 — 199.1 GB, 6318 objects
    # - testdata3 — 2.4 GB, 50000 objects
    # - testdata4 — 100 GB, 1 objects
    "download_bigfile-1": (9.8, 1),
    "download_testdata1": (16.8, 1201),
    "download_testdata2": (66.4, 2106),
    "download_testdata2_x3": (199.1, 6318),
    # snowbench names download tests after the bucket, which uses a hyphen
    "download_testdata2-x3": (199.1, 6318),
    "download_testdata3": (2.4, 50000),
    "download_testdata4": (100, 1),
}


def _infer_tool_from_command(cmd: str) -> str:
    l = cmd.lower()
    if "rclone" in l:
        return "rclone"
    if "s5cmd" in l:
        return "s5cmd"
    if "snowcopy" in l:
        return "snowcopy"
    if "snowplowrust" in l or "snowplowrust" in cmd:
        return "snowplowRust"
    if "snowplowgo" in l:
        return "snowplowGo"
    return "unknown"


def find_meta_path(report_json_path: Path) -> Optional[Path]:
    """Return the sibling `<test>.meta.json` of a hyperfine report, if there is one."""
    if report_json_path.suffix.lower() != ".json" or report_json_path.name.endswith(".meta.json"):
        return None
    stem = report_json_path.stem
    meta_path = report_json_path.with_name(f"{stem}.meta.json")
    if meta_path.exists():
        return meta_path
    alt_meta_file = report_json_path.parent.parent / f"{stem}.meta.json" / f"{stem}.meta.json"
    return alt_meta_file if alt_meta_file.exists() else None


def try_parse_hyperfine(report_json_path: Path, log: Optional[ExclusionLog] = None) -> Iterable[Dict]:
    """Parse a hyperfine export JSON and its sibling meta file into records.

    Expects files named `<test>.json` with a sibling `<test>.meta.json`.
    Yields one record per measured run across all tools/variants. Runs that must not be
    published (see snowgraph.eligibility) yield nothing and are recorded in `log`.
    """
    if report_json_path.suffix.lower() != ".json":
        return []

    stem = report_json_path.stem
    # Normal expected layout: <dir>/<stem>.json and sibling <dir>/<stem>.meta.json
    meta_path = report_json_path.with_name(f"{stem}.meta.json")
    # Some S3 syncs can materialize keys as directories named "<stem>.json" and
    # "<stem>.meta.json" which each contain a same-named file. In that case, our
    # report path is: <dir>/<stem>.json/<stem>.json and the meta is at
    # <dir>/<stem>.meta.json/<stem>.meta.json. Handle that variant too.
    if not meta_path.exists():
        alt_meta_dir = report_json_path.parent.parent / f"{stem}.meta.json"
        alt_meta_file = alt_meta_dir / f"{stem}.meta.json"
        if alt_meta_file.exists():
            meta_path = alt_meta_file
        else:
            return []

    try:
        report = json.loads(report_json_path.read_text(encoding="utf-8"))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    # hyperfine structure: {"results": [{"command": str, "times": [float, ...], ...}, ...]}
    results: List[Dict] = report.get("results") or []
    if not isinstance(results, list) or not results:
        return []

    tools_with_times = [
        _infer_tool_from_command(r.get("command", "")) for r in results
        if isinstance(r.get("times"), list) and r.get("times")
    ]
    publish, reason = check_run(meta, tools_with_times)
    if log is not None:
        log.add(str(report_json_path), publish, reason)
    if not publish:
        return []

    # dataset name = test name from file stem
    dataset = stem
    size_gib, file_count = DATASET_META.get(dataset, (None, None))

    tools_versions: Dict[str, str] = meta.get("tools", {}) or {}

    records: List[Dict] = []
    for r in results:
        cmd = r.get("command", "")
        times = r.get("times") or []
        if not isinstance(times, list):
            continue
        tool = _infer_tool_from_command(cmd)
        version = tools_versions.get(tool) or tools_versions.get(tool.lower()) or ""

        parameters = {
            "command": cmd,
        }

        for i, t in enumerate(times):
            # hyperfine's times are measured runs only; warmups not included
            try:
                runtime = float(t)
            except Exception:
                continue
            records.append(
                {
                    "dataset": dataset,
                    "size_gib": size_gib,
                    "file_count": file_count,
                    "tool": tool,
                    "version": version,
                    "parameters": parameters,
                    "runtime_seconds": runtime,
                    "run_id": i + 1,
                    "source": str(report_json_path),
                }
            )

    return records
