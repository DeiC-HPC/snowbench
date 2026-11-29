import hashlib
import json
from collections import defaultdict
from statistics import mean
from typing import Dict, List, Tuple


def _params_fingerprint(params: Dict) -> str:
    try:
        dumped = json.dumps(params, sort_keys=True, separators=(",", ":"))
    except Exception:
        dumped = str(params)
    return hashlib.sha1(dumped.encode("utf-8")).hexdigest()[:10]


def build_visual_dataset(records: List[Dict], min_runs: int = 1) -> Dict:
    """Aggregate runs into a dataset consumable by the static site.

    Grouping key: (machine, dataset, size_gib, file_count, tool, version, params_fingerprint)
    We keep parameters both raw and as a stable short fingerprint.

    Output schema (high-level):
    {
      "meta": {"generated_by": "snowgraph", "series_count": N},
      "datasets": {
         "<dataset>": {"size_gib": float, "file_count": int}
      },
      "series": [
         {
           "dataset": str, "tool": str, "version": str,
           "parameters": {..}, "params_key": str,
           "size_gib": float, "file_count": int,
           "runs_seconds": [..],
           "throughput_gib_per_s": [..],
           "run_sessions": [..],   # session (YYYYMMDD_HHMMSS) per run, aligned with runs_seconds
           "sessions": [..],       # sorted unique sessions in this series
           "mean_seconds": float, "mean_throughput": float
         }, ...
      ]
    }
    """
    grouped: Dict[Tuple, List[float]] = defaultdict(list)
    sessions_for_key: Dict[Tuple, List[str]] = defaultdict(list)
    meta_for_key: Dict[Tuple, Dict] = {}

    datasets_meta: Dict[str, Dict] = {}

    for r in records:
        machine = r.get("machine", "unknown")
        dataset = r["dataset"]
        size_gib = float(r["size_gib"]) if r.get("size_gib") is not None else None
        file_count = int(r["file_count"]) if r.get("file_count") is not None else None
        tool = r["tool"]
        version = r.get("version", "")
        params = r.get("parameters", {}) or {}
        key_params = _params_fingerprint(params)

        key = (machine, dataset, size_gib, file_count, tool, version, key_params)
        grouped[key].append(float(r["runtime_seconds"]))
        sessions_for_key[key].append(r.get("session") or "unknown")
        if key not in meta_for_key:
            meta_for_key[key] = {
                "machine": machine,
                "dataset": dataset,
                "size_gib": size_gib,
                "file_count": file_count,
                "tool": tool,
                "version": version,
                "parameters": params,
                "params_key": key_params,
            }

        # retain one dataset meta entry
        if dataset not in datasets_meta and size_gib is not None and file_count is not None:
            datasets_meta[dataset] = {"size_gib": size_gib, "file_count": file_count}

    series: List[Dict] = []
    for key, runs in grouped.items():
        if len(runs) < min_runs:
            continue
        meta = meta_for_key[key]
        size = meta["size_gib"] or 0.0
        thr = [size / t if t > 0 else 0.0 for t in runs]
        series.append(
            {
                **meta,
                "runs_seconds": runs,
                "throughput_gib_per_s": thr,
                "run_sessions": sessions_for_key[key],
                "sessions": sorted(set(sessions_for_key[key])),
                "mean_seconds": mean(runs),
                "mean_throughput": mean(thr) if thr else 0.0,
            }
        )

    return {
        "meta": {"generated_by": "snowgraph", "series_count": len(series)},
        "datasets": datasets_meta,
        "series": series,
    }
