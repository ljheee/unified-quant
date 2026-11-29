"""Apply explicitly reviewed adjustment-factor repairs to canonical bars.

A vendor factor can be internally consistent but economically wrong. Repairing a
single anomalous day would create fictitious returns at both boundaries, so the
published contract requires a declared segment, its pre-anomaly baseline, the
vendor value at the first anomalous session and byte-bound evidence. The output
keeps every original field and source binding while replacing only the selected
instrument's factor through the reviewed segment.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd

from ..contracts.gate_contracts import validate_contract
from ..errors import ContractError


@dataclass(frozen=True)
class SegmentRepair:
    repair_id: str
    instrument: str
    baseline_session: date
    baseline_factor: float
    start_date: date
    end_date: date
    expected_vendor_factor_at_start: float
    replacement_factor_at_start: float
    policy: str
    coverage_policy: str
    rationale: str
    evidence: tuple[dict[str, str], ...]
    document_sha256: str

    @property
    def scale(self) -> float:
        return self.replacement_factor_at_start / self.expected_vendor_factor_at_start

    def binding(self) -> dict[str, Any]:
        return {
            "repair_id": self.repair_id,
            "instrument": self.instrument,
            "baseline_session": self.baseline_session.isoformat(),
            "baseline_factor": self.baseline_factor,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "expected_vendor_factor_at_start": self.expected_vendor_factor_at_start,
            "replacement_factor_at_start": self.replacement_factor_at_start,
            "scale": self.scale,
            "policy": self.policy,
            "coverage_policy": self.coverage_policy,
            "evidence": list(self.evidence),
            "document_sha256": self.document_sha256,
        }


def _resolve_evidence_path(path: str, *, project_root: Path | None) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    root = project_root or Path.cwd()
    return root / candidate


def _positive_finite(value: object, *, field: str) -> float:
    if type(value) not in {int, float}:
        raise ContractError(f"adjustment repair {field} must be numeric")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ContractError(f"adjustment repair {field} must be finite and positive")
    return number


def load_segment_repairs(
    path: Path | str,
    *,
    project_root: Path | str | None = None,
) -> tuple[SegmentRepair, ...]:
    repair_path = Path(path)
    try:
        raw = repair_path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError(f"adjustment repair document is unavailable: {repair_path}") from exc
    validate_contract("adjustment_segment_repair.v1.json", document)
    document_sha256 = hashlib.sha256(raw).hexdigest()
    root = None if project_root is None else Path(project_root)
    repairs: list[SegmentRepair] = []
    seen_ids: set[str] = set()
    seen_instruments: set[str] = set()
    for item in document["repairs"]:
        repair_id = item["repair_id"]
        instrument = item["instrument"]
        if repair_id in seen_ids:
            raise ContractError(f"adjustment repair id is duplicated: {repair_id}")
        if instrument in seen_instruments:
            raise ContractError(f"adjustment repair instrument is duplicated: {instrument}")
        seen_ids.add(repair_id)
        seen_instruments.add(instrument)
        baseline_session = date.fromisoformat(item["baseline_session"])
        start_date = date.fromisoformat(item["start_date"])
        end_date = date.fromisoformat(item["end_date"])
        if not baseline_session < start_date <= end_date:
            raise ContractError(
                f"adjustment repair dates must satisfy baseline < start <= end: {repair_id}"
            )
        baseline_factor = _positive_finite(item["baseline_factor"], field="baseline_factor")
        replacement_factor = _positive_finite(
            item["replacement_factor_at_start"],
            field="replacement_factor_at_start",
        )
        if not math.isclose(
            baseline_factor, replacement_factor, rel_tol=0, abs_tol=1e-12
        ):
            raise ContractError(
                "adjustment repair replacement factor must anchor to the declared "
                f"baseline for {repair_id}"
            )
        expected_vendor_factor = _positive_finite(
            item["expected_vendor_factor_at_start"],
            field="expected_vendor_factor_at_start",
        )
        if math.isclose(
            expected_vendor_factor, replacement_factor, rel_tol=0, abs_tol=1e-12
        ):
            raise ContractError(
                f"adjustment repair does not change the vendor factor: {repair_id}"
            )
        for evidence in item["evidence"]:
            evidence_path = _resolve_evidence_path(evidence["path"], project_root=root)
            try:
                actual = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            except OSError as exc:
                raise ContractError(
                    f"adjustment repair evidence is unavailable: {evidence_path}"
                ) from exc
            if actual != evidence["sha256"]:
                raise ContractError(
                    f"adjustment repair evidence checksum changed: {evidence_path}"
                )
        repairs.append(SegmentRepair(
            repair_id=repair_id,
            instrument=instrument,
            baseline_session=baseline_session,
            baseline_factor=baseline_factor,
            start_date=start_date,
            end_date=end_date,
            expected_vendor_factor_at_start=expected_vendor_factor,
            replacement_factor_at_start=replacement_factor,
            policy=item["policy"],
            coverage_policy=item["coverage_policy"],
            rationale=item["rationale"],
            evidence=tuple(dict(value) for value in item["evidence"]),
            document_sha256=document_sha256,
        ))
    return tuple(repairs)


def apply_segment_repairs(
    frame: pd.DataFrame,
    session: date,
    repairs: Iterable[SegmentRepair],
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Return a repaired copy and one audit row per changed canonical row."""
    if not isinstance(frame, pd.DataFrame) or not {"instrument", "adj_factor"} <= set(frame):
        raise ContractError("adjustment repair requires a bars frame with instrument and adj_factor")
    if frame["instrument"].duplicated().any():
        raise ContractError("adjustment repair input has duplicate instruments")
    repaired = frame.copy(deep=True)
    applied: list[dict[str, Any]] = []
    for repair in repairs:
        if not repair.start_date <= session <= repair.end_date:
            continue
        mask = repaired["instrument"].eq(repair.instrument)
        if not mask.any():
            continue
        rows = repaired.loc[mask, "adj_factor"]
        if rows.isna().any():
            raise ContractError(
                f"adjustment repair target has a null factor on {session}: {repair.instrument}"
            )
        original = float(rows.iloc[0])
        if not math.isfinite(original) or original <= 0:
            raise ContractError(
                f"adjustment repair target has an invalid factor on {session}: {repair.instrument}"
            )
        if session == repair.start_date and not math.isclose(
            original, repair.expected_vendor_factor_at_start, rel_tol=0, abs_tol=1e-12
        ):
            raise ContractError(
                f"adjustment repair vendor factor changed at {session}: "
                f"expected {repair.expected_vendor_factor_at_start}, observed {original}"
            )
        replacement = original * repair.scale
        if not math.isfinite(replacement) or replacement <= 0:
            raise ContractError("adjustment repair produced a non-positive factor")
        repaired.loc[mask, "adj_factor"] = replacement
        applied.append({
            "repair_id": repair.repair_id,
            "instrument": repair.instrument,
            "session_date": session.isoformat(),
            "original_adj_factor": original,
            "replacement_adj_factor": replacement,
            "scale": repair.scale,
        })
    return repaired, applied


