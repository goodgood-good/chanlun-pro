"""全市场扫描进行时，由它覆盖已闭市且提醒窗口已过的普通积压任务。"""
import math
from chanlun.screening import POLICY
from .notification_freshness import NOTIFICATION_LIFETIME

PROTECTED = frozenset({'holding','watchlist','independent_member','automatic_membership_unproven',
                      'active_risk_plan','protection_metadata_unverified','pending_notification'})


def defer_to_screening(state, manual, symbol, cutoff, now, revision, scope, *, urgent=False, targets=None):
    settings=manual.get('settings') or {}
    key=f"{symbol.get('market','a')}:{symbol['code']}"
    targets = {'5m': cutoff} if targets is None else targets
    if (not revision or manual.get('status') not in {'starting','running'} or manual.get('source_current') is not True
            or manual.get('source_revision')!=revision
            or settings.get('scope') not in {'all_a','all_a_watchlist'}
            or settings.get('timeframe_policy')!=POLICY
            or settings.get('alert_mode')!='native_center_signals'
            or not targets
            or any(type(target) is not int or period not in settings['frequencies']
                   or (manual.get('cutoffs') or {}).get(period) != target for period, target in targets.items())
            or symbol.get('market','a')!='a' or key not in scope.get('automatic',set())
            or scope.get('protected',{}).get(key) in PROTECTED
            or state.get('force') or urgent
            or type(cutoff) not in (int,float) or not math.isfinite(cutoff) or cutoff<0
            or not now-cutoff>NOTIFICATION_LIFETIME):
        return False
    if key in state.get('force_pending_symbols', []):
        return False
    return True
