"""Keep host/OS details out of the public dataset.

Benchmark metadata (<test>.meta.json) records the machine's OS, including the exact
Linux kernel release. That is useful privately but must never be published:
a kernel version tells an attacker which vulnerabilities a host may have.

Two layers of protection, both applied before benchmarks.json is written:
  1. scrub_dataset: recursively drop any OS/host-identifying keys from the dataset.
  2. assert_no_os_details: collect every OS value found in the source meta files and
     refuse to write the dataset if any of them still occurs anywhere in it.
"""
import json
from pathlib import Path
from typing import Any, Iterable, Set

# Keys that must never appear in the published dataset (compared case-insensitively)
SENSITIVE_KEYS = {
    "os",
    "release",
    "kernel",
    "kernel_release",
    "kernel_version",
    "uname",
    "platform_release",
    "hostname",
    "python",
}


def scrub_dataset(obj: Any) -> Any:
    """Return a copy of obj with all SENSITIVE_KEYS removed at any depth."""
    if isinstance(obj, dict):
        return {
            k: scrub_dataset(v)
            for k, v in obj.items()
            if str(k).lower() not in SENSITIVE_KEYS
        }
    if isinstance(obj, list):
        return [scrub_dataset(v) for v in obj]
    return obj


def _meta_files(root: Path) -> Iterable[Path]:
    # Covers both the flat layout and the bucket's nested "<name>.meta.json/<name>.meta.json"
    return (p for p in root.rglob("*.meta.json") if p.is_file())


def collect_os_values(root: Path) -> Set[str]:
    """All OS strings (kernel release, python version, ...) recorded in meta files under root."""
    values: Set[str] = set()
    if not root.exists():
        return values
    for path in _meta_files(root):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        os_info = meta.get("os") if isinstance(meta, dict) else None
        if not isinstance(os_info, dict):
            continue
        for key, val in os_info.items():
            # "Linux" alone is not sensitive and would match command paths (e.g. "linux-amd64")
            if key == "platform" or not isinstance(val, str):
                continue
            if val.strip():
                values.add(val.strip())
    return values


def assert_no_os_details(dataset: Any, root: Path) -> None:
    """Raise if the serialized dataset contains any OS value from the source meta files."""
    text = json.dumps(dataset)
    leaked = sorted(v for v in collect_os_values(root) if v in text)
    if leaked:
        raise RuntimeError(
            "Refusing to write dataset: it contains OS/kernel details from the benchmark "
            f"metadata ({len(leaked)} value(s)). These must never be published."
        )


def sanitize_for_publication(dataset: Any, root: Path) -> Any:
    """Scrub the dataset and verify nothing from the meta files' OS section remains."""
    clean = scrub_dataset(dataset)
    assert_no_os_details(clean, root)
    return clean
