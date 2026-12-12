import datetime
import math
from typing import List
import numpy as np
import pandas as pd
from chanlun.core.types import Kline
from chanlun.tools.log_util import LogUtil


class KlineDataProcessor:
    """
    K线数据处理器
    封装了K线数据的存储、预处理和增量更新的全部逻辑。
    """

    def __init__(self, start_datetime: datetime.datetime = None):
        """
        初始化K线数据处理器

        参数
            start_datetime (datetime.datetime, optional): 过滤此时间之前的数据. 默认为 None.
        """
        self.klines: List[Kline] = []
        self.start_datetime = start_datetime

    @staticmethod
    def _finite_volume(volume) -> float:
        """成交量缺失、非法或非有限时归零，避免污染后续合并与指标。"""
        try:
            value = float(volume)
        except (TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) else 0.0

    def process_kline(self, klines_df: pd.DataFrame) -> List[Kline]:
        """预处理行情帧，返回新增和更新的 K 线。"""
        if klines_df is None or klines_df.empty:
            LogUtil.warning("输入的K线数据为空，不进行处理。")
            return []
        processed = self._preprocess(klines_df)
        if processed.empty:
            return []
        increment = self._update_internal_klines(self._convert(processed))
        if increment:
            LogUtil.debug(lambda: f"KlineProcessor: 增量 {len(increment)} 条，末根 {increment[-1].date}")
        return increment

    def process_kline_values(
        self,
        date,
        open_,
        high,
        low,
        close,
        volume=0.0,
    ) -> List[Kline]:
        """处理单根已规范化 K 线的快速路径。

        前向回放每次只输入一根可见 K 线。若每根都构造单行 DataFrame，大部分时间
        会耗在 pandas 上；本路径直接创建等价 ``Kline`` 对象，再复用规范的内部
        追加和更新逻辑。
        """
        if date is None:
            return []
        ts = pd.Timestamp(date)
        if self.start_datetime is not None:
            start_ts = pd.Timestamp(self.start_datetime)
            if ts.tzinfo is not None and start_ts.tzinfo is None:
                start_ts = start_ts.tz_localize(ts.tzinfo)
            elif ts.tzinfo is None and start_ts.tzinfo is not None:
                ts = ts.tz_localize(start_ts.tzinfo)
            if ts < start_ts:
                return []
        vol = self._finite_volume(volume)
        # 缺失的价格优先使用上一根 K 线的同一价格，再用本根的有效价格补齐。
        # 两者都缺失时跳过这根 K 线，避免无效极值进入笔和 MACD 计算。
        def _to_float(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return float("nan")

        o_, h_, l_, c_ = map(_to_float, (open_, high, low, close))
        if not (math.isfinite(o_) and math.isfinite(h_)
                and math.isfinite(l_) and math.isfinite(c_)):
            prev = self.klines[-1] if self.klines else None

            def _fill(v, prev_v):
                if math.isfinite(v):
                    return v
                if prev_v is not None and math.isfinite(prev_v):
                    return prev_v
                for cand in (c_, o_, h_, l_):
                    if cand is not None and math.isfinite(cand):
                        return cand
                return None

            o_ = _fill(o_, prev.o if prev else None)
            c_ = _fill(c_, prev.c if prev else None)
            h_ = _fill(h_, prev.h if prev else None)
            l_ = _fill(l_, prev.l if prev else None)
            if None in (o_, h_, l_, c_):
                return []  # 没有可用于补齐的有效价格
        kline = Kline(
            index=0,
            date=ts,
            h=h_,
            l=l_,
            o=o_,
            c=c_,
            a=vol,
        )
        return self._update_internal_klines([kline])

    def _preprocess(self, klines_df: pd.DataFrame) -> pd.DataFrame:
        """预处理K线数据 (排序, 类型转换, 时间过滤, 增量剪切)。

        已有 self.klines 时先按 last_date 把传入帧裁到尾段，再对小切片做
        copy + to_numeric + sort，避免对全 N 行做无用重活（tick 更新场景里
        前 N-1 行最终都会被丢弃）。

        参数
            klines_df (pd.DataFrame): 原始K线数据 (可能是全量或增量)。

        返回值
            pd.DataFrame: 经过预处理和剪切的K线数据 (仅包含增量部分)。
        """
        # ---- 快速路径：已有数据时先粗筛到尾段 ----
        if self.klines:
            last_date = self.klines[-1].date
            date_col = klines_df['date']
            # 仅为比较把 date 列规范成 datetime（不动数值列，不 copy 整帧）；
            # 下方裁到尾段后的 copy 路径会对 klines['date'] 再正式转换一次。
            if not pd.api.types.is_datetime64_any_dtype(date_col):
                date_col = pd.to_datetime(date_col)

            # 跨时区比较保护
            last_ts = pd.Timestamp(last_date)
            df_is_tz_aware = isinstance(date_col.dtype, pd.DatetimeTZDtype)
            if df_is_tz_aware:
                if last_ts.tzinfo is None:
                    last_ts = last_ts.tz_localize(date_col.dt.tz)
                else:
                    last_ts = last_ts.tz_convert(date_col.dt.tz)
            else:
                if last_ts.tzinfo is not None:
                    last_ts = last_ts.tz_convert('UTC').tz_localize(None)

            # 有序用 searchsorted O(log N)，无序退回 boolean mask
            if date_col.is_monotonic_increasing:
                idx = date_col.searchsorted(last_ts, side='left')
                klines_df = klines_df.iloc[idx:]
            else:
                # date_col 与 klines_df 同 index，boolean mask 自动对齐
                klines_df = klines_df[date_col >= last_ts]

            if klines_df.empty:
                return pd.DataFrame()

        # ---- 此时帧已裁到尾段（或首次加载的全量），再做完整预处理 ----
        klines = klines_df.copy()

        if 'date' in klines.columns and not pd.api.types.is_datetime64_any_dtype(klines['date']):
            klines['date'] = pd.to_datetime(klines['date'])

        for col in ("high", "low", "open", "close", "volume"):
            if col in klines and not pd.api.types.is_numeric_dtype(klines[col]):
                klines[col] = pd.to_numeric(klines[col], errors="coerce")

        if not klines['date'].is_monotonic_increasing:
            klines = klines.sort_values('date').reset_index(drop=True)

        # 按设定的起始时间过滤（首次加载路径仍正常生效；尾段路径里尾段行
        # 必然晚于 last_date >= start_datetime，此过滤不会误删，仅为语义完备）
        if self.start_datetime:
            klines = klines[klines['date'] >= self.start_datetime]
            if klines.empty:
                return pd.DataFrame()

        return klines

    def _convert(self, df: pd.DataFrame) -> List[Kline]:
        """价格缺失时只用已知值补齐，不从未来的 K 线取价。"""
        _ohlc_cols = ["open", "high", "low", "close"]
        numeric_ohlc = df[_ohlc_cols]
        has_nonfinite = not np.isfinite(
            numeric_ohlc.to_numpy(dtype=float, copy=False, na_value=float("nan"))
        ).all()
        if has_nonfinite:
            df = df.copy()
            sanitized = numeric_ohlc.replace(
                [float("inf"), float("-inf")], float("nan")
            )
            # 禁止沿时间轴 bfill：首根坏数据若从未来价格反填，会改变先前已知的价格，
            # 且与逐根 process_kline_values 的“无前根则丢弃”语义不一致。
            sanitized = sanitized.ffill()
            if self.klines:
                prev = self.klines[-1]
                sanitized = sanitized.fillna(
                    {
                        "open": prev.o,
                        "high": prev.h,
                        "low": prev.l,
                        "close": prev.c,
                    }
                )
            priority = [c for c in ("close", "open", "high", "low") if c in sanitized]
            row_fallback = sanitized[priority].bfill(axis=1).iloc[:, 0]
            for col in _ohlc_cols:
                sanitized[col] = sanitized[col].fillna(row_fallback)
            valid_rows = sanitized.notna().all(axis=1)
            if not bool(valid_rows.all()):
                LogUtil.warning(
                    f"KlineProcessor: 丢弃 {int((~valid_rows).sum())} 条 OHLC 全非有限数据"
                )
                df = df.loc[valid_rows].copy()
                sanitized = sanitized.loc[valid_rows]
            if df.empty:
                return []
            df[_ohlc_cols] = sanitized
        return [
            Kline(
                index=0, date=row.date, h=float(row.high), l=float(row.low),
                o=float(row.open), c=float(row.close),
                a=self._finite_volume(getattr(row, "volume", None)),
            )
            for row in df.itertuples(index=False)
        ]

    def _update_internal_klines(self, new_klines: List[Kline]) -> List[Kline]:
        """预处理后只可能覆盖末根或直接追加，索引始终与列表下标一致。"""
        if not new_klines:
            return []
        start = len(self.klines)
        if self.klines:
            last = self.klines[-1].date
            first = new_klines[0].date
            if first < last:
                raise ValueError(f"K线更新逻辑错误：传入的K线日期 {first} 早于内部最新日期 {last}")
            if first == last:
                start -= 1
        for index, kline in enumerate(new_klines, start):
            kline.index = index
        self.klines[start:] = new_klines
        return new_klines
