"""从已知行情计算原始高周期 MACD，并比较同向结构的力度。"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime
from typing import List, Literal, Optional

import numpy as np

from chanlun.core.types import Kline
from chanlun.core.types.structure import (
    ConstituentUnit, Direction, DivergenceEvidence, SourceKind, TrendCenter, stable_structure_id,
)


# -*- coding: utf-8 -*-






HIGHER_FREQ_MAP = {
    "1m": "5m",
    "5m": "30m",
    "30m": "d",
    "d": "w",
    "w": "m",
    "m": "y",
}

CAUSAL_PARTIAL_HTF_ALGORITHM = "causal-partial-htf"


def level_plus_one(frequency: str) -> Optional[str]:
    """返回高周期 MACD 链使用的下一个周期。"""

    return HIGHER_FREQ_MAP.get(frequency)


def level_plus_one_chain(frequency: str) -> tuple[str, ...]:
    """返回从 ``frequency`` 可到达的全部更高周期。"""

    out: list[str] = []
    current = frequency
    while True:
        current = level_plus_one(current)
        if current is None:
            return tuple(out)
        out.append(current)


MARKET_DAY_OFFSET_H = {
    "us": -5,
    "ny_futures": -5,
    "currency": 0,
    "currency_spot": 0,
    "fx": 0,
}


def _bucket_keys(
    t: np.ndarray | np.int64, higher: str, market: Optional[str]
) -> Optional[np.ndarray | np.int64]:
    """把来源 K 线收盘时间映射到高周期桶。"""

    if higher == "5m":
        return t // 300
    if higher == "30m":
        return t // 1800
    offset = MARKET_DAY_OFFSET_H.get(market, 8) * 3600
    days = (t + offset) // 86400
    if higher == "d":
        return days
    if higher == "w":
        return (days + 3) // 7
    dt = t.astype("datetime64[s]")
    if higher == "m":
        return dt.astype("datetime64[M]").astype(np.int64)
    if higher == "y":
        return dt.astype("datetime64[Y]").astype(np.int64)
    return None


def _causal_bucket_keys(
    t: np.ndarray | np.int64,
    higher: str,
    market: Optional[str],
) -> Optional[np.ndarray | np.int64]:
    """为正式因果高周期证据划分来源收盘 K 线桶。"""

    if higher == "5m":
        return (t - 1) // 300
    if higher == "30m":
        return (t - 1) // 1800
    return _bucket_keys(t, higher, market)


def interpolate_causal_htf_for_chart(
    result: object,
) -> Optional[dict[str, list[float]]]:
    """把因果 HTF 的桶末真值转换成仅供绘图使用的平滑序列。

    严格结构必须保留每根来源 K 线在当时可知的临时值；新高周期桶开始时，
    EMA 状态会正式推进一次，直接绘制该序列便会出现周期性的阶梯跳变。
    图表只锚定每个高周期桶的最后一个已知值，并在相邻锚点间线性插值。
    桶末值以及最新值保持不变，输入对象也不会被改写。

    返回值禁止用于背驰、买卖点或任何交易判定。
    """

    if not isinstance(result, dict):
        return None

    names = ("dif", "dea", "hist")
    arrays: dict[str, np.ndarray] = {}
    try:
        for name in names:
            values = np.asarray(result.get(name, ()), dtype=float)
            if values.ndim != 1:
                return None
            arrays[name] = values
        bucket_keys = np.asarray(result.get("bucket_keys", ()))
    except (TypeError, ValueError):
        return None

    size = arrays["dif"].size
    if size == 0:
        return None
    if any(values.size != size for values in arrays.values()):
        return None
    if bucket_keys.ndim != 1 or bucket_keys.size != size:
        return None
    if any(not np.isfinite(values).all() for values in arrays.values()):
        return None

    # 每个连续桶的最后一根是正式高周期值；最后一个开放桶则以当前最新值为锚点。
    last_positions = np.flatnonzero(
        np.concatenate((bucket_keys[1:] != bucket_keys[:-1], [True]))
    )
    bars = np.arange(size, dtype=float)
    anchors = last_positions.astype(float)
    return {
        name: np.interp(bars, anchors, values[last_positions]).tolist()
        for name, values in arrays.items()
    }


class CausalPartialHigherMACDCalculator:
    """因果高周期未完成桶的增量 MACD 计算器。

    当前桶之前的状态只包含已收盘高周期 K 线。每根低周期收盘只在该冻结状态上应用
    一次，作为当前桶的临时收盘；新桶开始时，前一桶最后的临时状态晋升为收盘基线。
    """

    algorithm = CAUSAL_PARTIAL_HTF_ALGORITHM

    def __init__(
        self,
        frequency: str,
        market: Optional[str] = None,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        china_mode: bool = True,
        target_frequency: Optional[str] = None,
    ) -> None:
        self.frequency = frequency
        self.market = market
        self.fast = int(fast)
        self.slow = int(slow)
        self.signal = int(signal)
        self.china_mode = bool(china_mode)
        chain = level_plus_one_chain(frequency)
        if target_frequency is not None and target_frequency not in chain:
            raise ValueError("target frequency must be above source frequency")
        self.higher = target_frequency or level_plus_one(frequency)
        self.fast_alpha = 2.0 / (self.fast + 1.0)
        self.slow_alpha = 2.0 / (self.slow + 1.0)
        self.signal_alpha = 2.0 / (self.signal + 1.0)
        self.reset()

    def reset(self) -> None:
        self.keys: list[int] = []
        self.dates: list[object] = []
        self.closes: list[float] = []
        self.dif: list[float] = []
        self.dea: list[float] = []
        self.hist: list[float] = []
        self._bucket_base: Optional[tuple[float, float, float]] = None
        self._last_partial: Optional[tuple[float, float, float]] = None

    def update(
        self,
        klines: List[Kline],
        *,
        validated_incremental_prefix: bool = False,
    ) -> Optional[dict]:
        if self.higher is None:
            return None
        if not klines:
            self.reset()
            return None

        if validated_incremental_prefix and self.keys:
            return self._update_validated_increment(klines)
        if not self._can_extend(klines):
            return self._rebuild(klines)

        old_n = len(self.keys)
        if len(klines) == old_n:
            if not self._replace_last(klines[-1]):
                return self._rebuild(klines)
        else:
            for kline in klines[old_n:]:
                if not self._append(kline):
                    return self._rebuild(klines)
        return self._result()

    def _update_validated_increment(self, klines: List[Kline]) -> Optional[dict]:
        """消费调用方已经逐行认证过的“旧末根修订 + 追加”尾段。

        图表运行时在进入这里前已经比较完整 OHLCV 前缀，并在滑窗、历史修订或
        价格基准变化时新建整个 ``CL``。因此无需让每一级高周期 MACD 再各自扫描一遍
        上万根历史；这里仍校验长度、旧末根时间和桶身份，任何不一致立即全量重建。
        """

        old_n = len(self.keys)
        if old_n <= 0 or len(klines) < old_n:
            return self._rebuild(klines)
        if not self._replace_last(klines[old_n - 1]):
            return self._rebuild(klines)
        for kline in klines[old_n:]:
            if not self._append(kline):
                return self._rebuild(klines)
        return self._result()

    def _can_extend(self, klines: List[Kline]) -> bool:
        old_n = len(self.keys)
        if old_n == 0 or len(klines) < old_n:
            return False
        preserved = old_n - 1 if len(klines) == old_n else old_n
        try:
            return all(
                klines[pos].date == self.dates[pos]
                and self._close_for(klines[pos]) == self.closes[pos]
                and self._key_for(klines[pos]) == self.keys[pos]
                for pos in range(preserved)
            )
        except (ValueError, AttributeError, IndexError, TypeError):
            return False

    @staticmethod
    def _timestamp_for(kline: Kline) -> int:
        try:
            return int(kline.date.timestamp())
        except (ValueError, TypeError, AttributeError, OverflowError, OSError) as exc:
            raise ValueError("invalid kline date for causal HTF MACD") from exc

    def _key_for(self, kline: Kline) -> int:
        keys = _causal_bucket_keys(
            np.int64(self._timestamp_for(kline)), self.higher, self.market
        )
        if keys is None:
            raise ValueError("unsupported causal HTF MACD bucket")
        return int(keys)

    @staticmethod
    def _close_for(kline: Kline) -> float:
        close = float(kline.c)
        if not math.isfinite(close):
            raise ValueError("causal HTF MACD close must be finite")
        return close

    def _rebuild(self, klines: List[Kline]) -> Optional[dict]:
        if len(klines) < 32 or type(self) is not CausalPartialHigherMACDCalculator:
            return self._rebuild_scalar(klines)
        self.reset()
        dates, stamps, closes = [], [], []
        for kline in klines:
            try:
                date = kline.date
                if dates and date <= dates[-1]:
                    return None
                stamp = self._timestamp_for(kline)
                close = self._close_for(kline)
            except (ValueError, TypeError, AttributeError):
                return None
            dates.append(date)
            stamps.append(stamp)
            closes.append(close)
        keys = _causal_bucket_keys(np.asarray(stamps, dtype=np.int64), self.higher, self.market)
        if keys is None or (keys[1:] < keys[:-1]).any():
            return None
        ends = np.flatnonzero(np.r_[keys[1:] != keys[:-1], True])
        counts = np.diff(np.r_[-1, ends])
        states = []
        base = None
        for end in ends:
            base = self._partial(closes[end], base)
            states.append(base)
        # 每条来源记录只使用上一个完整时间桶的最终状态。
        # 当前时间桶的最后收盘价从未进入其之前行。
        dif = np.zeros(len(keys), dtype=float)
        dea = np.zeros(len(keys), dtype=float)
        first = int(counts[0])
        with np.errstate(over="ignore", invalid="ignore"):
            if len(states) > 1:
                bases = np.repeat(np.asarray(states[:-1], dtype=float), counts[1:], axis=0)
                tail = np.asarray(closes[first:], dtype=float)
                fast = self.fast_alpha * tail + (1.0 - self.fast_alpha) * bases[:, 0]
                slow = self.slow_alpha * tail + (1.0 - self.slow_alpha) * bases[:, 1]
                dif[first:] = fast - slow
                dea[first:] = self.signal_alpha * dif[first:] + (1.0 - self.signal_alpha) * bases[:, 2]
            hist = dif - dea
            if self.china_mode:
                hist *= 2.0
        self.keys, self.dates, self.closes = keys.tolist(), dates, closes
        self.dif, self.dea, self.hist = dif.tolist(), dea.tolist(), hist.tolist()
        self._bucket_base = states[-2] if len(states) > 1 else None
        self._last_partial = states[-1]
        return self._result()

    def _rebuild_scalar(self, klines: List[Kline]) -> Optional[dict]:
        self.reset()
        previous_date = None
        for kline in klines:
            try:
                if previous_date is not None and kline.date <= previous_date:
                    self.reset()
                    return None
                if not self._append(kline):
                    self.reset()
                    return None
            except (TypeError, AttributeError):
                self.reset()
                return None
            previous_date = kline.date
        return self._result()

    def _append(self, kline: Kline) -> bool:
        try:
            key = self._key_for(kline)
            close = self._close_for(kline)
        except ValueError:
            return False
        if self.dates and kline.date <= self.dates[-1]:
            return False
        if self.keys and key < self.keys[-1]:
            return False

        if not self.keys:
            self._bucket_base = None
        elif key != self.keys[-1]:
            self._bucket_base = self._last_partial

        partial = self._partial(close, self._bucket_base)
        self.keys.append(key)
        self.dates.append(kline.date)
        self.closes.append(close)
        self._append_partial(partial)
        return True

    def _replace_last(self, kline: Kline) -> bool:
        try:
            key = self._key_for(kline)
            close = self._close_for(kline)
        except ValueError:
            return False
        if not self.keys or key != self.keys[-1] or kline.date != self.dates[-1]:
            return False
        partial = self._partial(close, self._bucket_base)
        self.closes[-1] = close
        self.dif[-1], self.dea[-1], self.hist[-1] = self._values(partial)
        self._last_partial = partial
        return True

    def _partial(
        self,
        close: float,
        base: Optional[tuple[float, float, float]],
    ) -> tuple[float, float, float]:
        if base is None:
            return (close, close, 0.0)
        base_fast, base_slow, base_dea = base
        ema_fast = self.fast_alpha * close + (1.0 - self.fast_alpha) * base_fast
        ema_slow = self.slow_alpha * close + (1.0 - self.slow_alpha) * base_slow
        dif = ema_fast - ema_slow
        dea = self.signal_alpha * dif + (1.0 - self.signal_alpha) * base_dea
        return (ema_fast, ema_slow, dea)

    def _values(
        self, partial: tuple[float, float, float]
    ) -> tuple[float, float, float]:
        ema_fast, ema_slow, dea = partial
        dif = ema_fast - ema_slow
        hist = dif - dea
        if self.china_mode:
            hist *= 2.0
        return dif, dea, hist

    def _append_partial(self, partial: tuple[float, float, float]) -> None:
        dif, dea, hist = self._values(partial)
        self.dif.append(dif)
        self.dea.append(dea)
        self.hist.append(hist)
        self._last_partial = partial

    def _result(self) -> dict:
        dates = tuple(self.dates)
        return {
            "dif": self.dif,
            "dea": self.dea,
            "hist": self.hist,
            "dates": dates,
            "known_at": dates,
            "bucket_keys": tuple(self.keys),
            "algorithm": self.algorithm,
            "source_frequency": self.frequency,
            "target_frequency": self.higher,
        }


STRENGTH_SOURCE = "macd_htf"


@dataclass(frozen=True, slots=True)
class StrengthSnapshot:
    unit_id: str
    direction: Direction
    histogram_area: float | None
    histogram_peak: float | None
    dif_extreme: float
    source: Literal["macd", "macd_htf"]
    available_at: datetime
    dea_extreme: float | None = None

    def __post_init__(self) -> None:
        if not self.unit_id:
            raise ValueError("unit_id is required")
        if self.direction not in ("up", "down"):
            raise ValueError("direction must be up or down")
        values = tuple(
            value
            for value in (
                self.histogram_area,
                self.histogram_peak,
                self.dif_extreme,
                self.dea_extreme,
            )
            if value is not None
        )
        if any(not math.isfinite(float(value)) for value in values):
            raise ValueError("strength values must be finite")
        if self.histogram_area is not None and self.histogram_area <= 0:
            raise ValueError("histogram_area must be positive")
        if (
            self.histogram_peak is not None
            and self.direction == "up"
            and self.histogram_peak <= 0
        ):
            raise ValueError("up strength peak must be positive")
        if (
            self.histogram_peak is not None
            and self.direction == "down"
            and self.histogram_peak >= 0
        ):
            raise ValueError("down strength peak must be negative")
        if self.source not in {"macd", "macd_htf"}:
            raise ValueError("unsupported MACD strength source")


class MacdStrengthUnavailable(ValueError):
    """请求的结构单元没有与其对齐的方向性 MACD 切片。"""


class FormalDivergenceUnavailable(ValueError):
    """比较腿仍含未锁定单元，因而尚不能发布正式背驰。"""


@dataclass(frozen=True, slots=True)
class ComparisonMeasurement:
    """多成员背驰比较腿使用的临时市场区间。

    比较腿方向由第一段和末段来源单元决定。同向的“进入—反向—再进入”序列，
    从首段起价到末段终价的净位移未必保持该方向，因此不能如实用
    ``ConstituentUnit`` 表达。此视图保留真实端点和完整价格包络，同时提供力度
    数据源所需的区间与方向。
    """

    unit_id: str
    structural_level: int
    source_kind: SourceKind
    price_basis_revision: str
    direction: Direction
    start_tick: int
    end_tick: int
    low_tick: int
    high_tick: int
    market_start: datetime
    market_end: datetime
    confirmed_at: datetime
    available_at: datetime
    locked: bool
    child_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.unit_id:
            raise ValueError("comparison measurement unit_id is required")
        if type(self.structural_level) is not int or self.structural_level < 0:
            raise ValueError("comparison measurement level must be non-negative")
        object.__setattr__(self, "source_kind", SourceKind(self.source_kind))
        if not self.price_basis_revision or not self.price_basis_revision.strip():
            raise ValueError("comparison measurement price basis is required")
        if self.direction not in ("up", "down"):
            raise ValueError("comparison measurement direction must be up or down")
        ticks = (self.start_tick, self.end_tick, self.low_tick, self.high_tick)
        if any(type(tick) is not int for tick in ticks):
            raise TypeError("comparison measurement ticks must be integers")
        if (
            self.low_tick > self.high_tick
            or not self.low_tick <= self.start_tick <= self.high_tick
            or not self.low_tick <= self.end_tick <= self.high_tick
        ):
            raise ValueError("comparison measurement endpoints must fit its range")
        if self.market_end < self.market_start:
            raise ValueError("comparison measurement time range is reversed")
        if not self.locked:
            raise ValueError("comparison measurement must be locked")
        if self.confirmed_at < self.market_end:
            raise ValueError("comparison confirmation precedes its market interval")
        if self.available_at < self.confirmed_at:
            raise ValueError("comparison availability precedes confirmation")
        child_ids = tuple(self.child_ids)
        object.__setattr__(self, "child_ids", child_ids)
        if (
            len(child_ids) < 3 or len(child_ids) % 2 == 0
            or len(set(child_ids)) != len(child_ids)
            or any(not isinstance(child_id, str) or not child_id for child_id in child_ids)
        ):
            raise ValueError("comparison measurement requires an odd connected source span")


@dataclass(frozen=True, slots=True)
class ComparisonLeg:
    """背驰比较使用的连续同级别来源区间。

    ``measurement_unit`` 是完整市场时间区间上的不可变视图；``units`` 保留
    精确来源证明，使聚合区间不会被误认为一个递归来源单元。
    """

    units: tuple[ConstituentUnit, ...]
    measurement_unit: ConstituentUnit | ComparisonMeasurement

    def __post_init__(self) -> None:
        object.__setattr__(self, "units", tuple(self.units))
        if not self.units or len(self.units) % 2 == 0:
            raise ValueError("comparison leg must have an odd source width")
        if len({item.unit_id for item in self.units}) != len(self.units):
            raise ValueError("comparison leg source units must be unique")
        terminal = self.units[-1]
        if (
            self.measurement_unit.direction != terminal.direction
            or self.measurement_unit.structural_level != terminal.structural_level
            or self.measurement_unit.source_kind is not terminal.source_kind
            or self.measurement_unit.price_basis_revision
            != terminal.price_basis_revision
        ):
            raise ValueError("comparison measurement must match its terminal unit")
        if len(self.units) == 1 and self.measurement_unit != terminal:
            raise ValueError("one-unit comparison leg must preserve the source unit")
        if len(self.units) > 1 and self.measurement_unit.child_ids != tuple(
            item.unit_id for item in self.units
        ):
            raise ValueError("comparison measurement lost its source proof")
        if len(self.units) > 1 and not _is_contiguous_directional_leg(self.units):
            raise ValueError("comparison leg must connect head to tail")

    @property
    def width(self) -> int:
        return len(self.units)

    @property
    def terminal_unit(self) -> ConstituentUnit:
        return self.units[-1]

    @property
    def price_anchor_unit(self) -> ConstituentUnit:
        # 保持结构边界在终端单位，但将比较包络的极值定位在其实际源K线。在相等极值时使用最后一次出现，与最终回试一致。
        side = "sell" if self.terminal_unit.direction == "up" else "buy"
        return max(self.units, key=lambda unit: (
            unit.high_tick if side == "sell" else -unit.low_tick,
            unit.price_anchor_time(side),
            unit == self.terminal_unit,
        ))


class MacdStrengthProvider:
    """测量源图表原始MACD HTF的每个结构区间。"""

    def __init__(self, cd, *, source_bars=None) -> None:
        bars = cd.get_src_klines() if source_bars is None else source_bars
        self._dates = tuple(kline.date for kline in bars)
        if not self._dates:
            raise ValueError("source K-line dates are required")
        if any(
            self._dates[index] >= self._dates[index + 1]
            for index in range(len(self._dates) - 1)
        ):
            raise ValueError("source K-line dates must be strictly increasing")

        frequency = cd.get_frequency()
        target = level_plus_one(frequency)
        native = getattr(cd, "_strict_htf_macd_by_level", {}).get(0)
        if not target or not isinstance(native, dict):
            raise ValueError("MACD HTF raw evidence unavailable")
        if native.get("algorithm") != CAUSAL_PARTIAL_HTF_ALGORITHM:
            raise ValueError("MACD HTF requires the causal raw algorithm")
        if native.get("source_frequency") != frequency or native.get("target_frequency") != target:
            raise ValueError("MACD HTF target differs from the source period")
        if tuple(native.get("dates", ())) != self._dates or tuple(native.get("known_at", ())) != self._dates:
            raise ValueError("MACD HTF raw source clocks differ from the source bars")

        def frozen_series(key):
            series = np.array(native.get(key, ()), dtype=float, copy=True)
            if series.ndim != 1 or len(series) != len(self._dates):
                raise ValueError("MACD HTF raw values must align with source bars")
            if not np.isfinite(series).all():
                raise ValueError("MACD HTF raw values must be finite")
            series.flags.writeable = False
            return series

        self._hist_series = frozen_series("hist")
        self._dif_series = frozen_series("dif")
        self._dea_series = frozen_series("dea")
        self.frequency = native["target_frequency"]
        self.algorithm = native["algorithm"]

    @property
    def histogram(self):
        return self._hist_series

    def snapshot(
        self, unit: ConstituentUnit | ComparisonMeasurement
    ) -> StrengthSnapshot:
        left = bisect_left(self._dates, unit.market_start)
        right = bisect_right(self._dates, unit.market_end)
        if (
            left >= right
            or left >= len(self._dates)
            or self._dates[left] != unit.market_start
            or self._dates[right - 1] != unit.market_end
        ):
            raise MacdStrengthUnavailable(
                "unit market interval must align with source K lines"
            )

        selected_indexes = np.arange(left, right, dtype=int)
        hist = self._hist_series[selected_indexes]
        dif = self._dif_series[selected_indexes]
        dea = self._dea_series[selected_indexes]
        if not np.isfinite(hist).all() or not np.isfinite(dif).all():
            raise ValueError("MACD slice must be finite")
        if unit.direction == "up":
            directional = hist[hist > 0]
            area = None if directional.size == 0 else float(directional.sum())
            peak = None if directional.size == 0 else float(directional.max())
            dif_extreme = float(dif.max())
            dea_extreme = float(dea.max())
        else:
            directional = hist[hist < 0]
            area = None if directional.size == 0 else float(abs(directional.sum()))
            peak = None if directional.size == 0 else float(directional.min())
            dif_extreme = float(dif.min())
            dea_extreme = float(dea.min())
        return StrengthSnapshot(
            unit_id=unit.unit_id,
            direction=unit.direction,
            histogram_area=area,
            histogram_peak=peak,
            dif_extreme=dif_extreme,
            source=STRENGTH_SOURCE,
            available_at=max(unit.available_at, self._dates[right - 1]),
            dea_extreme=dea_extreme,
        )

def _comparison_measurement(
    leg_units: tuple[ConstituentUnit, ...],
) -> ConstituentUnit | ComparisonMeasurement:
    if len(leg_units) == 1:
        return leg_units[0]
    if not _is_contiguous_directional_leg(leg_units):
        raise ValueError("comparison measurement requires a connected directional leg")
    first, terminal = leg_units[0], leg_units[-1]
    child_ids = tuple(item.unit_id for item in leg_units)
    confirmed_at = tuple(item.confirmed_at for item in leg_units)
    if any(value is None for value in confirmed_at):
        raise ValueError("comparison measurement requires locked source units")
    return ComparisonMeasurement(
        unit_id=stable_structure_id(
            "chanlun-comparison-leg",
            terminal.price_basis_revision,
            terminal.structural_level,
            terminal.source_kind.value,
            terminal.direction,
            child_ids,
        ),
        structural_level=terminal.structural_level,
        source_kind=terminal.source_kind,
        price_basis_revision=terminal.price_basis_revision,
        direction=terminal.direction,
        start_tick=first.start_tick,
        end_tick=terminal.end_tick,
        low_tick=min(item.low_tick for item in leg_units),
        high_tick=max(item.high_tick for item in leg_units),
        market_start=first.market_start,
        market_end=terminal.market_end,
        confirmed_at=max(value for value in confirmed_at if value is not None),
        available_at=max(item.available_at for item in leg_units),
        locked=True,
        child_ids=child_ids,
    )


def _comparison_leg(
    leg_units: tuple[ConstituentUnit, ...],
) -> ComparisonLeg:
    return ComparisonLeg(
        units=leg_units,
        measurement_unit=_comparison_measurement(leg_units),
    )


def _is_contiguous_three_leg(values: tuple[ConstituentUnit, ...]) -> bool:
    return len(values) == 3 and _is_contiguous_directional_leg(values)


def _is_contiguous_directional_leg(values: tuple[ConstituentUnit, ...]) -> bool:
    return (
        bool(values) and len(values) % 2 == 1
        and all(item.locked and item.confirmed_at is not None for item in values)
        and all(
            previous.direction != current.direction
            and previous.structural_level == current.structural_level
            and previous.source_kind is current.source_kind
            and previous.price_basis_revision == current.price_basis_revision
            and previous.end_tick == current.start_tick
            and current.market_start == previous.market_end
            for previous, current in zip(values, values[1:])
        )
    )


def center_entry_comparison_leg(
    center: TrendCenter,
    units,
    *,
    not_before_unit_id: str | None = None,
) -> ComparisonLeg | None:
    """返回一个或三个单位的中枢进入强度见证。

    这个具有五种角色的中枢在其外部入口处结束了这一“见证”过程。对于选定的三个核心中枢来说，当方向一致时，其“端点”就是第一个核心单元；否则，
    前一个连接点就成为了“端点”。这是一种比较几何学原理；它永远不会将核心单元的所有权转移给连接方式。
    这个由三个单元构成的“见证”的结尾，必须严格位于被冻结的“中枢核心”之外；“边界”处的接触则只留下一个单元的对比结果。
    """

    if center.source_kind.value == "stroke_observation":
        return None
    values = tuple(units)
    index = {item.unit_id: offset for offset, item in enumerate(values)}
    if center.formation_rule == "three_core":
        first_core = center.initial_units[0]
        first_index = index.get(first_core.unit_id)
        leave = center.lifecycle_leave_unit
        if first_index is None or leave is None:
            return None
        entry_unit = (
            first_core if first_core.direction == leave.direction
            else values[first_index - 1] if first_index > 0 else None
        )
    else:
        entry_unit = center.entry_unit
    if entry_unit is None:
        return None
    entry_index = index.get(entry_unit.unit_id)
    lower_bound = 0 if not_before_unit_id is None else index.get(not_before_unit_id)
    if entry_index is None or lower_bound is None or entry_index < lower_bound:
        return None
    entry = values[entry_index]
    if entry != entry_unit or not entry.locked or entry.confirmed_at is None:
        return None
    if entry_index - 2 >= lower_bound:
        candidate = values[entry_index - 2 : entry_index + 1]
        first = candidate[0]
        strictly_outside = (
            first.high_tick < center.zd_tick
            if entry.direction == "up"
            else first.low_tick > center.zg_tick
        )
        if _is_contiguous_three_leg(candidate) and strictly_outside:
            return _comparison_leg(candidate)
    return _comparison_leg((entry,))


def center_departure_comparison_leg(
    center: TrendCenter,
    units,
    *,
    width: int,
) -> ComparisonLeg | None:
    """返回与进入腿所选宽度完全一致的离开腿。"""

    if width not in (1, 3):
        raise ValueError("departure comparison width must be one or three")
    if center.source_kind.value == "stroke_observation":
        return None
    signal = center.lifecycle_leave_unit
    if signal is None or not signal.locked or signal.confirmed_at is None:
        return None
    if width == 1:
        return _comparison_leg((signal,))

    values = tuple(units)
    index = {item.unit_id: offset for offset, item in enumerate(values)}
    leave_index = index.get(signal.unit_id)
    if (
        center.completion_leave_unit != signal
        or center.completion_return_unit is None
        or leave_index is None
        or leave_index + 2 >= len(values)
    ):
        return None
    candidate = values[leave_index : leave_index + 3]
    leave, ret, terminal = candidate
    if (
        ret != center.completion_return_unit
        or not _is_contiguous_three_leg(candidate)
    ):
        return None
    # 三笔离场构成一个比较腿。其价格极值属于整个``leave -> return -> terminal``区间，不必然属于终端单位本身。
    # 要求终端单位延伸第一个离场会错误地拒绝常见的回测试形（向下离场后出现更低的低，或向上离场后出现更高的高）。
    # ``compare_comparison_legs`` 验证聚合腿的极值在下方。
    return _comparison_leg(candidate)


def compare_divergence(
    earlier: ConstituentUnit,
    later: ConstituentUnit,
    provider,
    *,
    kind: Literal["trend", "consolidation"],
) -> DivergenceEvidence:
    return compare_comparison_legs(
        _comparison_leg((earlier,)),
        _comparison_leg((later,)),
        provider,
        kind=kind,
    )


def compare_comparison_legs(
    earlier_leg: ComparisonLeg,
    later_leg: ComparisonLeg,
    provider,
    *,
    kind: Literal["trend", "consolidation"],
) -> DivergenceEvidence:
    if kind == "consolidation" and (earlier_leg.width not in (1, 3) or earlier_leg.width != later_leg.width):
        raise ValueError("consolidation comparison requires matching one- or three-unit legs")
    if kind == "trend" and later_leg.width == 1 and earlier_leg.width != 1:
        raise ValueError("multi-member trend entry requires a complete departure span")
    earlier = earlier_leg.measurement_unit
    later = later_leg.measurement_unit
    if earlier.unit_id == later.unit_id:
        raise ValueError("divergence units must be distinct")
    if (
        earlier.structural_level != later.structural_level
        or earlier.source_kind is not later.source_kind
        or earlier.price_basis_revision != later.price_basis_revision
    ):
        raise ValueError("divergence units must share level, source, and price basis")
    if not earlier.locked or not later.locked:
        raise FormalDivergenceUnavailable(
            "formal divergence requires locked units"
        )
    if earlier.confirmed_at is None or later.confirmed_at is None:
        raise ValueError("formal divergence requires confirmation timestamps")
    if earlier.direction != later.direction:
        raise ValueError("divergence units must share direction")
    if earlier.market_end > later.market_start:
        raise ValueError("divergence units must be time ordered")

    earlier_strength = provider.snapshot(earlier)
    later_strength = provider.snapshot(later)
    if (
        earlier_strength.unit_id != earlier.unit_id
        or later_strength.unit_id != later.unit_id
        or earlier_strength.direction != earlier.direction
        or later_strength.direction != later.direction
    ):
        raise ValueError("strength snapshot does not match its structural unit")
    if earlier_strength.source != later_strength.source:
        raise ValueError("divergence strength sources must match")

    if later.direction == "up":
        new_extreme = later.high_tick > earlier.high_tick
        peak_decayed = (
            earlier_strength.histogram_peak is not None
            and later_strength.histogram_peak is not None
            and later_strength.histogram_peak < earlier_strength.histogram_peak
        )
        dif_decayed = later_strength.dif_extreme < earlier_strength.dif_extreme
    else:
        new_extreme = later.low_tick < earlier.low_tick
        peak_decayed = (
            earlier_strength.histogram_peak is not None
            and later_strength.histogram_peak is not None
            and later_strength.histogram_peak > earlier_strength.histogram_peak
        )
        dif_decayed = later_strength.dif_extreme > earlier_strength.dif_extreme

    area_decayed = (
        earlier_strength.histogram_area is not None
        and later_strength.histogram_area is not None
        and later_strength.histogram_area < earlier_strength.histogram_area
    )

    return DivergenceEvidence(
        divergence_id=stable_structure_id(
            "chanlun-strict-divergence",
            later.price_basis_revision,
            later.structural_level,
            later.source_kind.value,
            kind,
            later.direction,
            tuple(item.unit_id for item in earlier_leg.units),
            tuple(item.unit_id for item in later_leg.units),
        ),
        structural_level=later.structural_level,
        source_kind=later.source_kind,
        price_basis_revision=later.price_basis_revision,
        kind=kind,
        direction=later.direction,
        compare_unit_id=earlier_leg.terminal_unit.unit_id,
        signal_unit_id=later_leg.terminal_unit.unit_id,
        price_anchor_unit_id=later_leg.price_anchor_unit.unit_id,
        anchor_at=later_leg.price_anchor_unit.price_anchor_time("sell" if later.direction == "up" else "buy"),
        anchor_tick=(
            later_leg.price_anchor_unit.high_tick
            if later.direction == "up"
            else later_leg.price_anchor_unit.low_tick
        ),
        confirmed_at=later_leg.terminal_unit.confirmed_at,
        available_at=max(
            earlier_strength.available_at,
            later_strength.available_at,
        ),
        price_extreme_confirmed=new_extreme,
        histogram_area_decayed=area_decayed,
        compare_histogram_area=earlier_strength.histogram_area,
        signal_histogram_area=later_strength.histogram_area,
        histogram_peak_decayed=peak_decayed,
        dif_extreme_decayed=dif_decayed,
        strength_source=later_strength.source,
        compare_leg_unit_ids=tuple(item.unit_id for item in earlier_leg.units),
        signal_leg_unit_ids=tuple(item.unit_id for item in later_leg.units),
    )


def contraction_source_valid(witness, start, cutoff):
    if not isinstance(witness, dict):
        return False
    try:
        times, values = witness['momentum_times'], witness['momentum_values']
        latest = witness['momentum_latest']
        return (len(times) == len(values) == 2
                and all(type(t) is int for t in times)
                and start <= times[0] < times[1] <= cutoff
                and witness['momentum_checked_at'] == cutoff
                and all(type(v) in (int,float) and math.isfinite(v) for v in (*values,latest))
                and values[0] > values[1] >= latest >= 0)
    except (KeyError, TypeError, ValueError):
        return False
