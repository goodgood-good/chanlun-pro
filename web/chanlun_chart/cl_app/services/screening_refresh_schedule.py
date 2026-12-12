"""显式部署时，将已完成的行情截止保留在正常调度计划内。"""
from pathlib import Path
import re

from chanlun.persistence.file_lock import interprocess_file_lock
from chanlun.persistence.state_snapshot import read_state_json


RECEIPT = 'next_scheduled_refresh.json'


def _transition(state, revision):
    previous = state.get('source_revision')
    cutoffs = state.get('cutoffs')
    cutoff = cutoffs.get('5m') if isinstance(cutoffs, dict) else None
    completed, total = state.get('completed'), state.get('total')
    if (state.get('status') != 'completed' or type(cutoff) is not int or cutoff <= 0
            or type(completed) is not int or type(total) is not int or not 0 < completed == total
            or not re.fullmatch(r'[a-f0-9]{32}', str(state.get('run_id')))
            or any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value)
                   for value in (previous, revision))
            or previous == revision):
        return None
    return {'schema': 'screening-next-scheduled-refresh-v1', 'run_id': state['run_id'],
            'cutoff': cutoff, 'source_revision': previous, 'next_revision': revision}


def deferred_for(directory, state, revision):
    expected = _transition(state, revision)
    if expected is None or directory.name != expected['run_id']:
        return False
    try:
        return read_state_json(directory / RECEIPT) == expected
    except (OSError, ValueError):
        return False


def keep_completed_schedule(root, revision):
    from chanlun.persistence.state_snapshot import write_json
    root = Path(root).resolve()
    with interprocess_file_lock(root / 'worker_dispatch.lock', timeout_seconds=10):
        try:
            identity = read_state_json(root / 'latest.json')['run_id']
        except FileNotFoundError:
            return None
        if not re.fullmatch(r'[a-f0-9]{32}', str(identity)):
            raise ValueError('无效的选股批次编号')
        directory = root / identity
        if directory.resolve().parent != root or directory.is_symlink():
            raise ValueError('选股目录身份不匹配')
        state = read_state_json(directory / 'status.json')
        if state.get('run_id') != identity:
            raise ValueError('选股状态与目录不匹配')
        if state.get('status') in {'starting', 'running'}:
            raise RuntimeError('选股批次仍在运行，请在其完成后切换')
        receipt = _transition(state, revision)
        if receipt is not None:
            write_json(directory / RECEIPT, receipt, durable=True)
        return receipt


if __name__ == '__main__':
    from chanlun import config
    from chanlun.screening.calculation_revision import source_revision
    saved = keep_completed_schedule(config.get_data_path() / 'screening', source_revision())
    print('Next scheduled screening preserved for ' + saved['run_id'] if saved else 'No completed cutoff to defer')
