"""在交互图表进程之外启动明确指定的单次选股任务。"""

from __future__ import annotations

from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

from chanlun import config
from chanlun.persistence.file_lock import interprocess_file_lock
from chanlun.screening.markets import CN
from chanlun.screening.rules import (
    POINT_TYPES, REASON_LABELS, is_forming_observation, point_semantic_reasons,
)
from chanlun.screening.runner import DIRECT_STRATEGY
from chanlun.screening.calculation_revision import source_revision
from chanlun.persistence.state_snapshot import decode_json, read_state_json, write_json
from chanlun.screening.cache import REPLAY_CHECKS
from chanlun.screening.evaluation import SEMANTIC_REASON_LABELS
from chanlun.screening.evidence import (
    evidence_health, evidence_version, load_evidence, evidence_semantic_catalog,
    evidence_confirmation_catalog, evidence_nested_snapshots, evidence_exit_catalog,
    evidence_operational_macd_risk,
    verified_minute_buy_points,
    evidence_native_signal_catalog,
    evidence_consolidation_catalog,
)
from chanlun.core.point_evidence import point_evidence_supported
from chanlun.cl_utils.point_exits import attach_point_reviews, with_point_exit_plans
from chanlun.screening.confirmation import confirmation_reasons, is_confirmed
from chanlun.screening.confirmation import native_selection_lifetime_reasons
from chanlun.screening import SCREENING_PERIODS
from chanlun.screening.interval_evidence import STRATEGY, saved_confirmation_valid
from chanlun.screening import SELECTION_POLICY_VERSION
from .screening_progress import ProgressiveResults, record_lines
from .screening_lifecycle import pid_alive as _pid_alive, reconcile_interrupted
from . import screening_result_storage
from .screening_ownership import (
    REASON_LABELS as OWNERSHIP_REASON_LABELS, SourceOwnershipConflict, require_unique_actions,
)


def _report_start_followup_failure(run_id, phase, error):
    try:
        logging.getLogger(__name__).warning("Screening run %s was launched; %s unavailable (%s)",
                                           run_id, phase, type(error).__name__)
    except Exception:
        # Diagnostics 无法撤销已接受的 worker 启动。
        pass


class MonitorResultsReadError(ValueError):
    def __init__(self, run_id, detail):
        self.run_id=run_id
        super().__init__('监听结果暂不可读取（'+detail+'）')


def all_periods_failed(result):
    """一个失败的区间不会使其他已验证的区间失效。"""
    if not result.get('total') or result.get('results_loading'):
        return False
    if any(result.get(key) for key in ('selected','observations','consolidation_alerts')):
        return False
    if 'verified_periods' in result:
        return not result['verified_periods']
    if type(result.get('successful_period_count')) is int:
        return result['successful_period_count'] == 0
    if 'selected' not in result and result.get('selected_count',0)>0:
        return False
    # 那些旧的状态文件只记录了“目标”相关的信息，且存在各种错误。不过，上述解析结果仍表明取得了一定的成功；否则，就继续采用之前的备用方案吧。
    return result.get('error_count',0)>=result['total']


def _result_reader_revision(runtime_revision):
    """版本仅解释已保存的筛选运行代码。

    一个生成器变化会使运行变得过时。结果缓存也包含source_current，因此之前已验证的载荷无法重新发布该运行。
    磁盘存储有自己的缓存键；其维护不能改变已保存的信号是否被接受，也不能通过重新验证强制刷新实时池。
    """
    from chanlun.screening.calculation_revision import source_digest

    project = Path(__file__).resolve().parents[4]
    files = [Path(__file__).resolve(),
             Path(__file__).with_name("screening_progress.py"),
             Path(__file__).with_name("screening_ownership.py"),
             Path(__file__).with_name("historical_native_pool.py")]
    # 一次核对只读取一遍运行源码，保证选股和证据读取使用同一个版本。
    return source_digest(files, project, prefix=runtime_revision.encode("ascii"))


_RESULT_READER_REVISION = _result_reader_revision(source_revision())


def validate_settings(body, *, max_codes=100):
    if not isinstance(body, dict):
        raise ValueError("请求必须为 JSON 对象")
    allowed = {"scope", "codes", "frequencies", "point_types", "recent_sessions", "alert_mode",
               "max_anchor_sessions", "exclude_st", "workers", "max_anchor_gain_pct",
               "include_weak_second", "strategy", "confirmation_frequency",
               "structural_levels", "symbols", "minimum_operating_frequency", "timeframe_policy", "watch_groups"}
    if set(body) - allowed:
        raise ValueError("请求包含未知选股条件")
    strategy = body.get("strategy", DIRECT_STRATEGY)
    if body.get("alert_mode") not in (None, "native_center_signals"):
        raise ValueError("unknown alert mode")
    if strategy != DIRECT_STRATEGY:
        raise ValueError("旧的 5m+1m 组合筛选已停用；请选择本周期中枢提醒")
    if body.get("confirmation_frequency") is not None:
        raise ValueError("直接结构筛选不使用第二周期确认")
    scope = body.get("scope")
    if scope not in {"all_a", "codes", "all_a_watchlist", "watchlist", "symbols"}:
        raise ValueError("请指定行情源 A 股股票池或明确的股票代码")
    result = {"scope": scope}
    groups = body.get('watch_groups')
    if groups is not None:
        if (scope != 'watchlist' or not isinstance(groups, list) or not 1 <= len(groups) <= 50
                or any(not isinstance(name, str) or not name.strip() or name != name.strip()
                       or len(name) > 100 for name in groups)):
            raise ValueError('指定分组需选择 1–50 个有效自选分组')
        result['watch_groups'] = list(dict.fromkeys(groups))
    for field, options, default in (("frequencies", SCREENING_PERIODS, list(SCREENING_PERIODS)),
                                     ("point_types", POINT_TYPES, list(POINT_TYPES))):
        value = body.get(field, default)
        if (not isinstance(value, list) or not value or len(value) > len(options)
                or any(type(x) is not str or x not in options for x in value)
                or len(set(value)) != len(value)):
            raise ValueError(f"{field} 不合法")
        result[field] = value
    result["strategy"] = strategy
    from chanlun.screening import POLICY
    if body.get('timeframe_policy', POLICY) != POLICY:
        raise ValueError('当前选股按 5m 和 30m 的已确认点位分别计算')
    result['timeframe_policy'] = POLICY
    result["alert_mode"] = "native_center_signals"
    levels = body.get("structural_levels", [0])
    if not isinstance(levels, list) or len(levels) != 1 or type(levels[0]) is not int or levels[0] != 0:
        raise ValueError("当前选股只支持本周期结构级别 0")
    result["structural_levels"] = levels
    minimum = body.get("minimum_operating_frequency")
    if minimum is not None:
        if (type(minimum) is not str or minimum not in SCREENING_PERIODS
                or result["frequencies"] != [minimum]):
            raise ValueError("最低操作周期必须是本轮实际计算的单一物理周期")
        result["minimum_operating_frequency"] = minimum
    for field, default, limit in (("recent_sessions", 5, 20), ("max_anchor_sessions", 20, 60),
                                  ("workers", 16, 16)):
        value = body.get(field, default)
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError(f"{field} 必须是 1–{limit} 的整数")
        result[field] = value
    result["exclude_st"] = body.get("exclude_st", True)
    for field, default in (("include_weak_second", False),):
        result[field] = body.get(field, default)
        if type(result[field]) is not bool:
            raise ValueError(f"{field} 必须为布尔值")
    gain = body.get("max_anchor_gain_pct", 10)
    if type(gain) not in (int, float) or not math.isfinite(gain) or not 0 <= gain <= 100:
        raise ValueError("距买卖点的顺向涨跌幅上限必须是 0–100 的百分数")
    result["max_anchor_gain_pct"] = gain
    if type(result["exclude_st"]) is not bool:
        raise ValueError("exclude_st 必须为布尔值")
    codes = body.get("codes", [])
    if (not isinstance(codes, list) or len(codes) > max_codes
            or any(type(c) is not str or not re.fullmatch(r"(?:SH|SZ|BJ)\.\d{6}", c) for c in codes)
            or (scope == "codes" and not codes) or (scope != "codes" and codes)):
        raise ValueError(f"指定范围需填写 1–{max_codes} 个 SH./SZ./BJ. 股票代码，全市场无需代码")
    result["codes"] = list(dict.fromkeys(codes))
    symbols = body.get("symbols", [])
    if scope == "symbols":
        from chanlun.screening.markets import validate_symbol
        if (not isinstance(symbols, list) or not 1 <= len(symbols) <= max_codes
                or any(not isinstance(s, dict) or set(s) - {"market", "code", "name", "origin"}
                       or not validate_symbol(s.get("market"), s.get("code"))
                       or not isinstance(s.get("name", ""), str) or len(s.get("name", "")) > 200 for s in symbols)):
            raise ValueError("跨市场标的列表不合法")
        result["symbols"] = list({(s["market"], s["code"]): s for s in symbols}.values())
    elif symbols:
        raise ValueError("仅指定跨市场范围可携带标的列表")
    return result


