"""记录笔与线段的确认证据，复用实时线段或从冻结笔独立复核。"""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from threading import RLock
from types import SimpleNamespace

from chanlun.core.types import BI
from chanlun.core.types.structure import ConstituentUnit, SourceKind, stable_structure_id


@dataclass(frozen=True)
class PendingBoundary:
    reason: str
    candidate_index: int
    # 第一特征序列分型实际出现时，F2 的优先级才开始生效。保留它的来源，以便核查之前已经完成的候选。
    first_sequence: tuple["FeatureEvidence", ...] = ()


@dataclass(frozen=True)
class SegmentTail:
    start_index: int | None
    direction: str | None
    reason: str
    candidate_index: int | None = None
    # 显示状态不能作为边界证明，也不能单独确认线段。
    projection_index: int | None = None
    projection_reason: str | None = None
    observed_end_index: int | None = None
    # 前段的第一种直接证据可能确立跨多根原始笔的标准化延续，预览也须保留这部分。
    minimum_end_index: int | None = None


@dataclass(frozen=True)
class SourcePens:
    """使用持久化结构拼接来源笔，避免反复复制列表造成平方开销。"""

    left: object
    right: object
    count: int

    @classmethod
    def join(cls, left, right):
        return cls(left, right, len(left) + len(right))

    def __len__(self):
        return self.count

    def __iter__(self):
        stack = [self]
        while stack:
            item = stack.pop()
            if isinstance(item, SourcePens):
                stack.extend((item.right, item.left))
            else:
                yield from item


@dataclass(frozen=True)
class FeatureEvidence:
    low: object
    high: object
    source_indices: tuple[int, ...]
    low_source_index: int
    high_source_index: int

    @classmethod
    def from_element(cls, element):
        sources = element.get("merged_bis", [element["bi"]])
        # 价格完全相同时保留较早的来源。按当前约定，中间特征元素的边界由该来源给出。
        # pivot_stem 用于解释左参照，其较早的价格来源不能替换后续中间元素给出的实际边界。
        low = element.get("_low_source_index")
        high = element.get("_high_source_index")
        if low is None:
            low = next(b.index for b in sources if b.low == element["low"])
        if high is None:
            high = next(b.index for b in sources if b.high == element["high"])
        return cls(
            element["low"], element["high"], tuple(b.index for b in sources), low, high
        )


@dataclass(frozen=True)
class FeatureGapEvidence:
    """同时保存原始反向笔和标准化区间，用于区分普通重叠与首笔完全覆盖左参照的情形。"""

    raw_first: FeatureEvidence
    raw_gap: bool
    standard_gap: bool
    basis: str

    @property
    def effective_gap(self):
        return self.raw_gap if self.basis == "protected-first-reversal" else self.standard_gap


@dataclass(frozen=True)
class ObservationOriginEvidence:
    """在首个线段证明形成前，最初选取的临时观察起点已经失效。

    这里记录的是起点选择依据，不另造笔或增设线段。首个可接纳证明的时刻不得早于起点选择见证。
    """

    initial_index: int
    selected_index: int
    witness_index: int


@dataclass(frozen=True)
class SecondFeatureBreakEvidence:
    """记录第二特征序列分型，并保留包含处理前的首笔极值、突破见证和被否决的转折。"""

    fractal: tuple[FeatureEvidence, ...]
    first_pen_index: int
    reference_index: int
    fractal_witness_index: int
    outcome: str
    outcome_witness_index: int


@dataclass(frozen=True)
class FirstPenBreakEvidence:
    """按用户于 2026-09-21 选定的规则确定标准化延续的边界。

    记录原始首笔及延伸笔出现前的有效同侧区间。保留极值来源和全部被合并的笔索引，原 BI 几何仍可追溯。
    """

    first_pen_index: int
    effective_first: FeatureEvidence
    extension_index: int


@dataclass(frozen=True)
class DirectFirstBreakEvidence:
    """保存首笔破坏、第一与第三笔重叠以及同侧包含更新后的边界，索引均指向原始笔。"""

    first_pen_index: int
    reference_index: int
    overlap_third_index: int
    extension_index: int
    predecessor_key: tuple[int, int, str]


