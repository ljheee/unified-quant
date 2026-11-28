#!/usr/bin/env python3
"""Publish window-level market inputs bound by versioned backtest configs.

`BacktestMarketDatasetStore.read_frame` had no writer: only
`tests/test_research_chain_phase4.py` ever produced its
`backtest_market_data/dataset=<generation>` layout, so no real run could supply
the calendar, suspension or corporate-action input that backtest configs
reference as one `{generation_id, checksum_sha256}` pair per family
(`specs/layers/paper-execution-research-integration-plan.md` phase 0.5 names this
gap: "They exist as binding names only ... Real runs need publishers").

This is that publisher.  Every input is derived from already-governed artifacts
in the same data root -- no new vendor, no live API call:

  * calendar        - the sessions present in `canonical/bars_daily/v2`, i.e. the
                      sessions the price panel itself is built from.  Deriving the
                      calendar from the price source (rather than a second vendor
                      calendar) is what makes the backtest's
                      `set(price_dates) == set(calendar_dates)` invariant hold by
                      construction instead of by reconciliation.
  * suspension      - per-session rows from the bars `status` column, which
                      `specs/layers/paper-execution-research-integration-plan.md`
                      names as the *primary* source; Tushare `suspend_d` is
                      recorded as reconciliation provenance, never a second truth.
  * corporate_action - per-ex-date instruments from the dividend disclosure
                      store's implemented records, the same `DividendEventStore`
                      the adjustment chain derives factors from.

Each family is one immutable whole-window artifact, matching the owning config
contract. v4 adds a detailed dividend-event panel and a complete-window
rights-issue exclusion attestation. Review v2 adds source-hash-bound special
events and publishes the version-3 event dataset. Review v3 requires an
explicit source-bound decision for each ambiguous same-day distribution and
publishes the version-4 event dataset with one combined economic event per key.
Review v4 additionally binds issuer evidence before interpreting an implemented
pure-share record's two missing cash fields as economic zero; it publishes the
version-5 event dataset. Review v5 binds every cross-announcement source ID and
an issuer total; reviewed domestic-individual panels use dataset v7.
This is deliberately *not* the paper path's
per-session `partition_set` layout, so this script does not write
`market-datasets/`; see `docs/subsystems/research-chain.md`.

Usage:
  python scripts/publish_backtest_market_data.py \
      --data-root data/bars-a500-store \
      --dividend-root data/dividend-store \
      --start 2025-08-29 --end 2025-09-30 \
      --out evidence/reference-data/backtest-market-inputs-....json

Exit 1 if any family fails; already-published windows are recorded as skipped so
an interrupted run resumes by re-running the same command.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import sys
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pandas as pd

from uq.contracts.dividend_events import DividendEventStore
from uq.contracts.canonical_v2 import read_canonical_partition
from uq.contracts.artifacts import UniverseSnapshotStore
from uq.contracts.gate_contracts import sha256_json, validate_contract
from uq.contracts.paths import reject_symlinks_within
from uq.contracts.schema import load_schema
from uq.errors import ContractError
from uq.research_chain.owning_contracts import BacktestMarketDatasetStore
from uq.backtest.corporate_actions import (
    ACTION_EVENT_COLUMNS,
    dividend_coverage_row,
    dividend_resolution_coverage_row,
    pure_share_cash_coverage_row,
    normalize_action_events,
    rights_issue_coverage_row,
    special_action_coverage_row,
    special_action_exclusion_row,
)

PRODUCER = "scripts/publish_backtest_market_data.py"
_BARS_SCHEMA = load_schema(Path(__file__).resolve().parents[1] / "config/schemas/bars_daily.v2.yaml")


def _is_domestic_individual_a_share(instrument: str) -> bool:
    """Return whether a canonical instrument belongs to the reviewed account class."""
    code, separator, exchange = instrument.partition(".")
    if separator != "." or len(code) != 6 or not code.isdigit():
        return False
    if exchange == "XSHG":
        return not code.startswith("900")
    if exchange == "XSHE":
        return not code.startswith(("200", "201"))
    return exchange == "XBSE"


def _scope_corporate_actions(
    frame: pd.DataFrame, instruments: set[str] | None,
) -> pd.DataFrame:
    """Keep coverage markers and rows for members of the reviewed run universe."""
    if instruments is None:
        return frame
    keep = frame["instrument"].astype(str).str.startswith("__") | frame["instrument"].isin(
        instruments
    )
    return frame.loc[keep].reset_index(drop=True)


def _canonical_sessions(data_root: Path, start: dt.date, end: dt.date) -> list[dt.date]:
    base = data_root / "canonical" / "bars_daily" / "v2"
    if not base.is_dir():
        raise SystemExit(f"missing canonical bars root: {base}")
    sessions = sorted(
        dt.date.fromisoformat(child.name.split("=", 1)[1])
        for child in base.iterdir()
        if child.is_dir() and child.name.startswith("date=")
    )
    window = [session for session in sessions if start <= session <= end]
    if not window:
        raise SystemExit(f"no canonical bars partitions in {start}..{end}")
    return window


def _canonical_frame(data_root: Path, session: dt.date) -> pd.DataFrame:
    return read_canonical_partition(data_root, _BARS_SCHEMA, session)


def _calendar_frame(sessions: list[dt.date]) -> pd.DataFrame:
    """One row per session the price panel is built from.

    The column is `date`, which is what `BacktestStageAdapter` requires of the
    calendar (`required_columns={"date"}`); the canonical store's own
    `trading_calendar_snapshot_v1` uses `session_date`, so the two layouts are not
    interchangeable by construction.
    """
    return pd.DataFrame(
        [{"date": session.isoformat(), "instrument": "CALENDAR"} for session in sessions],
        columns=["date", "instrument"],
    )


def _suspension_frame(data_root: Path, sessions: list[dt.date]) -> pd.DataFrame:
    """Per-session suspended instruments from the bars `status` column.

    `status` is the primary source; anything that is not `trading` (including
    `delisted` and `unknown`) is recorded as suspended so the backtest cannot
    trade it, which is the conservative direction.

    A name the universe carries but the session's panel does not carry at all is
    recorded as suspended too.  The bars partitions are per-session and only
    contain rows the vendor returned, so a genuinely suspended or otherwise
    absent name simply has no row -- and a `status`-only read is blind to it.
    Without this the backtest marks to market a holding it has no price for and
    refuses the whole run at the last stage.
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    present_by_day: dict[str, set[str]] = {}
    for session in sessions:
        frame = _canonical_frame(data_root, session)
        status = frame["status"].astype(str) if "status" in frame else None
        if status is None:
            raise SystemExit(f"canonical bars partition {session} has no status column")
        present = set(frame["instrument"].astype(str))
        present_by_day[session.isoformat()] = present
        seen |= present
        suspended = frame.loc[status != "trading", ["instrument"]].copy()
        suspended["date"] = session.isoformat()
        suspended["suspended"] = True
        rows.extend(suspended.to_dict(orient="records"))
    # Absent-for-the-whole-window names are not part of this universe and are not
    # recorded: only names the panel carries on *some* session can be held, so
    # only those need an explicit absence row for the sessions they miss.
    for session in sessions:
        present = present_by_day[session.isoformat()]
        for instrument in sorted(seen - present):
            rows.append({"date": session.isoformat(), "instrument": instrument,
                         "suspended": True})
    frame = pd.DataFrame(rows, columns=["date", "instrument", "suspended"])
    if frame.empty:
        # The store refuses an empty frame, and an all-trading window is a real
        # state rather than a missing input, so publish one explicit negative row.
        frame = pd.DataFrame(
            [{"date": sessions[0].isoformat(), "instrument": "NONE_SUSPENDED", "suspended": False}],
            columns=["date", "instrument", "suspended"],
        )
    return frame


