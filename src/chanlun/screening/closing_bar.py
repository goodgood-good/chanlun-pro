"""核验原始行情末端确已收盘，只有输入完全一致时才复用核验结果。"""

from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache, wraps
import math
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import time
from uuid import uuid4

import pandas as pd

from .cache import input_fingerprint
from chanlun.screening.markets import CN, frame_quality, validate_frame


_root = ContextVar("completed_input_root", default=None)
SCHEMA = "qmt-verified-completed-input-v1"


def completed_input_scope(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        cache_root = kwargs.get("cache_root")
        token = _root.set(Path(cache_root) / "completed_inputs" if cache_root else None)
        try:
            return function(*args, **kwargs)
        finally:
            _root.reset(token)

    return wrapped


@lru_cache(maxsize=1)
def _contract():
    exchange = Path(__file__).resolve().parents[1] / "exchange"
    digest = hashlib.sha256()
    for path in [
        Path(__file__),
        *(
            exchange / name
            for name in (
                "exchange_qmt.py",
                "qmt_aggregate.py",
                "qmt_time_contract.py",
                "qmt_listing.py",
                "kline_precision.py",
                "price_basis.py",
            )
        ),
    ]:
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _receipt_path(code, frequency):
    from .markets import storage_symbol

    root = _root.get()
    return root / f"{storage_symbol(code)}_{frequency}.json" if root else None


def _key(frame, code, frequency, cutoff):
    day = datetime.fromtimestamp(cutoff, CN).date()
    window = frame.loc[frame.date.dt.tz_convert(CN).dt.date == day]
    return input_fingerprint(window, code, frequency)


def prepared_content_key(frame, code, frequency, cutoff):
    """比较生产者和消费者值，与历史长度无关。"""
    day = datetime.fromtimestamp(cutoff, CN).date()
    window = frame.loc[frame.date.dt.tz_convert(CN).dt.date == day].copy(deep=False)
    window.attrs = {
        key: frame.attrs.get(key)
        for key in (
            "price_basis_provider",
            "price_basis_revision",
            "structure_price_quantum",
        )
    }
    return input_fingerprint(window, code, frequency)


def _verified(path, key, cutoff):
    if path is None:
        return False
    try:
        wrapper = json.loads(path.read_text(encoding="utf-8"))
        raw = wrapper["payload"].encode("utf-8")
        if hashlib.sha256(raw).hexdigest() != wrapper["sha256"]:
            return False
        proof = json.loads(raw)
        return (
            proof["schema"] == SCHEMA
            and proof["contract"] == _contract()
            and proof["key"] == key
            and proof["cutoff"] == cutoff
            and cutoff <= proof["checked_at"] <= time.time()
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def preparation_needed(cache_root, code, frequency, cutoff):
    """判断是否需要预取回执；消费时再次核对实际行情摘要。"""
    from .markets import storage_symbol

    path = (
        Path(cache_root)
        / "completed_inputs"
        / f"{storage_symbol(code)}_{frequency}.json"
    )
    try:
        wrapper = json.loads(path.read_text(encoding="utf-8"))
        raw = wrapper["payload"].encode("utf-8")
        proof = json.loads(raw)
        return not (
            hashlib.sha256(raw).hexdigest() == wrapper["sha256"]
            and proof["schema"] == SCHEMA
            and proof["contract"] == _contract()
            and proof["cutoff"] == cutoff
            and cutoff <= proof["checked_at"] <= time.time()
        )
    except (OSError, ValueError, KeyError, TypeError):
        return True


def _remember(path, frame, code, frequency, cutoff):
    if path is None or time.time() < cutoff:
        return
    raw = json.dumps(
        {
            "schema": SCHEMA,
            "contract": _contract(),
            "key": _key(frame, code, frequency, cutoff),
            "cutoff": cutoff,
            "checked_at": time.time(),
        },
        sort_keys=True,
    )
    temporary = path.with_suffix(f".{os.getpid()}.{uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(
                {"payload": raw, "sha256": hashlib.sha256(raw.encode()).hexdigest()}
            ),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError:
        pass
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _eligible(frame, frequency, context):
    return (
        frequency in {"5m", "30m"}
        and context.get("market", "a") == "a"
        and frame is not None
        and not frame.empty
        and frame.attrs.get("price_basis_provider") == "qmt"
    )


def record_download(frame, code, frequency, context):
    """重用 gap/stale-input 已经发起的历史请求进行修复。"""
    if (
        _eligible(frame, frequency, context)
        and not frame_quality(frame, context)["errors"]
    ):
        _remember(
            _receipt_path(code, frequency), frame, code, frequency, context["cutoff"]
        )
    return frame


def verify_completed_input(exchange, frame, code, frequency, context, *, start, end):
    """刷新仅截止日，保留完整前期历史。

    仅凭一个接近的标签并不能证明缓存中的蜡烛图已经最终确定。无论是零交易量还是正交易量，都无法证明缓存中的数据是未经检查的。
    收据记录了具体的日期、价格基准以及数据来源。
    """
    if (
        not _eligible(frame, frequency, context)
        or frame_quality(frame, context)["errors"]
    ):
        return frame, False
    cutoff = context["cutoff"]
    path = _receipt_path(code, frequency)
    if _verified(path, _key(frame, code, frequency, cutoff), cutoff):
        return frame, False
    prepared = context.get("_screening_tail_prepared") or {}
    if (
        prepared.get("schema") == SCHEMA
        and prepared.get("contract") == _contract()
        and prepared.get("code") == code
        and prepared.get("frequency") == frequency
        and prepared.get("cutoff") == cutoff
        and cutoff <= prepared.get("checked_at", 0) <= time.time()
        and prepared.get("input_key")
        == prepared_content_key(frame, code, frequency, cutoff)
        and not any(
            datetime.fromtimestamp(bar["closed_at"], CN).date()
            == datetime.fromtimestamp(cutoff, CN).date()
            for bar in frame.attrs.get("history_repair", {}).get("bars", [])
        )
    ):
        _remember(path, frame, code, frequency, cutoff)
        return frame, False
    closed = datetime.fromtimestamp(cutoff, CN)
    failed = frame.copy()
    failed.attrs["_screening_closing_refresh_error"] = True
    if time.time() < cutoff:
        return failed, True
    day = closed.date()
    try:
        native = getattr(type(exchange), "download_completed_window", None)
        if callable(native):
            if (
                exchange.download_completed_window(
                    [code],
                    "1m" if frequency == "1m" else "5m",
                    closed.strftime("%Y%m%d000000"),
                    closed.strftime("%Y%m%d%H%M%S"),
                )
                is not True
            ):
                return failed, True
        tail = exchange.klines(
            code,
            frequency,
            start_date=closed.strftime("%Y%m%d"),
            end_date=end,
            args={
                "exact_end": True,
                "local_only": True,
                **(
                    {"skip_download": True}
                    if callable(native)
                    else {"download_start_date": closed.strftime("%Y%m%d")}
                ),
            },
        )
        if tail is None or tail.empty or set(tail.columns) != set(frame.columns):
            return failed, True
        if "code" in tail and set(tail.code) != {code}:
            return failed, True
        if any(
            reason != "INSUFFICIENT_HISTORY" for reason in validate_frame(tail, context)
        ):
            return failed, True
        if not (tail.date.dt.tz_convert(CN).dt.date == day).all():
            return failed, True
        same_basis = all(
            tail.attrs.get(key) == frame.attrs.get(key)
            for key in ("price_basis_revision", "structure_price_quantum")
        )
        if not same_basis:
            merged = exchange.klines(
                code,
                frequency,
                start_date=start,
                end_date=end,
                args={"exact_end": True, "skip_download": True, "local_only": True},
            )
        else:
            prefix = frame.loc[frame.date.dt.tz_convert(CN).dt.date < day]
            tail = tail.copy()
            tail["date"] = tail.date.astype(frame.date.dtype)
            merged = pd.concat([prefix, tail], ignore_index=True)
            merged.attrs = dict(frame.attrs)
        if merged is None or frame_quality(merged, context)["errors"]:
            return failed, True
        merged.attrs["_screening_closing_refresh"] = {
            "source": "native_qmt",
            "closed_at": cutoff,
            "download_start": closed.strftime("%Y%m%d"),
            "before_close": float(frame.close.iloc[-1]),
            "before_volume": float(frame.volume.iloc[-1]),
            "after_close": float(merged.close.iloc[-1]),
            "after_volume": float(merged.volume.iloc[-1]),
        }
        _remember(path, merged, code, frequency, cutoff)
        return merged, True
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        return failed, True


def snapshot_provenance(frame):
    """保持仅限于此回放中可见的K线的衍生证据。"""
    report = frame.attrs.get('history_repair') or {}
    if not report.get('filled_bars') or frame.empty:
        return None
    cutoff = int(frame.date.iloc[-1].timestamp())
    bars = [bar for bar in report.get('bars', []) if bar['closed_at'] <= cutoff]
    if not bars:
        return None
    return deepcopy({**{key: report[key] for key in (
        'method', 'source_frequency', 'aggregation', 'native_equivalence') if key in report},
        'filled_bars': len(bars), 'bars': bars})


def fill_closed_gaps(frame, finer, missing, *, code, frequency):
    """保持现有K线；从不插值价格或虚构缺失的分钟数据。"""
    if (frame is None or frame.empty or frequency not in {'5m', '30m'}
            or not code.startswith(('SH.', 'SZ.', 'BJ.'))):
        return frame
    targets = sorted(set(int(stamp) for stamp in missing))
    if not targets:
        return frame
    result = frame.copy()
    report = {'method': 'complete_local_1m', 'source_frequency': '1m',
              'aggregation': 'reported_minute_ohlcv', 'native_equivalence': 'not_assumed',
              'requested_bars': len(targets), 'filled_bars': 0, 'remaining_bars': len(targets), 'bars': []}
    result.attrs['history_repair'] = report
    if finer is None or finer.empty:
        report['reason'] = 'MINUTE_HISTORY_UNAVAILABLE'
        return result
    for field in ('price_basis_revision', 'structure_price_quantum'):
        if not frame.attrs.get(field) or str(frame.attrs[field]) != str(finer.attrs.get(field)):
            report['reason'] = 'MINUTE_PRICE_BASIS_MISMATCH'
            return result
    if ('code' not in finer or set(finer.code) != {code}
            or finer.date.duplicated().any() or not finer.date.is_monotonic_increasing):
        report['reason'] = 'MINUTE_IDENTITY_OR_CLOCK_INVALID'
        return result
    step = int(frequency[:-1])
    available = {int(row.date.timestamp()): row for row in finer.itertuples(index=False)}
    existing = {int(t.timestamp()) for t in frame.date}
    additions = []
    for end in targets:
        if end in existing:
            continue
        closed = datetime.fromtimestamp(end, CN)
        if not frame.date.iloc[0] <= closed <= frame.date.iloc[-1]:
            continue
        left = closed - timedelta(minutes=step)
        # 仅真实对齐交易时段的A股K线可合成。
        base = 570 if 570 < closed.hour * 60 + closed.minute <= 690 else 780
        offset = closed.hour * 60 + closed.minute - base
        if not 0 < offset <= 120 or offset % step or closed.second:
            continue
        clocks = list(range(end - step * 60 + 60, end + 1, 60))
        if (left.hour, left.minute) == (9, 30):
            clocks.insert(0, end - step * 60)
        if any(stamp not in available for stamp in clocks):
            continue
        rows = [available[stamp] for stamp in clocks]
        if any(not all(math.isfinite(float(getattr(row, name))) for name in ('open', 'high', 'low', 'close', 'volume'))
               or row.low <= 0 or row.volume < 0 or not row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high
               for row in rows):
            continue
        candle = {'code': code, 'date': closed, 'open': rows[0].open,
                  'high': max(row.high for row in rows), 'low': min(row.low for row in rows),
                  'close': rows[-1].close, 'volume': sum(row.volume for row in rows)}
        if 'amount' in frame:
            if 'amount' not in finer:
                continue
            candle['amount'] = sum(row.amount for row in rows)
        if set(frame.columns) - set(candle):
            continue
        additions.append(candle)
        source = [[stamp, *(float(getattr(row, name)) for name in ('open', 'high', 'low', 'close', 'volume'))]
                  for stamp, row in zip(clocks, rows)]
        report['bars'].append({'closed_at': end, 'source_from': clocks[0], 'source_bars': len(rows),
                               'source_sha256': hashlib.sha256(json.dumps(source, separators=(',', ':')).encode()).hexdigest()})
    if additions:
        attrs = dict(result.attrs)
        inserted = pd.DataFrame(additions)[frame.columns]
        inserted['date'] = inserted.date.astype(frame.date.dtype)
        result = pd.concat([result, inserted], ignore_index=True).sort_values('date').reset_index(drop=True)
        result.attrs = attrs
    report.update(filled_bars=len(additions), remaining_bars=len(targets) - len(additions),
                  reason='COMPLETE' if len(additions) == len(targets) else 'MINUTE_HISTORY_INCOMPLETE')
    return result
