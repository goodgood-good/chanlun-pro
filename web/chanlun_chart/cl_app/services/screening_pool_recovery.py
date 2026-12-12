"""替换核验失败时，保留上一轮选股成员，等待核验有明确结果。"""

from copy import deepcopy
from chanlun import screening as timeframe_policy
from chanlun.screening import SCREENING_PERIODS
from chanlun.screening.interval_evidence import PENDING
from .monitor_exclusions import quote_only_symbols


BUY_POOL_POLICY = 'confirmed_period_buy_pool_v2'
BUY_RULE_FIELDS = ('strategy', 'alert_mode', 'timeframe_policy', 'structural_levels', 'recent_sessions',
                   'max_anchor_sessions', 'max_anchor_gain_pct', 'include_weak_second', 'exclude_st')


def same_buy_rules(left, right):
    if not left or not right or any(left.get(k) != right.get(k) for k in BUY_RULE_FIELDS):
        return False
    kinds = {'1buy', '2buy', '3buy'}
    return kinds.intersection(left.get('point_types', ())) == kinds.intersection(right.get('point_types', ()))


def symbol_key(row):
    return f"{row.get('market', 'a')}:{row['code']}"


def confirmed_pool_buy(row, *, historical=False):
    point = row.get('point') or row
    if (row.get('frequency') not in SCREENING_PERIODS or point.get('point_type') not in ('1buy', '2buy', '3buy')
            or point.get('status', row.get('point_status')) != 'confirmed'
            or point.get('formal_point_issued') is False or row.get('historical_only')):
        return False
    status = row.get('selection_status', row.get('stage', point.get('status')))
    if status == 'confirmed' and not row.get('reasons'):
        return True
    # 已验证的旧5m买入，仅缺少前一个1m要求，是重新检查符号的原因。其旧点从未作为新点发送。
    return historical and row.get('frequency') == '5m' and status == 'approaching' and row.get('reasons') == [PENDING]


def screens_pool_period(settings):
    return bool(set(settings.get('frequencies', ())).intersection(SCREENING_PERIODS))


def _period_proofs(proof):
    if not proof:
        return {}
    if "periods" in proof:
        return proof["periods"]
    # 拆分前的自动池只记录 5m 的证据。
    return {proof.get("frequency", "5m"): proof}


def pool_proof(row, frequency=None):
    frequency = frequency or row.get("frequency", "5m")
    cutoff = row.get("source_closed_at", row.get("cutoff"))
    value = {"cutoff": cutoff if type(cutoff) is int else 0}
    fingerprint = row.get("input_fingerprint") or (row.get("evidence") or {}).get("input_fingerprint")
    if fingerprint:
        value["input_fingerprint"] = fingerprint
    return {"periods": {frequency: value}, "cutoff": value["cutoff"]}


def merge_buy_proofs(left, right):
    periods = dict(_period_proofs(left))
    for frequency, fact in _period_proofs(right).items():
        if fact.get("cutoff", 0) >= periods.get(frequency, {}).get("cutoff", 0):
            periods[frequency] = fact
    return {"periods": periods, "cutoff": max((p.get("cutoff", 0) for p in periods.values()), default=0)}


def _covers(observed, required):
    if not observed or type(observed.get('cutoff')) is not int:
        return False
    floor = (required or {}).get('cutoff', 0)
    if observed['cutoff'] != floor:
        return observed['cutoff'] > floor
    left, right = observed.get('input_fingerprint'), (required or {}).get('input_fingerprint')
    return not left or not right or left == right


def covers_buy_proof(observed, required, *, frequency=None):
    before, after = _period_proofs(required), _period_proofs(observed)
    if frequency is not None:
        return frequency in before and _covers(after.get(frequency), before[frequency])
    return bool(after) and all(_covers(after.get(period), fact) for period, fact in before.items())


def _period_verdict(state, symbol, period, revision, proof=None):
    check = state.get('selection_checks', {}).get(f'{symbol}:{period}', {})
    ids = check.get('identities')
    if (not revision or check.get('revision') != revision or check.get('error') is not False
            or not _covers(check, proof) or not isinstance(ids, list)):
        return None
    unknown = bool(check.get('pending_identities') or check.get('unverified_identities'))
    for identity in ids:
        if identity in check.get('inactive_identities', ()):
            continue
        signal = state.get('signals', {}).get(identity)
        if (not signal or symbol_key(signal) != symbol or signal.get('frequency') != period
                or signal.get('source_closed_at') != check['cutoff']):
            unknown = True
        elif confirmed_pool_buy(signal):
            return True
    return None if unknown else False


def _current_facts(state, symbol, revision):
    facts = {}
    for period in SCREENING_PERIODS:
        check = state.get('selection_checks', {}).get(f'{symbol}:{period}', {})
        if check.get('revision') == revision and check.get('error') is False and type(check.get('cutoff')) is int:
            facts = merge_buy_proofs(facts, pool_proof(check, period))
    return facts