def _corporate_action_frame(dividend_root: Path, start: dt.date, end: dt.date) -> pd.DataFrame:
    """Per-ex-date instruments with an implemented corporate action.

    Reads the same `DividendEventStore` the adjustment chain derives factors from,
    and takes only records whose `div_proc` marks them implemented and whose
    `ex_date` falls in the window, so the exclusion set cannot widen past the
    window or include an announced-but-not-yet-effective event.
    """
    store = DividendEventStore(dividend_root)
    rows: list[dict[str, Any]] = []
    for partition_date in sorted(
        path for path in (dividend_root / "dividend_events").glob("*")
        if path.is_dir() and not path.name.startswith(".")
    ):
        announcement = dt.date.fromisoformat(partition_date.name)
        # The *announcement* may be any date up to the run's visibility cutoff: an
        # ex-date inside the window can be announced before it (and the disclosure
        # store is announcement-anchored, so a partition outside the window is
        # ordinary).  Only the resulting `ex_date` is window-bound, below.
        events = store.read_events(announcement)
        if events.empty:
            continue
        # `read_events` returns the normalized frame: `instrument` (canonical
        # spelling) replaces the disclosure's `ts_code`, and `record_id` is added.
        implemented = events[events["div_proc"].astype(str) == "实施"]
        for row in implemented.to_dict(orient="records"):
            ex_date = str(row.get("ex_date") or "")
            if not ex_date or not row.get("instrument"):
                continue
            rows.append({"date": ex_date, "instrument": str(row["instrument"])})
    frame = pd.DataFrame(rows, columns=["date", "instrument"])
    if frame.empty:
        frame = pd.DataFrame(
            [{"date": start.isoformat(), "instrument": "NONE_IMPLEMENTED"}],
            columns=["date", "instrument"],
        )
    # Keep only ex-dates inside the window: the exclusion set must not widen past
    # it, and an announcement whose ex-date lands later is not this window's event.
    in_window = frame[frame["date"].astype(str).apply(
        lambda value: start.isoformat() <= value <= end.isoformat()
    )]
    if in_window.empty:
        return frame
    return in_window.drop_duplicates().sort_values(
        ["date", "instrument"], kind="mergesort"
    ).reset_index(drop=True)