class ScreeningManager:
    def __init__(self, root=None, *, now=None, max_codes=100, warm_results=True, reuse_workers=False, intraday_discovery=False):
        self._root = root
        self._intraday_discovery = intraday_discovery
        self._max_codes = max_codes
        self._warm_results = warm_results
        self.background_committed_reads = bool(reuse_workers)
        self._reuse_workers = bool(reuse_workers and os.name == "nt")
        if self._reuse_workers and warm_results:
            raise ValueError("Reusable monitor workers cannot wait for page-result warmup")
        self._lock = threading.Lock()
        self._results_lock = threading.Lock()
        self._results_key = None
        self._results_future = None
        self._progressive_results = None
        self._committed_cursor = {}
        self._process = None
        self._revision_lock = threading.Lock()
        self._revision_checked = None
        self._versions = (None, None)
        self._now = now or (lambda: datetime.now(CN))

    @property
    def root(self):
        return Path(self._root) if self._root else config.get_data_path() / "screening"

    def _directory(self):
        latest = self.root / "latest.json"
        if not latest.exists():
            return None
        run_id = read_state_json(latest)["run_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("选股任务标识无效")
        return self.root / run_id

    def status(self):
        return self._status(self._directory())

    def scheduler_status(self):
        """当前生命周期/源标识；冻结字节在消费时进行校验。"""
        return self._scheduler_status_at(self._directory())

    def _scheduler_status_at(self,directory):
        reader=self._status
        if getattr(reader,'__func__',None) is ScreeningManager._status:
            return reader(directory,scheduler=True)
        return reader(directory)

    def notification_source_status(self):
        """仅读取当前模型标识用于通知验证。

        Full status 也协调了工作者生命周期并计算了无关的市场新鲜度。两者都不应出现在有上限的通知读取器中。
        重用与常规状态路径相同的五秒修订策略。
        """
        state = self._runtime_source_status()
        # 通知验证器不得将新生成的磁盘版本视为该进程实际已加载的代码版本。
        return {"current_source_revision": state['current_source_revision'] if state['runtime_current'] else None}

    def _runtime_source_status(self, *, force=False):
        with self._revision_lock:
            if force or self._revision_checked is None or time.monotonic() - self._revision_checked >= 5:
                try:
                    revision = source_revision()
                    self._versions = revision, _result_reader_revision(revision)
                except OSError:
                    self._versions = None, None
                self._revision_checked = time.monotonic()
            revision, reader = self._versions
        current = reader == _RESULT_READER_REVISION
        return {'current_source_revision': revision, 'result_reader_revision': _RESULT_READER_REVISION,
                'current_reader_revision': reader,
                'runtime_current': current, 'restart_required': not current,
                'runtime_message': '' if current else ('选股规则文件暂不可核对，请恢复文件后重启应用。'
                    if reader is None else '运行中的选股服务尚未加载新版规则，请重启应用后复核结果。')}

    def _status(self, directory, *, scheduler=False):
        """读取一个已固定运行；并发启动可能改变 latest.json。"""
        from .storage_capacity import snapshot as storage_snapshot
        runtime = self._runtime_source_status()
        if directory is None:
            return {"status": "idle", "selected": [], "reason_labels": {**REASON_LABELS, **OWNERSHIP_REASON_LABELS, **SEMANTIC_REASON_LABELS},
                    "selection_policy_version": SELECTION_POLICY_VERSION, **runtime}
        state = read_state_json(directory / "status.json")
        if state.get("run_id") != directory.name:
            raise ValueError("选股任务状态与目录不一致")
        state = reconcile_interrupted(directory,state,alive=_pid_alive)
        if (state["status"] in {"starting", "running"}
                and time.time() - state.get("updated_at", state.get("started_at", 0)) > 30
                and not state.get("worker_pid")):
            # Legacy启动记录没有可证明的过程负责人。可以重试这些记录，但它们仍然不会被自动删除。
            state = {**state, "status": "interrupted", "error": "选股工作进程已退出，可重新运行"}
        state["reason_labels"] = {**REASON_LABELS, **OWNERSHIP_REASON_LABELS, **SEMANTIC_REASON_LABELS}
        state["selection_policy_version"] = SELECTION_POLICY_VERSION
        state["result_reader_revision"] = _RESULT_READER_REVISION
        state["cancel_requested"] = (directory / "cancel").exists() or (directory / "priority_handoff.json").exists()
        if state.get('status') == 'cancelled':
            try:
                handoff = read_state_json(directory / 'policy_handoff.json')
                requested = handoff.get('requested_at')
                if (handoff.get('schema') == 'screening-policy-handoff-v1'
                        and handoff.get('run_id') == state.get('run_id')
                        and handoff.get('source_revision') == state.get('source_revision')
                        and state.get('source_revision')
                        and type(requested) in (int,float) and math.isfinite(requested)
                        and state.get('started_at',0) <= requested <= time.time()):
                    state['stop_reason'] = 'policy_update'
            except (OSError,ValueError,TypeError,AttributeError):
                pass
        if not scheduler:
            state["evidence_version"] = evidence_version(directory)
        state.update(runtime)
        state["source_current"] = bool(runtime['runtime_current'] and state.get("source_revision")) and state["source_revision"] == runtime["current_source_revision"]
        # 源代码的更换会导致内容的再次使用变得不可行，但是，一旦某个本地化版本经过验证，它仍然可以在其“截止时间”之后继续被审查。
        settings = state.get("settings", {})
        state["frozen_native_review"] = bool(
            runtime['runtime_current'] and state["source_current"] is False and state.get("status") == "completed"
            and isinstance(state.get("source_revision"), str)
            and re.fullmatch(r"[0-9a-f]{64}", state["source_revision"])
            and settings.get("strategy") == DIRECT_STRATEGY
            and settings.get("alert_mode") == "native_center_signals"
        )
        if state['frozen_native_review']:
            from .screening_refresh_schedule import deferred_for
            state['refresh_at_next_schedule'] = deferred_for(directory, state, runtime["current_source_revision"])
        if not scheduler:
            state.update(self._freshness(state))
            state['storage_capacity']=storage_snapshot(self.root)
        return state

    def _freshness(self, state):
        now = self._now()
        result = {"freshness_checked_at": int(now.timestamp()), "data_current": None, "cutoff_current": None,
                  "input_revision_state": "not_rechecked",
                   "freshness_state": "pending", "expected_cutoffs": {}}
        market_cutoffs = state.get("market_cutoffs")
        if isinstance(market_cutoffs, dict):
            from chanlun.screening.markets import closed_bar_cutoff
            finished = state.get("status") in {"completed", "cancelled", "interrupted", "failed"}
            if not market_cutoffs:
                return {**result, "freshness_state": "unknown" if finished else "pending",
                        "freshness_message": "本轮未取得可核对的行情截止记录。" if finished else "正在等待各市场的行情截止记录。"}
            expected_markets, checks = {}, {}
            for market, periods in market_cutoffs.items():
                checks[market] = {}
                if not isinstance(periods, dict) or not periods:
                    checks[market]["unknown"] = {"state": "unknown", "message": "市场周期记录缺失或无效"}
                    continue
                code = state.get("market_clock_symbols", {}).get(market)
                for frequency, cutoff in periods.items():
                    check = {"source_closed_at": cutoff}
                    checks[market][frequency] = check
                    if type(cutoff) is not int:
                        check.update(state="pending" if cutoff is None and not finished else "unknown",
                                     message="尚未取得有效行情截止时间")
                        continue
                    try:
                        if market != "a" and not code:
                            raise ValueError("缺少用于核对市场收盘时刻的标的")
                        expected = closed_bar_cutoff(market, code, now, frequency)
                        if type(expected) is not int or cutoff > expected:
                            raise ValueError("保存截止时间晚于当前可核对时刻，或市场收盘时刻无效")
                    except (ValueError, OSError) as exc:
                        check.update(state="unknown", message=str(exc))
                        continue
                    expected_markets.setdefault(market, {})[frequency] = expected
                    check.update(state="cutoff_current" if cutoff == expected else "stale", expected_closed_at=expected)
            states = {check["state"] for periods in checks.values() for check in periods.values()}
            current = False if "stale" in states else True if states == {"cutoff_current"} else None
            freshness = ("stale" if current is False else "cutoff_current" if current is True
                         else "pending" if "pending" in states else "partial" if "cutoff_current" in states else "unknown")
            messages = []
            if "stale" in states:
                messages.append("部分市场已有新的已收盘 K 线，本轮结果仅代表保存时刻。")
            elif "cutoff_current" in states:
                messages.append("已分别核对有有效截止时间的市场，复核图使用本轮保存行情。")
            if "pending" in states:
                messages.append("仍有市场正在等待行情截止记录。")
            if "unknown" in states:
                messages.append("部分市场时效无法核对，请查看对应市场状态及数据诊断。")
            return {**result, "cutoff_current": current, "data_current": False if current is False else None,
                    "expected_market_cutoffs": expected_markets,
                    "market_freshness": checks, "freshness_state": freshness,
                    "freshness_message": "".join(messages)}
        cutoffs = state.get("cutoffs")
        if not cutoffs:
            return result
        try:
            from chanlun.screening.markets import closed_bar_cutoff
            expected = {f: closed_bar_cutoff("a", "", now, f) for f in cutoffs}
            if state.get("settings", {}).get("strategy") == STRATEGY and "5m" in expected:
                expected["1m"] = closed_bar_cutoff("a", "", datetime.fromtimestamp(expected["5m"], CN), "1m")
        except (ValueError, OSError) as exc:
            return {**result, "freshness_state": "unknown",
                    "freshness_message": f"无法核对结果时效：{exc}"}
        current = all(cutoffs[f] == t for f, t in expected.items())
        return {**result, "cutoff_current": current, "data_current": None if current else False,
                "expected_cutoffs": expected, "freshness_state": "cutoff_current" if current else "stale",
                "freshness_message": ("收盘截止时间一致；尚未重新核对全体历史行情修订。复核图使用本次保存的行情。"
                                      if current else "已有新的收盘 K 线，本结果仅代表原截止时刻，请重新运行选股")}

    def results(self, *, background=False, persist=False, project=None, available=False):
        directory = self._directory()
        state = self._status(directory)
        # 即使最终提交的数量没有变化，生命周期的变化也会替换已发布的负载。稳定的负载标识仍然可以被列表投影使用；在每次读取时，实时更新的新鲜度信息也会被合并进来。
        key = (str(directory), state.get("status"), state.get("completed"), state.get("evidence_version"), SELECTION_POLICY_VERSION,
               state.get("source_current"),
               state.get("frozen_native_review"),
               state.get("current_source_revision"),
               _RESULT_READER_REVISION,
               json.dumps({k: state.get(k) for k in ("settings", "cutoffs", "source_revision")}, sort_keys=True))
        if directory is not None and (
                state.get("status") in {"starting", "running"} and state.get("source_current")
                or self._progressive_results is not None and self._progressive_results.matches(directory, state)
                and self._progressive_results.persisted_key != key):
            with self._results_lock:
                if self._progressive_results is None:
                    self._progressive_results = ProgressiveResults(self._read_results)
                reader = self._progressive_results
                prior_key, prior_future = self._results_key, self._results_future
            payload = reader.results(directory, state, background=background, available=available)
            if (state.get("status") == "completed" and not payload["results_loading"]
                    and reader.persisted_key != key):
                context = reader.key(directory, state)
                with reader.lock:
                    guard, snapshot, persisted = reader.guard, reader.payload, reader.persisted_key
                    # 返回的列表仍在此处引用它们不可变的发布快照；调用者在下方进行投影或深拷贝。
                    owns_payload = (reader.context == context and (
                        payload.get("processed_symbols") is snapshot.get("processed_symbols")
                        or payload.get("results_through") == 0 and guard is None and not snapshot))
                self._save_results_cache(directory, state, key, payload)
                with self._results_lock, reader.lock:
                    if (owns_payload and reader.context == context and reader.guard is guard
                            and reader.payload is snapshot and reader.persisted_key == persisted
                            and self._results_key == prior_key and self._results_future is prior_future):
                        reader.persisted_key = key
                        self._results_key, self._results_future = key, Future()
                        self._results_future.set_result(payload)
            view = payload if project is None else project(payload)
            return {**deepcopy(view), **state, **{name: payload[name] for name in (
                "results_through", "results_loading", "results_available", "results_partial")}}
        pending = {**state, "results_loading": True, "selected": [], "observations": [],
                   "recent_rejections": [], "errors": [], "rejection_counts": {}}
        while True:
            launch = False
            with self._results_lock:
                future = self._results_future
                matching = future is not None and self._results_key == key
                if not matching and (future is None or future.done()):
                    future = Future()
                    self._results_future, self._results_key = future, key
                    matching = launch = True
            if not matching:
                # 已经改变的run/version现在会等待当前正在运行的读取器，而不是在每次投票时都重新进行完整的市场证据读取操作。
                if background:
                    return pending
                try:
                    future.result()
                except Exception:
                    pass
                continue
            if launch:
                try:
                    cached = self._load_results_cache(directory, state, key)
                    if cached is not None:
                        future.set_result(cached)
                    elif background:
                        threading.Thread(target=self._prepare_results, args=(future, directory, state),
                                         name="screening-results", daemon=True).start()
                    else:
                        self._prepare_results(future, directory, state)
                except Exception as error:
                    # 在缓存I/O/thread创建之前，预订就已经存在了。
                    # 释放它，并在初始化失败时唤醒其等待者。
                    with self._results_lock:
                        if self._results_future is future:
                            self._results_future = None
                            self._results_key = None
                    if not future.done():
                        future.set_exception(error)
                    raise
            if background and not future.done():
                return pending
            try:
                payload = future.result()
            except Exception:
                with self._results_lock:
                    if self._results_future is future:
                        self._results_future = None
                        self._results_key = None
                raise
            if persist:
                self._save_results_cache(directory, state, key, payload)
            view = payload if project is None else project(payload)
            return {**deepcopy(view), **state, "results_loading": False}

    @staticmethod
    def _results_cache_key(key):
        return screening_result_storage.cache_key(key)

    def _load_results_cache(self, directory, state, key):
        return screening_result_storage.load(directory, state, self._results_cache_key(key))

    def _save_results_cache(self, directory, state, key, payload):
        screening_result_storage.save(directory, state, self._results_cache_key(key), payload)

    def _prepare_results(self, future, directory, state):
        try:
            payload = self._read_results(directory, state)
            with self._results_lock:
                key = self._results_key if self._results_future is future else None
            if key is not None:
                self._save_results_cache(directory, state, key, payload)
            future.set_result(payload)
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)

    def committed_results(self, after_completed=0, *, limit=16):
        """仅读取下一个已提交的符号用于实时监控。

        工作进度在保存其 JSONL 行和证据后发布。不要从仍在计算的符号中推断缺失的信号。
        """
        directory = self._directory()
        state = self._scheduler_status_at(directory)
        completed = state.get("completed", 0)
        pinned = {**state, "completed": min(completed, after_completed + limit),
                  "frozen_native_review": False}
        try:
            result = self._read_results(directory, pinned, after_completed=after_completed,
                                        record_cursor=self._committed_cursor)
            if state.get('source_current') is not False and result.get('results_through')!=pinned['completed']:
                raise ValueError('committed record count mismatch')
        except (OSError,ValueError,TypeError,KeyError,AttributeError,EOFError) as exc:
            raise MonitorResultsReadError(state.get('run_id'),type(exc).__name__) from exc
        return {**result, "completed": completed}

    def _read_results(self, directory, state, *, after_completed=0, record_offset=0, record_cursor=None):
        frozen_native_review = state.get("frozen_native_review") is True
        if state.get("source_current") is False and not frozen_native_review:
            # 之前那些递归点运行的结果不得被重新发布为实时中心提示信息，也不得在每个工作台刷新时再次显示。
            return {**state, "selected": [], "observations": [], "consolidation_alerts": [],
                    "recent_rejections": [], "processed_symbols": [],
                    "results_through": after_completed, "errors": [],
                    "rejection_counts": {}, "observation_count": 0,
                    "selected_symbols": 0}
        selected, observations, recent_rejections, errors, counts = [], [], [], [], {}
        evaluation_warnings = []
        source_rejections, source_pending = [], []
        historical_confirmed = []
        consolidation_alerts, verified_periods = [], []
        historical_recheck_periods = []
        lower_point_witnesses = []
        processed_symbols, processed_periods, empty_result_symbols, results_through = [], [], [], after_completed
        semantic_exclusions = 0
        lifetime_exclusions = 0
        policy_exclusions = 0
        frozen_nonholdings = None
        if directory is not None:
            # record_lines 仅交付已经提交且以换行结尾的完整记录。
            for index, line in record_lines(directory, state.get("completed"), after_completed, record_offset,
                                            cursor=record_cursor):
                item = decode_json(line)
                processed_symbols.append({"market": item.get("market", "a"), "code": item["code"]})
                requested = item.get('requested_frequencies', [])
                processed_periods.extend({**processed_symbols[-1], 'frequency':frequency}
                                         for frequency in (requested or [r['frequency'] for r in item['rows']]))
                if item.get('rows') == [] and not item.get('error'):
                    empty_result_symbols.append(processed_symbols[-1])
                results_through = index + 1
                if item.get("error"):
                    errors.append({"code": item["code"], "market": item.get("market", "a"), "error": item["error"],
                                   **({'frequency':requested[0]} if len(requested)==1 else {}),
                                   **({"reasons": item["reasons"]} if item.get("reasons") else {})})
                for row in item["rows"]:
                    policy_exclusions += sum(bool(set(c.get('reasons', [])) & {
                        'THIRD_BUY_NOT_FIRST_UP_CENTER', 'THIRD_BUY_CENTER_SEQUENCE_UNKNOWN'})
                        for c in row.get('recent_rejections', []) if c.get('center_sequence'))
                    header = {k: row[k] for k in ("code", "market", "name", "frequency", "source_closed_at", "input_fingerprint",
                                                  "latest_close", "structure_price_quantum") if k in row}
                    timeline = row.get('processing_timeline') or {}
                    from chanlun.screening.worker_transport import TIMING_SCOPE
                    if timeline.get('measurement_scope') == TIMING_SCOPE:
                        header['scan_finished_at'] = timeline.get('calculation_finished_at')
                    source_rejections.extend({**header, **record} for record in row.get('source_rejections', []))
                    source_pending.extend({**header, **record} for record in row.get('source_pending', []))
                    if not row.get('data_errors') and row.get('evaluation_errors'):
                        # 合格的动作可以与无关的不完整中枢共存。在native/period-specific分支完成该行之前发布其诊断。
                        evaluation_warnings.append({**header, 'reasons': row['evaluation_errors'],
                            **{key: row[key] for key in ('evaluation_diagnostics', 'diagnostic_sample') if key in row}})
                    if (not item.get("error") and not row.get("error") and not row.get("data_errors")
                            and type(row.get("source_closed_at")) is int):
                        from chanlun.screening.evaluation import signal_activity
                        verified_periods.append({**header,
                             **{key: row[key] for key in ("consolidation_checks", "point_preview_checked",
                                "next_bar_buy_checks", "next_bar_buy_deadlines") if key in row},
                             'signal_activity': signal_activity(row),
                             'evaluation_partial': bool(row.get('evaluation_errors')),
                             'timings_ms':row.get('timings_ms',{}),'replays_reused':row.get('replays_reused',0),
                             'processing_timeline':row.get('processing_timeline',{}),
                            'evidence':row.get('evidence'), 'price_basis_revision':row.get('price_basis_revision'),
                            "consolidation_checked": row.get("consolidation_checked") is True
                                and not row.get("consolidation_error") and not row.get("consolidation_rejections")})
                    from chanlun import screening as timeframe_policy
                    from chanlun.screening import interval_evidence as archive
                    current_policy = timeframe_policy.enabled(state.get('settings', {}))
                    role_policy = state.get('settings', {}).get('timeframe_policy') == archive.ARCHIVED_POLICY
                    if current_policy:
                        if row['frequency'] not in timeframe_policy.SCREENING_PERIODS:
                            raise ValueError("当前选股结果的信号周期无效")
                        header.update(timeframe_policy=timeframe_policy.POLICY, operating_role="independent")
                    nested = state.get("settings", {}).get("strategy") == STRATEGY
                    if role_policy:
                        header.update(timeframe_policy=archive.ARCHIVED_POLICY,
                                      operating_role=archive.ARCHIVED_ROLES.get(row['frequency']),
                                      confirmation_evidence=row.get('confirmation_evidence', {}),
                                      background_evidence=row.get('background_evidence', {}),
                                      background_diagnostics=row.get('background_diagnostics', {}))
                    if nested:
                        header.update(strategy=STRATEGY, confirmation_evidence=row.get("confirmation_evidence", {}))
                    if not frozen_native_review and (row.get("consolidation_error") or row.get("consolidation_rejections")):
                        errors.append({**header, "signal_type": "consolidation_divergence",
                                       "reasons": ["CONSOLIDATION_EVIDENCE_MISSING"], "error": row.get("consolidation_error")})
                    if (not frozen_native_review and row.get("consolidation_alerts")
                            and not item.get("error") and not row.get("data_errors") and not row.get("error")):
                        try:
                            manifest = row.get("evidence", {})
                            health = evidence_health(directory, row["code"], row["frequency"], manifest)
                            catalog, source_valid = evidence_consolidation_catalog(
                                directory, row["code"], row["frequency"], manifest,
                                source_closed_at=row.get("source_closed_at"))
                            if not health["complete"] or not health["verified"]:
                                raise ValueError("consolidation evidence unavailable")
                            from chanlun.screening.evidence import evidence_consolidation_lifetimes
                            lifetimes = evidence_consolidation_lifetimes(
                                directory, row["code"], row["frequency"], manifest,
                                source_closed_at=row.get("source_closed_at"))
                            verified = []
                            for candidate in row["consolidation_alerts"]:
                                alert = candidate["alert"]
                                from chanlun.screening.center_evidence import PREVIEW_AUDIT
                                audit_keys = PREVIEW_AUDIT if alert.get("status") == "warning" else REPLAY_CHECKS
                                if (catalog.get(alert["alert_id"]) != alert or not source_valid.get(alert["alert_id"])
                                        or candidate.get("reasons") != []
                                        or not all(candidate.get("audit", {}).get(key) is True for key in audit_keys)):
                                    raise ValueError("consolidation record disagrees with frozen proof")
                                if lifetimes.get(alert["alert_id"]):
                                    continue
                                verified.append({**header, **candidate, "evidence_verified": True, "evidence": manifest})
                            consolidation_alerts.extend(verified)
                        except (OSError, ValueError, KeyError, TypeError):
                            errors.append({**header, "signal_type": "consolidation_divergence",
                                           "reasons": ["CONSOLIDATION_EVIDENCE_MISSING"]})
                    if (
                        state.get("settings", {}).get("strategy") == DIRECT_STRATEGY
                        and row.get("frequency") == "1m"
                        and not item.get("error")
                        and not row.get("data_errors")
                        and not row.get("error")
                    ):
                        try:
                            verified = verified_minute_buy_points(directory, row["code"], row)
                            lower_point_witnesses.extend(
                                {**header, **witness, "evidence": row["evidence"],
                                 "evidence_verified": True}
                                for witness in verified
                            )
                        except (OSError, ValueError, KeyError, TypeError):
                            errors.append({**header,
                                           "reasons": ["LOWER_POINT_EVIDENCE_MISMATCH"]})
                    if not item.get("error") and not row.get("data_errors") and not row.get("error"):
                        from chanlun.screening.center_evidence import is_point_preview, PREVIEW_AUDIT
                        history_ids = {id(c) for c in row.get('historical_confirmed', [])}
                        native_signals = [*row.get('selected', []), *row.get('historical_confirmed', []), *([candidate for candidate in row.get('observations', [])
                            if candidate.get('point', {}).get('status') == 'confirmed'
                            and candidate.get('point', {}).get('evidence_scope') == 'native_center_signal'] if frozen_native_review else
                            [candidate for candidate in row.get('observations', []) if is_point_preview(candidate.get('point', {}))
                             or role_policy and candidate.get('nested_confirmation', {}).get('policy') == archive.ARCHIVED_POLICY])]
                        if role_policy and row.get('frequency') == '30m':
                            for reason, count in row.get('reason_counts', {}).items():
                                counts[reason] = counts.get(reason, 0) + count
                            continue
                        if frozen_native_review and native_signals:
                            from .historical_native_pool import historical_native_period
                            try:
                                period = historical_native_period(directory, row, state.get("source_revision"))
                                if period is not None:
                                    historical_recheck_periods.append(period)
                            except (OSError, ValueError, KeyError, TypeError):
                                pass  # 没有任何旧的规则或无法验证的“目标”被重新发布出来。
                        if frozen_native_review and (not native_signals or not all(
                            candidate.get("point", {}).get("evidence_scope") == "native_center_signal"
                            and point_evidence_supported(candidate.get("point"), frozen=True)
                            for candidate in native_signals
                        )):
                            if native_signals:
                                errors.append({**header, "reasons": ["STRUCTURE_MISMATCH"],
                                               "error": "保存结果缺少当前本周期中枢规则证据"})
                            for reason, count in row.get("reason_counts", {}).items():
                                counts[reason] = counts.get(reason, 0) + count
                            # 历史回溯从未进入下方已停用的递归/观察结果读取器。
                            continue
                        if native_signals and all(
                            candidate.get("point", {}).get("evidence_scope") == "native_center_signal"
                            for candidate in native_signals
                        ):
                            manifest = row.get("evidence", {})
                            try:
                                health = evidence_health(
                                    directory, row["code"], row["frequency"], manifest,
                                )
                                point_catalog, center_catalog, source_valid = evidence_native_signal_catalog(
                                    directory, row["code"], row["frequency"], manifest,
                                    source_closed_at=row.get("source_closed_at"),
                                )
                                if not health["complete"] or not health["verified"]:
                                    raise ValueError("native center signal evidence is incomplete")
                                try:
                                    require_unique_actions(point_catalog, source_valid)
                                except SourceOwnershipConflict as exc:
                                    conflicted = {source['point_id'] for conflict in exc.conflicts
                                                  for source in conflict['sources']}
                                    rejected = [candidate for candidate in native_signals
                                                if candidate['point']['point_id'] in conflicted]
                                    if rejected:
                                        evaluation_warnings.append({**header, 'reasons': [exc.reason],
                                            'ownership_conflicts': exc.conflicts,
                                            'rejected_candidate_count': len(rejected)})
                                        recent_rejections.extend({**header, **candidate, 'reasons': [exc.reason]}
                                                                 for candidate in rejected)
                                        counts[exc.reason] = counts.get(exc.reason, 0) + len(rejected)
                                    # 拒绝所有冲突动作的解释。本期间其他独立合格的动作保持正常验证。
                                    native_signals = [candidate for candidate in native_signals
                                                      if candidate['point']['point_id'] not in conflicted]
                                exit_plans = (evidence_exit_catalog(directory, row["code"], row["frequency"], manifest)
                                              if native_signals else {})
                                eligible_native, eligible_previews, eligible_history = [], [], []
                                following = (evidence_confirmation_catalog(directory, row["code"], row["frequency"], manifest)
                                             if native_signals else {})
                                main_snapshot = lower_snapshot = higher_snapshot = None
                                if native_signals and role_policy and row['frequency'] == '5m':
                                    _, main_snapshot, _ = load_evidence(directory, row['code'], '5m', manifest)
                                    direct_candidates = [c for c in native_signals if c.get('confirmation_mode') == archive.NONHOLDING_BUY]
                                    if len(direct_candidates) != len(native_signals):
                                        try:
                                            if row.get('confirmation_evidence'):
                                                _, lower_snapshot, _ = load_evidence(directory, row['code'], '1m', row['confirmation_evidence'])
                                            if row.get('background_evidence'):
                                                _, higher_snapshot, _ = load_evidence(directory, row['code'], '30m', row['background_evidence'])
                                        except (OSError, ValueError, KeyError, TypeError, EOFError):
                                            if not direct_candidates:
                                                raise
                                            evaluation_warnings.append({**header, 'reasons': ['EVIDENCE_MISSING'],
                                                'rejected_candidate_count': len(native_signals) - len(direct_candidates)})
                                            native_signals = direct_candidates
                                sequences = None
                                if any(c['point'].get('point_type') in {'3buy', '3sell'} for c in native_signals):
                                    from chanlun.screening.confirmation import CenterSequences
                                    if main_snapshot is None:
                                        _, main_snapshot, _ = load_evidence(directory, row['code'], row['frequency'], manifest)
                                    sequences = CenterSequences(main_snapshot, source_valid)
                                for candidate in native_signals:
                                    point = candidate["point"]
                                    historical = id(candidate) in history_ids
                                    preview = is_point_preview(point)
                                    if current_policy and not historical:
                                        expected = timeframe_policy.independent_selection(point, row["frequency"])
                                        if (point.get("status") != "confirmed" or preview
                                                or candidate.get("nested_confirmation") is not None
                                                or any(candidate.get(k) != v for k, v in expected.items())):
                                            raise ValueError("保存点位的周期或确认时刻不符")
                                        timing = candidate.get("confirmation_timing") or {}
                                        saved_close = exit_plans.get(point["point_id"], {}).get("known_close")
                                        if (not isinstance(timing, dict) or timing.get("known_close") != saved_close
                                                or saved_close is not None and (
                                                    type(timing["known_close"]) not in (float, int)
                                                    or timing.get("structure_available_at") != point["available_at"])):
                                            raise ValueError("首次可知收盘价与冻结证据不符")
                                    combined = role_policy and row['frequency'] == '5m' and not historical
                                    candidate_header = header
                                    if candidate.get('confirmation_mode') == archive.NONHOLDING_BUY:
                                        if frozen_nonholdings is None:
                                            # 已保存的选择必须与本次运行所冻结的会员资格一致。
                                            universe = read_state_json(directory / 'universe.json')
                                            frozen_nonholdings = {(s.get('market', 'a'), s['code']) for s in universe
                                                if isinstance(s, dict) and s.get('holding') is False and not s.get('holding_lookup_failed')}
                                        if (not role_policy or row['frequency'] != '5m'
                                                or (row.get('market', 'a'), row['code']) not in frozen_nonholdings
                                                or point.get('point_type') not in ('1buy', '2buy', '3buy') or point.get('side') != 'buy'
                                                or candidate.get('nested_confirmation') is not None
                                                or any(candidate.get(k) != v for k, v in archive.nonholding_buy_selection(point).items())):
                                            raise ValueError('nonholding 5m buy evidence mismatch')
                                        candidate_header = {k: v for k, v in header.items() if k not in (
                                            'confirmation_evidence', 'background_evidence', 'background_diagnostics')}
                                        combined = False
                                    nested_waiting = combined and candidate.get('selection_status') == 'approaching'
                                    expected_reasons = ['NOT_CONFIRMED'] if preview else []
                                    if combined and candidate.get('nested_confirmation', {}).get('state') != 'confirmed':
                                        expected_reasons.append(archive.PENDING)
                                    if combined:
                                        # 可能会出现依赖错误，表现为等待状态；此时无法授权交易或发送完成通知。
                                        expected_background = archive.background(higher_snapshot,
                                            side=point['side'], expected_cutoff=row.get('background_source_closed_at'),
                                            as_of=main_snapshot['source_closed_at'], price_basis=main_snapshot['price_basis_revision'])
                                        if (not archive.saved_binding_valid(candidate, main_snapshot, lower_snapshot)
                                                or candidate.get('background_30m') != expected_background):
                                            if not direct_candidates:
                                                raise ValueError('saved peer evidence mismatch')
                                            evaluation_warnings.append({**header, 'reasons': ['EVIDENCE_MISSING'],
                                                'point_id': point['point_id'], 'rejected_candidate_count': 1})
                                            continue
                                    if (not preview and (point.get("status") != "confirmed"
                                            or point.get("formal_point_issued") is not True
                                            or not point_evidence_supported(point, frozen=frozen_native_review))
                                            or candidate.get("reasons") != expected_reasons
                                            or not all(candidate.get("audit", {}).get(key) is True
                                                       for key in (PREVIEW_AUDIT if preview else REPLAY_CHECKS))
                                             or point_catalog.get(point.get("point_id")) != point
                                             or source_valid.get(point.get("point_id")) is not True
                                            or center_catalog.get(point.get("center_id")) != candidate.get("center")):
                                        raise ValueError("native center signal proof mismatch")
                                    lifetime = [] if preview else native_selection_lifetime_reasons(
                                        point, point_catalog.values(), following, source_valid)
                                    if historical:
                                        from chanlun.screening.confirmation import history_detail
                                        detail = history_detail(point, list(point_catalog.values()), following, source_valid)
                                        if (not detail or candidate.get('history') != detail or candidate.get('historical_only') is not True
                                                or candidate.get('selection_status') != 'historical'):
                                            raise ValueError('retired first-point history mismatch')
                                        eligible_history.append({**header, **candidate, 'strategy': 'native_center_signals',
                                            'evidence': manifest, 'evidence_verified': True, 'evidence_available': True,
                                            'evidence_chart_available': manifest.get('chart_saved') is True,
                                            'frozen_native_review': frozen_native_review})
                                        continue
                                    if lifetime:
                                        lifetime_exclusions += 1
                                        recent_rejections.append({**header, **candidate, "reasons": lifetime})
                                        for reason in lifetime:
                                            counts[reason] = counts.get(reason, 0) + 1
                                        continue
                                    sequence = sequences.assess(point) if sequences is not None else None
                                    if (not frozen_native_review and point.get('variant') == 'weak_divergence'
                                            and state.get('settings', {}).get('include_weak_second') is not True):
                                        policy_exclusions += 1
                                        recent_rejections.append({**header, **candidate, 'reasons': ['VARIANT_EXCLUDED']})
                                        counts['VARIANT_EXCLUDED'] = counts.get('VARIANT_EXCLUDED', 0) + 1
                                        continue
                                    (eligible_previews if preview or nested_waiting else eligible_native).append({
                                        **candidate_header, **candidate,
                                        'center_sequence': sequence,
                                        'history_repair': (main_snapshot or {}).get('history_repair'),
                                        "strategy": "native_center_signals",
                                        "evidence": manifest,
                                        "evidence_verified": True,
                                        "evidence_available": True,
                                        "evidence_chart_available": manifest.get("chart_saved") is True,
                                        "frozen_native_review": frozen_native_review,
                                        **({'observation_validation': 'checked'} if nested_waiting else {}),
                                        "confirmation_segment": following.get(point['point_id'], {'state':'pending_confirmation'}) if preview else following[point["point_id"]],
                                        "exit_plan": exit_plans.get(point["point_id"]),
                                    })
                                selected.extend(eligible_native)
                                observations.extend(eligible_previews)
                                historical_confirmed.extend(eligible_history)
                            except (OSError, ValueError, KeyError, TypeError):
                                errors.append({**header, "reasons": ["EVIDENCE_MISSING"]})
                            recent_rejections.extend({**header, **candidate}
                                                     for candidate in row.get("recent_rejections", ()))
                            for reason, count in row.get("reason_counts", {}).items():
                                counts[reason] = counts.get(reason, 0) + count
                            continue
                        legacy_observations = "observations" not in row
                        waiting = [s for s in row.get("observations", row["recent_rejections"])
                                   if is_forming_observation(s)]
                        eligible, eligible_waiting = [], []
                        candidates = [*row["selected"], *waiting]
                        minimum_period = state.get("settings", {}).get("minimum_operating_frequency")
                        operational_risk = None
                        if minimum_period is not None and candidates:
                            risk_frequency = row.get("operational_risk_evidence_frequency")
                            operational_risk = {
                                "declared_minimum_frequency": minimum_period,
                                "physical_frequency": risk_frequency,
                                "risk_filter_state": "pending_frozen_evidence",
                                "formal_structure_independent": True, "tradable": False,
                            }
                            if risk_frequency == minimum_period:
                                manifest = (row.get("confirmation_evidence", {})
                                            if nested and risk_frequency == "1m"
                                            else row.get("evidence", {}))
                                try:
                                    operational_risk = evidence_operational_macd_risk(
                                        directory, row["code"], risk_frequency, manifest,
                                        minimum_period, row.get("operational_macd_risk"),
                                    )
                                except (OSError, ValueError, KeyError, TypeError):
                                    pass
                        point_catalog, center_catalog = {}, {}
                        confirmations = {}
                        exit_plans, lower_exit_plans = {}, {}
                        paired = None
                        if nested and candidates:
                            try:
                                paired = evidence_nested_snapshots(directory, row["code"], row.get("evidence", {}),
                                                                   row.get("confirmation_evidence", {}))
                            except (OSError, ValueError, KeyError, TypeError):
                                pass
                        if any(is_confirmed(s["point"]) for s in candidates):
                            try:
                                confirmations = evidence_confirmation_catalog(
                                    directory, row["code"], row["frequency"], row.get("evidence", {}))
                            except (OSError, ValueError, KeyError, TypeError):
                                pass
                        if any(s["point"].get("point_type") in {"1buy", "2buy", "1sell", "2sell"}
                               or s["point"].get("point_type") in {"3buy", "3sell"} and is_confirmed(s["point"])
                               for s in candidates):
                            try:
                                point_catalog, center_catalog = evidence_semantic_catalog(
                                    directory, row["code"], row["frequency"], row.get("evidence", {}))
                            except (OSError, ValueError, KeyError, TypeError):
                                # 旧等待记录可能缺少冻结证据。缺少一类父点时，不得据此确认买入信号。
                                pass
                        if candidates:
                            try:
                                exit_plans = evidence_exit_catalog(directory, row["code"], row["frequency"], row.get("evidence", {}))
                                if paired is not None:
                                    lower_exit_plans = evidence_exit_catalog(directory, row["code"], "1m", row.get("confirmation_evidence", {}))
                            except (OSError, ValueError, KeyError, TypeError):
                                pass
                        for s in candidates:
                            waiting_candidate = is_forming_observation(s)
                            reasons = point_semantic_reasons(s["point"], point_catalog, center_catalog)
                            if (is_confirmed(s["point"])
                                    and s["point"].get("point_type") in {
                                        "1buy", "1sell", "2buy", "2sell"
                                    }
                                    and point_catalog.get(s["point"].get("point_id")) != s["point"]):
                                reasons.append("STRUCTURE_MISMATCH")
                            if (s["point"].get("point_type") in {"3buy", "3sell"}
                                    and not is_confirmed(s["point"]) and not waiting_candidate):
                                reasons.append("NOT_CONFIRMED")
                            if (is_confirmed(s["point"]) and s["point"].get("point_type") in {"3buy", "3sell"}):
                                saved_point = point_catalog.get(s["point"].get("point_id"))
                                saved_center = center_catalog.get(s["point"].get("center_id"))
                                if (saved_point != s["point"]
                                        or (s.get("center") is not None
                                            and s["center"] != saved_center)):
                                    reasons.append("STRUCTURE_MISMATCH")
                                s = {**s, "center": saved_center}
                            if nested and (row["frequency"] != "5m" or paired is None
                                           or not saved_confirmation_valid(s, *paired)):
                                reasons.append("NESTED_EVIDENCE_MISSING")
                            lifetime_reasons = confirmation_reasons(s["point"], confirmations)
                            semantic_exclusions += bool(reasons)
                            lifetime_exclusions += bool(lifetime_reasons)
                            reasons.extend(lifetime_reasons)
                            s = {**s, "exit_plan": exit_plans.get(s["point"].get("point_id")),
                                 "confirmation_exit_plan": lower_exit_plans.get(
                                     ((s.get("nested_confirmation") or {}).get("point") or {}).get("point_id")),
                                 "operational_macd_risk": operational_risk}
                            if is_confirmed(s["point"]):
                                s = {**s, "confirmation_segment": confirmations.get(s["point"]["point_id"], {"state": "unavailable"})}
                            if reasons:
                                recent_rejections.append({**header, **s, "reasons": reasons})
                                for reason in reasons:
                                    counts[reason] = counts.get(reason, 0) + 1
                            elif waiting_candidate:
                                eligible_waiting.append(s)
                            else:
                                eligible.append(s)
                        waiting = eligible_waiting
                        complete = True
                        if eligible or waiting:
                            health = evidence_health(directory, row["code"], row["frequency"], row.get("evidence", {}))
                            complete = health["complete"]
                            header["evidence"] = row.get("evidence", {})
                            header["evidence_verified"] = health["verified"]
                            header["evidence_available"] = complete
                            header["evidence_chart_available"] = complete and row.get("evidence", {}).get("chart_saved") is True
                            if not complete and (eligible or not legacy_observations):
                                errors.append({**header, "reasons": ["EVIDENCE_MISSING"]})
                        if complete:
                            selected.extend({**header, **s} for s in eligible)
                        if complete or legacy_observations:
                            # 在旧的版本中，这些数据仅保存在拒绝记录中。将它们视为观察结果即可，无需声称已经执行了更新的依赖项检查。
                            observations.extend({**header, **s, "observation_validation":
                                                 "legacy_not_rechecked" if legacy_observations else "checked"}
                                                for s in waiting)
                    recent_rejections.extend({**header, **s} for s in row["recent_rejections"])
                    if row.get("data_errors"):
                        errors.append({**header, "reasons": row["data_errors"], "error": row.get("error"),
                                       "data_quality": row.get("data_quality"),
                                       **{key: row[key] for key in (
                                           'evaluation_errors', 'evaluation_diagnostics', 'diagnostic_sample',
                                           'snapshot_revision', 'price_basis_revision', 'source_started_at',
                                       ) if key in row},
                                       **({'source_preparation':row['source_preparation']}
                                          if 'source_preparation' in row else {})})
                    for reason, count in row["reason_counts"].items():
                        counts[reason] = counts.get(reason, 0) + count
        if state.get("completed") is not None and results_through != state["completed"]:
            raise ValueError("已完成进度对应的结果尚未完整写入，请稍后刷新")
        selected.sort(key=lambda s: (-s.get("selection_available_at", s["point"]["available_at"]), s["code"], s["frequency"]))
        observations.sort(key=lambda s: (-s.get("selection_available_at", s["point"]["available_at"]), s["code"], s["frequency"]))
        lower_point_witnesses.sort(
            key=lambda item: (-item["known_at"], item["code"], item["point_id"])
        )
        failed_symbols = {(error.get("market", "a"), error["code"]) for error in errors
                          if not error.get("frequency") and error.get("signal_type") != "consolidation_divergence"}
        failed_periods = {(error.get("market", "a"), error["code"], error["frequency"]) for error in errors
                         if error.get("frequency") and error.get("signal_type") != "consolidation_divergence"}
        verified_periods = [period for period in verified_periods
                            if (period.get("market", "a"), period["code"]) not in failed_symbols
                            and (period.get("market", "a"), period["code"], period["frequency"]) not in failed_periods]
        return {**state, "selected": selected, "observations": observations,
                "historical_recheck_periods": historical_recheck_periods,
                "consolidation_alerts": consolidation_alerts,
                "verified_periods": verified_periods,
                "lower_point_witnesses": lower_point_witnesses,
                "lower_point_witness_count": len(lower_point_witnesses),
                "recent_rejections": recent_rejections,
                "processed_symbols": processed_symbols, "processed_periods": processed_periods,
                "empty_result_symbols": empty_result_symbols,
                "results_through": results_through,
                "errors": errors, "rejection_counts": counts,
                "evaluation_warnings": evaluation_warnings,
                "source_rejections": source_rejections, "source_pending": source_pending,
                "semantic_exclusion_count": semantic_exclusions,
                "lifetime_exclusion_count": lifetime_exclusions,
                "selection_policy_exclusion_count": policy_exclusions, 'historical_confirmed': historical_confirmed,
                "observation_count": len(observations),
                "selected_symbols": len({(s.get("market", "a"), s["code"]) for s in selected})}

    def evidence(self, source, code, frequency, point_id, *, market="a"):
        result = self.results(available=True)
        if result.get("run_id") != source:
            raise ValueError("该结果已被新一轮选股替换，请刷新选股页面")
        candidate = next((row for row in [*result["selected"], *result["observations"], *result.get('historical_confirmed', [])]
                          if row["code"] == code and row.get("market", "a") == market and (row["frequency"] == frequency
                              or frequency == "1m" and row.get("nested_confirmation", {}).get("strategy") == STRATEGY)
                          and row["point"]["point_id"] == point_id and row.get("evidence_available")), None)
        if candidate is None:
            raise ValueError("本次结果中没有该候选，或它的证据已不可用")
        lower = frequency != candidate["frequency"]
        manifest = candidate.get("confirmation_evidence" if lower else "evidence", {})
        frame, snapshot, health = load_evidence(self.root / source, code, frequency, manifest)
        expected_point = candidate["nested_confirmation"].get("point") if lower else candidate["point"]
        focus_divergence = (candidate['nested_confirmation'].get('divergence') if lower else None)
        if focus_divergence:
            saved_divergence = next((a for a in snapshot.get('native_consolidation_alerts', [])
                                     if a.get('alert_id') == focus_divergence.get('alert_id')), None)
            if saved_divergence != focus_divergence:
                raise ValueError('区间内部力度证据与保存的结构不一致')
        saved_point = next((p for level in snapshot["levels"]
                            if expected_point and level.get("structural_level", 0) == expected_point.get("structural_level", 0)
                            for p in level["points"] if expected_point and p["point_id"] == expected_point["point_id"]), None)
        if saved_point != expected_point or snapshot["source_closed_at"] != candidate["source_closed_at"]:
            raise ValueError("候选记录与保存的结构证据不一致")
        if not lower and is_confirmed(expected_point) and expected_point.get("point_type") in {"3buy", "3sell"}:
            saved_center = next((center for level in snapshot["levels"]
                                 for center in level.get("centers", ())
                                 if center["center_id"] == expected_point.get("center_id")), None)
            if saved_center != candidate.get("center"):
                raise ValueError("候选记录与保存的中枢证据不一致")
        bars = [[int(row.date.timestamp()), float(row.open), float(row.high), float(row.low), float(row.close), float(row.volume)]
                for row in frame.itertuples(index=False)]
        return {"source": source, "candidate": candidate, "focus_point": expected_point,
                'focus_divergence': focus_divergence,
                "bars": bars, "snapshot": snapshot,
                "metadata": {**health, "source_revision": result.get("source_revision"),
                             "source_current": result["source_current"], "cutoff_current": result["cutoff_current"],
                             "source_closed_at": snapshot["source_closed_at"], "input_revision_state": "not_rechecked"}}

    def evidence_history(self, source, code, frequency, point_id, *, first, start, end, market="a"):
        """适配保存的图表几何结构至共享的TradingView历史合约。

        这条路径从未调用市场行情或重新计算历史结构。
        它故意不能在缺失证明时回退到实时数据。
        """
        payload = self.evidence(source, code, frequency, point_id, market=market)
        snapshot, bars = with_point_exit_plans(payload["snapshot"]), payload["bars"]
        if snapshot["point_exit_plans"]:
            attach_point_reviews(snapshot, [b[0] for b in bars], [b[3] for b in bars],
                                 [b[2] for b in bars], [b[4] for b in bars])
        geometry = snapshot.get("chart")
        if not geometry:
            raise ValueError("本轮旧结果未保存完整画线数据，请切换当前行情图表")
        # 日内 QMT 时间戳标记K线收盘。共享数据流将其转换为图表起始时间，与分析页面完全一致。
        duration = {"1m": 60, "5m": 300, "30m": 1800}[frequency]
        indices = [i for i, bar in enumerate(bars) if first or start <= bar[0] - duration < end]
        if not indices:
            return {"s": "no_data"}
        chart = {key: [bars[i][column] for i in indices]
                 for column, key in enumerate(("t", "o", "h", "l", "c", "v"))}
        for key, values in geometry.items():
            if key.startswith(("macd_", "higher_macd_")):
                if values and len(values) != len(bars):
                    raise ValueError("保存的指标与行情长度不一致")
                chart[key] = [values[i] for i in indices] if values else []
            else:
                chart[key] = values
        authoritative = first or indices[-1] == len(bars) - 1
        frozen_structure = {k: v for k, v in snapshot.items() if k != "chart"}
        # 旧联合确认批次的下级图使用本图实际核验过的见证点，避免误选主图点或最新点。
        focus = payload.get("focus_point")
        if focus:
            frozen_structure["screening_focus_point_id"] = focus["point_id"]
        if payload["candidate"].get("operational_macd_risk") is not None:
            frozen_structure["screening_operational_macd_risk"] = payload["candidate"]["operational_macd_risk"]
        return {"s": "ok", **chart, "update": not first, "full_snapshot": authoritative,
                "history_floor": bars[0][0], "history_complete": True,
                "strict_structure_mode": "replace" if authoritative else "unchanged",
                **({"strict_structure": frozen_structure}
                   if authoritative else {})}

    def start(self, body, *, external_notifications=True, force_rebuild=False, monitor_periods=None,
              holding_snapshot=None, due_periods=None, deadline_at=None, source_prefetch=None,
              scheduled_cutoff=None, concurrent_screening_run=None, verified_close_codes=None,
              next_bar_priority_codes=None):
        runtime = self._runtime_source_status(force=True)
        if not runtime['runtime_current']:
            raise RuntimeError(runtime['runtime_message'])
        if type(external_notifications) is not bool:
            raise ValueError("外部通知选项必须是布尔值")
        if type(force_rebuild) is not bool:
            raise ValueError("重新计算选项必须是布尔值")
        if deadline_at is not None:
            if (self._reuse_workers and not self._intraday_discovery or type(deadline_at) not in (int, float)
                    or not math.isfinite(deadline_at) or deadline_at <= self._now().timestamp()):
                raise ValueError('盘中发现截止时间无效' if self._intraday_discovery else '午间选股截止时间无效')
        # 证据请求属于私有监控传输，不属于公开选股偏好。保持公开验证器严格。
        warning_periods = {}
        if self._reuse_workers and isinstance(body, dict):
            body = dict(body)
            warning_periods = body.pop('_warning_evidence_periods', {})
        settings = validate_settings(body, max_codes=self._max_codes)
        if scheduled_cutoff is not None and (
            self._reuse_workers or settings['scope'] not in {'all_a', 'all_a_watchlist'}
            or type(scheduled_cutoff) is not int or not 0 < scheduled_cutoff <= self._now().timestamp()
        ):
            raise ValueError('定时全市场选股截止时间无效')
        if verified_close_codes is not None and (
            scheduled_cutoff is None or '5m' not in settings['frequencies'] or not isinstance(verified_close_codes, list)
            or any(not isinstance(code, str) or not re.fullmatch(r'(?:SH|SZ|BJ)\.[0-9]{6}', code) for code in verified_close_codes)
        ):
            raise ValueError('同收盘优先队列的股票范围无效')
        if concurrent_screening_run is not None and (
            not self._intraday_discovery or settings['workers'] != 1 or not isinstance(concurrent_screening_run, str)
            or not re.fullmatch(r'[0-9a-f]{32}', concurrent_screening_run)
        ):
            raise ValueError('池外发现共享的定时批次无效')
        if self._intraday_discovery and (settings['scope'] != 'symbols' or not set(settings['frequencies']) <= set(SCREENING_PERIODS)
                or settings['strategy'] != DIRECT_STRATEGY or not set(settings['point_types']) <= {'1buy','2buy','3buy'}
                or any(row['market'] != 'a' for row in settings['symbols']) or holding_snapshot is None or external_notifications):
            raise ValueError('池外发现只接受已核实范围内的 A 股 5m、30m 买点任务')
        if source_prefetch is not None:
            from chanlun.screening.source_prefetch import validate_hint
            if not self._reuse_workers or not 1 <= len(settings.get('symbols', ())) <= 64:
                raise ValueError('Source prefetch requires a private bounded monitor batch')
            source_prefetch = validate_hint(source_prefetch)
        if not isinstance(warning_periods, dict):
            raise ValueError('预警复核证据周期不合法')
        if warning_periods:
            allowed = {f"{s['market']}:{s['code']}" for s in settings.get('symbols', [])}
            if (settings['scope'] != 'symbols' or not isinstance(warning_periods, dict)
                    or set(warning_periods) - allowed or any(not isinstance(v, list) or not v
                                                           or any(not isinstance(p, str) or p not in SCREENING_PERIODS for p in v)
                                                           for v in warning_periods.values())):
                raise ValueError('预警复核证据周期不合法')
        if holding_snapshot is not None:
            from chanlun.screening.markets import validate_symbol
            if (settings['scope']!='symbols' or not isinstance(holding_snapshot,list) or len(holding_snapshot)>10000
                    or any(not isinstance(key,str) or ':' not in key or not validate_symbol(*key.split(':',1)) for key in holding_snapshot)):
                raise ValueError('已核验持仓快照不合法')
        if monitor_periods:
            allowed={f"{s['market']}:{s['code']}" for s in settings.get('symbols',[])}
            if (settings['scope']!='symbols' or set(monitor_periods)-allowed
                    or any(not isinstance(v,list) or not v or set(v)-set(SCREENING_PERIODS) for v in monitor_periods.values())):
                raise ValueError('持仓跟踪周期不合法')
            settings['symbols']=[{**s,'_monitor_periods':sorted(set(settings['frequencies'])|set(monitor_periods.get(f"{s['market']}:{s['code']}",[])))}
                                 for s in settings['symbols']]
        if self._reuse_workers and settings['scope'] != 'symbols':
            raise ValueError('Reusable monitoring requires an explicit symbol list')
        if due_periods is not None:
            allowed={f"{s['market']}:{s['code']}":set(s.get('_monitor_periods',settings['frequencies']))
                     for s in settings.get('symbols',[])}
            if (not self._reuse_workers or not isinstance(due_periods,dict) or set(due_periods)!=set(allowed)
                    or any(not isinstance(periods,list) or not periods or not set(periods)<=allowed[key]
                           for key,periods in due_periods.items())):
                raise ValueError('监听待更新周期不合法')
            settings['symbols']=[{**s,'_monitor_periods':sorted(set(due_periods[f"{s['market']}:{s['code']}"]))}
                                 for s in settings['symbols']]
        if next_bar_priority_codes is not None:
            allowed = {row['code'] for row in settings.get('symbols', ())
                       if row['market'] == 'a' and '5m' in row.get('_monitor_periods', settings['frequencies'])
                       and 'a:'+row['code'] not in (holding_snapshot or ())}
            if (not self._intraday_discovery or not self._reuse_workers
                    or not isinstance(next_bar_priority_codes, (set, frozenset))
                    or not next_bar_priority_codes <= allowed):
                raise ValueError('盘中发现的优先标的超出本批五分钟范围')
            settings['symbols'] = [{**row, '_next_bar_priority': True} if row['code'] in next_bar_priority_codes
                                   else row for row in settings['symbols']]
        if source_prefetch is not None:
            from chanlun.screening.source_prefetch import admission_matches_request
            if not admission_matches_request(source_prefetch, {'settings': settings,
                    'holding_snapshot': {'keys': holding_snapshot or []}}):
                raise ValueError('Source prefetch admission differs from the final monitor batch')
        # Web scheduling 和官方本地重跑可能使用独立的管理器。
        # 在读取或发布 latest.json 前共享相同的准入锁。
        dispatch_lock = interprocess_file_lock(self.root / 'worker_dispatch.lock', timeout_seconds=15)
        with self._lock, dispatch_lock:
            if self.status()["status"] in {"starting", "running"}:
                raise RuntimeError("已有选股任务在执行，请等待完成或取消")
            run_id = uuid.uuid4().hex
            directory = self.root / run_id
            request = {"run_id": run_id, "observed_at": self._now().isoformat(),
                       "settings": settings, 'verify_completed_inputs': True}
            if self._intraday_discovery:
                request.update(intraday_discovery=True, prewarm_rolling_windows=False)
            if scheduled_cutoff is not None:
                request['scheduled_cutoff'] = scheduled_cutoff
            if concurrent_screening_run is not None:
                request['concurrent_screening_run'] = concurrent_screening_run
            if deadline_at is not None:
                request.update(deadline_at=deadline_at, deadline_kind='discovery' if self._intraday_discovery else 'noon')
            if not self._reuse_workers and settings.get('alert_mode') == 'native_center_signals':
                request['incremental_periods'] = True
            from chanlun.screening.compute_capacity import budget_request
            request['compute_budget'] = budget_request()
            if self._reuse_workers:
                from .screening_worker_runtime import runtime_request
                request['worker_runtime'] = runtime_request()
            if source_prefetch is not None:
                request['source_prefetch'] = source_prefetch
            if holding_snapshot is not None:
                request['holding_snapshot']={'schema':'monitor-holdings-v1','keys':holding_snapshot}
            if warning_periods:
                request['warning_evidence_periods'] = warning_periods
            if not external_notifications:
                # 运行本地交付策略，独立于股票筛选设置和用户的常规通知偏好。
                request["external_notifications"] = False
            if force_rebuild:
                request["force_rebuild"] = True
            write_json(directory / "request.json",
                       {**request, 'verified_close_codes': verified_close_codes} if verified_close_codes else request)
            launch_state = {**request, "status": "starting", "started_at": time.time(), "completed": 0, "total": 0}
            write_json(directory / "status.json", launch_state)
            write_json(self.root / "latest.json", {"run_id": run_id})
            project = Path(__file__).resolve().parents[4]
            env = {**os.environ, "PYTHONPATH": str(project / "src"), "PYTHONIOENCODING": "utf-8",
                   "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
            try:
                if self._reuse_workers:
                    from .screening_worker_runtime import dispatch
                    process = dispatch(self.root, directory, request, project=project, env=env,
                                       popen=subprocess.Popen,
                                       creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
                    if process is not None:
                        self._process = process
                else:
                    with (directory / "worker.log").open("ab") as log:
                        self._process = subprocess.Popen(
                            [sys.executable, "-m", "chanlun.screening.runner", "--run-dir", str(directory)],
                            cwd=project, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                            creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
                            if os.name == "nt" else 0,
                        )
            except Exception as exc:
                write_json(directory / "status.json", {**request, "status": "failed", "error": str(exc)})
                raise
            launched_process = self._process
        if self._warm_results:
            try:
                threading.Thread(target=self._warm_after_run, args=(directory, launched_process),
                                 name="screening-result-warmup", daemon=True).start()
            except Exception as error:
                _report_start_followup_failure(run_id, 'result warmup', error)
        try:
            return self._status(directory)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, EOFError) as error:
            # process/host已经接受了这次运行。它的状态文件属于该工作线程；请保留所有权，无需重写其进度记录。
            _report_start_followup_failure(run_id, 'status read', error)
            return {**launch_state, 'status_unavailable': True,
                    'error': '任务已启动，详细状态暂不可读取，请稍后刷新'}


    def _warm_after_run(self, directory, process):
        """工作进程提交本批结果后，再准备供页面展示的已核验数据。"""
        try:
            process.wait()
            state = read_state_json(directory / "status.json")
            if state.get("status") == "completed" and self._directory() == directory:
                self.results(persist=True)
        except Exception:
            # 页面仍可按需构建或重试结果。
            pass

    def referenced_runs(self):
        """保留所选运行及正在使用的任何冻结结果读取器。"""
        paths=[self._directory()]
        with self._results_lock:
            if self._results_key:
                paths.append(self._results_key[0])
            reader=self._progressive_results
            if reader is not None:
                for context in (reader.context,reader.requested_context):
                    if context:
                        paths.append(context[0])
        root=self.root.resolve()
        return {Path(path).name for path in paths if path and Path(path).resolve().parent==root
                and re.fullmatch(r'[a-f0-9]{32}',Path(path).name)}

    def release_workers(self):
        if self._reuse_workers:
            from .screening_worker_runtime import release
            with interprocess_file_lock(self.root / 'worker_dispatch.lock', timeout_seconds=15):
                release(self.root)

    def handoff_for_priority(self, expected_run, control):
        """仅监控器验证的优先级请求会触发软切换。"""
        from chanlun.screening.worker_transport import publish_handoff
        with self._lock:
            directory = self._directory()
            if directory is None or directory.name != expected_run:
                return
            status = self._scheduler_status_at(directory)
            if status["status"] not in {"starting", "running"}:
                return
            if (directory / "cancel").exists():
                return
            try:
                if not self._reuse_workers or status.get('source_current') is not True:
                    raise ValueError('Soft handoff requires a current private monitor')
                publish_handoff(directory, read_state_json(directory / 'request.json'), control)
            except (OSError, ValueError, TypeError, KeyError):
                # 无效/缺失的控制永远无法授权宽限期。
                (directory / 'cancel').touch()

    def cancel(self):
        with self._lock:
            directory = self._directory()
            if directory and self._status(directory)["status"] in {"starting", "running"}:
                (directory / "cancel").touch()
        return self._status(directory)


manager = ScreeningManager()