def live_buy_verdict(state, symbol, revision, proof=None):
    """任一周期有有效买点即可保留；只有各自核验均为阴性才退出。"""
    floors = _period_proofs(proof)
    configured = (state.get("seed") or {}).get("settings", {}).get("frequencies", SCREENING_PERIODS)
    periods = set(configured).intersection(SCREENING_PERIODS)
    verdicts = [_period_verdict(state, symbol, p, revision, floors.get(p)) for p in periods]
    if True in verdicts:
        return True
    return False if verdicts and all(v is False for v in verdicts) else None


def buy_exits(seed, revision):
    return seed.get('buy_exits', {}) if seed.get('buy_exit_revision') == revision else {}


def buy_handoff(state, result, pool, pending, rows, periods):
    """按周期合并已确认买点，使用同周期的新证据复核退池。"""
    previous = state.get('seed') or {}
    revision = result.get('current_source_revision') or result.get('source_revision')
    exits = buy_exits(previous, revision)
    proofs = {}
    for row in (*rows, *periods):
        if row.get('frequency') in SCREENING_PERIODS and type(row.get('source_closed_at')) is int:
            key = symbol_key(row)
            proofs[key] = merge_buy_proofs(proofs.get(key), pool_proof(row))
    prior_members = {symbol_key(row): row for row in previous.get('screening_symbols', ())}
    prior_members.update(previous.get('incremental_screening_symbols', {}))
    checked = {}
    for row in result.get('verified_periods', ()):
        if row.get('frequency') in SCREENING_PERIODS:
            key = symbol_key(row)
            checked[key] = merge_buy_proofs(checked.get(key), pool_proof(row))
    for key, prior_member in prior_members.items():
        prior = previous.get('buy_pool_evidence', {}).get(key, {})
        if not prior or not same_buy_rules(previous.get('settings'), result.get('settings')):
            continue
        for period, fact in _period_proofs(prior).items():
            if period not in SCREENING_PERIODS:
                continue
            batch = _period_proofs(checked.get(key)).get(period)
            current = state.get('selection_checks', {}).get(f'{key}:{period}', {})
            verdict = _period_verdict(state, key, period, revision, fact)
            if ((not _covers(batch, fact) and verdict is not False)
                    or (verdict is True and current.get('cutoff', 0) > (batch or {}).get('cutoff', 0))):
                pool.setdefault(key, prior_member)
                proofs[key] = merge_buy_proofs(proofs.get(key), {"periods": {period: fact}})
    retained_exits = {}
    for key in tuple(pool):
        proof = proofs.get(key, previous.get('buy_pool_evidence', {}).get(key, {}))
        verdict = live_buy_verdict(state, key, revision, proof)
        retired = exits.get(key)
        if covers_buy_proof(retired, proof) or verdict is False:
            if verdict is False:
                retired = merge_buy_proofs(retired, _current_facts(state, key, revision))
            retained_exits[key] = retired
            del pool[key]
            pending.pop(key, None)
            proofs.pop(key, None)
            continue
        if result.get('frozen_native_review') and verdict is not True:
            pending[key] = pool[key]
        proofs[key] = proof
    return {'buy_pool_policy': BUY_POOL_POLICY, 'buy_pool_evidence': proofs,
            'buy_exit_revision': revision, 'buy_exits': retained_exits}


def reconcile_buy_pool(state, revision, checked=()):
    """仅会到期自动会员资格。独立会员资格则持续有效。"""
    seed = state.get('seed') or {}
    if (not revision or state.get('holding_source_current') is not True
            or not timeframe_policy.enabled(seed.get('settings', {}))):
        return False
    initial = seed.get('buy_pool_policy') != BUY_POOL_POLICY
    if 'screening_symbols' not in seed:
        held = set(state.get('holding_symbols', ()))
        seed['screening_symbols'] = [r for r in seed.get('symbols', ())
                                     if r.get('origin') != 'watchlist' and symbol_key(r) not in held]
    base = seed['screening_symbols']
    incoming = seed.get('incremental_screening_symbols', {})
    sources = {symbol_key(row): row for row in base}
    sources.update(incoming)
    proofs = seed.setdefault('buy_pool_evidence', {})
    if seed.get('buy_exit_revision') != revision:
        seed.update(buy_exit_revision=revision, buy_exits={})
    targets = sources.keys() if initial else sources.keys() & (set(checked) | set(seed.get('screening_rechecks', {})))
    dropped = set()
    for key in targets:
        checks = [state.get('selection_checks', {}).get(f'{key}:{p}', {}) for p in SCREENING_PERIODS]
        proof = proofs.get(key, {})
        verdict = live_buy_verdict(state, key, revision, proof)
        if verdict is False:
            dropped.add(key)
            seed.setdefault('buy_exits', {})[key] = _current_facts(state, key, revision)
        elif verdict is None and ((initial and key not in proofs) or any(
                check.get('revision') == revision and check.get('error') is True for check in checks)):
            # 在不确定性的情况下，仍保留之前的候选者，而不将其视为已验证的结果。
            seed.setdefault('screening_rechecks', {})[key] = sources[key]
        elif verdict is True:
            for period in SCREENING_PERIODS:
                if _period_verdict(state, key, period, revision, _period_proofs(proof).get(period)) is True:
                    check = state['selection_checks'][f'{key}:{period}']
                    proofs[key] = merge_buy_proofs(proofs.get(key), pool_proof(check, period))
    seed['buy_pool_policy'] = BUY_POOL_POLICY
    if not dropped:
        return initial
    independent = independent_members(state)
    seed['screening_symbols'] = [row for row in base if symbol_key(row) not in dropped]
    for key in dropped:
        incoming.pop(key, None)
        proofs.pop(key, None)
        seed.get('screening_rechecks', {}).pop(key, None)
        _clear_obsolete_checks(state, key, set(SCREENING_PERIODS))
    removed = dropped - independent.keys()
    seed['symbols'] = [row for row in seed.get('symbols', ()) if symbol_key(row) not in removed]
    seed['codes'] = sorted(symbol_key(row) for row in seed['symbols'])
    for field in ('signals', 'unverified_signals'):
        state[field] = {k: row for k, row in state.get(field, {}).items() if symbol_key(row) not in removed}
    return True