@dataclass(frozen=True)
class ReverseSegmentEvidence:
    """记录从固定起点独立确认的反向线段，以它的破坏证据确认前段结束。"""

    first_pen_index: int
    reference_index: int
    overlap_third_index: int
    predecessor_key: tuple[int, int, str]
    successor: "SegmentEvidence"


@dataclass(frozen=True)
class ReturnSegmentEvidence:
    """记录已经完成、仍处于破坏笔起点以内的同向返回段，作为前段结束的内部证据。"""

    first_pen_index: int
    reference_index: int
    overlap_third_index: int
    predecessor_key: tuple[int, int, str]
    return_proofs: tuple["SegmentEvidence", ...]


@dataclass(frozen=True)
class FirstPenContinuationEvidence:
    """首笔破坏后的延续包括回到同价起点之后、在包含关系中出现的越出。

    此证明不是三元素特征分型。保留边界前的合格参照及原始第一笔、第三笔和延伸笔。
    外层 SegmentEvidence 记录见证发生时的有效区间，后来出现的包含不能抹去已经成立的完成事实。
    """

    first_pen_index: int
    third_pen_index: int
    extension_index: int
    reference: FeatureEvidence
    reference_context: str


@dataclass(frozen=True)
class SegmentEvidence:
    start_index: int
    end_index: int
    direction: str
    rule: str
    witness_index: int
    first_sequence: tuple[FeatureEvidence, ...] = ()
    second_sequence: tuple[FeatureEvidence, ...] = ()
    # 沿用公开的旧字段名表示最终核验的第一种或第二种情况。
    # gap_context 单独保留原始区间和标准化区间的事实。
    initial_gap: bool = False
    # 后继段继承父段第二特征序列的破坏证据。
    parent_key: tuple[int, int, str] | None = None
    # 暂定端点可随同向包含笔链移动。实际区间仍取原始笔，并保留链外左参照。
    pivot_stem: FeatureEvidence | None = None
    # 继承的第二特征序列分型沿用父段上下文，不套用普通首反向笔例外，也不要求第三特征序列。
    gap_context: FeatureGapEvidence | None = None
    origin_evidence: ObservationOriginEvidence | None = None
    reference_mode: str = "record"
    second_sequence_breaks: tuple[SecondFeatureBreakEvidence, ...] = ()
    first_break_witness_index: int | None = None
    # 独立确认的反向延续也可证明前段结束。
    predecessor_key: tuple[int, int, str] | None = None
    # 不满足常规条件的三元素上下文不能直接标作顶分型或底分型。
    # 这种情况必须有可独立核验的原始首笔破坏证明。
    direct_first_break: DirectFirstBreakEvidence | None = None
    reverse_segment: ReverseSegmentEvidence | None = None
    return_segment: ReturnSegmentEvidence | None = None
    first_pen_continuation: FirstPenContinuationEvidence | None = None
    first_break_evidence: FirstPenBreakEvidence | None = None

    @property
    def key(self):
        return self.start_index, self.end_index, self.direction


def confirmation_time(strokes, start, end):
    """构成连贯证明的每根原始笔都须提供已收盘证据。

    位置最靠后的笔不一定最晚确认。辅助笔、被包含的笔和段内主体笔一样，只要尚未锁定，就不能确认整条证明。
    """
    times = []
    for i in range(start, end + 1):
        stroke = strokes[i]
        when = getattr(stroke, "locked_at", None)
        if when is None or getattr(stroke, "selection_pending", False):
            return None
        times.append(when)
    return max(times) if times else None


