# -*- coding: utf-8 -*-
"""
缠论K线包含关系处理模块（支持增量更新）
"""
from copy import copy
from dataclasses import dataclass
from typing import List
from chanlun.core.types import Kline, CLKline


@dataclass(frozen=True)
class InitialSourceAlternatives:
    """初始前情缺失时，同一价格几何对应的两种原始 K 线归属。"""

    geometry: tuple
    up_sources: tuple[int, ...]
    down_sources: tuple[int, ...]


class CL_Kline_Process:
    """
    处理原始K线的包含关系，并将结果维护在内部的 ``self.cl_klines`` 中。

    该类不是“传入列表 -> 返回结果列表”的纯函数，而是一个有状态的增量更新器：
    - 输入 ``src_klines`` 用于驱动内部 ``cl_klines`` 状态更新
    - 结果由调用方通过 ``self.cl_klines`` 读取
    - 支持对最后一根原始K线进行同 index 的数值更新（re-paint）
    """

    def __init__(self, *, _initial_direction=None):
        self.cl_klines: List[CLKline] = []
        # 跟踪最后一个已处理的 *原始* K线索引
        self._last_src_kline_index: int = -1
        # 供下游增量计算使用的进程内数据代次。每次实际处理新增/更新原始 K 后
        # 单调递增；旧 pickle 没有该字段时由 property 安全回退到 0。
        self._structure_revision: int = 0
        # 缺少前一组非包含 K 线时，同时保留向上与向下假设，只发布共有几何和相应左肩证据。
        self._initial_direction = _initial_direction
        self._initial_variants = ()
        self._initial_signature = None
        self._initial_common_offset = None
        self._initial_left_contexts = ()
        self.initial_context_unresolved = False
        self.initial_excluded_raw_count = 0
        self.initial_source_alternatives: tuple[InitialSourceAlternatives, ...] = ()

    @property
    def structure_revision(self) -> int:
        """返回当前包含处理结果的数据代次。"""

        return int(getattr(self, "_structure_revision", 0))

    def _need_merge(self, k1: Kline | CLKline, k2: Kline) -> bool:
        """判断两根缠论K线是否存在包含关系"""
        k1_contains_k2 = k1.h >= k2.h and k1.l <= k2.l
        k2_contains_k1 = k2.h >= k1.h and k2.l <= k1.l
        return k1_contains_k2 or k2_contains_k1

    def _merge_direction(self, last: CLKline) -> str:
        """沿用上次合并方向，或从最近两根非包含 K 线判定。"""
        if last.up_qs is not None:
            return last.up_qs
        if len(self.cl_klines) >= 2:
            previous = self.cl_klines[-2]
            if last.h > previous.h and last.l > previous.l:
                return "up"
            if last.h < previous.h and last.l < previous.l:
                return "down"
        if self._initial_direction in ("up", "down"):
            return self._initial_direction
        raise ValueError("inclusion direction requires prior non-included context")

    @staticmethod
    def _initial_geometry(k):
        # 以高低价判定分型，保留同价极值各自的实际位置。两种初始方向共同确认的左肩可直接使用。
        return k.h, k.l, k.date, k.k_index

    def _process_without_initial_context(self, src_klines):
        signature = tuple((k.index, k.date, k.h, k.l, k.o, k.c, k.a) for k in src_klines[:2])
        if signature != self._initial_signature:
            self._initial_signature = signature
            self._initial_variants = tuple(CL_Kline_Process(_initial_direction=d) for d in ('up', 'down'))
            self._initial_common_offset = None
            self._initial_left_contexts = ()
            self.initial_source_alternatives = ()
            self.cl_klines.clear()
        for variant in self._initial_variants:
            variant.process_cl_klines(src_klines)
        first = self._initial_variants[0]
        offset = self._initial_common_offset
        if offset is None:
            other = self._initial_variants[1]
            common = 0
            for left, right in zip(reversed(first.cl_klines), reversed(other.cl_klines)):
                if self._initial_geometry(left) != self._initial_geometry(right):
                    break
                common += 1
            offset = len(first.cl_klines) - common
            other_offset = len(other.cl_klines) - common
            self._initial_left_contexts = (
                (first.cl_klines[offset - 1], other.cl_klines[other_offset - 1])
                if common and offset > 0 and other_offset > 0 else ()
            )
            self.initial_source_alternatives = tuple(
                InitialSourceAlternatives(
                    self._initial_geometry(left),
                    tuple(k.index for k in left.klines),
                    tuple(k.index for k in right.klines),
                )
                for left, right in zip(first.cl_klines[offset:], other.cl_klines[len(other.cl_klines) - common:])
                if tuple(k.index for k in left.klines) != tuple(k.index for k in right.klines)
            )
            self.cl_klines.clear()
            # 至少保留两个共同的已闭合前情，再加活动末 K。盘中末 K
            # 并回前一根时，合并方向仍由共同前情决定。
            if common >= 3:
                self._initial_common_offset = offset
                self._initial_variants = (first,)
        # 确定共同前情之后只更新尾部，不在每根行情上重复制全部历史。
        # 盘中原先独立的末 K 更新后，可能并回前一根；共同后缀会缩短。
        # 必须从新旧尾部中更早的位置重建，不能留下旧的倒数第二根。
        context_count = int(bool(self._initial_left_contexts))
        common_count = len(first.cl_klines) - offset + context_count
        refresh = max(0, min(len(self.cl_klines), common_count) - 1)
        del self.cl_klines[refresh:]
        if context_count and refresh == 0:
            context = copy(self._initial_left_contexts[0])
            context.index = 0
            context.initial_context_alternatives = self._initial_left_contexts
            self.cl_klines.append(context)
        for k in first.cl_klines[offset + max(0, refresh - context_count):]:
            shared = copy(k)
            shared.index = len(self.cl_klines)
            self.cl_klines.append(shared)
        self.initial_context_unresolved = True
        # 排除于共同几何的初始来源仍可作为多候选左肩被引用。
        self.initial_excluded_raw_count = (first.cl_klines[offset].klines[0].index
                                           if offset < len(first.cl_klines) else len(src_klines))
        self._last_src_kline_index = src_klines[-1].index
        self._structure_revision = self.structure_revision + 1

    def _merge_klines(self, k1: CLKline, k2: Kline, previous_tail: CLKline | None) -> CLKline:
        """将一根原始 K 线并入当前末根，跨批次保留旧快照。"""
        direction = self._merge_direction(k1)
        if direction == 'up':
            # 向上合并：高取高、低取高
            h, l = max(k1.h, k2.h), max(k1.l, k2.l)
            o, c = l, h  # 缠论合并K线不强调OC，仅示意性赋值
            date, k_index = (k1.date, k1.k_index) if k1.h > k2.h else (k2.date, k2.index)
        else:  # 向下
            # 向下合并：高取低、低取低
            h, l = min(k1.h, k2.h), min(k1.l, k2.l)
            o, c = h, l
            date, k_index = (k1.date, k1.k_index) if k1.l < k2.l else (k2.date, k2.index)

        # 上一次发布的尾部可能仍被分型和图表引用。只有本轮新建的列表可以原地追加。
        sources = k1.klines.copy() if k1 is previous_tail else k1.klines
        sources.append(k2)
        merged = CLKline(
            # k_index 落在原始K线坐标系，供 MACD 切片、角度计算使用
            k_index=k_index, date=date, h=h, l=l, o=o, c=c, a=k1.a + k2.a,
            klines=sources,
            # index 保持缠论K线序号稳定，供 BiCalculator 增量回退与成笔距离判断使用
            index=k1.index,
            _n=k1.n + 1,
            _q=k1.q
        )
        merged.up_qs = direction
        return merged

    def _process_one_kline(self, current: Kline, previous_tail: CLKline | None):
        last = self.cl_klines[-1] if self.cl_klines else None
        gap = last is not None and (current.l > last.h or current.h < last.l)
        if last is not None and not gap and self._need_merge(last, current):
            self.cl_klines[-1] = self._merge_klines(last, current, previous_tail)
        else:
            self.cl_klines.append(CLKline(
                k_index=current.index, date=current.date,
                h=current.h, l=current.l, o=current.o, c=current.c, a=current.a,
                klines=[current], index=len(self.cl_klines), _n=1, _q=gap,
            ))
        self._last_src_kline_index = current.index

    def process_cl_klines(self, src_klines: List[Kline]):
        """
        基于原始K线序列增量更新内部 ``self.cl_klines`` 状态。

        注意：
        - 该方法的结果保存在 ``self.cl_klines`` 中
        - 调用方不应依赖其返回值
        - 传入的 ``src_klines`` 用于驱动内部状态更新，而不是作为纯函数输入返回新列表
        """
        if not src_klines:
            return

        if self._initial_direction is None:
            ambiguous = len(src_klines) >= 2 and self._need_merge(src_klines[0], src_klines[1])
            if ambiguous:
                self._process_without_initial_context(src_klines)
                return
            if self.initial_context_unresolved:
                # 前两根被行情修订或补充前情后，重新按已知上下文构建。
                self.cl_klines.clear()
                self._last_src_kline_index = -1
                self._initial_variants = ()
                self._initial_signature = None
                self._initial_common_offset = None
                self._initial_left_contexts = ()
                self.initial_context_unresolved = False
                self.initial_excluded_raw_count = 0
                self.initial_source_alternatives = ()

        # 原始 K 线索引与下标一致，只需重放旧末根所属的包含组，再接上新增部分。
        start = max(0, self._last_src_kline_index)
        previous_tail = self.cl_klines[-1] if self.cl_klines else None
        processed = False
        for current in src_klines[start:]:
            if current.index < self._last_src_kline_index:
                continue
            if current.index == self._last_src_kline_index and self.cl_klines:
                dirty = self.cl_klines.pop()
                previous_tail = self.cl_klines[-1] if self.cl_klines else None
                for original in dirty.klines:
                    if original.index < current.index:
                        self._process_one_kline(original, previous_tail)
            self._process_one_kline(current, previous_tail)
            processed = True

        if processed:
            self._structure_revision = self.structure_revision + 1
