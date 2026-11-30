"""Snowgraph: Benchmark data collector and visualizer generator.

This package provides a CLI to:
- sync a public S3 bucket containing benchmark reports
- parse and aggregate reports into a compact JSON dataset
- generate assets for a static site (GitHub Pages) to visualize results

Note: Parsers are pluggable. The default parser assumes JSON report files
with fields described in `parsers/default_json.py`. Adjust or extend as
needed once the actual bucket layout/schema is confirmed.
"""

__all__ = [
    "cli",
]
