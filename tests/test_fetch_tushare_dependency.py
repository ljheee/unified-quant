import importlib.util
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from uq.errors import ContractError


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fetch_tushare_dependency.py"
_SPEC = importlib.util.spec_from_file_location("fetch_tushare_dependency", _SCRIPT)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


def test_parse_filters_returns_bounded_scalar_parameters():
    assert _MODULE.parse_filters(["ts_code=600000.SH", "start_date=20200101"]) == {
        "ts_code": "600000.SH",
        "start_date": "20200101",
    }


@pytest.mark.parametrize("items", [["bad"], ["=value"], ["key="], ["key=one", "key=two"]])
def test_parse_filters_rejects_malformed_or_duplicate_filters(items):
    with pytest.raises(ContractError):
        _MODULE.parse_filters(items)


def test_error_redaction_never_emits_tushare_token():
    assert _MODULE._redact("request failed: secret-token", ["secret-token"]) == (
        "request failed: [redacted]"
    )


def test_endpoint_catalog_includes_required_plan_dependencies():
    assert {
        "daily",
        "adj_factor",
        "stock_basic",
        "suspend_d",
        "stk_limit",
        "namechange",
        "daily_basic",
        "index_member_all",
        "income",
        "report_rc",
        "moneyflow",
        "hk_hold",
        "top_list",
        "dividend",
    } <= _MODULE.TUSHARE_RESEARCH_ENDPOINTS


def test_suspension_range_fetch_pins_daily_suspend_type_and_snapshots(tmp_path, monkeypatch, capsys):
    class RangeAdapter:
        def __init__(self):
            self.queries = []

        def trade_dates(self, start, end):
            return {date(2026, 10, 29), date(2026, 10, 30)}

        def research_data(self, endpoint, **query):
            self.queries.append((endpoint, query))
            return pd.DataFrame({
                "ts_code": ["000861.SZ"],
                "trade_date": [query["trade_date"]],
                "suspend_type": ["S"],
            })

    adapter = RangeAdapter()
    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", lambda: adapter)
    code = _MODULE.main([
        "--endpoint", "suspend_d",
        "--store-root", str(tmp_path / "source"),
        "--range-start", "2026-10-29",
        "--range-end", "2026-10-30",
        "--max-requests", "3",
        "--session-interval-seconds", "0",
        "--summary-out", str(tmp_path / "summary.json"),
    ])

    assert code == 0
    assert [query for endpoint, query in adapter.queries] == [
        {"trade_date": "20261029", "suspend_type": "S"},
        {"trade_date": "20261030", "suspend_type": "S"},
    ]
    report = json.loads((tmp_path / "summary.json").read_text())
    assert report["query_count"] == 2
    assert report["status"] == "published"
    capsys.readouterr()


def test_stk_limit_range_fetch_requests_reference_fields_and_publishes(tmp_path, monkeypatch, capsys):
    class RangeAdapter:
        def __init__(self):
            self.queries = []

        def trade_dates(self, start, end):
            return {date(2026, 1, 12)}

        def research_data(self, endpoint, **query):
            self.queries.append((endpoint, query))
            return pd.DataFrame({
                "ts_code": ["000525.SZ"], "trade_date": [query["trade_date"]],
                "pre_close": [5.53], "up_limit": [6.08], "down_limit": [4.98],
            })

    adapter = RangeAdapter()
    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", lambda: adapter)
    code = _MODULE.main([
        "--endpoint", "stk_limit", "--store-root", str(tmp_path / "source"),
        "--range-start", "2026-01-12", "--range-end", "2026-01-12",
        "--max-requests", "2", "--session-interval-seconds", "0",
        "--summary-out", str(tmp_path / "summary.json"),
    ])
    assert code == 0
    assert adapter.queries == [("stk_limit", {
        "trade_date": "20260112",
        "fields": "ts_code,trade_date,pre_close,up_limit,down_limit",
    })]
    report = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    manifest, frame = _MODULE.TushareDependencyStore(tmp_path / "source").read_frame(
        report["results"][0]["generation_id"], dataset="stk_limit"
    )
    assert manifest["row_count"] == 1
    assert frame.loc[0, "pre_close"] == 5.53
    capsys.readouterr()


