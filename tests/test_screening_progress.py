"""增量读取只能发布已提交、且核验期间未变化的结果和证据。"""

import json
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

from chanlun.screening import evidence
from cl_app.services import screening, screening_progress as progress


def test_concurrent_progress_checks_share_the_same_source_revision(tmp_path, monkeypatch):
    manager = screening.ScreeningManager(tmp_path)
    revision = screening.source_revision()
    calls = []
    monkeypatch.setattr(screening, "source_revision", lambda: calls.append(1) or revision)
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = list(pool.map(lambda _: manager.notification_source_status(), range(8)))
    assert calls == [1]
    assert all(state["current_source_revision"] == revision for state in states)
    monkeypatch.setattr(screening, "source_revision", lambda: "updated")
    assert manager._runtime_source_status(force=True)["restart_required"]
    assert manager.notification_source_status()["current_source_revision"] is None


def test_progress_rejects_truncation_partial_utf8_and_replaced_prefix(tmp_path):
    path = tmp_path / "results.jsonl"
    row = (json.dumps({"rows": [], "name": "股票"}, ensure_ascii=False) + "\n").encode()
    path.write_bytes(row + row[:-5])
    first = progress._guard(tmp_path, None, 1)
    assert not list(progress.record_lines(tmp_path, 2, 1, len(row)))
    with pytest.raises(ValueError, match="尚未完整写入"):
        progress._guard(tmp_path, first, 2)
    path.write_bytes(row * 2)
    both = progress._guard(tmp_path, first, 2)
    assert progress._unchanged(tmp_path, both)
    path.write_bytes(row.replace(b"name", b"test") + row)
    assert not progress._unchanged(tmp_path, both)
    path.write_bytes(row)
    assert not progress._unchanged(tmp_path, both)


def test_monitor_cursor_skips_only_complete_rows_of_the_same_file(tmp_path, monkeypatch):
    manager = screening.ScreeningManager(tmp_path)
    monkeypatch.setattr(manager, "_directory", lambda: tmp_path)
    state = {"run_id": "1" * 32, "source_current": True, "completed": 3, "status": "running"}
    monkeypatch.setattr(manager, "_scheduler_status_at", lambda _: state)
    path = tmp_path / "results.jsonl"
    starts = []
    original = progress.islice
    monkeypatch.setattr(progress, "islice", lambda f, a, b: starts.append((f.tell(), a)) or original(f, a, b))

    def row(code):
        return (json.dumps({"code": code, "rows": []}, ensure_ascii=False) + "\r\n").encode()

    def read(after):
        result = manager.committed_results(after, limit=1)
        assert result["results_through"] == after + 1
        return result["processed_symbols"][0]["code"]

    path.write_bytes(row("股票") + row("second") + row("third"))
    assert read(0) == "股票" and read(1) == "second"
    if path.stat().st_ino:
        assert starts[-1] == (len(row("股票")), 0)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(row("A") + row("B") + row("changed"))
    replacement.replace(path)
    assert read(2) == "changed" and starts[-1] == (0, 2)
    assert read(0) == "A"
    path.write_bytes(row("longer") + row("incomplete")[:-2])
    with pytest.raises(screening.MonitorResultsReadError):
        read(1)
    with path.open("ab") as out:
        out.write(b"\r\n" + row("final"))
    assert read(1) == "incomplete" and read(2) == "final"
    assert read(1) == "incomplete" and starts[-1] == (0, 1)


def test_repeated_period_cannot_overwrite_earlier_evidence_state(tmp_path):
    row = {"rows": [{"code": "SH.600000", "frequency": "5m"}]}
    (tmp_path / "results.jsonl").write_text((json.dumps(row) + "\n") * 2, encoding="utf-8")
    first = progress._guard(tmp_path, None, 1)
    packed = evidence.evidence_paths(tmp_path, "SH.600000", "5m")[1]
    packed.parent.mkdir()
    packed.write_bytes(b"replaced")
    with pytest.raises(ValueError, match="证据发生变化"):
        progress._guard(tmp_path, first, 2)


def test_progress_keeps_every_historical_recheck_period(tmp_path):
    (tmp_path / "results.jsonl").write_bytes(b'{"rows":[]}\n' * 3)

    def read(directory, state, *, after_completed, record_offset):
        return dict(results_through=state["completed"], historical_recheck_periods=[after_completed])

    reader = progress.ProgressiveResults(read)
    reader.batch_size = 1
    result = reader.results(tmp_path, {"completed": 3, "status": "completed"})
    assert result["historical_recheck_periods"] == [0, 1, 2]


def test_evidence_reads_verify_the_bytes_they_decode(tmp_path):
    code, period = "SH.600000", "5m"
    date = pd.Timestamp("2025-01-02 10:30", tz="Asia/Shanghai")
    frame = pd.DataFrame([dict(date=date, code=code, open=10, high=11, low=9, close=10, volume=1)])
    snapshot = dict(symbol=code, source_frequency=period, levels=[], source_closed_at=int(date.timestamp()))
    manifest = evidence.save_evidence(tmp_path, code, period, frame, snapshot, namespace="trade_5m")
    args = tmp_path, code, period
    assert evidence.load_evidence(*args, manifest)[2]["verified"]
    assert evidence.evidence_confirmation_catalog(*args, manifest) == {}
    legacy = {k: v for k, v in manifest.items() if not k.endswith("_sha256")}
    assert not evidence.load_evidence(*args, legacy)[2]["verified"]
    with pytest.raises(ValueError, match="校验失败"):
        evidence.load_evidence(*args, {**manifest, "snapshot_bytes": 1})
    packed = evidence.evidence_paths(*args, namespace="trade_5m")[1]
    raw = packed.read_bytes()
    packed.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ValueError, match="发生变化"):
        evidence.load_evidence(*args, manifest)
