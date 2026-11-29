import re
from pathlib import Path
from typing import Dict, List, Optional

from .parsers.default_json import try_parse_report
from .parsers.hyperfine import try_parse_hyperfine

# Each benchmark execution writes into a timestamped folder, e.g.
# <machine>/<test>/20261127_085450/<test>.json/<test>.json
_SESSION_RE = re.compile(r"^\d{8}_\d{6}$")


def _session_from_path(path: Path, root: Path) -> Optional[str]:
    """Return the timestamped session folder name (YYYYMMDD_HHMMSS) for a report path."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    for part in parts:
        if _SESSION_RE.match(part):
            return part
    return None


def collect_reports(root: Path) -> List[Dict]:
    """Walk the root directory and collect normalized run records.

    Currently parses JSON files via the default parser. Can be extended with
    additional parsers as needed.
    """
    records: List[Dict] = []

    if not root.exists():
        return records

    for path in root.rglob("*.json"):
        session = _session_from_path(path, root)
        # Prefer hyperfine+meta pairs when available
        hf = list(try_parse_hyperfine(path))
        if hf:
            # Infer machine name from first component under root
            machine = None
            try:
                rel = path.relative_to(root)
                parts = rel.parts
                if parts:
                    machine = parts[0]
            except Exception:
                machine = None

            for rec in hf:
                if machine and "machine" not in rec:
                    rec["machine"] = machine
                if session and "session" not in rec:
                    rec["session"] = session
                records.append(rec)
            continue
        # Otherwise, attempt default JSON parser
        for rec in try_parse_report(path):
            # Infer machine for default parser as well
            if "machine" not in rec:
                try:
                    rel = path.relative_to(root)
                    parts = rel.parts
                    if parts:
                        rec["machine"] = parts[0]
                except Exception:
                    pass
            if session and "session" not in rec:
                rec["session"] = session
            records.append(rec)

    return records
