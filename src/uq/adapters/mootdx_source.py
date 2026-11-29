from __future__ import annotations

from datetime import datetime
from datetime import date, timedelta
import hashlib
import time
from typing import Sequence

import numpy as np
import pandas as pd

from ..sources.fetch import FetchResult, FetchStatus


class MootdxSourceAdapter:
    """Research adapter for TDX MAC daily bars and standard-protocol XDXR.

    Server and command availability evidence:

    * ``DEFAULT_MAC_SERVERS`` each returned 800 rows for ``600000`` on
      2026-11-02 through easy_tdx 1.1.0's MAC client. This is a dated live
      measurement, not a permanent availability claim. Candidate servers are
      tested by requesting actual bars; a successful TCP handshake is not enough.
    * ``DEFAULT_SERVERS`` remains the mootdx standard-protocol pool for XDXR.
      XDXR returned 88 rows on two known hosts on 2026-11-01. Bars and XDXR
      have separate clients, server pools, and health checks.
    * TDX offsets count backward from the latest session. A short offset is not
      a valid historical-coverage probe, so connection and health probes
      request the configured full page size, matching ``fetch``.
    """

    # Standard protocol remains in use for the XDXR endpoint, which is still
    # served by mootdx on these hosts.
    DEFAULT_SERVERS: tuple[tuple[str, int], ...] = (
        ("115.238.90.165", 7709),
        ("180.153.18.170", 7709),
        ("119.147.212.81", 7709),
    )
    DEFAULT_MAC_SERVERS: tuple[tuple[str, int], ...] = (
        ("121.37.207.165", 7709),
        ("121.36.248.138", 7709),
        ("123.60.47.136", 7709),
    )
    DAILY_PERIOD = 4
    REQUIRED_MAC_BAR_COLUMNS = frozenset(
        {"datetime", "open", "high", "low", "close", "vol", "amount"}
    )

    def __init__(
        self,
        server: tuple[str, int] | None = None,
        timeout: int = 8,
        page_size: int = 800,
        servers: tuple[tuple[str, int], ...] | None = None,
        retries: int = 1,
        retry_backoff_seconds: float = 0.25,
        bar_servers: tuple[tuple[str, int], ...] | None = None,
    ):
        self.source_name = "tdx"
        self.servers = servers or ((server,) if server else self.DEFAULT_SERVERS)
        if not self.servers:
            raise ValueError("at least one TDX server is required")
        if bar_servers is not None:
            self.bar_servers = bar_servers
        elif server is not None:
            self.bar_servers = (server,)
        elif servers is not None:
            # Preserve the explicit-server test and caller override convention.
            self.bar_servers = servers
        else:
            self.bar_servers = self.DEFAULT_MAC_SERVERS
        if not self.bar_servers:
            raise ValueError("at least one TDX MAC bars server is required")
        self.timeout = timeout
        if not 1 <= page_size <= 800:
            raise ValueError("page_size must be between 1 and 800")
        self.page_size = page_size
        if retries < 0:
            raise ValueError("retries must not be negative")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds must not be negative")
        self.retries = retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.server = self.bar_servers[0]
        self.active_server: tuple[str, int] | None = None

    @property
    def connected_server(self) -> tuple[str, int]:
        """The last host that returned real bars or XDXR, if one has answered.

        Before a client is built, this reports the first configured MAC server.
        Bar and XDXR requests retain separate pools; the property reports the
        most recently validated command-family host for existing publishers.
        """
        return self.active_server or self.server

    def _client(self):
        try:
            from easy_tdx import MacClient
        except ImportError as exc:
            raise RuntimeError("optional dependency easy-tdx is not installed") from exc
        failures: list[str] = []
        for candidate in self.bar_servers:
            client = None
            try:
                client = MacClient(
                    host=candidate[0],
                    port=candidate[1],
                    timeout=self.timeout,
                    auto_reconnect=False,
                    heartbeat_interval=0,
                )
                client.connect()
                probe = client.get_stock_kline(
                    market=1,
                    code="600000",
                    period=self.DAILY_PERIOD,
                    start=0,
                    count=self.page_size,
                )
                if (
                    probe is not None
                    and not probe.empty
                    and self.REQUIRED_MAC_BAR_COLUMNS.issubset(probe.columns)
                ):
                    self.active_server = candidate
                    self.server = candidate
                    return client
                failures.append(f"{candidate}: empty or malformed bars probe")
            except Exception as exc:
                failures.append(f"{candidate}: {exc}")
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        raise RuntimeError("all TDX MAC bars servers failed: " + "; ".join(failures))

    def _xdxr_client(self):
        """A client validated by the ``xdxr`` command, not by ``bars``.

        ``_client`` probes with ``bars``, which is blocked on some networks while
        ``xdxr`` still answers.  Probing with the command we actually intend to
        issue keeps the adapter usable where only that family is available.
        """
        try:
            from mootdx.quotes import Quotes
        except ImportError as exc:
            raise RuntimeError("optional dependency mootdx is not installed") from exc
        failures: list[str] = []
        for candidate in self.servers:
            try:
                client = Quotes.factory(market="std", server=candidate, timeout=self.timeout, quiet=True)
                probe = client.xdxr(symbol="600000")
                if probe is not None and not probe.empty:
                    self.active_server = candidate
                    return client
                failures.append(f"{candidate}: empty xdxr probe")
            except Exception as exc:
                failures.append(f"{candidate}: {exc}")
        raise RuntimeError("all TDX servers failed to answer xdxr: " + "; ".join(failures))

    def fetch_xdxr_events(self, symbols: Sequence[str]) -> dict[str, pd.DataFrame]:
        """Return TDX corporate-action (除权除息) events per symbol.

        This is the independent source for the adjusted-price line: TDX is a
        different vendor from the bars provider, so a factor recomputed from
        these events is a genuine cross-check rather than a same-vendor
        restatement.  A symbol whose events are unavailable is reported as an
        empty frame by the caller, never as a fabricated event list.
        """
        if not symbols:
            raise ValueError("at least one symbol is required")
        client = self._xdxr_client()
        out: dict[str, pd.DataFrame] = {}
        try:
            for symbol in symbols:
                # Explicit market id, not mootdx's own prefix routing: a `9` prefix
                # is routed to Shanghai there and TDX returns nothing for 北交所.
                # An unrecognised prefix still goes through mootdx, which is what the
                # caller asked for and whose behaviour this does not change.
                try:
                    market = self.market_for(str(symbol))
                except ValueError:
                    market = None
                frame = (
                    client.xdxr(symbol=symbol)
                    if market is None
                    else client.client.get_xdxr_info(market, str(symbol))
                )
                # `client.xdxr` returns a DataFrame; `get_xdxr_info` returns a raw
                # list. Normalise so the two paths are indistinguishable downstream.
                if frame is None or (hasattr(frame, "empty") and frame.empty) or (
                    isinstance(frame, list) and not frame
                ):
                    out[str(symbol)] = pd.DataFrame()
                elif isinstance(frame, list):
                    out[str(symbol)] = pd.DataFrame(frame)
                else:
                    out[str(symbol)] = frame.copy()
        finally:
            try:
                client.close()
            except Exception:
                pass
        return out

    def fetch_intraday_minute_batch(
        self, requests: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], FetchResult]:
        """Return historical one-minute bars for ``(instrument, session)`` pairs.

        TDX's standard protocol serves exactly the requested historical session
        through ``minutes``. Its ``vol`` field is in lots, while canonical daily
        volume is in shares, so the normalized minute volume is multiplied by
        100. The raw response is retained in the result metadata with its own
        checksum; a short or empty session is reported explicitly and is never
        padded to 240 rows.
        """
        if not requests:
            raise ValueError("at least one intraday minute request is required")
        normalized_requests: list[tuple[str, str]] = []
        for instrument, session_date in requests:
            if not isinstance(instrument, str) or not instrument:
                raise ValueError("intraday instrument must be a non-empty string")
            try:
                parsed = date.fromisoformat(session_date)
            except (TypeError, ValueError) as exc:
                raise ValueError("intraday session must be an ISO date") from exc
            if parsed.isoformat() != session_date:
                raise ValueError("intraday session must be a canonical ISO date")
            normalized_requests.append((instrument, session_date))
        if len(normalized_requests) != len(set(normalized_requests)):
            raise ValueError("intraday minute requests contain duplicates")

        try:
            from mootdx.quotes import Quotes
        except ImportError as exc:
            raise RuntimeError("optional dependency mootdx is not installed") from exc

        requested_fields = frozenset(
            {"instrument", "session_date", "minute_index", "price", "volume"}
        )
        pending = list(normalized_requests)
        results: dict[tuple[str, str], FetchResult] = {}
        failures: list[str] = []
        pending_errors: dict[tuple[str, str], str] = {}
        empty_seen: set[tuple[str, str]] = set()
        for candidate in self.servers:
            if not pending:
                break
            client = None
            try:
                client = Quotes.factory(
                    market="std",
                    server=candidate,
                    timeout=self.timeout,
                    quiet=True,
                    auto_retry=False,
                    raise_exception=True,
                )
                for instrument, session_date in list(pending):
                    fetched_at = datetime.now()
                    code = instrument.split(".", 1)[0]
                    try:
                        frame = client.minutes(
                            symbol=code, date=session_date.replace("-", "")
                        )
                    except Exception as exc:
                        pending_errors[(instrument, session_date)] = (
                            f"{candidate}: minute fetch failed: {exc}"
                        )
                        continue
                    if frame is None or frame.empty:
                        empty_seen.add((instrument, session_date))
                        continue
                    required = {"price", "vol"}
                    if not required.issubset(frame.columns):
                        results[(instrument, session_date)] = FetchResult(
                            pd.DataFrame(),
                            FetchStatus.UPSTREAM_ERROR,
                            self.source_name,
                            "intraday_minutes_1m",
                            "research-v1",
                            requested_fields,
                            frozenset(),
                            fetched_at,
                            retryable=False,
                            errors=(
                                "intraday minute response lacks price or vol columns",
                            ),
                            metadata={"server": candidate},
                        )
                        pending.remove((instrument, session_date))
                        continue
                    try:
                        price = pd.to_numeric(frame["price"], errors="raise")
                        lots = pd.to_numeric(frame["vol"], errors="raise")
                        if (
                            len(frame) > 240
                            or (~np.isfinite(price.to_numpy(dtype=float))).any()
                            or (~np.isfinite(lots.to_numpy(dtype=float))).any()
                            or (price <= 0).any()
                            or (lots < 0).any()
                        ):
                            raise ValueError("invalid price or volume")
                    except (TypeError, ValueError) as exc:
                        results[(instrument, session_date)] = FetchResult(
                            pd.DataFrame(),
                            FetchStatus.UPSTREAM_ERROR,
                            self.source_name,
                            "intraday_minutes_1m",
                            "research-v1",
                            requested_fields,
                            frozenset(),
                            fetched_at,
                            retryable=False,
                            errors=(
                                f"intraday minute response is invalid: {exc}",
                            ),
                            metadata={"server": candidate},
                        )
                        pending.remove((instrument, session_date))
                        continue
                    raw_payload = frame.to_csv(index=False).encode("utf-8")
                    rows = pd.DataFrame({
                        "instrument": instrument,
                        "session_date": session_date,
                        "minute_index": range(len(frame)),
                        "price": price.astype(float).to_numpy(),
                        "volume": lots.astype(float).to_numpy() * 100.0,
                    })
                    status = (
                        FetchStatus.SUCCESS
                        if len(rows) == 240
                        else FetchStatus.PARTIAL_ROWS
                    )
                    day = date.fromisoformat(session_date)
                    results[(instrument, session_date)] = FetchResult(
                        rows,
                        status,
                        self.source_name,
                        "intraday_minutes_1m",
                        "research-v1",
                        requested_fields,
                        requested_fields,
                        fetched_at,
                        observed_start=day,
                        observed_end=day,
                        retryable=len(rows) != 240,
                        warnings=(
                            ()
                            if len(rows) == 240
                            else (f"expected 240 minute rows, received {len(rows)}",)
                        ),
                        metadata={
                            "server": candidate,
                            "raw_payload": raw_payload,
                            "volume_unit": "shares",
                            "source_volume_unit": "lots",
                        },
                        raw_checksum_sha256=hashlib.sha256(raw_payload).hexdigest(),
                    )
                    pending.remove((instrument, session_date))
                if results:
                    self.active_server = candidate
            except Exception as exc:
                failures.append(f"{candidate}: {exc}")
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
        for instrument, session_date in pending:
            key = instrument, session_date
            empty = key in empty_seen
            results[(instrument, session_date)] = FetchResult(
                pd.DataFrame(),
                FetchStatus.EMPTY if empty else FetchStatus.UPSTREAM_ERROR,
                self.source_name,
                "intraday_minutes_1m",
                "research-v1",
                requested_fields,
                frozenset(),
                datetime.now(),
                retryable=True,
                warnings=(
                    ("empty intraday minute response on every server",)
                    if empty
                    else ()
                ),
                errors=(
                    ()
                    if empty
                    else (
                        "all TDX minute servers failed: "
                        + "; ".join(
                            [*failures, pending_errors.get(key, "no server returned")]
                        ),
                    )
                ),
            )
        return results

    @staticmethod
    def market_for(symbol: str) -> int:
        """TDX market id for a bare code (0=Shenzhen, 1=Shanghai, 2=Beijing).

        ``920xxx`` (the modern 北交所 range) must map to market 2. mootdx's own
        ``get_stock_market`` does not know this range: its prefix table catches a
        leading ``9`` in the Shanghai branch *before* the Beijing one, so
        ``920000`` is routed to market 1 and TDX silently returns no xdxr rows
        (measured: market 2 has 51 rows for 920000, market 1 has 0). Older
        NEEQ-era BSE codes (``43xxxx``/``83xxxx``/``87xxxx``) route correctly
        there, which is why the gap survived.
        """
        if symbol.startswith(("43", "83", "87", "88", "92")):
            return 2
        if symbol.startswith(("60", "68")):
            return 1
        if symbol.startswith(("00", "30")):
            return 0
        raise ValueError(f"unsupported A-share symbol prefix: {symbol}")

    def health_probe(self, symbols: tuple[str, ...] = ("600000", "000001")) -> dict[str, object]:
        fetched_at = datetime.now().isoformat()
        report: dict[str, object] = {
            "server": self.server,
            "bars_server": self.server,
            "fetched_at": fetched_at,
            "checks": {},
        }
        try:
            client = self._client()
            report["server"] = self.server
            report["bars_server"] = self.server
        except Exception as exc:
            report["ok"] = False
            report["error"] = f"client unavailable: {exc}"
            return report
        ok_checks: list[bool] = []
        for symbol in symbols:
            try:
                code = str(symbol).split(".", 1)[0]
                bars = client.get_stock_kline(
                    market=self.market_for(code),
                    code=code,
                    period=self.DAILY_PERIOD,
                    start=0,
                    count=self.page_size,
                )
                ok = bars is not None and not bars.empty
                ok_checks.append(ok)
                report["checks"][symbol] = {"ok": ok, "shape": None if bars is None else bars.shape}
            except Exception as exc:
                ok_checks.append(False)
                report["checks"][symbol] = {"ok": False, "error": repr(exc)}
        try:
            client.close()
        except Exception:
            pass
        try:
            xdxr_client = self._xdxr_client()
            xdxr = xdxr_client.xdxr(symbol=symbols[0])
            xdxr_ok = xdxr is not None and not xdxr.empty
            report["xdxr"] = {"ok": xdxr_ok, "shape": None if xdxr is None else xdxr.shape}
            report["xdxr_server"] = self.active_server
            ok_checks.append(xdxr_ok)
        except Exception as exc:
            report["xdxr"] = {"ok": False, "error": repr(exc)}
            ok_checks.append(False)
        finally:
            if "xdxr_client" in locals():
                try:
                    xdxr_client.close()
                except Exception:
                    pass
        report["ok"] = all(ok_checks)
        return report

    def _requested_bar_estimate(self, start: str, end: str) -> int | None:
        if not start or not end:
            return None
        try:
            days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        except ValueError as exc:
            raise ValueError("start/end must be ISO dates") from exc
        if days <= 0:
            raise ValueError("end must not precede start")
        # cr.md latent B13: this used to answer "one page" whatever was asked, which
        # both hid the truncation from the caller and made the pagination loop
        # terminate after a single page.  It is a span estimate for the refusal in
        # ``fetch``: trading days never exceed calendar days, so a span within one
        # page is provably deliverable and anything larger is refused outright.
        return days

    @staticmethod
    def _schema_version_for(fields: list[str]) -> str:
        """bars_daily v2 is keyed by session_date; anything else keeps the research-v1 key.

        Same rule as ``TushareAdapter._schema_version_for`` so a single
        contract field list selects one key schema across every source;
        without it a v2 request silently returns ``datetime`` and the
        merge/verified-row paths cannot align the two sources.
        """
        return "v2" if "session_date" in set(fields) else "research-v1"

    def fetch(self, dataset: str, instruments: list[str], start: str, end: str, fields: list[str]) -> FetchResult:
        fetched_at = datetime.now()
        schema_version = self._schema_version_for(fields)
        if dataset != "bars_daily":
            return FetchResult(pd.DataFrame(), FetchStatus.UNSUPPORTED_REQUEST, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, errors=("dataset unsupported",))
        # TDX start/offset counts backward from the latest session, and one request
        # returns at most ``page_size`` bars, so this source cannot address an
        # arbitrary historical window.  Refuse instead of delivering the most recent
        # page as if the requested window had been served.
        try:
            requested_span = self._requested_bar_estimate(start, end)
        except ValueError as exc:
            # ``fetch`` returns an envelope for a request-level error rather than
            # raising out of the adapter (the span estimate used to run inside the
            # per-instrument try, so a malformed date surfaced as a fetch error).
            return FetchResult(pd.DataFrame(), FetchStatus.UNSUPPORTED_REQUEST, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, retryable=False, errors=(str(exc),))
        if requested_span is not None and requested_span > self.page_size:
            return FetchResult(pd.DataFrame(), FetchStatus.UNSUPPORTED_REQUEST, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, retryable=False, errors=(f"requested span of {requested_span} days exceeds the {self.page_size}-bar page a TDX request can address; use a paginated governed source",))
        saw_full_page = False
        frames: list[pd.DataFrame] = []
        warnings: list[str] = []
        errors: list[str] = []
        try:
            client = self._client()
        except Exception as exc:
            return FetchResult(
                pd.DataFrame(),
                FetchStatus.UPSTREAM_ERROR,
                self.source_name,
                dataset,
                schema_version,
                frozenset(fields),
                frozenset(),
                fetched_at,
                retryable=True,
                errors=(f"client unavailable: {exc}",),
                metadata={"server": getattr(self, "server", self.servers[0])},
            )
        try:
            for instrument in instruments:
                code = instrument.split(".", 1)[0]
                try:
                    remaining = self.page_size
                    offset = 0
                    instrument_frames: list[pd.DataFrame] = []
                    while remaining > 0:
                        size = min(self.page_size, remaining)
                        attempts = 0
                        while True:
                            try:
                                page = client.get_stock_kline(
                                    market=self.market_for(code),
                                    code=code,
                                    period=self.DAILY_PERIOD,
                                    start=offset,
                                    count=size,
                                )
                                break
                            except Exception as exc:
                                attempts += 1
                                if attempts > self.retries:
                                    raise RuntimeError(
                                        f"{instrument} offset={offset} failed after {attempts} attempts: {exc}"
                                    ) from exc
                                warnings.append(f"retrying {instrument} offset={offset} after {exc}")
                                time.sleep(self.retry_backoff_seconds * (2 ** (attempts - 1)))
                        if getattr(page, "empty", True) or len(page) == 0:
                            warnings.append(f"no more history at offset={offset}: {instrument}")
                            break
                        local = page.copy()
                        if "datetime" not in local.columns:
                            local.index.name = "datetime"
                            local = local.reset_index()
                        local["instrument"] = instrument
                        instrument_frames.append(local)
                        if len(page) < size:
                            break
                        saw_full_page = True
                        offset += size
                        remaining -= size
                    if not instrument_frames:
                        warnings.append(f"empty response: {instrument}")
                        continue
                    frames.extend(instrument_frames)
                except Exception as exc:
                    errors.append(f"fetch failed: {instrument}: {exc}")
        finally:
            try:
                client.close()
            except Exception:
                pass
        if not frames:
            if errors:
                return FetchResult(pd.DataFrame(), FetchStatus.UPSTREAM_ERROR, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, retryable=True, errors=tuple(errors), metadata={"server": getattr(self, "server", self.servers[0])})
            return FetchResult(pd.DataFrame(), FetchStatus.EMPTY, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, retryable=True, warnings=tuple(warnings), metadata={"server": getattr(self, "server", self.servers[0])})
        raw = pd.concat(frames, ignore_index=False)
        raw_payload = raw.to_csv(index=True, index_label="__source_index").encode("utf-8")
        try:
            normalized = self._normalize(raw, start, end, volume_multiplier=1.0)
        except Exception as exc:
            return FetchResult(pd.DataFrame(), FetchStatus.UPSTREAM_ERROR, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, retryable=False, errors=(f"normalization failed: {exc}",), metadata={"server": getattr(self, "server", self.servers[0])})
        # cr.md latent B13: a full page proves that more history exists beyond what
        # this request addressed.  If the oldest bar the source could reach is still
        # newer than the requested start, the window was never delivered, and the
        # partial tail must not flow on as a successful fetch.
        if saw_full_page and start:
            try:
                oldest = pd.to_datetime(raw["datetime"]).min()
            except (KeyError, TypeError, ValueError):
                oldest = None
            if oldest is not None and oldest.date() > date.fromisoformat(start):
                return FetchResult(pd.DataFrame(), FetchStatus.UNSUPPORTED_REQUEST, self.source_name, dataset, schema_version, frozenset(fields), frozenset(), fetched_at, retryable=False, errors=(f"one {self.page_size}-bar page only reaches back to {oldest.date()}, which does not cover the requested start {start}",), metadata={"server": getattr(self, "server", self.servers[0])})
        key_field = "session_date" if schema_version == "v2" else "datetime"
        if key_field != "datetime":
            normalized = normalized.rename(columns={"datetime": key_field})
        delivered = frozenset(set(fields) & set(normalized.columns))
        status = FetchStatus.PARTIAL_ROWS if len(frames) < len(instruments) else FetchStatus.SUCCESS
        observed_start = min(normalized[key_field]) if not normalized.empty else None
        observed_end = max(normalized[key_field]) if not normalized.empty else None
        return FetchResult(
            normalized,
            FetchStatus.EMPTY if normalized.empty else status,
            self.source_name,
            dataset,
            schema_version,
            frozenset(fields),
            delivered,
            fetched_at,
            observed_start.date() if observed_start is not None else None,
            observed_end.date() if observed_end is not None else None,
            retryable=True,
            warnings=tuple(warnings),
            errors=tuple(errors),
            metadata={
                "server": getattr(self, "server", self.servers[0]),
                "raw_payload": raw_payload,
                "request": {"dataset": dataset, "instruments": instruments, "start": start, "end": end, "fields": fields},
            },
        )

    @staticmethod
    def _normalize(
        raw: pd.DataFrame,
        start: str,
        end: str,
        *,
        volume_multiplier: float = 100.0,
    ) -> pd.DataFrame:
        """Normalize TDX bars into canonical OHLCV units.

        The legacy standard-protocol mootdx volume is in lots, so its callers
        retain the 100x default. The MAC endpoint used by ``fetch`` reports
        shares directly and passes ``volume_multiplier=1``.
        """
        if "instrument" not in raw.columns:
            raise ValueError("TDX response has no instrument column")
        if "datetime" in raw.columns:
            normalized = raw.reset_index(drop=True).copy()
            normalized["datetime"] = pd.to_datetime(normalized["datetime"], errors="raise").dt.normalize()
        else:
            index_name = raw.index.name or "datetime"
            normalized = raw.reset_index().copy()
            if "datetime" not in normalized.columns:
                normalized = normalized.rename(columns={index_name: "datetime"})
            if all(isinstance(value, str) and value.isdigit() and len(value) == 8 for value in normalized["datetime"]):
                normalized["datetime"] = pd.to_datetime(normalized["datetime"], format="%Y%m%d")
            else:
                normalized["datetime"] = pd.to_datetime(normalized["datetime"], errors="raise")
            normalized["datetime"] = normalized["datetime"].dt.normalize()
        required = ("open", "high", "low", "close", "vol", "amount")
        missing = [column for column in required if column not in normalized.columns]
        if missing:
            raise ValueError(f"TDX response has missing columns: {missing}")
        result = pd.DataFrame({
            "instrument": normalized["instrument"],
            "datetime": normalized["datetime"],
            "open": pd.to_numeric(normalized["open"]),
            "high": pd.to_numeric(normalized["high"]),
            "low": pd.to_numeric(normalized["low"]),
            "close": pd.to_numeric(normalized["close"]),
            "volume": pd.to_numeric(normalized["vol"]) * volume_multiplier,
            "amount": pd.to_numeric(normalized["amount"]),
        })
        if start:
            result = result[result["datetime"] >= pd.Timestamp(start)]
        if end:
            result = result[result["datetime"] <= pd.Timestamp(end)]
        return result.sort_values(["instrument", "datetime"]).reset_index(drop=True)