def validate_only_reviewed_rows_changed(
    original: pd.DataFrame,
    repaired: pd.DataFrame,
    session: date,
    repairs: Iterable[SegmentRepair],
) -> None:
    """Prove a repaired frame differs only at active, reviewed target rows.

    The publisher uses this as a last boundary check. ``apply_segment_repairs`` is
    small enough to audit directly, but a future refactor must not be able to
    alter source prices, another security, a null, or an out-of-segment factor
    while still publishing a plausible quality report.
    """
    if list(original.columns) != list(repaired.columns):
        raise ContractError("adjustment repair changed the canonical column set")
    if len(original) != len(repaired):
        raise ContractError("adjustment repair changed the canonical row count")
    if not original.index.equals(repaired.index):
        raise ContractError("adjustment repair changed canonical row order")

    repairs_tuple = tuple(repairs)
    active = {
        repair.instrument: repair
        for repair in repairs_tuple
        if repair.start_date <= session <= repair.end_date
    }
    allowed_instruments = set(active)
    outside = ~original["instrument"].isin(allowed_instruments)
    try:
        pd.testing.assert_frame_equal(
            original.loc[outside].reset_index(drop=True),
            repaired.loc[outside].reset_index(drop=True),
            check_dtype=True,
            check_exact=True,
            obj="non-target canonical rows",
        )
    except AssertionError as exc:
        raise ContractError(
            "adjustment repair changed a non-target canonical row"
        ) from exc

    non_factor_columns = [column for column in original.columns if column != "adj_factor"]
    try:
        pd.testing.assert_frame_equal(
            original.loc[:, non_factor_columns].reset_index(drop=True),
            repaired.loc[:, non_factor_columns].reset_index(drop=True),
            check_dtype=True,
            check_exact=True,
            obj="canonical fields other than adj_factor",
        )
    except AssertionError as exc:
        raise ContractError(
            "adjustment repair changed a canonical field other than adj_factor"
        ) from exc

    for instrument, repair in active.items():
        mask = original["instrument"].eq(instrument)
        if int(mask.sum()) != 1:
            raise ContractError(
                f"adjustment repair target must occur exactly once on {session}: "
                f"{instrument}"
            )
        original_factor = float(original.loc[mask, "adj_factor"].iloc[0])
        repaired_factor = float(repaired.loc[mask, "adj_factor"].iloc[0])
        expected = original_factor * repair.scale
        if not math.isclose(repaired_factor, expected, rel_tol=0, abs_tol=1e-12):
            raise ContractError(
                f"adjustment repair target value is not the reviewed constant scale "
                f"on {session}: {instrument}"
            )


