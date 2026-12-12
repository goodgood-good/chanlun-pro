"""Tornado 原生 SSE 端点 /tv/stream：服务端定时重算缠论并推给订阅的前端。

为何不用 Flask: Tornado WSGIContainer 会缓冲完整响应, 无法做 SSE 流式长连接,
故 SSE 必须是 Tornado 原生 handler, 注册在 app.py 的 tornado_app 路由表。
鉴权复用 Flask-Login(见 sse_auth)。同一 cache_key 多个 client 共享一个刷新循环。
"""
import asyncio
import hashlib
import json
import re
import threading

import msgspec
import tornado.web
from tornado.ioloop import IOLoop, PeriodicCallback
from flask_login.utils import decode_cookie
from werkzeug.http import parse_cookie

from chanlun import config
from chanlun.cl_utils import query_cl_chart_config
from chanlun.tools.log_util import LogUtil
from cl_app.services.sse_auth import is_request_authenticated
from cl_app.services.sse_hub import SseHub
from cl_app.services.sse_refresh import decide_push, recompute_chart_data

_hub = SseHub()
_SEND_TIMEOUT_SECONDS = 5.0
_RECOMPUTE_TIMEOUT_SECONDS = max(
    0.1, float(getattr(config, "SSE_RECOMPUTE_TIMEOUT_SECONDS", 20.0))
)
_RECOMPUTE_MAX_PENDING = max(
    1, int(getattr(config, "SSE_MAX_PENDING_RECOMPUTES", 8))
)
_CONNECTION_LEASE_SECONDS = max(
    30.0, float(getattr(config, "SSE_CONNECTION_LEASE_SECONDS", 300.0))
)
_STREAM_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_runtime_lock = threading.Lock()
_runtime_inflight = set()
_runtime_timed_out = set()
_runtime_closed = False
# 这些注册表仅从 Tornado 的 IOLoop 中被访问。它们允许图表显式地停用旧的长轮询隧道，在打开替换隧道之前。
# 这涉及FRP/代理场景，可保持后端TCP侧持续运行，即使浏览器已丢弃iframe或EventSource。
_active_connections_by_id = {}
_active_connections_by_channel = {}


def get_hub() -> SseHub:
    return _hub


def _normalize_stream_identifier(value):
    candidate = str(value or "").strip()
    if not candidate or not _STREAM_IDENTIFIER_RE.fullmatch(candidate):
        return None
    return candidate


def _supersede_active_channel(client_id, channel_id, replacement=None):
    if not client_id or not channel_id:
        return False
    previous = _active_connections_by_channel.get((client_id, channel_id))
    if previous is None or previous is replacement:
        return False
    previous._supersede()
    return True


def _register_active_connection(handler):
    connection_id = handler._connection_id
    client_id = handler._client_id
    channel_id = handler._channel_id
    if connection_id:
        previous = _active_connections_by_id.get((client_id, connection_id))
        if previous is not None and previous is not handler:
            previous._supersede()
        _active_connections_by_id[client_id, connection_id] = handler
    if client_id and channel_id:
        _active_connections_by_channel[(client_id, channel_id)] = handler


def _unregister_active_connection(handler):
    connection_key = (getattr(handler, "_client_id", None), getattr(handler, "_connection_id", None))
    if _active_connections_by_id.get(connection_key) is handler:
        _active_connections_by_id.pop(connection_key, None)
    channel_key = (
        getattr(handler, "_client_id", None),
        getattr(handler, "_channel_id", None),
    )
    if all(channel_key) and _active_connections_by_channel.get(channel_key) is handler:
        _active_connections_by_channel.pop(channel_key, None)


def _recompute_finished(job):
    with _runtime_lock:
        _runtime_inflight.discard(job)
        _runtime_timed_out.discard(job)


def _cancel_queued(job):
    # 线程池原生 Future 只能取消尚未执行的任务。默认执行器的异步包装无法证明线程已退出。
    if not asyncio.isfuture(job):
        job.cancel()


