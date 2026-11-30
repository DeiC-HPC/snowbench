import argparse
import json
import os
from pathlib import Path

from .s3_sync import sync_public_bucket
from .collector import collect_reports
from .eligibility import ExclusionLog
from .visual_data import build_visual_dataset
from .sanitize import sanitize_for_publication


def _positive_float(s: str) -> float:
    v = float(s)
    if v <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return v


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="snowgraph",
        description=(
            "Sync an S3 bucket of benchmark reports (with credentials), aggregate them, and "
            "emit a JSON dataset for static visualization."
        ),
    )

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("sync", help="Download/sync the S3 bucket locally (requires credentials)")
    sp.add_argument("--bucket", required=True, help="S3 bucket name")
    sp.add_argument(
        "--prefix",
        default="",
        help="Optional prefix within the bucket to scope the sync",
    )
    sp.add_argument(
        "--dest",
        default=".cache/snowgraph",
        help="Local directory to store downloaded reports",
    )

    bp = sub.add_parser("build", help="Parse and aggregate downloaded reports")
    bp.add_argument(
        "--root",
        default=".cache/snowgraph",
        help="Root directory to scan for reports (from sync step)",
    )
    bp.add_argument(
        "--out",
        default="docs/benchmarks.json",
        help="Output JSON dataset path (for GitHub Pages)",
    )
    bp.add_argument(
        "--min-runs",
        type=int,
        default=1,
        help="Minimum number of runs required to include a series",
    )

    ap = sub.add_parser("all", help="Run sync and build in one step (requires credentials)")
    ap.add_argument("--bucket", required=True, help="S3 bucket name")
    ap.add_argument("--prefix", default="", help="Optional bucket prefix")
    ap.add_argument("--dest", default=".cache/snowgraph", help="Local cache dir")
    ap.add_argument("--out", default="docs/benchmarks.json", help="Output JSON file")
    ap.add_argument("--min-runs", type=int, default=1, help="Min runs to include")

    return p


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.cmd == "sync":
        dest = Path(args.dest)
        sync_public_bucket(args.bucket, args.prefix, dest)
        print(f"Synced s3://{args.bucket}/{args.prefix} -> {dest}")
        return 0

    if args.cmd == "build":
        root = Path(args.root)
        out = Path(args.out)
        log = ExclusionLog()
        records = collect_reports(root, log)
        print(log.summary())
        dataset = build_visual_dataset(records, min_runs=args.min_runs)
        # Never publish OS/kernel details from the benchmark metadata
        dataset = sanitize_for_publication(dataset, root)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as f:
            json.dump(dataset, f, indent=2)
        print(f"Wrote dataset: {out}")
        return 0

    if args.cmd == "all":
        dest = Path(args.dest)
        sync_public_bucket(args.bucket, args.prefix, dest)
        log = ExclusionLog()
        records = collect_reports(dest, log)
        print(log.summary())
        dataset = build_visual_dataset(records, min_runs=args.min_runs)
        # Never publish OS/kernel details from the benchmark metadata
        dataset = sanitize_for_publication(dataset, dest)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as f:
            json.dump(dataset, f, indent=2)
        print(f"Synced and wrote dataset: {out}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
