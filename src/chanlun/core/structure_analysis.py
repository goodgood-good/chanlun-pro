"""按市场截止时刻汇总 CL 的线段、中枢及其首次可知时刻。"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from chanlun.core.centers import CORE_CONTRACT, validate_segment_core_pivots, validate_unit_sequence
from chanlun.core.center_scan import MinimumCenterScanner, pivot_payload
from chanlun.core.segment_evidence import confirmed_segment_material, epoch
from chanlun.core.types.structure import SEGMENT_CORE_PRICE_BASIS, SourceKind, stable_structure_id


@dataclass(frozen=True)
class MarketClock:
    """将市场本地时刻映射为结构时间，保留夏令时折叠的真实时间戳。"""

    zone: object
    observed: dict[int, datetime] = field(
        default_factory=dict, repr=False, compare=False
    )

    @classmethod
    def for_market(cls, market: str, dates=()):
        dates = tuple(dates)
        zones = {
            "a": "Asia/Shanghai",
            "hk": "Asia/Hong_Kong",
            "us": "America/New_York",
            "futures": "Asia/Shanghai",
            "currency": "UTC",
            "currency_spot": "UTC",
        }
        if market in zones:
            zone = ZoneInfo(zones[market])
        else:
            first = next(iter(dates), None)
            if first is None or first.tzinfo is None:
                raise ValueError("source wall-clock timezone must be known")
            name = getattr(first.tzinfo, "key", None) or getattr(
                first.tzinfo, "zone", None
            )
            zone = ZoneInfo(name) if name else first.tzinfo
        observed = {}
        result = cls(zone, observed)
        for date in dates:
            if date.tzinfo is None or date.utcoffset() is None:
                raise ValueError("source bar timestamps must be timezone-aware")
            stamp = result.encode(date)
            previous = observed.get(stamp)
            if previous is not None and previous.timestamp() != date.timestamp():
                raise ValueError(
                    "distinct instants collide in the original wall-clock encoding"
                )
            # preserve 折线/折级的同时保持标准表示形式。
            # IDs哈希值等于ISO的日期时间。因此，UTC以及市场区域输入参数绝不能导致同一基础K线产生不同的标识。
            observed[stamp] = date.astimezone(zone)
        return result

    def aware(self, date):
        return date.replace(tzinfo=self.zone) if date.tzinfo is None else date

    def encode(self, date) -> int:
        wall = self.aware(date).astimezone(self.zone)
        return int(wall.replace(tzinfo=timezone.utc).timestamp())

    def decode(self, seconds: int):
        if seconds in self.observed:
            return self.observed[seconds]
        wall = datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)
        first = wall.replace(tzinfo=self.zone, fold=0)
        second = wall.replace(tzinfo=self.zone, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise ValueError("unobserved ambiguous/nonexistent source wall-clock time")
        if (
            first.astimezone(timezone.utc).astimezone(self.zone).replace(tzinfo=None)
            != wall
        ):
            raise ValueError("nonexistent source wall-clock time")
        return first

    def epoch(self, seconds: int) -> int:
        return int(self.decode(seconds).timestamp())


def input_digest(cd, bars, clock):
    records = []
    previous = None
    for bar in bars:
        stamp = clock.encode(bar.date)
        if previous is not None and stamp <= previous:
            raise ValueError("bar times must increase in the market clock")
        if not all(math.isfinite(v) for v in (bar.o, bar.h, bar.l, bar.c)):
            raise ValueError("OHLC must be finite")
        if not bar.l <= min(bar.o, bar.c) <= max(bar.o, bar.c) <= bar.h:
            raise ValueError("invalid OHLC")
        records.append((stamp, bar.o, bar.h, bar.l, bar.c, bar.a))
        previous = stamp
    payload = (cd.get_code(), cd.get_frequency(), str(cd._strict_price_quantum()), records)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class SegmentEndpoint:
    time: int
    value: float
    decision_time: int
    direction: int


def endpoint_key(point):
    return point.time, point.value, point.direction, point.decision_time


def native_pivot_body_key(pivot, cuts):
    """识别所选完整中枢范围，单独与其第一个核心分开。"""
    start, end = pivot["start"], pivot["end"]
    if (type(start) is not int or type(end) is not int
            or not 0 <= start < end < len(cuts) or end - start < 3):
        raise ValueError("native pivot body span is invalid")
    payload = {
        "schema": "native-pivot-body-causal-identity-v1",
        "members": [(cut["time"], cut["value"]) for cut in cuts[start:end + 1]],
        "zd": pivot["zd"], "zg": pivot["zg"],
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


@dataclass
class StructureClocks:
    """只接收逐段扩展的确认前缀；行情修订由新的实例从头核验。"""
    visible_pivot_clocks: dict = field(default_factory=dict)
    visible_pivot_body_clocks: dict = field(default_factory=dict)
    visible_pivot_member_clocks: dict = field(default_factory=dict)

    def observe(self, points, cuts, pivots, observed_at):
        visible = {}
        for pivot in pivots:
            core = points[pivot['start']:pivot['start'] + 4]
            if len(core) != 4:
                continue
            key = (tuple(endpoint_key(p) for p in core), pivot['zd'], pivot['zg'])
            visible[key] = self.visible_pivot_clocks.get(key, observed_at)
        # 范围的改变会保持原有的身份不变，但移除某个核心元素后，再选择同一个核心元素时，就会开始一个新的可见阶段。
        self.visible_pivot_clocks = visible
        members = {}
        for pivot in pivots:
            core = tuple(endpoint_key(p) for p in points[pivot['start']:pivot['start'] + 4])
            core_key = core, pivot['zd'], pivot['zg']
            # 接下来的离开单位已被本地震荡策略拥有，尽管它是一个待处理的离开。
            # 将同一个单位提升为更高级别的单位时，切勿重置其时钟。永远不要借用后来出现的其他中枢来替代原来的中枢。
            end = min(pivot['end'] + 1, len(points) - 1)
            for a, b in zip(points[pivot['start']:end], points[pivot['start'] + 1:end + 1]):
                key = core_key, endpoint_key(a), endpoint_key(b)
                members[key] = self.visible_pivot_member_clocks.get(key, observed_at)
        # 扩展选定的实体不会重新发现未更改的成员。
        self.visible_pivot_member_clocks = members

        bodies = {}
        for pivot in pivots:
            shape = native_pivot_body_key(pivot, cuts)
            members = tuple(endpoint_key(p) for p in points[pivot['start']:pivot['end'] + 1])
            identity = shape, members
            bodies[identity] = self.visible_pivot_body_clocks.get(identity, observed_at)
        self.visible_pivot_body_clocks = bodies

    def pivot_availability_times(self):
        """返回三段核心首次可知的时间，以四个端点和重叠价格带定位。"""
        return {
            (tuple((point[0], point[1]) for point in core), zd, zg): observed_at
            for (core, zd, zg), observed_at in self.visible_pivot_clocks.items()
        }

    def pivot_body_availability_times(self):
        return {shape: at for (shape, _members), at in self.visible_pivot_body_clocks.items()}

    def pivot_member_availability_times(self):
        return {
            ((tuple((p[0], p[1]) for p in core), zd, zg),
             (a[0], a[1], b[0], b[1])): at
            for (((core, zd, zg), a, b), at) in self.visible_pivot_member_clocks.items()
        }


def comparison_membership_witness(evidence, core_ids, compared_ids):
    if not isinstance(evidence, dict) or evidence.get('core_unit_ids') != list(core_ids):
        return None
    known = evidence.get('known_at')
    members = evidence.get('member_known_at')
    identifiers = list(dict.fromkeys((*core_ids, *compared_ids)))
    if (type(known) is not int or not isinstance(members, dict) or not identifiers
            or any(type(members.get(key)) is not int for key in identifiers)):
        return None
    clocks = {key: members[key] for key in identifiers}
    if any(stamp < known for stamp in clocks.values()):
        return None
    return {'schema': 'source-comparison-members-v1', 'core_unit_ids': list(core_ids),
            'member_known_at': clocks, 'known_at': max(known, *clocks.values())}


def _scan_segments(units, clock, quantum, bar_count):
    """逐段更新中枢，记录各核心及其延伸成员首次可知的时刻。"""
    validate_unit_sequence(units, 0, SourceKind.SEGMENT)
    clocks = StructureClocks()
    scanner = MinimumCenterScanner()
    points, cuts, pivots = [], [], []
    validated_cores = 0
    for unit in units:
        known = clock.encode(unit.available_at)
        direction = 1 if unit.direction == 'up' else -1
        if not points:
            points.append(SegmentEndpoint(clock.encode(unit.market_start),
                float(Decimal(unit.start_tick) * quantum), known, -direction))
            cuts.append(dict(time=points[0].time, value=points[0].value, birth_time=known, provisional=False))
        point = SegmentEndpoint(clock.encode(unit.market_end), float(Decimal(unit.end_tick) * quantum), known, direction)
        points.append(point)
        cuts.append(dict(time=point.time, value=point.value, birth_time=known, provisional=False))
        scanner.append_locked(unit)
        pivots = [pivot_payload(center, scanner.positions, cuts, quantum) for center in scanner.centers]
        validated_cores += validate_segment_core_pivots(pivots, scanner.units, cuts, quantum)
        clocks.observe(points, cuts, pivots, known)
    scan = scanner.result()
    level = dict(level=1, pivots=pivots, unprocessed_unit_ids=list(scan.unprocessed_unit_ids))
    raw = {
        'overlays': {'levels': [level] if units else [], 'segments': cuts},
        'meta': dict(bars=bar_count, endpoints=len(points), levels=int(bool(units)),
                     material_basis='confirmed-shared-pen-segments', price_range_basis='complete-member-ranges-v1',
                     center_core_price_basis=SEGMENT_CORE_PRICE_BASIS, center_core_contract=CORE_CONTRACT,
                     validated_center_cores=validated_cores, validated_material_prefixes=len(units)),
    }
    return raw, clocks, scan


@dataclass(frozen=True)
class CenterCertificates:
    centers: tuple[dict, ...]
    signal_centers: tuple
    certificate_by_native_id: dict
    certificate_errors: tuple[str, ...]
    certificate_runs: tuple = ()
    pending_native_ids: tuple = ()


class StructureAnalysis:
    """由当前已确认的线段构造可发布中枢，并记录每个证据的归属。"""

    def __init__(self, cd, *, source_bars=None):
        bars = cd.get_src_klines() if source_bars is None else source_bars
        self.clock = MarketClock.for_market(cd.market, (bar.date for bar in bars))
        self.quantum = cd._strict_price_quantum()
        self.price_basis_revision = cd._strict_price_basis_revision()
        self.symbol = cd.get_code()
        self.frequency = cd.get_frequency()
        cutoff = epoch(cd._strict_as_of()) if bars else 0
        self.cutoff = datetime.fromtimestamp(cutoff, timezone.utc)
        self.request_sha256 = input_digest(cd, bars, self.clock)
        self.canonical_material, self.units = confirmed_segment_material(cd, cutoff, self.quantum)
        self.raw, clocks, scan = _scan_segments(self.units, self.clock, self.quantum, len(bars))
        self.pivot_known_at = clocks.pivot_availability_times()
        self.pivot_body_known_at = clocks.pivot_body_availability_times()
        self.pivot_member_known_at = clocks.pivot_member_availability_times()
        self.closed_through = None
        if cd._stroke_closed_through is not None:
            close = cd._stroke_close_times.get(cd._stroke_closed_through, cd._stroke_closed_through)
            self.closed_through = min(self.clock.aware(close), self.cutoff)
        overlays = self.raw['overlays']
        self.levels = tuple(overlays['levels'])
        self.cuts = tuple(overlays['segments'])
        if len(self.units) != max(0, len(self.cuts) - 1):
            raise ValueError('segment units and endpoints disagree')
        self.center_result = self._centers(scan)

    def pivot_evidence(self):
        """记录可见中枢及其成员首次可知的时刻，供逐点核验。"""
        result = {}
        for pivot in self.center_result.centers:
            start = pivot.get('start')
            if type(start) is not int or start < 0 or start + 3 > len(self.units):
                continue
            key = (tuple((c['time'], c['value']) for c in self.cuts[start:start + 4]),
                   pivot['zd'], pivot['zg'])
            known = self.pivot_known_at.get(key)
            if known is not None:
                shape = native_pivot_body_key(pivot, self.cuts)
                body_known = self.pivot_body_known_at.get(shape)
                result[pivot['id']] = {
                    'core_unit_ids': [u.unit_id for u in self.units[start:start + 3]],
                    'known_at': self.clock.epoch(known),
                    'body_shape_sha256': shape,
                    'body_known_at': None if body_known is None else self.clock.epoch(body_known),
                    'member_known_at': {
                        self.units[i].unit_id: self.clock.epoch(stamp)
                        for i in range(start, min(pivot['end'] + 1, len(self.units)))
                        if (stamp := self.pivot_member_known_at.get((key, (
                            self.cuts[i]['time'], self.cuts[i]['value'],
                            self.cuts[i + 1]['time'], self.cuts[i + 1]['value'],
                        )))) is not None
                    },
                }
        return result

    def stroke_evidence(self):
        if self.closed_through is None:
            return []
        cutoff = int(self.closed_through.timestamp())
        result = []
        for start, end, a, b, available, _, _ in self.canonical_material["pens"]:
            if available > cutoff:
                continue
            result.append(dict(
                unit_id=stable_structure_id('source-completed-stroke-v1', self.symbol, self.frequency,
                                            self.price_basis_revision, start, end, a, b),
                source_kind='stroke_observation', structural_level=0,
                price_basis_revision=self.price_basis_revision, direction='up' if b > a else 'down',
                start_time=start, end_time=end, start_tick=a, end_tick=b,
                low_tick=min(a, b), high_tick=max(a, b), locked=True, forming=False,
                confirmed_at=available, available_at=available,
            ))
        return result

    def _centers(self, scan):
        # 保留所选的几何图形，包括那些信号证据尚未达到合格标准的中枢部分。
        from chanlun.core.centers import SourceCertificatePending, source_pivot_certificate
        raw = tuple(next((l.get('pivots', ()) for l in self.levels if l['level'] == 1), ()))
        certificates = []
        mapping = {}
        errors = []
        runs, current, pending = [], [], []
        for pivot in raw:
            try:
                start = pivot['start']
                identity = (tuple((c['time'], c['value']) for c in self.cuts[start:start + 4]),
                            pivot['zd'], pivot['zg'])
                known = self.pivot_known_at.get(identity)
                if (known is None or self.closed_through is None
                        or self.clock.decode(known) > self.closed_through):
                    raise SourceCertificatePending('source_pivot_awaiting_causal_observation')
                body_known = self.pivot_body_known_at.get(native_pivot_body_key(pivot, self.cuts))
                if (body_known is None or self.clock.decode(body_known) > self.closed_through):
                    raise SourceCertificatePending('source_body_awaiting_causal_observation')
                center = source_pivot_certificate(
                    pivot, self.units, self.quantum, self.clock.decode,
                    known_at=max(self.clock.decode(known), self.clock.decode(body_known)),
                    material_cuts=self.cuts, center_scan=(scan, raw),
                )
                certificates.append(center)
                current.append(center)
                mapping[pivot['id']] = center
            except SourceCertificatePending:
                pending.append(pivot.get('id'))
                if current:
                    runs.append(tuple(current))
                    current = []
            except ValueError as exc:
                errors.append(f"{pivot.get('id')}:{exc}")
                if current:
                    runs.append(tuple(current))
                    current = []
        if current:
            runs.append(tuple(current))
        # 缺失的中枢会导致邻接关系被破坏。经过独立验证的运行仍然可以产生信号；不过，任何背驰现象都无法跨越这种破坏后的邻接关系。
        return CenterCertificates(raw, tuple(certificates), mapping, tuple(errors),
                             tuple(runs), tuple(pending))
