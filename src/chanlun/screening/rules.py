"""根据本周期缠论点位、后继线段和已验证的行情判断选股资格。"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from chanlun.core import STRUCTURE_ENGINE
from chanlun.core.point_evidence import (
    first_class_comparison_basis_valid, point_coordinates_match, point_evidence_supported,
)
from chanlun.core.point_lifecycle import first_break, price_ticks
from chanlun.core.segment_evidence import _tick
from chanlun.core.types.structure import return_outside_core
from chanlun.screening.center_evidence import (
    ARCHIVED_THREE_CORE_ENGINE, _causally_locked_role, _native_center_body_source_valid,
    _native_comparison_entry_id, _valid_center_roles, verified_segment_context,
)
from chanlun.screening.confirmation import confirmation_catalog, is_confirmed, native_selection_lifetime_reasons
from chanlun.screening.markets import bar_session_date, frame_quality
from chanlun.screening.interval_evidence import is_nested_observation


BUY_TYPES = ("1buy", "2buy", "3buy")
SELL_TYPES = ("1sell", "2sell", "3sell")
POINT_TYPES = BUY_TYPES + SELL_TYPES
FORMING_STATUSES = ("approaching", "formed", "observed")


def is_forming_observation(item):
    """仅当一个本应符合条件但明确未完成的点存在时，该点才是可观察的。

    由于锚点损坏、无效、过期或数据故障导致的拒绝情况，绝不能仅仅因为某个点缺乏确认而再次出现。
    """
    if "nested_confirmation" in item:
        return is_nested_observation(item)
    point = item.get("point", {})
    return (set(item.get("reasons", [])) == {"NOT_CONFIRMED"}
            and point.get("status") in FORMING_STATUSES
            and point.get("confirmed_at") is None
            and bool(point.get("missing_conditions"))
             and point.get("point_type") in POINT_TYPES
             and point.get("point_type", "").endswith(point.get("side", "?"))
            and point.get("structural_level") == 0 and point.get("source_kind") == "segment")


REASON_LABELS = {
    "THIRD_BUY_NOT_FIRST_UP_CENTER": "旧批次按首中枢条件排除了这个后续中枢三买",
    "THIRD_BUY_CENTER_SEQUENCE_UNKNOWN": "旧批次未能核验首中枢，按当时条件排除了这个三买",
    'STRUCTURAL_STOP_TRIGGERED':'已收盘行情触发结构止损参考',
    'ANCHOR_DISTANCE_EXCEEDED':'距拐点超过筛选上限',
    'SELECTION_WINDOW_ENDED':'退出当前筛选窗口',
    "FIRST_ADVANCED_TO_SECOND": "同一来源已推进到已确认二类点，一类点不再作为当前候选",
    "CONSOLIDATION_EVIDENCE_MISSING": "盘整背驰的来源或冻结证据校验失败",
    "NOT_CONFIRMED": "买卖点尚未确认",
    "CONFIRMING_SEGMENT_COMPLETED": "买卖点之后紧接的反向走势已完成，不再作为当前候选",
    "CONFIRMING_SEGMENT_MISSING": "缺少可核对的后继反向走势证据，需按当前规则重新计算",
    "CONFIRMING_SEGMENT_UNRESOLVED": "后继反向走势尚未判定，不能用尾部投影充当完成证据",
    "VARIANT_EXCLUDED": "该二类买卖点变体不在本次所选范围内",
    "FIRST_CLASS_NOT_TREND": "盘整背驰或无本级趋势背驰证据，不能作为一类点",
    "TREND_PROOF_MISSING": "缺少同级趋势或末中枢三类点证据，需按当前规则重算",
    "SECOND_PARENT_MISSING": "二类点缺少可核对的一类点来源，需重新计算",
    "SECOND_PARENT_INVALID": "二类点的一类点来源、级别或首次回试证据不成立",
    "OLD_CONFIRMATION": "确认时间超出筛选窗口",
    "OLD_ANCHOR": "价格拐点距今过久",
    "PRICE_TOO_FAR": "最新价格距买卖点的顺向涨跌幅超过所设上限",
    "ANCHOR_BROKEN": "买点后创新低或卖点后创新高，原点不再作为当前候选",
    "INVALIDATED": "买卖点之后已越过失效边界（三类点仅触及 ZG/ZD 不算越界）",
    "LATER_SELL": "之后已出现同级别确认卖点",
    "LATER_BUY": "之后已出现同级别确认买点",
    "STRUCTURE_MISMATCH": "买点与中枢证据不一致",
    "ANCHOR_PRICE_MISMATCH": "买点价格不在标注时刻的 K 线内",
    "STALE_DATA": "行情未覆盖要求的最新已收盘 K 线",
    "INVALID_BARS": "行情存在重复、乱序或无效价格",
    "INSUFFICIENT_HISTORY": "历史 K 线不足 200 根",
    "SYMBOL_METADATA_UNAVAILABLE": "官方股票名称暂不可核验，未完成 ST / 退市名称筛选",
    "ST_NAME_EXCLUDED": "官方股票名称包含 ST 或退，按选股条件排除",
    "CLOSING_BAR_UNVERIFIED": "末根 K 线尚未通过完成核验，未取得可靠的已收盘输入",
    "DATA_GAPS": "行情存在未核实的缺口，需补齐数据或核实停牌",
    "LISTING_METADATA_CONFLICT": "上市日期与已有成交记录冲突，需核对行情元数据",
    "DEPENDENCY_MISSING": "缺少买点形成所需的完整来源区间",
    "CALENDAR_COVERAGE_UNKNOWN": "已验证交易日历未覆盖行情来源区间",
    "INVALID_SESSION": "K 线时间不在对应周期的交易时段内",
    "INVALID_SESSION_EVIDENCE": "停复牌依据无效或与实际成交冲突，无法判断",
    "NO_VOLUME": "最新交易日无成交数据",
    "CONFIRMATION_REPLAY_FAILED": "在标注的确认时刻无法重现买点",
    "CONFIRMATION_TIME_MISMATCH": "买点在所标确认时刻之前已经确认，时间证据不一致",
    "REBUILD_MISMATCH": "独立重算与筛选证据不一致",
    "ENGINE_ERROR": "结构计算失败",
    "SOURCE_SIGNAL_POLICY_UNAVAILABLE": "当前划分缺少信号策略所需的完整证据，不能判为无信号",
    "DATA_SOURCE_UNAVAILABLE": "行情数据源暂不可用",
    "DATA_SOURCE_PREPARING": "正在补齐该周期所需的分钟行情，完成后自动复核",
    "BAR_TIME_LABEL_UNAVAILABLE": "行情源缺少已核实的分钟K线时间口径",
    "SESSION_CALENDAR_UNAVAILABLE": "缺少已核实的标的交易时段",
    "EVIDENCE_WRITE_FAILED": "复核证据保存失败，候选未发布",
    "EVIDENCE_MISSING": "复核证据文件不完整，候选不可用",
    "WORKER_TIMEOUT": "个股计算超时，未发布该标的结果",
    "LOWER_CONFIRMATION_PENDING": "5m 已有候选，等待对应末端区间内的 1m 确认",
    "LOWER_DATA_ERROR": "1m 行情未通过校验，不能判断区间内结构确认",
    "NESTED_INTERVAL_INVALID": "5m 与 1m 的区间、截止时间或价格基准无法对应",
    "LOWER_REPLAY_FAILED": "1m 确认信号未通过独立重算或确认时刻回放",
    "NESTED_CONFIRMATION_ERROR": "区间内结构确认计算或证据保存失败",
    "NESTED_EVIDENCE_MISSING": "缺少一致、完整的 5m 与 1m 组合确认依据",
}


def point_semantic_reasons(point, points, centers):
    """独立核验信号含义；信号年龄、风险和旧结果标签另行处理。

    盘整背驰不能充当一类父点，但在趋势背驰一类父点已核验时，可作为弱二类点的回试证据。重新读取历史选股结果时，
    三类点仍须绑定同一中枢及完整的离开、回试证明。
    """
    kind = point.get("point_type")
    grade = point.get("structural_level")
    if type(grade) is not int or grade != 0 or point.get("source_kind") != "segment":
        return ["STRUCTURE_MISMATCH"]
    if kind in {"1buy", "1sell"}:
        divergence = point.get("divergence") or {}
        if divergence.get("kind") != "trend":
            return ["FIRST_CLASS_NOT_TREND"]
        center = centers.get(point.get("center_id"), {})
        if ("two_separated_centers" not in point.get("evidence_codes", ())
                or not first_class_comparison_basis_valid(point, center)
                or not divergence.get("metrics", {}).get("is_divergent")
                or divergence.get("structural_level") != point.get("structural_level")
                or divergence.get("price_basis_revision") != point.get("price_basis_revision")
                or divergence.get("direction") != ("down" if kind == "1buy" else "up")
                or not center.get("third_class_confirmed")
                or center.get("completion_direction") != divergence.get("direction")
                or not center.get("completion_return_unit_id")
                or center["completion_return_unit_id"] not in divergence.get("signal_leg_unit_ids", ())):
            return ["TREND_PROOF_MISSING"]
    elif kind in {"2buy", "2sell"}:
        parent = points.get(point.get("parent_point_id"))
        if parent is None:
            return ["SECOND_PARENT_MISSING"]
        expected = "1buy" if kind == "2buy" else "1sell"
        if parent.get("point_type") != expected:
            return ["SECOND_PARENT_INVALID"]
        parent_reasons = point_semantic_reasons(parent, points, centers)
        parent_confirmed = parent.get("status") == "confirmed" and parent.get("confirmed_at") is not None
        parent_waiting = (point.get("status") in FORMING_STATUSES
                          and parent.get("status") in FORMING_STATUSES
                          and "parent_first_class_confirmed" in point.get("missing_conditions", ()))
        if (parent_reasons
                or not (parent_confirmed or parent_waiting)
                or parent.get("price_basis_revision") != point.get("price_basis_revision")
                or not all(type(p.get(k)) is int for p in (parent, point)
                           for k in ("anchor_at", "available_at", "anchor_tick"))
                or parent["available_at"] > point["available_at"]
                or parent["anchor_at"] > point["anchor_at"]):
            return ["SECOND_PARENT_INVALID"]
        holds = (point["anchor_tick"] >= parent["anchor_tick"] if kind == "2buy"
                 else point["anchor_tick"] <= parent["anchor_tick"])
        divergence = point.get("divergence") or {}
        if ((point.get("variant") == "strict" and not holds)
                or (point.get("variant") == "weak_divergence" and
                    (holds or divergence.get("kind") != "consolidation"
                      or not divergence.get("metrics", {}).get("is_divergent")))
                or point.get("variant") not in {"strict", "weak_divergence"}):
            return ["SECOND_PARENT_INVALID"]
    elif kind in {"3buy", "3sell"} and is_confirmed(point):
        center = centers.get(point.get("center_id"))
        buy = kind == "3buy"
        if (not isinstance(center, dict)
                or center.get("structural_level") != point.get("structural_level")
                or center.get("source_kind") != point.get("source_kind")
                or center.get("third_class_confirmed") is not True
                or point.get("side") != ("buy" if buy else "sell")
                or not isinstance(center.get("core"), dict)):
            return ["STRUCTURE_MISMATCH"]
        edge = center["core"].get("zg_tick" if buy else "zd_tick")
        anchor = point.get("anchor_tick")
        if (type(edge) is not int or type(anchor) is not int
                or (anchor < edge if buy else anchor > edge)
                or point.get("invalidation_tick") != edge
                or not _valid_center_roles(center, point)):
            return ["STRUCTURE_MISMATCH"]
    return []



@dataclass
class PointSourceValidator:
    """每次读取单独建索引，批量复核只在当次调用内复用来源证据。"""

    snapshot: dict
    centers: dict
    units: list

    def valid(self, point):
        identity = point.get("point_id")
        return bool(identity) and self.validate_all((point,))[identity]

    def validate_all(self, points):
        """本批共享已核验的线段材料，不把结果留给下一次读取。"""
        if not points:
            return {}
        batch = _PointBatch(self.snapshot, self.centers, self.units)
        context = None
        if self.snapshot.get("source_engine") == STRUCTURE_ENGINE and self.snapshot.get("signal_certificate_policy"):
            try:
                context = verified_segment_context(self.snapshot, batch.units_by_id[0])
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError, StopIteration, OSError):
                return {point["point_id"]: False for point in points}
        result = {}
        for point in points:
            identity = point["point_id"]
            result[identity] = identity not in result and batch.valid(point, context=context)
        return result


@dataclass
class _PointBatch:
    snapshot: dict
    centers: dict
    units: list

    @cached_property
    def centers_in_order(self):
        centers = tuple(self.centers.values())
        positions = {}
        for index, center in enumerate(centers):
            positions.setdefault(center["center_id"], index)
        return centers, positions

    @cached_property
    def units_by_id(self):
        return ({unit["unit_id"]: unit for unit in self.units},
                {unit["unit_id"]: index for index, unit in enumerate(self.units)})

    @cached_property
    def retained_ids(self):
        snapshot = self.snapshot
        cutoff = snapshot["source_closed_at"]
        from chanlun.core.points import _canonical_points
        catalog = [p for p in snapshot['levels'][0].get('points', ())
                   if p.get('point_type') in POINT_TYPES and p.get('status') == 'confirmed'
                   and p.get('formal_point_issued') is True and not p.get('missing_conditions')
                   and type(p.get('available_at')) is int and p['available_at'] <= cutoff
                   and all(k in p for k in ('point_id', 'structural_level', 'price_basis_revision',
                                            'anchor_at', 'anchor_tick'))]
        retained, _, _ = _canonical_points(catalog)
        return {point["point_id"] for point in retained}

    def valid(self, point, *, context):
        snapshot, centers, units = self.snapshot, self.centers, self.units
        if snapshot.get('source_engine') not in (None, STRUCTURE_ENGINE, ARCHIVED_THREE_CORE_ENGINE):
            return False

        from chanlun.screening.center_evidence import is_point_preview, preview_source_valid
        if is_point_preview(point):
            return preview_source_valid(snapshot, point, centers, units)

        if (point.get('status') != 'confirmed' or point.get('formal_point_issued') is not True
                or point.get('missing_conditions') != [] or point.get('source_kind') != 'segment'
                or point.get("structural_level") != 0
                or point.get("price_basis_revision") != snapshot.get("price_basis_revision")
                or point.get("point_type") not in POINT_TYPES
                or point.get("side") != ("buy" if point["point_type"].endswith("buy") else "sell")):
            return False
        clocks = tuple(point.get(key) for key in ("anchor_at", "confirmed_at", "available_at"))
        cutoff = snapshot.get("source_closed_at")
        if (not all(type(clock) is int for clock in (*clocks, cutoff))
                or not clocks[0] <= clocks[1] <= clocks[2] <= cutoff):
            return False
        center_list, positions = self.centers_in_order
        owner_index = positions.get(point.get("center_id"))
        if owner_index is None:
            return False
        owner = center_list[owner_index]
        if (owner.get("processing_complete") is False
                or owner.get("source_kind") != "segment" or owner.get("structural_level") != 0
                or owner.get("price_basis_revision") != snapshot.get("price_basis_revision")
                or point.get("view_id") != owner.get("view_id")
                or point.get("view_available_at") != owner.get("view_available_at")):
            return False
        unit_by_id, unit_position = self.units_by_id
        if len(unit_by_id) != len(units):
            return False
        anchor_source = unit_by_id.get(point.get("price_anchor_unit_id"))
        if (anchor_source is None or type(point.get("anchor_at")) is not int
                or not anchor_source["start_time"] <= point["anchor_at"] <= anchor_source["end_time"]
                or not _native_center_body_source_valid(
                    snapshot, owner, unit_by_id, unit_position, point.get("confirmed_at"), context=context)):
            return False
        # 用回试的实际极值及发生时刻核对点位，线段端点坐标另行保留。
        extreme_side = 'low' if point['side'] == 'buy' else 'high'
        extreme_tick = anchor_source[extreme_side + '_tick']
        extreme_time = anchor_source.get(extreme_side + '_market_time')
        if extreme_time is None:
            extreme_time = (anchor_source['end_time'] if extreme_tick == anchor_source['end_tick']
                            else anchor_source['start_time'] if extreme_tick == anchor_source['start_tick']
                            else None)
        anchor_basis = point.get('price_anchor_basis')
        compatible_endpoint = (point['point_type'].startswith('3') and anchor_basis == 'return_endpoint'
                               and extreme_tick == anchor_source['end_tick']
                               and extreme_time == anchor_source['end_time'])
        if (anchor_basis != 'source_extreme' and not compatible_endpoint
                or type(extreme_time) is not int or point['anchor_at'] != extreme_time
                or point.get('anchor_tick') != extreme_tick):
            return False
        if snapshot.get('source_engine') == STRUCTURE_ENGINE:
            from chanlun.core.point_evidence import snapshot_point_ownership
            from chanlun.core.point_evidence import evaluate_snapshot_turn
            if point_evidence_supported(point):
                if context is None or not point_coordinates_match(point, owner, context.quantum):
                    return False
                if point["point_type"].startswith("3"):
                    ordinal = context.center_ordinals.get(owner["center_id"])
                    if not ordinal or point.get("center_ordinal") != ordinal[0 if point["side"] == "buy" else 1]:
                        return False
            parent = next((item for item in snapshot['levels'][0].get('points', ())
                           if item.get('point_id') == point.get('parent_point_id')), None)
            ownership = snapshot_point_ownership(point, snapshot, parent_point=parent)
            if ownership is None or ownership != point.get('source_ownership'):
                return False
            if point['point_type'].startswith(('1', '2')):
                turn = evaluate_snapshot_turn(point, snapshot, parent_point=parent, context=context)
                if turn['status'] != 'proven' or turn['witness'] != point.get('source_turn_witness'):
                    return False

        def locked_chain(identifiers):
            positions = [unit_position.get(identity) for identity in identifiers]
            return bool(positions) and all(index is not None for index in positions) and all(
                right == left + 1 for left, right in zip(positions, positions[1:])
            ) and all(
                _causally_locked_role(unit_by_id[identity], point.get("confirmed_at"))
                and unit_by_id[identity].get("source_kind") == "segment"
                and unit_by_id[identity].get("structural_level") == 0
                and unit_by_id[identity].get("price_basis_revision") == snapshot.get("price_basis_revision")
                for identity in identifiers
            ) and all(
                unit_by_id[left]["end_time"] == unit_by_id[right]["start_time"]
                and unit_by_id[left]["end_tick"] == unit_by_id[right]["start_tick"]
                for left, right in zip(identifiers, identifiers[1:])
            )

        kind = point["point_type"]
        if kind.startswith('2') and (not point.get('parent_point_id')
                or point.get('secondary_kind') == 'turn_retest' or point.get('secondary_origin')):
            return False
        if point.get('third_kind') == 'reversal_first_return':
            return False
        if snapshot.get("source_engine") == STRUCTURE_ENGINE and point["point_id"] not in self.retained_ids:
            return False
        if kind.startswith("1"):
            if owner_index < 1 or point.get("parent_point_id") is not None:
                return False
            previous = center_list[owner_index - 1]
            if not _native_center_body_source_valid(
                snapshot, previous, unit_by_id, unit_position, point.get("confirmed_at"), context=context
            ):
                return False
            earlier_core, current_core = previous.get("core") or {}, owner.get("core") or {}
            earlier_env, current_env = previous.get("envelope") or {}, owner.get("envelope") or {}
            try:
                separated = (
                    current_core["zg_tick"] < earlier_core["zd_tick"]
                    and current_env["gg_tick"] < earlier_env["dd_tick"]
                    if point["side"] == "buy" else
                    current_core["zd_tick"] > earlier_core["zg_tick"]
                    and current_env["dd_tick"] > earlier_env["gg_tick"]
                )
            except (KeyError, TypeError):
                return False
            divergence = point.get("divergence") or {}
            if not isinstance(divergence, dict):
                return False
            if point_evidence_supported(point) or any(key in divergence for key in (
                "macd_area_a", "macd_area_c", "macd_area_ratio"
            )):
                from chanlun.core.macd_htf import level_plus_one
                from chanlun.core.points import area_decay_valid
                if (not area_decay_valid(divergence) or divergence.get("strength_source") != "macd_htf"
                        or divergence.get("strength_frequency") != level_plus_one(snapshot["source_frequency"])):
                    return False
            comparison = divergence.get("compare_leg_unit_ids") or []
            departure = divergence.get("signal_leg_unit_ids") or []
            anchor_source = unit_by_id.get(point.get("price_anchor_unit_id"))
            if snapshot.get('source_engine') == STRUCTURE_ENGINE:
                start, end = previous['native']['end'], owner['native']['start']
                if comparison != [unit['unit_id'] for unit in units[start:end]]:
                    return False
                comparison_entry_id = units[end - 1]['unit_id'] if end else None
            else:
                comparison_entry_id = _native_comparison_entry_id(
                    owner, units, unit_by_id, unit_position, owner.get("completion_direction"),
                )
            return bool(
                separated
                and owner.get("third_class_confirmed") is True
                and type(owner.get("center_end_available_at")) is int
                and owner["center_end_available_at"] <= point.get("confirmed_at", -1)
                and owner.get("completion_direction") == ("down" if point["side"] == "buy" else "up")
                and divergence.get("kind") == "native_two_center_divergence"
                and divergence.get("first_center_id") == previous["center_id"]
                and divergence.get("last_center_id") == owner["center_id"]
                and divergence.get("histogram_area_decayed") is True
                and (bool(comparison) and len(comparison) % 2 == 1 and len(departure) >= 3
                     and len(departure) % 2 == 1 if snapshot.get('source_engine') == STRUCTURE_ENGINE
                     else len(comparison) in (1, 3) and len(departure) == 3)
                and locked_chain(comparison) and locked_chain(departure)
                and point.get("related_unit_ids") == [*comparison, *departure]
                and divergence.get("compare_unit_id") == comparison[-1]
                and divergence.get("signal_unit_id") == departure[-1]
                and comparison[-1] == comparison_entry_id
                and departure[0] == owner.get("completion_leave_unit_id")
                and departure[1] == owner.get("completion_return_unit_id")
                and departure[-1] == point.get("anchor_unit_id")
                and point.get("price_anchor_unit_id") in departure
                and anchor_source is not None
                and point.get("anchor_tick") == (
                    min(unit_by_id[identity]["low_tick"] for identity in departure)
                    if point["side"] == "buy" else
                    max(unit_by_id[identity]["high_tick"] for identity in departure)
                )
                and point.get("invalidation_tick") == point.get("anchor_tick")
                and point.get("anchor_tick") == (
                    anchor_source["low_tick"] if point["side"] == "buy"
                    else anchor_source["high_tick"]
                )
            )
        if kind.startswith("2"):
            catalog = {item["point_id"]: item for item in snapshot["levels"][0].get("points", ())}
            parent = catalog.get(point.get("parent_point_id"))
            related = point.get("related_unit_ids") or []
            rebound_anchor = (len(related) == 2 and snapshot.get('source_engine') == STRUCTURE_ENGINE
                              and bool((point.get('source_turn_witness') or {}).get('rebound_from_extreme')))
            if (parent is None or parent.get("point_type") != "1" + point["side"]
                    or (len(related) != 3 and not rebound_anchor) or not locked_chain(related)
                    or not self.valid(parent, context=context)):
                return False
            signal = unit_by_id[related[0]]
            rebound, retest = (unit_by_id[identity] for identity in related[-2:])
            from chanlun.core.points import second_variant_valid
            return bool(
                parent.get("point_type") == "1" + point["side"]
                and parent.get("center_id") == point.get("center_id")
                and parent.get("available_at", 0) <= point.get("confirmed_at", -1)
                and parent.get("anchor_at", 0) < point.get("anchor_at", 0)
                and related[0] == parent.get("price_anchor_unit_id")
                and related[-1] == point.get("anchor_unit_id")
                and (rebound_anchor or signal["direction"] == retest["direction"])
                and (rebound['direction'], retest['direction']) == (
                    ('up', 'down') if point['side'] == 'buy' else ('down', 'up'))
                and point.get("anchor_tick") == (
                    retest["low_tick"] if point["side"] == "buy" else retest["high_tick"]
                )
                and second_variant_valid(point, parent, signal, rebound, retest)
                and point.get("invalidation_tick") == point.get("anchor_tick")
            )
        related = point.get("related_unit_ids") or []
        if len(related) != 2 or not locked_chain(related):
            return False
        leave, retest = (unit_by_id[identity] for identity in related)
        if point.get('third_kind') is not None or point.get('parent_point_id') is not None:
            return False
        return bool(
            owner.get("third_class_confirmed") is True
            and type(owner.get("center_end_available_at")) is int
            and owner["center_end_available_at"] <= point.get("confirmed_at", -1)
            and owner.get("completion_leave_unit_id") == related[0]
            and owner.get("completion_return_unit_id") == related[1]
            and point.get("anchor_unit_id") == related[1]
            and point.get("price_anchor_unit_id") == related[1]
            and type(point.get("center_ordinal")) is int
            and point["center_ordinal"] >= 1
            and leave["end_time"] == retest["start_time"]
            and (leave["direction"], retest["direction"]) == (
                ("up", "down") if point["side"] == "buy" else ("down", "up")
            )
            and point.get("invalidation_tick") == (
                owner["core"]["zg_tick"] if point["side"] == "buy" else owner["core"]["zd_tick"]
            )
            and return_outside_core(direction="up" if point["side"] == "buy" else "down",
                                    low_tick=retest["low_tick"], high_tick=retest["high_tick"],
                                    zd_tick=owner["core"]["zd_tick"], zg_tick=owner["core"]["zg_tick"])
        )


def _native_center_signal_source_valid(snapshot, point, centers, units) -> bool:
    """独立核验单个点，检查其他快照或修改后的内容时重新建立索引。"""
    return PointSourceValidator(snapshot, centers, units).valid(point)


def audit_native_center_signals(snapshot: dict, frame: pd.DataFrame, context: dict,
                                point_types=POINT_TYPES, max_anchor_gain_pct=10, *, include_weak_second=False) -> dict:
    """按价格、确认时刻与线段来源筛选本周期已确认的买卖点。"""

    return _audit_validated_points(
        snapshot, frame, context, frame_quality(frame, context), point_types, max_anchor_gain_pct,
        include_weak_second=include_weak_second,
    )


def _audit_validated_points(snapshot, frame, context, quality, point_types, max_anchor_gain_pct, *, include_weak_second):
    """用本次选股已核过的行情质量筛选点位，独立调用入口仍核验原始行情。"""
    if snapshot.get("analysis_scope") != "native_centers":
        raise ValueError("native center signal audit requires a native snapshot")
    result = {
        "selected": [], "observations": [], "rejected": [],
        "data_errors": quality["errors"], "data_quality": quality,
        "confirmed_buys": 0, "unconfirmed_buys": 0,
        "confirmed_sells": 0, "unconfirmed_sells": 0,
    }
    if quality["errors"]:
        return result
    if (snapshot.get("source_frequency") != context.get("frequency")
            or snapshot.get("source_closed_at") != context.get("cutoff")
            or "symbol" in context and snapshot.get("symbol") != context["symbol"]
            or "market" in context and snapshot.get("source_market") != context["market"]
            or "screening_market" in frame.attrs and snapshot.get("source_market") != frame.attrs["screening_market"]
            or "price_basis_revision" in frame.attrs and snapshot.get("price_basis_revision") != frame.attrs["price_basis_revision"]):
        raise ValueError("native center signal context mismatch")
    if (snapshot.get('source_engine') == STRUCTURE_ENGINE
            and snapshot.get('signal_policy_complete') is not True):
        # 结构证据不足时向选股进程报告评估失败，行情质量单独记录。
        result['evaluation_errors'] = ['SOURCE_SIGNAL_POLICY_UNAVAILABLE']
        result['evaluation_message'] = '当前划分缺少信号策略所需的完整证据'
        result['evaluation_diagnostics'] = {key: snapshot.get(key) for key in (
            'source_engine', 'source_engine_revision', 'signal_policy_error',
            'signal_policy_status', 'signal_certificate_status',
        )}
        if snapshot.get('signal_policy_status') != 'partial':
            result['data_errors'] = ['SOURCE_SIGNAL_POLICY_UNAVAILABLE']
            return result
    archived_three_core = snapshot.get('source_engine') == ARCHIVED_THREE_CORE_ENGINE
    unavailable = ([kind for kind in point_types
                    if snapshot.get('signal_type_status', {}).get(kind) != 'ready'] if archived_three_core else [])
    incomplete = archived_three_core and (bool(unavailable) or snapshot.get('signal_policy_complete') is not True)
    centers = {
        item["center_id"]: item
        for item in snapshot["levels"][0].get("centers", ())
    }
    units = snapshot.get("screening_segments")
    if not isinstance(units, list):
        raise ValueError("native center signal source segments are missing")
    quantum = Decimal(str(snapshot["structure_price_quantum"]))
    if "structure_price_quantum" in frame.attrs and Decimal(str(frame.attrs["structure_price_quantum"])) != quantum:
        raise ValueError("native center signal price quantum mismatch")
    all_points = snapshot["levels"][0].get("points", ())
    if not all_points and not archived_three_core:
        return result
    # frame_quality 已核对整分钟、升序和唯一性。复用源行坐标，不逐根构造时间对象。
    dates = frame.date.array.as_unit("s").asi8
    lows = price_ticks(frame.low.to_numpy(), quantum)
    highs = price_ticks(frame.high.to_numpy(), quantum)
    raw_close = frame.close.iat[-1]
    close = float(raw_close)
    close_tick = _tick(raw_close, quantum)
    session_tz = ZoneInfo(context.get("session_timezone", "Asia/Shanghai"))
    trading_days = context.get("trading_days", ())
    formal = [point for point in all_points if (
        point.get("evidence_scope") == "native_center_signal" and point_evidence_supported(point)
        and point.get("formal_point_issued") is True and point.get("status") == "confirmed"
        and point.get("source_kind") == "segment"
    )]
    valid_by_point = PointSourceValidator(snapshot, centers, units).validate_all(formal)
    following = confirmation_catalog(snapshot)
    reverse_points = []
    for point in formal:
        anchor, confirmed, available = (point.get(key) for key in ("anchor_at", "confirmed_at", "available_at"))
        if (valid_by_point.get(point["point_id"]) and all(type(clock) is int for clock in (anchor, confirmed, available))
                and anchor <= confirmed <= available <= snapshot["source_closed_at"]):
            position = int(np.searchsorted(dates, anchor))
            if (position < len(dates) and dates[position] == anchor
                    and lows[position] <= point["anchor_tick"] <= highs[position]):
                reverse_points.append(point)
    for point in all_points:
        if point.get("point_type") not in point_types:
            continue
        if (point.get("evidence_scope") != "native_center_signal" or not point_evidence_supported(point)
                or point.get("formal_point_issued") is not True or point.get("status") != "confirmed"
                or point.get("source_kind") != "segment"):
            raise ValueError("native center signal proof mismatch")
        if not valid_by_point.get(point.get("point_id"), False):
            raise ValueError("native center signal source proof mismatch")
        available = point["available_at"]
        anchor = point["anchor_at"]
        confirmed = point.get("confirmed_at")
        if not (type(confirmed) is int and anchor <= confirmed <= available <= snapshot["source_closed_at"]):
            raise ValueError("native center signal time mismatch")
        anchor_day = bar_session_date(anchor, session_tz).isoformat()
        confirm_day = bar_session_date(available, session_tz).isoformat()
        if confirm_day < context["recent_from"]:
            continue
        if anchor_day < context["anchor_from"]:
            continue
        position = int(np.searchsorted(dates, anchor))
        if (position >= len(dates) or dates[position] != anchor
                or not lows[position] <= point["anchor_tick"] <= highs[position]):
            continue
        buy = point["side"] == "buy"
        crossing = first_break(lows if buy else highs, position + 1, point["invalidation_tick"],
                               "lt" if buy else "gt")
        if crossing is not None:
            result["rejected"].append({
                "point": point, "reasons": ["STRUCTURAL_STOP_TRIGGERED"],
                "invalidated_at": int(dates[crossing]),
                "trigger_price": float((frame.low if buy else frame.high).iat[crossing]),
            })
            continue
        distance_decimal = (Decimal(close_tick) / point["anchor_tick"] - 1) * (100 if buy else -100)
        distance = float(distance_decimal)
        item = {
            "point": point,
            "center": centers.get(point.get("center_id")),
            "reasons": [],
            "latest_price": close,
            "distance_from_anchor_pct": round(distance, 2),
            "dependency_from": anchor,
            "anchor_age_sessions": len(trading_days) - 1 - bisect_left(trading_days, anchor_day)
                if trading_days else None,
            "confirmation_age_sessions": len(trading_days) - 1 - bisect_left(trading_days, confirm_day)
                if trading_days else None,
            "confirmation_delay_sessions": bisect_left(trading_days, confirm_day)
                - bisect_left(trading_days, anchor_day) if trading_days else None,
            "confirmation_delay_bars": int(np.searchsorted(dates, confirmed)) - position,
        }
        from chanlun.screening.confirmation import point_timing
        item['confirmation_timing'] = point_timing(snapshot, point)
        known_index = int(dates.searchsorted(available))
        if known_index < len(dates) and dates[known_index] == available:
            item["confirmation_timing"]["known_close"] = float(frame.close.iat[known_index])
        if item["center"] is None:
            raise ValueError("native center signal center is missing")
        lifetime = native_selection_lifetime_reasons(point, all_points, following, valid_by_point)
        item["reasons"] = lifetime
        item["confirmation_segment"] = following.get(point["point_id"], {"state": "unavailable"})
        if any(other["side"] != point["side"] and other["anchor_at"] > anchor
               and other["available_at"] > available for other in reverse_points):
            item["reasons"].append("LATER_SELL" if buy else "LATER_BUY")
        # 仅距离不符的买点才值得在下一根优先复核。已结束的窗口和被排除的类型必须一并记录。
        if distance_decimal > Decimal(str(max_anchor_gain_pct)):
            item["reasons"].append("ANCHOR_DISTANCE_EXCEEDED")
        if point.get("variant") == "weak_divergence" and not include_weak_second:
            item["reasons"].append("VARIANT_EXCLUDED")
        if item["reasons"]:
            result["rejected"].append(item)
            continue
        result["selected"].append(item)
        result["confirmed_buys" if buy else "confirmed_sells"] += 1
    if archived_three_core:
        result['evaluation_complete'] = not incomplete
        result['unavailable_point_types'] = unavailable
        if incomplete and not result['selected'] and not result['observations']:
            # 旧快照的信号资料不完整时，空结果不能作为已经排除信号的依据。
            result['data_errors'] = ['SOURCE_SIGNAL_POLICY_UNAVAILABLE']
            result['evaluation_errors'] = ['SOURCE_SIGNAL_POLICY_UNAVAILABLE']
    return result
