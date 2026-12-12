"""从连续的确认线段直接识别中枢及其生命周期。"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal

from chanlun.core.centers import (
    FORMAL_SEGMENT_POLICY, _GEOMETRY_STOP_ERRORS, _price_tick, _quantum, _supersede_center, advance_center, establish_center,
    five_role_lines_overlap, validate_unit_sequence,
)
from chanlun.core.types.structure import CenterState, SourceKind


_CACHE_LIMIT = 256
_CACHE = OrderedDict()
_CACHE_LOCK = threading.RLock()


@dataclass(frozen=True)
class MinimumCenterResult:
    centers: tuple
    starts: tuple[int, ...]
    unprocessed_unit_ids: tuple[str, ...] = ()

    @property
    def by_native_id(self):
        return {f'V1-{start}': center for start, center in zip(self.starts, self.centers)}

def _remember(key, result):
    with _CACHE_LOCK:
        _CACHE[key] = result
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_LIMIT:
            _CACHE.popitem(last=False)
    return result


class MinimumCenterScanner:
    """应用五类形态及其生命周期到精确前缀。"""

    def __init__(self):
        self.units = []
        self.positions = {}
        self.centers = []
        self.starts = []
        self.cursor = 0
        self.active = None
        self.next_offset = 0
        self.geometry_stop = None

    def _drain(self):
        count = len(self.units)
        width = 5
        core_offset = 1
        while True:
            if self.active is None:
                while self.cursor + width <= count:
                    center = self._establish(self.units[self.cursor:self.cursor + width])
                    if center is not None:
                        self.active = center
                        self.centers.append(center)
                        self.starts.append(self.cursor + core_offset)
                        self.next_offset = self.cursor + width
                        self.geometry_stop = None
                        break
                    self.cursor += 1
                if self.active is None:
                    return
            if self.geometry_stop is not None:
                body_end = self.positions[self.active.body_units[-1].unit_id]
                successor_start = None
                earliest = max(self.cursor, self.geometry_stop - core_offset, body_end + 2 - core_offset)
                for start in range(earliest, count - width + 1):
                    successor = self._establish(self.units[start:start + width])
                    if successor is None or not (
                        successor.zd_tick > self.active.zg_tick or successor.zg_tick < self.active.zd_tick
                    ):
                        continue
                    bridge = (
                        *((self.active.pending_leave_unit,) if self.active.pending_leave_unit is not None else ()),
                        *self.units[self.geometry_stop:start + core_offset],
                    )
                    self.active = _supersede_center(self.active, successor, bridge)
                    self.centers[-1] = self.active
                    successor_start = start
                    break
                if successor_start is None:
                    # 已否决的五段窗口全部锁定，新段只能补全更靠后的窗口。
                    self.cursor = max(earliest, count - width + 1)
                    return
                self.cursor = successor_start
                self.active = None
                self.geometry_stop = None
                continue
            if self.next_offset >= count:
                return
            try:
                center = advance_center(self.active, self.units[self.next_offset])
            except ValueError as exc:
                if str(exc) not in _GEOMETRY_STOP_ERRORS:
                    raise
                self.geometry_stop = self.next_offset
                continue
            self.active = center
            self.centers[-1] = center
            if center.state is CenterState.COMPLETED:
                self.cursor = max(self.cursor + 1, self.next_offset - core_offset)
                self.active = None
                self.geometry_stop = None
            else:
                self.next_offset += 1

    def append_locked(self, unit):
        """追加一段已经核验的线段，推进当前中枢。"""
        self.positions[unit.unit_id] = len(self.units)
        self.units.append(unit)
        self._drain()

    def scan(self, units):
        values = tuple(units)
        if values:
            validate_unit_sequence(values, 0, SourceKind.SEGMENT)
        count = next((i for i, unit in enumerate(values) if not unit.locked), len(values))
        values = values[:count]
        if len(values) < len(self.units) or tuple(self.units) != values[:len(self.units)]:
            self.__init__()
        for unit in values[len(self.units):]:
            self.append_locked(unit)
        return self.result()

    def result(self):
        unresolved = (() if self.geometry_stop is None
                      else tuple(unit.unit_id for unit in self.units[self.geometry_stop:]))
        return MinimumCenterResult(tuple(self.centers), tuple(self.starts), unresolved)

    @staticmethod
    def _establish(values):
        if not five_role_lines_overlap(values):
            return None
        return establish_center(tuple(values), 0, SourceKind.SEGMENT)


def scan_minimum_centers(units, *, scanner=None):
    values = tuple(units)
    if any(not unit.locked for unit in values):
        # 含未锁定尾段时仍需核验整段输入，不能用已锁定前缀的缓存跳过检查。
        return MinimumCenterScanner().scan(values)
    key = values
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            return cached
    return _remember(key, (scanner or MinimumCenterScanner()).scan(values))


def pivot_payload(center, positions, cuts, quantum):
    """将主体与所有已消耗的生命周期证据分开序列化。"""
    start = positions[center.initial_units[0].unit_id]
    end = positions[center.body_units[-1].unit_id] + 1
    roles = (*center.body_units, *center.failed_departure_units, *center.excursion_units,
             *center.supersession_bridge_units, center.pending_leave_unit,
             center.completion_leave_unit, center.completion_return_unit)
    observed = max(positions[unit.unit_id] + 1 for unit in roles if unit is not None)
    quantum = Decimal(str(quantum))
    formation_end = positions[center.establishment_leave_unit.unit_id] + 1
    return dict(id=f'V1-{start}', start=start, end=end, segStart=start + 1, segEnd=end,
                startTime=cuts[start]['time'], endTime=cuts[end]['time'],
                zd=float(quantum * center.zd_tick), zg=float(quantum * center.zg_tick),
                open=False, birthTime=cuts[formation_end].get('birth_time', cuts[formation_end]['time']),
                birthKind='beat', formation_rule='five_role', core_end=start + 3,
                observation_end=max(observed, formation_end), formation_policy=FORMAL_SEGMENT_POLICY,
                entry_index=positions[center.entry_unit.unit_id],
                establishment_leave_index=formation_end - 1, establishment_end=formation_end)


def _validate_coordinates(units, cuts, quantum):
    quantum = _quantum(quantum)
    if len(cuts) != len(units) + 1 or any(not unit.locked for unit in units):
        raise ValueError('center replay requires complete segment coordinates')
    ticks = [_price_tick(cut['value'], quantum) for cut in cuts]
    if any((u.start_tick, u.end_tick) != (a, b) for u, a, b in zip(units, ticks, ticks[1:])):
        raise ValueError('member endpoints differ from the confirmed segments')
    return quantum


def iter_segment_center_pivots(units, cuts, quantum, first):
    """完整核验冻结材料后，独立按时序回放。每个截止点只使用已加入扫描器的线段。"""
    quantum = _validate_coordinates(units, cuts, quantum)
    validate_unit_sequence(units, 0, SourceKind.SEGMENT)
    scanner = MinimumCenterScanner()
    for end, unit in enumerate(units, 1):
        scanner.append_locked(unit)
        if end >= first:
            prefix = cuts[:end + 1]
            pivots = tuple(pivot_payload(center, scanner.positions, prefix, quantum) for center in scanner.centers)
            yield end, prefix, pivots


def segment_center_pivots(units, cuts, quantum, *, scanner=None):
    """独立回放冻结的线段及端点，得到中枢证据。"""
    quantum = _validate_coordinates(units, cuts, quantum)
    scan = scan_minimum_centers(units, scanner=scanner)
    positions = {unit.unit_id: index for index, unit in enumerate(units)}
    pivots = tuple(pivot_payload(center, positions, cuts, quantum) for center in scan.centers)
    return scan, pivots