def _encode_snapshot(chart_data):
    """只编码一次，所有订阅者复用 UTF-8 字节。"""
    payload = {"s": "ok", "update": True, "full_snapshot": True, **chart_data}
    try:
        return msgspec.json.encode(payload)
    except TypeError:
        # 兼容标准 JSON 支持、快速编码器未支持的数值子类。
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _prepare_current_snapshot(key):
    from cl_app.services.chart_cache import _cache_entry_recently_validated, _get_chart_cache_entry_ram_only

    entry = _get_chart_cache_entry_ram_only(key)
    if (not entry or not entry["is_full_snapshot"] or not _cache_entry_recently_validated(entry)
            or entry["data"].get("_initial_structure_build_id")):
        return None
    return entry, _encode_snapshot(entry["data"])


def _prepare_update(previous, *args):
    data = recompute_chart_data(*args)
    if data is None:
        return None
    changed, signature = decide_push(previous, data)
    if not changed:
        return None
    return signature, _encode_snapshot(data)


async def _run_stream_work(pool, ctx, operation, *args):
    """重算及编码共用请求上限。超时或订阅取消都不提前归还正在计算的名额。"""
    previous = ctx.get("future")
    if previous is not None and not previous.done():
        return None

    try:
        with _runtime_lock:
            if _runtime_closed or len(_runtime_inflight) >= _RECOMPUTE_MAX_PENDING:
                return None
            job = (pool.submit(operation, *args) if pool is not None
                   else asyncio.get_running_loop().run_in_executor(None, operation, *args))
            _runtime_inflight.add(job)
    except Exception as exc:
        LogUtil.warning(f"[sse] recompute submit failed: {exc}")
        return None

    job.add_done_callback(_recompute_finished)
    ctx["future"] = job
    future = asyncio.wrap_future(job)

    def observed(done):
        if ctx.get("future") is job:
            ctx.pop("future")
        if not done.cancelled():
            done.exception()  # 超时后到达的异常也要消费。

    future.add_done_callback(observed)
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout=_RECOMPUTE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        _cancel_queued(job)
        with _runtime_lock:
            if job in _runtime_inflight:
                _runtime_timed_out.add(job)
        LogUtil.warning(f"[sse] recompute timed out after {_RECOMPUTE_TIMEOUT_SECONDS:g}s")
        return None
    except asyncio.CancelledError:
        _cancel_queued(job)
        raise
    except Exception as exc:
        LogUtil.warning(f"[sse] recompute failed: {exc}")
        return None


def sse_runtime_status():
    with _runtime_lock:
        return {
            "inflight": len(_runtime_inflight),
            "timed_out": len(_runtime_timed_out),
            "closed": _runtime_closed,
        }


def start_sse_runtime():
    global _runtime_closed
    with _runtime_lock:
        if not _runtime_closed:
            return
        if _runtime_inflight:
            raise RuntimeError("cannot restart SSE runtime with active recomputes")
        _runtime_timed_out.clear()
        _runtime_closed = False


def shutdown_sse_runtime():
    """停止循环，拒绝提交，并尽力取消排队的重新计算。"""
    global _runtime_closed
    with _runtime_lock:
        _runtime_closed = True
        futures = list(_runtime_inflight)
    for future in futures:
        _cancel_queued(future)
    subscriptions = list(getattr(_hub, "_subs", {}).values())
    for sub in subscriptions:
        loop = sub.get("loop")
        if loop is not None:
            try:
                loop.stop()
            except Exception:
                pass
        for client in list(sub.get("clients", ())):
            closed = getattr(client, "_closed", None)
            if closed is not None and not closed.is_set():
                closed.set()
    getattr(_hub, "_subs", {}).clear()
    _active_connections_by_id.clear()
    _active_connections_by_channel.clear()
    return not any(not future.done() for future in futures)


def _refresh_interval_ms(market: str) -> int:
    # 默认值与 config 实际值(均 8000)对齐:getattr 默认仅在 config 缺该属性时生效,
    # 原 5000/3000 是与现实不符的死值,易误导读者以为"美股5s/其他3s"(审查 L2)。
    if market == "us":
        return int(getattr(config, "SSE_REFRESH_MS_US", 8000))
    return int(getattr(config, "SSE_REFRESH_MS", 8000))


