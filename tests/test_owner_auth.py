from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import api.owner_auth as owner_auth
from api.owner_auth import BrowserOriginMiddleware, OwnerAuthMiddleware, router


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(router, prefix="/api/auth")

    @app.get("/api/protected")
    def protected_get():
        return {"ok": True}

    @app.post("/api/protected")
    def protected_post():
        return {"ok": True}

    @app.get("/api/oauth/callback/addon/flow")
    def oauth_callback():
        return {"callback": True}

    app.add_middleware(OwnerAuthMiddleware)
    return app


def test_owner_auth_rejects_unauthenticated_request(monkeypatch) -> None:
    monkeypatch.setenv("SAIVERSE_OWNER_TOKEN", "secret-token")
    client = TestClient(_app())

    response = client.get("/api/protected")

    assert response.status_code == 401


def test_bearer_auth_allows_mutation_without_cookie_csrf(monkeypatch) -> None:
    monkeypatch.setenv("SAIVERSE_OWNER_TOKEN", "secret-token")
    client = TestClient(_app())

    response = client.post(
        "/api/protected",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200


def test_login_sets_http_only_session_cookie(monkeypatch) -> None:
    monkeypatch.setenv("SAIVERSE_OWNER_TOKEN", "secret-token")
    monkeypatch.setenv("SAIVERSE_ALLOWED_ORIGINS", "http://city.local:3000")
    client = TestClient(_app(), follow_redirects=False)

    login = client.post(
        "/api/auth/login",
        content="token=secret-token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert login.status_code == 303
    assert "HttpOnly" in login.headers["set-cookie"]
    assert client.get("/api/protected").status_code == 200
    assert client.post("/api/protected").status_code == 403
    assert client.post(
        "/api/protected",
        headers={"Origin": "http://city.local:3000"},
    ).status_code == 200


def test_oauth_callback_remains_available_for_state_validation(monkeypatch) -> None:
    monkeypatch.setenv("SAIVERSE_OWNER_TOKEN", "secret-token")
    client = TestClient(_app())

    response = client.get("/api/oauth/callback/addon/flow")

    assert response.status_code == 200


def _local_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/items")
    def read_items():
        return {"ok": True}

    @app.post("/api/items")
    def mutate_items():
        return {"ok": True}

    @app.delete("/api/items/1")
    def delete_item():
        return {"ok": True}

    app.add_middleware(BrowserOriginMiddleware)
    return app


def test_browser_origin_allows_local_scripts_without_browser_headers() -> None:
    client = TestClient(_local_app())

    assert client.post("/api/items").status_code == 200
    assert client.delete("/api/items/1").status_code == 200


def test_browser_origin_allows_configured_and_same_host_origins(monkeypatch) -> None:
    monkeypatch.setenv("SAIVERSE_ALLOWED_ORIGINS", "https://my-box.tailnet.ts.net:3000")
    monkeypatch.setattr(
        owner_auth,
        "_self_tailscale_identity",
        lambda: ("my-pc.tailnet-abc.ts.net", frozenset({"100.64.0.10", "fd7a:115c:a1e0::1"})),
    )
    client = TestClient(_local_app())

    assert client.post("/api/items", headers={"Origin": "http://localhost:3000"}).status_code == 200
    assert client.post("/api/items", headers={"Origin": "http://127.0.0.1:3000"}).status_code == 200
    assert client.post(
        "/api/items",
        headers={"Origin": "https://my-box.tailnet.ts.net:3000"},
    ).status_code == 200
    assert client.post(
        "/api/items",
        headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"},
    ).status_code == 200
    # Own MagicDNS origin through Next.js route proxy (Host rewritten to 127.0.0.1:8000)
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://my-pc.tailnet-abc.ts.net:3000",
        },
    ).status_code == 200
    # Own Tailscale IPv4 / IPv6 origins through Next.js route proxy
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://100.64.0.10:3000",
        },
    ).status_code == 200
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://[fd7a:115c:a1e0::1]:3000",
        },
    ).status_code == 200
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://[fd7a:115c:a1e0:0:0:0:0:1]:3000",
        },
    ).status_code == 200
    # Different tailnet MagicDNS host or another device's IP must still be rejected
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "https://attacker.unrelated-tailnet.ts.net",
        },
    ).status_code == 403
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://100.64.0.99:3000",
        },
    ).status_code == 403
    assert client.post(
        "/api/items",
        headers={
            "Host": "127.0.0.1:8000",
            "Origin": "http://192.168.1.50:3000",
        },
    ).status_code == 403


