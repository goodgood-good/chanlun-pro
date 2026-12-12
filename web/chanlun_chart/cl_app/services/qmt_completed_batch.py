"""按会话核对实验性独占原生下载的确认回执。

截止时间涵盖 RPC、回调回执及进度交付。
Python 不能中断一个阻塞的原生 RPC（包括停止）；拥有者准备进程提供外层取消边界。过期的调用必须绝不能被接受，即使其最终回执最终到达。
"""

import threading
import time


def download(
    client, codes, period, start, end, *, encode, decode, progress=None, timeout=30
):
    expected = set(codes)
    seen = set()
    changed = threading.Event()
    guard = threading.Lock()
    deadline = time.monotonic() + timeout
    state = {"active": True, "error": None, "complete": False, "progress": None}

    def callback(data):
        with guard:
            if not state["active"]:
                return True
            try:
                done, total = data.get("finished"), data.get("total")
                if (
                    type(done) is not int
                    or type(total) is not int
                    or total != len(codes)
                    or not 0 <= done <= total
                ):
                    raise ValueError("QMT batch acknowledgement count mismatch")
                code = data.get("stockcode") or data.get("message")
                if code in expected:
                    seen.add(code)
                elif code:
                    raise ValueError("QMT batch acknowledgement symbol mismatch")
                if data.get("result") is not None and done == total:
                    records = decode(data["result"])
                    if not isinstance(records, dict) or set(records) != expected:
                        raise ValueError("QMT batch result scope mismatch")
                    seen.update(records)
                previous = state["progress"]
                if previous is None or done > previous[0]:
                    state["progress"] = (done, total)
                    changed.set()
                if done == total:
                    if seen != expected:
                        raise ValueError(
                            "QMT batch completion omitted requested symbols"
                        )
                    state["complete"] = True
                    changed.set()
            except Exception as exc:
                state["error"] = exc
                changed.set()
            return state["complete"] or state["error"] is not None

    try:
        client.supply_history_data2(
            codes, period, start, end, encode({"incrementally": False}), callback
        )
        delivered = None
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("QMT completed batch acknowledgement deadline")
            with guard:
                error, complete, latest = (
                    state["error"], state["complete"], state["progress"]
                )
                changed.clear()
            if error is not None:
                raise error
            # Pipe.send 和其他调用代码必须 never 在 SDK 的回调线程上运行或在持有回调状态锁时运行。
            if progress is not None and latest is not None and latest != delivered:
                progress(*latest)
                delivered = latest
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("QMT completed batch acknowledgement deadline")
            if complete:
                return True
            changed.wait(remaining)
    except BaseException:
        with guard:
            state["active"] = False
        try:
            client.stop_supply_history_data2()
        except Exception:
            pass
        raise
    finally:
        with guard:
            state["active"] = False
