import datetime
import hashlib
import hmac
import os
import threading
import pathlib
import secrets
import subprocess
from urllib.parse import urlencode, unquote, urlsplit
from flask import (
    Flask,
    g,
    redirect,
    render_template,
    request,
    session,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_wtf.csrf import CSRFError, generate_csrf
from chanlun import config, fun
from chanlun.security import (
    get_flask_secret_key,
    get_login_accounts,
    get_web_host,
    is_https_enabled,
    normalize_login_username,
    validate_web_security_config,
    verify_login_password,
)

__all__ = ["create_app"]


_SHARED_RUNTIME_OWNER_LOCK = threading.RLock()
_SHARED_RUNTIME_OWNER: object | None = None
def _configured_login_accounts():
    """解析配置的命名Web账号。"""

    return get_login_accounts()


def _login_destination(value):
    """保留本地图表的深层次链接，而不需要接受外部重定向。"""
    try:
        parsed = urlsplit(value or "")
        path = unquote(parsed.path)
        if (parsed.scheme or parsed.netloc or not path.startswith("/") or path.startswith("//")
                or "\\" in path or any(ord(char) < 32 for char in value)):
            return "/"
        return value
    except (ValueError, TypeError):
        return "/"


def create_app(test_config=None):
    # 应用工厂默认不得产生副作用；单进程桌面入口会显式启用，测试和通用 WSGI 导入不会启用。
    app = Flask(__name__, instance_relative_config=True)
    # 冻结图表缓存标识，在长时间运行过程中从不同时间编辑的源树导入计算模块之前。
    from chanlun.tools.cache_identity import source_fingerprint
    from .services.chart_producer_identity import chart_producer_revision
    source_fingerprint()
    chart_producer_revision()
    https_enabled = is_https_enabled()
    secure_cookie_setting = (
        os.environ.get("CHANLUN_SESSION_COOKIE_SECURE", "").strip().lower()
    )
    secure_cookie_enabled = https_enabled or secure_cookie_setting in {
        "1",
        "true",
        "yes",
        "on",
    }
    app.config.from_mapping(
        WEB_HOST=get_web_host(),
        VALIDATE_WEB_SECURITY=True,
        RUNTIME_SERVICES_REQUIRED=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure_cookie_enabled,
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
        REMEMBER_COOKIE_SECURE=secure_cookie_enabled,
        PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=12),
        # 可信浏览器在应用或浏览器重启后保持登录；使用期间有效期滚动延长，但修改密码
        # 或显式退出仍会撤销现有登录身份。
        REMEMBER_COOKIE_DURATION=datetime.timedelta(days=30),
        REMEMBER_COOKIE_REFRESH_EACH_REQUEST=True,
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=2 * 1024 * 1024,
        MAX_FORM_PARTS=500,
        WTF_CSRF_TIME_LIMIT=12 * 60 * 60,
        READINESS_MARKETS=os.environ.get("CHANLUN_READINESS_MARKETS", "a"),
        SYMBOL_CATALOG_VALIDATION_CODES=os.environ.get(
            "CHANLUN_SYMBOL_CATALOG_VALIDATION_CODES",
            "",
        ).strip(),
        SYMBOL_CATALOG_FULL_REFRESH_AUTHORIZED=(
            os.environ.get(
                "CHANLUN_SYMBOL_CATALOG_FULL_REFRESH_AUTHORIZED",
                "0",
            )
            .strip()
            .lower()
            in {"1", "true", "yes", "on"}
        ),
    )
    if test_config:
        app.config.update(test_config)
    if https_enabled:
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["REMEMBER_COOKIE_SECURE"] = True
    if app.config.get("VALIDATE_WEB_SECURITY", True):
        validate_web_security_config(
            app.config["WEB_HOST"],
            accounts=_configured_login_accounts(),
        )
    app.logger.addFilter(lambda record: "/static/" not in record.getMessage().lower())

    # 统一从 services.constants 引用常量，降低耦合
    from .services.constants import (
        market_frequencys,
        market_default_codes,
        market_types,
    )
    from .services import constants as constants_service
    from .services import stock_list as stock_list_service
    from .services import readiness as readiness_service
    from .services import chart_initial_build as chart_initial_build_service

    # 安装独立身份目录准入机制在预加载线程、同步搜索回退或磁盘脱水运行之前。
    stock_list_service.configure_symbol_catalog(
        validation_codes=app.config.get("SYMBOL_CATALOG_VALIDATION_CODES"),
        full_catalog_authorized=app.config.get(
            "SYMBOL_CATALOG_FULL_REFRESH_AUTHORIZED", False
        ),
    )

    configured_readiness_markets = app.config.get("READINESS_MARKETS", "a")
    if isinstance(configured_readiness_markets, str):
        configured_readiness_markets = configured_readiness_markets.split(",")
    readiness_markets = tuple(
        dict.fromkeys(
            str(market).strip().lower()
            for market in configured_readiness_markets
            if str(market).strip().lower() in market_types
        )
    ) or ("a",)
    app.config["READINESS_MARKETS"] = readiness_markets

    readiness_registry = readiness_service.ReadinessRegistry()
    metadata_warmup_thread = None


    __log = fun.get_logger()

    # 强制 Jinja2 每次请求都从磁盘 re-render template,避免 web 长跑后
    # ``index.html`` 内 ``{{ static_asset_token }}`` 等动态变量被内存缓存。
    # 性能代价微小(主页面 template,只在 / 请求时 render)。
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True

    # 添加登录验证
    # 密钥解析顺序：环境变量 CHANLUN_FLASK_SECRET_KEY > config.FLASK_SECRET_KEY > 数据目录持久化文件。
    app.secret_key = get_flask_secret_key()

    # 跨站请求伪造令牌与当前浏览器会话使用同一 12 小时边界；记住登录 Cookie 独立续期。
    from .csrf import csrf

    csrf.init_app(app)

    # 静态资源 cache-bust:Tornado static handler 给所有 /static/* 加
    # ``Cache-Control: max-age=31536000, immutable``,导致 charts.js / bundle.js
    # 等核心前端文件被浏览器**永久缓存**——后端修了字段但前端永远拉不到新版本。
    # 修法:在 Jinja2 模板里给 ``<script src>`` 加 ``?asset={{ static_asset_token }}``,
    # 静态资源令牌取关键文件修改时间的短哈希，文件变化即刷新缓存。
    @app.before_request
    def _set_csp_nonce():
        g.csp_nonce = secrets.token_urlsafe(24)

    @app.before_request
    def _enforce_runtime_web_security():
        if not app.config.get("VALIDATE_WEB_SECURITY", True):
            return None
        try:
            validate_web_security_config(
                request.remote_addr or "",
                accounts=_configured_login_accounts(),
            )
        except ValueError:
            return {"status": "security_misconfigured"}, 503
        return None

    @app.template_global()
    def chart_kdj_source():
        # KDJ 使用项目自带的固定源码，随首屏及其 CSP 随机值交付。
        try:
            return (pathlib.Path(app.static_folder) / "js/tv_indicators/chart_idx_kdj.js").read_text(encoding="utf-8-sig")
        except OSError:
            app.logger.warning("读取首屏 KDJ 源码失败，将由图表按需加载")
            return ""

    @app.context_processor
    def inject_static_asset_token():
        import hashlib

        h = hashlib.md5()
        # 聚合前端 js/css、datafeed bundle 与固定 Charting Library 入口的 mtime+size：
        # 改动都会让 static_asset_token 变化，模板里带 ?asset={{ static_asset_token }} 的资源
        # 随之 cache-bust，用户改前端后普通刷新即可生效，无需手动硬刷新。
        targets = [
            os.path.join(app.static_folder, "favicon.ico"),
            os.path.join(app.static_folder, "chanlun-mark.png"),
            os.path.join(app.static_folder, "datafeeds", "udf", "dist", "bundle.js"),
            os.path.join(
                app.static_folder,
                "charting_library",
                "charting_library.standalone.js",
            ),
            os.path.join(app.static_folder, "charting_library", "sameorigin.html"),
        ]
        for sub in ("js", "css"):
            sub_dir = os.path.join(app.static_folder, sub)
            for root, dirs, fnames in os.walk(sub_dir):
                dirs[:] = [name for name in dirs if name != "__tests__"]
                for fn in fnames:
                    if fn.endswith((".js", ".css")):
                        targets.append(os.path.join(root, fn))
        for f in sorted(targets):
            try:
                h.update(f.encode())
                h.update(str(os.path.getmtime(f)).encode())
                h.update(str(os.path.getsize(f)).encode())
            except OSError:
                pass
        return {
            "static_asset_token": h.hexdigest()[:10],
            "csp_nonce": getattr(g, "csp_nonce", ""),
        }

    @app.after_request
    def _set_security_headers(resp):
        static_filename = str((request.view_args or {}).get("filename", ""))
        is_charting_vendor_shell = (
            request.endpoint == "static"
            and static_filename.replace("\\", "/") == "charting_library/sameorigin.html"
        )
        if not is_charting_vendor_shell:
            nonce = getattr(g, "csp_nonce", "")
            script_sources = ["'self'", f"'nonce-{nonce}'", "'unsafe-eval'"]
            resp.headers.setdefault(
                "Content-Security-Policy",
                "; ".join(
                    [
                        "default-src 'self'",
                        f"script-src {' '.join(script_sources)}",
                        "style-src 'self' 'unsafe-inline'",
                        "img-src 'self' data: blob: https:",
                        "font-src 'self' data: http://at.alicdn.com https://at.alicdn.com",
                        "connect-src 'self' ws: wss: https:",
                        "frame-src 'self'",
                        "worker-src 'self' blob:",
                        "object-src 'none'",
                        "base-uri 'self'",
                        "frame-ancestors 'self'",
                        "form-action 'self'",
                    ]
                ),
            )
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault(
            "Permissions-Policy",
            "geolocation=(), microphone=(), camera=(), payment=()",
        )
        return resp

    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = "login_opt"

    def _is_api_request() -> bool:
        if request.method != "GET" and request.path not in {"/login", "/logout"}:
            return True
        api_prefixes = (
            "/api/",
            "/ticks",
            "/tv/",
            "/symbols/",
            "/get_zixuan_",
            "/get_stock_zixuan/",
            "/get_cl_config/",
        )
        return request.path.startswith(api_prefixes)

    @login_manager.unauthorized_handler
    def _unauthorized():
        if _is_api_request():
            return {
                "ok": False,
                "s": "error",
                "code": "authentication_required",
                "errmsg": "Authentication required.",
            }, 401
        target = _login_destination(request.full_path.rstrip("?"))
        return redirect("/login" + ("?" + urlencode({"next": target}) if target != "/" else ""))

    @app.errorhandler(CSRFError)
    def _handle_csrf_error(error):
        if _is_api_request():
            return {
                "ok": False,
                "s": "error",
                "code": "csrf_failed",
                "errmsg": "CSRF token is missing or expired.",
            }, 400
        return render_template(
            "login.html",
            emsg=error.description,
            login_username=normalize_login_username(request.form.get("username") or ""),
            login_next=_login_destination(request.form.get("next") or request.args.get("next")),
        ), 400

    from .services.account_preferences import (
        InvalidAccountPreferences,
        empty_preferences,
        load_preferences_for_user,
        save_preferences_for_user,
        storage_scope_for_username,
        storage_user_id_for_username,
    )

    def _login_session_user_id(account) -> str:
        secret = app.secret_key
        secret_bytes = secret if isinstance(secret, bytes) else str(secret).encode()
        digest = hmac.new(
            secret_bytes,
            (
                "chanlun-pro-login-session\0"
                + account.username
                + "\0"
                + account.password_hash
            ).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"cl_pro:{storage_scope_for_username(account.username)[:24]}:{digest}"

    class LoginUser(UserMixin):
        def __init__(self, account, user_id=None) -> None:
            super().__init__()
            self.username = account.username
            self.storage_scope = storage_scope_for_username(account.username)
            self.storage_user_id = storage_user_id_for_username(account.username)
            self.id = user_id or _login_session_user_id(account)

    @login_manager.user_loader
    def load_user(user_id):
        if not isinstance(user_id, str):
            return None
        accounts = _configured_login_accounts()
        for account in accounts:
            expected = _login_session_user_id(account)
            if hmac.compare_digest(user_id, expected):
                return LoginUser(account, expected)
        return None

    @app.get("/favicon.ico")
    def favicon():
        """Serve传统浏览器图标路径，无需避免404=404。"""
        return app.send_static_file("favicon.ico")

    from .services.login_rate_limit import LoginRateLimiter

    login_rate_limiter = LoginRateLimiter()

    @app.route("/login", methods=["GET", "POST"])
    def login_opt():
        accounts = _configured_login_accounts()
        remember_duration = app.config["REMEMBER_COOKIE_DURATION"]
        destination = _login_destination(request.form.get("next") or request.args.get("next"))

        emsg = ""
        submitted_username = ""
        if request.method == "POST":
            client_key = request.remote_addr or "unknown"
            if login_rate_limiter.is_blocked(client_key):
                return render_template(
                    "login.html",
                    emsg="尝试次数过多，请稍后再试",
                    login_username=request.form.get("username") or "",
                    login_next=destination,
                ), 429

            submitted_username = normalize_login_username(
                request.form.get("username") or ""
            )
            account = next(
                (
                    candidate
                    for candidate in accounts
                    if hmac.compare_digest(candidate.username, submitted_username)
                ),
                None,
            )
            password = request.form.get("password") or ""
            if account is not None and verify_login_password(
                password, account.password_hash
            ):
                login_rate_limiter.clear(client_key)
                session.clear()
                login_user(
                    LoginUser(account),
                    remember=True,
                    duration=remember_duration,
                )
                return redirect(destination)

            login_rate_limiter.record_failure(client_key)
            emsg = "用户名或密码错误"

        if not submitted_username and len(accounts) == 1:
            submitted_username = accounts[0].username
        return render_template(
            "login.html",
            emsg=emsg,
            login_username=submitted_username,
            login_next=destination,
        )

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout_opt():
        session.clear()
        logout_user()
        return redirect("/login")

    @app.route("/api/session")
    @login_required
    def api_session():
        return {
            "ok": True,
            "csrf_token": generate_csrf(),
            "account": {"username": current_user.username},
        }

    @app.route("/api/chart/preferences", methods=["GET", "PUT"])
    @login_required
    def api_chart_preferences():
        if request.method == "GET":
            preferences, exists, updated_at = load_preferences_for_user(current_user)
            return {
                "ok": True,
                "preferences": preferences,
                "exists": exists,
                "updated_at": updated_at,
            }
        try:
            preferences = save_preferences_for_user(
                current_user,
                request.get_json(silent=True),
            )
        except InvalidAccountPreferences as exc:
            return {
                "ok": False,
                "code": "invalid_chart_preferences",
                "message": str(exc),
            }, 400
        return {"ok": True, "preferences": preferences}

    @app.context_processor
    def inject_account_context():
        if not current_user.is_authenticated:
            return {"account_username": "", "account_preferences_bootstrap": None}
        try:
            preferences, exists, updated_at = load_preferences_for_user(current_user)
        except Exception:
            app.logger.exception("账号图表偏好读取失败")
            preferences, exists, updated_at = empty_preferences(), False, None
        return {
            "account_username": current_user.username,
            "account_preferences_bootstrap": {
                "username": current_user.username,
                "account_key": current_user.storage_scope[:24],
                "preferences": preferences,
                "exists": exists,
                "updated_at": updated_at,
            },
        }

    def _runtime_revision() -> str:
        configured = os.environ.get("CHANLUN_BUILD_REVISION", "").strip()
        if configured:
            return configured
        project_root = pathlib.Path(__file__).resolve().parents[3]
        try:
            completed = subprocess.run(
                ["git", "-C", str(project_root), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        return completed.stdout.strip() or "unknown"

    build_revision = _runtime_revision()

    def _readyz_snapshot(market):
        market = (market or "a").strip().lower()
        if market not in market_types:
            return {
                "status": "not_ready",
                "revision": build_revision,
                "pid": os.getpid(),
                "market": market,
                "components": {},
                "reasons": ["invalid_market"],
            }, 400
        if market not in readiness_markets:
            return {
                "status": "not_ready",
                "revision": build_revision,
                "pid": os.getpid(),
                "market": market,
                "components": {},
                "reasons": ["market_not_monitored"],
            }, 400

        metadata_ready = False
        try:
            metadata_ready = all(
                mapping.status(market).get("ready", False)
                for mapping in (
                    constants_service.market_frequencys,
                    constants_service.market_default_codes,
                )
            )
        except Exception:
            app.logger.exception("readiness metadata snapshot failed")
            metadata_ready = False
        metadata_component = {
            "ready": metadata_ready,
            "status": "ready" if metadata_ready else "not_ready",
        }

        try:
            symbol_state = stock_list_service.get_symbol_readiness(market)
            symbol_count = int(symbol_state.get("count", 0))
            symbols_component = {
                "market": market,
                "ready": bool(symbol_state.get("ready")) and symbol_count > 0,
                "status": str(symbol_state.get("status") or "not_ready"),
                "count": max(0, symbol_count),
                "catalog_mode": str(
                    symbol_state.get("catalog_mode")
                    or stock_list_service.BOUNDED_VALIDATION_CATALOG
                ),
                "admitted_count": max(
                    0, int(symbol_state.get("admitted_count", 0))
                ),
                "full_catalog_authorized": bool(
                    symbol_state.get("full_catalog_authorized", False)
                ),
                "error": (
                    str(symbol_state.get("last_error"))[:200]
                    if symbol_state.get("last_error")
                    else None
                ),
            }
        except Exception:
            app.logger.exception("readiness symbol snapshot failed")
            symbols_component = {
                "market": market,
                "ready": False,
                "status": "not_ready",
                "count": 0,
                "catalog_mode": stock_list_service.BOUNDED_VALIDATION_CATALOG,
                "admitted_count": 0,
                "full_catalog_authorized": False,
                "error": "symbol_readiness_failed",
            }

        ticks_component = readiness_registry.ticks_snapshot(market)
        runtime_required = bool(app.config.get("RUNTIME_SERVICES_REQUIRED", False))
        if runtime_required:
            runtime_probe = app.extensions.get("runtime_status")
            runtime_component = (
                runtime_probe() if callable(runtime_probe) else runtime_status()
            )
            runtime_component["required"] = True
        else:
            runtime_component = {
                "required": False,
                "ready": True,
                "status": "disabled",
                "error": None,
            }

        monitor_probe = app.extensions.get('monitor_health')
        monitor_component = monitor_probe() if runtime_required and callable(monitor_probe) else {'required':False,'ready':True}

        reasons = []
        if not metadata_component["ready"]:
            reasons.append("metadata_not_ready")
        if not symbols_component["ready"]:
            reasons.append("symbols_not_ready")
        if ticks_component["required"] and not ticks_component["ready"]:
            if ticks_component["status"] == "unknown":
                reasons.append("ticks_not_ready")
            elif ticks_component["status"] == "stale":
                reasons.append("ticks_stale")
            else:
                reasons.append("ticks_dependency_error")
        if runtime_required and not runtime_component["ready"]:
            if runtime_component["status"] == "starting":
                reasons.append("runtime_starting")
            elif runtime_component.get("error"):
                reasons.append("runtime_start_failed")
            else:
                reasons.append("runtime_not_running")
        if monitor_component.get('required') and not monitor_component.get('ready'):
            reasons.append('signal_monitor_'+monitor_component.get('status','unavailable'))
        ready = not reasons
        payload = {
            "status": "ready" if ready else "not_ready",
            "runtime_ready": ready,
            "status_scope": "PROCESS_RUNTIME",
            "revision": build_revision,
            "pid": os.getpid(),
            "market": market,
            "components": {
                "runtime": runtime_component,
                "metadata": metadata_component,
                "symbols": symbols_component,
                "ticks": ticks_component,
                'monitor':monitor_component,
            },
            "reasons": reasons,
        }
        return payload, 200 if ready else 503

    def health_snapshot(kind, market="a"):
        if kind == "livez":
            return {"status": "alive", "revision": build_revision}, 200
        if kind == "healthz":
            return {"status": "ok", "revision": build_revision}, 200
        if kind == "readyz":
            return _readyz_snapshot(market)
        return {"status": "not_found", "revision": build_revision}, 404

    @app.route("/livez")
    def livez():
        return health_snapshot("livez")[0]

    @app.route("/healthz")
    def healthz():
        return health_snapshot("healthz")[0]

    @app.route("/readyz")
    def readyz():
        return health_snapshot(
            "readyz",
            request.args.get("market") or "a",
        )

    @app.route("/")
    @login_required
    def index_show():
        requested_market = (request.args.get("market") or "a").strip().lower()
        initial_market = requested_market if requested_market in market_types else "a"
        selected_default_codes = market_default_codes.cached_snapshot()
        selected_frequencies = market_frequencys.cached_snapshot()
        selected_default_codes.update(market_default_codes.snapshot((initial_market,)))
        selected_frequencies.update(market_frequencys.snapshot((initial_market,)))

        return render_template(
            "index.html",
            market_default_codes=selected_default_codes,
            market_frequencys=selected_frequencies,
            initial_market=initial_market,
            enable_sse=config.ENABLE_SSE_PUSH,
        ), {"Cache-Control": "private, no-cache"}

    from .blueprints.tv import tv_bp
    from .blueprints.zixuan import zixuan_bp
    from .blueprints.setting import setting_bp
    from .blueprints.other import other_bp
    from .blueprints.options import options_bp
    from .blueprints.symbols import symbols_bp
    from .blueprints.screening import screening_bp
    from .blueprints.monitor import monitor_bp

    for blueprint in (
        tv_bp,
        zixuan_bp,
        setting_bp,
        other_bp,
        options_bp,
        symbols_bp,
        screening_bp,
        monitor_bp,
    ):
        app.register_blueprint(blueprint)

    from chanlun.persistence import file_db as file_db_service
    from .services import chart_cache as chart_cache_service
    from .services import chart_revalidate as chart_revalidate_service
    from .handlers import sse_stream as sse_stream_service

    file_db_service.allow_lazy_pickle_writes()
    chart_cache_service.allow_lazy_chart_cache_writes()

    runtime_lock = threading.RLock()
    runtime_cleanup_lock = threading.Lock()
    runtime_owner_token = object()
    runtime_state = {
        "started": False,
        "stopping": False,
        "status": "stopped",
        "error": None,
        "active_starts": 0,
        "shutdown_complete": True,
        "owns_shared_runtime": False,
        "generation": 0,
        "stop_event": threading.Event(),
        "metadata": None,
        "ticks": None,
        "symbols": None,
        'signal_monitor':None,
    }
    def _probe_ticks(market):
        default_code = (
            constants_service.market_default_codes.cached_snapshot((market,)).get(
                market
            )
            or ""
        )
        if not default_code:
            raise RuntimeError("default market code is not ready")
        from chanlun.exchange import get_exchange, market_now_trading
        from chanlun.market import Market

        exchange = get_exchange(Market(market))
        values = exchange.ticks([default_code]) or {}
        usable = {
            code: tick
            for code, tick in values.items()
            if tick is not None and getattr(tick, "last", None) is not None
        }
        if usable:
            return usable
        if market_now_trading(exchange, market) is False:
            return {"__market_closed__": True}
        return {}

    def start_runtime_services():
        global _SHARED_RUNTIME_OWNER
        nonlocal metadata_warmup_thread
        with runtime_lock:
            if runtime_state["status"] == "running":
                return
            if runtime_state["status"] == "starting":
                raise RuntimeError("runtime services are starting")
            if runtime_state["stopping"] or runtime_state["active_starts"]:
                raise RuntimeError("runtime services are stopping")
            with _SHARED_RUNTIME_OWNER_LOCK:
                if (
                    _SHARED_RUNTIME_OWNER is not None
                    and _SHARED_RUNTIME_OWNER is not runtime_owner_token
                ):
                    raise RuntimeError(
                        "runtime services are owned by another app instance"
                    )
                _SHARED_RUNTIME_OWNER = runtime_owner_token
                runtime_state["owns_shared_runtime"] = True
            runtime_state["generation"] += 1
            start_generation = runtime_state["generation"]
            start_stop_event = threading.Event()
            runtime_state["stop_event"] = start_stop_event
            runtime_state["started"] = True
            runtime_state["status"] = "starting"
            runtime_state["error"] = None
            runtime_state["active_starts"] += 1
            runtime_state["shutdown_complete"] = False
            app.config["RUNTIME_SERVICES_REQUIRED"] = True

        def _ensure_start_is_current():
            with runtime_lock:
                is_current = (
                    runtime_state["generation"] == start_generation
                    and runtime_state["status"] != "stopping"
                )
            if start_stop_event.is_set() or not is_current:
                raise RuntimeError("runtime services are stopping")

        try:
            constants_service.start_market_metadata_loaders()
            _ensure_start_is_current()
            chart_cache_service.start_chart_cache_runtime()
            _ensure_start_is_current()
            chart_initial_build_service.start_initial_build_runtime()
            _ensure_start_is_current()
            file_db_service.start_pickle_writes()
            _ensure_start_is_current()
            metadata_handles = [
                readiness_service.start_metadata_warmup(constants_service, market)
                for market in readiness_markets
            ]
            metadata_warmup_thread = metadata_handles[0]
            runtime_state["metadata"] = metadata_handles
            _ensure_start_is_current()
            stock_list_service.require_preload_markets(readiness_markets)
            runtime_state["symbols"] = stock_list_service.start_symbol_preload_thread()
            _ensure_start_is_current()
            runtime_state["ticks"] = [
                readiness_service.start_ticks_warmup(
                    readiness_registry, _probe_ticks, market
                )
                for market in readiness_markets
            ]
            _ensure_start_is_current()

            chart_revalidate_service.start_revalidation_runtime()
            _ensure_start_is_current()
            sse_stream_service.start_sse_runtime()
            _ensure_start_is_current()
            if not app.testing:
                from .services.signal_monitor import service as signal_monitor
                runtime_state['signal_monitor']=signal_monitor
                from .services.screening_recovery import ScreeningRecovery
                recovery = ScreeningRecovery(signal_monitor.screening)
                runtime_state['screening_recovery'] = recovery
                recovery.start()
                signal_monitor.start_runtime()
            _ensure_start_is_current()
            app.extensions["metadata_warmup_thread"] = metadata_warmup_thread
            with runtime_lock:
                if (
                    start_stop_event.is_set()
                    or runtime_state["generation"] != start_generation
                    or runtime_state["status"] != "starting"
                ):
                    raise RuntimeError("runtime services are stopping")
                runtime_state["status"] = "running"
        except BaseException as exc:
            with runtime_lock:
                runtime_state["error"] = str(exc)[:200]
            shutdown_runtime_services()
            raise
        finally:
            with runtime_lock:
                runtime_state["active_starts"] -= 1
                if (
                    runtime_state["active_starts"] == 0
                    and runtime_state["status"] == "stopped"
                    and runtime_state["owns_shared_runtime"]
                ):
                    with _SHARED_RUNTIME_OWNER_LOCK:
                        if _SHARED_RUNTIME_OWNER is runtime_owner_token:
                            _SHARED_RUNTIME_OWNER = None
                    runtime_state["owns_shared_runtime"] = False

    def shutdown_runtime_services():
        global _SHARED_RUNTIME_OWNER
        with runtime_cleanup_lock:
            with runtime_lock:
                if (
                    not runtime_state["started"]
                    and runtime_state["status"] == "stopped"
                    and runtime_state["shutdown_complete"]
                ):
                    return
                if not runtime_state["owns_shared_runtime"]:
                    # 应用工厂默认无副作用；未取得进程级服务所有权的应用不得停止所有者应用的
                    # 服务器推送、缓存、元数据或重校验工作线程。
                    runtime_state["shutdown_complete"] = True
                    return
                runtime_state["stop_event"].set()
                runtime_state["stopping"] = True
                runtime_state["status"] = "stopping"

            cleanup_errors = []

            def _cleanup(label, operation):
                try:
                    operation()
                except Exception as exc:
                    cleanup_errors.append(f"{label}: {exc}")
                    app.logger.exception("runtime cleanup failed: %s", label)

            if not app.testing:
                from .services.signal_monitor import service as signal_monitor
                if runtime_state.get('screening_recovery'):
                    _cleanup('screening-recovery', runtime_state['screening_recovery'].stop)
                _cleanup("signal-monitor", signal_monitor.stop_runtime)
            _cleanup("chart-initial-build", chart_initial_build_service.shutdown_initial_build_runtime)
            def _handles_for(key):
                value = runtime_state.get(key)
                if isinstance(value, (list, tuple)):
                    return list(value)
                return [] if value is None else [value]

            for key in ("metadata", "ticks", "symbols"):
                for handle in _handles_for(key):
                    if hasattr(handle, "stop"):
                        _cleanup(f"stop-{key}", handle.stop)
            for key in ("metadata", "ticks", "symbols"):
                for handle in _handles_for(key):
                    if hasattr(handle, "join"):
                        _cleanup(
                            f"join-{key}",
                            lambda h=handle: h.join(timeout=1.0),
                        )

            _cleanup("sse", sse_stream_service.shutdown_sse_runtime)
            _cleanup(
                "revalidation",
                lambda: chart_revalidate_service.shutdown_revalidation(
                    wait=False, timeout=1.0
                ),
            )
            _cleanup(
                "symbol-preload",
                lambda: stock_list_service.shutdown_symbol_preload(timeout=1.0),
            )
            _cleanup(
                "chart-cache",
                lambda: chart_cache_service.shutdown_chart_cache_runtime(wait=False),
            )
            _cleanup(
                "pickle-writes",
                lambda: file_db_service.shutdown_pickle_writes(
                    wait=False, cancel_pending=True
                ),
            )
            _cleanup(
                "metadata-loaders",
                lambda: constants_service.shutdown_market_metadata_loaders(timeout=0.1),
            )
            with runtime_lock:
                runtime_state.update(
                    {
                        "started": False,
                        "stopping": False,
                        "status": "stopped",
                        "shutdown_complete": not cleanup_errors,
                        "error": (
                            "; ".join(cleanup_errors)[:200]
                            if cleanup_errors
                            else runtime_state.get("error")
                        ),
                        "metadata": None,
                        "ticks": None,
                        "symbols": None,
                    }
                )
                if runtime_state["active_starts"] == 0:
                    with _SHARED_RUNTIME_OWNER_LOCK:
                        if _SHARED_RUNTIME_OWNER is runtime_owner_token:
                            _SHARED_RUNTIME_OWNER = None
                    runtime_state["owns_shared_runtime"] = False

    def runtime_status():
        with runtime_lock:
            status = str(runtime_state["status"])
            return {
                "ready": status == "running",
                "status": status,
                "error": runtime_state.get("error"),
            }

    def monitor_health():
        with runtime_lock:
            monitor=runtime_state.get('signal_monitor')
        if monitor is None:
            return {'required':False,'ready':True}
        return {**monitor.runtime_health(),'required':True}

    app.extensions.update({
        "readiness": readiness_registry,
        "metadata_warmup_thread": metadata_warmup_thread,
        "login_rate_limiter": login_rate_limiter,
        "health_snapshot": health_snapshot,
        "runtime_status": runtime_status,
        'monitor_health':monitor_health,
        "start_runtime_services": start_runtime_services,
        "shutdown_runtime_services": shutdown_runtime_services,
    })
    return app