def _recheck_periods(state, symbol):
    # 这里只复核筛选请求的周期，独立持仓绑定不会扩展请求。
    if symbol in quote_only_symbols():
        return set()
    return set(SCREENING_PERIODS).intersection(state['seed']['settings']['frequencies'])


def _clear_obsolete_checks(state, symbol, frequencies):
    for period in set(state['seed']['settings']['frequencies']) - frequencies:
        key = f"{symbol}:{period}"
        if state.get("selection_checks", {}).get(key, {}).get("reason") == "SCREENING_RECHECK_PENDING":
            state["selection_checks"].pop(key)


def independent_members(state):
    """保持保存的看盘/持仓成员身份，直到这些来源可以被读取。"""
    seed = state.get("seed") or {}
    screened = {symbol_key(row) for row in seed.get("screening_symbols", [])}
    screened.update(seed.get("incremental_screening_symbols", {}))
    held = set(state.get("holding_symbols", []))
    return {
        symbol_key(row): deepcopy(row)
        for row in seed.get("symbols", [])
        if row.get("origin") == "watchlist"
        or symbol_key(row) in held
        or symbol_key(row) not in screened
    }


def pending_members(seed, result, selected_keys):
    previous = {
        symbol_key(row): row for row in (seed or {}).get("screening_symbols", [])
    }
    frequencies = set(result.get("settings", {}).get("frequencies", []))
    failed = {
        symbol_key(error)
        for error in result.get("errors", [])
        if error.get("code")
        and error.get("signal_type") != "consolidation_divergence"
        and error.get("frequency") in frequencies | {None}
    }
    return {
        key: deepcopy(previous[key])
        for key in sorted(failed & previous.keys() - selected_keys)
    }


def suspend_pending(state, pending, previous_checks, stamp):
    for identity, item in list(state["signals"].items()):
        if symbol_key(item) in pending:
            state["unverified_signals"][identity] = state["signals"].pop(identity)
    for symbol in pending:
        required = _recheck_periods(state, symbol)
        for frequency in state['seed']['settings']['frequencies']:
            key = f"{symbol}:{frequency}"
            if frequency not in required and key not in previous_checks:
                continue
            old = previous_checks.get(key, {})
            # 请保留最后一个有效的“截止时间”，用于回归检查以及通知信息的去重处理；该截止时间已不再具有时效性。
            state["selection_checks"][key] = {
                **deepcopy(old),
                "symbol": symbol,
                "error": True,
                "failed_at": stamp,
                "reason": "SCREENING_RECHECK_PENDING",
            }


def resolve_pending(state, revision):
    if not revision:
        return False
    seed = state.get("seed") or {}
    pending = seed.get("screening_rechecks", {})
    resolved, negative = set(), set()
    # A 保存成功的检查在重启或持有范围变化后仍会解除成员资格，即使该提交属于另一个市场。
    for symbol in pending:
        frequencies = _recheck_periods(state, symbol)
        checks = [
            state["selection_checks"].get(f"{symbol}:{frequency}", {})
            for frequency in frequencies
        ]
        usable = [
            check
            for check in checks
            if check.get("revision") == revision
            and check.get("error") is False
            and type(check.get("cutoff")) is int
            and isinstance(check.get("identities"), list)
        ]
        if timeframe_policy.enabled(seed.get('settings', {})):
            if state.get('holding_source_current') is not True:
                continue
            verdict = live_buy_verdict(state, symbol, revision, seed.get('buy_pool_evidence', {}).get(symbol))
            if verdict is None:
                continue
            resolved.add(symbol)
            if verdict is False:
                negative.add(symbol)
        elif any(check["identities"] for check in usable):
            resolved.add(symbol)
        elif checks and len(usable) == len(checks):
            resolved.add(symbol)
            negative.add(symbol)
        if symbol in resolved:
            _clear_obsolete_checks(state, symbol, frequencies)
    if resolved:
        seed["screening_rechecks"] = {
            key: row for key, row in pending.items() if key not in resolved
        }
        seed["screening_symbols"] = [
            row for row in seed["screening_symbols"] if symbol_key(row) not in negative
        ]
    return bool(resolved)
