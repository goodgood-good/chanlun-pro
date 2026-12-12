"""用独立 SQLite 数据库验证跨市场自选与行情写入。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import event
from sqlalchemy.dialects.mysql import dialect as mysql_dialect
from sqlalchemy.exc import StatementError

from chanlun import config, zixuan
from chanlun.persistence import db as persistence
from chanlun.screening.markets import watchlist_symbols


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("CHANLUN_TESTING", "1")
    monkeypatch.setenv("CHANLUN_TEST_DATA_PATH", str(tmp_path))
    monkeypatch.setattr(config, "DATA_PATH", str(tmp_path))
    monkeypatch.setattr(config, "DB_TYPE", "sqlite")
    monkeypatch.setattr(config, "DB_DATABASE", "offline")
    database = persistence.DB.__wrapped__()
    monkeypatch.setattr(persistence, "db", database)
    try:
        yield database
    finally:
        database.engine.dispose()


@pytest.fixture
def watch_db(database, monkeypatch):
    monkeypatch.setattr(zixuan, "db", database)
    zixuan.ZiXuan("a")
    return database


def test_mixed_market_top_bottom_import_and_replace(watch_db):
    group = zixuan.DEFAULT_ZX_GROUP
    a, hk = zixuan.ZiXuan("a"), zixuan.ZiXuan("hk")
    codes = lambda: [s["code"] for s in a.zx_stocks(group)]
    a.add_stock(group, "SH.600000", "甲", color="red", memo="备注")
    a.add_stock(group, "SZ.000001", "乙")
    hk.add_stock(group, "00700.HK", "丙")
    assert codes() == ["SH.600000", "SZ.000001", "00700.HK"]
    hk.sort_top_stock(group, "00700.HK")
    assert codes()[0] == "00700.HK"
    hk.sort_bottom_stock(group, "00700.HK")
    assert codes()[-1] == "00700.HK"
    assert a.merge_zx_stocks(group, [
        {"market": "a", "code": "SH.600000", "name": "新甲"},
        {"market": "us", "code": "AAPL.US", "name": "丁"},
    ]) == {"added": 1, "updated": 1}
    assert codes()[-1] == "AAPL.US"
    first = a.zx_stocks(group)[0]
    assert (first["name"], first["color"], first["memo"]) == ("新甲", "red", "备注")
    a.replace_zx_stocks(group, [{"code": "SH.600001", "name": "戊"}])
    assert set(codes()) == {"SH.600001", "00700.HK", "AAPL.US"}


def test_stale_watchlist_view_cannot_recreate_deleted_group_members(watch_db):
    first = zixuan.ZiXuan("a")
    assert first.add_zx_group("临时组")
    other = zixuan.ZiXuan("hk")
    assert first.del_zx_group("临时组")
    assert not other.add_stock("临时组", "00700.HK", "样本")
    assert not other.sort_top_stock("临时组", "00700.HK")
    assert not other.del_zx_group("临时组")
    assert watch_db.zx_get_global_group_stocks("临时组") == []


def test_watchlist_scan_uses_two_reads_and_preserves_group_precedence(watch_db):
    watch = zixuan.ZiXuan("a")
    for group in ("组甲", "组乙", "组丙"):
        assert watch.add_zx_group(group)
        watch.add_stock(group, "SH.600000", group)
    statements = []
    event.listen(watch_db.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    result = watchlist_symbols(["组乙", "组甲"])
    assert result == [{"market": "a", "code": "SH.600000", "name": "组乙", "origin": "watchlist"}]
    assert len(statements) == 2
    with pytest.raises(ValueError, match="不存在"):
        watchlist_symbols(["组甲", "缺失"])


def test_concurrent_additions_are_unique_and_failed_replacement_rolls_back(watch_db):
    group = zixuan.DEFAULT_ZX_GROUP
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: watch_db.zx_add_group_stock("a", group, f"SH.{600000 + i}", str(i)), range(12)))
    before = watch_db.zx_get_global_group_stocks(group)
    assert len({row.position for row in before}) == 12
    with pytest.raises(KeyError):
        watch_db.zx_replace_group_stocks("a", group, [{"code": "SH.600999"}, {}])
    assert [row.stock_code for row in watch_db.zx_get_global_group_stocks(group)] == [
        row.stock_code for row in before
    ]


def test_batch_corrections_preserve_omitted_fields_and_update_latest(database):
    key = "futures", "QS.RBL8", "5m"
    dates = pd.date_range("2025-02-12 10:00", periods=4, freq="5min", tz="Asia/Shanghai")
    frame = pd.DataFrame(dict(date=dates, open=10, high=13, low=9, close=11, volume=8, position=123))
    database.klines_insert(*key, frame.iloc[:3])
    assert database.klines_last_datetime(*key) == "2025-02-12 10:10:00"
    database.klines_insert(*key, frame.loc[[2], ["date"]].assign(volume=77))
    database.klines_insert(*key, frame.iloc[3:])
    assert database.klines_last_datetime(*key) == "2025-02-12 10:15:00"
    rows = database.klines_query(*key, limit=2, auto_reverse=True)
    assert [(row.c, row.v, row.p) for row in rows] == [(11, 77, 123), (11, 8, 123)]
    assert frame.columns.tolist() == ["date", "open", "high", "low", "close", "volume", "position"]


def test_new_york_futures_batch_rollback_and_order(database, monkeypatch):
    from chanlun.exchange import exchange_db

    monkeypatch.setattr(exchange_db, "db", database)
    ex = exchange_db.ExchangeDB("ny_futures")
    code = ex.default_code()
    frame = pd.DataFrame(dict(date=pd.date_range("2025-01-01", periods=5, freq="5min"),
                              open=10, high=13, low=9, close=[10, 11, 12, 13, 11], volume=8))
    monkeypatch.setattr(database, "KLINES_INSERT_BATCH_SIZE", 2)
    ex.insert_klines(code, "5m", frame.iloc[:1])
    bad = frame.copy()
    bad.loc[0, "close"] = 12
    bad["volume"] = bad.volume.astype(object)
    bad.loc[3, "volume"] = "invalid"
    with pytest.raises(StatementError):
        ex.insert_klines(code, "5m", bad)
    assert ex.klines(code, "5m").close.tolist() == [10]
    ex.insert_klines(code, "5m", frame)
    result = ex.klines(code, "5m", args={"limit": 2})
    assert result.close.tolist() == [13, 11]
    assert str(result.date.dt.tz) == "Asia/Shanghai"


def test_mysql_update_only_includes_supplied_fields(database, monkeypatch):
    key = "futures", "QS.RBL8", "5m"
    database.klines_tables(*key[:2])
    dialect = mysql_dialect()
    sql = []

    def execute(stmt, batch):
        sql.append(str(stmt.compile(dialect=dialect, column_keys=list(batch[0]))))

    session = SimpleNamespace(execute=execute)
    with monkeypatch.context() as patch:
        patch.setattr(database, "engine", SimpleNamespace(dialect=dialect))
        patch.setattr(database, "Session", SimpleNamespace(begin=lambda: nullcontext(session)))
        database.klines_insert(*key, pd.DataFrame([{"date": "2025-02-12 10:15", "volume": 77}]))
    statement, = sql
    assert statement.split("ON DUPLICATE KEY UPDATE ")[1] == "v = VALUES(v)"
