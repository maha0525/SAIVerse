from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)

COOKIE_NAME = "saiverse_owner_session"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

router = APIRouter()


def _owner_token() -> str:
    return os.getenv("SAIVERSE_OWNER_TOKEN", "")


def _session_value(token: str) -> str:
    return hmac.new(
        token.encode("utf-8"),
        b"saiverse-owner-session-v1",
        hashlib.sha256,
    ).hexdigest()


def _configured_origins() -> set[str]:
    raw = os.getenv("SAIVERSE_ALLOWED_ORIGINS", "")
    return {value.strip().rstrip("/") for value in raw.split(",") if value.strip()}


def _origin_allowed(origin: str) -> bool:
    normalized = origin.rstrip("/")
    configured = _configured_origins()
    if normalized in configured:
        return True
    try:
        host = urlsplit(normalized).hostname
    except ValueError:
        return False
    return bool(host and host in configured)


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    scheme, separator, value = authorization.partition(" ")
    if separator and scheme.lower() == "bearer" and value:
        return value
    return None


#: 画面 (Next.js) が動く既定の origin。main.py の CORSMiddleware と同じ源に
#: するため、ここを唯一の定義にする。
DEFAULT_BROWSER_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")


def allowed_browser_origins() -> set[str]:
    """ブラウザからの接続を許す origin の集合。

    HTTP の CORS (main.py の ``CORSMiddleware``) と WebSocket の Origin 検査
    (``api/routes/voice_call.py``) が同じ集合を見るための一箇所。末尾の ``/``
    は落として比較する。
    """
    origins = set(DEFAULT_BROWSER_ORIGINS)
    origins.update(
        origin.strip().rstrip("/")
        for origin in os.getenv("SAIVERSE_ALLOWED_ORIGINS", "").split(",")
        if origin.strip().startswith(("http://", "https://"))
    )
    return origins


def owner_auth_active(app: object) -> bool:
    """この app に :class:`OwnerAuthMiddleware` が入っているか。

    ミドルウェアは LAN 公開のときだけ入る (main.py)。WebSocket は
    ``BaseHTTPMiddleware`` を通過する (``scope["type"] == "websocket"``) ので、
    WS のルートは「HTTP 側が守られているか」をこれで見て、同じ条件のときだけ
    自前で検証する。localhost だけで動かしているときに WS が拒否されない
    (= HTTP 側と挙動が一致する) のはこの判定による。
    """
    for middleware in getattr(app, "user_middleware", None) or []:
        if getattr(middleware, "cls", None) is OwnerAuthMiddleware:
            return True
    return False


def websocket_owner_authorized(websocket: object) -> bool:
    """WebSocket のハンドシェイクが owner の認証を満たしているか。

    HTTP 側 (:class:`OwnerAuthMiddleware`) と同じ二つの運搬手段を見る:
    ``Authorization: Bearer <SAIVERSE_OWNER_TOKEN>`` ヘッダか、ログイン後に
    付く ``saiverse_owner_session`` cookie。WebSocket のハンドシェイクは
    通常の HTTP リクエストなので、どちらもそのまま届く。
    """
    token = _owner_token()
    if not token:
        return False
    headers = getattr(websocket, "headers", {}) or {}
    authorization = headers.get("authorization", "") if hasattr(headers, "get") else ""
    scheme, separator, value = authorization.partition(" ")
    if separator and scheme.lower() == "bearer" and value and hmac.compare_digest(value, token):
        return True
    cookies = getattr(websocket, "cookies", {}) or {}
    cookie = cookies.get(COOKIE_NAME, "") if hasattr(cookies, "get") else ""
    return bool(cookie and hmac.compare_digest(cookie, _session_value(token)))


_TAILSCALE_SELF_CACHE_TTL_SECONDS = 60.0
_tailscale_self_cache: tuple[float, tuple[str | None, frozenset[str]]] | None = None
_tailscale_self_lock = threading.Lock()


def _fresh_tailscale_identity() -> tuple[str | None, frozenset[str]] | None:
    cached = _tailscale_self_cache
    if cached is not None and (time.monotonic() - cached[0]) < _TAILSCALE_SELF_CACHE_TTL_SECONDS:
        return cached[1]
    return None