def validate_repair_coverage(
    frames: Mapping[date, pd.DataFrame],
    repairs: Iterable[SegmentRepair],
) -> None:
    """Enforce declared target coverage and the immediate session baseline.

    A repair that silently skips missing target rows is not a segment repair: the
    factor can resume under the anomaly after an unobserved gap. Require one
    finite, positive factor for every published session in the repaired segment.
    """
    sessions = sorted(frames)
    if not sessions:
        raise ContractError("adjustment repair source has no published sessions")
    for repair in repairs:
        prior = [session for session in sessions if session < repair.start_date]
        if not prior or prior[-1] != repair.baseline_session:
            observed = None if not prior else prior[-1].isoformat()
            raise ContractError(
                "adjustment repair baseline must be the immediately preceding "
                f"published session for {repair.instrument}: expected "
                f"{repair.baseline_session}, observed {observed}"
            )
        segment = [
            session for session in sessions
            if repair.start_date <= session <= repair.end_date
        ]
        if not segment:
            raise ContractError(
                f"adjustment repair segment has no published sessions: {repair.repair_id}"
            )
        for session in segment:
            frame = frames[session]
            if "instrument" not in frame or "adj_factor" not in frame:
                raise ContractError(
                    f"adjustment repair source frame is incomplete on {session}"
                )
            matches = frame.loc[frame["instrument"].eq(repair.instrument), "adj_factor"]
            if len(matches) != 1:
                raise ContractError(
                    "adjustment repair requires exactly one target row on every "
                    f"published segment session: {repair.instrument} on {session}"
                )
            factor = matches.iloc[0]
            if pd.isna(factor) or not math.isfinite(float(factor)) or float(factor) <= 0:
                raise ContractError(
                    f"adjustment repair target factor is invalid on {session}: "
                    f"{repair.instrument}"
                )


def validate_baseline_factors(
    baseline_frames: Mapping[date, pd.DataFrame],
    repairs: Iterable[SegmentRepair],
) -> None:
    """Verify each declared baseline factor before any output is published."""
    for repair in repairs:
        frame = baseline_frames.get(repair.baseline_session)
        if frame is None:
            raise ContractError(
                f"adjustment repair baseline partition is unavailable: {repair.baseline_session}"
            )
        if "instrument" not in frame or "adj_factor" not in frame:
            raise ContractError(
                f"adjustment repair baseline frame is incomplete: {repair.baseline_session}"
            )
        matches = frame.loc[frame["instrument"].eq(repair.instrument), "adj_factor"]
        if len(matches) != 1 or pd.isna(matches.iloc[0]):
            raise ContractError(
                f"adjustment repair baseline is unavailable for {repair.instrument} "
                f"on {repair.baseline_session}"
            )
        observed = float(matches.iloc[0])
        if not math.isclose(observed, repair.baseline_factor, rel_tol=0, abs_tol=1e-12):
            raise ContractError(
                f"adjustment repair baseline factor changed for {repair.instrument}: "
                f"expected {repair.baseline_factor}, observed {observed}"
            )
