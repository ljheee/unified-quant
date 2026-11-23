"""Current trading-grade source evidence must follow the working tree."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[1]
RECORD = ROOT / "evidence/trading-grade/current-source-pins-20261107.json"


def test_current_trading_grade_source_pins_cover_historical_scopes_and_are_fresh():
    current = json.loads(RECORD.read_text(encoding="utf-8"))
    expected_paths: set[str] = set()
    historical: list[str] = []
    for record in sorted((ROOT / "evidence/trading-grade").glob("*.json")):
        if record == RECORD:
            continue
        old = json.loads(record.read_text(encoding="utf-8"))
        pins = [
            item for item in old.get("implementation_files", old.get("files", []))
            if isinstance(item, dict) and "path" in item and "sha256" in item
        ]
        if not pins:
            continue
        historical.append(record.relative_to(ROOT).as_posix())
        assert re.fullmatch(r"[0-9a-f]{40}", old.get("git_head", "")), record
        assert old.get("uncommitted_worktree") is True or "uncommitted" in old.get(
            "worktree_status", ""
        ), record
        for pin in pins:
            path = pin["path"]
            normalized = PurePosixPath(path)
            assert not normalized.is_absolute() and ".." not in normalized.parts
            assert normalized.as_posix() == path
            assert re.fullmatch(r"[0-9a-f]{64}", pin["sha256"])
            assert (ROOT / path).is_file(), path
            expected_paths.add(path)
    assert len(historical) >= 16
    assert current["supersedes"] == historical
    rows = current["source_files"]
    assert len(rows) == len(expected_paths)
    assert {row["path"] for row in rows} == expected_paths
    for row in rows:
        name = row["path"]
        normalized = PurePosixPath(name)
        assert not normalized.is_absolute() and ".." not in normalized.parts
        assert normalized.as_posix() == name
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
        assert (ROOT / name).is_file()
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == row["sha256"], name