def _client_identity(flask_app, cookie_header, remote_ip) -> str:
    cookies = parse_cookie(cookie_header or "")
    session_name = flask_app.config.get("SESSION_COOKIE_NAME", "session") or "session"
    session_value = cookies.get(session_name)
    serializer = flask_app.session_interface.get_signing_serializer(flask_app)
    if session_value and serializer is not None:
        try:
            session_data = serializer.loads(
                session_value,
                max_age=flask_app.permanent_session_lifetime.total_seconds(),
            )
        except Exception:
            session_data = None
        if isinstance(session_data, dict) and session_data.get("_user_id"):
            source = (
                f"session:{session_data['_user_id']}:"
                f"{session_data.get('_id', '')}"
            )
            return hashlib.sha256(source.encode("utf-8")).hexdigest()

    remember_name = (
        flask_app.config.get("REMEMBER_COOKIE_NAME", "remember_token")
        or "remember_token"
    )
    remember_value = cookies.get(remember_name)
    try:
        remember_user = (
            decode_cookie(remember_value, key=flask_app.secret_key)
            if remember_value
            else None
        )
    except Exception:
        remember_user = None
    if remember_user:
        source = f"remember:{remember_user}:{remote_ip or 'unknown'}"
    else:
        source = f"ip:{remote_ip or 'unknown'}"
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


class SseStreamHandler(tornado.web.RequestHandler):
    def initialize(self, flask_app, pool=None):
        self._flask_app = flask_app
        self._pool = pool
        self._cache_key = None
        self._closed = None
        self._client_id = None
        self._channel_id = None
        self._connection_id = None

    async def get(self):
        # 局部 import 避免与 tv blueprint / chart_cache 形成顶层 import 链。
        from cl_app.blueprints.tv import _parse_tv_symbol, resolution_maps
        from cl_app.services.chart_cache import _build_cache_key

        symbol = self.get_argument("symbol", "")
        resolution = self.get_argument("resolution", "")

        cookie_header = self.request.headers.get("Cookie")
        if not is_request_authenticated(self._flask_app, cookie_header):
            self.set_status(401)
            self.finish()
            return

        market, code = _parse_tv_symbol(symbol)
        frequency = resolution_maps.get(resolution)
        if market is None or code is None or frequency is None:
            self.set_status(400)
            self.finish()
            return

        cl_config = query_cl_chart_config(market, code)
        if not isinstance(cl_config, dict):
            cl_config = {}
        self._cache_key = _build_cache_key(market, code, frequency, cl_config)

        self.set_header("Content-Type", "text/event-stream")
        self.set_header("Cache-Control", "no-cache")
        self.set_header("X-Accel-Buffering", "no")
        self.set_header("Connection", "keep-alive")

        self._closed = asyncio.Event()
        start_loop = self._make_start_loop(market, code, frequency, cl_config)
        # 新订阅加入既有刷新循环时，行情可能暂时没有变化。
        joining_existing = _hub.loop_for(self._cache_key) is not None
        client_id = _client_identity(
            self._flask_app, cookie_header, self.request.remote_ip
        )
        self._client_id = client_id
        self._channel_id = _normalize_stream_identifier(
            self.get_argument("channel_id", "")
        )
        self._connection_id = _normalize_stream_identifier(
            self.get_argument("connection_id", "")
        )
        # A ChartManager 保持一个稳定的频道ID，当符号/分辨率变化时。首先停用该频道，以便 FRP 持有的幽灵频道不会消耗每个账户的限制，
        # 或导致替换图表仅通过轮询进行。
        _supersede_active_channel(client_id, self._channel_id, replacement=self)
        if not _hub.subscribe(
            self._cache_key, self, start_loop, client_id=client_id
        ):
            self.set_status(503)
            self.finish()
            return
        _register_active_connection(self)

        # 初始心跳、补帧和租约等待都可能被取消，统一在退出时退订。
        try:
            await self._send(None)
            if joining_existing and not self._closed.is_set():
                await self._send_current_snapshot()
            await asyncio.wait_for(self._closed.wait(), timeout=_CONNECTION_LEASE_SECONDS)
        except asyncio.TimeoutError:
            pass
        finally:
            self._unsub()

    def _make_start_loop(self, market, code, frequency, cl_config):
        """返回 start_loop(cache_key)：创建该 key 的 PeriodicCallback 刷新循环。"""
        # 捕获共享线程池(进程级,任意 handler 取值相同)到局部变量,使下面的闭包不引用 self →
        # 触发循环创建的"首个 handler"断开后可正常 GC,不被循环长期钉住(审查 L4)。
        pool = self._pool

        def start_loop(cache_key):
            ctx = {"last_sig": None, "running": False}
            interval = _refresh_interval_ms(market)

            async def _tick():
                if _hub.loop_for(cache_key) is not pc:
                    return
                # running 门:启动"立即首帧"(add_callback)与首次周期回调是两条独立调度链,
                # 可同时进入 _tick，造成同一键双重重算，以及 last_sig 先检查后执行竞态。
                # 本拍未结束则跳过(下个周期再来);try/finally 确保异常也复位,不会永久卡住。
                if ctx.get("running"):
                    return
                ctx["running"] = True
                try:
                    # 拉取、重算和大快照编码均在工作线程中执行。
                    update = await _run_stream_work(
                        pool, ctx, _prepare_update, ctx["last_sig"], market, code, frequency, cl_config, cache_key,
                    )
                    if _hub.loop_for(cache_key) is not pc:
                        return
                    data = None
                    if update is not None:
                        ctx["last_sig"], data = update
                    clients = _hub.clients_of(cache_key)
                    if clients:
                        await asyncio.gather(*(client._send(data) for client in clients))
                finally:
                    ctx["running"] = False

            pc = PeriodicCallback(_tick, interval)
            pc.start()
            IOLoop.current().add_callback(_tick)  # 首次立即推一帧
            return pc

        return start_loop

    async def _send(self, data):
        """写入数据帧或保活心跳，写失败即注销。"""
        try:
            self.write(b"event: chanlun\ndata: " + data + b"\n\n" if data is not None else b": ping\n\n")
            await asyncio.wait_for(self.flush(), timeout=_SEND_TIMEOUT_SECONDS)
        except Exception:
            self._unsub()

    async def _send_current_snapshot(self):
        """仅向新连接补发当前有效的完整内存快照，避免排队编码期间回退到旧数据。"""
        from cl_app.services.chart_cache import _cache_entry_recently_validated, _is_current_chart_entry

        key = self._cache_key
        prepared = await _run_stream_work(self._pool, {}, _prepare_current_snapshot, key)
        if prepared is None or self._cache_key != key or self._closed.is_set():
            return
        entry, payload = prepared
        if _is_current_chart_entry(key, entry) and _cache_entry_recently_validated(entry):
            await self._send(payload)

    def on_connection_close(self):
        self._unsub()

    def _supersede(self):
        """关闭这个流，因为同一个逻辑图表已经打开了另一个新的流。"""
        self._unsub()

    def _unsub(self):
        cache_key = self._cache_key
        self._cache_key = None
        if cache_key is not None:
            _hub.unsubscribe(cache_key, self)
        _unregister_active_connection(self)
        if self._closed is not None and not self._closed.is_set():
            self._closed.set()


