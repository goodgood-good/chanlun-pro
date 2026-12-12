"""监听状态主备恢复、任务传输与文件校验。"""

import json

import pytest

from chanlun.persistence import state_snapshot as snapshot
from chanlun.screening import worker_transport as transport
from cl_app.services.signal_monitor import SignalMonitor


@pytest.mark.parametrize("damage", ["missing", "truncated", "bad_shape", "invalid_checksum"])
def test_recovery_uses_verified_backup_without_losing_history(tmp_path, damage):
    primary, backup = tmp_path / "state.json", tmp_path / "state.backup.json"
    monitor = SignalMonitor(tmp_path)
    raw = monitor._load()
    raw.update(enabled=True, dingtalk_enabled=True, events=[{"id": "retained", "recorded_at": 1}],
               marker="合成样本" * 10000)
    monitor._save()
    assert primary.read_bytes() == backup.read_bytes()
    envelope = json.loads(primary.read_bytes())
    assert envelope["schema"] == snapshot.SCHEMA
    if damage == "missing":
        primary.unlink()
    elif damage == "truncated":
        primary.write_bytes(b'{"events":')
    elif damage == "bad_shape":
        snapshot.write_json(primary, {"events": []})
    else:
        snapshot.write_json(primary, {**envelope, "sha256": "0" * 64})
    recovered = SignalMonitor(tmp_path)._load()
    assert recovered["marker"] == raw["marker"] and recovered["events"] == raw["events"]
    assert recovered["enabled"] is (damage != "missing")
    assert recovered["dingtalk_enabled"] is (damage != "missing")
    assert bool(list(tmp_path.glob("state.corrupt.*.json"))) is (damage != "missing")
    assert snapshot.read_state_json(primary) == snapshot.read_state_json(backup) == recovered


def test_two_invalid_copies_are_not_overwritten_or_cached(tmp_path):
    monitor = SignalMonitor(tmp_path)
    for name in ("state.json", "state.backup.json"):
        (tmp_path / name).write_bytes(b"{}")
    for _ in range(2):
        with pytest.raises(ValueError, match="均无效"):
            monitor._load()
        assert monitor._state is None
    assert (tmp_path / "state.json").read_bytes() == (tmp_path / "state.backup.json").read_bytes() == b"{}"


def test_missing_primary_stays_paused_after_legacy_policy_migration(tmp_path):
    monitor = SignalMonitor(tmp_path)
    state = monitor._load()
    state.update(enabled=True, force=True, dingtalk_enabled=True)
    state["settings"]["screening"]["timeframe_policy"] = "old"
    snapshot.write_json(tmp_path / "state.backup.json", state)
    (tmp_path / "state.json").unlink(missing_ok=True)
    recovered = SignalMonitor(tmp_path)._load()
    assert not any(recovered[key] for key in ("enabled", "force", "dingtalk_enabled"))
    assert recovered["settings"]["screening"]["timeframe_policy"] != "old"
    assert snapshot.read_state_json(tmp_path / "state.json") == recovered


def test_malformed_delivery_flags_and_seed_cannot_override_valid_backup(tmp_path):
    monitor = SignalMonitor(tmp_path)
    state = monitor._load()
    monitor._save()
    for bad in ({"dingtalk_enabled": "false"}, {"seed": {"symbols": [None]}}):
        snapshot.write_json(tmp_path / "state.json", {**state, **bad})
        recovered = SignalMonitor(tmp_path)._load()
        assert recovered["seed"] is None and not recovered.get("dingtalk_enabled")
    assert len(list(tmp_path.glob("state.corrupt.*.json"))) == 2


def test_encoding_failure_leaves_both_snapshots_unchanged(tmp_path):
    state = {"value": 2**70, "name": "离线"}
    snapshot.write_state_copies(tmp_path, state)
    with pytest.raises(ValueError):
        snapshot.write_state_copies(tmp_path, {"bad": float("nan")})
    for name in ("state.json", "state.backup.json"):
        assert snapshot.read_state_json(tmp_path / name) == state
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("size", [10, 100000])
def test_worker_replies_encode_once_and_verify_exact_bytes(tmp_path, monkeypatch, size):
    task = {"ticket": "a" * 32 + "_0", "run_dir": tmp_path}
    result = {"code": "SH.600000", "rows": [{"name": "模拟" * size}]}
    encoded = []
    original = transport.json_bytes
    monkeypatch.setattr(transport, "json_bytes", lambda value: encoded.append(1) or original(value))
    message = transport.store_reply(task, result, prefer_inline=True)
    assert encoded == [1]
    assert transport.read_reply(message, task["ticket"], tmp_path) == result
    if size == 10:
        assert "result_inline" in message
    else:
        path, = tmp_path.glob("worker_reply.*.json")
        saved = path.read_bytes()
        path.write_bytes(b"{}")
        with pytest.raises(ValueError, match="checksum"):
            transport.read_reply(message, task["ticket"], tmp_path)
        assert not transport.discard_reply(message, task["ticket"], tmp_path)
        path.write_bytes(saved)
    assert transport.discard_reply(message, task["ticket"], tmp_path)
    assert not list(tmp_path.glob("worker_reply.*"))