def test_browser_origin_rejects_untrusted_origin_sec_fetch_or_referer(monkeypatch) -> None:
    monkeypatch.setattr(owner_auth, "_self_tailscale_identity", lambda: (None, frozenset()))
    client = TestClient(_local_app())

    # Untrusted Origin / null Origin / empty Origin / lookalike domain / unrelated MagicDNS / IP
    assert client.post("/api/items", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/items", headers={"Origin": "http://evil-ts.net:3000"}).status_code == 403
    assert client.post("/api/items", headers={"Origin": "https://ts.net"}).status_code == 403
    assert (
        client.post(
            "/api/items",
            headers={"Origin": "https://attacker.unrelated-tailnet.ts.net"},
        ).status_code
        == 403
    )
    assert client.post("/api/items", headers={"Origin": "http://100.64.0.10:3000"}).status_code == 403
    assert client.delete("/api/items/1", headers={"Origin": "null"}).status_code == 403
    assert client.post("/api/items", headers={"Origin": ""}).status_code == 403

    # Cross-site Sec-Fetch-Site without Origin
    assert client.post("/api/items", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403

    # Untrusted Referer without Origin, while allowed Referer passes
    assert client.post(
        "/api/items",
        headers={"Referer": "https://evil.example/attack.html"},
    ).status_code == 403
    assert client.post(
        "/api/items",
        headers={"Referer": "http://localhost:3000/chat"},
    ).status_code == 200

    # Safe GET requests remain unaffected
    assert client.get("/api/items", headers={"Origin": "https://evil.example"}).status_code == 200


def _guarded_local_app(*, lan_mode: bool = False, listen_host: str = "127.0.0.1") -> FastAPI:
    """main.py と同じ add_request_guard_middleware でミドルウェアを入れたアプリ。"""
    app = FastAPI()

    @app.get("/api/items")
    def read_items():
        return {"ok": True}

    @app.post("/api/items")
    def mutate_items():
        return {"ok": True}

    @app.websocket("/api/ws")
    async def ws_endpoint(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    owner_auth.add_request_guard_middleware(app, lan_mode=lan_mode, listen_host=listen_host)
    return app


def _no_tailscale(monkeypatch) -> None:
    monkeypatch.setattr(owner_auth, "_self_tailscale_identity", lambda: (None, frozenset()))


def test_allowed_host_accepts_loopback_names(monkeypatch) -> None:
    _no_tailscale(monkeypatch)
    monkeypatch.delenv("SAIVERSE_ALLOWED_ORIGINS", raising=False)
    client = TestClient(_guarded_local_app(), base_url="http://127.0.0.1:8000")

    for host in ("127.0.0.1:8000", "localhost:8000", "LOCALHOST", "127.0.0.1", "[::1]:8000", "[::1]"):
        assert client.get("/api/items", headers={"Host": host}).status_code == 200, host
        assert client.post("/api/items", headers={"Host": host}).status_code == 200, host

    # 画面 (Next.js) の中継は Host をバックエンドの値に置き換え、Origin は画面のまま
    assert client.post(
        "/api/items",
        headers={"Host": "127.0.0.1:8000", "Origin": "http://localhost:3000"},
    ).status_code == 200

    # websocket_connect は base_url を使わないので、URL を丸ごと渡す
    with client.websocket_connect("ws://127.0.0.1:8000/api/ws") as websocket:
        assert websocket.receive_text() == "hello"


def test_allowed_host_rejects_unrelated_names_for_every_method(monkeypatch) -> None:
    _no_tailscale(monkeypatch)
    monkeypatch.delenv("SAIVERSE_ALLOWED_ORIGINS", raising=False)
    client = TestClient(_guarded_local_app(), base_url="http://127.0.0.1:8000")

    unrelated = "unrelated.example:8000"
    response = client.get("/api/items", headers={"Host": unrelated})
    assert response.status_code == 400
    assert response.json() == {"detail": "Request host is not allowed"}
    assert client.post("/api/items", headers={"Host": unrelated}).status_code == 400
    assert client.post(
        "/api/items",
        headers={"Host": unrelated, "Origin": f"http://{unrelated}"},
    ).status_code == 400

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"ws://{unrelated}/api/ws") as websocket:
            websocket.receive_text()
    assert excinfo.value.code == 1008


def test_allowed_host_rejects_missing_empty_and_malformed_host(monkeypatch) -> None:
    _no_tailscale(monkeypatch)
    monkeypatch.delenv("SAIVERSE_ALLOWED_ORIGINS", raising=False)
    app = _guarded_local_app()
    client = TestClient(app, base_url="http://127.0.0.1:8000")

    for host in (
        "",
        "   ",
        "localhost:notaport",
        "[::1",
        "::1",
        "[localhost]:8000",
        "user@localhost:8000",
        "localhost/evil",
        "127.0.0.1:8000 extra",
    ):
        assert client.get("/api/items", headers={"Host": host}).status_code == 400, repr(host)

    # Host ヘッダーそのものが無いリクエスト (ASGI を直接呼ぶ)
    sent: list[dict] = []

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/items",
        "raw_path": b"/api/items",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    asyncio.run(app(scope, _receive, _send))
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 400


def test_allowed_host_accepts_configured_origins_in_url_and_bare_forms(monkeypatch) -> None:
    _no_tailscale(monkeypatch)
    monkeypatch.setenv(
        "SAIVERSE_ALLOWED_ORIGINS",
        "http://city.local:3000, 192.168.1.10, https://[fd00::5]:3000",
    )
    client = TestClient(_guarded_local_app(), base_url="http://127.0.0.1:8000")

    for host in ("city.local:8000", "CITY.LOCAL", "192.168.1.10:8000", "[fd00::5]:8000", "[fd00:0::5]"):
        assert client.get("/api/items", headers={"Host": host}).status_code == 200, host
        assert client.post("/api/items", headers={"Host": host}).status_code == 200, host

    assert client.get("/api/items", headers={"Host": "other.local:8000"}).status_code == 400


def test_allowed_host_accepts_own_tailscale_name_and_ips(monkeypatch) -> None:
    monkeypatch.delenv("SAIVERSE_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setattr(
        owner_auth,
        "_self_tailscale_identity",
        lambda: ("my-pc.tailnet-abc.ts.net", frozenset({"100.64.0.10", "fd7a:115c:a1e0::1"})),
    )
    client = TestClient(_guarded_local_app(), base_url="http://127.0.0.1:8000")

    for host in (
        "my-pc.tailnet-abc.ts.net:8000",
        "MY-PC.tailnet-abc.ts.net",
        "100.64.0.10:8000",
        "[fd7a:115c:a1e0::1]:8000",
        "[fd7a:115c:a1e0:0:0:0:0:1]:8000",
    ):
        assert client.get("/api/items", headers={"Host": host}).status_code == 200, host
        assert client.post("/api/items", headers={"Host": host}).status_code == 200, host

    for host in ("other-pc.tailnet-abc.ts.net:8000", "100.64.0.99:8000"):
        assert client.get("/api/items", headers={"Host": host}).status_code == 400, host


def test_allowed_host_accepts_listen_host() -> None:
    names = owner_auth.allowed_request_host_names(("box.internal",))
    assert "box.internal" in names
    assert {"localhost", "127.0.0.1", "::1"} <= names


def test_host_header_name_trims_only_spaces_and_tabs_and_rejects_control_characters() -> None:
    assert owner_auth._host_header_name(" localhost:8000\t") == "localhost"
    for raw in ("localhost\x0b", "\x0clocalhost", "local\x00host", "localhost\x7f", "localhost\n"):
        assert owner_auth._host_header_name(raw) is None, repr(raw)


def test_allowed_host_checks_forwarded_host_from_the_frontend_proxy(monkeypatch) -> None:
    """画面のサーバーの中継は Host を置き換え、元の Host を X-Forwarded-Host で渡す。"""
    monkeypatch.setattr(
        owner_auth,
        "_self_tailscale_identity",
        lambda: ("saiverse-host.tail0000.ts.net", frozenset({"100.64.0.10"})),
    )
    monkeypatch.setenv("SAIVERSE_ALLOWED_ORIGINS", "http://lan-pc.example:3000")
    client = TestClient(_guarded_local_app(), base_url="http://127.0.0.1:8000")
    backend = {"Host": "127.0.0.1:8000"}

    for forwarded in (
        "localhost:3000",
        "127.0.0.1:3000",
        "[::1]:3000",
        "saiverse-host.tail0000.ts.net",
        "100.64.0.10:3000",
        "lan-pc.example:3000",
        "localhost:3000, 127.0.0.1:3000",
        "",
        " , ",
    ):
        headers = {**backend, "X-Forwarded-Host": forwarded}
        assert client.get("/api/items", headers=headers).status_code == 200, repr(forwarded)

    for forwarded in (
        "unrelated.example:3000",
        "unrelated.example",
        "localhost:3000, unrelated.example:3000",
        "unrelated.example:3000, localhost:3000",
        "other-host.tail0000.ts.net",
        "user@localhost:3000",
        "localhost/evil",
    ):
        headers = {**backend, "X-Forwarded-Host": forwarded}
        response = client.get("/api/items", headers=headers)
        assert response.status_code == 400, repr(forwarded)
        assert response.json() == {"detail": "Request host is not allowed"}
        assert client.post("/api/items", headers=headers).status_code == 400, repr(forwarded)

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(
            "ws://127.0.0.1:8000/api/ws",
            headers={"X-Forwarded-Host": "unrelated.example:3000"},
        ) as websocket:
            websocket.receive_text()
    assert excinfo.value.code == 1008


def _call_asgi_get(app: FastAPI, headers: list[tuple[bytes, bytes]]) -> int:
    sent: list[dict] = []

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/items",
        "raw_path": b"/api/items",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    asyncio.run(app(scope, _receive, _send))
    assert sent[0]["type"] == "http.response.start"
    return sent[0]["status"]


def test_allowed_host_rejects_repeated_host_and_checks_every_forwarded_header(monkeypatch) -> None:
    _no_tailscale(monkeypatch)
    monkeypatch.delenv("SAIVERSE_ALLOWED_ORIGINS", raising=False)
    app = _guarded_local_app()

    assert _call_asgi_get(app, [(b"host", b"127.0.0.1:8000")]) == 200
    # Host が二つあるリクエストは、どちらが使われるかが後段で決まらないので断る
    assert _call_asgi_get(app, [(b"host", b"127.0.0.1:8000"), (b"host", b"127.0.0.1:8000")]) == 400
    assert _call_asgi_get(app, [(b"host", b"127.0.0.1:8000"), (b"Host", b"unrelated.example")]) == 400
    # X-Forwarded-Host が複数のヘッダーに分かれていても、全部を確かめる
    assert _call_asgi_get(
        app,
        [
            (b"host", b"127.0.0.1:8000"),
            (b"x-forwarded-host", b"localhost:3000"),
            (b"X-Forwarded-Host", b"unrelated.example:3000"),
        ],
    ) == 400
    assert _call_asgi_get(
        app,
        [
            (b"host", b"127.0.0.1:8000"),
            (b"x-forwarded-host", b"localhost:3000"),
            (b"x-forwarded-host", b"127.0.0.1:3000"),
        ],
    ) == 200


def test_rejected_host_warning_is_throttled_per_value(monkeypatch, caplog) -> None:
    _no_tailscale(monkeypatch)
    monkeypatch.delenv("SAIVERSE_ALLOWED_ORIGINS", raising=False)
    client = TestClient(_guarded_local_app(), base_url="http://127.0.0.1:8000")

    with caplog.at_level(logging.WARNING, logger=owner_auth.logger.name):
        for _ in range(3):
            client.get("/api/items", headers={"Host": "unrelated.example"})
        client.get("/api/items", headers={"Host": "another.example"})

    messages = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert sum("unrelated.example" in message for message in messages) == 1
    assert sum("another.example" in message for message in messages) == 1


def test_request_guard_middleware_depends_on_lan_mode() -> None:
    local_classes = [m.cls for m in _guarded_local_app(lan_mode=False).user_middleware]
    assert local_classes == [owner_auth.AllowedHostMiddleware, BrowserOriginMiddleware]

    lan_classes = [m.cls for m in _guarded_local_app(lan_mode=True).user_middleware]
    assert lan_classes == [OwnerAuthMiddleware]


def test_main_installs_request_guards_through_shared_function() -> None:
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "add_request_guard_middleware(app, lan_mode=lan_mode, listen_host=listen_host)" in source
    assert "app.add_middleware(BrowserOriginMiddleware)" not in source
    assert "app.add_middleware(OwnerAuthMiddleware)" not in source


def test_self_tailscale_identity_reads_tailscale_status_json(monkeypatch) -> None:
    monkeypatch.setattr(owner_auth, "_tailscale_self_cache", None)
    captured_kwargs: dict[str, object] = {}
    # UTF-8 payload containing bytes invalid in cp932 (Windows default encoding)
    utf8_payload = (
        '{"Self": {'
        '"DNSName": "My-PC.Tail1234.ts.net.", '
        '"TailscaleIPs": ["100.64.0.10", "FD7A:115C:A1E0:0:0:0:0:1", "not-an-ip", 123], '
        '"HostName": "日本語スマホ端末"'
        "}}"
    ).encode("utf-8")

    def _fake_run(*args, **kwargs):
        captured_kwargs.update(kwargs)
        decoded = utf8_payload.decode(
            kwargs.get("encoding") or "cp932",
            errors=kwargs.get("errors") or "strict",
        )
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=decoded,
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert owner_auth._self_tailscale_identity() == (
        "my-pc.tail1234.ts.net",
        frozenset({"100.64.0.10", "fd7a:115c:a1e0::1"}),
    )
    assert captured_kwargs.get("encoding") == "utf-8"
    assert captured_kwargs.get("errors") == "replace"

    monkeypatch.setattr(owner_auth, "_tailscale_self_cache", None)

    def _raise_missing(*args, **kwargs):
        raise FileNotFoundError("tailscale not found")

    monkeypatch.setattr(subprocess, "run", _raise_missing)
    assert owner_auth._self_tailscale_identity() == (None, frozenset())


def test_self_tailscale_identity_runs_one_lookup_for_concurrent_callers(monkeypatch) -> None:
    """キャッシュが切れた瞬間に呼び出しが重なっても、tailscale コマンドは一度しか起動しない。"""
    import threading
    import time as time_module

    stale = ("old-host.tail0000.ts.net", frozenset({"100.64.0.1"}))
    expired_at = time_module.monotonic() - owner_auth._TAILSCALE_SELF_CACHE_TTL_SECONDS - 1
    monkeypatch.setattr(owner_auth, "_tailscale_self_cache", (expired_at, stale))
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _slow_run(*args, **kwargs):
        calls.append(1)
        started.set()
        assert release.wait(timeout=10)
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout='{"Self": {"DNSName": "new-host.tail0000.ts.net.", "TailscaleIPs": ["100.64.0.2"]}}',
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _slow_run)
    results: list[tuple[str | None, frozenset[str]]] = []
    refresher = threading.Thread(target=lambda: results.append(owner_auth._self_tailscale_identity()))
    refresher.start()
    try:
        assert started.wait(timeout=10)
        # 調べ直しの最中に来た呼び出しは、待たずに前の値を受け取る
        for _ in range(5):
            assert owner_auth._self_tailscale_identity() == stale
    finally:
        release.set()
        refresher.join(timeout=10)

    fresh = ("new-host.tail0000.ts.net", frozenset({"100.64.0.2"}))
    assert results == [fresh]
    assert owner_auth._self_tailscale_identity() == fresh
    assert len(calls) == 1


def test_self_tailscale_identity_first_lookup_is_shared_by_waiting_callers(monkeypatch) -> None:
    """まだ一度も調べていないときに重なった呼び出しは、最初の一回の結果を待って受け取る。"""
    import threading

    monkeypatch.setattr(owner_auth, "_tailscale_self_cache", None)
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _slow_run(*args, **kwargs):
        calls.append(1)
        started.set()
        assert release.wait(timeout=10)
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout='{"Self": {"DNSName": "first-host.tail0000.ts.net.", "TailscaleIPs": []}}',
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _slow_run)
    results: list[tuple[str | None, frozenset[str]]] = []
    threads = [
        threading.Thread(target=lambda: results.append(owner_auth._self_tailscale_identity()))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    try:
        assert started.wait(timeout=10)
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=10)

    assert results == [("first-host.tail0000.ts.net", frozenset())] * 4
    assert len(calls) == 1