def _self_tailscale_identity() -> tuple[str | None, frozenset[str]]:
    """この端末自身の Tailscale MagicDNS ホスト名と Tailscale IP 一覧を ``tailscale status --json`` から取得する。

    結果は 60 秒キャッシュする。調べ直し (``tailscale`` コマンドの起動) は一度に
    一つだけで、その間に来たほかの呼び出しは、前の値があればそれを返し、
    まだ一度も調べていなければ調べ終わるのを待つ。
    """
    fresh = _fresh_tailscale_identity()
    if fresh is not None:
        return fresh
    previous = _tailscale_self_cache
    if not _tailscale_self_lock.acquire(blocking=previous is None):
        # 別の呼び出しが調べ直している最中。previous は None ではない (上の blocking)。
        return previous[1]
    try:
        fresh = _fresh_tailscale_identity()
        if fresh is not None:
            return fresh
        return _refresh_tailscale_identity()
    finally:
        _tailscale_self_lock.release()


def _refresh_tailscale_identity() -> tuple[str | None, frozenset[str]]:
    global _tailscale_self_cache
    hostname: str | None = None
    ips: set[str] = set()
    try:
        result = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
        if result.returncode == 0 and result.stdout:
            data = json.loads(result.stdout)
            self_info = data.get("Self")
            if isinstance(self_info, dict):
                dns_name = str(self_info.get("DNSName") or "").strip().rstrip(".").lower()
                if dns_name.endswith(".ts.net") and len(dns_name) > len(".ts.net"):
                    hostname = dns_name
                raw_ips = self_info.get("TailscaleIPs")
                if isinstance(raw_ips, list):
                    for raw_ip in raw_ips:
                        if not isinstance(raw_ip, str):
                            continue
                        try:
                            ips.add(str(ipaddress.ip_address(raw_ip.strip())))
                        except ValueError:
                            continue
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("Failed to resolve local Tailscale identity: %s", exc)
        hostname = None
        ips.clear()

    identity = (hostname, frozenset(ips))
    _tailscale_self_cache = (time.monotonic(), identity)
    return identity


def _is_tailscale_origin(origin: str) -> bool:
    """この端末自身の Tailscale (MagicDNS ``*.ts.net`` または Tailscale IP) 由来のブラウザ Origin か判定する。

    ``SAIVERSE_ALLOWED_ORIGINS`` 未設定の既定ローカル起動でも、端末自身の
    MagicDNS ホストおよび Tailscale IP 経由のアクセスだけを通し、他端末の
    ``*.ts.net`` や別 IP は拒否する。
    """
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if len(host) > len(".ts.net") and host.endswith(".ts.net"):
        self_host, _ = _self_tailscale_identity()
        return bool(self_host and host == self_host)
    try:
        canonical_ip = str(ipaddress.ip_address(host))
    except ValueError:
        return False
    _, self_ips = _self_tailscale_identity()
    return canonical_ip in self_ips


def _browser_origin_allowed(origin: str, request: Request) -> bool:
    """ローカル起動時のブラウザ CSRF 防止用の Origin 照合。

    ``allowed_browser_origins()`` と自端末の Tailscale (MagicDNS ``*.ts.net`` /
    Tailscale IP) に加え、リクエスト自身の ``Host`` と一致する同一オリジン
    (例: FastAPI ``/docs``) を許可する。
    """
    normalized = origin.strip().rstrip("/")
    if not normalized:
        return False
    if normalized in allowed_browser_origins():
        return True
    if _is_tailscale_origin(normalized):
        return True
    host_header = request.headers.get("host", "").strip()
    if host_header:
        self_origin = f"{request.url.scheme}://{host_header}".rstrip("/")
        if normalized == self_origin:
            return True
    return False


def _referer_origin(referer: str) -> str | None:
    try:
        parsed = urlsplit(referer.strip())
    except ValueError:
        return None
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


