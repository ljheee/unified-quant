"""Domestic individual dividend tax accounting for a single simulated account.

This book tracks record-date income on the shares that earned it. It does not
infer gross income from a vendor's after-tax cash field. The caller supplies
reviewed gross cash and the face value of any bonus shares, then deducts the
returned tax from account cash on a later sale. Share changes must be the
account's end-of-day net change, not individual intraday fills. The book is
separate from the v4 result path until a versioned event panel can bind those
inputs and persist this state across backtest and paper sessions.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from ..errors import ContractError


_CENT = Decimal("0.01")


def _day(value: str) -> date:
    if not isinstance(value, str):
        raise ContractError("dividend tax date must be a canonical ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ContractError("dividend tax date must be a canonical ISO date") from exc
    if parsed.isoformat() != value:
        raise ContractError("dividend tax date must be a canonical ISO date")
    return parsed


def _amount(value: Any, label: str) -> Decimal:
    if isinstance(value, (bool, str)) or not isinstance(value, (int, float, Decimal)):
        raise ContractError(f"dividend tax {label} must be numeric")
    try:
        result = Decimal(str(value))
    except ArithmeticError as exc:
        raise ContractError(f"dividend tax {label} must be finite") from exc
    if not result.is_finite() or result < 0:
        raise ContractError(f"dividend tax {label} must be finite and nonnegative")
    return result


def _calendar_anniversary(acquired: date, *, months: int) -> date:
    year = acquired.year + (acquired.month - 1 + months) // 12
    month = (acquired.month - 1 + months) % 12 + 1
    try:
        return date(year, month, min(acquired.day, calendar.monthrange(year, month)[1]))
    except (OverflowError, ValueError) as exc:
        raise ContractError("dividend tax holding-date arithmetic is out of range") from exc


def _rate(acquired: date, sold: date) -> Decimal:
    # 财税〔2012〕85号 uses natural calendar months/years and FIFO. Its FAQ
    # confirms Jan 28–31 -> Feb 28 remains inside one month, inclusive.
    if sold <= _calendar_anniversary(acquired, months=1):
        return Decimal("0.20")
    if sold <= _calendar_anniversary(acquired, months=12):
        return Decimal("0.10")
    return Decimal("0")


@dataclass
class _Lot:
    acquired: date
    shares: int
    # v1 snapshots contain only a combined taxable-income amount per event.
    income_per_share: dict[str, Decimal] = field(default_factory=dict)
    cash_income_per_share: dict[str, Decimal] = field(default_factory=dict)
    bonus_income_per_share: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class _Entitlement:
    instrument: str
    record_date: date
    ex_date: date
    bonus_shares: int
    capitalization_shares: int = 0
    active: bool = False
    delivered: bool = False


class DomesticIndividualDividendTaxBook:
    """Calculate sale-time tax without changing legacy v4 account semantics.

    Apply each instrument's end-of-day net share change once for that day;
    intraday offsetting buys and sells do not create a tax sale. Register an
    entitlement after record-date settlement, activate it on ex-date, and
    deliver its issued-share lot on listing. A sale with an unactivated claim refuses
    so a gap between record and ex dates cannot charge tax too early.
    """

    def __init__(self) -> None:
        self._lots: dict[str, list[_Lot]] = {}
        self._events: dict[str, _Entitlement] = {}
        self._last_day: date | None = None
        self._settled: set[tuple[date, str]] = set()

    def _advance(self, day: str) -> date:
        parsed = _day(day)
        if self._last_day is not None and parsed < self._last_day:
            raise ContractError("dividend tax operations must be chronological")
        return parsed

    def _finish(self, day: date) -> None:
        if self._last_day != day:
            self._settled.clear()
        self._last_day = day

    def shares(self, instrument: str) -> int:
        return sum(lot.shares for lot in self._lots.get(instrument, []))

    def is_stock_listed(self, event_id: str) -> bool:
        """Report whether the issued-share lot entered inventory on its listing session."""
        event = self._events.get(event_id)
        if event is None:
            raise ContractError("dividend tax stock event is unknown")
        return event.delivered

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe account state for a later governed result version."""
        return {
            "state_version": 3,
            "last_day": self._last_day.isoformat() if self._last_day else None,
            "settled": [
                {"day": day.isoformat(), "instrument": instrument}
                for day, instrument in sorted(self._settled)
            ],
            "lots": [
                {"instrument": instrument, "acquired_on": lot.acquired.isoformat(),
                 "shares": lot.shares,
                 "income_per_share": {key: str(value) for key, value in
                                      sorted(lot.income_per_share.items())},
                 "cash_income_per_share": {key: str(value) for key, value in
                                           sorted(lot.cash_income_per_share.items())},
                 "bonus_income_per_share": {key: str(value) for key, value in
                                            sorted(lot.bonus_income_per_share.items())}}
                for instrument, lots in sorted(self._lots.items()) for lot in lots
            ],
            "events": [
                {"event_id": event_id, "instrument": event.instrument,
                 "record_date": event.record_date.isoformat(),
                 "ex_date": event.ex_date.isoformat(), "bonus_shares": event.bonus_shares,
                 "capitalization_shares": event.capitalization_shares,
                 "active": event.active, "delivered": event.delivered}
                for event_id, event in sorted(self._events.items())
            ],
        }

    @classmethod
    def from_snapshot(cls, snapshot: Any) -> DomesticIndividualDividendTaxBook:
        """Restore a complete v1/v2/v3 state; retain v1's combined rounding."""
        if (not isinstance(snapshot, dict)
                or set(snapshot) != {"state_version", "last_day", "settled", "lots", "events"}
                or type(snapshot["state_version"]) is not int
                or snapshot["state_version"] not in {1, 2, 3}
                or not all(isinstance(snapshot[key], list)
                           for key in ("settled", "lots", "events"))):
            raise ContractError("invalid dividend tax snapshot version")
        state_version = snapshot["state_version"]
        last_day = snapshot["last_day"]
        if last_day is not None:
            last_day = _day(last_day)
        book = cls()
        book._last_day = last_day
        for row in snapshot["events"]:
            expected_event_keys = {"event_id", "instrument", "record_date", "ex_date",
                                   "bonus_shares", "active", "delivered"}
            if state_version == 3:
                expected_event_keys.add("capitalization_shares")
            if (not isinstance(row, dict)
                    or set(row) != expected_event_keys):
                raise ContractError("invalid dividend tax event snapshot")
            event_id, instrument = row["event_id"], row["instrument"]
            capitalization_shares = row.get("capitalization_shares", 0)
            if (not isinstance(event_id, str) or len(event_id) != 64
                    or any(char not in "0123456789abcdef" for char in event_id)
                    or event_id in book._events or not isinstance(instrument, str)
                    or not instrument or type(row["bonus_shares"]) is not int
                    or row["bonus_shares"] < 0 or type(capitalization_shares) is not int
                    or capitalization_shares < 0 or type(row["active"]) is not bool
                    or type(row["delivered"]) is not bool
                    or (row["delivered"] and (not row["active"]
                                              or row["bonus_shares"] + capitalization_shares == 0))):
                raise ContractError("invalid dividend tax event snapshot")
            recorded, ex_date = _day(row["record_date"]), _day(row["ex_date"])
            if (last_day is None or recorded > last_day or ex_date <= recorded
                    or (row["active"] and ex_date > last_day)
                    or (not row["active"] and ex_date <= last_day)):
                raise ContractError("dividend tax event dates/status are invalid")
            book._events[event_id] = _Entitlement(
                instrument, recorded, ex_date, row["bonus_shares"],
                capitalization_shares, row["active"], row["delivered"],
            )
        for row in snapshot["lots"]:
            expected_lot_keys = {"instrument", "acquired_on", "shares", "income_per_share"}
            if state_version in {2, 3}:
                expected_lot_keys |= {"cash_income_per_share", "bonus_income_per_share"}
            if (not isinstance(row, dict)
                    or set(row) != expected_lot_keys
                    or not isinstance(row["instrument"], str) or not row["instrument"]
                    or type(row["shares"]) is not int or row["shares"] <= 0
                    or any(not isinstance(row[key], dict) for key in
                           expected_lot_keys & {"income_per_share", "cash_income_per_share",
                                                "bonus_income_per_share"})):
                raise ContractError("invalid dividend tax lot snapshot")
            acquired = _day(row["acquired_on"])
            if last_day is None or acquired > last_day:
                raise ContractError("dividend tax lot is newer than snapshot")
            incomes: dict[str, dict[str, Decimal]] = {}
            for key in ("income_per_share", "cash_income_per_share", "bonus_income_per_share"):
                parsed: dict[str, Decimal] = {}
                for event_id, value in row.get(key, {}).items():
                    event = book._events.get(event_id)
                    if (event is None or event.instrument != row["instrument"]
                            or acquired > event.record_date
                            or not isinstance(value, str)):
                        raise ContractError("invalid dividend tax lot income binding")
                    try:
                        amount = Decimal(value)
                    except ArithmeticError as exc:
                        raise ContractError("invalid dividend tax lot income") from exc
                    if not amount.is_finite() or amount < 0:
                        raise ContractError("invalid dividend tax lot income")
                    parsed[event_id] = amount
                incomes[key] = parsed
            if (set(incomes["income_per_share"])
                    & (set(incomes["cash_income_per_share"])
                       | set(incomes["bonus_income_per_share"]))):
                raise ContractError("dividend tax snapshot mixes legacy and split income")
            book._lots.setdefault(row["instrument"], []).append(
                _Lot(acquired, row["shares"], incomes["income_per_share"],
                     incomes["cash_income_per_share"], incomes["bonus_income_per_share"])
            )
        for row in snapshot["settled"]:
            if (not isinstance(row, dict) or set(row) != {"day", "instrument"}
                    or not isinstance(row["instrument"], str) or not row["instrument"]):
                raise ContractError("invalid dividend tax settled snapshot")
            day = _day(row["day"])
            key = (day, row["instrument"])
            if last_day is None or day != last_day or key in book._settled:
                raise ContractError("invalid dividend tax settled snapshot")
            book._settled.add(key)
        for lots in book._lots.values():
            if [lot.acquired for lot in lots] != sorted(lot.acquired for lot in lots):
                raise ContractError("dividend tax snapshot FIFO lots are out of order")
        return book

    def apply_daily_net_change(
        self, *, day: str, instrument: str, shares: int,
    ) -> dict[str, Any] | None:
        settled = self._advance(day)
        if (not isinstance(instrument, str) or not instrument or type(shares) is not int
                or (settled, instrument) in self._settled
                or any(event.instrument == instrument and event.record_date == settled
                       for event in self._events.values())):
            raise ContractError("dividend tax requires one whole-share net change per instrument/day")
        result = None
        if shares > 0:
            self._lots.setdefault(instrument, []).append(_Lot(settled, shares))
        elif shares < 0:
            result = self._sell(settled, instrument, -shares)
        self._finish(settled)
        self._settled.add((settled, instrument))
        return result

    def record_entitlement(
        self, *, day: str, ex_date: str, event_id: str, instrument: str,
        eligible_shares: int, gross_cash_per_share: Any, bonus_shares: int,
        bonus_face_value_cny: Any = 0, capitalization_shares: int = 0,
    ) -> None:
        recorded, ex = self._advance(day), _day(ex_date)
        gross = _amount(gross_cash_per_share, "gross cash per share")
        face = _amount(bonus_face_value_cny, "bonus face value")
        if (not isinstance(event_id, str) or len(event_id) != 64
                or any(char not in "0123456789abcdef" for char in event_id)
                or event_id in self._events or not isinstance(instrument, str)
                or not instrument or ex <= recorded or type(eligible_shares) is not int
                or eligible_shares < 0 or type(bonus_shares) is not int or bonus_shares < 0
                or type(capitalization_shares) is not int or capitalization_shares < 0
                or (bonus_shares > 0 and face <= 0)
                or (bonus_shares == 0 and face != 0)):
            raise ContractError("dividend tax entitlement is invalid or duplicate")
        lots = self._lots.get(instrument, [])
        if self.shares(instrument) != eligible_shares:
            raise ContractError("dividend tax record shares do not match settled holdings")
        if eligible_shares == 0 and bonus_shares + capitalization_shares:
            raise ContractError("dividend tax issued shares require a record-date holding")
        if eligible_shares:
            bonus_per_share = face * bonus_shares / eligible_shares
            for lot in lots:
                lot.cash_income_per_share[event_id] = gross
                lot.bonus_income_per_share[event_id] = bonus_per_share
        self._events[event_id] = _Entitlement(
            instrument, recorded, ex, bonus_shares, capitalization_shares,
        )
        self._finish(recorded)

    def activate(self, *, day: str, event_id: str) -> None:
        ex = self._advance(day)
        event = self._events.get(event_id)
        if event is None or event.active or ex != event.ex_date:
            raise ContractError("dividend tax ex-date claim is missing or misdated")
        event.active = True
        self._finish(ex)

    def deliver_bonus(self, *, day: str, event_id: str) -> None:
        """Compatibility alias for stock delivery, including capitalization."""
        self.deliver_stock(day=day, event_id=event_id)

    def issue_listed_stock(self, *, day: str, event_id: str) -> None:
        """Apply the issued-share lot when the governed listing session opens."""
        self.deliver_stock(day=day, event_id=event_id)

    def deliver_stock(self, *, day: str, event_id: str) -> None:
        listed = self._advance(day)
        event = self._events.get(event_id)
        if (event is None or not event.active or event.delivered
                or listed < event.ex_date
                or event.bonus_shares + event.capitalization_shares <= 0):
            raise ContractError("dividend tax stock delivery is missing or duplicate")
        self._lots.setdefault(event.instrument, []).append(
            _Lot(listed, event.bonus_shares + event.capitalization_shares)
        )
        event.delivered = True
        self._finish(listed)

    def _sell(self, sold: date, instrument: str, shares: int) -> dict[str, Any]:
        if self.shares(instrument) < shares:
            raise ContractError("dividend tax sell exceeds settled whole shares")
        remaining = shares
        income = Decimal(0)
        legacy_unrounded_tax = Decimal(0)
        tax_buckets: dict[tuple[str, str, Decimal], Decimal] = {}
        portions = []
        # Validate the whole sale before mutating any lot.
        for lot in self._lots[instrument]:
            if remaining == 0:
                break
            taken = min(remaining, lot.shares)
            if sold <= lot.acquired:
                raise ContractError("dividend tax sale violates T+1")
            entitlement_ids = (set(lot.income_per_share)
                               | set(lot.cash_income_per_share)
                               | set(lot.bonus_income_per_share))
            if any(not self._events[event_id].active for event_id in entitlement_ids):
                raise ContractError("dividend tax sale precedes an entitled ex date")
            taxable = sum((sum(values.values(), Decimal(0)) for values in
                           (lot.income_per_share, lot.cash_income_per_share,
                            lot.bonus_income_per_share)), Decimal(0)) * taken
            rate = _rate(lot.acquired, sold)
            income += taxable
            legacy_unrounded_tax += sum(lot.income_per_share.values(), Decimal(0)) * taken * rate
            for kind, amounts in (("cash", lot.cash_income_per_share),
                                  ("bonus", lot.bonus_income_per_share)):
                for event_id, amount in amounts.items():
                    key = (event_id, kind, rate)
                    tax_buckets[key] = tax_buckets.get(key, Decimal(0)) + amount * taken * rate
            portions.append((lot, taken, taxable, rate))
            remaining -= taken
        if remaining:
            raise ContractError("dividend tax sale lacks FIFO lots")
        for lot, taken, _, _ in portions:
            lot.shares -= taken
        self._lots[instrument] = [lot for lot in self._lots[instrument] if lot.shares]
        # ChinaClear's issuer guide rounds cash and stock dividend tax
        # separately. Group one event/rate's shares before that rounding.
        tax = legacy_unrounded_tax.quantize(_CENT, rounding=ROUND_HALF_UP)
        tax += sum((value.quantize(_CENT, rounding=ROUND_HALF_UP)
                    for value in tax_buckets.values()), Decimal(0))
        return {
            "instrument": instrument, "date": sold.isoformat(), "sold_shares": shares,
            "taxable_income_cny": float(income), "tax_cny": float(tax),
            "fifo_lots": [
                {"acquired_on": lot.acquired.isoformat(), "sold_shares": taken,
                 "taxable_income_cny": float(taxable), "tax_rate": float(rate)}
                for lot, taken, taxable, rate in portions
            ],
        }
