# -*- coding: utf-8 -*-
"""
技术指标计算模块 - MACD 高精度修正版

支持增量更新（Tick 级更新最后一根、Bar 级新增 K 线），避免每次全量重算。
"""
import math
from typing import List, Dict
import pandas as pd
from chanlun.core.types import Kline


class MACD:
    """
    MACD指标计算类（支持增量更新）
    """

    def __init__(self, fast_period: int = 12, slow_period: int = 26, signal_period: int = 9, china_mode: bool = True):
        """
        参数
            fast_period: 快线周期
            slow_period: 慢线周期
            signal_period: 信号线周期
            china_mode: 是否使用国内软件标准 (默认 True, (DIF-DEA)*2)
        """
        self.fast_period = fast_period
        self.slow_period = slow_period
        self.signal_period = signal_period
        self.china_mode = china_mode

        # EMA 增量计算的衰减系数
        self.fast_alpha = 2 / (self.fast_period + 1)
        self.slow_alpha = 2 / (self.slow_period + 1)
        self.signal_alpha = 2 / (self.signal_period + 1)

        self._reset_data()

    def process_macd(self, klines: List[Kline]):
        """首根没有前置 EMA。其余更新都先重算旧末根，再计算新增的 K 线。"""
        count = len(klines)
        if not count:
            self._reset_data()
            return

        previous = self._last_kline_count
        if previous < 2 or count < previous:
            self.process_closes([k.c for k in klines])
            return
        self._rollback_state()
        self._incremental_calculation(klines[previous - 1])
        for k in klines[previous:]:
            self._ema_fast_val_prev = self._ema_fast_val
            self._ema_slow_val_prev = self._ema_slow_val
            self._dea_val_prev = self._dea_val
            self._incremental_calculation(k)
        self._last_kline_count = count

    def process_closes(self, closes):
        """使用收盘序列全量初始化，首屏预览和正式图表共用。"""
        if not len(closes):
            self._reset_data()
            return
        close_prices = pd.Series(closes, dtype="float64", copy=False)

        ema_fast = close_prices.ewm(span=self.fast_period, adjust=False).mean()
        ema_slow = close_prices.ewm(span=self.slow_period, adjust=False).mean()

        dif_series = ema_fast - ema_slow
        dea_series = dif_series.ewm(span=self.signal_period, adjust=False).mean()

        dif_series = dif_series.fillna(0)
        dea_series = dea_series.fillna(0)
        self.dif = dif_series.tolist()
        self.dea = dea_series.tolist()
        hist_series = (dif_series - dea_series) * (2 if self.china_mode else 1)
        self.hist = hist_series.fillna(0).tolist()

        self._ema_fast_val = ema_fast.iloc[-1]
        self._ema_slow_val = ema_slow.iloc[-1]
        self._dea_val = dea_series.iloc[-1]
        if len(close_prices) > 1:
            self._ema_fast_val_prev = ema_fast.iloc[-2]
            self._ema_slow_val_prev = ema_slow.iloc[-2]
            self._dea_val_prev = dea_series.iloc[-2]
        self._last_finite_close = next(
            (price for price in reversed(close_prices.to_numpy()) if math.isfinite(price)), None
        )
        self._last_kline_count = len(close_prices)

        self.hist_area = []
        self._calculate_hist_area_incremental(self.hist, start_index=0)

    def _incremental_calculation(self, kline: Kline):
        """增量单根计算 (手动实现 EMA 公式)"""
        close = kline.c
        # §2.1: 增量路径原无 NaN 防护(全量路径有 fillna)。close=NaN/Inf 会让 new_ema 全 NaN 并
        # 污染 _ema_*_val 基准 → 之后每根 hist/dif/dea 永久 NaN → query_macd_ld 全 NaN → 背驰恒
        # 判不出 → 1/2 类买卖点静默消失(E2E 实证)。坏 bar 用最近有限 close 顶替(不填 0 免假跳变)。
        if not math.isfinite(close):
            _fb = getattr(self, "_last_finite_close", None)
            close = _fb if (_fb is not None and math.isfinite(_fb)) else self._ema_fast_val_prev
        else:
            self._last_finite_close = close

        # 基准统一用 _prev：Tick 更新基准是 N-1；新增 Bar 时 process_macd
        # 循环已把 N 滚成 prev，故两种模式都以 _prev 为基准。
        base_fast = self._ema_fast_val_prev
        base_slow = self._ema_slow_val_prev
        base_dea = self._dea_val_prev

        # 计算式：今日指数均线 = 平滑系数 × 当前价格 + (1 - 平滑系数) × 前值。
        new_ema_fast = (close * self.fast_alpha) + (base_fast * (1 - self.fast_alpha))
        new_ema_slow = (close * self.slow_alpha) + (base_slow * (1 - self.slow_alpha))
        new_dif = new_ema_fast - new_ema_slow
        # DEA 是对 DIF 的 EMA
        new_dea = (new_dif * self.signal_alpha) + (base_dea * (1 - self.signal_alpha))

        new_hist = (new_dif - new_dea)
        if self.china_mode:
            new_hist *= 2

        self._ema_fast_val = new_ema_fast
        self._ema_slow_val = new_ema_slow
        self._dea_val = new_dea

        # Tick 更新模式下列表已在 _rollback_state pop 过，两种模式都用 append。
        self.dif.append(new_dif)
        self.dea.append(new_dea)
        self.hist.append(new_hist)

        self._calculate_hist_area_incremental(self.hist, start_index=len(self.hist) - 1)

    def _rollback_state(self):
        """当检测到是更新当前 Bar 时，移除列表最后一位，准备重新计算"""
        if self.dif:
            self.dif.pop()
            self.dea.pop()
            self.hist.pop()
            self.hist_area.pop()

    def _calculate_hist_area_incremental(self, hist_data: List[float], start_index: int):
        """同号累加、反向重置。零柱沿用前值，面积本身的符号即最近非零柱的方向。"""
        area = self.hist_area[start_index - 1] if start_index else 0.0
        for i in range(start_index, len(hist_data)):
            value = hist_data[i]
            if abs(value) >= 1e-9:
                area = area + value if (area > 0) == (value > 0) else value
            self.hist_area.append(area)

    def _reset_data(self):
        self.dif, self.dea, self.hist, self.hist_area = [], [], [], []
        self._last_kline_count = 0
        self._last_finite_close = None
        self._ema_fast_val = 0.0
        self._ema_fast_val_prev = 0.0
        self._ema_slow_val = 0.0
        self._ema_slow_val_prev = 0.0
        self._dea_val = 0.0
        self._dea_val_prev = 0.0

    def get_results(self) -> Dict[str, Dict[str, List[float]]]:
        return {
            'macd': {
                'dif': self.dif,
                'dea': self.dea,
                'hist': self.hist,
                'hist_area': self.hist_area
            }
        }
