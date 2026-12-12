"""解析上交所股票和基金停牌公告，为选股及持仓监听提供核验依据。"""
from datetime import datetime, timedelta, time as day_time
import json
from pathlib import Path
from threading import Lock, Thread
import time

import requests

from .sessions import CN, SCHEMA, _digest, _read_cache, _write_cache

FUND_SOURCE_URL = "https://query.sse.com.cn/sseQuery/commonSoaQuery.do"
FUND_SOURCE_PAGE = "https://www.sse.com.cn/disclosure/dealinstruc/suspension/fund/"
FIELD_MAPPING = (
    "https://www.sse.com.cn/xhtml/home/2021public/querySearch/search_tradeTip_2021.js"
)


def _fetch_fund(code, first, last):
    rows = []
    expected = None
    with requests.Session() as session:
        session.trust_env = False
        for page in range(1, 21):
            response = session.get(
                FUND_SOURCE_URL,
                params={
                    "isPagination": "true",
                    "sqlId": "SSE_PL_JYTS_TFPXX_JJ",
                    "secCode": code[3:],
                    "stopReason": "",
                    "order": "startStopDate|desc,secCode|asc",
                    "startDate": first.replace("-", ""),
                    "endDate": last.replace("-", ""),
                    "pageHelp.pageSize": 100,
                    "pageHelp.pageNo": page,
                    "pageHelp.beginPage": page,
                    "pageHelp.cacheSize": 1,
                    "pageHelp.endPage": page,
                },
                headers={"Referer": FUND_SOURCE_PAGE, "User-Agent": "Mozilla/5.0"},
                timeout=(4, 8),
            )
            response.raise_for_status()
            body = response.json()
            meta = body.get("pageHelp", {})
            total = meta.get("total")
            items = body.get("result")
            if (
                body.get("sqlId") != "SSE_PL_JYTS_TFPXX_JJ"
                or type(total) is not int
                or total < 0
                or meta.get("pageNo") != page
                or not isinstance(items, list)
                or expected is not None
                and total != expected
            ):
                raise ValueError("SSE fund suspension response is incomplete")
            expected = total
            rows.extend(items)
            if len(rows) == total:
                return rows
            if not items or len(rows) > total:
                break
    raise ValueError("SSE fund suspension pagination is incomplete")


def fund_intervals(code, records, start, cutoff):

    slots = {
        "WH": ("09:15", "15:00"),
        "9": ("09:15", "11:30"),
        "9h": ("09:30", "10:30"),
        "915": ("09:15", "10:30"),
        "13": ("13:00", "15:00"),
    }
    intervals = set()
    for row in records:
        if not isinstance(row, dict) or row.get("secCode") != code[3:]:
            raise ValueError("SSE fund suspension identity mismatch")
        if (
            row.get("dateSource") not in ("2", "5")
            or row.get("startStopType") != "LSTP"
        ):
            continue
        day = row.get("startStopDate")
        slot = slots.get(row.get("stopTime"))
        if not slot or day != row.get("endStopDate"):
            continue
        if not isinstance(day, str) or len(day) != 8 or not day.isdigit():
            raise ValueError("SSE fund suspension date is invalid")
        date = datetime.strptime(day, "%Y%m%d").date().isoformat()
        began, ended = [
            int(
                datetime.fromisoformat(date + "T" + clock)
                .replace(tzinfo=CN)
                .timestamp()
            )
            for clock in slot
        ]
        if began <= cutoff and ended >= start:
            intervals.add((began, min(ended, cutoff)))
    return [list(pair) for pair in sorted(intervals)]


STOCK_SOURCE_URL = "https://query.sse.com.cn/commonSoaQuery.do"
STOCK_SOURCE_PAGE = "https://www.sse.com.cn/disclosure/dealinstruc/suspension/stock/"
SQL_ID = "GW_PL_JYTS_TFPXX"


def _date(value):
    if not isinstance(value, str) or len(value) != 8 or not value.isdigit():
        raise ValueError("SSE stock suspension date is invalid")
    return datetime.strptime(value, "%Y%m%d").date()