def test_daily_range_fetch_requests_price_fields_and_publishes(tmp_path, monkeypatch, capsys):
    class RangeAdapter:
        def __init__(self):
            self.queries = []

        def trade_dates(self, start, end):
            return {date(2023, 12, 29)}

        def research_data(self, endpoint, **query):
            self.queries.append((endpoint, query))
            return pd.DataFrame({
                "ts_code": ["600000.SH"], "trade_date": [query["trade_date"]],
                "open": [10.0], "high": [10.2], "low": [9.9], "close": [10.1],
                "pre_close": [10.0], "vol": [100.0], "amount": [1000.0],
            })

    adapter = RangeAdapter()
    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", lambda: adapter)
    source_root = tmp_path / "source"
    summary = tmp_path / "summary.json"
    assert _MODULE.main([
        "--endpoint", "daily", "--store-root", str(source_root),
        "--range-start", "2023-12-29", "--range-end", "2023-12-29",
        "--max-requests", "2", "--session-interval-seconds", "0",
        "--summary-out", str(summary),
    ]) == 0
    assert adapter.queries == [("daily", {
        "trade_date": "20231229", "fields": _MODULE._DAILY_FIELDS,
    })]
    report = json.loads(summary.read_text(encoding="utf-8"))
    manifest, frame = _MODULE.TushareDependencyStore(source_root).read_frame(
        report["results"][0]["generation_id"], dataset="daily"
    )
    assert manifest["query"] == adapter.queries[0][1]
    assert frame.loc[0, "close"] == 10.1
    capsys.readouterr()


def test_adj_factor_range_uses_whole_market_day_and_refuses_bad_response(
    tmp_path, monkeypatch, capsys,
):
    class Adapter:
        def __init__(self):
            self.returned_day = "20231229"
            self.queries = []

        def trade_dates(self, start, end):
            return {date(2023, 12, 29)}

        def research_data(self, endpoint, **query):
            self.queries.append((endpoint, query))
            return pd.DataFrame({"ts_code": ["600000.SH"],
                                 "trade_date": [self.returned_day],
                                 "adj_factor": [1.024]})

    adapter = Adapter()
    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", lambda: adapter)
    source = tmp_path / "source"
    summary = tmp_path / "summary.json"
    args = ["--endpoint", "adj_factor", "--store-root", str(source),
            "--range-start", "2023-12-29", "--range-end", "2023-12-29",
            "--max-requests", "2", "--session-interval-seconds", "0",
            "--summary-out", str(summary)]
    assert _MODULE.main(args) == 0
    assert adapter.queries == [("adj_factor", {"trade_date": "20231229"})]
    report = json.loads(summary.read_text(encoding="utf-8"))
    _, frame = _MODULE.TushareDependencyStore(source).read_frame(
        report["results"][0]["generation_id"], dataset="adj_factor",
    )
    assert frame.loc[0, "adj_factor"] == 1.024
    capsys.readouterr()

    adapter.returned_day = "20231228"
    with pytest.raises(ContractError, match="requested trade_date"):
        _MODULE._one_query(adapter, _MODULE.TushareDependencyStore(tmp_path / "bad"),
                           "adj_factor", {"trade_date": "20231229"}, refresh=False)


@pytest.mark.parametrize("returned_dates", [[], ["20231228"]])
def test_daily_session_fetch_rejects_empty_or_wrong_day(tmp_path, returned_dates):
    class Adapter:
        def research_data(self, endpoint, **query):
            return pd.DataFrame({
                "ts_code": ["600000.SH"] * len(returned_dates),
                "trade_date": returned_dates,
                "close": [10.0] * len(returned_dates),
                "pre_close": [9.9] * len(returned_dates),
            })

    source_root = tmp_path / "source"
    with pytest.raises(ContractError, match="empty|requested trade_date"):
        _MODULE._one_query(
            Adapter(), _MODULE.TushareDependencyStore(source_root), "daily",
            {"trade_date": "20231229", "fields": _MODULE._DAILY_FIELDS}, refresh=False,
        )
    assert not list(source_root.rglob("manifest.json"))


@pytest.mark.parametrize("returned_dates", [[], ["20231228"]])
def test_daily_range_resume_rejects_old_empty_or_wrong_day_snapshot(tmp_path, returned_dates):
    class NoFetchAdapter:
        def research_data(self, endpoint, **query):
            raise AssertionError("existing response must be checked before a new request")

    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    query = {"trade_date": "20231229", "fields": _MODULE._DAILY_FIELDS}
    store.publish(
        "daily", query=query, source_fetched_at=datetime.now(timezone.utc),
        frame=pd.DataFrame({
            "ts_code": ["600000.SH"] * len(returned_dates),
            "trade_date": returned_dates,
            "close": [10.0] * len(returned_dates),
            "pre_close": [9.9] * len(returned_dates),
        }),
    )
    with pytest.raises(ContractError, match="empty|requested trade_date"):
        _MODULE._one_query(NoFetchAdapter(), store, "daily", query, refresh=False)


