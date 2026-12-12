"""识别标的和交易时段，校验各市场行情的覆盖范围及收盘质量。"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, time
from functools import lru_cache
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from chanlun.exchange.trading_session import official_trading_session_evidence
from chanlun.market import Market
from chanlun.screening import MarketDataContractError
from chanlun.screening.sessions import exempt_closes


_validation_scope = ContextVar("screening_validation_cache", default=None)
_MAX_VALIDATIONS = 16


@contextmanager
def validation_scope():
    token = _validation_scope.set(OrderedDict())
    try:
        yield
    finally:
        _validation_scope.reset(token)


def _frame_validation(frame, context):
    """每次入口核对内容。同一次质量检查共用基础校验和缺口检查的输入摘要。"""
    cache = _validation_scope.get()
    if cache is None or frame is None or frame.empty:
        return {"errors": _frame_errors(frame, context)}
    try:
        metadata = json.dumps({"context": context, "attrs": frame.attrs, "columns": list(frame.columns),
                               "dtypes": [str(dtype) for dtype in frame.dtypes]},
                              sort_keys=True, allow_nan=False).encode()
        digest = hashlib.sha256(metadata)
        digest.update(pd.util.hash_pandas_object(frame, index=False).values.tobytes())
        key = digest.digest()
    except (TypeError, ValueError, OverflowError):
        return {"errors": _frame_errors(frame, context)}
    if key in cache:
        cache.move_to_end(key)
    else:
        cache[key] = {"errors": _frame_errors(frame, context)}
        if len(cache) > _MAX_VALIDATIONS:
            cache.popitem(last=False)
    return cache[key]


CN = ZoneInfo("Asia/Shanghai")


FREQUENCIES = ("1m", "5m", "30m")


def bar_session_date(stamp, zone):
    """按收盘时刻的前一秒确定交易日，全天交易的午夜收盘归入前一日。"""
    return datetime.fromtimestamp(stamp - 1, zone).date()


def trading_context(observed_at: datetime, frequency: str, recent_sessions=5,
                    max_anchor_sessions=20) -> dict:
    """使用已验证的交易所日历；绝不要将周末时间视为交易时间。"""
    if frequency not in FREQUENCIES:
        raise ValueError("unsupported screening frequency")
    if observed_at.tzinfo is None:
        raise ValueError("screening observation time must be timezone-aware")
    now = observed_at.astimezone(CN)
    evidence = official_trading_session_evidence(session=now.date(), observed_at=now)
    if evidence is None:
        raise ValueError("当前日期超出已验证交易日历范围")
    days = list(evidence["calendar_document"]["trading_days"])
    coverage_start = evidence["calendar_document"]["coverage_start"]
    sources = [evidence["source_document"]["source_url"]]
    year = now.year - 1
    while year >= 2000:
        previous = official_trading_session_evidence(session=datetime(year, 12, 31).date(), observed_at=now)
        if previous is None:
            break
        days = previous["calendar_document"]["trading_days"] + days
        coverage_start = previous["calendar_document"]["coverage_start"]
        sources.insert(0, previous["source_document"]["source_url"])
        year -= 1
    today = now.date().isoformat()
    usable = [d for d in days if d <= today]
    lookback = max(25, max_anchor_sessions + 2)
    closes = _calendar_closes(tuple(usable[-lookback:]), int(frequency[:-1]), int(now.timestamp()) // 60 * 60)
    if not closes:
        raise ValueError("交易日历内没有已收盘 K 线")
    cutoff = closes[-1]
    last_day = datetime.fromtimestamp(cutoff, CN).date().isoformat()
    usable = [d for d in usable if d <= last_day]
    if len(usable) < max(recent_sessions, max_anchor_sessions):
        raise ValueError("已验证日历不足以覆盖所选回看窗口")
    return {
        "frequency": frequency, "cutoff": cutoff,
        "recent_from": usable[-recent_sessions],
        "anchor_from": usable[-max_anchor_sessions],
        "history_from": usable[-min(len(usable), lookback)],
        "trading_days": usable, "expected_closes": list(closes),
        "calendar_source": evidence["source_document"]["source_url"],
        "calendar_sources": sources, "calendar_coverage_start": coverage_start,
    }


@lru_cache(maxsize=16)
def _calendar_closes(days: tuple[str, ...], step: int, cutoff: int) -> tuple[int, ...]:
    offsets = tuple((base + offset) * 60 for base in (570, 780) for offset in range(step, 121, step))
    return tuple(stamp for day in days
                 for midnight in (int(datetime.fromisoformat(day).replace(tzinfo=CN).timestamp()),)
                 for offset in offsets if (stamp := midnight + offset) <= cutoff)


def expected_closes_between(context: dict, start: int) -> set[int]:
    """生成实际依赖的验证收盘价，即使在UI窗口之前。"""
    if "session_periods" in context:
        if start < context["session_periods"][0][0]:
            raise ValueError("calendar does not cover dependency start")
        step = int(context["frequency"][:-1]) * 60
        # 两年的交易日历可能包含上百万根分钟线。只展开覆盖行情起点及之后的时段。
        return {stamp for opening, closing in context["session_periods"] if closing >= start
                for stamp in range(opening + step, closing + 1, step) if stamp >= start}
    first_day = datetime.fromtimestamp(start, CN).date().isoformat()
    if first_day < context.get("calendar_coverage_start", context["trading_days"][0]):
        raise ValueError("calendar does not cover dependency start")
    days = context["trading_days"]
    closes = _calendar_closes(tuple(days[bisect_left(days, first_day):]), int(context["frequency"][:-1]), context["cutoff"])
    return set(closes[bisect_left(closes, start):])


def frame_gaps(frame: pd.DataFrame, context: dict, start: int, *, raw=False) -> list[int]:
    present = set() if frame is None or frame.empty else set(
        frame.date.dt.as_unit("s").astype("int64"))
    expected = expected_closes_between(context, start)
    exempt = set() if raw or frame is None or frame.empty or "session_periods" in context else exempt_closes(frame, context, expected)
    return sorted(expected - present - exempt)


def validate_frame(frame: pd.DataFrame, context: dict) -> list[str]:
    return _frame_validation(frame, context)["errors"].copy()


def frame_quality(frame: pd.DataFrame, context: dict) -> dict:
    """校验行情和覆盖范围，每次返回调用方可独立修改的结果。"""
    record = _frame_validation(frame, context)
    if "quality" in record:
        return deepcopy(record["quality"])
    result = _frame_quality(frame, context, record["errors"].copy())
    if _validation_scope.get() is not None:
        record["quality"] = deepcopy(result)
    return result


def _frame_quality(frame, context, errors):
    result = {"errors": errors, "status": "unusable" if errors else "complete", "missing_bars": 0}
    if errors:
        return result
    start = int(frame.date.iloc[0].timestamp())
    result["checked_from"] = start
    result["checked_through"] = context["cutoff"]
    try:
        missing = frame_gaps(frame, context, start)
    except ValueError as exc:
        reason = "CALENDAR_COVERAGE_UNKNOWN" if "calendar" in str(exc) else "INVALID_SESSION_EVIDENCE"
        result.update(status="unknown", errors=[reason], detail=str(exc))
        return result
    if missing:
        result.update(status="unknown", errors=["DATA_GAPS"], missing_bars=len(missing), first_missing_at=missing[0])
    if frame.attrs.get("screening_suspensions"):
        result["suspension_evidence"] = frame.attrs["screening_suspensions"]
    if frame.attrs.get("_screening_session_error"):
        result["suspension_check_error"] = frame.attrs["_screening_session_error"]
    return result


def _frame_errors(frame: pd.DataFrame, context: dict) -> list[str]:
    if frame is None or frame.empty:
        return ["STALE_DATA"]
    if frame.attrs.get("qmt_listing_history_conflict") is True:
        return ["LISTING_METADATA_CONFLICT"]
    if frame.attrs.get('_screening_closing_refresh_error') is True:
        return ['CLOSING_BAR_UNVERIFIED']
    required = {"date", "open", "high", "low", "close", "volume"}
    if not frame.columns.is_unique or not required.issubset(frame.columns):
        return ["INVALID_BARS"]
    if "symbol" in context and "code" in frame and set(frame.code) != {context["symbol"]}:
        return ["INVALID_BARS"]
    dates = frame.date
    if (not isinstance(dates.dtype, pd.DatetimeTZDtype) or dates.isna().any()
            or dates.duplicated().any() or not dates.is_monotonic_increasing):
        return ["INVALID_BARS"]
    try:
        # 开收盘都应位于最低价与最高价之间。保留列类型做比较，避免大整数转浮点后丢失一档。
        opening, high, low, close, volume = (frame[k].to_numpy() for k in ("open", "high", "low", "close", "volume"))
        if (not all(np.isfinite(a.astype(float, copy=False)).all() for a in (opening, high, low, close, volume))
                or (low <= 0).any() or (volume < 0).any()
                or (opening > high).any() or (opening < low).any()
                or (close > high).any() or (close < low).any()):
            return ["INVALID_BARS"]
    except (TypeError, ValueError, OverflowError):
        return ["INVALID_BARS"]
    reasons = []
    # 保留原始时间精度，按本地时钟检查整分钟对齐和交易日归属。
    zone = ZoneInfo(context.get("session_timezone", "Asia/Shanghai"))
    local = dates.dt.tz_convert(zone).dt.tz_localize(None).to_numpy()
    minutes = local.astype("datetime64[m]")
    minute = minutes.astype("int64") % 1440
    step = int(context["frequency"][:-1])
    valid_day = True
    if "session_periods" in context:
        stamps = dates.dt.as_unit("s").astype("int64")
        aligned = _session_mask(stamps, context["session_periods"], step * 60).to_numpy()
    else:
        aligned = (((minute > 570) & (minute <= 690) & ((minute - 570) % step == 0))
                   | ((minute > 780) & (minute <= 900) & ((minute - 780) % step == 0)))
        days = set(context["trading_days"])
        coverage = context.get("calendar_coverage_start", context["trading_days"][0])
        observed = np.unique(minutes.astype("datetime64[D]")).astype(str)
        valid_day = all(day < coverage or day in days for day in observed)
    # QMT 一分钟行情允许独立的集合竞价记录。
    if context["frequency"] == "1m" and frame.attrs.get("price_basis_provider") == "qmt":
        aligned = aligned | (minute == 565) | (minute == 570)
    if not valid_day or not aligned.all() or (local != minutes).any():
        reasons.append("INVALID_SESSION")
    if int(dates.iloc[-1].timestamp()) != context["cutoff"]:
        reasons.append("STALE_DATA")
    if len(frame) < 200:
        reasons.append("INSUFFICIENT_HISTORY")
    cutoff = datetime.fromtimestamp(context["cutoff"], zone)
    session_start = datetime.combine(bar_session_date(context["cutoff"], zone), time.min, zone)
    first, last = dates.searchsorted([session_start, cutoff], side="right")
    if not (volume[first:last] > 0).any():
        reasons.append("NO_VOLUME")
    return reasons


def validate_symbol(market, code):
    return (market in {m.value for m in Market} and isinstance(code, str)
            and 0 < len(code) <= 80 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", code) is not None
            and ".." not in code)


def storage_symbol(code, market="a"):
    if not validate_symbol(market, code):
        raise ValueError("标的代码或市场不合法")
    if market == "a" and re.fullmatch(r"(?:SH|SZ|BJ)\.\d{6}", code):
        return code
    return market + "_" + hashlib.sha256(code.encode()).hexdigest()[:32]


def watchlist_symbols(groups=None):
    from chanlun.zixuan import ZiXuan
    watch = ZiXuan("a")
    available = set(watch.zx_names)
    requested = set(groups) if groups is not None else available
    if requested - available:
        raise ValueError('所选自选分组已不存在，请刷新分组后重试')
    found = {}
    for members in watch.stocks_by_group(requested).values():
        for row in members:
            market, code = row["market"], row["code"]
            if not validate_symbol(market, code):
                raise ValueError(f"关注组标的无效：{market}:{code}")
            found[(market, code)] = {"market": market, "code": code, "name": row["name"], "origin": "watchlist"}
    return list(found.values())


def holding_symbols():
    """显式手动持仓，与全体组关注列表分开保存。"""
    from chanlun.zixuan import MANUAL_HOLDING_ZX_GROUP
    from chanlun.persistence.db import db
    # 读取持仓时不得创建缺失的默认组。通知依赖读取可以在调用者释放预算后完成。
    stocks = db.zx_get_global_group_stocks(MANUAL_HOLDING_ZX_GROUP)
    rows, seen = [], set()
    for stock in stocks:
        identity = stock.market, stock.stock_code
        if identity not in seen:
            seen.add(identity)
            rows.append({"market": stock.market, "code": stock.stock_code, "name": stock.stock_name})
    if any(not validate_symbol(row["market"], row["code"]) for row in rows):
        raise ValueError("持仓分组包含无效标的")
    return [{"market": row["market"], "code": row["code"], "name": row["name"], "origin": "watchlist"}
            for row in rows]


@lru_cache(maxsize=16)
def _calendar(name, year):
    import exchange_calendars as xcals
    return xcals.get_calendar(name, start=f"{year-2}-01-01", end=f"{year+1}-12-31")


def _calendar_name(market, code):
    name = {"us": "XNYS", "hk": "XHKG", "currency": "24/7", "currency_spot": "24/7"}.get(market)
    # 一个市场前缀不会验证产品的交易时段。通用的CMES日历包含GC/CL暂停的时间段；目前尚无NY/FX合约在此被认证。请将这些符号保持为诊断用途，
    # 而非设定截止时间。
    if name is None:
        raise MarketDataContractError("SESSION_CALENDAR_UNAVAILABLE", f"{market}:{code} 尚无已配置的标的交易时段，保留在诊断中")
    return name


def _observation_minute(observed_at, frequency):
    if frequency not in FREQUENCIES:
        raise ValueError("unsupported screening frequency")
    if observed_at.tzinfo is None:
        raise ValueError("screening observation time must be timezone-aware")
    return int(observed_at.timestamp()) // 60 * 60


def market_context(market, code, observed_at, frequency, recent_sessions=5, max_anchor_sessions=20, *, completed_session=False):
    """重用日历计算，返回独立的符号元数据。

    XNYS/XHKG日历包含DST、突破、节假日和短会期。支持的K线及会期边界对齐整分钟，因此每分钟观测内的秒数无法改变已完成K线的截止时刻。
    """
    minute = _observation_minute(observed_at, frequency)
    if (type(recent_sessions) is not int or recent_sessions < 1
            or type(max_anchor_sessions) is not int or max_anchor_sessions < 1):
        raise ValueError("session windows must be positive integers")
    template = _market_context(_calendar_name(market, code), minute, frequency,
                               recent_sessions, max_anchor_sessions, completed_session)
    # 切勿将缓存过的列表暴露给目标 worker 或证据读取器。
    return {**template, "market": market, "symbol": code,
            "trading_days": list(template["trading_days"]),
            "session_periods": list(template["session_periods"])}


@lru_cache(maxsize=256)
def _market_context(name, minute, frequency, recent_sessions, max_anchor_sessions, completed_session):
    now = pd.Timestamp(minute, unit="s", tz=CN)
    calendar = _calendar(name, now.year)
    schedule = calendar.schedule.loc[(now - pd.Timedelta(days=730)).date():now.date()]
    if completed_session and name != "24/7":
        closed_sessions = schedule.loc[schedule["close"] <= now]
        if closed_sessions.empty:
            raise ValueError("SESSION_CALENDAR_UNAVAILABLE: 尚无完整收盘的交易日")
        now = closed_sessions["close"].iloc[-1]
        schedule = closed_sessions
    periods, sessions = [], []
    step = int(frequency[:-1]) * 60
    observed = int(now.timestamp())
    columns = ["open", "close", "break_start", "break_end"]
    for session, opening, closing, pause, resume in schedule[columns].itertuples(name=None):
        if opening >= now:
            continue
        label = session.date().isoformat()
        ranges = ((opening, pause), (resume, closing)) if pd.notna(pause) else ((opening, closing),)
        for start, end in ranges:
            start, end = int(start.timestamp()), min(int(end.timestamp()), observed)
            if end >= start + step:
                periods.append((start, end - (end - start) % step))
                if not sessions or sessions[-1] != label:
                    sessions.append(label)
    if not periods or len(sessions) < max(recent_sessions, max_anchor_sessions):
        raise ValueError("SESSION_CALENDAR_UNAVAILABLE: 交易日历不足")
    cutoff = periods[-1][1]
    return {"frequency": frequency, "cutoff": cutoff,
            "recent_from": sessions[-recent_sessions], "anchor_from": sessions[-max_anchor_sessions],
            "history_from": sessions[-min(len(sessions), max(25, max_anchor_sessions+2))],
            "trading_days": tuple(sessions), "calendar_source": f"exchange_calendars:{name}",
            "calendar_coverage_start": sessions[0], "session_periods": tuple(periods),
            "session_timezone": str(calendar.tz), "session_calendar": name}


@lru_cache(maxsize=128)
def _a_cutoff(minute, frequency):
    return trading_context(datetime.fromtimestamp(minute, CN), frequency, 1, 1)["cutoff"]


def closed_bar_cutoff(market, code, observed_at, frequency):
    """返回仅经验证的时钟，不复制历史上下文。"""
    minute = _observation_minute(observed_at, frequency)
    if market == "a":
        return _a_cutoff(minute, frequency)
    return _market_context(_calendar_name(market, code), minute, frequency, 1, 1, False)["cutoff"]


def _session_mask(stamps, periods, step):
    """标出落在交易时段内、并且对齐当前周期收盘时间的 K 线。"""
    ranges = np.asarray(periods)
    if (ranges.ndim == 2 and len(ranges) and ranges.shape[1] == 2 and ranges.dtype.kind == 'i'
            and np.all(ranges[:, 1] >= ranges[:, 0])
            and np.all(ranges[1:, 0] > ranges[:-1, 0])
            and np.all(ranges[1:, 0] >= ranges[:-1, 1])):
        values = stamps.to_numpy()
        # 相邻交易时段共用边界时，这根已收盘的 K 线归入前一时段。
        indices = np.searchsorted(ranges[:, 0], values, side='left') - 1
        chosen = ranges[np.maximum(indices, 0)]
        return pd.Series((indices >= 0) & (values <= chosen[:, 1])
                         & ((values - chosen[:, 0]) % step == 0), index=stamps.index)
    # 时段有重叠、乱序或采用非整数边界时，合并各时段的匹配结果。
    mask = pd.Series(False, index=stamps.index)
    for start, finish in periods:
        mask |= (stamps > start) & (stamps <= finish) & ((stamps-start) % step == 0)
    return mask


def expired_foreign_symbols(stocks, settings, contexts, request, now):
    """在本批次的“截止时间”到来时，所有已关闭的外国会话将无法产生任何实时警报。"""
    from chanlun.screening import NOTIFICATION_LIFETIME, enabled

    cutoff = (contexts.get('5m') or {}).get('cutoff')
    if (settings.get('scope') != 'all_a_watchlist' or not enabled(settings)
            or request.get('worker_runtime') is not None or type(cutoff) is not int
            or not cutoff <= now < cutoff + NOTIFICATION_LIFETIME):
        return set(), 0
    if not isinstance(request.get('observed_at'), str):
        return set(), 0
    observed = datetime.fromisoformat(request['observed_at'])
    foreign = {(s['market'], s['code'], tuple(s.get('_monitor_periods', settings['frequencies'])))
               for s in stocks if s.get('market', 'a') != 'a'}
    expired = set()
    for market, code, periods in foreign:
        try:
            last = max(closed_bar_cutoff(market, code, observed, period) for period in periods)
        except (OSError, ValueError):
            continue  # 未验证的会话保持普通诊断路径。
        if last + NOTIFICATION_LIFETIME <= now:
            expired.add((market, code, periods))
    return expired, cutoff + NOTIFICATION_LIFETIME


def external_frame(code, frequency, context):
    from chanlun.exchange.quote_capacity import release_worker_quote_resources
    try:
        return _external_frame(code, frequency, context)
    except Exception as exc:
        from chanlun.exchange.quote_capacity import QuoteConnectionBusy,QuoteConnectionCancelled
        from chanlun.exchange.longbridge_history_limit import LongbridgeHistoryBusy
        from chanlun.exchange.usmart_rate_limit import USmartRateLimitTimeout,USmartRateLimitCancelled
        from chanlun.exchange.errors import SourcePreparationPending
        if isinstance(exc,(QuoteConnectionBusy,QuoteConnectionCancelled,LongbridgeHistoryBusy,
                           USmartRateLimitTimeout,USmartRateLimitCancelled)):
            raise SourcePreparationPending({'progress_token':type(exc).__name__,
                'retry_after':getattr(exc,'retry_after',3)},code=getattr(exc,'code','quote_request_cancelled')) from exc
        raise
    finally:
        # 行情数据帧当前为本地。在结构计算前返回远程连接槽，以便可重用 CPU 工作进程不保留套接字。
        release_worker_quote_resources()


def _external_frame(code, frequency, context):
    from chanlun.exchange import get_exchange
    from chanlun.exchange.kline_completion import drop_unclosed_last_bar, normalize_completed_bar_labels
    exchange = get_exchange(Market(context["market"]))
    if getattr(exchange, "screening_time_contract_verified", None) is False:
        raise MarketDataContractError("BAR_TIME_LABEL_UNAVAILABLE", "行情源尚未核实分钟K线时间口径，暂不请求结构计算行情")
    end = datetime.fromtimestamp(context["cutoff"], CN)
    query = {"end_date": end.isoformat(), "args": {"timeout": 20}}
    if context['market']=='us':
        query['args']['_screening_completed']=True
        if context.get('_history_provider') in {'longbridge','usmart'}:
            query['args']['_history_provider']=context['_history_provider']
    if context.get('history_from'):
        from chanlun.exchange._lookback import get_lookback_timedelta
        required = pd.Timestamp(context['history_from'], tz=context.get('session_timezone', CN))
        default_start = end - get_lookback_timedelta(frequency, market=context['market'])
        if required < default_start:
            # 父级走势的末段区间可能早于默认行情窗口。传入实际起点并取消适配器的默认回看截断，返回的数据仍须通过交易日历和质量核验，缺失的更早行情保留为缺失。
            query.update(start_date=required.isoformat())
            query['args']['allow_long_history'] = True
    frame = exchange.klines(code, frequency, **query)
    if frame is None or frame.empty:
        raise ValueError("行情源没有返回 K 线，请检查连接或数据权限")
    declared = frame.attrs.get("bar_time_label", getattr(exchange, "kline_time_label", None))
    if declared not in {"start", "end"}:
        raise MarketDataContractError("BAR_TIME_LABEL_UNAVAILABLE", "行情源未声明分钟 K 线起止时间口径")
    frame = drop_unclosed_last_bar(frame, frequency, time_label=declared, as_of=end)
    frame = normalize_completed_bar_labels(frame, frequency, time_label=declared).copy()
    frame.attrs.update(screening_market=context["market"], bar_time_label="end")
    if isinstance(frame.date.dtype, pd.DatetimeTZDtype):
        # 仅扫描常规的K线数据。非常规的K线数据无法被自动导入到常规的“交易日历”中，而缺失的常规K线数据则会被视为错误。
        stamps = frame.date.dt.as_unit("s").astype("int64")
        step = int(frequency[:-1]) * 60
        mask = _session_mask(stamps, context['session_periods'], step)
        frame = frame.loc[mask].copy()
    return frame