def _fetch_stock(code, first, last):
    began, through = [datetime.fromisoformat(day).date() for day in (first, last)]
    rows = {}
    if (through - began).days > 366 * 5:
        raise ValueError("SSE stock suspension query range is too large")
    with requests.Session() as session:
        session.trust_env = False
        while began <= through:
            ended = min(through, began + timedelta(days=83))
            expected = None
            received = 0
            seen = set()
            for page in range(1, 21):
                response = session.get(
                    STOCK_SOURCE_URL,
                    params={"isPagination": "true", "sqlId": SQL_ID,
                            "pageHelp.pageSize": 100, "pageHelp.pageNo": page,
                            "productCode": code[3:], "keyWords": "",
                            "startStopDate": began.strftime("%Y%m%d"),
                            "endStopDate": ended.strftime("%Y%m%d")},
                    headers={"Referer": STOCK_SOURCE_PAGE, "User-Agent": "Mozilla/5.0"},
                    timeout=(4, 8),
                )
                response.raise_for_status()
                body = response.json()
                if (not isinstance(body, dict) or body.get("actionErrors")
                        or body.get("fieldErrors") or not isinstance(body.get("pageHelp"), dict)):
                    raise ValueError("SSE stock suspension query failed")
                meta = body.get("pageHelp", {})
                total, items = meta.get("total"), body.get("result")
                if (body.get("sqlId") != SQL_ID or type(total) is not int or total < 0
                        or meta.get("pageNo") != page or not isinstance(items, list)
                        or expected is not None and total != expected):
                    raise ValueError("SSE stock suspension response is incomplete")
                expected = total
                for row in items:
                    if not isinstance(row, dict) or row.get("productCode") != code[3:]:
                        raise ValueError("SSE stock suspension identity mismatch")
                    start = _date(row.get("startStopDate"))
                    end = _date(row["endStopDate"]) if row.get("endStopDate") else None
                    if start > ended or end is not None and (end < began or end < start):
                        raise ValueError("SSE stock suspension query coverage mismatch")
                    key = json.dumps(row, sort_keys=True, ensure_ascii=True)
                    if key in seen:
                        raise ValueError("SSE stock suspension pagination repeated a record")
                    seen.add(key)
                    rows[key] = row
                received += len(items)
                if received == total:
                    break
                if not items or received > total or page == 20:
                    raise ValueError("SSE stock suspension pagination is incomplete")
            began = ended + timedelta(days=1)
    return list(rows.values())


def stock_intervals(code, records, start, cutoff):

    slots = {"WH": ("09:15", "15:00"), "930": ("09:30", "10:30"),
             "AM": ("09:15", "11:30"), "PM": ("13:00", "15:00")}
    intervals = set()
    for row in records:
        if not isinstance(row, dict) or row.get("productCode") != code[3:]:
            raise ValueError("SSE stock suspension identity mismatch")
        began = _date(row.get("startStopDate"))
        ended = _date(row["endStopDate"]) if row.get("endStopDate") else None
        if ended is not None and ended < began:
            raise ValueError("SSE stock suspension interval is reversed")
        if row.get("controlType") != "TR" or ended is None:
            continue
        if row.get("type") == "LSTP" and began == ended:
            slot = slots.get(row.get("stopTime"))
        elif row.get("type") == "LXTP" and row.get("stopTime") in ("", "WH"):
            slot = ("09:15", "15:00")
        else:
            slot = None
        if not slot:
            continue
        first, last = [int(datetime.fromisoformat(day.isoformat() + "T" + clock)
                           .replace(tzinfo=CN).timestamp())
                       for day, clock in zip((began, ended), slot)]
        if first <= cutoff and last >= start:
            intervals.add((first, min(last, cutoff)))
    return [list(pair) for pair in sorted(intervals)]


