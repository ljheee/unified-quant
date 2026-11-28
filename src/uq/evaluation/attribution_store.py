"""Immutable, source-recomputable NAV attribution diagnostics."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from ..contracts.canonical_v2 import fsync_dir, fsync_tree
from ..contracts.gate_contracts import canonical_json, sha256_json, validate_contract
from ..contracts.paths import reject_symlinks_within
from ..errors import ContractError
from ..research_chain.provenance import capture_environment
from .attribution import evaluate_published_attribution


_SCHEMAS = {
    1: "backtest_nav_attribution.v1.json",
    2: "backtest_nav_attribution.v2.json",
    3: "backtest_nav_attribution.v3.json",
}
_FAMILY = "backtest_nav_attributions"


def _generation(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ContractError("invalid NAV attribution generation")
    return value


class NavAttributionStore:
    """Store one diagnostic report per content identity and re-run its source calculation on read."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _directory(self, generation: str) -> Path:
        directory = self.root / _FAMILY / f"generation={_generation(generation)}"
        reject_symlinks_within(self.root, directory, label="NAV attribution store")
        return directory

    def _read_directory(self, directory: Path, generation: str) -> dict[str, Any]:
        path = directory / "manifest.json"
        reject_symlinks_within(self.root, path, label="NAV attribution manifest")
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ContractError("NAV attribution manifest is unavailable or malformed") from exc
        version = manifest.get('record_version') if isinstance(manifest, dict) else None
        if type(version) is not int or version not in _SCHEMAS:
            raise ContractError('unsupported NAV attribution report version')
        validate_contract(_SCHEMAS[version], manifest)
        if (manifest["generation_id"] != generation
                or sha256_json({key: value for key, value in manifest.items()
                                if key != "generation_id"}) != generation):
            raise ContractError("NAV attribution manifest identity mismatch")
        dates = [row["date"] for row in manifest["daily"]]
        window = manifest["window"]
        if (dates != sorted(set(dates)) or dates[0] != window["start_date"]
                or dates[-1] != window["end_date"] or len(dates) != window["session_count"]):
            raise ContractError("NAV attribution calendar differs from the report window")
        return manifest

    def publish(
        self, *, backtest_root: Path | str, backtest_generation: str,
        project_root: Path | str, factor_exposure_generation_id: str | None = None,
        factor_exposure_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """Recompute a reviewed v3/v4/v5 result, then atomically publish its report."""
        _generation(backtest_generation)
        report = evaluate_published_attribution(
            backtest_root=Path(backtest_root), backtest_generation=backtest_generation,
            factor_exposure_generation_id=factor_exposure_generation_id,
            factor_exposure_root=(
                None if factor_exposure_root is None else Path(factor_exposure_root)
            ),
        )
        environment = capture_environment(project_root)
        daily = report["daily"]
        manifest: dict[str, Any] = {
            "record_version": (
                3 if factor_exposure_generation_id is not None
                else 2 if report['profile'] == 'backtest_nav_attribution_v2'
                else 1
            ),
            "kind": "backtest_nav_attribution",
            "publication_scope": "diagnostic_only_no_quality_authorization",
            "calculator_profile": report["profile"],
            "source_bindings": report["source_bindings"],
            "environment_binding": {
                "git_head": environment["git_head"],
                "code_fingerprint": environment["code_fingerprint"],
                "environment_lock_digest_sha256": environment["environment_lock_digest_sha256"],
            },
            "window": {
                "start_date": daily[0]["date"], "end_date": daily[-1]["date"],
                "session_count": len(daily),
            },
            "daily": daily,
            "summary": report["summary"],
        }
        generation = sha256_json(manifest)
        manifest["generation_id"] = generation
        validate_contract(_SCHEMAS[manifest['record_version']], manifest)
        family = self.root / _FAMILY
        reject_symlinks_within(self.root, family, label="NAV attribution store")
        family.mkdir(parents=True, exist_ok=True)
        lock_path = family / "publication.lock"
        reject_symlinks_within(self.root, lock_path, label="NAV attribution lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            target = self._directory(generation)
            if target.exists():
                existing = self._read_directory(target, generation)
                if existing != manifest:
                    raise ContractError("NAV attribution identity collision")
                return existing
            staging = family / f".staging-{uuid.uuid4().hex}"
            reject_symlinks_within(self.root, staging, label="NAV attribution staging")
            staging.mkdir()
            try:
                (staging / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
                fsync_tree(staging)
                if self._read_directory(staging, generation) != manifest:
                    raise ContractError("staged NAV attribution changed")
                os.replace(staging, target)
                fsync_dir(family)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        return manifest

    def read(self, generation: str, *, backtest_root: Path | str) -> dict[str, Any]:
        """Verify identity and recompute every day from the reviewed source result."""
        manifest = self._read_directory(self._directory(generation), generation)
        source = evaluate_published_attribution(
            backtest_root=Path(backtest_root),
            backtest_generation=manifest["source_bindings"]["backtest"]["generation_id"],
            factor_exposure_generation_id=(
                manifest["source_bindings"].get("factor_exposure_panel", {}).get(
                    "generation_id"
                )
            ),
            factor_exposure_root=(
                None if "factor_exposure_panel" not in manifest["source_bindings"]
                else Path(manifest["source_bindings"]["factor_exposure_panel"]["store_root"])
            ),
        )
        expected = {
            "calculator_profile": source["profile"],
            "source_bindings": source["source_bindings"],
            "daily": source["daily"],
            "summary": source["summary"],
        }
        observed = {key: manifest[key] for key in expected}
        if canonical_json(observed) != canonical_json(expected):
            raise ContractError("NAV attribution does not recompute from its reviewed sources")
        return manifest
