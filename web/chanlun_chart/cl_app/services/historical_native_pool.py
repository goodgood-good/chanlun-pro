"""恢复历史标的成员关系，正式发布信号时仍须按现行规则核验。"""

from chanlun.screening.confirmation import (
    confirmation_catalog,
    native_selection_lifetime_reasons,
)
from chanlun.screening.evidence import load_evidence
from chanlun.core.point_evidence import point_evidence_supported


def historical_native_period(directory, row, revision):
    candidates = row.get("selected") or []
    if (
        not revision
        or not candidates
        or any(
            c.get("point", {}).get("evidence_scope") != "native_center_signal"
            or not point_evidence_supported(c.get("point"), allow_older=True)
            for c in candidates
        )
    ):
        return None
    _, snapshot, health = load_evidence(
        directory, row["code"], row["frequency"], row.get("evidence", {})
    )
    if (
        not health["verified"]
        or snapshot.get("analysis_scope") != "native_centers"
        or type(row.get("source_closed_at")) is not int
        or row["source_closed_at"] != snapshot["source_closed_at"]
    ):
        raise ValueError("historical pool evidence is incomplete")
    points = {
        p["point_id"]: p
        for level in snapshot["levels"]
        for p in level.get("points", [])
    }
    centers = {
        c["center_id"]: c
        for level in snapshot["levels"]
        for c in level.get("centers", [])
    }
    for candidate in candidates:
        point = candidate["point"]
        if (
            points.get(point.get("point_id")) != point
            or centers.get(point.get("center_id")) != candidate.get("center")
            or point.get("source_kind") != "segment"
            or point.get("structural_level") != 0
            or point.get("status") != "confirmed"
            or point.get("formal_point_issued") is not True
            or candidate.get("reasons") != []
            or any(
                candidate.get("audit", {}).get(key) is not True
                for key in (
                    "cold_rebuild",
                    "confirmation_replay",
                    "confirmation_boundary",
                )
            )
        ):
            raise ValueError("historical candidate disagrees with its saved proof")
    following = confirmation_catalog(snapshot)
    # 这只是对历史选择窗口的测试而已。它并不能保证这些点在当前几何结构下的准确性；需要由实时处理程序重新计算这些点。
    historical_points = {
        identity: p.get("evidence_scope") == "native_center_signal"
        and point_evidence_supported(p, allow_older=True)
        and p.get("status") == "confirmed"
        for identity, p in points.items()
    }
    usable = [c['point']['point_type'] for c in candidates
              if not native_selection_lifetime_reasons(
            c["point"], points.values(), following, historical_points
        )]
    if not usable:
        return None
    return {
        "market": row.get("market", "a"),
        "code": row["code"],
        "name": row.get("name", row["code"]),
        "frequency": row["frequency"],
        "cutoff": row["source_closed_at"],
        "revision": revision,
        'has_confirmed_buy': any(kind in ('1buy', '2buy', '3buy') for kind in usable),
    }