@pytest.mark.parametrize("endpoint", ["daily_basic", "moneyflow"])
@pytest.mark.parametrize("returned_dates", [[], ["20231228"]])
@pytest.mark.parametrize("resume", [False, True])
def test_factor_session_fetch_refuses_empty_or_wrong_day(
    tmp_path, endpoint, returned_dates, resume,
):
    class Adapter:
        def research_data(self, dataset, **query):
            if resume:
                raise AssertionError("resume must check the existing response")
            return frame

    frame = pd.DataFrame({
        "ts_code": ["600000.SH"] * len(returned_dates),
        "trade_date": returned_dates,
    })
    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    query = {"trade_date": "20231229"}
    if resume:
        store.publish(endpoint, query=query, source_fetched_at=datetime.now(timezone.utc),
                      frame=frame)
    with pytest.raises(ContractError, match="empty|requested trade_date"):
        _MODULE._one_query(Adapter(), store, endpoint, query, refresh=False)
    assert len(list((tmp_path / "source").rglob("manifest.json"))) == int(resume)


@pytest.mark.parametrize("resume", [False, True])
def test_top_list_fetch_refuses_wrong_day_without_adding_generation(tmp_path, resume):
    frame = pd.DataFrame({
        "ts_code": ["600000.SH"], "trade_date": ["20231228"], "reason": ["异动"],
    })

    class Adapter:
        def research_data(self, dataset, **query):
            if resume:
                raise AssertionError("resume must check the existing response")
            return frame

    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    query = {"trade_date": "20231229"}
    if resume:
        store.publish("top_list", query=query, source_fetched_at=datetime.now(timezone.utc),
                      frame=frame)
    with pytest.raises(ContractError, match="requested trade_date"):
        _MODULE._one_query(Adapter(), store, "top_list", query, refresh=False)
    assert len(list((tmp_path / "source").rglob("manifest.json"))) == int(resume)


def test_top_list_empty_raw_response_is_recorded_without_certifying_zero_listings(tmp_path):
    class Adapter:
        def research_data(self, dataset, **query):
            return pd.DataFrame({"ts_code": [], "trade_date": [], "reason": []})

    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    result = _MODULE._one_query(Adapter(), store, "top_list", {"trade_date": "20231229"},
                                refresh=False)
    manifest, frame = store.read_frame(result["generation_id"], dataset="top_list")
    assert manifest["row_count"] == 0 and frame.empty


@pytest.mark.parametrize("endpoint", ["suspend_d", "stk_limit"])
@pytest.mark.parametrize("resume", [False, True])
def test_market_reference_session_fetch_rejects_off_date_rows(tmp_path, endpoint, resume):
    frame = pd.DataFrame({"ts_code": ["600000.SH"], "trade_date": ["20231228"]})
    if endpoint == "stk_limit":
        frame = frame.assign(pre_close=10.0, up_limit=11.0, down_limit=9.0)

    class Adapter:
        def research_data(self, dataset, **query):
            if resume:
                raise AssertionError("resume must check its existing snapshot")
            return frame

    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    query = {"trade_date": "20231229"}
    if resume:
        store.publish(endpoint, query=query, source_fetched_at=datetime.now(timezone.utc),
                      frame=frame)
    with pytest.raises(ContractError, match="requested trade_date"):
        _MODULE._one_query(Adapter(), store, endpoint, query, refresh=False)
    assert len(list((tmp_path / "source").rglob("manifest.json"))) == int(resume)


@pytest.mark.parametrize("endpoint", ["suspend_d", "stk_limit"])
def test_market_reference_empty_session_policy(tmp_path, endpoint):
    class Adapter:
        def research_data(self, dataset, **query):
            return pd.DataFrame({"ts_code": [], "trade_date": []})

    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    query = {"trade_date": "20231229"}
    if endpoint == "stk_limit":
        with pytest.raises(ContractError, match="empty"):
            _MODULE._one_query(Adapter(), store, endpoint, query, refresh=False)
    else:
        result = _MODULE._one_query(Adapter(), store, endpoint, query, refresh=False)
        _, frame = store.read_frame(result["generation_id"], dataset=endpoint)
        assert frame.empty


