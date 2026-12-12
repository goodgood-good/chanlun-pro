"""只用本地回执和模拟传输验证投递状态，禁止触发真实机器人。"""

import sqlite3
from types import SimpleNamespace

import pytest

from cl_app.services import notification_receipts as journal
from cl_app.services.dingtalk_notifications import DeliveryError, DingTalkOutbox


SCREENING_TEXT = "缠论 Pro · 选股完成\n任务：offline\n详细结果请查看选股页面。"


@pytest.fixture
def queue(tmp_path):
    clock = [10000.0]
    calls = []
    transport = SimpleNamespace(send=calls.append)
    box = DingTalkOutbox(tmp_path / "outbox.sqlite3", transport=transport, now=lambda: clock[0])
    with box._connect() as db:
        box._insert(db, "receipt", "screening", "任务：offline\n旧点位明细", clock[0] - 1, 1800)
    return box, clock, calls


@pytest.mark.parametrize("attempted", [True, False])
def test_empty_delivery_exception_is_never_success(queue, attempted):
    box, clock, calls = queue

    def fail(content):
        raise DeliveryError(request_attempted=attempted)

    box.transport.send = fail
    box.deliver_one()
    with box._read_connect() as db:
        row = db.execute("SELECT * FROM outbox").fetchone()
        assert row["status"] == "retry" and row["error"] and row["sent"] is None
        assert row["attempts"] == 1 and row["next_try"] == clock[0] + 15
        assert not db.execute("SELECT value FROM delivery_settings WHERE key='request_inflight'").fetchone()[0]
    assert journal.load(box.path) is None
    box.transport.send = calls.append
    box.deliver_one()
    assert not calls
    clock[0] += 16
    box.deliver_one()
    assert calls == [SCREENING_TEXT]


def test_restart_recovers_an_accepted_request_without_resending(queue, monkeypatch):
    box, clock, calls = queue

    def fail_commit(db, receipt):
        raise sqlite3.OperationalError("模拟回执提交失败")

    with monkeypatch.context() as patch:
        patch.setattr(journal, "apply", fail_commit)
        with pytest.raises(sqlite3.OperationalError):
            box.deliver_one()
    primary, backup = journal.paths(box.path)
    assert primary.read_bytes() == backup.read_bytes()
    primary.write_bytes(b"{")
    accepted = clock[0]
    clock[0] += 300
    restarted = DingTalkOutbox(box.path, transport=box.transport, now=box.now)
    restarted.deliver_one()
    restarted.deliver_one()
    assert calls == [SCREENING_TEXT] and journal.load(box.path) is None
    with restarted._read_connect() as db:
        row = db.execute("SELECT status,sent,attempts FROM outbox").fetchone()
        assert tuple(row) == ("sent", accepted, 1)


def test_damaged_receipt_blocks_new_requests_until_recovered(queue):
    box, _, calls = queue
    for path in journal.paths(box.path):
        path.write_bytes(b"{}")
    with pytest.raises(journal.ReceiptJournalError):
        box.deliver_one()
    assert calls == []


def test_idle_poll_skips_holdings_but_still_expires_old_history(queue):
    box, clock, calls = queue
    box.deliver_one()
    box.holding_reader = lambda: pytest.fail("空队列无需加载持仓")
    box.deliver_one()
    box.holding_reader = None
    clock[0] += 32 * 86400
    box.deliver_one()
    assert calls == [SCREENING_TEXT]
    with box._read_connect() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
