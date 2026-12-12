# -*- coding: utf-8 -*-
"""本周期缠论运行时：K 线、分型、笔、线段、MACD 与线段中枢。"""

from __future__ import annotations

from chanlun.core import STRUCTURE_ENGINE
from copy import copy, deepcopy
from bisect import bisect_right

import datetime
import threading
from functools import wraps
from typing import Any, List, Union

import numpy as np
import pandas as pd

from chanlun.core.bi_calculator import BiCalculator
from chanlun.core.cl_kline_process import CL_Kline_Process
from chanlun.core.kline_data_processor import KlineDataProcessor
from chanlun.core.macd import MACD
from chanlun.core.stroke_observations import StrokeComponentObservations
from chanlun.core.macd_htf import (
    CausalPartialHigherMACDCalculator,
    level_plus_one,
)
from chanlun.core import STRUCTURE_REVISION, strict_base_config, strict_base_config_revision
from chanlun.core.types import BI, CLKline, FX, ICL, Kline, XD
from chanlun.core.xd_calculator import XdCalculator


def _strict_runtime_locked(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._strict_evidence_lock:
            return method(self, *args, **kwargs)

    return wrapper


_RUNTIME_METADATA_KEYS = frozenset(
    {
        "structure_price_quantum",
        "price_basis_revision",
        "strict_base_profile_revision",
        "strict_config_revision",
    }
)


def _production_config(config: dict | None) -> dict[str, object]:
    """绑定唯一固定基础算法，只接受元数据和作用域字段。"""

    requested = {} if config is None else dict(config)
    base = strict_base_config()
    unknown = set(requested) - set(base) - _RUNTIME_METADATA_KEYS
    if unknown:
        raise ValueError(
            "unsupported CL configuration fields: " + ", ".join(sorted(unknown))
        )
    conflicts = {
        key: (base[key], requested[key])
        for key in set(requested) & set(base)
        if requested[key] != base[key]
    }
    if conflicts:
        names = ", ".join(sorted(conflicts))
        raise ValueError(f"production base structure configuration is fixed: {names}")
    configured_revision = requested.get("strict_base_profile_revision")
    if (
        configured_revision is not None
        and configured_revision != strict_base_config_revision()
    ):
        raise ValueError("strict base profile revision mismatch")
    result: dict[str, object] = dict(base)
    result.update(
        {key: requested[key] for key in _RUNTIME_METADATA_KEYS if key in requested}
    )
    return result


class CL(ICL):
    """图表、选股和监听共同使用的本周期缠论计算。"""

    _PICKLE_SCHEMA = "chanlun-structure-cl-v1"
    source_engine_id = STRUCTURE_ENGINE
    source_engine = STRUCTURE_REVISION
    _PICKLE_STATE_FIELDS = frozenset(
        {
            "code",
            "frequency",
            "config",
            "_source_frame_attrs",
            "start_datetime",
            "market",
            "kline_processor",
            "cl_kline_processor",
            "macd_calculator",
            "bi_calculator",
            "xd_calculator",
            "stroke_observations",
            "_stroke_closed_through",
            "_stroke_close_times",
            "_strict_htf_macd_by_level",
            "_strict_htf_macd_calculators",
            "_strict_structure_memo",
            "_strict_unit_registry",
            "_strict_price_quantum_value",
        }
    )

    def __init__(
        self,
        code: str,
        frequency: str,
        config: Union[dict, None] = None,
        start_datetime: datetime.datetime = None,
        market: str = "",
    ):
        if not isinstance(code, str) or not code:
            raise ValueError("CL code is required")
        if not isinstance(frequency, str) or not frequency:
            raise ValueError("CL frequency is required")
        if not isinstance(market, str) or not market.strip():
            raise ValueError("CL market is required")
        self.code = code
        self.frequency = frequency
        self.config = _production_config(config)
        self._source_frame_attrs = {}
        self.start_datetime = start_datetime
        self.market = market.strip().lower()

        self.kline_processor = KlineDataProcessor(start_datetime)
        self.cl_kline_processor = CL_Kline_Process()
        self.macd_calculator = MACD()
        self.bi_calculator = BiCalculator()
        self.xd_calculator = XdCalculator()
        self.stroke_observations = StrokeComponentObservations()
        self._stroke_closed_through = None
        self._stroke_close_times = {}

        self._strict_htf_macd_by_level: dict[int, dict] = {}
        self._strict_htf_macd_calculators: dict[
            int, CausalPartialHigherMACDCalculator
        ] = {}
        self._strict_structure_memo: dict[object, object] = {}
        self._strict_unit_registry = None
        self._strict_price_quantum_value = None
        self._strict_evidence_lock = threading.RLock()

    def __getstate__(self):
        state = dict(self.__dict__)
        state.pop("_strict_evidence_lock", None)
        if set(state) != self._PICKLE_STATE_FIELDS:
            raise ValueError("strict CL pickle state is invalid")
        # 派生的结构和指标从行情重建，几何错误仍须阻止无效输入发布。
        memo = self._strict_structure_memo
        state["_strict_structure_memo"] = {"geometry_error": memo["geometry_error"]} if "geometry_error" in memo else {}
        return {"_pickle_schema": self._PICKLE_SCHEMA, **state}

    def __setstate__(self, state: dict):
        if (
            not isinstance(state, dict)
            or state.get("_pickle_schema") != self._PICKLE_SCHEMA
            or set(state) != self._PICKLE_STATE_FIELDS | {"_pickle_schema"}
        ):
            raise ValueError("strict CL pickle schema is invalid")
        current = dict(state)
        current.pop("_pickle_schema")
        # 算法配置变更后不能继续复用旧笔、端点栈或其缓存字段。
        # __init__ 不参与反序列化，因此必须在恢复前重新校验固定配置。
        current["config"] = _production_config(current["config"])
        self.__dict__.update(current)
        self._strict_evidence_lock = threading.RLock()

    @_strict_runtime_locked
    def process_klines(self, klines: pd.DataFrame, *, last_bar_closed: bool = False):
        """行情快照/增量入口；默认末根仍在形成，历史修订显式重建全部依赖。"""
        klines = self._validated_frame(klines)
        replacement = self._history_replacement(klines)
        if replacement is not None:
            replacement.attrs.update(klines.attrs)
            last_bar_closed |= (self._stroke_closed_through is not None and
                                replacement.date.iloc[-1] <= self._stroke_closed_through)
            return self.process_klines_batch(replacement, last_bar_closed=last_bar_closed)
        src_klines = self.kline_processor.process_kline(klines)
        return self._process_src_klines(
            src_klines, last_bar_closed=last_bar_closed,
            bar_close_offset=self._bar_close_offset(klines),
        )

    @_strict_runtime_locked
    def process_klines_batch(self, klines: pd.DataFrame, *, last_bar_closed: bool = True):
        """一次性分析完整存量快照；成功后替换本实例的旧计算状态。

        不继承先前实时状态的端点选择、确认登记或中枢缓存。后续行情
        可继续使用 process_klines / process_kline_values 增量更新。
        """
        fresh = type(self)(self.code, self.frequency, self.config,
                           self.start_datetime, self.market)
        fresh.process_klines(klines, last_bar_closed=last_bar_closed)
        for name, value in fresh.__dict__.items():
            if name != "_strict_evidence_lock":
                setattr(self, name, value)
        return self

    @_strict_runtime_locked
    def process_validated_incremental_klines(self, klines: pd.DataFrame, *, last_bar_closed: bool = False):
        """处理已由图表缓存核对过历史前缀的完整行情帧。

        该入口省略历史纠错扫描和高周期 MACD 对同一旧前缀的重复比较；
        包含、笔、线段和严格结构使用相同计算器。调用方若发现
        滑窗或任意旧事实变化，必须丢弃本实例而不能使用此入口。
        """

        src_klines = self.kline_processor.process_kline(self._validated_frame(klines))
        return self._process_src_klines(
            src_klines,
            validated_incremental_prefix=True,
            last_bar_closed=last_bar_closed,
            bar_close_offset=self._bar_close_offset(klines),
        )

    @_strict_runtime_locked
    def process_kline_values(
        self, date, open_, high, low, close, volume=0.0, *, bar_closed=False
    ):
        return self.process_klines(
            pd.DataFrame(
                [
                    dict(
                        date=pd.Timestamp(date),
                        open=open_,
                        high=high,
                        low=low,
                        close=close,
                        volume=volume,
                    )
                ]
            ),
            last_bar_closed=bar_closed,
        )

    def _validated_frame(self, frame):
        # 使用行情源给出的完整 OHLC 和可知时刻，保留集合竞价及周期标签。
        if frame is not None and not frame.empty:
            dates = pd.DatetimeIndex(frame["date"])
            if dates.tz is None or dates.hasnans:
                raise ValueError(
                    "source bar timestamps must be timezone-aware and non-null"
                )
            values = frame[["open", "high", "low", "close"]].to_numpy(dtype=float)
            if not np.isfinite(values).all():
                raise ValueError("source input OHLC must be finite")
            self._source_frame_attrs = {
                name: deepcopy(frame.attrs[name])
                for name in ('source_time_contract', 'source_auxiliary_events') if name in frame.attrs
            }
            if isinstance(self._source_frame_attrs.get('source_auxiliary_events'), list):
                supplied = {int(date.timestamp()) for date in dates}
                self._source_frame_attrs['source_auxiliary_events'] = [
                    event for event in self._source_frame_attrs['source_auxiliary_events']
                    if isinstance(event, dict) and type(event.get('time')) is int and event['time'] in supplied
                ]
            self._source_frame_attrs["bar_time_label"] = frame.attrs.get("bar_time_label", "end")
        return frame

    def _history_replacement(self, frame):
        """不可信全量/重叠输入先核对历史；已认证的实时入口跳过此O(N)检查。

        修订是新历史版本，连同MACD、包含、笔和下游重新建立；缺少的旧行
        不代表删除，显式替换整个观察窗口使用process_klines_batch。
        """
        existing = self.kline_processor.klines
        if not existing or frame is None or frame.empty:
            return None
        dates = pd.to_datetime(frame.date)
        last = pd.Timestamp(existing[-1].date)
        if dates.dt.tz is not None and last.tzinfo is None:
            last = last.tz_localize(dates.dt.tz)
        elif dates.dt.tz is None and last.tzinfo is not None:
            last = last.tz_convert('UTC').tz_localize(None)
        mask = dates < last
        if self._stroke_closed_through is not None:
            mark = pd.Timestamp(self._stroke_closed_through)
            if dates.dt.tz is not None and mark.tzinfo is None:
                mark = mark.tz_localize(dates.dt.tz)
            elif dates.dt.tz is None and mark.tzinfo is not None:
                mark = mark.tz_convert('UTC').tz_localize(None)
            mask |= dates <= mark
        if not mask.any():
            return None
        # 使用同一输入规范化器比较，避免字符串数字、NaN填充等造成假修订。
        incoming = type(self.kline_processor)(self.start_datetime)
        incoming.process_kline(frame.loc[mask])
        by_date = {pd.Timestamp(k.date): k for k in existing}
        changed = False
        for k in incoming.klines:
            old = by_date.get(pd.Timestamp(k.date))
            if old is None or (old.o, old.h, old.l, old.c, old.a) != (k.o, k.h, k.l, k.c, k.a):
                changed = True
                break
        if not changed:
            return None
        history = pd.DataFrame([dict(date=k.date, open=k.o, high=k.h, low=k.l, close=k.c, volume=k.a)
                                for k in existing])
        revised = frame.copy()
        revised['date'] = dates
        return pd.concat([history, revised], ignore_index=True).drop_duplicates(
            'date', keep='last',
        ).sort_values('date').reset_index(drop=True)

    def _bar_close_offset(self, frame):
        """保留源坐标的同时记录实际分钟收盘价。"""
        from chanlun.exchange.kline_completion import frequency_to_minutes

        label = frame.attrs.get("bar_time_label", "end")
        if label not in {"start", "end"}:
            raise ValueError("bar_time_label must be start or end")
        minutes = frequency_to_minutes(self.frequency)
        return datetime.timedelta(minutes=minutes) if label == "start" and minutes is not None else datetime.timedelta()

    def _process_src_klines(
        self,
        src_klines: List[Kline],
        *,
        validated_incremental_prefix: bool = False,
        last_bar_closed: bool = False,
        bar_close_offset: datetime.timedelta = datetime.timedelta(),
    ):
        all_klines = self.kline_processor.klines
        previous_closed = self._stroke_closed_through
        if all_klines:
            closed = all_klines[-1].date if last_bar_closed else (
                all_klines[-2].date if len(all_klines) > 1 else None
            )
            if closed is not None and (previous_closed is None or closed > previous_closed):
                start = (bisect_right(all_klines, previous_closed, key=lambda k: k.date)
                         if previous_closed is not None else 0)
                stop = len(all_klines) if last_bar_closed else len(all_klines) - 1
                if last_bar_closed and bar_close_offset == datetime.timedelta():
                    # Timestamp + zero preserves same instant. 平常日期时间运算有不同折叠语义，因此即使在零偏移时也保留原加法路径。
                    for k in all_klines[start:stop]:
                        closed_at = k.date
                        self._stroke_close_times[closed_at] = (
                            closed_at if type(closed_at) is pd.Timestamp else closed_at + bar_close_offset
                        )
                else:
                    for k in all_klines[start:stop]:
                        # 明确收盘的输入在自身事件可用；默认盘中输入在下一根
                        # 到来时才获得前根收盘事实，不能把完成时间倒填一根。
                        self._stroke_close_times[k.date] = (
                            k.date + bar_close_offset if last_bar_closed else all_klines[k.index + 1].date
                        )
                self._stroke_closed_through = closed
        if not src_klines and previous_closed == self._stroke_closed_through:
            return self
        self.macd_calculator.process_macd(self.kline_processor.klines)
        self._strict_structure_memo.clear()
        try:
            self._compute_strict_htf_macd(validated_incremental_prefix=validated_incremental_prefix)
        except (ValueError, TypeError, ArithmeticError, IndexError) as exc:
            self._strict_htf_macd_by_level = {}
            self._strict_htf_macd_calculators.clear()
            self._strict_structure_memo['indicator_error'] = str(exc)
        try:
            self._update_geometry()
        except (ValueError, TypeError, ArithmeticError, IndexError) as exc:
            self._strict_structure_memo["geometry_error"] = f"{type(exc).__name__}: {exc}"
        return self

    def _update_geometry(self):
        """依次更新包含关系、笔及由同一笔序列生成的线段。"""
        self.cl_kline_processor.process_cl_klines(self.kline_processor.klines)
        self.bi_calculator.calculate(
            self.cl_kline_processor.cl_klines,
            source_revision=self.cl_kline_processor.structure_revision,
            validated_incremental_prefix=True,
            closed_through=self._stroke_closed_through,
            close_times=self._stroke_close_times,
        )
        self.xd_calculator.calculate(self.bi_calculator.contiguous_bis)
        self.stroke_observations.calculate(self.bi_calculator.stroke_components)

    def _compute_strict_htf_macd(
        self,
        *,
        validated_incremental_prefix: bool = False,
    ) -> None:
        """更新首个高周期的原始、因果 MACD；用于力度判定和区间统计。

        图表可以平滑绘制副本；原始值不参与笔、线段或中枢几何构造。
        """

        fast = int(self.config["idx_macd_fast"])
        slow = int(self.config["idx_macd_slow"])
        signal = int(self.config["idx_macd_signal"])
        target = level_plus_one(self.frequency)
        results: dict[int, dict] = {}
        if target is None:
            self._strict_htf_macd_by_level = results
            self._strict_htf_macd_calculators.clear()
            return
        calc = self._strict_htf_macd_calculators.get(0)
        if (
            calc is None
            or calc.frequency != self.frequency
            or calc.higher != target
            or calc.market != self.market
            or calc.fast != fast
            or calc.slow != slow
            or calc.signal != signal
        ):
            calc = CausalPartialHigherMACDCalculator(
                self.frequency,
                self.market,
                fast=fast,
                slow=slow,
                signal=signal,
                target_frequency=target,
            )
        self._strict_htf_macd_calculators = {0: calc}
        value = calc.update(
            self.kline_processor.klines,
            validated_incremental_prefix=validated_incremental_prefix,
        )
        if value is not None:
            results[0] = {**value}
        self._strict_htf_macd_by_level = results

    def get_code(self) -> str:
        return self.code

    def get_frequency(self) -> str:
        return self.frequency

    def get_config(self) -> dict:
        return dict(self.config)

    @_strict_runtime_locked
    def get_src_klines(self) -> List[Kline]:
        return [copy(bar) for bar in self.kline_processor.klines]

    def get_klines(self) -> List[Any]:
        return self.get_cl_klines()

    def get_cl_klines(self) -> List[CLKline]:
        return list(self.cl_kline_processor.cl_klines)

    def get_idx(self) -> dict:
        return self.macd_calculator.get_results()

    def get_fxs(self) -> List[FX]:
        return [] if "geometry_error" in self._strict_structure_memo else list(self.bi_calculator.fxs)

    def get_bis(self) -> List[BI]:
        """当前连续笔链，包含完成前缀与尚可重选的尾部。"""
        return [] if "geometry_error" in self._strict_structure_memo else list(self.bi_calculator.bis)

    def get_contiguous_bis(self) -> List[BI]:
        return self.bi_calculator.contiguous_bis

    def get_stroke_construction_state(self):
        if "geometry_error" in self._strict_structure_memo:
            return {"status": "unavailable", "geometry_error": self._strict_structure_memo["geometry_error"],
                    "unresolved_regions": []}
        result = self.bi_calculator.construction_state()
        result["conditional_segment_count"] = sum(len(x.segments) for x in self.stroke_observations.observations)
        return result

    @_strict_runtime_locked
    def get_xds(self) -> List[XD]:
        return deepcopy(self.xd_calculator.xds)

    @_strict_runtime_locked
    def get_chart_xds(self) -> List[XD]:
        """图表可显示待接续范围；正式信号只使用已确认的连续线段。"""
        return deepcopy(list(self.xd_calculator.xds) + [
            xd for observation in self.stroke_observations.observations for xd in observation.segments
        ])

    @_strict_runtime_locked
    def get_segment_construction_state(self):
        """暴露未分配的尾部而不创建线段端点。"""
        # 已持有证据锁，下面只从线段和原始 K 线提取标量。
        lines = self.xd_calculator.xds
        pens = self.get_contiguous_bis()
        tail = self.xd_calculator.tail_state
        confirmed = [line for line in lines if line.is_done()]
        result = {
            "schema": "chanlun-segment-construction-v1",
            "status": "ready", "tail": None,
            "confirmed_segments": len(confirmed),
            "awaiting_confirmation_segments": sum(not line.is_done() and not line.forming for line in lines),
            "preview_segments": sum(bool(line.forming) for line in lines),
        }
        if tail.start_index is None or tail.start_index >= len(pens):
            result["status"] = "awaiting_pens" if not lines else "ready"
            return result
        remaining = pens[tail.start_index:]
        first = remaining[0]
        start_time = first.start.k.date
        source = [bar for bar in self.kline_processor.klines if bar.date >= start_time]
        if not source:
            return result
        reason = tail.projection_reason or tail.reason
        unresolved = reason in {"tail-end-direction-conflict", "initial-pens-not-overlapping"}
        status = "unresolved" if unresolved else "forming" if tail.projection_index is not None else "awaiting_pens"
        result.update(status=status, tail={
            "status": status, "reason": reason, "boundary_search": tail.reason,
            "direction": tail.direction, "start_pen": tail.start_index,
            "start_time": int(start_time.timestamp()), "start_price": first.start.val,
            "observed_through": int(source[-1].date.timestamp()),
            "available_at": int(self._strict_as_of().timestamp()),
            "pen_count": len(remaining), "confirmed_pen_count": sum(p.is_done() for p in remaining),
            "bar_count": len(source), "high": max(bar.h for bar in source), "low": min(bar.l for bar in source),
            "candidate_end_pen": tail.candidate_index,
            "preview_end_pen": tail.projection_index,
            "end_confirmed": False,
        })
        return result

    def _strict_as_of(self):
        values = self.kline_processor.klines
        if not values:
            raise ValueError("strict structure requires source klines")
        last = values[-1].date
        return max(last, self._stroke_close_times.get(last, last))

    def _strict_price_quantum(self):
        from decimal import Decimal, DecimalException

        raw = self.config.get("structure_price_quantum")
        if raw is None:
            raise ValueError("strict structure requires price-basis quantum metadata")
        try:
            price_quantum = Decimal(str(raw))
        except (DecimalException, ValueError) as exc:
            raise ValueError(
                "strict structure requires positive finite price quantum"
            ) from exc
        if not price_quantum.is_finite() or price_quantum <= 0:
            raise ValueError("strict structure requires positive finite price quantum")
        if self._strict_price_quantum_value is None:
            self._strict_price_quantum_value = price_quantum
        elif self._strict_price_quantum_value != price_quantum:
            raise ValueError("price quantum changed within CL lifecycle")
        return price_quantum

    def _strict_price_basis_revision(self):
        value = self.config.get("price_basis_revision")
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError("strict structure requires price_basis_revision")
        return value

    def _strict_registry(self):
        from chanlun.core.segment_evidence import UnitLockRegistry

        price_basis_revision = self._strict_price_basis_revision()
        if self._strict_unit_registry is None:
            self._strict_unit_registry = UnitLockRegistry(
                price_basis_revision, scope=(self.market or "unknown", self.code, self.frequency)
            )
        elif self._strict_unit_registry.price_basis_revision != price_basis_revision:
            raise ValueError("price basis changed within CL lifecycle")
        return self._strict_unit_registry

    def _validate_strict_structure_metadata(self) -> None:
        """返回缓存事实前重新校验不可变运行时元数据。"""

        self._strict_registry()
        self._strict_price_quantum()

    def _strict_config_revision(self) -> str:
        value = self.config.get("strict_config_revision")
        if (
            not isinstance(value, str)
            or not value.strip()
            or value != value.strip()
        ):
            raise ValueError("strict_config_revision must be a non-empty string")
        return value

    def get_segment_units(self):
        return self.structure_analysis().units

    def get_native_centers(self):
        return deepcopy(self.structure_analysis().center_result)

    @_strict_runtime_locked
    def structure_strength(self):
        """同一行情修订内，点位、盘整背驰和低周期笔共用同一份原始 MACD。"""
        from chanlun.core.macd_htf import MacdStrengthProvider
        if "strength" not in self._strict_structure_memo:
            self._strict_structure_memo["strength"] = MacdStrengthProvider(self, source_bars=self.kline_processor.klines)
        return self._strict_structure_memo["strength"]

    @_strict_runtime_locked
    def structure_analysis(self):
        """在同一行情修订内共用中枢和确认时钟。"""
        from chanlun.core.structure_analysis import StructureAnalysis
        self._validate_strict_structure_metadata()
        if "geometry_error" in self._strict_structure_memo:
            raise ValueError("segment geometry is unavailable: " + self._strict_structure_memo["geometry_error"])
        if "structure" not in self._strict_structure_memo:
            self._strict_structure_memo["structure"] = StructureAnalysis(self, source_bars=self.kline_processor.klines)
        return self._strict_structure_memo["structure"]

    @_strict_runtime_locked
    def release_strict_evidence_cache(self) -> None:
        self._strict_structure_memo.clear()


__all__ = ("CL",)
