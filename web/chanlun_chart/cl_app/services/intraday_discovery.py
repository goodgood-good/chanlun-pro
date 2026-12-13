"""在后台轮巡发现 A 股候选，每个小批次采用独立的最新行情截止。"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
import logging
import os
import re
import sqlite3
import threading
import time

from chanlun.persistence.file_lock import interprocess_file_lock, InterprocessLockTimeout
from chanlun.screening.markets import closed_bar_cutoff
from chanlun.screening.period_tasks import full_market_order
from chanlun.screening.rules import BUY_TYPES
from chanlun.screening.markets import CN
from chanlun.screening import NOTIFICATION_LIFETIME, SCREENING_PERIODS, enabled
from .monitor_exclusions import quote_only_symbols
from .monitor_incremental import audited_members, remember_point_checks
from .screening import ScreeningManager
from .screening_pool_recovery import BUY_RULE_FIELDS, buy_exits, covers_buy_proof, live_buy_verdict, merge_buy_proofs, same_buy_rules
from .stock_list import discovery_stocks


LOG = logging.getLogger(__name__)
ACTIVE = ('starting', 'running')


def session_cutoff(now, periods=SCREENING_PERIODS):
    clock = now.strftime('%H:%M')
    if not ('09:35' <= clock < '11:35' or '13:05' <= clock < '15:05'):
        return None
    frequency = '5m' if '5m' in periods else '30m'
    cutoff = closed_bar_cutoff('a', '', now, frequency)
    closed = datetime.fromtimestamp(cutoff, CN)
    interval = 300 if frequency == '5m' else 1800
    return cutoff if closed.date() == now.date() and 0 <= now.timestamp() - cutoff < interval else None


def notification_bar_cutoff(now, periods, ordinary_points):
    cutoff = session_cutoff(now, periods)
    if cutoff is not None or not ordinary_points or '5m' not in periods:
        return cutoff
    # 收盘之后行情截止固定，仍可在原有时效内检查尚未轮到的股票。
    clock = now.strftime('%H:%M')
    if '11:35' <= clock < '12:00' or '15:05' <= clock < '15:30':
        closed = closed_bar_cutoff('a', '', now, '5m')
        if 0 <= now.timestamp() - closed < NOTIFICATION_LIFETIME:
            return closed
    return None


def discovery_settings(state):
    saved = state['settings']['screening']
    scope = state['settings']['daily_scope']
    if scope == 'latest':
        scope = saved.get('scope')
    buys = [kind for kind in BUY_TYPES if kind in saved.get('point_types', ())]
    if (not state['enabled'] or scope not in ('all_a', 'all_a_watchlist') or not enabled(saved)
            or saved.get('strategy') != 'direct_structural' or not saved.get('frequencies') or not buys):
        return None
    return {**{k: deepcopy(saved[k]) for k in BUY_RULE_FIELDS if k in saved}, 'point_types': buys,
            'scope': 'symbols', 'frequencies': list(saved['frequencies']), 'workers': saved['workers']}


def same_discovery_rules(left, right):
    return same_buy_rules(left, right) and set(left.get('frequencies', ())) == set(right.get('frequencies', ()))


def shareable_screening_run(job, daily, stamp):
    identity = job.get('run_id')
    if (job.get('status') not in ACTIVE or job.get('settings', {}).get('scope') not in {'all_a', 'all_a_watchlist'}
            or not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{32}', identity)):
        return None
    cutoff = job.get('scheduled_cutoff')
    if cutoff is None and any((daily.get(phase) or {}).get('run_id') == identity
                              and daily[phase].get('status') == 'started' for phase in ('morning', 'afternoon')):
        cutoffs = job.get('cutoffs', {})
        cutoff = cutoffs.get('5m') or cutoffs.get('30m')
    if type(cutoff) is int and 0 < cutoff <= stamp - NOTIFICATION_LIFETIME:
        return identity
    return None


def shared_discovery_capacity(run_id):
    from chanlun.screening.compute_capacity import budget_request, task_capacity, update_resource_budget
    pressure = update_resource_budget(budget_request(), monitor=True)
    return task_capacity({'intraday_discovery': True, 'concurrent_screening_run': run_id}, pressure)


class Rotation:
    """尝试顺序和成功证据时钟是故意独立的。"""
    def __init__(self, path):
        self.path = path

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=3)
        db.execute('CREATE TABLE IF NOT EXISTS coverage(code TEXT PRIMARY KEY, attempted INTEGER NOT NULL, '
                   'verified INTEGER NOT NULL DEFAULT 0, revision TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS progress(slot INTEGER PRIMARY KEY, run TEXT NOT NULL, '
                   'consumed INTEGER NOT NULL)')
        db.execute("CREATE TABLE IF NOT EXISTS next_bar_checks(code TEXT PRIMARY KEY, cutoff INTEGER NOT NULL, "
                   "kinds TEXT NOT NULL, revision TEXT)")
        if "revision" not in {r[1] for r in db.execute("PRAGMA table_info(next_bar_checks)")}:
            # 旧提示保留原记录，但不能作为新版本的核验证据。
            try:
                db.execute("ALTER TABLE next_bar_checks ADD COLUMN revision TEXT")
            except sqlite3.OperationalError:
                if "revision" not in {r[1] for r in db.execute("PRAGMA table_info(next_bar_checks)")}:
                    db.close()
                    raise
        return db

    def resume(self, run):
        with closing(self.connect()) as db, db:
            prior = db.execute('SELECT run,consumed FROM progress WHERE slot=1').fetchone()
            if prior and prior[0] == run:
                return prior[1]
            db.execute('INSERT OR REPLACE INTO progress VALUES(1,?,0)', (run,))
            return 0

    @staticmethod
    def attempts(db, symbols, cutoff):
        db.executemany('INSERT INTO coverage(code,attempted) VALUES(?,?) ON CONFLICT(code) DO UPDATE '
                       'SET attempted=max(attempted,excluded.attempted)', ((s['code'],cutoff) for s in symbols))

    @staticmethod
    def verified_periods(result):
        """结果读取会在行情校验之后继续核对点位证据。失败项不能计入同收盘覆盖或优先队列。"""
        failed = {(e.get("code"), e.get("frequency")) for field in ("errors", "evaluation_warnings")
                  for e in result.get(field, ()) if e.get("market", "a") == "a"}
        return [row for row in result.get("verified_periods", ())
                if row.get("market", "a") == "a" and not row.get("evaluation_partial")
                and type(row.get("source_closed_at")) is int and row["source_closed_at"] > 0
                and (row["code"], row.get("frequency")) not in failed and (row["code"], None) not in failed]

    def commit(self, result, previous, revision, cutoff):
        periods = self.verified_periods(result)
        required = set(result.get('settings', {}).get('frequencies', ()))
        coverage = {}
        for row in periods:
            code, period, stamp = row['code'], row.get('frequency'), row.get('source_closed_at')
            if period in required:
                coverage.setdefault(code, {})[period] = stamp
        verified = [(min(times.values()), revision, code) for code, times in coverage.items()
                    if required == times.keys()]
        with closing(self.connect()) as db, db:
            if not db.execute('UPDATE progress SET consumed=? WHERE slot=1 AND run=? AND consumed=?',
                              (result['results_through'], result['run_id'], previous)).rowcount:
                raise ValueError('池外发现批次或读取进度已变化')
            self.attempts(db, result['processed_symbols'], cutoff)
            self.remember_next_bar_checks(db, periods, revision)
            db.executemany('UPDATE coverage SET verified=CASE WHEN revision=? THEN max(verified,?) ELSE ? END, '
                           'revision=? WHERE code=?', ((rev,t,t,rev,code) for t,rev,code in verified))

    @staticmethod
    def remember_next_bar_checks(db, periods, revision):
        rows = []
        for row in periods:
            kinds = row.get('next_bar_buy_checks')
            deadlines = row.get('next_bar_buy_deadlines', {})
            if (row.get('market', 'a') != 'a' or row.get('frequency') != '5m'
                    or type(row.get('source_closed_at')) is not int or row.get('evaluation_partial')
                    or not isinstance(kinds, list) or not all(kind in BUY_TYPES for kind in kinds)
                    or not isinstance(deadlines, dict)):
                continue
            # 空串仍代表已核验且无需优先检查。非空值按点型保存期限，空值表示待确认结构。
            hints = {kind: deadlines.get(kind) for kind in kinds}
            rows.append((row['code'], row['source_closed_at'], json.dumps(hints) if hints else '', revision))
        db.executemany("INSERT INTO next_bar_checks(code,cutoff,kinds,revision) VALUES(?,?,?,?) "
                       "ON CONFLICT(code) DO UPDATE SET cutoff=excluded.cutoff,kinds=excluded.kinds,revision=excluded.revision "
                       "WHERE excluded.cutoff>=next_bar_checks.cutoff", rows)

    def observe_screening(self, periods, *, revision=None):
        with closing(self.connect()) as db, db:
            self.remember_next_bar_checks(db, periods, revision)

    def bar_progress(self, since, cutoff, kinds, revision, *, now):
        """同根已核验标的与待复核线索互斥。跨休市或调度延迟后仍按原期限排队。"""
        checked, waiting = set(), {}
        with closing(self.connect()) as db:
            for code, stamp, saved in db.execute(
                "SELECT code,cutoff,kinds FROM next_bar_checks WHERE cutoff BETWEEN ? AND ? AND revision=? "
                "AND (cutoff=? OR kinds!='')", (since, cutoff, revision, cutoff)
            ):
                if stamp == cutoff:
                    checked.add(code)
                    continue
                try:
                    hints = json.loads(saved)
                except (ValueError, TypeError):
                    continue
                if not isinstance(hints, dict):
                    continue
                active = [value for kind, value in hints.items() if kind in kinds and (
                    value is None or type(value) is int and now < value <= stamp + NOTIFICATION_LIFETIME)]
                if active:
                    waiting[code] = min((limit for limit in active if limit is not None), default=None)
        return checked, waiting

    def verified_close_codes(self, cutoff, *, revision=None):
        """定时任务只从本监听器的实际核验记录读取同收盘标的。"""
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            if revision:
                if 'revision' not in {r[1] for r in db.execute('PRAGMA table_info(next_bar_checks)')}:
                    return []
                return [r[0] for r in db.execute(
                    'SELECT code FROM next_bar_checks WHERE cutoff=? AND revision=? ORDER BY code', (cutoff, revision))]
            return [row[0] for row in db.execute(
                'SELECT code FROM next_bar_checks WHERE cutoff=? ORDER BY code', (cutoff,))]

    def history(self):
        with closing(self.connect()) as db:
            return {code:(attempted, verified, revision) for code,attempted,verified,revision
                    in db.execute('SELECT code,attempted,verified,revision FROM coverage')}


class IntradayDiscovery:
    def __init__(self, owner, manager=None, catalog=None):
        self.owner = owner
        self.catalog = catalog
        self._catalog_key = None
        self._catalog_at = 0
        self._catalog_rows = []
        root = owner.root / 'discovery'
        self.manager = manager or ScreeningManager(root=root, now=owner.now, max_codes=128,
            warm_results=False, reuse_workers=True, intraday_discovery=True)
        self.rotation = Rotation(root / 'coverage.sqlite3')
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        self.status = {'phase':'idle'}
        self._last_cleanup = 0
        self._released = False
        self._failure_cutoff = None
        self._failed_symbols = set()
        self._published = None
        self._published_at = 0

    def _discovery_catalog(self, exclude_st, now, version):
        if self.catalog is not None:
            return self.catalog(exclude_st)
        rows = discovery_stocks(exclude_st)
        if rows:
            return rows
        # 全 A 轮巡与定时全 A 选股共享股票范围，Web 搜索目录可以独立限制。
        from chanlun.exchange.qmt_screening_catalog import MAX_AGE_SECONDS
        from chanlun.screening.runner import bounded_catalog
        key = (now.date(), exclude_st)
        if self._catalog_key == key and 0 <= now.timestamp() - self._catalog_at < MAX_AGE_SECONDS:
            return self._catalog_rows
        settings = {'scope': 'all_a', 'exclude_st': exclude_st}
        with closing(bounded_catalog(settings, self.manager.root)) as results:
            for result in results:
                if self.stop.is_set() or not self.owner._control_is_current(version):
                    return []
                if result is not None:
                    rows = [{'market': 'a', 'code': row['code'], 'name': row['name']}
                            for row in result['stocks'] if not row.get('_screening_name_missing')]
                    if rows:
                        self._catalog_key, self._catalog_at, self._catalog_rows = key, now.timestamp(), rows
                    return rows
        return []

    def start(self):
        self.stop.clear()
        if self.thread and self.thread.is_alive():
            self.wake.set()
            return
        self.thread = threading.Thread(target=self._loop, name='intraday-buy-discovery', daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
        try:
            if self.manager.root.joinpath('latest.json').exists():
                if self.manager.scheduler_status()['status'] in ACTIVE:
                    self.manager.cancel()
                self.manager.release_workers()
        except (OSError, RuntimeError, ValueError) as error:
            LOG.warning('池外任务停止待恢复：%s', type(error).__name__)

    def _loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                with interprocess_file_lock(self.manager.root/'discovery_driver.lock', timeout_seconds=.1):
                    delay = self.step()
                    self._publish_status()
            except InterprocessLockTimeout:
                delay = 3
            except Exception as error:
                if self.status.get('error_type') != type(error).__name__:
                    LOG.exception('池外买点发现暂缓')
                self.status = {**self.status, 'phase':'retry', 'error_type':type(error).__name__}
                delay = 5
            self.wake.wait(delay)

    def _publish_status(self):
        from chanlun.persistence.state_snapshot import write_json
        now = time.monotonic()
        if (self.status != self._published and (self._published is None
                or self._published.get('phase') != self.status.get('phase') or now - self._published_at >= 5)):
            write_json(self.manager.root/'coverage_status.json', {
                **self.status, 'schema':'intraday-discovery-status-v1', 'pid':os.getpid(),
                'updated_at':self.owner.now().timestamp()})
            self._published, self._published_at = dict(self.status), now

    def _release(self, running):
        if running:
            self.manager.cancel()
        elif not self._released and self.manager.root.joinpath('worker_host.json').is_file():
            self.manager.release_workers()
            self._released = True

    def admit(self, result, version, settings):
        """仅允许已验证的成员进行交接。正常的直播流程包括当前状态的验证和交付环节。"""
        if result.get('source_current') is not True or result.get('frozen_native_review'):
            return False
        evidence = {}
        members, _ = audited_members(result, buy_evidence=evidence, discovery=True)
        owner = self.owner
        with owner._lock:
            state = owner._load()
            if (self.stop.is_set() or not owner._control_is_current(version)
                    or not same_discovery_rules(settings, discovery_settings(state))
                    or not same_discovery_rules(settings, result.get('settings'))):
                return False
            if not members:
                return True
            if state.get('holding_source_current') is not True:
                raise RuntimeError('持仓名单暂待核验')
            seed = state.get('seed')
            if not seed:
                from .signal_monitor import monitor_settings
                seed = {'run_id':'watchlist','codes':[], 'symbols':[], 'screening_symbols':[],
                        'cutoffs':{}, 'settings':monitor_settings(state, state['settings']['screening']), 'error_count':0}
                state['seed'] = seed
            revision = result['source_revision']
            excluded = set(state['holding_symbols']) | set(quote_only_symbols())
            regular = {s.get('market','a') + ':' + s['code']:s for s in seed.get('screening_symbols', seed['symbols'])}
            existing = set(seed['codes'])
            added = []
            for key, member in members.items():
                proof = evidence.get(key)
                if (not proof or key in excluded or key in existing
                        or covers_buy_proof(buy_exits(seed, revision).get(key), proof)
                        or live_buy_verdict(state, key, revision, proof) is False):
                    continue
                regular[key] = member
                proofs = seed.setdefault('buy_pool_evidence', {})
                proofs[key] = {**merge_buy_proofs(proofs.get(key), proof), 'discovery_run': result['run_id']}
                seed['symbols'].append(member)
                state.setdefault('notification_symbol_since', {})[key] = int(owner.now().timestamp())
                added.append(key)
            if added:
                seed['screening_symbols'] = list(regular.values())
                seed['codes'] = sorted(existing.union(added))
                state['force_pending_symbols'] = sorted(set(state.get('force_pending_symbols', ())).union(added))
                remember_point_checks(state, result, owner.now().timestamp(), discovery_members=set(added))
                state['next_check_at'] = 0
                owner._save()
                owner._wake.set()
            return True

    def step(self):
        owner = self.owner
        now = owner.now().astimezone(CN)
        stamp = int(now.timestamp())
        with owner._lock:
            state = owner._load()
            settings = discovery_settings(state)
            version = owner._control_version
            daily = dict(state.get('daily', {}))
            preferences = state.get('point_notifications') or {}
            ordinary_points = (set(preferences.get('others', ())) if state.get('dingtalk_enabled')
                               and '5m' in preferences.get('other_frequencies', ()) else set())
            holdings = list(state.get('holding_symbols', ())) if state.get('holding_source_current') is True else None
        cutoff = notification_bar_cutoff(now, settings['frequencies'], ordinary_points) if settings else None
        if cutoff != self._failure_cutoff:
            self._failure_cutoff = cutoff
            self._failed_symbols.clear()
        if cutoff is None and not (self.manager.root / 'latest.json').is_file():
            self.status = {'phase':'closed' if settings else 'disabled'}
            return 15
        job = self.manager.scheduler_status()
        revision = job.get('current_source_revision')
        run = job.get('run_id')
        running = job.get('status') in ACTIVE
        if run and job.get('intraday_discovery') is not True:
            raise ValueError('池外发现目录指向未知任务')
        if run:
            observed = datetime.fromisoformat(job['observed_at']).astimezone(CN)
            batch_cutoff = closed_bar_cutoff('a','',observed,'5m' if '5m' in job['settings']['frequencies'] else '30m')
            consumed = self.rotation.resume(run)
            if (job.get('source_current') is True and settings and holdings is not None
                    and same_discovery_rules(settings, job['settings'])
                    and observed.date()==now.date() and consumed < job.get('completed', 0)):
                result = self.manager.committed_results(consumed, limit=64)
                if (result.get('run_id') != run or result.get('source_current') is not True
                        or result.get('source_revision') != revision or result['results_through'] <= consumed):
                    raise ValueError('池外批次证据尚未完整发布')
                if not self.admit(result, version, settings):
                    return 1
                self.rotation.commit(result, consumed, revision, batch_cutoff)
                consumed = result['results_through']
                if consumed < job['completed']:
                    return .1
            if (job.get('status') == 'failed' and not consumed and batch_cutoff == cutoff
                    and same_discovery_rules(settings, job['settings'])):
                # 批次级故障只在本根 K 线临时让位；轮巡时钟只认已提交的证券结果。
                self._failed_symbols.update(row['code'] for row in job['settings']['symbols'])
        draining = (running and run and cutoff is None and settings and holdings is not None
                    and 0 <= stamp - batch_cutoff < NOTIFICATION_LIFETIME)
        if settings is None or (cutoff is None and not draining) or holdings is None or self.stop.is_set():
            self._release(running)
            self.status = {**self.status,'phase':'disabled' if not settings else 'closed' if not cutoff else 'holdings'}
            return 3 if running else 15
        foreground = owner.screening.scheduler_status()
        concurrent = shareable_screening_run(foreground, daily, stamp)
        if running and job.get('concurrent_screening_run') != concurrent:
            self._release(True)
            self.status = {**self.status, 'phase':'scheduled_scan' if foreground.get('status') in ACTIVE else 'idle'}
            return 1
        if foreground.get('status') in ACTIVE:
            if not concurrent:
                self._release(running)
                self.status = {**self.status, 'phase':'scheduled_scan'}
                return 3
            if not shared_discovery_capacity(concurrent):
                self.status = {**self.status, 'phase':'capacity'}
                return 3
            settings = {**settings, 'workers': 1}
        if running:
            if self.status.get('run_id') != run:
                # 接续已有工作进程时，只恢复这批正式派出的优先标的。
                self.status = {'next_bar_batch': sum(row.get('_next_bar_priority') is True
                                 for row in job['settings'].get('symbols', ()))}
            if (not same_discovery_rules(job['settings'], settings) or job.get('runtime_current') is False
                    or job.get('source_revision') and job.get('source_current') is False):
                self.manager.cancel()
            waiting = job.get('effective_workers') == 0 and job.get('resource_mode') == 'waiting'
            self.status = {**self.status, 'phase':'capacity' if waiting else 'scanning', 'run_id':run, 'cutoff':batch_cutoff,
                           'batch_total':job.get('total',0), 'batch_completed':job.get('completed',0)}
            return 1
        if not revision or job.get('runtime_current') is False:
            self.status = {'phase':'revision'}
            return 5
        if not concurrent:
            try:
                capacity = shared_discovery_capacity(None)
            except OSError:
                capacity = None
            if capacity == 0:
                waiting = {}
                if ordinary_points and '5m' in settings['frequencies']:
                    with owner._lock:
                        seed = owner._load().get('seed') or {}
                        omitted = set(seed.get('codes', ())) | set(holdings) | set(quote_only_symbols())
                    try:
                        since = closed_bar_cutoff('a', '', now.replace(hour=0, minute=0, second=0, microsecond=0), '5m')
                        _, waiting = self.rotation.bar_progress(
                            since, cutoff, ordinary_points.intersection(settings['point_types']), revision, now=stamp)
                    except (OSError, ValueError):
                        pass
                    waiting = {code: limit for code, limit in waiting.items() if 'a:' + code not in omitted}
                self.status = {**self.status, 'phase':'capacity', 'next_bar_batch':0, 'next_bar_waiting':len(waiting),
                               'next_bar_price_deadline': min((t for t in waiting.values() if t is not None), default=None)}
                return 3
        from .screening_retention import prune_runs
        if run and time.monotonic() - self._last_cleanup >= 3600:
            prune_runs(self.manager.root, (), keep_count=3, keep_days=1, stop=self.stop)
            self._last_cleanup = time.monotonic()
        with owner._lock:
            current = owner._load()
            excluded = set((current.get('seed') or {}).get('codes', ())) | set(current.get('holding_symbols', ()))
        excluded.update(quote_only_symbols())
        catalog = self._discovery_catalog(settings['exclude_st'], now, version)
        if not catalog:
            self.status = {'phase':'catalog'}
            return 5
        outside = [row for row in catalog if 'a:' + row['code'] not in excluded]
        history = self.rotation.history()
        attempts = {code:data[0] for code,data in history.items()}
        verified = {code:data[1] for code,data in history.items() if data[2] == revision}
        candidates = [row for row in outside if attempts.get(row['code'],0) < cutoff
                      and row['code'] not in self._failed_symbols]
        eligible = full_market_order(candidates, {**settings,'scope':'all_a'}, cutoff, last_served=attempts)
        limit = min(128, settings['workers'] * 8)
        batch = eligible[:limit]
        watch = set()
        deadlines = {}
        checked_bar = None
        priority_codes = set()
        deadline = stamp + 300
        if '5m' in settings['frequencies']:
            previous_close = cutoff
            if ordinary_points and eligible:
                try:
                    previous_close = closed_bar_cutoff('a', '', now.replace(hour=0, minute=0, second=0, microsecond=0), '5m')
                except (OSError, ValueError):
                    pass
            # 本根产生的提示只能提高下一根的优先级，不挤占本根尚未轮到的标的。
            checked_bar, deadlines = self.rotation.bar_progress(
                previous_close, cutoff, ordinary_points.intersection(settings['point_types']), revision, now=stamp)
            watch = deadlines.keys() & {row['code'] for row in eligible}
            bar = datetime.fromtimestamp(cutoff, CN)
            if watch and (bar.hour, bar.minute) not in ((11, 30), (15, 0)):
                deadline = cutoff + 300
                if deadline - owner.now().timestamp() < 5:
                    return 1
            # 原提醒窗口即将结束的点先检查。同期限继续按轮巡顺序，普通队列仍保留至少一半名额。
            priority = sorted((row for row in eligible if row['code'] in watch),
                              key=lambda row: deadlines[row['code']] or float('inf'))[:limit // 2]
            priority_codes = {row['code'] for row in priority}
            batch = (priority + [row for row in eligible if row['code'] not in priority_codes])[:limit]
        day = int(now.replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
        summary = {'phase':'waiting_bar', 'outside':len(outside), 'as_of':stamp,
                   'next_bar_candidates':len(watch),
                   'next_bar_batch':len(priority_codes), 'next_bar_waiting':0, 'checked_today':sum(verified.get(r['code'],0)>=day for r in outside),
                   'checked_recent':sum(0<=stamp-verified.get(r['code'],0)<NOTIFICATION_LIFETIME for r in outside)}
        if checked_bar is not None:
            summary.update(bar_cutoff=cutoff, checked_bar=sum(row['code'] in checked_bar for row in outside))
        if not batch:
            self.status = summary
            return 3
        foreground = owner.screening.scheduler_status()
        active_id = foreground.get('run_id') if foreground.get('status') in ACTIVE else None
        if active_id != concurrent:
            return 1
        with owner._control_lock:
            with owner._lock:
                state = owner._load()
                if (self.stop.is_set() or not owner._control_is_current(version) or not state['enabled']
                        or state.get('holding_source_current') is not True):
                    return 3
                holdings = list(state['holding_symbols'])
                excluded = set(holdings) | set((state.get('seed') or {}).get('codes', ())) | set(quote_only_symbols())
                batch = [r for r in batch if 'a:' + r['code'] not in excluded]
            if not batch or notification_bar_cutoff(owner.now().astimezone(CN), settings["frequencies"], ordinary_points) != cutoff:
                return 1
            if deadline <= owner.now().timestamp():
                return 1
            periods = {}
            if priority_codes and '30m' in settings['frequencies'] and getattr(self.manager, '_reuse_workers', False):
                closed_30m = closed_bar_cutoff('a', '', now, '30m')
                periods = {'a:' + row['code']: (['5m'] if row['code'] in priority_codes
                           and verified.get(row['code']) == closed_30m else settings['frequencies']) for row in batch}
                if all(len(value) == len(settings['frequencies']) for value in periods.values()):
                    periods = {}
            selected_priority = {row['code'] for row in batch} & priority_codes
            unassigned = watch.difference(row['code'] for row in batch)
            summary['next_bar_unassigned'] = len(unassigned)
            summary['next_bar_price_deadline'] = min(
                (deadlines[code] for code in unassigned if deadlines[code] is not None), default=None)
            started = self.manager.start({**settings,'symbols':batch}, external_notifications=False,
                                         **({'next_bar_priority_codes': selected_priority}
                                            if selected_priority and getattr(self.manager, '_reuse_workers', False) else {}),
                                         holding_snapshot=holdings, deadline_at=deadline,
                                         **({'due_periods': periods} if periods else {}),
                                         **({'concurrent_screening_run': concurrent} if concurrent else {}))
        self._released = False
        self.status = {**summary, 'phase':'scanning','run_id':started['run_id'],'cutoff':cutoff,
                       'batch_total':len(batch),'batch_completed':0,'next_bar_batch':len(selected_priority)}
        return 1