def test_namechange_announcement_range_uses_bounded_years_and_reads_back(tmp_path, monkeypatch, capsys):
    class NameAdapter:
        def __init__(self):
            self.queries = []

        def research_data(self, endpoint, **query):
            self.queries.append((endpoint, query))
            return pd.DataFrame({
                "ts_code": ["600848.SH"], "name": ["ST自仪"],
                "start_date": ["20010508"], "end_date": ["20061008"],
                "ann_date": [query["start_date"]], "change_reason": ["ST"],
            })

    adapter = NameAdapter()
    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", lambda: adapter)
    source_root = tmp_path / "source"
    report_path = tmp_path / "summary.json"
    args = [
        "--endpoint", "namechange", "--store-root", str(source_root),
        "--announcement-start", "2024-12-01", "--announcement-end", "2025-01-31",
        "--session-interval-seconds", "0", "--summary-out", str(report_path),
    ]
    assert _MODULE.main([*args, "--max-requests", "1"]) == 2
    assert adapter.queries == []
    assert _MODULE.main([*args, "--max-requests", "2"]) == 0
    assert [query for _, query in adapter.queries] == [
        {"start_date": "20241201", "end_date": "20241231",
         "fields": _MODULE._NAMECHANGE_FIELDS},
        {"start_date": "20250101", "end_date": "20250131",
         "fields": _MODULE._NAMECHANGE_FIELDS},
    ]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["query_count"] == 2
    assert report["row_count"] == 2
    for row in report["results"]:
        manifest, frame = _MODULE.TushareDependencyStore(source_root).read_frame(
            row["generation_id"], dataset="namechange"
        )
        assert manifest["query"] == row["query"]
        assert len(frame) == 1
    capsys.readouterr()


def test_dividend_empty_day_backfill_snapshots_exact_response_and_resumes(tmp_path, monkeypatch):
    discovery = tmp_path / "old-report.json"
    discovery.write_text(json.dumps({
        "status": "completed",
        "query_window": {"start": "2022-01-01", "end": "2022-01-03"},
        "queried_days": 3, "last_completed_date": "2022-01-03",
        "empty_days": ["2022-01-01", "2022-01-03"],
        "published": ["2022-01-02"], "already_present": [],
    }), encoding="utf-8")

    class Adapter:
        def __init__(self):
            self.calls = []

        def research_data(self, endpoint, **query):
            self.calls.append((endpoint, query))
            return pd.DataFrame(columns=query["fields"].split(","))

    adapter = Adapter()
    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", lambda: adapter)
    args = [
        "--endpoint", "dividend", "--store-root", str(tmp_path / "source"),
        "--announcement-start", "2022-01-01", "--announcement-end", "2022-01-03",
        "--dividend-empty-days-report", str(discovery), "--max-requests", "2",
        "--session-interval-seconds", "0", "--summary-out", str(tmp_path / "summary.json"),
    ]
    assert _MODULE.main(args) == 0
    report = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert [item["query"]["ann_date"] for item in report["results"]] == ["20220101", "20220103"]
    assert len(adapter.calls) == 2
    for item in report["results"]:
        manifest, frame = _MODULE.TushareDependencyStore(tmp_path / "source").read_frame(
            item["generation_id"], dataset="dividend"
        )
        assert manifest["row_count"] == 0 and frame.empty
        assert manifest["columns"] == _MODULE._DIVIDEND_FIELDS.split(",")
    assert _MODULE.main(args) == 0
    assert len(adapter.calls) == 2
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))["status"] == "already_present"


def test_dividend_empty_day_backfill_rejects_incomplete_discovery_before_fetch(tmp_path, monkeypatch):
    discovery = tmp_path / "old-report.json"
    discovery.write_text(json.dumps({
        "status": "completed",
        "query_window": {"start": "2022-01-01", "end": "2022-01-02"},
        "queried_days": 2, "last_completed_date": "2022-01-02",
        "empty_days": ["2022-01-01"], "published": [], "already_present": [],
    }), encoding="utf-8")

    class Adapter:
        def research_data(self, endpoint, **query):
            pytest.fail("preflight must reject before an upstream request")

    monkeypatch.setattr(_MODULE, "Tushare2kAdapter", Adapter)
    assert _MODULE.main([
        "--endpoint", "dividend", "--store-root", str(tmp_path / "source"),
        "--announcement-start", "2022-01-01", "--announcement-end", "2022-01-02",
        "--dividend-empty-days-report", str(discovery), "--max-requests", "2",
        "--summary-out", str(tmp_path / "summary.json"),
    ]) == 2
    assert not (tmp_path / "source").exists()


def test_dividend_fetch_rejects_wrong_announcement_day_before_publication(tmp_path):
    class Adapter:
        def research_data(self, endpoint, **query):
            return pd.DataFrame({
                **{name: [None] for name in _MODULE._DIVIDEND_FIELDS.split(",")},
                "ann_date": ["20220105"],
            })

    store = _MODULE.TushareDependencyStore(tmp_path / "source")
    with pytest.raises(ContractError, match="ann_date"):
        _MODULE._one_query(
            Adapter(), store, "dividend",
            {"ann_date": "20220104", "fields": _MODULE._DIVIDEND_FIELDS}, refresh=False,
        )
    assert not (tmp_path / "source").exists()
