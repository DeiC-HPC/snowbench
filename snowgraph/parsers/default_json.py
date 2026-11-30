import json
from pathlib import Path
from typing import Dict, Iterable, Optional


def try_parse_report(path: Path) -> Iterable[Dict]:
    """Attempt to parse a JSON report file into normalized run records.

    Expected but flexible structure. We try a few common shapes:
    1) Single run object with keys: dataset, size_gib, file_count, tool,
       version, parameters (dict), runtime_seconds (float), run_id (int/str)
    2) An object with a top-level "runs" list and shared metadata fields
       among: dataset, size_gib, file_count, tool, version, parameters

    Returns an iterable of normalized dictionaries. If the file doesn't match
    expected shapes, returns an empty iterable.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []

    def norm_common(common: Dict, run: Dict) -> Optional[Dict]:
        try:
            dataset = str(run.get("dataset", common.get("dataset")))
            size_gib = float(run.get("size_gib", common.get("size_gib")))
            file_count = int(run.get("file_count", common.get("file_count")))
            tool = str(run.get("tool", common.get("tool")))
            version = str(run.get("version", common.get("version")))
            params = run.get("parameters", common.get("parameters", {})) or {}
            runtime = float(run.get("runtime_seconds"))
            run_id = run.get("run_id", None)
        except Exception:
            return None

        return {
            "dataset": dataset,
            "size_gib": size_gib,
            "file_count": file_count,
            "tool": tool,
            "version": version,
            "parameters": params,
            "runtime_seconds": runtime,
            "run_id": run_id,
            "source": str(path),
        }

    records = []

    # shape 2: shared metadata + runs[]
    if isinstance(data, dict) and isinstance(data.get("runs"), list):
        common = {
            k: data.get(k)
            for k in ["dataset", "size_gib", "file_count", "tool", "version", "parameters"]
        }
        for r in data["runs"]:
            if not isinstance(r, dict):
                continue
            rec = norm_common(common, r)
            if rec:
                records.append(rec)
        return records

    # shape 1: single run object
    if isinstance(data, dict) and "runtime_seconds" in data:
        rec = norm_common({}, data)
        if rec:
            return [rec]

    return []
