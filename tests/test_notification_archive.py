"""通知列表、静默记录和详情均使用临时库，测试不会调用发送接口。"""

import json

import pytest

from chanlun.persistence.state_snapshot import write_json
from cl_app.services.dingtalk_notifications import DingTalkOutbox
from cl_app.services.recent_notifications import RecentNotifications
from cl_app.services.signal_analytics import SignalAnalytics


@pytest.fixture
def archive(tmp_path):
    def event(i):
        return {"market": "a", "code": f"SH.{600000+i}", "name": f"样本{i}", "id": f"signal-{i}",
                "frequency": "30m" if i % 2 else "5m", "point_type": "3sell" if i % 2 else "1buy",
                "stage": "confirmed", "signal_type": "buy_sell_point", "recorded_at": 1000}

    profiles = [event(i) for i in range(50)]
    write_json(tmp_path / "state.json", {"signals": {e["id"]: e for e in profiles},
                                         "events": profiles, "holding_symbols": ["a:SH.600004"]})
    with SignalAnalytics(tmp_path)._db() as db:
        for i, item in enumerate(profiles):
            db.execute("INSERT INTO events(id,signal_id,market,frequency,point_type,signal_type,stage,recorded,external) "
                       "VALUES(?,?,?,?,?,?,?,?,0)", (f"{i:064x}", item["id"], "a", item["frequency"],
                                                     item["point_type"], item["signal_type"], "confirmed", 1000))
    outbox = DingTalkOutbox(tmp_path / "dingtalk_outbox.sqlite3", transport=object())
    with outbox._connect() as db, db:
        for i, status in enumerate(["sent", "pending", "retry", "sending", "suppressed", "failed"]):
            db.execute("INSERT INTO outbox(id,kind,content,status,created,expires) VALUES (?,?,?,?,?,?)",
                       (f"receipt-{i}", "signals", "离线样本", status, 1000, 1500))
            db.execute("INSERT INTO signal_payloads VALUES (?,?)",
                       (f"receipt-{i}", json.dumps(["跳过损坏成员", profiles[i], profiles[4]])))
    return RecentNotifications(tmp_path, now=lambda: 1100)


def test_frozen_pages_merge_tied_events_without_duplication(archive, monkeypatch):
    params = {"size": 15, "status": "suppressed"}
    first = archive.list(params)
    assert first["pagination"]["total"] == first["summary"]["suppressed"] == 51
    assert first["items"][0]["id"].startswith("d.")
    seen = []
    cursor = None
    for page in range(1, 5):
        page_data = archive.list({**params, "page": page, "cursor": cursor})
        assert page_data == archive.list({**params, "page": page})
        seen.extend(row["id"] for row in page_data["items"])
        cursor = page_data["pagination"]["next_cursor"]
    assert len(seen) == len(set(seen)) == 51 and cursor is None
    calls = []
    original = archive._silent_item

    def project(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(archive, "_silent_item", project)
    assert len(archive.list({**params, "page": 4})["items"]) == len(calls) == 6


def test_filters_use_one_matching_member_and_preserve_detail(archive):
    response = archive.list({"scope": "holdings", "status": "pending", "q": "样本4"})
    assert response["pagination"]["total"] == response["summary"]["pending"] == 3
    assert response["summary"]["holdings"] == 6
    assert all(item["code"] == "SH.600004" for item in response["items"])
    assert archive.list({"scope": "holdings", "frequency": "30m"})["items"] == []
    rows = archive.list({"scope": "holdings", "status": "suppressed", "point_type": "1buy"})["items"]
    assert len(rows) == 2
    silent = next(item for item in rows if item["id"].startswith("s."))
    detail = archive.detail(silent["id"])
    assert detail["name"] == "样本4" and detail["holding"] and detail["status"] == "suppressed"
    assert detail["signal"]["external_notifications"] is False
