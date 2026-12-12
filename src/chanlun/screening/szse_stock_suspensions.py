"""从深交所历史公告中核验已经结束且覆盖整个交易时段的股票停牌。

CATALOGID=1798 is published by /disclosure/memo/. Its metadata declares
txtDmorjc (code/name), txtKsrq/txtZzrq (事件日期范围), tpkssj (停牌).
fpkssj (恢复日期), tpsj (持续时间/操作). 恢复通常为单独一行，带有空的暂停日期。日期过滤不考虑区间重叠:
002036 在 2025-12-19 期间，于其披露的 12/18--12/25 停牌时段内无返回行。

仅消费显式且已闭合的开-开记录。
日内/未知时间，孤子恢复和无限期暂停 never 免除缺失报价的责任。有界回溯有助于匹配在请求数据窗口之前开始的暂停；它不声称超出该界限的完整历史。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time as daytime, timedelta
import json
import math
from pathlib import Path
import re
import time

import requests

SOURCE_URL = "https://www.szse.cn/api/report/ShowReport/data"
SOURCE_PAGE = "https://www.szse.cn/disclosure/memo/index.html"
CATALOG_ID = "1798"
PARSER_VERSION = "szse-stock-closed-open-to-open-v1"
LOOKBACK_DAYS = 365
MAX_PAGES = 20
_CODE = re.compile(r"SZ\.(?:00|30)\d{4}\Z")
_OPEN = re.compile(r"(\d{4}-\d{2}-\d{2})\s+开市\Z")
_DATE_PREFIX = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\s|$)")


def _request_window(code, start, cutoff):
    from .sessions import CN

    if not isinstance(code, str) or not _CODE.fullmatch(code):
        raise ValueError("SZSE stock suspension identity is invalid")
    if type(start) is not int or type(cutoff) is not int or start < 0 or start > cutoff:
        raise ValueError("SZSE stock suspension time range is invalid")
    first = datetime.fromtimestamp(start, CN).date()
    last = datetime.fromtimestamp(cutoff, CN).date()
    return first, last


def _field(value):
    if not isinstance(value, str):
        raise ValueError("SZSE suspension time field is invalid")
    value = value.strip()
    if not value:
        return None, False
    match = _DATE_PREFIX.match(value)
    if match is None:
        raise ValueError("SZSE suspension date is not independently identifiable")
    day = date.fromisoformat(match.group(1))
    return day, _OPEN.fullmatch(value) is not None


def _record(code, row):
    if not isinstance(row, dict) or row.get("zqdm") != code[3:]:
        raise ValueError("SZSE stock suspension identity mismatch")
    for key in ("zqjc", "tpsj", "tpyy"):
        if not isinstance(row.get(key), str):
            raise ValueError("SZSE stock suspension fields are invalid")
    first, first_open = _field(row.get("tpkssj"))
    last, last_open = _field(row.get("fpkssj"))
    if first is None and last is None:
        raise ValueError("SZSE stock suspension has no event date")
    if first is not None and last is not None and last < first:
        raise ValueError("SZSE stock suspension ends before it starts")
    return first, last, first_open, last_open


def _params(code, first, last, page):
    return {"SHOWTYPE": "JSON", "CATALOGID": CATALOG_ID, "TABKEY": "tab1",
            "PAGENO": str(page), "txtDmorjc": code[3:], "txtKsrq": first, "txtZzrq": last}


def _validate_page(code, first, last, page, body, expected, seen):
    if not isinstance(body, list) or len(body) != 1 or not isinstance(body[0], dict):
        raise ValueError("SZSE stock suspension response is incomplete")
    report = body[0]
    meta, items = report.get("metadata"), report.get("data")
    if not isinstance(meta, dict) or not isinstance(items, list) or report.get("error") is not None:
        raise ValueError("SZSE stock suspension response is incomplete")
    total, size, count = meta.get("recordcount"), meta.get("pagesize"), meta.get("pagecount")
    if (meta.get("catalogid") != CATALOG_ID or meta.get("tabkey") != "tab1"
            or type(meta.get("pageno")) is not int or meta["pageno"] != page
            or any(type(value) is not int for value in (total, size, count))
            or total < 0 or not 1 <= size <= 100 or not 0 <= count <= MAX_PAGES
            or count != math.ceil(total / size) or len(items) > size
            or expected is not None and (total, size, count) != expected
            or page < count and len(items) != size):
        raise ValueError("SZSE stock suspension pagination is incomplete")
    begin, through = date.fromisoformat(first), date.fromisoformat(last)
    for row in items:
        began, ended, _, _ = _record(code, row)
        if not any(begin <= day <= through for day in (began, ended) if day is not None):
            raise ValueError("SZSE stock suspension response ignores the requested date range")
        key = json.dumps(row, sort_keys=True, ensure_ascii=True)
        if key in seen:
            raise ValueError("SZSE stock suspension pages repeat records")
        seen.add(key)
    return items, (total, size, count)


def _fetch(code, first, last):
    """读取一个符号的有上限事件窗口，验证每个返回的页面。"""
    rows, pages, seen, expected = [], [], set(), None
    with requests.Session() as session:
        session.trust_env = False
        for page in range(1, MAX_PAGES + 1):
            params = _params(code, first, last, page)
            response = session.get(SOURCE_URL, params=params,
                                   headers={"Referer": SOURCE_PAGE, "User-Agent": "Mozilla/5.0"},
                                   timeout=(4, 8))
            response.raise_for_status()
            body = response.json()
            items, expected = _validate_page(code, first, last, page, body, expected, seen)
            rows.extend(items)
            pages.append({"params": params, "response": body})
            if page >= expected[2]:
                if len(rows) != expected[0]:
                    raise ValueError("SZSE stock suspension record count is incomplete")
                return {"records": rows, "source_pages": pages}
    raise ValueError("SZSE stock suspension pagination exceeds the bounded request")


def _validate_cached_pages(data, code):
    if data.get("catalog_id") != CATALOG_ID or data.get("source_page") != SOURCE_PAGE:
        raise ValueError("SZSE stock suspension cache source is incompatible")
    pages = data.get("source_pages")
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise ValueError("SZSE stock suspension cache has no complete source pages")
    rows, seen, expected = [], set(), None
    for index, saved in enumerate(pages, 1):
        if not isinstance(saved, dict) or saved.get("params") != _params(code, data["query_from"], data["query_through"], index):
            raise ValueError("SZSE stock suspension cached query does not match its coverage")
        items, expected = _validate_page(code, data["query_from"], data["query_through"], index,
                                         saved.get("response"), expected, seen)
        rows.extend(items)
    if len(pages) != max(1, expected[2]) or len(rows) != expected[0] or rows != data["records"]:
        raise ValueError("SZSE stock suspension cached records differ from their source pages")


def intervals_from_records(code, records, start, cutoff):
    """返回包含停牌日期的闭合时间区间，永不恢复交易日。"""
    from .sessions import CN

    _request_window(code, start, cutoff)
    if not isinstance(records, list):
        raise ValueError("SZSE stock suspension records are invalid")
    events = defaultdict(list)
    uncertain = []
    for row in records:
        began, ended, began_open, ended_open = _record(code, row)
        event_day = began if began is not None else ended
        action = row["tpsj"].strip()
        if began is not None and ended is not None and began_open and ended_open and action == "1天":
            kind = "closed"
        elif began is not None and ended is None and began_open and action == "停牌":
            kind = "start"
        elif began is None and ended is not None and ended_open and action == "取消停牌":
            kind = "resume"
        else:
            kind = "unknown"
        if kind == "unknown":
            boundaries = sorted({day for day in (began, ended) if day is not None})
            uncertain.append((boundaries[0], boundaries[-1]))
            for boundary in boundaries:
                events[boundary].append(("unknown", None, None))
        else:
            events[event_day].append((kind, began, ended))
    uncertain.extend((day, day) for day, values in events.items() if len(values) != 1)
    output, pending = set(), None

    def add_interval(began, ended):
        if began is None or ended is None or ended <= began:
            return
        if any(low <= ended and high >= began for low, high in uncertain):
            return
        if any(began < day < ended for day in events):
            return
        # 午夜限价令编码了所有已声明的暂停日期，而不是某种人为设定的日内交易时钟。暂停日期被排除在外。
        left = int(datetime.combine(began, daytime.min, tzinfo=CN).timestamp())
        resume = int(datetime.combine(ended, daytime.min, tzinfo=CN).timestamp())
        right = resume - 1
        # 一次future/planned级别的恢复并不意味着历史的彻底停止。
        resume_open = int(datetime.combine(ended, daytime(9, 30), tzinfo=CN).timestamp())
        if resume_open <= cutoff and left <= cutoff and right >= start:
            output.add((left, right))

    for day in sorted(events):
        values = events[day]
        # 当天发生了几件不同的事件，或者出现了一些不明的日内事件，导致配对关系变得模糊不清。请不要为这些事件分别创建单独的halt/resume行记录。
        if len(values) != 1:
            pending = None
            continue
        kind, began, ended = values[0]
        if kind == "closed":
            pending = None
            add_interval(began, ended)
        elif kind == "start":
            pending = began
        elif kind == "resume":
            add_interval(pending, ended)
            pending = None
        else:
            pending = None
    return [list(pair) for pair in sorted(output)]


def suspension_evidence(code, start, cutoff, *, cache_root=None):
    from .sessions import SCHEMA, _digest, _read_cache, _write_cache

    first, last = _request_window(code, start, cutoff)
    query_from = (first - timedelta(days=LOOKBACK_DAYS)).isoformat()
    query_through = last.isoformat()
    if cache_root is None:
        from chanlun import config
        cache_root = config.get_data_path() / "screening"
    path = Path(cache_root) / ("szse_stock_suspensions_" + code + ".json")
    data = _read_cache(path, query_from, cutoff, source_url=SOURCE_URL)
    if data is not None and (data.get("symbol") != code or data.get("parser_version") != PARSER_VERSION
                             or data.get("query_through", "") < query_through):
        data = None
    intervals = None
    if data is not None:
        try:
            _validate_cached_pages(data, code)
            intervals = intervals_from_records(code, data["records"], start, cutoff)
        except (ValueError, TypeError, KeyError):
            data = None
    if data is None:
        fetched = _fetch(code, query_from, query_through)
        data = {"schema": SCHEMA, "source_url": SOURCE_URL, "source_page": SOURCE_PAGE,
                "catalog_id": CATALOG_ID, "parser_version": PARSER_VERSION, "symbol": code,
                "query_from": query_from, "query_through": query_through,
                "records": fetched["records"], "source_pages": fetched["source_pages"],
                "fetched_at": int(time.time())}
        _validate_cached_pages(data, code)
        intervals = intervals_from_records(code, data["records"], start, cutoff)
        _write_cache(path, data)
    evidence = {"schema": SCHEMA, "symbol": code, "source_url": SOURCE_URL,
                "source_page": SOURCE_PAGE, "catalog_id": CATALOG_ID, "parser_version": PARSER_VERSION,
                "query_from": data["query_from"], "query_through": data["query_through"],
                "checked_through": cutoff, "intervals": intervals, "records": data["records"],
                "source_records_revision": _digest(data)}
    return {**evidence, "revision": _digest(evidence)}
