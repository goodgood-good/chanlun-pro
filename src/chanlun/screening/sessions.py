"""使用独立的停牌记录核验状态，缺少行情本身不足以证明停牌。

公共披露feed提供实际的SUSPEND_START_TIME/END_TIME。
PREDICT_RESUME_DATE 是故意不用于豁免未来缺失的K线。
QMT'的对齐 suspendFlag 也标记了不可用的本地历史数据，不能作为独立证据使用。一个可替换的行情缓存被扫描共享。
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

import requests
import pandas as pd

CN = ZoneInfo("Asia/Shanghai")
SOURCE_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SOURCE_PAGE = "https://data.eastmoney.com/tfpxx/"
SCHEMA = "chanlun-screening-suspensions-v1"


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _write_cache(path, data):
    """用独立临时文件发布已验证的停牌记录。缓存写入失败仍可使用当次证据。"""
    from chanlun.persistence.state_snapshot import write_json
    try:
        write_json(path, {**data, "sha256": _digest(data)})
    except OSError:
        pass


def _read_cache(path, start, cutoff, *, source_url=SOURCE_URL):
    try:
        data = json.loads(path.read_bytes())
        digest = data.pop("sha256")
        if (digest == _digest(data) and data["schema"] == SCHEMA
                and data["source_url"] == source_url and data["query_from"] <= start
                and cutoff <= data["fetched_at"] <= time.time()
                and time.time() - data["fetched_at"] < 3600
                and isinstance(data["records"], list)):
            return data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _fetch_records(start):
    records = []
    # 以独立会话读取公开披露，避免继承其他行情源的代理配置。
    with requests.Session() as session:
        session.trust_env = False
        params = {"reportName": "RPT_CUSTOM_SUSPEND_DATA_INTERFACE", "columns": "ALL",
                  "source": "WEB", "client": "WEB", "sortColumns": "SUSPEND_START_DATE",
                  "sortTypes": "-1", "pageSize": 500,
                  "filter": f'(MARKET="全部")(DATETIME=\'{start}\')'}
        pages = None
        for page in range(1, 21):
            response = session.get(SOURCE_URL, params={**params, "pageNumber": page}, timeout=(4, 8))
            response.raise_for_status()
            body = response.json()
            if body.get("success") is not True or not isinstance(body.get("result"), dict):
                raise ValueError("suspension feed did not return a complete result")
            result = body["result"]
            if type(result.get("pages")) is not int or not 1 <= result["pages"] <= 20:
                raise ValueError("suspension feed page count is invalid")
            if pages is not None and pages != result["pages"]:
                raise ValueError("suspension feed changed during pagination")
            pages = result["pages"]
            if not isinstance(result.get("data"), list):
                raise ValueError("suspension feed records are invalid")
            records.extend(result["data"])
            if page == pages:
                return records
    raise ValueError("suspension feed pagination is incomplete")


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("suspension time is missing")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=CN)
    return int(stamp.timestamp())


def _stock_intervals_from_records(code, records, start, cutoff):
    vendor_code = code[3:] + "." + code[:2]
    intervals = set()
    for record in records:
        if not isinstance(record, dict) or record.get("SECUCODE") != vendor_code:
            continue
        began = _timestamp(record.get("SUSPEND_START_TIME"))
        ended = cutoff if record.get("SUSPEND_END_TIME") is None else _timestamp(record["SUSPEND_END_TIME"])
        if ended < began and began <= cutoff:
            raise ValueError("suspension interval ends before it starts")
        if began <= cutoff and ended >= start:
            intervals.add((began, min(ended, cutoff)))
    return [list(pair) for pair in sorted(intervals)]


def suspension_evidence(code: str, start: int, cutoff: int, *, cache_root=None) -> dict:
    """按交易所和证券类型核验停牌区间，记录来源与校验摘要。"""
    if not re.fullmatch(r"(?:SH|SZ|BJ)\.\d{6}", code) or start > cutoff:
        raise ValueError("suspension request identity is invalid")
    if code.startswith(("SH.5", "SH.6", "SH.9")):
        from .sse_suspensions import suspension_evidence as shanghai_evidence
        return shanghai_evidence(code, start, cutoff, cache_root=cache_root)
    if code.startswith(('SZ.00', 'SZ.30')):
        from .szse_stock_suspensions import suspension_evidence as stock_evidence
        return stock_evidence(code, start, cutoff, cache_root=cache_root)
    return latest_suspension_evidence(code, start, cutoff, cache_root=cache_root)


def latest_suspension_evidence(code, start, cutoff, *, cache_root=None):
    """读取缺少交易所历史记录时使用的备用停牌披露。"""
    first = datetime.fromtimestamp(start, CN).date().isoformat()
    if cache_root is None:
        from chanlun import config
        cache_root = config.get_data_path() / "screening"
    path = Path(cache_root) / "suspensions.json"
    data = _read_cache(path, first, cutoff)
    intervals = None
    if data is not None:
        try:
            intervals = _stock_intervals_from_records(code, data["records"], start, cutoff)
        except (ValueError, TypeError):
            # 一个有效的缓存哈希值并不能保证该“目标”的日期是有效的。可以进行刷新操作，同时不必丢弃其他“目标”的相关记录。
            data = None
    if data is None:
        data = {"schema": SCHEMA, "source_url": SOURCE_URL, "query_from": first,
                "records": _fetch_records(first), "fetched_at": int(time.time())}
        # 无效获取的区间不得替换共享缓存。
        intervals = _stock_intervals_from_records(code, data["records"], start, cutoff)
        _write_cache(path, data)
    evidence = {"schema": SCHEMA, "symbol": code, "source_url": SOURCE_URL,
                "source_page": SOURCE_PAGE, "checked_through": cutoff,
                "intervals": intervals}
    return {**evidence, "revision": _digest(evidence)}


def exempt_closes(frame, context, expected):
    """仅消费明确匹配的证据；拒绝任何与交易冲突的证据。"""
    evidence = frame.attrs.get("screening_suspensions")
    if evidence is None:
        return set()
    try:
        from .sse_suspensions import FUND_SOURCE_URL, STOCK_SOURCE_URL as SSE_STOCK_SOURCE_URL
        from .szse_stock_suspensions import SOURCE_URL as SZSE_STOCK_SOURCE_URL
        content = {k: v for k, v in evidence.items() if k != "revision"}
        codes = {context["symbol"]} if "symbol" in context else set(frame.code) if "code" in frame else set()
        if (evidence["schema"] != SCHEMA or evidence["source_url"] not in (
                    SOURCE_URL, FUND_SOURCE_URL, SSE_STOCK_SOURCE_URL, SZSE_STOCK_SOURCE_URL)
                or evidence["source_url"] == FUND_SOURCE_URL and not evidence.get('symbol','').startswith('SH.5')
                or evidence["source_url"] == SSE_STOCK_SOURCE_URL and not evidence.get('symbol','').startswith(('SH.6', 'SH.9'))
                or evidence["source_url"] == SZSE_STOCK_SOURCE_URL and not evidence.get('symbol','').startswith(('SZ.00', 'SZ.30'))
                or codes != {evidence["symbol"]} or evidence["revision"] != _digest(content)
                or type(evidence["checked_through"]) is not int
                or evidence["checked_through"] < context["cutoff"]
                or not isinstance(evidence["intervals"], list)):
            raise ValueError("suspension evidence identity is invalid")
        step = int(context["frequency"][:-1]) * 60
        dates = frame.date.astype(pd.DatetimeTZDtype(unit="ns", tz=CN)).astype("int64").to_numpy() // 1_000_000_000
        volume = frame.volume.to_numpy()
        output = set()
        positive_closes = ordered_expected = None
        for pair in evidence["intervals"]:
            if not isinstance(pair, list) or len(pair) != 2 or any(type(x) is not int for x in pair):
                raise ValueError("suspension evidence interval is invalid")
            first, last = pair
            if first > last or last > evidence["checked_through"]:
                raise ValueError("suspension evidence interval is invalid")
            if len(evidence["intervals"]) == 1:
                # 一个区间直接扫描比排序两个历史数据更便宜。保持常见情况免于初始化开销。
                if ((dates - step >= first) & (dates <= last) & (volume > 0)).any():
                    raise ValueError("suspension record conflicts with recorded trades")
                output.update(at for at in expected if first <= at - step and at <= last)
                continue
            if positive_closes is None:
                positive_closes = dates[volume > 0]
                positive_closes.sort()
            lower = first + step
            position = bisect_left(positive_closes, lower)
            if position < len(positive_closes) and positive_closes[position] <= last:
                raise ValueError("suspension record conflicts with recorded trades")
            if ordered_expected is None:
                ordered_expected = sorted(expected)
            # 每个K线必须完全处于停牌区间内。重用有序时钟而非每条记录都扫描每个K线。
            output.update(ordered_expected[bisect_left(ordered_expected, lower):bisect_right(ordered_expected, last)])
        return output
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("suspension evidence is invalid") from exc