class UnitLockRegistry:
    """记录每个稳定单元首次获得的因果确认时间。"""

    def __init__(self, price_basis_revision: str, *, scope: tuple[str, ...] = ()) -> None:
        if (
            not isinstance(price_basis_revision, str)
            or not price_basis_revision.strip()
            or price_basis_revision != price_basis_revision.strip()
        ):
            raise ValueError("price_basis_revision is required")
        self.price_basis_revision = price_basis_revision
        if not isinstance(scope, tuple) or any(not isinstance(v, str) or not v for v in scope):
            raise ValueError("unit scope must contain nonempty strings")
        self.scope = scope
        self._confirmed_at: dict[str, datetime] = {}

    def confirmed_at(self, unit_id: str, locked_at: datetime) -> datetime:
        previous = self._confirmed_at.setdefault(unit_id, locked_at)
        if previous != locked_at:
            raise ValueError("locked unit confirmation time changed")
        return previous

def _normalize_quantum(price_quantum) -> Decimal:
    try:
        value = Decimal(str(price_quantum))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("price_quantum must be positive") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError("price_quantum must be positive")
    return value


def _tick(value, price_quantum: Decimal) -> int:
    try:
        normalized = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("line endpoint must be a finite price") from exc
    if not normalized.is_finite():
        raise ValueError("line endpoint must be a finite price")
    return int(
        (normalized / price_quantum).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def _line_price_range(line, quantum, constituents):
    """从线段的组成笔提取实际高低价和发生时刻，单独保留结构端点坐标。"""
    first = (_tick(line.start.val, quantum), line.start.k.date)
    last = (_tick(line.end.val, quantum), line.end.k.date)
    start_line = getattr(line, "start_line", None)
    end_line = getattr(line, "end_line", None)
    if start_line is None and end_line is None:
        points = (first, last)
    else:
        if start_line is None or end_line is None or constituents is None:
            raise ValueError("segment requires complete constituent stroke evidence")
        (start, end) = (start_line.index, end_line.index)
        if type(start) is not int or type(end) is not int or end < start:
            raise ValueError("segment constituent indices must be ordered integers")
        try:
            children = tuple((constituents[index] for index in range(start, end + 1)))
        except KeyError as exc:
            raise ValueError("segment constituent stroke evidence has a gap") from exc
        points = [first]
        for offset, child in enumerate(children):
            child_start = (_tick(child.start.val, quantum), child.start.k.date)
            child_end = (_tick(child.end.val, quantum), child.end.k.date)
            if child_start != points[-1] or child_end[1] < child_start[1]:
                raise ValueError("segment constituent strokes must be contiguous")
            expected_direction = (
                line.type if offset % 2 == 0 else "down" if line.type == "up" else "up"
            )
            if child.type != expected_direction:
                raise ValueError("segment constituent stroke directions must alternate")
            points.append(child_end)
        if points[-1] != last or children[-1].type != line.type:
            raise ValueError("segment constituents must exactly cover its endpoints")
    low = min((price for (price, _) in points))
    high = max((price for (price, _) in points))
    low_at = max((moment for (price, moment) in points if price == low))
    high_at = max((moment for (price, moment) in points if price == high))
    return (low, high, low_at, high_at)


def _identity_time(value: datetime) -> datetime:
    # 正式线段和冻结证据共用 UTC 秒，保持点位和图形标识一致。
    if value is None or value.tzinfo is None or value.utcoffset() is None:
        return value
    return datetime.fromtimestamp(int(value.timestamp()), timezone.utc)


def _stroke_selection_identity(line, quantum):
    """物理构笔证据的版本；无取舍元数据的外部固定输入仍用原有身份。

    这是工程事实标识，不改变分型或笔的价格、间隔及取舍条件。
    分型初次可见、选入和承接是不同事实；重新取舍的证据不能借用旧 ID。
    """
    selected_at = getattr(line, "selected_at", None)
    if selected_at is None:
        return ()
    visible_at = getattr(line, "fractal_visible_at", None)
    locked_at = getattr(line, "locked_at", None)
    return (
        "old-stroke-selection-v1",
        _identity_time(line.start.k.date), _identity_time(line.end.k.date),
        _tick(line.start.val, quantum), _tick(line.end.val, quantum),
        _identity_time(visible_at) if visible_at is not None else None,
        _identity_time(selected_at),
        _identity_time(locked_at) if locked_at is not None else None,
    )


def _source_evidence_identity(line, quantum, constituents):
    stroke = _stroke_selection_identity(line, quantum)
    if stroke:
        return stroke
    first, last = getattr(line, "start_line", None), getattr(line, "end_line", None)
    if first is None or last is None or constituents is None:
        return ()
    children = tuple(_stroke_selection_identity(constituents[i], quantum)
                     for i in range(first.index, last.index + 1))
    if not any(children):
        return ()
    # 线段的破坏见证可能在自身组成笔之外，确认时刻也是本次证据的一部分。
    formed_at, locked_at = getattr(line, "formed_at", None), getattr(line, "locked_at", None)
    return (
        "source-segment-evidence-v1", children,
        _identity_time(formed_at) if formed_at is not None else None,
        _identity_time(locked_at) if locked_at is not None else None,
    )


def line_to_unit(
    line,
    structural_level: int,
    source_kind: SourceKind,
    price_quantum,
    as_of: datetime,
    registry: UnitLockRegistry,
    *,
    constituents: Mapping | None = None,
) -> ConstituentUnit:
    source_kind = SourceKind(source_kind)
    quantum = _normalize_quantum(price_quantum)
    market_start = line.start.k.date
    market_end = line.end.k.date
    if market_end > as_of:
        raise ValueError("line endpoint cannot exceed as_of")
    locked = bool(line.is_done())
    forming = bool(getattr(line, "forming", False))
    if locked and forming:
        raise ValueError("done line cannot still be forming")
    locked_at = getattr(line, "locked_at", None)
    if locked and locked_at is None:
        raise ValueError("done line requires causal locked_at")
    if not locked and locked_at is not None:
        raise ValueError("unfinished line cannot have locked_at")
    if locked and locked_at < market_end:
        raise ValueError("locked_at must not precede line end")
    if locked and locked_at > as_of:
        raise ValueError("locked_at cannot exceed as_of")
    formed_at = getattr(line, "formed_at", None)
    if forming and formed_at is not None:
        raise ValueError("forming line cannot have formed_at")
    if not forming:
        formed_at = formed_at or locked_at
        if formed_at is not None and formed_at < market_end:
            raise ValueError("formed_at must not precede line end")
        if formed_at is not None and formed_at > as_of:
            raise ValueError("formed_at cannot exceed as_of")
        if locked_at is not None and formed_at > locked_at:
            raise ValueError("formed_at cannot exceed locked_at")
    start_tick = _tick(line.start.val, quantum)
    end_tick = _tick(line.end.val, quantum)
    (low_tick, high_tick, low_at, high_at) = _line_price_range(
        line, quantum, constituents
    )
    endpoint_range = (
        min(start_tick, end_tick),
        max(start_tick, end_tick),
        market_end if end_tick <= start_tick else market_start,
        market_end if end_tick >= start_tick else market_start,
    )
    actual_range = (low_tick, high_tick, low_at, high_at)
    range_identity = () if actual_range == endpoint_range else (
        low_tick, high_tick, _identity_time(low_at), _identity_time(high_at)
    )
    unit_id = stable_structure_id(
        "chanlun-unit-time-v2",
        registry.scope,
        registry.price_basis_revision,
        structural_level,
        source_kind,
        line.type,
        _identity_time(market_start),
        _identity_time(market_end),
        start_tick,
        end_tick,
        *range_identity,
        *_source_evidence_identity(line, quantum, constituents),
    )
    confirmed_at = registry.confirmed_at(unit_id, locked_at) if locked else None
    available_at = confirmed_at if locked else formed_at or max(as_of, market_end)
    return ConstituentUnit(
        unit_id=unit_id,
        structural_level=structural_level,
        source_kind=source_kind,
        price_basis_revision=registry.price_basis_revision,
        direction=line.type,
        start_tick=start_tick,
        end_tick=end_tick,
        low_tick=low_tick,
        high_tick=high_tick,
        market_start=_identity_time(market_start),
        market_end=_identity_time(market_end),
        confirmed_at=_identity_time(confirmed_at),
        available_at=_identity_time(available_at),
        locked=locked,
        child_ids=(),
        forming=forming,
        formed_at=_identity_time(formed_at),
        low_market_time=_identity_time(low_at),
        high_market_time=_identity_time(high_at),
    )


def adapt_lines(
    lines,
    structural_level: int,
    source_kind: SourceKind,
    price_quantum,
    as_of: datetime,
    registry: UnitLockRegistry,
    *,
    constituent_lines=None,
) -> tuple[ConstituentUnit, ...]:
    lines = tuple(lines)
    if any(getattr(line, "observation_scope_id", None) for line in lines):
        raise ValueError("conditional chart observations cannot enter the formal unit adapter")
    if len({getattr(line, "component_index", 0) for line in lines}) > 1:
        raise ValueError("unit input crosses an unresolved stroke boundary")
    quantum = _normalize_quantum(price_quantum)
    constituents = None
    if constituent_lines is not None:
        children = tuple(constituent_lines)
        constituents = {item.index: item for item in children}
        if len(constituents) != len(children):
            raise ValueError("constituent stroke indices must be unique")
    return tuple(
        (
            line_to_unit(
                line,
                structural_level,
                source_kind,
                quantum,
                as_of,
                registry,
                constituents=constituents,
            )
            for line in lines
        )
    )


MATERIAL_SCHEMA = 'shared-pen-segment-material-v1'


def exact_tick(value, quantum):
    tick = Decimal(str(value)) / quantum
    if not tick.is_finite() or tick != tick.to_integral_value():
        raise ValueError('shared stroke price is outside its declared tick grid')
    return int(tick)


def epoch(value):
    return None if value is None else int(value.timestamp())


def pen_records(pens, quantum, cutoff):
    output = []
    for index, pen in enumerate(pens):
        if not pen.is_done() or epoch(pen.locked_at) > cutoff:
            break
        if pen.index != index or getattr(pen, 'selection_pending', False):
            raise ValueError('shared pen prefix is not a confirmed contiguous sequence')
        output.append([epoch(pen.start.k.date), epoch(pen.end.k.date),
            exact_tick(pen.start.val, quantum), exact_tick(pen.end.val, quantum), epoch(pen.locked_at),
            epoch(getattr(pen, 'fractal_visible_at', None)), epoch(getattr(pen, 'selected_at', None))])
    return output


def _validate_pen_records(records, cutoff):
    previous_end = previous_tick = None
    for row in records:
        if (not isinstance(row, list) or len(row) != 7
                or any(type(v) is not int for v in row[:5])
                or any(v is not None and type(v) is not int for v in row[5:])):
            raise ValueError("invalid shared pen record")
        start, end, a, b, locked, visible, selected = row
        if (not start < end <= locked <= cutoff or a == b
                or selected is not None and selected > locked
                or visible is not None and selected is not None and visible > selected):
            raise ValueError("invalid shared pen clock or direction")
        if previous_end is not None and (previous_end, previous_tick) != (start, a):
            raise ValueError("shared pens do not connect")
        previous_end, previous_tick = end, b


def _rebuild_pens(records, quantum):
    def endpoint(stamp, tick):
        return SimpleNamespace(val=float(Decimal(tick) * quantum),
            k=SimpleNamespace(date=datetime.fromtimestamp(stamp, timezone.utc), k_index=stamp))

    pens = []
    for index, (start, end, a, b, locked, visible, selected) in enumerate(records):
        pen = BI(endpoint(start, a), endpoint(end, b), "up" if b > a else "down", index)
        pen.locked_at = datetime.fromtimestamp(locked, timezone.utc)
        pen.forming = False
        pen.fractal_visible_at = None if visible is None else datetime.fromtimestamp(visible, timezone.utc)
        pen.selected_at = None if selected is None else datetime.fromtimestamp(selected, timezone.utc)
        pens.append(pen)
    return pens


# 键覆盖市场、标的、周期、价格基准、截止时刻和每一笔的原始证据。
_material_units = OrderedDict()
_material_lock = RLock()


def _material_key(material):
    return json.dumps(material, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _confirmed_units(lines, pens, material, registry):
    completed = []
    for line in lines:
        if not line.is_done():
            break
        if line.construction_evidence is None:
            raise ValueError("completed shared segment has no construction evidence")
        completed.append(line)
    units = adapt_lines(completed, 0, SourceKind.SEGMENT, Decimal(material["quantum"]),
        datetime.fromtimestamp(material["cutoff"], timezone.utc),
        registry, constituent_lines=pens)
    if any(a.confirmed_at > b.confirmed_at for a, b in zip(units, units[1:])):
        raise ValueError("shared segment completion does not form a causal prefix")
    return units


def _remember_units(key, units):
    with _material_lock:
        _material_units[key] = units
        _material_units.move_to_end(key)
        if len(_material_units) > 16:
            _material_units.popitem(last=False)
    return units


def replay_segment_units(material):
    """在没有对应实时结果时，用冻结的确认笔或指定历史起点独立回放线段。"""
    key = _material_key(material)
    with _material_lock:
        if key in _material_units:
            _material_units.move_to_end(key)
            return _material_units[key]
    from chanlun.core.xd_calculator import XdCalculator

    # 复核序列化键对应的同一份材料，避免调用方在计算期间改写成员。
    material = json.loads(key)
    if material.get("schema") != MATERIAL_SCHEMA:
        raise ValueError("unknown shared pen material schema")
    quantum = Decimal(material["quantum"])
    cutoff = material["cutoff"]
    if not quantum.is_finite() or quantum <= 0 or type(cutoff) is not int:
        raise ValueError("invalid shared material price/time contract")
    _validate_pen_records(material["pens"], cutoff)
    pens = _rebuild_pens(material["pens"], quantum)
    calculator = XdCalculator()
    calculator.calculate(pens)
    registry = UnitLockRegistry(material["price_basis_revision"],
                                scope=(material["market"], material["symbol"], material["frequency"]))
    return _remember_units(key, _confirmed_units(calculator.xds, pens, material, registry))


def confirmed_segment_material(cd, cutoff, quantum):
    """把 CL 已计算的连续线段绑定到同一截止时刻的确认笔。"""
    pens = cd.get_contiguous_bis()
    records = pen_records(pens, quantum, cutoff)
    _validate_pen_records(records, cutoff)
    material = dict(schema=MATERIAL_SCHEMA, market=cd.market or "unknown", symbol=cd.get_code(),
                    frequency=cd.get_frequency(), price_basis_revision=cd._strict_price_basis_revision(),
                    quantum=str(quantum), cutoff=cutoff, pens=records)
    units = _confirmed_units(cd.xd_calculator.xds, pens[:len(records)], material, cd._strict_registry())
    return material, _remember_units(_material_key(material), units)


def unit_payload(unit):
    return dict(unit_id=unit.unit_id, direction=unit.direction, source_kind=unit.source_kind.value,
        structural_level=unit.structural_level, price_basis_revision=unit.price_basis_revision,
        start_time=epoch(unit.market_start), end_time=epoch(unit.market_end),
        start_tick=unit.start_tick, end_tick=unit.end_tick, low_tick=unit.low_tick, high_tick=unit.high_tick,
        locked=unit.locked, forming=unit.forming, confirmed_at=epoch(unit.confirmed_at),
        available_at=epoch(unit.available_at), low_market_time=epoch(unit.low_market_time),
        high_market_time=epoch(unit.high_market_time))


def validated_snapshot_units(snapshot, serialized):
    material = snapshot['source_causal_evidence']['canonical_material']
    expected = dict(schema=MATERIAL_SCHEMA, market=snapshot['source_market'],
        symbol=snapshot['symbol'], frequency=snapshot['source_frequency'],
        price_basis_revision=snapshot['price_basis_revision'], cutoff=snapshot['source_closed_at'])
    if (any(material.get(k) != v for k,v in expected.items())
            or Decimal(material['quantum']) != Decimal(snapshot['structure_price_quantum'])):
        raise ValueError('shared material scope does not match snapshot')
    units = replay_segment_units(material)
    if list(serialized) != [unit_payload(u) for u in units]:
        raise ValueError('shared segment evidence differs from pen replay')
    return units
