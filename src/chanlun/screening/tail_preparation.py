"""在计算前修复行情尾端，管理可复用的行情准备进程及其按请求返回的回执。"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from chanlun.screening.closing_bar import SCHEMA, _contract, preparation_needed, prepared_content_key
from chanlun.screening.markets import CN, validate_frame


def _prepared_path(cache_root, code, frequency):
    from chanlun.screening.markets import storage_symbol
    return Path(cache_root)/'prepared_inputs'/f'{storage_symbol(code)}_{frequency}.json'


def saved_preparation(cache_root, code, frequency, cutoff):
    try:
        wrapper=json.loads(_prepared_path(cache_root,code,frequency).read_text(encoding='utf-8'))
        raw=wrapper['payload'].encode('utf-8')
        proof=json.loads(raw)
        if (hashlib.sha256(raw).hexdigest()==wrapper['sha256'] and proof['schema']==SCHEMA
                and proof['contract']==_contract() and proof['code']==code and proof['frequency']==frequency
                and proof['cutoff']==cutoff and cutoff<=proof['checked_at']<=time.time()
                and isinstance(proof['input_key'],str) and len(proof['input_key'])==64):
            return proof
    except (OSError,ValueError,TypeError,KeyError):
        pass
    return None


def save_preparation(cache_root, proof):
    from chanlun.persistence.state_snapshot import write_json
    raw=json.dumps(proof,sort_keys=True,separators=(',',':'))
    write_json(_prepared_path(cache_root,proof['code'],proof['frequency']),
               {'payload':raw,'sha256':hashlib.sha256(raw.encode()).hexdigest()},durable=True)


def _thirty_minute_hint(five, code, context):
    """用已核验的 5m 底稿生成短窗摘要，最终仍与原生 30m 完整行情逐值比对。"""
    import numpy as np
    import pandas as pd

    cutoff = context["cutoff"]
    close = datetime.fromtimestamp(cutoff, CN)
    contract = five.attrs.get("source_time_contract") or {}
    if (five.attrs.get("price_basis_provider") != "qmt" or not five.attrs.get("price_basis_revision")
            or not five.attrs.get("structure_price_quantum")
            or contract.get("provider") != "qmt" or contract.get("source_frequency") != "5m"
            or contract.get("time_label") != "end" or five.date.iloc[-1].date() != close.date()):
        return None
    midnight = int(close.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    expected = [t for t in context.get("expected_closes", ())[-8:] if midnight <= t <= cutoff]
    if not expected or expected[-1] != cutoff:
        return None
    bars = five.loc[five.date <= close]
    if len(bars) != 6 * len(expected) or bars.volume.le(0).any():
        return None
    times = bars.date.astype(pd.DatetimeTZDtype(unit="ns", tz=CN)).astype("int64").to_numpy()
    source_times = np.asarray(expected, dtype=np.int64)[:, None] + np.arange(-5, 1) * 300
    if not np.array_equal(times.reshape(-1, 6), source_times * 1_000_000_000):
        return None

    result = bars.iloc[5::6].copy().reset_index(drop=True)
    result["open"] = bars.open.to_numpy()[::6]
    result["high"] = bars.high.to_numpy().reshape(-1, 6).max(axis=1)
    result["low"] = bars.low.to_numpy().reshape(-1, 6).min(axis=1)
    result["volume"] = bars.volume.to_numpy().reshape(-1, 6).sum(axis=1)
    if any(reason != "INSUFFICIENT_HISTORY" for reason in validate_frame(result, context)):
        return None
    return prepared_content_key(result, code, "30m", cutoff)


def _prepare_worker(connection, batches):
    from chanlun.screening.runner import _exchange

    exchange = _exchange()
    try:
        for batch_index, batch in enumerate(batches):
            codes, period, cutoff, targets = batch
            closed = datetime.fromtimestamp(cutoff, CN)

            def heartbeat(done, total, *, batch_id=batch_index):
                connection.send({"progress": [batch_id, done, total]})

            try:
                receipts=getattr(connection,'receipts',None)
                day=closed.date().isoformat()
                needed=[code for code in codes if receipts is None or receipts.get((code,period,day),0)<cutoff]
                if needed:
                    ready = exchange.download_completed_window(
                        needed,period,closed.strftime("%Y%m%d000000"),
                        closed.strftime("%Y%m%d%H%M%S"),progress=heartbeat)
                    if ready is not True:
                        raise ValueError("unacknowledged native window")
                    if receipts is not None:
                        for code in needed:
                            receipts[code,period,day]=cutoff
                proofs = {}
                for offset, code in enumerate(codes):
                    five = None
                    for frequency, context in targets[code].items():
                        try:
                            if frequency == "30m" and five is not None:
                                try:
                                    hint = _thirty_minute_hint(five, code, context)
                                except (KeyError, TypeError, ValueError, ArithmeticError):
                                    hint = None
                                if hint is not None:
                                    proofs[code][frequency] = hint
                                    continue
                            observed = datetime.fromtimestamp(context["cutoff"], CN)
                            tail = exchange.klines(
                                code,
                                frequency,
                                start_date=observed.strftime("%Y%m%d"),
                                end_date=observed.strftime("%Y-%m-%d %H:%M:%S"),
                                args={
                                    "exact_end": True,
                                    "skip_download": True,
                                    "local_only": True,
                                },
                            )
                            if (
                                tail is not None
                                and not tail.empty
                                and set(tail.code) == {code}
                                and not [
                                    e
                                    for e in validate_frame(tail, context)
                                    if e != "INSUFFICIENT_HISTORY"
                                ]
                            ):
                                if frequency == "5m":
                                    five = tail
                                proofs.setdefault(code, {})[frequency] = (
                                    prepared_content_key(
                                        tail, code, frequency, context["cutoff"]
                                    )
                                )
                        except Exception:
                            pass
                    if receipts is not None and set(proofs.get(code,{}))!=set(targets[code]):
                        receipts.pop((code,period,day),None)
                    heartbeat(len(codes) + offset + 1, 2 * len(codes))
                connection.send(
                    {
                        "ready": list(proofs),
                        "failed": [code for code in codes if code not in proofs],
                        "base": period,
                        "through": cutoff,
                        "checked_at": time.time(),
                        "proofs": proofs,
                    }
                )
            except Exception as exc:
                connection.send(
                    {"failed": codes, "base": period, "error": type(exc).__name__}
                )
        connection.send({"done": True})
    finally:
        connection.close()


def prepare_inputs(
    stocks,
    settings,
    contexts,
    cache_root,
    run_dir,
    *,
    timeout=60,
    worker_target=_prepare_worker,
    on_ready=None,
    first_batch_size=100,
    stop_requested=None,
    worker=None,
):
    """按批次准备缺少的收盘回执，让就绪标的及时进入计算。工作进程仍核验实际行情。"""
    from chanlun.screening.runner import _stop_worker, ScreeningCancelled
    if type(first_batch_size) is not int or not 1 <= first_batch_size <= 100:
        raise ValueError('preparation cohort must contain 1–100 symbols')
    def check_cancelled():
        if (stop_requested is not None and stop_requested()) or Path(run_dir, 'cancel').exists():
            raise ScreeningCancelled()

    requested = defaultdict(dict)
    target_contexts = {}
    for stock in stocks:
        check_cancelled()
        if stock.get("market", "a") != "a" or stock.get('_screening_name_missing'):
            continue
        for period in stock.get("_monitor_periods", settings["frequencies"]):
            cutoff = contexts.get(period, {}).get("cutoff")
            if period in {"5m", "30m"} and type(cutoff) is int:
                requested[stock["code"]][period] = cutoff
    acknowledged = {}
    grouped = defaultdict(list)
    for code, periods in requested.items():
        check_cancelled()
        for period, cutoff in periods.items():
            proof=saved_preparation(cache_root,code,period,cutoff)
            if proof:
                acknowledged.setdefault(code,{})[period]=proof
        needed = {
            period: cutoff
            for period, cutoff in periods.items()
            if period not in acknowledged.get(code,{}) and preparation_needed(cache_root, code, period, cutoff)
        }
        if needed:
            through = max(needed.values())
            grouped[through].append(code)
            day = datetime.fromtimestamp(through, CN).date()
            # 单日原生刷新只能确认当日的截止，已有回执由消费端复验。
            target_contexts[code] = {period: contexts[period] for period, cutoff in needed.items()
                                     if datetime.fromtimestamp(cutoff, CN).date() == day}
    def chunks(codes):
        # 限制每批标的数，准备完成后及时补充计算队列。
        # 一个小型初始群体后跟 100-符号群体仍会留下空闲槽位，等待整个下一群体的本源基础。
        for offset in range(0, len(codes), first_batch_size):
            yield codes[offset:offset + first_batch_size]

    # QMT 用同一组 5 分钟原始行情准备两个周期，各自核验其收盘截止。
    batches = [(chunk, "5m", cutoff, {code: target_contexts[code] for code in chunk})
               for cutoff, codes in sorted(grouped.items()) for chunk in chunks(codes)]
    total = sum(len(batch[0]) for batch in batches)
    required_groups = {(code, "5m") for code in requested}
    pending_groups = {(code, base) for codes,base,_,_ in batches for code in codes}
    unreleased = list(stocks)

    def release_ready():
        nonlocal unreleased
        remaining, ready = [], []
        for stock in unreleased:
            groups = {(stock['code'], '5m')
                      for period in requested.get(stock['code'], {})
                      if stock.get('market', 'a') == 'a'}
            if groups & pending_groups:
                remaining.append(stock)
                continue
            if stock.get('market', 'a') == 'a' and stock['code'] in acknowledged:
                stock['_completed_inputs'] = dict(acknowledged[stock['code']])
            ready.append(stock)
        unreleased = remaining
        if ready and on_ready is not None:
            on_ready(ready)
            return True
        return False

    for stock in stocks:
        if stock.get('market','a')=='a' and stock['code'] in acknowledged:
            stock['_completed_inputs']=dict(acknowledged[stock['code']])
    progress = {
        "state": "completed" if not batches else "running",
        "completed": 0,
        "total": total,
        "failed": 0,
        "reused": len(required_groups)-total,
    }
    yield dict(progress)
    release_ready()
    if not batches:
        return
    ctx = multiprocessing.get_context("spawn")
    if worker is None:
        parent, child = ctx.Pipe(duplex=False)
        process = ctx.Process(target=worker_target, args=(child, batches))
    else:
        parent=worker.start(batches)
        process=worker.process
        child=None
    job = None
    slot = {"process": process, "connection": parent, "stock": "tail-preparation"}
    try:
        if worker is None:
            process.start()
            child.close()
        else:
            progress['worker_pid']=process.pid
        if worker is None and os.name == "nt":
            from chanlun.screening.worker_lifetime import WindowsWorkerJob

            job = WindowsWorkerJob()
            job.assign(process)
        last_progress = time.monotonic()
        progress_position = (-1, -1)
        finished = False
        while not finished:
            check_cancelled()
            if time.monotonic() - last_progress >= timeout:
                progress["state"] = "fallback"
                break
            if parent.poll(0.25):
                try:
                    item = parent.recv()
                except EOFError:
                    progress["state"] = "fallback"
                    break
                if item.get("progress"):
                    index, done, total = item["progress"]
                    if (
                        type(index) is int
                        and type(done) is int
                        and (index, done) > progress_position
                    ):
                        progress_position = (index, done)
                        last_progress = time.monotonic()
                    continue
                last_progress = time.monotonic()
                if item.get("done"):
                    finished = True
                    progress["state"] = "completed"
                for code in item.get("ready", []):
                    for period, cutoff in requested.get(code, {}).items():
                        base = "5m"
                        if base != item["base"] or cutoff > item["through"]:
                            continue
                        if (
                            datetime.fromtimestamp(cutoff, CN).date()
                            != datetime.fromtimestamp(item["through"], CN).date()
                        ):
                            continue
                        key = item.get("proofs", {}).get(code, {}).get(period)
                        if not isinstance(key, str):
                            continue
                        acknowledged.setdefault(code, {})[period] = {
                            "schema": SCHEMA,
                            "contract": _contract(),
                            "code": code,
                            "frequency": period,
                            "cutoff": cutoff,
                            "checked_at": item["checked_at"],
                            "input_key": key,
                        }
                        # 在宣布进度之前，请先完成每一批数据的提交。如果后续协调器退出，则不应重新下载已经验证过的源窗口数据。消费者在接受此确认之前，
                        # 仍需对实际的数据进行哈希处理。
                        try:
                            save_preparation(cache_root,acknowledged[code][period])
                        except OSError:
                            pass  # 内存中的证明在此运行中仍可用。
                progress["completed"] += len(item.get("ready", [])) + len(
                    item.get("failed", [])
                )
                progress["failed"] += len(item.get("failed", []))
                for code in (*item.get('ready', []), *item.get('failed', [])):
                    pending_groups.discard((code, item.get('base')))
                yield dict(progress)
                if release_ready():
                    # 完整的计算队列会故意阻塞这个读取器。
                    # 那背驰并非是停滞的提供者请求。
                    last_progress = time.monotonic()
            elif not process.is_alive():
                progress["state"] = "fallback"
                break
            else:
                yield dict(progress)
        for stock in stocks:
            if stock.get("market", "a") == "a" and stock["code"] in acknowledged:
                stock["_completed_inputs"] = acknowledged[stock["code"]]
        # 不完整准备使用现有每只标的验证。
        # 此回退机制不会将未确认的数据升级为已验证。
        pending_groups.clear()
        release_ready()
        yield dict(progress)
    finally:
        if worker is not None:
            worker.finish(successful=bool(locals().get('finished')))
        else:
            if job is not None:
                job.close()
            if process.pid is not None:
                _stop_worker(slot)
            else:
                parent.close()
                child.close()


class _Reply:
    def __init__(self, connection, identity, receipts):
        self.connection, self.identity, self.receipts = connection, identity, receipts

    def send(self, value):
        self.connection.send((self.identity, value))

    def close(self):
        pass


def serve_preparation(connection):

    receipts = {}
    try:
        while (message := connection.recv()) is not None:
            identity, batches = message
            days = {key[2] for key in receipts}
            from chanlun.screening.markets import CN

            wanted = {
                datetime.fromtimestamp(batch[2], CN).date().isoformat()
                for batch in batches
            }
            if not days <= wanted:
                receipts.clear()
            _prepare_worker(_Reply(connection, identity, receipts), batches)
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


class PreparationWorker:
    def __init__(self, *, target=serve_preparation):
        self.target = target
        self.process = None
        self.connection = None
        self.job = None
        self.identity = None
        self.closed = False
        self.started_processes = 0
        self._retiring_pid = self._retiring_birth = None

    def start(self, batches):
        if self.closed or self.identity is not None:
            raise RuntimeError("Preparation worker is unavailable")
        if self.process is not None and not self.process.is_alive():
            self._retire()
        if self.process is None:
            ctx = multiprocessing.get_context("spawn")
            parent, child = ctx.Pipe()
            self.process = ctx.Process(target=self.target, args=(child,))
            self.connection = parent
            try:
                self.process.start()
                child.close()
                if os.name == "nt":
                    from chanlun.screening.worker_lifetime import WindowsWorkerJob

                    self.job = WindowsWorkerJob()
                    self.job.assign(self.process)
            except BaseException:
                child.close()
                self._retire()
                raise
            self.started_processes += 1
        self.identity = uuid4().hex
        try:
            self.connection.send((self.identity, batches))
        except BaseException:
            self._retire()
            raise
        return self

    def poll(self, timeout=0):
        return self.connection.poll(timeout)

    def recv(self):
        identity, value = self.connection.recv()
        if identity != self.identity:
            self._retire()
            raise ValueError("Preparation reply belongs to another request")
        return value

    def finish(self, *, successful):
        if successful:
            self.identity = None
        else:
            self._retire()

    def _retire(self):
        from chanlun.screening.runner import _stop_worker
        from chanlun.screening.worker_lifetime import process_identity

        # 在 Process.close() 之前捕获身份，以避免其 pid 属性失效。
        # 失败的拆卸操作保留了用于重试连接的确切process/job句柄。
        if self.process is not None and self._retiring_pid is None:
            self._retiring_pid = self.process.pid
            if self._retiring_pid is not None:
                self._retiring_birth = process_identity(self._retiring_pid).get('birth')
        try:
            if self.job is not None:
                self.job.close()
            if self.process is not None:
                try:
                    pid = self.process.pid
                except ValueError:
                    current = process_identity(self._retiring_pid)
                    if not (current.get('alive') is False or self._retiring_birth
                            and current.get('birth') and current['birth'] != self._retiring_birth):
                        raise RuntimeError('Preparation owner exit remains unconfirmed')
                else:
                    if pid is not None:
                        _stop_worker({'process': self.process, 'connection': self.connection,
                                      'stock': self.identity})
                    else:
                        self.process.close()
            if self.connection is not None:
                self.connection.close()
        except BaseException:
            self.closed = True
            raise
        self.process = self.connection = self.job = self.identity = None
        self._retiring_pid = self._retiring_birth = None

    def close(self):
        self.closed = True
        self._retire()
