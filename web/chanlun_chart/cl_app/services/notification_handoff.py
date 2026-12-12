"""独立保留待发事件，监听页面的历史条数上限不影响待发队列。"""

from copy import deepcopy
import re

from .dingtalk_notifications import eligible_signal_events


def pending_events(state, now, new=()):
    if not state.get("dingtalk_enabled"):
        return {}
    since = state.get("notification_since", float("inf"))
    # 旧状态文件在迁移时会迁移其剩余的近期历史记录一次。新状态使用自己的日志，因此一个 500-行页面不能驱逐未排队的事件。
    existing = state.get("pending_notifications")
    existing = state.get("events", []) if existing is None else existing.values()
    previous = eligible_signal_events(existing, since=since, stamp=now)
    incoming = eligible_signal_events(new, since=since, stamp=now)
    # 冻结此通知身份的第一个事件；特别是，重复观察不能静默替换示警警告。
    return {**incoming, **previous}


def retain(state, now, new=()):
    pending = pending_events(state, now, new)
    changed = pending != state.get("pending_notifications")
    state["pending_notifications"] = deepcopy(pending)
    return changed


def evidence_references(events):
    from .notification_evidence import evidence_sources
    references = set()
    for event in events:
        for source in evidence_sources(event):
            run = source.get("evidence_run_id")
            if isinstance(run, str) and re.fullmatch(r"[a-f0-9]{32}", run):
                references.add(run)
    return references
