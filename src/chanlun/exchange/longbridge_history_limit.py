"""各进程共用公平的历史行情队列，每 30 秒最多调用 60 次。

Contract: https://open.longbridge.cn/zh-CN/docs/quote/pull/history-candlestick 重用已验证的FIFO/优先级准入引擎，采用独立的提供者状态。
没有任何凭证或“目标”被持久保存；每次实际的重试操作都需要获得新的许可。
"""

from pathlib import Path

from .quote_capacity import QuoteConnectionCancelled, worker_quote_cancelled
from .usmart_rate_limit import (
    USmartRateLimiter,
    USmartRateLimitTimeout,
    USmartRateLimitCancelled,
    USmartRateLimitStateError,
    _bucket,
)

MIN_INTERVAL = 0.51
HISTORY_PAGE_WORKERS = 4


class LongbridgeHistoryBusy(TimeoutError):
    retryable = False
    code = "longbridge_history_rate_limit_timeout"

    def __init__(self, retry_after=1):
        self.retry_after = max(1, retry_after)
        super().__init__("长桥历史请求正在统一排队，请稍后重试")

    def __reduce__(self):
        return type(self), (self.retry_after,), self.__dict__


def _default_root():
    from chanlun import config

    return config.get_data_path() / "quote_budget" / "longbridge" / "history"


def _history_bucket(host, channel, endpoint):
    identity, _ = _bucket(host, channel, endpoint)
    return identity, MIN_INTERVAL


class LongbridgeHistoryLimiter:
    def __init__(self, root=None, **clocks):
        self.engine = USmartRateLimiter(
            Path(root) if root is not None else _default_root(),
            bucket=_history_bucket,
            **clocks,
        )

    def wait(
        self, *, priority="interactive", timeout=30.0, cancelled=worker_quote_cancelled
    ):
        try:
            return self.engine.wait(
                host="https://openapi.longbridge.cn",
                channel="history",
                endpoint="historycandlesticks",
                timeout=timeout,
                priority="background" if priority == "prewarm" else "interactive",
                cancelled=cancelled,
            )
        except USmartRateLimitCancelled as exc:
            raise QuoteConnectionCancelled(
                "Longbridge history queue cancelled"
            ) from exc
        except USmartRateLimitTimeout as exc:
            raise LongbridgeHistoryBusy(exc.retry_after) from exc
        except USmartRateLimitStateError as exc:
            raise LongbridgeHistoryBusy(30) from exc


def wait_history_request(*, priority="interactive", timeout=30.0):
    if timeout <= 0:
        raise LongbridgeHistoryBusy()
    return LongbridgeHistoryLimiter().wait(priority=priority, timeout=timeout)
