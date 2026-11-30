"""Decide which uploaded benchmark runs are published on the website.

snowbench uploads every run, including failed ones and runs of unreleased snowcopy
builds. Only runs that pass `check_run` end up in benchmarks.json:

1. The run completed without failure (meta `status` is "completed").
2. rclone, s5cmd and snowcopy were all benchmarked in the run, each with measured times.
3. Every snowcopy binary in the run matched a published GitHub release
   (meta `snowcopy_release`, written by snowbench's release check).

Runs uploaded before snowbench recorded `status` / `snowcopy_release` are "legacy":
back then only successful runs were uploaded, and no unreleased builds had been
benchmarked, so a missing field is accepted.
"""
from typing import Dict, Iterable, List, Optional, Tuple

REQUIRED_TOOLS = ("rclone", "s5cmd", "snowcopy")


def check_run(meta: Dict, tools_with_times: Iterable[str]) -> Tuple[bool, Optional[str]]:
    """Return (publish, reason). `reason` explains an exclusion and is None when published."""
    status = meta.get("status")
    if status is not None and status != "completed":
        failure = meta.get("failure_reason")
        return False, f"run failed{f': {failure}' if failure else ''}"

    present = set(tools_with_times)
    missing = [t for t in REQUIRED_TOOLS if t not in present]
    if missing:
        return False, f"missing tools: {', '.join(missing)}"

    if "snowcopy_release" in meta:
        releases = meta.get("snowcopy_release") or {}
        if not releases:
            return False, "snowcopy release not verified"
        unreleased = [name for name, info in releases.items() if not (info or {}).get("tag")]
        if unreleased:
            return False, f"unreleased snowcopy build: {', '.join(sorted(unreleased))}"

    return True, None


class ExclusionLog:
    """Collects why runs were left out, for a short summary after a build."""

    def __init__(self) -> None:
        self.included = 0
        self.excluded: List[Tuple[str, str]] = []

    def add(self, source: str, publish: bool, reason: Optional[str]) -> None:
        if publish:
            self.included += 1
        else:
            self.excluded.append((source, reason or "excluded"))

    def summary(self) -> str:
        lines = [f"Runs published: {self.included}, excluded: {len(self.excluded)}"]
        for source, reason in self.excluded:
            lines.append(f"  excluded {source}: {reason}")
        return "\n".join(lines)