def _verify_review_source(
    review_path: Path, relative_name: str, digest: str, *, label: str,
) -> None:
    """Verify a source's exact bytes within the review document directory."""
    if (not isinstance(relative_name, str) or not relative_name
            or not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
        raise ContractError(f"{label} source identity is invalid")
    relative = PurePosixPath(relative_name)
    if (relative.is_absolute() or ".." in relative.parts
            or relative.as_posix() != relative_name):
        raise ContractError(f"{label} source path must stay under review directory")
    source_path = review_path.parent / relative_name
    reject_symlinks_within(review_path.parent, source_path,
                           label=f"{label} source document")
    try:
        actual = hashlib.sha256(source_path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ContractError(f"{label} source document is unavailable") from exc
    if actual != digest:
        raise ContractError(f"{label} source document checksum mismatch")


def _reviewed_cross_announcement_event(
    instrument: str, ex_date: str, revisions: list[dict[str, Any]],
    decision: dict[str, Any], review_bytes: bytes, dividend_approval_ref: str,
) -> dict[str, Any]:
    """Collapse exact source IDs only after an issuer-bound whole-key decision."""
    actual_ids = sorted(row["record_id"] for row in revisions)
    if actual_ids != decision["source_record_ids"]:
        raise ContractError("cross-announcement dividend source ids differ from implemented records")
    if any(str(row.get("imp_ann_date")) != decision["issuer_notice_date"] for row in revisions):
        raise ContractError("cross-announcement dividend issuer date differs from source implementation")
    included_ids = set(decision["included_record_ids"])
    included = [row for row in revisions if row["record_id"] in included_ids]
    if len(included) != len(included_ids):
        raise ContractError("cross-announcement dividend included source ids are missing")
    if len({str(row.get("end_date")) for row in included}) != len(included):
        raise ContractError("cross-announcement dividend includes a fiscal period twice")

    def normalized_date(value: Any) -> str | None:
        return None if value is None or pd.isna(value) else str(value)

    for field in ("record_date", "pay_date"):
        if len({normalized_date(row.get(field)) for row in revisions}) != 1:
            raise ContractError("cross-announcement dividend has different settlement dates")
    cash_total = Decimal(0)
    stock_total = Decimal(0)
    stock_listing_dates: set[str | None] = set()
    for row in included:
        if any(row.get(field) in (None, "") or pd.isna(row[field])
               for field in ("cash_div", "cash_div_tax", "stk_div")):
            raise ContractError("cross-announcement dividend included source amount is missing")
        try:
            cash = Decimal(str(row["cash_div"]))
            stock = Decimal(str(row["stk_div"]))
            components = [Decimal(str(row[field])) for field in ("stk_bo_rate", "stk_co_rate")
                          if row.get(field) not in (None, "") and pd.notna(row[field])]
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise ContractError("cross-announcement dividend included source amount is invalid") from exc
        if (not cash.is_finite() or not stock.is_finite()
                or cash < 0 or stock < 0
                or any(not part.is_finite() or part < 0 for part in components)
                or abs(stock - sum(components, Decimal(0))) > Decimal("0.000000001")):
            raise ContractError("cross-announcement dividend included source amounts disagree")
        cash_total += cash
        stock_total += stock
        if stock > 0:
            stock_listing_dates.add(normalized_date(row.get("div_listdate")))
    if len(stock_listing_dates) > 1:
        raise ContractError("cross-announcement dividend has different stock listing dates")

    expected_cash = Decimal(str(decision["expected_cash_div_after_tax_per_share"]))
    expected_stock = Decimal(str(decision["expected_stock_div_per_share"]))
    if (not expected_cash.is_finite() or not expected_stock.is_finite()
            or expected_cash < 0 or expected_stock != stock_total):
        raise ContractError("cross-announcement dividend issuer total is invalid")
    if decision["resolution_kind"] == "sum_source_components":
        all_periods = {str(row.get("end_date")) for row in revisions}
        included_periods = {str(row.get("end_date")) for row in included}
        if included_periods != all_periods or expected_cash != cash_total:
            raise ContractError("cross-announcement dividend source sum differs from reviewed total")
    record_date = normalized_date(included[0].get("record_date"))
    pay_date = normalized_date(included[0].get("pay_date"))
    listing_date = next(iter(stock_listing_dates), None)
    if (record_date is None or expected_cash > 0 and pay_date is None
            or expected_stock > 0 and listing_date is None):
        raise ContractError("cross-announcement dividend lacks a settlement date")
    source_id = sha256_json({
        "cross_announcement_resolution_version": 1,
        "instrument": instrument, "ex_date": ex_date,
        "source_record_ids": actual_ids,
        "included_record_ids": decision["included_record_ids"],
        "resolution_kind": decision["resolution_kind"],
        "cash_div_after_tax": float(expected_cash),
        "stock_div_per_share": float(expected_stock),
        "issuer_notice_date": decision["issuer_notice_date"],
        "source_document_sha256": decision["source_document_sha256"],
        "review_digest": hashlib.sha256(review_bytes).hexdigest(),
    })
    return {
        "event_type": "dividend", "event_id": source_id,
        "instrument": instrument, "record_date": record_date,
        "ex_date": ex_date, "pay_date": pay_date,
        "div_listdate": listing_date,
        "cash_div_after_tax": float(expected_cash),
        "stock_div_per_share": float(expected_stock),
        "source_announcement_date": max(row["_announcement"] for row in revisions),
        "implementation_announcement_date": decision["issuer_notice_date"],
        "source_record_id": source_id, "source_approval_ref": dividend_approval_ref,
        "reason": f"reviewed_cross_announcement_{decision['resolution_kind']}",
        "window_start": None, "window_end": None, "coverage_complete": None,
    }


def _corporate_action_events_frame(
    dividend_root: Path, start: dt.date, end: dt.date, sessions: list[dt.date],
    rights_document_path: Path,
    *, source_exdates: set[tuple[str, str]] | None = None,
    allow_bonus_tax_account: bool = False,
) -> pd.DataFrame:
    """Build the reviewed v4/v5 settlement panel from implemented disclosures.

    Rights issues have no governed source, so v4 requires a separately reviewed,
    complete-window exclusion document. Dividend revisions are selected by the
    latest announcement visible by ex-date. Review v3+ may resolve multiple
    latest rows into one entitlement. Review v4+ may resolve a pure-share
    record's missing cash fields with issuer evidence. Review v5 may resolve
    distinct fiscal periods across announcement partitions.
    """
    try:
        review_bytes = rights_document_path.read_bytes()
        document = json.loads(review_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("rights-issue exclusion document is unavailable or malformed") from exc
    if not isinstance(document, dict):
        raise ContractError("rights-issue exclusion document must be an object")
    approval_ref = document.get("source_approval_ref")
    dividend_approval_ref = document.get("dividend_source_approval_ref")
    exclusions = document.get("exclusions")
    review_version = document.get("review_version", 1)
    if type(review_version) is not int or review_version not in (1, 2, 3, 4, 5):
        raise ContractError("unsupported corporate-action review version")
    if allow_bonus_tax_account and review_version not in (4, 5):
        raise ContractError("v5 bonus-tax account requires corporate-action review v4/v5")
    if review_version == 5 and not allow_bonus_tax_account:
        raise ContractError("cross-announcement review v5 requires a domestic-individual tax account")
    if review_version in (2, 3, 4, 5):
        validate_contract(f"corporate_action_review.v{review_version}.json", document)
    if review_version == 1 and any(
        key in document for key in ("special_exclusions", "special_source_approval_ref",
                                 "special_action_coverage_complete", "same_day_resolutions",
                                 "pure_share_zero_cash_resolutions")
    ):
        raise ContractError("legacy corporate-action review cannot declare special exclusions")
    special_exclusions = document.get("special_exclusions", []) if review_version >= 2 else []
    special_ref = document.get("special_source_approval_ref")
    if (document.get("window_start") != start.isoformat()
            or document.get("window_end") != end.isoformat()
            or document.get("coverage_complete") is not True
            or document.get("dividend_coverage_complete") is not True
            or not isinstance(dividend_approval_ref, str) or not dividend_approval_ref.strip()
            or not isinstance(exclusions, list)):
        raise ContractError("corporate-action review does not attest complete dividend and rights coverage")
    if review_version >= 2 and (
        document.get("special_action_coverage_complete") is not True
        or not isinstance(special_ref, str) or not special_ref.strip()
        or not isinstance(special_exclusions, list)
    ):
        raise ContractError("v2 corporate-action review lacks special-action coverage")
    rows: list[dict[str, Any]] = []
    special_names: set[str] = set()
    if review_version >= 2:
        rows.append(special_action_coverage_row(
            start_date=start.isoformat(), end_date=end.isoformat(),
            source_approval_ref=special_ref,
        ))
        for exclusion in special_exclusions:
            if not isinstance(exclusion, dict) or set(exclusion) != {
                "instrument", "ex_date", "source_announcement_date", "reason",
                "source_document_path", "source_document_sha256",
            }:
                raise ContractError("special-action exclusion has an invalid review shape")
            instrument = exclusion["instrument"]
            relative_name = exclusion["source_document_path"]
            digest = exclusion["source_document_sha256"]
            if (not isinstance(instrument, str) or not instrument
                    or not isinstance(relative_name, str)
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise ContractError("special-action exclusion has invalid source identity")
            _verify_review_source(rights_document_path, relative_name, digest,
                                  label="special-action")
            special_names.add(instrument)
            rows.append(special_action_exclusion_row(
                instrument=instrument, ex_date=exclusion["ex_date"],
                source_announcement_date=exclusion["source_announcement_date"],
                source_record_id=digest, source_approval_ref=special_ref,
                reason=exclusion["reason"], start_date=start.isoformat(),
                end_date=end.isoformat(),
            ))
    resolutions: dict[tuple[str, str], dict[str, Any]] = {}
    if review_version >= 3:
        rows.append(dividend_resolution_coverage_row(
            start_date=start.isoformat(), end_date=end.isoformat(),
            source_approval_ref=dividend_approval_ref,
            review_digest=hashlib.sha256(review_bytes).hexdigest(),
        ))
        for resolution in document["same_day_resolutions"]:
            key = (resolution["instrument"], resolution["ex_date"])
            if key in resolutions or not start.isoformat() <= key[1] <= end.isoformat():
                raise ContractError("same-day dividend resolution is duplicate or outside the window")
            ids = resolution["source_record_ids"]
            if ids != sorted(ids):
                raise ContractError("same-day dividend source ids must be sorted")
            kind = resolution["resolution_kind"]
            selected = resolution["selected_record_id"]
            if (kind == "sum_distinct" and selected is not None
                    or kind == "deduplicate" and selected not in ids):
                raise ContractError("same-day dividend resolution selection is invalid")
            _verify_review_source(
                rights_document_path, resolution["source_document_path"],
                resolution["source_document_sha256"], label="same-day dividend",
            )
            resolutions[key] = resolution
    pure_share_decisions: dict[tuple[str, str], dict[str, Any]] = {}
    if review_version >= 4:
        rows.append(pure_share_cash_coverage_row(
            start_date=start.isoformat(), end_date=end.isoformat(),
            source_approval_ref=dividend_approval_ref,
            review_digest=hashlib.sha256(review_bytes).hexdigest(),
        ))
        for decision in document["pure_share_zero_cash_resolutions"]:
            key = (decision["instrument"], decision["ex_date"])
            notice_date = decision["issuer_notice_date"]
            if (key in pure_share_decisions
                    or not start.isoformat() <= key[1] <= end.isoformat()
                    or notice_date > key[1]):
                raise ContractError("pure-share zero-cash decision is duplicate, late or outside the window")
            _verify_review_source(
                rights_document_path, decision["source_document_path"],
                decision["source_document_sha256"], label="pure-share zero-cash",
            )
            pure_share_decisions[key] = decision
    cross_announcement_decisions: dict[tuple[str, str], dict[str, Any]] = {}
    if review_version == 5:
        for decision in document["cross_announcement_resolutions"]:
            key = (decision["instrument"], decision["ex_date"])
            if (key in cross_announcement_decisions
                    or not start.isoformat() <= key[1] <= end.isoformat()):
                raise ContractError("cross-announcement dividend decision is duplicate or outside the window")
            ids = decision["source_record_ids"]
            included = decision["included_record_ids"]
            if (ids != sorted(ids) or included != sorted(included)
                    or not set(included).issubset(ids)
                    or key in resolutions or key in pure_share_decisions
                    or decision["issuer_notice_date"] > key[1]):
                raise ContractError("cross-announcement dividend decision has invalid source selection")
            _verify_review_source(
                rights_document_path, decision["source_document_path"],
                decision["source_document_sha256"], label="cross-announcement dividend",
            )
            cross_announcement_decisions[key] = decision
    store = DividendEventStore(dividend_root)
    candidates: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for announcement in store.list_partitions():
        events = store.read_events(announcement)
        implemented = events.loc[events["div_proc"].astype(str) == "实施"]
        for source in implemented.to_dict(orient="records"):
            ex_date = source.get("ex_date")
            if ex_date is None or pd.isna(ex_date) or ex_date == "":
                raise ContractError("implemented dividend lacks ex_date; complete coverage cannot be attested")
            if not start.isoformat() <= str(ex_date) <= end.isoformat():
                continue
            if announcement.isoformat() > str(ex_date):
                raise ContractError("implemented dividend was announced after its ex-date")
            implementation_date = source.get("imp_ann_date")
            if not implementation_date or str(implementation_date) > str(ex_date):
                raise ContractError("implemented dividend lacks an implementation announcement visible by ex-date")
            if review_version == 5 and not _is_domestic_individual_a_share(
                    str(source["instrument"])):
                continue
            if source_exdates is not None:
                source_exdates.add((str(source["instrument"]), str(ex_date)))
            if str(source["instrument"]) in special_names:
                # The entire instrument is excluded for the reviewed window;
                # source distributions cannot be booked as ordinary entitlements.
                continue
            if source.get("record_date") and str(source["record_date"]) < start.isoformat():
                # The backtest starts in cash, so a record date before the run
                # cannot create an entitlement for its holdings.
                continue
            key = (str(source["instrument"]), str(ex_date))
            candidates.setdefault(key, []).append({**source, "_announcement": announcement.isoformat()})

    used_resolutions: set[tuple[str, str]] = set()
    used_pure_share_decisions: set[tuple[str, str]] = set()
    used_cross_announcement_decisions: set[tuple[str, str]] = set()
    for (instrument, ex_date), revisions in sorted(candidates.items()):
        latest_date = max(row["_announcement"] for row in revisions)
        latest = [row for row in revisions if row["_announcement"] == latest_date]
        # Announcement partitions can repeat one plan, but a different fiscal
        # period is a different distribution even when it settles on the same
        # ex-date. Keeping only the latest partition would silently lose the
        # earlier cash leg (600188.XSHG did this in both 2022 and 2023).
        # Review v1-v4 can bind only the latest-partition records, so none of
        # those versions can safely resolve this cross-partition case.
        latest_periods = {str(row.get("end_date")) for row in latest}
        cross_key = (instrument, ex_date)
        distinct_cross_plan = any(
            str(row.get("end_date")) not in latest_periods for row in revisions
        )
        cross_decision = cross_announcement_decisions.get(cross_key)
        if distinct_cross_plan:
            if cross_decision is None:
                raise ContractError(
                    f"distinct implemented dividend plans share {instrument} on {ex_date}; "
                    "cross-announcement review is required"
                )
            rows.append(_reviewed_cross_announcement_event(
                instrument, ex_date, revisions, cross_decision, review_bytes,
                dividend_approval_ref,
            ))
            used_cross_announcement_decisions.add(cross_key)
            continue
        if cross_decision is not None:
            raise ContractError("cross-announcement dividend review has no distinct earlier plan")
        economics = set()
        for row in latest:
            # The v4 entitlement needs the explicitly reported total shares.
            # Tushare leaves the bonus/capitalization breakdown blank for many
            # cash-only distributions; those blanks do not make a reported
            # zero total ambiguous. For positive shares, present components
            # must fully explain the total so an unknown bonus part cannot
            # bypass the investor-tax gate below.
            required = ("record_date", "stk_div")
            if any(row.get(field) in (None, "") for field in required):
                raise ContractError(
                    f"implemented dividend lacks a required date or amount for {instrument} on {ex_date}"
                )
            reported_stock = float(row["stk_div"])
            missing_cash = row.get("cash_div") in (None, "") or pd.isna(row.get("cash_div"))
            missing_pre_tax = (row.get("cash_div_tax") in (None, "")
                               or pd.isna(row.get("cash_div_tax")))
            decision = pure_share_decisions.get((instrument, ex_date))
            if missing_cash or missing_pre_tax:
                if (not missing_cash or not missing_pre_tax or decision is None
                        or not math.isfinite(reported_stock) or reported_stock <= 0
                        or len(latest) != 1
                        or decision["source_record_id"] != row["record_id"]
                        or decision["issuer_notice_date"] != row["imp_ann_date"]
                        or Decimal(str(decision["expected_stock_div_per_share"]))
                        != Decimal(str(row["stk_div"]))):
                    raise ContractError(
                        f"implemented dividend lacks reviewed zero-cash evidence for {instrument} on {ex_date}"
                    )
                cash = 0.0
                used_pure_share_decisions.add((instrument, ex_date))
            else:
                cash = float(row["cash_div"])
            components = [float(row[name]) for name in ("stk_bo_rate", "stk_co_rate")
                          if row.get(name) not in (None, "") and pd.notna(row[name])]
            if (not all(math.isfinite(value) and value >= 0
                        for value in (cash, reported_stock, *components))
                    or abs(reported_stock - sum(components)) > 1e-9):
                raise ContractError(
                    f"implemented dividend distribution amounts are incomplete or inconsistent "
                    f"for {instrument} on {ex_date}"
                )
            bonus_rate = row.get("stk_bo_rate")
            if pd.notna(bonus_rate) and float(bonus_rate) > 0 and not allow_bonus_tax_account:
                # A source cash amount, including zero, does not settle the
                # investor-dependent tax liability on bonus shares.
                raise ContractError(
                    f"bonus-share tax requires an investor policy for {instrument} on {ex_date}"
                )
            economics.add((row["record_date"], row["pay_date"], row["div_listdate"],
                           cash, reported_stock, row["record_id"], row["_announcement"]))
        resolution_key = (instrument, ex_date)
        resolution = resolutions.get(resolution_key)
        if len(latest) > 1:
            if resolution is None:
                raise ContractError(f"ambiguous latest implemented dividend on {ex_date} for {instrument}")
            actual_ids = sorted(row["record_id"] for row in latest)
            if actual_ids != resolution["source_record_ids"]:
                raise ContractError("same-day dividend resolution source ids differ from latest records")
            def normalized_date(value: Any) -> str | None:
                return None if value is None or pd.isna(value) else str(value)

            if len({tuple(normalized_date(row.get(name)) for name in
                          ("record_date", "pay_date", "div_listdate", "imp_ann_date"))
                    for row in latest}) != 1:
                raise ContractError("same-day dividend records have different settlement dates")
            kind = resolution["resolution_kind"]
            if kind == "deduplicate":
                if len({(float(row["cash_div"]), float(row["stk_div"])) for row in latest}) != 1:
                    raise ContractError("same-day dividend deduplication would discard distinct amounts")
                row = next(row for row in latest
                           if row["record_id"] == resolution["selected_record_id"])
                cash_total = Decimal(str(row["cash_div"]))
                stock_total = Decimal(str(row["stk_div"]))
            else:
                row = latest[0]
                cash_total = sum((Decimal(str(item["cash_div"])) for item in latest), Decimal(0))
                stock_total = sum((Decimal(str(item["stk_div"])) for item in latest), Decimal(0))
            expected_cash = Decimal(str(resolution["expected_cash_div_after_tax_per_share"]))
            expected_stock = Decimal(str(resolution["expected_stock_div_per_share"]))
            if (not expected_cash.is_finite() or not expected_stock.is_finite()
                    or expected_cash != cash_total or expected_stock != stock_total):
                raise ContractError("same-day dividend resolution total differs from source records")
            source_id = sha256_json({
                "resolution_version": 1, "instrument": instrument, "ex_date": ex_date,
                "source_record_ids": actual_ids, "resolution_kind": kind,
                "selected_record_id": resolution["selected_record_id"],
                "cash_div_after_tax": float(cash_total),
                "stock_div_per_share": float(stock_total),
                "source_document_sha256": resolution["source_document_sha256"],
                "review_digest": hashlib.sha256(review_bytes).hexdigest(),
            })
            reason = f"reviewed_same_day_{kind}"
            used_resolutions.add(resolution_key)
        else:
            if len(economics) != 1 or resolution is not None:
                raise ContractError(f"ambiguous or stale dividend resolution on {ex_date} for {instrument}")
            row = latest[0]
            cash_total = Decimal(0) if resolution_key in used_pure_share_decisions else Decimal(str(row["cash_div"]))
            stock_total = Decimal(str(row["stk_div"]))
            if resolution_key in used_pure_share_decisions:
                decision = pure_share_decisions[resolution_key]
                source_id = sha256_json({
                    "pure_share_zero_cash_resolution_version": 1,
                    "instrument": instrument, "ex_date": ex_date,
                    "source_record_id": row["record_id"],
                    "expected_cash_div_after_tax_per_share": 0,
                    "expected_stock_div_per_share": float(stock_total),
                    "issuer_notice_date": decision["issuer_notice_date"],
                    "source_document_sha256": decision["source_document_sha256"],
                    "review_digest": hashlib.sha256(review_bytes).hexdigest(),
                })
                reason = "reviewed_pure_share_zero_cash"
            else:
                source_id = row["record_id"]
                reason = "implemented_dividend"
        if not row.get("record_date"):
            raise ContractError("implemented dividend lacks record date")
        if cash_total > 0 and not row.get("pay_date"):
            raise ContractError("cash dividend lacks payment date")
        if stock_total > 0 and not row.get("div_listdate"):
            raise ContractError("stock dividend lacks listing date")
        rows.append({
            "event_type": "dividend", "event_id": source_id,
            "instrument": instrument, "record_date": row["record_date"],
            "ex_date": ex_date, "pay_date": row["pay_date"],
            "div_listdate": row["div_listdate"],
            "cash_div_after_tax": float(cash_total),
            "stock_div_per_share": float(stock_total),
            "source_announcement_date": row["_announcement"],
            "implementation_announcement_date": row["imp_ann_date"],
            "source_record_id": source_id, "source_approval_ref": dividend_approval_ref,
            "reason": reason, "window_start": None,
            "window_end": None, "coverage_complete": None,
        })
    if set(resolutions) != used_resolutions:
        raise ContractError("same-day dividend review contains unused resolutions")
    if set(pure_share_decisions) != used_pure_share_decisions:
        raise ContractError("pure-share zero-cash review contains unused decisions")
    if set(cross_announcement_decisions) != used_cross_announcement_decisions:
        raise ContractError("cross-announcement dividend review contains unused decisions")

    coverage = rights_issue_coverage_row(
        start_date=start.isoformat(), end_date=end.isoformat(),
        source_approval_ref=approval_ref,
    )
    rows.extend([
        coverage,
        dividend_coverage_row(
            start_date=start.isoformat(), end_date=end.isoformat(),
            source_approval_ref=dividend_approval_ref,
        ),
    ])
    seen: set[str] = set()
    for exclusion in exclusions:
        if (not isinstance(exclusion, dict)
                or set(exclusion) != {"instrument", "reason"}
                or not isinstance(exclusion["instrument"], str)
                or not exclusion["instrument"]
                or not isinstance(exclusion["reason"], str)
                or not exclusion["reason"].strip()
                or exclusion["instrument"] in seen):
            raise ContractError("rights-issue exclusion rows must have unique instruments and reasons")
        seen.add(exclusion["instrument"])
        identity = sha256_json({
            "event_type": "rights_issue_exclusion", "instrument": exclusion["instrument"],
            "source_approval_ref": approval_ref, "reason": exclusion["reason"],
            "window_start": start.isoformat(), "window_end": end.isoformat(),
        })
        rows.append({
            **coverage, "event_type": "rights_issue_exclusion", "event_id": identity,
            "instrument": exclusion["instrument"], "source_record_id": None,
            "reason": exclusion["reason"],
        })
    frame = pd.DataFrame(rows, columns=ACTION_EVENT_COLUMNS)
    normalize_action_events(
        frame, start_date=start.isoformat(), end_date=end.isoformat(),
        trading_dates=[session.isoformat() for session in sessions],
    )
    return frame


def _validate_adjustment_event_coverage(
    data_root: Path, sessions: list[dt.date], action_events: pd.DataFrame,
    *, source_exdates: set[tuple[str, str]] | None = None,
    scope_instruments: set[str] | None = None,
    precision_changes: set[tuple[str, str, str]] | None = None,
) -> None:
    """Reject an observable adjustment with no reviewed event in its bar gap.

    A dividend coverage attestation cannot detect a dividend absent from the
    disclosure store. A change in canonical ``adj_factor`` is an independent
    signal that some adjustment occurred. For suspended names the change may
    first appear on a later bar, so accept an event between consecutive bars.
    """
    event_dates: dict[str, list[str]] = {}
    excluded_names: set[str] = set()
    for event in action_events.to_dict(orient="records"):
        if event["event_type"] == "dividend":
            event_dates.setdefault(str(event["instrument"]), []).append(str(event["ex_date"]))
        elif event["event_type"] in {"rights_issue_exclusion", "special_action_exclusion"}:
            excluded_names.add(str(event["instrument"]))
    for instrument, ex_date in source_exdates or ():
        event_dates.setdefault(instrument, []).append(ex_date)

    previous: dict[str, tuple[str, float]] = {}
    for session in sessions:
        frame = _canonical_frame(data_root, session)
        if "adj_factor" not in frame:
            raise ContractError(f"canonical bars partition {session} lacks adj_factor for v4 coverage check")
        if frame["instrument"].duplicated().any():
            raise ContractError(f"canonical bars partition {session} has duplicate instruments")
        for instrument, value in frame[["instrument", "adj_factor"]].itertuples(index=False, name=None):
            if not isinstance(instrument, str) or not instrument:
                raise ContractError(f"canonical bars partition {session} has an invalid instrument")
            if scope_instruments is not None and instrument not in scope_instruments:
                continue
            try:
                factor = float(value)
            except (TypeError, ValueError) as exc:
                raise ContractError(f"invalid adjustment factor for {instrument} on {session}") from exc
            if not math.isfinite(factor) or factor <= 0:
                raise ContractError(f"invalid adjustment factor for {instrument} on {session}")
            prior = previous.get(instrument)
            if prior is not None:
                prior_date, prior_factor = prior
                if abs(factor - prior_factor) > max(1e-10, abs(prior_factor) * 1e-8):
                    precision_covered = (
                        abs(factor - prior_factor) <= 0.0010000001
                        and (instrument, prior_date, session.isoformat())
                        in (precision_changes or set())
                    )
                    covered = precision_covered or instrument in excluded_names or any(
                        prior_date < date <= session.isoformat()
                        for date in event_dates.get(instrument, ())
                    )
                    if not covered:
                        raise ContractError(
                            f"unexplained adjustment-factor change for {instrument} "
                            f"between {prior_date} and {session.isoformat()}"
                        )
            previous[instrument] = (session.isoformat(), factor)


def _load_factor_precision_review(
    path: Path,
) -> tuple[dict[str, Any], set[tuple[str, str, str]]]:
    try:
        raw = path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("factor precision review is unavailable or malformed") from exc
    if (not isinstance(document, dict)
            or document.get("kind") != "annual_factor_precision_review"
            or document.get("status") != "reviewed_for_factor_change_scope_only"
            or document.get("complete_candidate_set_recomputed") is not True
            or document.get("economic_event_approval") is not False
            or document.get("report_digest_sha256")
            != sha256_json({key: value for key, value in document.items()
                            if key != "report_digest_sha256"})
            or not isinstance(document.get("precision_change_allowlist"), list)):
        raise ContractError("factor precision review lineage is invalid")
    changes = set()
    for row in document["precision_change_allowlist"]:
        if not isinstance(row, dict):
            raise ContractError("factor precision review row is malformed")
        instrument = row.get("instrument")
        prior = row.get("previous_bar_date")
        current = row.get("current_bar_date")
        try:
            prior_date = dt.date.fromisoformat(prior)
            current_date = dt.date.fromisoformat(current)
        except (TypeError, ValueError) as exc:
            raise ContractError("factor precision review date is invalid") from exc
        key = (instrument, prior, current)
        if (not isinstance(instrument, str) or not instrument
                or prior_date.isoformat() != prior
                or current_date.isoformat() != current
                or prior_date >= current_date or key in changes):
            raise ContractError("factor precision review key is invalid or duplicated")
        changes.add(key)
    if len(changes) != document.get("candidate_count"):
        raise ContractError("factor precision review candidate count differs")
    summary = {
        "path": str(path),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "report_digest_sha256": document["report_digest_sha256"],
        "candidate_count": len(changes),
    }
    return summary, changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True,
                        help="store root holding canonical/bars_daily/v2")
    parser.add_argument("--dividend-root", type=Path, required=True,
                        help="published DividendEventStore root")
    parser.add_argument("--contract-version", type=int, choices=(2, 3, 4, 5), default=3)
    parser.add_argument("--rights-issue-exclusions-json", type=Path,
                        help="v4/v5 reviewed complete-window rights issue exclusion attestation")
    parser.add_argument("--corporate-action-review-json", type=Path,
                        help="v4/v5 versioned review including special-action exclusions")
    parser.add_argument("--start", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--end", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--adjustment-scope-universe-root", type=Path,
                        help="optional reviewed universe used to scope factor-change checks")
    parser.add_argument("--adjustment-scope-universe-id",
                        help="universe identifier paired with the adjustment scope root")
    parser.add_argument("--adjustment-scope-universe-generation-id",
                        help="immutable universe generation paired with the adjustment scope root")
    parser.add_argument("--factor-precision-review-json", type=Path,
                        help="reviewed allowlist of sub-tick factor edits with unchanged raw prices")
    parser.add_argument("--out", type=Path, default=None,
                        help="optional JSON run report path")
    args = parser.parse_args(argv)
    scope_values = (
        args.adjustment_scope_universe_root,
        args.adjustment_scope_universe_id,
        args.adjustment_scope_universe_generation_id,
    )
    if any(value is not None for value in scope_values) and any(
            value is None for value in scope_values):
        parser.error("adjustment scope universe root, id and generation are all required together")

    sessions = _canonical_sessions(args.data_root, args.start, args.end)
    adjustment_scope = None
    adjustment_scope_binding = None
    if args.adjustment_scope_universe_root is not None:
        universe_store = UniverseSnapshotStore(args.adjustment_scope_universe_root)
        members = universe_store.read_members(
            args.adjustment_scope_universe_generation_id,
            universe_id=args.adjustment_scope_universe_id,
            requested_valid_from=args.start,
            requested_valid_to=args.end,
        )
        adjustment_scope = set(members["instrument"].astype(str))
        universe_manifest = universe_store.read_manifest(
            args.adjustment_scope_universe_generation_id,
            universe_id=args.adjustment_scope_universe_id,
        )
        adjustment_scope_binding = {
            "universe_id": args.adjustment_scope_universe_id,
            "generation_id": args.adjustment_scope_universe_generation_id,
            "members_checksum_sha256": universe_manifest["members_artifact"]["checksum_sha256"],
            "instrument_count": len(adjustment_scope),
        }
    factor_precision_binding = None
    factor_precision_changes = None
    if args.factor_precision_review_json is not None:
        factor_precision_binding, factor_precision_changes = _load_factor_precision_review(
            args.factor_precision_review_json
        )
    store = BacktestMarketDatasetStore(args.data_root)
    review_paths = [path for path in (args.rights_issue_exclusions_json,
                                     args.corporate_action_review_json) if path is not None]
    if args.contract_version in {4, 5} and len(review_paths) != 1:
        parser.error("v4/v5 requires exactly one corporate-action review JSON")
    if args.contract_version not in {4, 5} and review_paths:
        parser.error("corporate-action review JSON is only valid for v4/v5")
    source_exdates: set[tuple[str, str]] = set()
    corporate_actions = (
        _corporate_action_events_frame(args.dividend_root, args.start, args.end, sessions,
                                       review_paths[0],
                                       source_exdates=source_exdates,
                                       allow_bonus_tax_account=args.contract_version == 5)
        if args.contract_version in {4, 5}
        else _corporate_action_frame(args.dividend_root, args.start, args.end)
    )
    corporate_actions = _scope_corporate_actions(corporate_actions, adjustment_scope)
    if args.contract_version in {4, 5}:
        _validate_adjustment_event_coverage(
            args.data_root, sessions, corporate_actions, source_exdates=source_exdates,
            scope_instruments=adjustment_scope,
            precision_changes=factor_precision_changes,
        )
    corporate_action_type = "corporate_action_events" if args.contract_version in {4, 5} else "corporate_action"
    frames = {
        "calendar": _calendar_frame(sessions),
        "suspension": _suspension_frame(args.data_root, sessions),
        corporate_action_type: corporate_actions,
    }
    sources = {
        "calendar": {
            "primary": "canonical_bars_daily_v2_session_directories",
            "note": "the calendar is the price panel's own sessions, so price/calendar equality holds by construction",
        },
        "suspension": {
            "primary": "canonical_bars_daily_v2_status",
            "reconciliation": "tushare_suspend_d",
            "note": "bars status is the primary source; suspend_d reconciles, it is not a second truth",
        },
        corporate_action_type: {
            "primary": "DividendEventStore:implemented_ex_date",
            "note": (
                "the same disclosure store the adjustment chain derives factors from; "
                "event rows are scoped to the reviewed adjustment universe when supplied"
            ),
        },
    }
    manifests: dict[str, dict[str, Any]] = {}
    for dataset_type, frame in frames.items():
        manifests[dataset_type] = store.publish(
            frame,
            dataset_type=dataset_type,
            window_start=args.start,
            window_end=args.end,
            sources=sources[dataset_type],
            producer=PRODUCER,
            dataset_version=(
                "7.0.0" if dataset_type == "corporate_action_events"
                and frame["reason"].astype(str).str.startswith("reviewed_cross_announcement_").any()
                else "6.0.0" if dataset_type == "corporate_action_events" and args.contract_version == 5
                else ("5.0.0" if dataset_type == "corporate_action_events"
                and "pure_share_cash_coverage" in set(frame["event_type"])
                else ("4.0.0" if dataset_type == "corporate_action_events"
                and "dividend_resolution_coverage" in set(frame["event_type"])
                else ("3.0.0" if dataset_type == "corporate_action_events"
                      and "special_action_coverage" in set(frame["event_type"])
                      else "2.0.0")))
            ),
        )
    report = {
        "producer": PRODUCER,
        "window_start": args.start.isoformat(),
        "window_end": args.end.isoformat(),
        "sessions": [session.isoformat() for session in sessions],
        "bindings": {
            "calendar_binding": {
                "generation_id": manifests["calendar"]["generation_id"],
                "checksum_sha256": manifests["calendar"]["data_checksum_sha256"],
            },
            "suspension_binding": {
                "dataset_generation_id": manifests["suspension"]["generation_id"],
                "data_checksum_sha256": manifests["suspension"]["data_checksum_sha256"],
            },
            "corporate_action_binding": {
                "dataset_generation_id": manifests[corporate_action_type]["generation_id"],
                "data_checksum_sha256": manifests[corporate_action_type]["data_checksum_sha256"],
                **({"dataset_type": corporate_action_type} if args.contract_version == 4 else {}),
            },
        },
        "row_counts": {key: int(value["row_count"]) for key, value in manifests.items()},
    }
    if adjustment_scope_binding is not None:
        report["adjustment_scope_universe_binding"] = adjustment_scope_binding
    if factor_precision_binding is not None:
        report["factor_precision_review_binding"] = factor_precision_binding
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
