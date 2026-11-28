"""Governed market-data reader for the paper-execution stage.

Paper execution binds four published ``MarketDatasetPublisher`` families
(``bars_daily_v2``, ``trading_calendar_snapshot_v1``, ``suspension_snapshot_v1``,
``dividend_event_v1``).  This reader is the single read boundary the paper stage
uses: every frame is byte-verified against its partition manifest, and a missing
or tampered partition fails closed instead of silently degrading to an empty
session.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from ..errors import ContractError

_BARS_COLUMNS = {"open", "high", "low", "close", "volume", "status", "limit_up", "limit_down"}


class PublishedPaperMarketData:
    """Read per-session paper-execution inputs from a governed publisher store."""

    def __init__(
        self,
        publisher: Any,
        *,
        window_start: date,
        window_end: date,
    ) -> None:
        if window_end < window_start:
            raise ContractError("paper market window end precedes its start")
        self.publisher = publisher
        self.window_start = window_start
        self.window_end = window_end

    def _calendar_partitions(self) -> list[dict[str, Any]]:
        """Governed calendar partitions selected for the window, coverage-checked.

        Selection follows the set-binding convention exactly — a partition is
        in the governed set when its partition date falls inside the window —
        so the sessions served here are always drawn from the same partitions
        a ``build_set_binding`` digest pins.  The selected partitions must then
        account for the whole window: their content windows, sorted by start,
        must chain with at most one-day adjacency from ``window_start`` through
        ``window_end``.  Anything less fails closed, because a partial session
        list is indistinguishable from a complete one to callers.
        """
        selected: list[dict[str, Any]] = []
        for partition_date in self.publisher.list_partition_dates("trading_calendar_snapshot_v1"):
            if not (self.window_start <= partition_date <= self.window_end):
                continue
            manifest, _calendar = self.publisher.read_partition_frame(
                "trading_calendar_snapshot_v1", partition_date,
                required_columns={"session_date"},
            )
            selected.append({
                "partition_date": partition_date,
                "window_start": date.fromisoformat(manifest["window_start"]),
                "window_end": date.fromisoformat(manifest["window_end"]),
                "session_dates": [
                    day
                    for day in (date.fromisoformat(value) for value in manifest.get("session_dates", []))
                    if self.window_start <= day <= self.window_end
                ],
            })
        if not selected:
            raise ContractError("no governed trading calendar snapshot covers the paper window")
        selected.sort(key=lambda item: (item["window_start"], item["partition_date"]))
        covered_through: date | None = None
        for item in selected:
            if covered_through is None:
                if item["window_start"] > self.window_start:
                    break
            elif item["window_start"] > covered_through + timedelta(days=1):
                break
            if covered_through is None or item["window_end"] > covered_through:
                covered_through = item["window_end"]
        if covered_through is None or covered_through < self.window_end:
            raise ContractError(
                "governed trading calendar snapshots do not cover the paper window "
                f"[{self.window_start.isoformat()}, {self.window_end.isoformat()}]"
            )
        return selected

    def sessions(self) -> list[date]:
        """Ordered governed sessions covering the window, fail-closed on any gap."""
        sessions: set[date] = set()
        for item in self._calendar_partitions():
            sessions.update(item["session_dates"])
        if not sessions:
            raise ContractError("no governed trading calendar session falls in the paper window")
        return sorted(sessions)

    def _partition_binding(self, family: str, session: date) -> dict[str, str]:
        manifest = self.publisher.read_manifest(family, session)
        return {
            "family": family,
            "generation_id": manifest["generation_id"],
            "manifest_digest_sha256": manifest["manifest_digest_sha256"],
        }

    def _frame(self, family: str, session: date) -> pd.DataFrame:
        _manifest, frame = self.publisher.read_partition_frame(family, session)
        return frame

    def bars(self, session: date) -> pd.DataFrame:
        frame = self._frame("bars_daily_v2", session)
        missing = _BARS_COLUMNS - set(frame.columns)
        if missing:
            raise ContractError(f"governed bars partition {session} lacks columns: {sorted(missing)}")
        return frame

    def bars_binding(self, session: date) -> dict[str, Any]:
        manifest = self.publisher.read_manifest("bars_daily_v2", session)
        return {
            "dataset_family": "bars_daily_v2",
            "schema_version": "v2",
            "generation_id": manifest["generation_id"],
            "manifest_digest_sha256": manifest["manifest_digest_sha256"],
            "visibility_timestamp": f"{session.isoformat()}T00:00:00+00:00",
            "price_basis": "decision_close_estimate",
            "required_columns": [
                "open", "high", "low", "close", "volume", "status", "limit_up", "limit_down",
            ],
        }

    def calendar_binding(self, session: date) -> dict[str, str]:
        """Pin the earliest selected calendar partition whose content window holds the session."""
        for item in self._calendar_partitions():
            if item["window_start"] <= session <= item["window_end"]:
                return self._partition_binding("trading_calendar_snapshot_v1", item["partition_date"])
        raise ContractError(f"no governed calendar partition covers session {session}")

    def suspension_binding(self, session: date) -> dict[str, str]:
        return self._partition_binding("suspension_snapshot_v1", session)

    def corporate_action_binding(self, session: date) -> dict[str, str]:
        return self._partition_binding("dividend_event_v1", session)

    def decision_prices(self, session: date) -> dict[str, dict[str, float]]:
        frame = self.bars(session)
        return {
            str(row.instrument): {"close": float(row.close)}
            for row in frame.itertuples(index=False)
        }

    def execution_market(self, session: date) -> dict[str, dict[str, Any]]:
        frame = self.bars(session)
        market: dict[str, dict[str, Any]] = {}
        for row in frame.itertuples(index=False):
            market[str(row.instrument)] = {
                "open": float(row.open),
                "high": float(row.high),
                "low": float(row.low),
                "close": float(row.close),
                "volume": float(row.volume),
                "status": str(row.status),
                "limit_up": float(row.limit_up),
                "limit_down": float(row.limit_down),
            }
        return market

    def suspended(self, session: date) -> set[str]:
        frame = self._frame("suspension_snapshot_v1", session)
        if "instrument" not in frame.columns:
            raise ContractError(f"governed suspension partition {session} lacks instrument")
        return {str(value) for value in frame["instrument"].tolist()}

    def corporate_action_excluded(self, session: date) -> set[str]:
        frame = self._frame("dividend_event_v1", session)
        if list(frame.columns) != ["date", "instrument"]:
            raise ContractError(f"governed corporate-action partition {session} has unexpected columns")
        return {str(value) for value in frame["instrument"].tolist()}

    def bindings(self) -> Mapping[str, Any]:
        """Window-level partition-set bindings for the four template families."""
        return {
            family: self.publisher.build_set_binding(
                family, window_start=self.window_start, window_end=self.window_end
            )
            for family in (
                "bars_daily_v2",
                "trading_calendar_snapshot_v1",
                "suspension_snapshot_v1",
                "dividend_event_v1",
            )
        }


class PublishedPaperV4MarketData(PublishedPaperMarketData):
    """Read a complete v4 event panel while retaining governed paper bars.

    This source is deliberately incompatible with the v1 paper adapter: its
    company-action binding is a whole-window event panel, rather than a daily
    dividend-exclusion snapshot. The future v2 adapter must use
    ``v4_action_binding`` and ``new_action_book`` explicitly.
    """

    def __init__(
        self, publisher: Any, *, window_start: date, window_end: date,
        action_root: Path | str, action_generation_id: str,
        action_checksum_sha256: str, action_calendar_generation_id: str,
        action_calendar_checksum_sha256: str,
        execution_facts_binding: Mapping[str, str],
    ) -> None:
        super().__init__(publisher, window_start=window_start, window_end=window_end)
        from ..backtest.corporate_actions import ACTION_EVENT_COLUMNS, normalize_action_events
        from ..backtest.execution_facts import ExecutionFactsStore, facts_binding
        from ..research_chain.owning_contracts import BacktestMarketDatasetStore

        self.action_root = Path(action_root)
        self.action_generation_id = action_generation_id
        self.action_checksum_sha256 = action_checksum_sha256
        self.action_calendar_generation_id = action_calendar_generation_id
        self.action_calendar_checksum_sha256 = action_calendar_checksum_sha256
        self.execution_facts_binding = dict(execution_facts_binding)
        sessions = [value.isoformat() for value in self.sessions()]
        if sessions[0] != window_start.isoformat() or sessions[-1] != window_end.isoformat():
            raise ContractError('v4 paper event panel window must begin and end on governed sessions')
        store = BacktestMarketDatasetStore(self.action_root)
        calendar_manifest = store.read_manifest_by(
            action_calendar_generation_id, dataset_type='calendar',
        )
        if (calendar_manifest['window_start'], calendar_manifest['window_end']) != (sessions[0], sessions[-1]):
            raise ContractError('v4 paper action calendar window differs from paper calendar')
        calendar = store.read_frame(
            action_calendar_generation_id, action_calendar_checksum_sha256,
            dataset_type='calendar', required_columns={'date'},
        )
        if calendar['date'].astype(str).tolist() != sessions:
            raise ContractError('v4 paper action calendar differs from paper calendar')
        manifest = store.read_manifest_by(action_generation_id, dataset_type='corporate_action_events')
        if (manifest['window_start'], manifest['window_end']) != (sessions[0], sessions[-1]):
            raise ContractError('v4 paper event panel window differs from governed calendar')
        frame = store.read_frame(
            action_generation_id, action_checksum_sha256,
            dataset_type='corporate_action_events', required_columns=set(ACTION_EVENT_COLUMNS),
        )
        self.action_schedule = normalize_action_events(
            frame, start_date=sessions[0], end_date=sessions[-1], trading_dates=sessions,
        )
        facts_manifest, facts_frame = ExecutionFactsStore(self.action_root).read(
            self.execution_facts_binding.get('generation_id', '')
        )
        if facts_binding(facts_manifest) != self.execution_facts_binding:
            raise ContractError('v4 paper execution facts binding mismatch')
        if (facts_manifest['window_start'] > sessions[0]
                or facts_manifest['window_end'] < sessions[-1]):
            raise ContractError('v4 paper execution facts do not cover the calendar')
        fact_sessions = sorted(facts_frame['date'].unique().tolist())
        if not set(sessions).issubset(fact_sessions):
            raise ContractError('v4 paper execution facts omit governed sessions')
        self.execution_facts = facts_frame.set_index(['date', 'instrument'])
        self.action_sessions = sessions

    def v4_action_binding(self) -> dict[str, str]:
        return {
            'dataset_type': 'corporate_action_events',
            'dataset_generation_id': self.action_generation_id,
            'data_checksum_sha256': self.action_checksum_sha256,
        }

    def v4_action_calendar_binding(self) -> dict[str, str]:
        return {
            'dataset_type': 'calendar',
            'dataset_generation_id': self.action_calendar_generation_id,
            'data_checksum_sha256': self.action_calendar_checksum_sha256,
        }

    def v4_execution_facts_binding(self) -> dict[str, str]:
        return dict(self.execution_facts_binding)

    def execution_fact(self, session: date, instrument: str) -> dict[str, Any]:
        key = (session.isoformat(), instrument)
        if key not in self.execution_facts.index:
            raise ContractError(f'v4 paper execution fact is missing for {key}')
        return self.execution_facts.loc[key].to_dict()

    def execution_facts_for_session(self, session: date) -> dict[str, dict[str, Any]]:
        if session.isoformat() not in self.action_sessions:
            raise ContractError('v4 paper execution-facts query lies outside governed calendar')
        frame = self.execution_facts.loc[session.isoformat()]
        return {
            str(instrument): row.to_dict()
            for instrument, row in frame.iterrows()
        }

    def corporate_action_excluded(self, session: date) -> set[str]:
        if session.isoformat() not in self.action_sessions:
            raise ContractError('v4 paper exclusion query lies outside governed calendar')
        return set(self.action_schedule['excluded_instruments'])

    def corporate_action_binding(self, session: date) -> dict[str, str]:
        raise ContractError('v4 paper event panel requires the v2 paper contract')

    def new_action_book(self, snapshot: Mapping[str, Any] | None = None):
        from .corporate_action_book import PaperCorporateActionBook

        return PaperCorporateActionBook(
            self.action_schedule, self.action_sessions,
            panel_generation_id=self.action_generation_id,
            panel_checksum_sha256=self.action_checksum_sha256, snapshot=snapshot,
        )

    def bindings(self) -> Mapping[str, Any]:
        return {
            **{
                family: self.publisher.build_set_binding(
                    family, window_start=self.window_start, window_end=self.window_end,
                )
                for family in ('bars_daily_v2', 'trading_calendar_snapshot_v1',
                               'suspension_snapshot_v1')
            },
            'corporate_action_events': self.v4_action_binding(),
            'action_calendar': self.v4_action_calendar_binding(),
            'execution_facts': self.v4_execution_facts_binding(),
        }


class PublishedPaperV5MarketData(PublishedPaperV4MarketData):
    """Bind a v6 event panel to its exact issuer-reviewed gross cash terms."""

    def __init__(self, publisher: Any, *, tax_review_path: Path | str,
                 window_start: date, window_end: date, action_root: Path | str,
                 action_generation_id: str, action_checksum_sha256: str,
                 action_calendar_generation_id: str,
                 action_calendar_checksum_sha256: str,
                 execution_facts_binding: Mapping[str, str]) -> None:
        super().__init__(
            publisher, window_start=window_start, window_end=window_end,
            action_root=action_root, action_generation_id=action_generation_id,
            action_checksum_sha256=action_checksum_sha256,
            action_calendar_generation_id=action_calendar_generation_id,
            action_calendar_checksum_sha256=action_calendar_checksum_sha256,
            execution_facts_binding=execution_facts_binding,
        )
        from ..backtest.dividend_tax_review import load_domestic_individual_tax_review
        from ..research_chain.owning_contracts import BacktestMarketDatasetStore

        panel = BacktestMarketDatasetStore(self.action_root).read_manifest_by(
            action_generation_id, dataset_type='corporate_action_events',
        )
        if panel['dataset_version'] not in {'6.0.0', '7.0.0'}:
            raise ContractError('v5 paper tax account requires a v6/v7 event panel')
        review = load_domestic_individual_tax_review(self.action_root, tax_review_path)
        if (review['event_panel_generation_id'] != action_generation_id
                or review['event_panel_checksum_sha256'] != action_checksum_sha256
                or review['window_start'] > window_start.isoformat()
                or review['window_end'] < window_end.isoformat()):
            raise ContractError('v5 paper tax review does not cover the governed window')
        self.tax_review = review
        self.tax_review_binding = {
            key: review[key] for key in (
                'account_class', 'review_version', 'review_sha256',
                'event_panel_generation_id', 'event_panel_checksum_sha256',
            )
        }

    def v5_tax_review_binding(self) -> dict[str, Any]:
        return dict(self.tax_review_binding)

    def new_action_book(self, snapshot: Mapping[str, Any] | None = None):
        from .corporate_action_book import PaperCorporateActionBook

        return PaperCorporateActionBook(
            self.action_schedule, self.action_sessions,
            panel_generation_id=self.action_generation_id,
            panel_checksum_sha256=self.action_checksum_sha256, snapshot=snapshot,
            tax_review=self.tax_review,
        )

    def bindings(self) -> Mapping[str, Any]:
        return {
            **super().bindings(),
            'dividend_tax_review': self.v5_tax_review_binding(),
        }