class BrowserOriginMiddleware(BaseHTTPMiddleware):
    """Reject cross-site browser mutations even when running on localhost.

    ローカル起動では合言葉 (``OwnerAuthMiddleware``) を求めないが、同じブラウザで
    開いた別サイトからの状態変更リクエスト (POST/PUT/PATCH/DELETE 等) は防ぐ。
    ``Origin`` / ``Sec-Fetch-Site`` / ``Referer`` を持たないローカルの CLI や
    デバッグスクリプト・テスト・外部ツール連携は従来どおり通す。
    """

    async def dispatch(self, request: Request, call_next):
        if request.method.upper() in SAFE_METHODS:
            return await call_next(request)

        path = request.url.path
        if path == "/api/auth/login" or path.startswith("/api/oauth/callback/"):
            return await call_next(request)

        if "origin" in request.headers:
            origin = request.headers.get("origin", "")
            # _browser_origin_allowed は tailscale コマンドを同期で呼ぶことがある
            # (_self_tailscale_identity) ので、イベントループの外で呼ぶ。
            if not await run_in_threadpool(_browser_origin_allowed, origin, request):
                return JSONResponse(
                    {"detail": "Request origin is not allowed"},
                    status_code=403,
                )
            return await call_next(request)

        sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site == "cross-site":
            return JSONResponse(
                {"detail": "Cross-site request is not allowed"},
                status_code=403,
            )

        if "referer" in request.headers:
            ref_origin = _referer_origin(request.headers.get("referer", ""))
            if not ref_origin or not await run_in_threadpool(
                _browser_origin_allowed, ref_origin, request
            ):
                return JSONResponse(
                    {"detail": "Request referer is not allowed"},
                    status_code=403,
                )

        return await call_next(request)


#: ``Host`` として常に受け付けるホスト名 (この端末自身のループバック)。
LOOPBACK_HOST_NAMES = ("localhost", "127.0.0.1", "::1")

_HOST_HEADER_FORBIDDEN_CHARS = frozenset("/\\?#@ \t\r\n")
_REJECTED_HOST_LOG_INTERVAL_SECONDS = 60.0
_REJECTED_HOST_LOG_MAX_ENTRIES = 256


def _canonical_host_name(value: str) -> str | None:
    """ホスト名を比較用の形 (小文字。IP アドレスは標準の表記) にする。"""
    name = value.strip().lower()
    if not name:
        return None
    try:
        return str(ipaddress.ip_address(name))
    except ValueError:
        return name


def _host_header_name(raw: str) -> str | None:
    """``Host`` ヘッダーの値からホスト名を取り出す。ポートは捨てる。

    IPv6 は角括弧つきの形 (``[::1]:8000``) だけを受け付ける。空・形が壊れて
    いる値は ``None`` を返す。
    """
    value = raw.strip(" 	")
    if not value or any(
        char in _HOST_HEADER_FORBIDDEN_CHARS or ord(char) < 0x21 or ord(char) == 0x7F
        for char in value
    ):
        return None
    try:
        parts = urlsplit(f"//{value}")
        hostname = parts.hostname
        _ = parts.port  # ポートが数字でなければ ValueError
    except ValueError:
        return None
    if not hostname:
        return None
    if value.startswith("["):
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return None
    elif ":" in hostname:
        # 角括弧の無い IPv6 は Host の形として正しくない。
        return None
    return _canonical_host_name(hostname)


def _configured_host_name(value: str) -> str | None:
    """``SAIVERSE_ALLOWED_ORIGINS`` の一つの値 (URL の形か、ホスト名だけの形) のホスト名。"""
    value = value.strip().rstrip("/")
    if not value:
        return None
    if "://" in value:
        try:
            hostname = urlsplit(value).hostname
        except ValueError:
            return None
        return _canonical_host_name(hostname) if hostname else None
    return _host_header_name(value)


def allowed_request_host_names(extra_hosts: tuple[str, ...] = ()) -> set[str]:
    """LAN に公開していない起動で、``Host`` として受け付けるホスト名の集合。

    次の値を集める:

    - ``LOOPBACK_HOST_NAMES`` (``localhost``、``127.0.0.1``、``::1``)。
    - ``allowed_browser_origins()`` と ``_configured_origins()`` の値のホスト名
      (環境変数 ``SAIVERSE_ALLOWED_ORIGINS``。URL の形とホスト名だけの形の両方)。
    - この端末自身の Tailscale のホスト名と IP (``_self_tailscale_identity()``)。
    - ``extra_hosts`` (main.py が渡す待ち受けのホスト ``listen_host``)。
    """
    names = _fixed_request_host_names(extra_hosts)
    tailscale_host, tailscale_ips = _self_tailscale_identity()
    if tailscale_host:
        names.add(tailscale_host.lower())
    names.update(tailscale_ips)
    return names