class SseStreamCloseHandler(tornado.web.RequestHandler):
    """最佳努力显式关闭，用于页面隐藏/事件源替代。"""

    def initialize(self, flask_app):
        self._flask_app = flask_app

    def post(self):
        cookie_header = self.request.headers.get("Cookie")
        if not is_request_authenticated(self._flask_app, cookie_header):
            self.set_status(401)
            self.finish()
            return
        connection_id = _normalize_stream_identifier(
            self.get_argument("connection_id", "")
        )
        if connection_id:
            client_id = _client_identity(
                self._flask_app, cookie_header, self.request.remote_ip
            )
            handler = _active_connections_by_id.get((client_id, connection_id))
            if handler is not None:
                handler._supersede()
        # 连接已经关闭时同样返回成功。
        self.set_status(204)
        self.finish()


def build_routes(flask_app, pool=None):
    """flag 开则返回 /tv/stream 路由(供 app.py 注册), 关则返回空列表。"""
    if not getattr(config, "ENABLE_SSE_PUSH", False):
        return []
    return [
        (
            r"/tv/stream/close",
            SseStreamCloseHandler,
            {"flask_app": flask_app},
        ),
        (r"/tv/stream", SseStreamHandler, {"flask_app": flask_app, "pool": pool}),
    ]