def suspension_evidence(code, start, cutoff, *, cache_root=None):
    if cache_root is None:
        from chanlun import config
        cache_root = config.get_data_path() / "screening"
    if code.startswith("SH.5"):
        fetch, parse = _fetch_fund, fund_intervals
        url, page, prefix = FUND_SOURCE_URL, FUND_SOURCE_PAGE, "fund_suspensions_"
    else:
        fetch, parse = _fetch_stock, stock_intervals
        url, page, prefix = STOCK_SOURCE_URL, STOCK_SOURCE_PAGE, "sse_stock_suspensions_"
    first = datetime.fromtimestamp(start, CN).date().isoformat()
    last = datetime.fromtimestamp(cutoff, CN).date().isoformat()
    path = Path(cache_root) / (prefix + code + ".json")
    data = _read_cache(path, first, cutoff, source_url=url)
    if data is not None and (data.get("symbol") != code or data.get("query_through", "") < last):
        data = None
    if data is not None:
        try:
            intervals = parse(code, data["records"], start, cutoff)
        except (TypeError, ValueError):
            data = None
    if data is None:
        data = {"schema": SCHEMA, "source_url": url, "symbol": code,
                "query_from": first, "query_through": last, "records": fetch(code, first, last),
                "fetched_at": int(time.time())}
        intervals = parse(code, data["records"], start, cutoff)
        _write_cache(path, data)
    evidence = {"schema": SCHEMA, "symbol": code, "source_url": url, "source_page": page,
                "field_mapping_source": FIELD_MAPPING, "checked_through": cutoff, "intervals": intervals}
    return {**evidence, "revision": _digest(evidence)}


MAX_AGE = 90
_lock = Lock()
_inflight = set()
_retry_at = {}


def _root(root=None):
    if root is not None:
        return Path(root)
    from chanlun import config

    return config.get_data_path()


def _read(path, code, day, now):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        digest = data.pop("sha256")
        if (
            digest != _digest(data)
            or data.get("schema") != SCHEMA
            or data.get("symbol") != code
            or data.get("source_url") != FUND_SOURCE_URL
            or data.get("query_through") != day
            or type(data.get("fetched_at")) not in (int, float)
            or not 0 <= now - data["fetched_at"] <= MAX_AGE
            or not isinstance(data.get("records"), list)
        ):
            return None
        return data
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _refresh(root, code, day, key, fetcher):
    try:
        records = fetcher(code, day, day)
        end = int(
            datetime.combine(
                datetime.fromisoformat(day).date(), day_time(23, 59, 59), CN
            ).timestamp()
        )
        fund_intervals(code, records, 0, end)
        data = {
            "schema": SCHEMA,
            "source_url": FUND_SOURCE_URL,
            "symbol": code,
            "query_from": day,
            "query_through": day,
            "records": records,
            "fetched_at": int(time.time()),
        }
        folder = root / "market_status"
        _write_cache(folder / (code + "_" + day + ".json"), data)
    except Exception:
        pass  # 即使状态未知，也须检查价格是否齐全。
    finally:
        with _lock:
            _inflight.discard(key)
            _retry_at[key] = time.monotonic() + 30


def fund_halt(code, observed, *, cutoff=None, root=None, refresh=True):
    if not isinstance(code, str) or not code.startswith("SH.5") or len(code) != 9:
        return None
    observed = observed.astimezone(CN)
    now = observed.timestamp()
    day = observed.date().isoformat()
    root = _root(root)
    dedicated = root / "market_status" / (code + "_" + day + ".json")
    legacy = root / "screening" / ("fund_suspensions_" + code + ".json")
    data = _read(dedicated, code, day, now) or _read(legacy, code, day, now)
    if refresh and (data is None or now - data["fetched_at"] > 45):
        key = (str(root.resolve()), code, day)
        with _lock:
            if (
                key not in _inflight
                and len(_inflight) < 8
                and time.monotonic() >= _retry_at.get(key, 0)
            ):
                _inflight.add(key)
                Thread(
                    target=_refresh,
                    args=(root, code, day, key, _fetch_fund),
                    name="FundSuspensionStatus",
                    daemon=True,
                ).start()
    if data is None:
        return None
    end = int(datetime.combine(observed.date(), day_time(23, 59, 59), CN).timestamp())
    try:
        intervals = fund_intervals(code, data["records"], 0, end)
    except (ValueError, TypeError):
        return None
    for first, last in intervals:
        active = first <= now < last
        waiting = cutoff is not None and first <= cutoff <= last and now >= last
        if active or waiting:
            return {
                "code": code,
                "market": "a",
                "reason": "TRADING_SUSPENDED",
                "from": first,
                "until": last,
                "source_url": FUND_SOURCE_URL,
                "fetched_at": data["fetched_at"],
                "state": "suspended" if active else "awaiting_first_closed_bar",
                "resume_label": datetime.fromtimestamp(last, CN).strftime("%H:%M"),
            }
    return None
