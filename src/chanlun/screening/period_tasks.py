"""各原始周期独立发布结果，其他周期无需等待同一标的的 1 分钟任务。"""
from collections import Counter, defaultdict
import hashlib
import re


from chanlun.screening import SCREENING_PERIODS


def window_coverage(directory, frequency):
    """读取各标的上次完成的 5 分钟选股窗口，仅用于排定本次任务顺序。"""
    from chanlun.persistence.state_snapshot import read_state_json
    try:
        saved = read_state_json(directory / f'full_scan_{frequency}_coverage.json')
        if isinstance(saved, dict) and saved.get('schema') == f'full-scan-{frequency}-coverage-v1':
            return {key: stamp for key, stamp in saved['served'].items()
                    if re.fullmatch(r'(?:SH|SZ|BJ)\.[0-9]{6}', key) and type(stamp) is int and stamp > 0}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        pass
    return {}


def save_window_coverage(directory, frequency, cutoff, served):
    from chanlun.persistence.file_lock import interprocess_file_lock
    from chanlun.persistence.state_snapshot import write_json
    if not served:
        return
    try:
        with interprocess_file_lock(directory / f'full_scan_{frequency}_coverage.lock', timeout_seconds=1):
            history = window_coverage(directory, frequency)
            for code in served:
                history[code] = max(history.get(code, 0), cutoff)
            write_json(directory / f'full_scan_{frequency}_coverage.json',
                       {'schema': f'full-scan-{frequency}-coverage-v1', 'served': history}, durable=True)
            served.clear()
    except OSError:
        pass  # 不可用的旋转历史不能导致已验证的筛选运行失败。


def full_market_order(stocks, settings, cutoff, *, last_served=None, verified_at_close=()):
    """根据截止时刻和上次服务时间排列 A 股任务，优先处理较久未覆盖的标的。"""
    from chanlun.screening import enabled
    if (settings.get('scope') not in {'all_a', 'all_a_watchlist'} or not enabled(settings)
            or type(cutoff) is not int):
        return stocks
    last_served = last_served or {}
    priority, exchanges = [], defaultdict(list)
    for stock in stocks:
        if stock.get('holding') or stock.get('origin') == 'watchlist' or stock.get('market', 'a') != 'a':
            priority.append(stock)
        else:
            if stock['code'] in verified_at_close:
                stock = {**stock, '_screened_close_5m': cutoff}
            exchanges[stock['code'].split('.')[0]].append(stock)
    priority.sort(key=lambda stock: stock.get('holding') is not True)
    ranked = []
    for group in exchanges.values():
        ordered = sorted(group, key=lambda stock: (
            last_served.get(stock['code'], 0), hashlib.sha256(f"{cutoff}:{stock['code']}".encode()).digest()))
        # 每个交易所获得首次机会，随后按规模比例分配份额。
        ranked.extend((i / len(group), stock['code'], stock) for i, stock in enumerate(ordered))
    return priority + [stock for _, _, stock in sorted(ranked, key=lambda row: ('_screened_close_5m' in row[2], row[0], row[1]))]


def period_tasks(stocks, frequencies):
    from chanlun.screening import selection_periods
    selected = selection_periods(frequencies)
    return [{**stock, "_monitor_periods": [period]} for stock in stocks for period in selected]


class PeriodProgress:
    def __init__(self, stocks, frequencies):
        self.required = {(s.get('market','a'),s['code']):set(frequencies) for s in stocks}
        self.completed = defaultdict(set)
        self.selected_symbols = set()
        self.finished = 0
        self.period_totals = Counter(period for periods in self.required.values() for period in periods)
        self.period_completed = Counter()

    def snapshot(self):
        return {period: {'completed': self.period_completed[period], 'total': total}
                for period, total in sorted(self.period_totals.items(), key=lambda item: SCREENING_PERIODS.index(item[0]))}

    def accept(self, result):
        symbol = result.get('market','a'), result['code']
        periods = result.get('requested_frequencies') or [row['frequency'] for row in result['rows']]
        if symbol not in self.required or len(periods) != 1 or not set(periods) <= self.required[symbol]:
            raise ValueError('period result does not match the screening request')
        if self.completed[symbol] & set(periods):
            raise ValueError('screening period result was committed twice')
        self.completed[symbol].update(periods)
        self.period_completed.update(periods)
        if any(row.get('selected') for row in result['rows']):
            self.selected_symbols.add(symbol)
        if self.completed[symbol] == self.required[symbol]:
            self.finished += 1
        return self.finished
