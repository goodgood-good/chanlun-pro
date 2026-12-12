"""离线检查多市场启动失败、中途停止和应用实例交接。"""

import threading
from unittest.mock import Mock

import pytest

from chanlun import config
from chanlun.persistence import file_db
from cl_app import create_app
from cl_app.handlers import sse_stream
from cl_app.services import chart_cache, chart_initial_build, chart_revalidate, constants, readiness, stock_list


@pytest.fixture
def apps(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_PATH", str(tmp_path))
    monkeypatch.setenv("CHANLUN_LOGIN_USERS", '{"ci":"scrypt:32768:8:1$ci$startup-smoke"}')
    monkeypatch.setenv("CHANLUN_WEB_HOST", "127.0.0.1")
    for module, operations in (
        (constants, ("start_market_metadata_loaders", "shutdown_market_metadata_loaders")),
        (chart_initial_build, ("start_initial_build_runtime", "shutdown_initial_build_runtime")),
        (chart_cache, ("start_chart_cache_runtime", "shutdown_chart_cache_runtime", "allow_lazy_chart_cache_writes")),
        (file_db, ("start_pickle_writes", "shutdown_pickle_writes", "allow_lazy_pickle_writes")),
        (stock_list, ("configure_symbol_catalog", "require_preload_markets",
                      "start_symbol_preload_thread", "shutdown_symbol_preload")),
        (chart_revalidate, ("start_revalidation_runtime", "shutdown_revalidation")),
        (sse_stream, ("start_sse_runtime", "shutdown_sse_runtime")),
        (readiness, ("start_metadata_warmup", "start_ticks_warmup")),
    ):
        for name in operations:
            monkeypatch.setattr(module, name, Mock())
    instances = [create_app({"TESTING": True, "READINESS_MARKETS": "a,hk"}).extensions for _ in range(2)]
    try:
        yield instances
    finally:
        for app in instances:
            app["shutdown_runtime_services"]()


@pytest.mark.parametrize("phase", ["metadata", "ticks"])
def test_failed_second_market_releases_the_first_and_allows_another_app(apps, phase):
    app, other = apps
    first = Mock()
    loader = getattr(readiness, f"start_{phase}_warmup")
    loader.side_effect = [first, RuntimeError("offline failure")]
    with pytest.raises(RuntimeError, match="offline failure"):
        app["start_runtime_services"]()
    first.stop.assert_called_once()
    first.join.assert_called_once_with(timeout=1.0)
    assert app["runtime_status"]()["status"] == "stopped" and app["metadata_warmup_thread"] is None
    loader.side_effect = None
    other["start_runtime_services"]()
    app["shutdown_runtime_services"]()
    assert other["runtime_status"]()["ready"]
    with pytest.raises(RuntimeError, match="another app"):
        app["start_runtime_services"]()
    other["shutdown_runtime_services"]()
    assert other["metadata_warmup_thread"] is None


def test_stop_during_start_drains_late_handle_without_launching_another_market(apps):
    app, other = apps
    entered, release, handle = threading.Event(), threading.Event(), Mock()
    errors = []

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        return handle

    def launch():
        try:
            app["start_runtime_services"]()
        except RuntimeError as exc:
            errors.append(str(exc))

    readiness.start_metadata_warmup.side_effect = delayed
    thread = threading.Thread(target=launch, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        app["shutdown_runtime_services"]()
        with pytest.raises(RuntimeError, match="another app"):
            other["start_runtime_services"]()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and errors == ["runtime services are stopping"]
    readiness.start_metadata_warmup.assert_called_once()
    readiness.start_ticks_warmup.assert_not_called()
    handle.stop.assert_called_once()
    handle.join.assert_called_once_with(timeout=1.0)
    assert app["runtime_status"]()["status"] == "stopped"