def _fixed_request_host_names(extra_hosts: tuple[str, ...] = ()) -> set[str]:
    """:func:`allowed_request_host_names` のうち、Tailscale を除いた分。"""
    names = {name for name in (_canonical_host_name(h) for h in LOOPBACK_HOST_NAMES) if name}
    for origin in allowed_browser_origins():
        name = _configured_host_name(origin)
        if name:
            names.add(name)
    for value in _configured_origins():
        name = _configured_host_name(value)
        if name:
            names.add(name)
    for value in extra_hosts:
        name = _configured_host_name(value)
        if name:
            names.add(name)
    return names


def _is_own_tailscale_name(
    host_name: str, identity: tuple[str | None, frozenset[str]]
) -> bool:
    """``host_name`` (比較用の形) が、この端末自身の Tailscale のホスト名か IP か。"""
    tailscale_host, tailscale_ips = identity
    if tailscale_host and host_name == tailscale_host.lower():
        return True
    return host_name in tailscale_ips


class AllowedHostMiddleware:
    """LAN に公開していない起動で、``Host`` が決まった名前のどれでもないリクエストを断る。

    ブラウザから来た操作を、SAIVerse の画面から来たものだけに限るため。
    ``BrowserOriginMiddleware`` はリクエスト自身の ``Host`` と同じ origin を
    許すので、``Host`` を限らないとその規則が弱くなる。受け付ける名前は
    :func:`allowed_request_host_names` が集める。

    ``BaseHTTPMiddleware`` は WebSocket を通過させるので、ASGI の形で書き、
    HTTP と WebSocket の両方に効かせる。Starlette の ``TrustedHostMiddleware``
    は一覧が起動時に固定されるため、後から変わる Tailscale の値を扱えない。

    ``X-Forwarded-Host`` も同じ集合で確かめる。画面のサーバー (Next.js) は
    ``/api`` をバックエンドへ中継するときに ``Host`` を中継先の名前へ置き換え、
    ブラウザが画面のサーバーへ送った ``Host`` を ``X-Forwarded-Host`` に入れて
    渡す (rewrites は Next.js が、Route Handler は
    ``frontend/src/lib/forwardedHost.ts`` が付ける)。``Host`` だけを見ると、
    画面のポートを通ったリクエストにはこの検査が効かない。``X-Forwarded-Host``
    が無い・空のリクエスト (ローカルの CLI やスクリプトからの直接の呼び出し) は
    ``Host`` だけで決める。
    """

    def __init__(self, app, extra_hosts: tuple[str, ...] = ()) -> None:
        self.app = app
        self.extra_hosts = tuple(extra_hosts)
        self._rejected_log_times: dict[str, float] = {}

    async def __call__(self, scope, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        host_values: list[str] = []
        forwarded_values: list[str] = []
        for key, value in scope.get("headers") or []:
            name = key.lower()
            if name == b"host":
                host_values.append(value.decode("latin-1"))
            elif name == b"x-forwarded-host":
                forwarded_values.append(value.decode("latin-1"))

        rejected = await self._first_rejected_value(host_values, forwarded_values)
        if rejected is None:
            await self.app(scope, receive, send)
            return

        self._log_rejected(rejected)
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse({"detail": "Request host is not allowed"}, status_code=400)
        await response(scope, receive, send)

    async def _first_rejected_value(
        self, host_values: list[str], forwarded_values: list[str]
    ) -> str | None:
        """断る理由になったヘッダーの値を返す。全部受け付けるなら ``None``。

        ``Host`` はちょうど一つで、受け付ける名前であること。``X-Forwarded-Host``
        は、カンマで区切られた値のうち空でないもの全部が、受け付ける名前であること。
        """
        if len(host_values) != 1:
            return ", ".join(host_values)
        if not await self._name_allowed(host_values[0]):
            return host_values[0]
        for raw in forwarded_values:
            for part in raw.split(","):
                if part.strip(" 	") and not await self._name_allowed(part):
                    return raw
        return None

    async def _name_allowed(self, raw: str) -> bool:
        """ヘッダーの一つの値が :func:`allowed_request_host_names` に入っているか。

        ループバックと設定の値を先に見る。``_self_tailscale_identity()`` は
        ``tailscale`` コマンドを同期で呼ぶ (60 秒のキャッシュつき) ので、それで
        決まらなかった値のときだけ、イベントループの外 (スレッド) で呼ぶ。
        """
        host_name = _host_header_name(raw)
        if host_name is None:
            return False
        if host_name in _fixed_request_host_names(self.extra_hosts):
            return True
        identity = await run_in_threadpool(_self_tailscale_identity)
        return _is_own_tailscale_name(host_name, identity)

    def _log_rejected(self, raw_host: str) -> None:
        shown = raw_host[:200]
        now = time.monotonic()
        last = self._rejected_log_times.get(shown)
        if last is not None and (now - last) < _REJECTED_HOST_LOG_INTERVAL_SECONDS:
            return
        if len(self._rejected_log_times) >= _REJECTED_HOST_LOG_MAX_ENTRIES:
            self._rejected_log_times.clear()
        self._rejected_log_times[shown] = now
        logger.warning("Rejected request with a host that is not allowed: %r", shown)


def add_request_guard_middleware(app, *, lan_mode: bool, listen_host: str) -> None:
    """main.py の起動の形に合わせて、リクエストを検査するミドルウェアを入れる。

    - LAN に公開する起動 (``lan_mode``): ``OwnerAuthMiddleware`` だけ。
    - LAN に公開していない起動: ``BrowserOriginMiddleware`` と、その外側に
      ``AllowedHostMiddleware``。``add_middleware`` は後に足したものほど外側に
      なるので、``Host`` の検査が Origin の検査や CORS より先に走る。
    """
    if lan_mode:
        app.add_middleware(OwnerAuthMiddleware)
        return
    app.add_middleware(BrowserOriginMiddleware)
    app.add_middleware(AllowedHostMiddleware, extra_hosts=(listen_host,))


class OwnerAuthMiddleware(BaseHTTPMiddleware):
    """Protect the API when the backend is explicitly exposed beyond loopback."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path == "/api/auth/login" or path.startswith("/api/oauth/callback/"):
            return await call_next(request)

        token = _owner_token()
        if not token:
            return JSONResponse(
                {"detail": "SAIVerse owner authentication is not configured"},
                status_code=503,
            )

        bearer = _bearer_token(request)
        bearer_ok = bool(bearer and hmac.compare_digest(bearer, token))
        cookie = request.cookies.get(COOKIE_NAME, "")
        cookie_ok = bool(cookie and hmac.compare_digest(cookie, _session_value(token)))
        if not bearer_ok and not cookie_ok:
            return JSONResponse({"detail": "Owner authentication required"}, status_code=401)

        if request.method.upper() not in SAFE_METHODS and not bearer_ok:
            origin = request.headers.get("origin", "")
            if not origin or not _origin_allowed(origin):
                return JSONResponse(
                    {"detail": "Request origin is not allowed"},
                    status_code=403,
                )

        return await call_next(request)


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request) -> HTMLResponse:
    host = html.escape(request.url.hostname or "localhost")
    return HTMLResponse(
        "<!doctype html><html lang='ja'><meta charset='utf-8'>"
        "<title>SAIVerse owner login</title>"
        "<body><h1>SAIVerse owner login</h1>"
        "<form method='post'><label>Owner token "
        "<input name='token' type='password' autocomplete='current-password' required>"
        "</label><button type='submit'>ログイン</button></form>"
        f"<p>認証後は {host}:3000 のUIへ移動します。</p></body></html>"
    )


@router.post("/login")
async def login(request: Request):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if content_type != "application/x-www-form-urlencoded":
        return JSONResponse({"detail": "Unsupported content type"}, status_code=415)
    form = parse_qs((await request.body()).decode("utf-8", errors="strict"))
    supplied = (form.get("token") or [""])[0]
    token = _owner_token()
    if not token or not hmac.compare_digest(supplied, token):
        return JSONResponse({"detail": "Invalid owner token"}, status_code=403)

    hostname = request.url.hostname or "localhost"
    response = RedirectResponse(f"http://{hostname}:3000/", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        _session_value(token),
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    return response
