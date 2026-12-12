"""标的目录、搜索与刷新失败的离线回归。"""

import threading
from types import SimpleNamespace

from flask import Flask
import pytest

from cl_app.blueprints import symbols, tv
from cl_app.services import stock_list as stocks


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    for key in ("stock_cache", "_symbol_states", "_preload_attempts", "_disk_cache_metadata"):
        monkeypatch.setattr(stocks, key, {})
    monkeypatch.setattr(stocks, "_symbol_runtime_closed", False)
    monkeypatch.setattr(stocks, "_stocks_cache_file", lambda market: str(tmp_path / f"{market}.json"))
    monkeypatch.setattr(stocks, "_symbol_catalog_mode", stocks.FULL_IDENTITY_CATALOG)
    monkeypatch.setattr(stocks, "_full_catalog_refresh_authorized", True)
    monkeypatch.setattr(stocks, "_symbol_catalog_codes_by_exchange", {})
    monkeypatch.setattr(stocks, "PRELOAD_EXCHANGES", ["a"])
    monkeypatch.setattr(symbols, "_market_filtered_cache", {})
    monkeypatch.setattr(tv, "market_frequencys", {"a": ["1m"], "currency": ["5m"]})
    return [{"code": f"SZ.00000{i}", "name": name, "type": "stock_cn"}
            for i, name in enumerate(("样本甲", "样本乙", "样本", "丙样本"))]


@pytest.fixture
def client(catalog):
    stocks.stock_cache["a"] = stocks._process_stock_list(catalog)
    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    app.register_blueprint(symbols.symbols_bp)
    app.register_blueprint(tv.tv_bp)
    return app.test_client()


def test_directory_rename_and_scope_change_invalidate_the_old_etag(client, catalog):
    url = "/symbols/list?market=a"
    tag = client.get(url).headers["ETag"]
    assert client.get(url, headers={"If-None-Match": tag}).status_code == 304
    catalog[1]["name"] = "更新样本"
    stocks.stock_cache["a"] = stocks._process_stock_list(catalog)
    changed = client.get(url, headers={"If-None-Match": tag})
    assert changed.status_code == 200 and changed.get_json()["items"][1]["name"] == "更新样本"
    stocks.configure_symbol_catalog(validation_codes=["SZ.000001"])
    assert client.get(url).get_json()["total"] == 1


def test_search_keeps_late_exact_matches_ahead_of_prefixes_and_substrings(client, catalog):
    for limit in (1, 3, 4):
        found = client.get(f"/tv/search?exchange=a&query=样本&limit={limit}").get_json()
        assert [r["symbol"] for r in found] == [catalog[i]["code"] for i in (2, 0, 1, 3)][:limit]
    stocks.stock_cache["currency"] = stocks._process_stock_list([
        {"code": "BTCUSD", "name": "btc"}, {"code": "BTC", "name": "test"}])
    assert client.get("/tv/search?exchange=currency&query=btc&limit=1").get_json()[0]["symbol"] == "BTC"
    assert client.get("/tv/search?exchange=currency&query=test").get_json() == []


def test_disk_round_trip_preserves_order_and_returns_independent_lookup_copies(catalog, tmp_path):
    stocks._save_stocks_to_disk("a", catalog)
    stocks._warm_cache_from_disk()
    assert stocks.stock_cache["a"] == stocks._process_stock_list(catalog)
    item = stocks.get_cached_processed_stock("a", "SZ.000001")
    item["name"] = "changed"
    assert stocks.get_cached_processed_stock("a", "SZ.000001")["name"] == catalog[1]["name"]
    stocks._save_stocks_to_disk("a", [{**catalog[0], "name": object()}])
    assert stocks._load_stocks_from_disk("a") == catalog
    assert not list(tmp_path.glob("*.tmp"))


def test_refresh_cannot_republish_an_old_scope_during_processing(catalog, tmp_path, monkeypatch):
    monkeypatch.setattr(stocks, "get_exchange", lambda market: SimpleNamespace(all_stocks=lambda: catalog))
    process = stocks._process_stock_list

    def switch_scope(rows):
        stocks.configure_symbol_catalog(validation_codes=["SZ.000001"])
        return process(rows)

    monkeypatch.setattr(stocks, "_process_stock_list", switch_scope)
    stocks._preload_single_exchange("a")
    assert not stocks.stock_cache and not (tmp_path / "a.json").exists()


def test_failed_refresh_start_releases_market_for_retry(catalog, monkeypatch):
    start = threading.Thread.start
    calls = []
    monkeypatch.setattr(stocks, "_preload_single_exchange", lambda exchange, **kw: calls.append(exchange))
    def fail_start(thread):
        if thread.name.startswith("SymbolRefresh-"):
            raise RuntimeError("no thread")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    assert stocks._start_preload_attempt("a") is None and not stocks._preload_attempts
    assert stocks.get_symbol_readiness("a")["status"] == "degraded"
    monkeypatch.setattr(threading.Thread, "start", start)
    attempt = stocks._start_preload_attempt("a")
    assert attempt["done"].wait(3) and calls == ["a"]
    stocks._mark_preload_timeout("a", attempt)
    assert not attempt["timed_out"] and not stocks._preload_attempts
