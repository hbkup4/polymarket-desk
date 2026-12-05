#!/usr/bin/env python3
"""Who is allowed to run the Polymarket US desk. Does not call the API."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

ROOT = Path(os.environ.get("POLYMARKET_ROOT", Path.home() / ".config" / "polymarket"))


def read_json(path: Path):
    if not path.exists():
        return None
    return json.loads(path.read_text())


def tail_status(path: Path) -> dict | None:
    if not path.exists():
        return None
    last = None
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                last = json.loads(line)
            except json.JSONDecodeError:
                continue
    if not last:
        return None
    return {
        "ts": last.get("ts"),
        "status": last.get("status"),
        "source": last.get("source"),
        "reason": (last.get("reason") or "")[:160],
        "marketSlug": last.get("marketSlug"),
    }


def age(path: Path) -> str:
    if not path.exists():
        return "missing"
    stamp = path.stat().st_mtime
    mins = int((time.time() - stamp) / 60)
    clock = time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))
    return f"{clock} local ({mins}m ago)"


def main() -> None:
    pol = read_json(ROOT / "operator.json") or {}
    delegates = pol.get("delegates") or {}
    placers = [name for name, spec in delegates.items() if spec.get("may_place")]
    out = {
        "operator": pol.get("operator"),
        "armed": pol.get("armed"),
        "strategy": pol.get("strategy"),
        "mayPlace": placers,
        "support": [name for name in delegates if name not in placers],
        "lastJournal": tail_status(ROOT / "journal.jsonl"),
        "lastScanLog": age(ROOT / "logs" / "scan.out"),
        "scanExit": (ROOT / "logs" / "scan.exit").read_text().strip()
        if (ROOT / "logs" / "scan.exit").exists()
        else None,
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
