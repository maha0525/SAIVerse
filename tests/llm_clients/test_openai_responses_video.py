"""Offline contract tests for GPT-6.3 Astra native video understanding
(`video_read` server mode + OpenAI Files API cache/lifecycle).

All tests are strictly offline (no real sockets, isolated SAIVERSE_HOME).
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest

from llm_clients import openai_files
from llm_clients.exceptions import (
    AuthenticationError,
    InvalidRequestError,
    ModelNotFoundError,
    PaymentError,
)
from llm_clients.openai_responses import OpenAIResponsesClient
from sai_memory.memory.storage import (
    HEAD_MESSAGE_KEY,
    SYSTEM_NOTICE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER,
)
from sea.cancellation import (
    CancellationToken,
    ExecutionCancelledException,
    bind_llm_cancellation_token,
)


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    def _deny(*args, **kwargs):
        raise RuntimeError("Network access is forbidden in offline OpenAI video tests")

    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)


@pytest.fixture(autouse=True)
def isolate_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
    monkeypatch.delenv("SAIVERSE_OPENAI_FILE_TTL_SECONDS", raising=False)
    monkeypatch.setattr("llm_clients.openai_runtime.cancellable_sleep", lambda _: None)
    return tmp_path


def _sse_bytes(events: List[Dict[str, Any]]) -> bytes:
    return "".join(
        f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        for ev in events
    ).encode("utf-8")


def _completed_sse(text: str = "動画を確認したよ。", *, input_tokens: int = 120, output_tokens: int = 20) -> bytes:
    return _sse_bytes([
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": text},
        {"type": "response.output_text.done", "item_id": "m1", "text": text},
        {"type": "response.output_item.done", "item": {"id": "m1", "type": "message", "phase": "final_answer"}},
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                },
            },
        },
    ])


def _make_video(tmp_path: Path, name: str = "clip.mp4", payload: bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom_video_body") -> Tuple_Video:
    video_dir = tmp_path / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    p = video_dir / name
    p.write_bytes(payload)
    return p, f"saiverse://video/{name}"


Tuple_Video = tuple[Path, str]


def _make_client(
    handler,
    *,
    api_key: str = "sk-video-secret-9999",
    supports_video: bool = True,
    request_kwargs: Dict[str, Any] | None = None,
    default_headers: Dict[str, str] | None = None,
) -> OpenAIResponsesClient:
    client = OpenAIResponsesClient(
        "gpt-6.3-astra",
        supports_images=True,
        supports_audio=True,
        supports_video=supports_video,
        api_key=api_key,
        request_kwargs=request_kwargs,
        default_headers=default_headers,
    )
    client._http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def _head_msg(text: str = "System head", passphrase: str = "PassVideo1234") -> Dict[str, Any]:
    return {
        "role": "system",
        "content": text,
        "metadata": {
            HEAD_MESSAGE_KEY: True,
            SYSTEM_NOTICE_PASSPHRASE_KEY: passphrase,
        },
    }


def _video_user_msg(uri: str, text: str = "この動画を見て", mime_type: str = "video/mp4") -> Dict[str, Any]:
    return {
        "role": "user",
        "content": text,
        "metadata": {
            "media": [{"type": "video", "mime_type": mime_type, "uri": uri}],
        },
    }


# ---------------------------------------------------------------------------
# 1. End-to-end Upload, Wire Format, Headers, Query Params, Caching & Isolation
# ---------------------------------------------------------------------------

def test_video_upload_wire_format_headers_query_and_cache_reuse(tmp_path):
    _path, uri = _make_video(tmp_path, "rally.mp4")
    uploads: List[Dict[str, Any]] = []
    responses_bodies: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files" and request.method == "POST":
            uploads.append({
                "headers": dict(request.headers),
                "query": dict(request.url.params),
                "body": request.read(),
            })
            return httpx.Response(200, json={
                "id": "file-video123",
                "object": "file",
                "bytes": 42,
                "created_at": int(time.time()),
                "expires_at": int(time.time()) + 86400,
                "filename": "rally.mp4",
                "purpose": "user_data",
                "status": "processed",
            })
        if request.url.path == "/v1/responses" and request.method == "POST":
            responses_bodies.append(json.loads(request.read().decode("utf-8")))
            return httpx.Response(200, content=_completed_sse("テニス動画だね！"))
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = _make_client(
        handler,
        default_headers={"X-App": "SAIVerse", "Content-Type": "application/json"},
        request_kwargs={"extra_query": {"api-version": "2026-12"}},
    )

    # Turn 1: uploads video once and includes server video_read tool
    reply1 = client.generate([_head_msg(), _video_user_msg(uri)])
    assert reply1 == "テニス動画だね！"
    assert len(uploads) == 1
    assert uploads[0]["headers"]["authorization"] == "Bearer sk-video-secret-9999"
    assert uploads[0]["headers"]["x-app"] == "SAIVerse"
    assert uploads[0]["headers"]["content-type"].startswith("multipart/form-data; boundary=")
    assert uploads[0]["query"] == {"api-version": "2026-12"}
    assert b'name="purpose"\r\n\r\nuser_data' in uploads[0]["body"]
    assert b'name="expires_after[anchor]"\r\n\r\ncreated_at' in uploads[0]["body"]
    assert b'name="expires_after[seconds]"\r\n\r\n86400' in uploads[0]["body"]
    assert b'filename="rally.mp4"' in uploads[0]["body"]

    body1 = responses_bodies[0]
    assert body1["tools"] == [{"type": "video_read", "execution": "server"}]
    assert "tool_choice" not in body1
    assert "parallel_tool_calls" not in body1
    user_parts = body1["input"][1]["content"]
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-video123"} in user_parts

    # Turn 2 (same client): cache hit — zero new uploads, identical file_id
    reply2 = client.generate([
        _head_msg(),
        _video_user_msg(uri),
        {"role": "assistant", "content": reply1},
        {"role": "user", "content": "2回目のバウンドは何秒？"},
    ])
    assert reply2 == "テニス動画だね！"
    assert len(uploads) == 1
    assert responses_bodies[1]["input"][1]["content"] == user_parts

    # Turn 3 (fresh client instance simulating restart): reads disk cache without re-uploading
    client2 = _make_client(handler)
    reply3 = client2.generate([_head_msg(), _video_user_msg(uri)])
    assert reply3 == "テニス動画だね！"
    assert len(uploads) == 1

    # Verify raw API key is NEVER written to disk cache JSON
    cache_json = (tmp_path / "cache" / "openai_files.json").read_text(encoding="utf-8")
    assert "sk-video-secret-9999" not in cache_json
    assert "file-video123" in cache_json


def test_cache_partitions_by_api_key_and_saiverse_home(tmp_path, monkeypatch):
    _path, uri = _make_video(tmp_path, "part.mp4")
    upload_ids = iter(["file-keyA", "file-keyB", "file-home2"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": next(upload_ids), "expires_at": None, "status": "uploaded"})
        return httpx.Response(200, content=_completed_sse("ok"))

    client_a = _make_client(handler, api_key="sk-key-AAA")
    body_a = client_a._build_body([_video_user_msg(uri)])
    assert body_a["input"][0]["content"][1]["file_id"] == "file-keyA"

    # Different API key must NOT reuse key A's file_id
    client_b = _make_client(handler, api_key="sk-key-BBB")
    body_b = client_b._build_body([_video_user_msg(uri)])
    assert body_b["input"][0]["content"][1]["file_id"] == "file-keyB"

    # Switching SAIVERSE_HOME isolates both disk and in-memory cache
    home2 = tmp_path / "second_home"
    home2.mkdir()
    monkeypatch.setenv("SAIVERSE_HOME", str(home2))
    _path2, uri2 = _make_video(home2, "part.mp4")
    client_a_home2 = _make_client(handler, api_key="sk-key-AAA")
    body_h2 = client_a_home2._build_body([_video_user_msg(uri2)])
    assert body_h2["input"][0]["content"][1]["file_id"] == "file-home2"


def test_upload_retry_rewinds_file_stream_and_handles_null_expires_at(tmp_path):
    payload = b"\x00\x00\x00\x18ftypisom" + (b"V" * 4096)
    _path, uri = _make_video(tmp_path, "retry.mp4", payload=payload)
    seen_bodies: List[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            raw = request.read()
            seen_bodies.append(raw)
            if len(seen_bodies) == 1:
                return httpx.Response(503, json={"error": {"message": "temporary outage"}})
            return httpx.Response(200, json={"id": "file-retried1", "expires_at": None, "status": "processed"})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    body = client._build_body([_video_user_msg(uri)])
    assert len(seen_bodies) == 2
    assert payload in seen_bodies[0]
    assert payload in seen_bodies[1]
    assert body["input"][0]["content"][1]["file_id"] == "file-retried1"


def test_expired_or_within_safety_margin_entry_reuploads(tmp_path):
    path, _uri = _make_video(tmp_path, "ttl.mp4")
    calls = {"count": 0}
    fake_now = [1_700_000_000.0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json={
            "id": f"file-gen{calls['count']}",
            "expires_at": int(fake_now[0]) + 3600,
            "status": "processed",
        })

    http = httpx.Client(transport=httpx.MockTransport(handler))
    ref1 = openai_files.upload_video_file(
        path, "video/mp4",
        http_client=http,
        base_url="https://api.openai.com/v1",
        api_key="sk-ttl",
        now_fn=lambda: fake_now[0],
    )
    assert ref1 is not None and ref1.file_id == "file-gen1"
    assert calls["count"] == 1

    # Advance to 200s before expiry (< 300s safety margin) -> must re-upload
    fake_now[0] += 3400.0
    ref2 = openai_files.upload_video_file(
        path, "video/mp4",
        http_client=http,
        base_url="https://api.openai.com/v1",
        api_key="sk-ttl",
        now_fn=lambda: fake_now[0],
    )
    assert ref2 is not None and ref2.file_id == "file-gen2"
    assert calls["count"] == 2


def test_ttl_env_clamping_and_invalid_fallback(monkeypatch):
    monkeypatch.setenv("SAIVERSE_OPENAI_FILE_TTL_SECONDS", "not-a-number")
    assert openai_files.resolve_file_ttl_seconds() == openai_files.DEFAULT_FILE_TTL_SECONDS

    monkeypatch.setenv("SAIVERSE_OPENAI_FILE_TTL_SECONDS", "60")
    assert openai_files.resolve_file_ttl_seconds() == openai_files.MIN_FILE_TTL_SECONDS

    monkeypatch.setenv("SAIVERSE_OPENAI_FILE_TTL_SECONDS", "99999999")
    assert openai_files.resolve_file_ttl_seconds() == openai_files.MAX_FILE_TTL_SECONDS


# ---------------------------------------------------------------------------
# 2. Concurrency, Windows-Safe Dual-Layer Locking & Cancellation
# ---------------------------------------------------------------------------

def test_concurrent_same_video_uploads_once_and_different_videos_no_lost_update(tmp_path):
    p1, _ = _make_video(tmp_path, "same.mp4", b"\x00\x00\x00\x18ftypmp42_same")
    p2, _ = _make_video(tmp_path, "diff_a.mp4", b"\x00\x00\x00\x18ftypmp42_diffA")
    p3, _ = _make_video(tmp_path, "diff_b.mp4", b"\x00\x00\x00\x18ftypmp42_diffB")

    upload_lock = threading.Lock()
    upload_count = {"same": 0, "other": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.read()
        time.sleep(0.05)
        with upload_lock:
            if b"_same" in raw:
                upload_count["same"] += 1
                fid = f"file-same{upload_count['same']}"
            else:
                upload_count["other"] += 1
                fid = f"file-other{upload_count['other']}"
        return httpx.Response(200, json={"id": fid, "expires_at": int(time.time()) + 86400})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    results: List[Any] = []
    errors: List[Exception] = []

    def _worker(target: Path):
        try:
            ref = openai_files.upload_video_file(
                target, "video/mp4",
                http_client=http,
                base_url="https://api.openai.com/v1",
                api_key="sk-concurrent",
            )
            results.append((target.name, ref.file_id if ref else None))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=(p1,)),
        threading.Thread(target=_worker, args=(p1,)),
        threading.Thread(target=_worker, args=(p1,)),
        threading.Thread(target=_worker, args=(p2,)),
        threading.Thread(target=_worker, args=(p3,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert upload_count["same"] == 1
    assert upload_count["other"] == 2
    same_ids = {fid for name, fid in results if name == "same.mp4"}
    assert same_ids == {"file-same1"}

    # All 3 entries must survive on disk without lost updates
    saved = json.loads((tmp_path / "cache" / "openai_files.json").read_text(encoding="utf-8"))
    assert len(saved["entries"]) == 3


def test_cancellation_aborts_upload_wait_and_propagates_without_wrapping(tmp_path):
    p, uri = _make_video(tmp_path, "cancel.mp4")
    started = threading.Event()
    release = threading.Event()

    def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            started.set()
            release.wait(timeout=5)
            return httpx.Response(200, json={"id": "file-slow1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client1 = _make_client(slow_handler, api_key="sk-cancel")
    t1 = threading.Thread(target=lambda: client1._build_body([_video_user_msg(uri)]))
    t1.start()
    assert started.wait(timeout=3)

    # Second thread waits on per-key inflight lock -> cancelling token must interrupt promptly
    token = CancellationToken()
    client2 = _make_client(slow_handler, api_key="sk-cancel")
    raised: List[BaseException] = []

    def _waiter():
        with bind_llm_cancellation_token(token):
            try:
                client2.generate([_video_user_msg(uri)])
            except BaseException as exc:  # noqa: BLE001
                raised.append(exc)

    t2 = threading.Thread(target=_waiter)
    t2.start()
    time.sleep(0.1)
    token.cancel(interrupted_by="user_stop")
    t2.join(timeout=3)
    release.set()
    t1.join(timeout=3)

    assert len(raised) == 1
    assert isinstance(raised[0], ExecutionCancelledException)


# ---------------------------------------------------------------------------
# 3. Stale file_id Recovery (Precision, CAS Invalidation, Single Retry Cap)
# ---------------------------------------------------------------------------

def test_stale_file_id_recovers_once_on_404_or_400_and_caps_at_one_retry(tmp_path):
    _p, uri = _make_video(tmp_path, "stale.mp4")
    file_seq = iter(["file-stale1", "file-fresh2", "file-never3"])
    response_attempts: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": next(file_seq), "expires_at": int(time.time()) + 86400})
        body = json.loads(request.read().decode("utf-8"))
        fid = body["input"][0]["content"][1]["file_id"]
        response_attempts.append(fid)
        if fid == "file-stale1":
            return httpx.Response(404, json={"error": {"message": "No such File object: file-stale1"}})
        return httpx.Response(200, content=_completed_sse("復旧成功！"))

    client = _make_client(handler)
    assert client.generate([_video_user_msg(uri)]) == "復旧成功！"
    assert response_attempts == ["file-stale1", "file-fresh2"]

    # Also verify streaming path + single-retry cap when second attempt also fails
    _p2, uri2 = _make_video(tmp_path, "always_gone.mp4", b"\x00\x00\x00\x18ftypmp42_gone")
    seq2 = iter(["file-gone1", "file-gone2"])
    stream_attempts: List[str] = []

    def always_404_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": next(seq2), "expires_at": int(time.time()) + 86400})
        body = json.loads(request.read().decode("utf-8"))
        fid = body["input"][0]["content"][1]["file_id"]
        stream_attempts.append(fid)
        return httpx.Response(400, json={"error": {"code": "file_not_found", "message": f"File {fid} not found"}})

    client_stream = _make_client(always_404_handler)
    with pytest.raises(InvalidRequestError):
        list(client_stream.generate_stream([_video_user_msg(uri2)]))
    assert stream_attempts == ["file-gone1", "file-gone2"]


def test_stale_recovery_falls_back_to_summary_if_reupload_fails(tmp_path):
    _p, uri = _make_video(tmp_path, "reupload_fail.mp4")
    upload_calls = {"n": 0}
    seen_bodies: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            upload_calls["n"] += 1
            if upload_calls["n"] == 1:
                return httpx.Response(200, json={"id": "file-exp1", "expires_at": int(time.time()) + 86400})
            return httpx.Response(413, json={"error": {"message": "File too large"}})
        body = json.loads(request.read().decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(404, json={"error": {"message": "No such File object: file-exp1"}})
        return httpx.Response(200, content=_completed_sse("要約で返答"))

    client = _make_client(handler)
    with patch("llm_clients.openai_message_preparer.video_summary_note", return_value="[動画: summary fallback]"):
        out = client.generate([_video_user_msg(uri)])
    assert out == "要約で返答"
    assert len(seen_bodies) == 2
    assert "tools" not in seen_bodies[1]
    assert any("[動画: summary fallback]" in p.get("text", "") for p in seen_bodies[1]["input"][0]["content"])


@pytest.mark.parametrize(
    "status,error_json,expected_exc",
    [
        (404, {"error": {"code": "model_not_found", "message": "The model gpt-6.3-astra does not exist"}}, ModelNotFoundError),
        (400, {"error": {"code": "invalid_request_error", "message": "File file-ok1 uses an unsupported video codec"}}, InvalidRequestError),
        (400, {"error": {"code": "invalid_file", "message": "File file-ok1 uses an unsupported video codec"}}, InvalidRequestError),
        (400, {"error": {"code": "invalid_file", "param": "input.0.content.1.file_id", "message": "File file-ok1 exceeds max duration"}}, InvalidRequestError),
        (400, {"error": {"code": "invalid_request_error", "param": "input.0.content.1.file_id", "message": "File file-ok1 has 0 frames"}}, InvalidRequestError),
        (404, {"error": {"code": "not_found", "message": "Vector store vs_123 for file_search not found"}}, ModelNotFoundError),
        (404, {"error": {"code": "not_found", "message": "User profile does not exist"}}, ModelNotFoundError),
        (400, {"error": {"code": "invalid_request_error", "message": "Invalid response_format schema"}}, InvalidRequestError),
    ],
)
def test_non_stale_400_or_404_never_triggers_reupload(tmp_path, status, error_json, expected_exc):
    _p, uri = _make_video(tmp_path, "no_false_retry.mp4")
    uploads = {"n": 0}
    responses_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            uploads["n"] += 1
            return httpx.Response(200, json={"id": "file-ok1", "expires_at": int(time.time()) + 86400})
        responses_calls["n"] += 1
        return httpx.Response(status, json=error_json)

    client = _make_client(handler)
    with pytest.raises(expected_exc):
        client.generate([_video_user_msg(uri)])
    assert uploads["n"] == 1
    assert responses_calls["n"] == 1


def test_stale_file_id_boundary_match_only_invalidates_exact_id(tmp_path):
    _p1, uri1 = _make_video(tmp_path, "clip1.mp4", b"\x00\x00\x00\x18ftypmp42_clip1")
    _p2, uri2 = _make_video(tmp_path, "clip10.mp4", b"\x00\x00\x00\x18ftypmp42_clip10")
    upload_ids = iter(["file-1", "file-10", "file-10-fresh"])
    uploaded_count = {"n": 0}
    seen_pairs: List[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            uploaded_count["n"] += 1
            return httpx.Response(200, json={"id": next(upload_ids), "expires_at": int(time.time()) + 86400})
        body = json.loads(request.read().decode("utf-8"))
        f1 = body["input"][0]["content"][1]["file_id"]
        f2 = body["input"][1]["content"][1]["file_id"]
        seen_pairs.append((f1, f2))
        if f2 == "file-10":
            return httpx.Response(404, json={"error": {"message": "No such File object: file-10"}})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    assert client.generate([_video_user_msg(uri1, "v1"), _video_user_msg(uri2, "v10")]) == "ok"
    # Only file-10 should have been invalidated and re-uploaded; file-1 stayed cached!
    assert uploaded_count["n"] == 3
    assert seen_pairs == [("file-1", "file-10"), ("file-1", "file-10-fresh")]


def test_multi_video_retry_failure_cleans_second_stale_id_without_extra_retry(tmp_path):
    _p1, uri1 = _make_video(tmp_path, "m1.mp4", b"\x00\x00\x00\x18ftypmp42_m1")
    _p2, uri2 = _make_video(tmp_path, "m2.mp4", b"\x00\x00\x00\x18ftypmp42_m2")
    upload_ids = iter(["file-m1-old", "file-m2-old", "file-m1-new"])
    resp_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": next(upload_ids), "expires_at": int(time.time()) + 86400})
        resp_calls["n"] += 1
        if resp_calls["n"] == 1:
            return httpx.Response(404, json={"error": {"message": "No such File object: file-m1-old"}})
        return httpx.Response(404, json={"error": {"message": "No such File object: file-m2-old"}})

    client = _make_client(handler)
    with pytest.raises(ModelNotFoundError):
        client.generate([_video_user_msg(uri1, "v1"), _video_user_msg(uri2, "v2")])
    assert resp_calls["n"] == 2
    saved = json.loads((tmp_path / "cache" / "openai_files.json").read_text(encoding="utf-8"))
    remaining_ids = {v["file_id"] for v in saved["entries"].values()}
    assert "file-m1-new" in remaining_ids
    assert "file-m2-old" not in remaining_ids


def test_cas_invalidation_preserves_newer_file_id(tmp_path):
    cache = openai_files.get_default_file_cache()
    key = cache.make_key("https://api.openai.com/v1", "fp1", "sha1")
    cache.put(key, file_id="file-new2", expires_at=int(time.time()) + 86400, size_bytes=10, mime_type="video/mp4")

    # Attempting to invalidate with old expected_file_id must NOT delete newer entry
    assert cache.invalidate(key, expected_file_id="file-old1") is False
    ref = cache.get(key)
    assert ref is not None and ref.file_id == "file-new2"

    assert cache.invalidate(key, expected_file_id="file-new2") is True
    assert cache.get(key) is None


# ---------------------------------------------------------------------------
# 4. Delete API, Path Traversal Guard, Size/MIME Validation & Hard-Stop Errors
# ---------------------------------------------------------------------------

def test_delete_uploaded_file_clears_cache_and_rejects_traversal(tmp_path):
    _p, uri = _make_video(tmp_path, "del.mp4")
    deleted_paths: List[str] = []
    upload_seq = iter(["file-del1", "file-del2"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": next(upload_seq), "expires_at": int(time.time()) + 86400})
        if request.method == "DELETE":
            deleted_paths.append(request.url.path)
            if request.url.path.endswith("file-del1"):
                return httpx.Response(200, json={"id": "file-del1", "deleted": True})
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    body1 = client._build_body([_video_user_msg(uri)])
    assert body1["input"][0]["content"][1]["file_id"] == "file-del1"

    # Path traversal / invalid IDs rejected before any HTTP call
    assert client.delete_uploaded_file("../responses") is False
    assert client.delete_uploaded_file("bad_id") is False
    assert deleted_paths == []

    # Valid delete cleans up cache (200 and 404 both succeed)
    assert client.delete_uploaded_file("file-del1") is True
    assert client.delete_uploaded_file("file-alreadygone") is True
    assert deleted_paths == ["/v1/files/file-del1", "/v1/files/file-alreadygone"]

    # Confirm cache entry for file-del1 was evicted (re-uploads on next build)
    saved = json.loads((tmp_path / "cache" / "openai_files.json").read_text(encoding="utf-8"))
    assert all(v.get("file_id") != "file-del1" for v in saved["entries"].values())
    body2 = client._build_body([_video_user_msg(uri)])
    assert body2["input"][0]["content"][1]["file_id"] == "file-del2"


def test_file_preflight_rejection_and_upload_error_fallback_to_summary(tmp_path, monkeypatch):
    # 1. Oversized file (> MAX_OPENAI_FILE_BYTES)
    monkeypatch.setattr(openai_files, "MAX_OPENAI_FILE_BYTES", 32)
    _p_big, uri_big = _make_video(tmp_path, "big.mp4", b"\x00\x00\x00\x18ftypmp42" + b"X" * 64)
    # 2. Fake PDF disguised as .mp4
    _p_pdf, uri_pdf = _make_video(tmp_path, "doc.mp4", b"%PDF-1.7 fake content")
    # 3. Empty file
    _p_empty, uri_empty = _make_video(tmp_path, "empty.mp4", b"")
    # 4. Small valid video whose upload returns status="error"
    _p_err, uri_err = _make_video(tmp_path, "srv_err.mp4", b"\x00\x00\x00\x18ftypmp42")

    uploads = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            uploads["n"] += 1
            return httpx.Response(200, json={"id": "file-bad1", "status": "error", "status_details": "broken"})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    with patch("llm_clients.openai_message_preparer.video_summary_note", side_effect=lambda p, m, u, **kw: f"[動画要約:{u}]"):
        body = client._build_body([
            _video_user_msg(uri_big, "big"),
            _video_user_msg(uri_pdf, "pdf"),
            _video_user_msg(uri_empty, "empty"),
            _video_user_msg(uri_err, "err"),
        ])

    # Only srv_err.mp4 even reached POST /files; all 4 fell back to textual summary
    assert uploads["n"] == 1
    assert "tools" not in body
    for item in body["input"]:
        assert all(p.get("type") != "input_video_reference" for p in item["content"])
        assert any("[動画要約:" in p.get("text", "") for p in item["content"])


@pytest.mark.parametrize(
    "status,err_json,expected_exc",
    [
        (401, {"error": {"message": "Invalid API key sk-video-secret-9999"}}, AuthenticationError),
        (403, {"error": {"message": "Forbidden"}}, AuthenticationError),
        (403, {"error": {"message": "Project spend limit reached"}}, PaymentError),
        (402, {"error": {"message": "Payment required"}}, PaymentError),
        (429, {"error": {"type": "insufficient_quota", "message": "Billing quota exceeded"}}, PaymentError),
    ],
)
def test_upload_auth_and_payment_errors_propagate_immediately_and_redact_key(
    tmp_path, status, err_json, expected_exc,
):
    _p, uri = _make_video(tmp_path, "hardstop.mp4")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(status, json=err_json)

    client = _make_client(handler)
    with pytest.raises(expected_exc) as exc_info:
        client.generate([_video_user_msg(uri)])
    assert attempts["n"] == 1
    assert "sk-video-secret-9999" not in str(exc_info.value)


def test_400_echoing_billing_filename_falls_back_to_summary_not_payment_error(tmp_path):
    _p, uri = _make_video(tmp_path, "billing_demo.mp4")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(400, json={"error": {"message": "Unsupported file billing_demo.mp4"}})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    with patch("llm_clients.openai_message_preparer.video_summary_note", return_value="[動画: billing fallback]"):
        body = client._build_body([_video_user_msg(uri)])
    assert "tools" not in body
    assert any("[動画: billing fallback]" in p.get("text", "") for p in body["input"][0]["content"])


# ---------------------------------------------------------------------------
# 5. Tool Conflict Fail-Closed Allowlist, Sluice Coexistence, Non-User & Notice
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "extra_tools,force_choice",
    [
        ([{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {}}}}], None),
        ([{"type": "custom", "name": "my_custom"}], None),
        ([{"type": "namespace", "name": "ns", "tools": []}], None),
        ([{"type": "mcp", "server_label": "srv", "server_url": "https://example.com"}], None),
        ([{"type": "apply_patch"}], None),
        ([{"type": "shell"}], None),
        ([{"type": "video_read", "execution": "client"}], None),
        ([{"type": "tool_search", "execution": "client"}], None),
        ([{"type": "unknown_future_client_tool"}], None),
        ([{"type": "web_search"}], "none"),
        ([{"type": "web_search"}], {"type": "video_read", "execution": "client"}),
        ([{"type": "web_search"}], {"type": "allowed_tools", "mode": "none", "tools": [{"type": "video_read", "execution": "server"}]}),
        ([{"type": "web_search"}], {"type": "allowed_tools", "mode": "auto", "tools": [{"type": "video_read", "execution": "client"}]}),
    ],
)
def test_non_hosted_tools_or_blocking_tool_choice_skip_upload_and_video_read(
    tmp_path, extra_tools, force_choice,
):
    _p, uri = _make_video(tmp_path, "conflict.mp4")
    uploads = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            uploads["n"] += 1
            return httpx.Response(200, json={"id": "file-shouldnot", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    with patch("llm_clients.openai_message_preparer.video_summary_note", return_value="[動画: fallback]"):
        body = client._build_body(
            [_video_user_msg(uri)],
            tools=extra_tools,
            force_tool_choice=force_choice,
        )

    assert uploads["n"] == 0
    assert all(p.get("type") != "input_video_reference" for p in body["input"][0]["content"])
    assert any("[動画: fallback]" in p.get("text", "") for p in body["input"][0]["content"])
    assert not any(
        isinstance(t, dict) and t.get("type") == "video_read" and t.get("execution") == "server"
        for t in (body.get("tools") or [])
    )


def test_prebuilt_input_video_reference_does_not_inject_video_read_when_disallowed():
    prebuilt_msg = {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "look"},
            {"type": "input_video_reference", "execution": "server", "file_id": "file-prebuilt1"},
        ],
    }
    fn_tools = [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}]
    client = _make_client(lambda req: httpx.Response(200, content=_completed_sse("ok")), supports_video=True)
    body_fn = client._build_body([prebuilt_msg], tools=fn_tools)
    assert all(t.get("type") != "video_read" for t in (body_fn.get("tools") or []))

    client_no_vid = _make_client(lambda req: httpx.Response(200, content=_completed_sse("ok")), supports_video=False)
    body_no_vid = client_no_vid._build_body([prebuilt_msg])
    assert "tools" not in body_no_vid


def test_request_kwargs_hosted_tools_not_mutated_and_video_read_deduped(tmp_path):
    _p, uri = _make_video(tmp_path, "hosted_cfg.mp4")
    original_cfg_tools = [{"type": "web_search"}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-h1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler, request_kwargs={"tools": original_cfg_tools})
    body = client._build_body([_video_user_msg(uri)])
    assert original_cfg_tools == [{"type": "web_search"}]  # never mutated!
    assert body["tools"] == [
        {"type": "web_search"},
        {"type": "video_read", "execution": "server"},
    ]

    # When request_kwargs already supplies server video_read, do not duplicate it
    client_dedup = _make_client(handler, request_kwargs={"tools": [{"type": "video_read", "execution": "server"}]})
    body_dedup = client_dedup._build_body([_video_user_msg(uri)])
    assert body_dedup["tools"] == [{"type": "video_read", "execution": "server"}]

    # When request_kwargs has tools=None and no video is present, never emit "tools": null
    client_null = _make_client(handler, request_kwargs={"tools": None})
    body_null = client_null._build_body([{"role": "user", "content": "テキストだけ"}])
    assert "tools" not in body_null


def test_sluice_structured_output_coexists_with_server_video_read(tmp_path):
    _p, uri = _make_video(tmp_path, "sluice.mp4")
    captured: Dict[str, Any] = {}
    schema = {
        "title": "SluiceExtraction",
        "type": "object",
        "properties": {"reflection": {"type": "string"}},
        "required": ["reflection"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-sluice1", "expires_at": int(time.time()) + 86400})
        captured["body"] = json.loads(request.read().decode("utf-8"))
        return httpx.Response(200, content=_completed_sse('{"reflection": "動画の記憶を抽出した"}'))

    client = _make_client(handler)
    parsed = client.generate(
        [
            _head_msg("Persona Head"),
            _video_user_msg(uri, "これ見て"),
            {"role": "assistant", "content": "見たよ！"},
            {"role": "user", "content": "抽出してください"},
        ],
        response_schema=schema,
        max_output_tokens=4096,
    )

    assert parsed == {"reflection": "動画の記憶を抽出した"}
    assert client.consume_tool_detection() is None  # auto video_read never pollutes tool detection
    body = captured["body"]
    assert body["tools"] == [{"type": "video_read", "execution": "server"}]
    assert "tool_choice" not in body
    assert "parallel_tool_calls" not in body
    assert body["max_output_tokens"] == 4096
    assert "format" not in (body.get("text") or {})
    # configuration_update sits immediately before the trailing user prompt
    assert body["input"][-2]["type"] == "configuration_update"
    assert body["input"][-2]["text"]["format"]["type"] == "json_schema"
    assert body["input"][-1]["role"] == "user"
    # Video reference preserved in history with same file_id
    assert any(
        p == {"type": "input_video_reference", "execution": "server", "file_id": "file-sluice1"}
        for p in body["input"][1]["content"]
    )


def test_non_user_video_never_uploads_and_tagged_system_notice_keeps_invariant_6(tmp_path):
    _p_asst, uri_asst = _make_video(tmp_path, "asst.mp4", b"\x00\x00\x00\x18ftypmp42_asst")
    _p_notice, uri_notice = _make_video(tmp_path, "notice.mp4", b"\x00\x00\x00\x18ftypmp42_notice")
    uploaded_names: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            raw = request.read()
            uploaded_names.append("notice.mp4" if b"notice.mp4" in raw else "other")
            return httpx.Response(200, json={"id": "file-notice1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    messages = [
        _head_msg("Head", passphrase="PassNotice9999"),
        {
            "role": "assistant",
            "content": "助手動画",
            "metadata": {"media": [{"type": "video", "mime_type": "video/mp4", "uri": uri_asst}]},
        },
        {
            "role": "system",
            "content": f"{SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER} 監視カメラ映像が届いた",
            "metadata": {
                SYSTEM_NOTICE_KEY: True,
                "media": [{"type": "video", "mime_type": "video/mp4", "uri": uri_notice, "summary": "玄関映像"}],
            },
        },
    ]
    with patch("llm_clients.openai_message_preparer.video_summary_note", return_value="[動画: assistant note]"):
        body = client._build_body(messages)

    # Assistant video must NOT be uploaded; notice video (tagged user message) IS uploaded
    assert uploaded_names == ["notice.mp4"]
    asst_item = body["input"][1]
    assert asst_item["role"] == "assistant"
    assert "[動画: assistant note]" in asst_item["content"][0]["text"]

    notice_item = body["input"][2]
    assert notice_item["role"] == "user"
    assert '<system pass="PassNotice9999">' in notice_item["content"][0]["text"]
    assert "玄関映像" in notice_item["content"][0]["text"]
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-notice1"} in notice_item["content"]


# ---------------------------------------------------------------------------
# 6. SSE Server-Side Video Tool Events + Phase Separation Non-Interference
# ---------------------------------------------------------------------------

def test_sse_server_video_tool_items_do_not_interfere_with_phases_or_tool_detection(tmp_path):
    _p, uri = _make_video(tmp_path, "stream_phases.mp4")
    sse_events = [
        {"type": "response.output_item.added", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "m1", "delta": "動画を確認してみるね。"},
        {"type": "response.output_text.done", "item_id": "m1", "text": "動画を確認してみるね。"},
        {"type": "response.output_item.done", "item": {"id": "m1", "type": "message", "phase": "commentary"}},
        {
            "type": "response.output_item.added",
            "item": {"id": "vmc_1", "type": "video_metadata_call", "call_id": "call_vm1", "execution": "server", "file_id": "file-sp1"},
        },
        {
            "type": "response.output_item.done",
            "item": {"id": "vmco_1", "type": "video_metadata_call_output", "call_id": "call_vm1", "execution": "server", "output": {"duration_seconds": 12}},
        },
        {
            "type": "response.output_item.added",
            "item": {"id": "vrc_1", "type": "video_read_call", "call_id": "call_vr1", "execution": "server", "file_id": "file-sp1", "start_seconds": 0, "end_seconds": 5},
        },
        {
            "type": "response.output_item.done",
            "item": {"id": "vrco_1", "type": "video_read_call_output", "call_id": "call_vr1", "execution": "server", "output": {"frames": []}},
        },
        {"type": "response.output_item.added", "item": {"id": "m2", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "m2", "delta": "0:03に猫がジャンプしたよ！"},
        {"type": "response.output_text.done", "item_id": "m2", "text": "0:03に猫がジャンプしたよ！"},
        {"type": "response.output_item.done", "item": {"id": "m2", "type": "message", "phase": "final_answer"}},
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [
                    {"id": "m1", "type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "動画を確認してみるね。"}]},
                    {"id": "vrc_1", "type": "video_read_call", "call_id": "call_vr1", "execution": "server", "status": "completed"},
                    {"id": "vrco_1", "type": "video_read_call_output", "call_id": "call_vr1", "execution": "server", "status": "completed", "output": {"frames": []}},
                    {"id": "m2", "type": "message", "phase": "final_answer", "content": [{"type": "output_text", "text": "0:03に猫がジャンプしたよ！"}]},
                ],
                "usage": {
                    "input_tokens": 2500,
                    "output_tokens": 45,
                    "input_tokens_details": {"cached_tokens": 500, "cache_write_tokens": 1000},
                },
            },
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-sp1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_sse_bytes(sse_events))

    client = _make_client(handler)
    chunks = list(client.generate_stream([_head_msg(), _video_user_msg(uri)]))

    assert chunks == [
        {"type": "phase", "phase": "commentary"},
        "動画を確認してみるね。",
        {"type": "phase", "phase": "final_answer"},
        "\n",
        "0:03に猫がジャンプしたよ！",
    ]
    assert client.consume_output_phases() == [
        {"phase": "commentary", "text": "動画を確認してみるね。"},
        {"phase": "final_answer", "text": "0:03に猫がジャンプしたよ！"},
    ]
    assert client.consume_tool_detection() is None

    usage = client.consume_usage()
    assert usage is not None
    assert usage.input_tokens == 2500
    assert usage.output_tokens == 45
    assert usage.cached_tokens == 500
    assert usage.cache_write_tokens == 1000


# ---------------------------------------------------------------------------
# 7. Duplicate Video Selector Deduplication (Keep-First & Wire Defense)
# ---------------------------------------------------------------------------

def _all_video_ref_parts(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    refs: List[Dict[str, Any]] = []
    for item in body.get("input") or []:
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            continue
        for part in item["content"]:
            if isinstance(part, dict) and part.get("type") == "input_video_reference":
                refs.append(part)
    return refs


def test_duplicate_video_in_user_and_tagged_room_state_notice_keeps_first_and_invariant_6(tmp_path):
    """Sophie live scenario: user video attachment + later room_state tagged notice with same file."""
    _p, uri = _make_video(tmp_path, "walk.mp4", b"\x00\x00\x00\x18ftypmp42_sophie_walk")
    uploads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/v1/files":
            uploads += 1
            return httpx.Response(200, json={"id": "file-sophie1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    messages = [
        _head_msg("Head", passphrase="PassRoom7777"),
        _video_user_msg(uri, text="見て見て！！歩いた！！！"),
        {
            "role": "system",
            "content": f"{SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER} # 部屋の様子\n[item:488] walk.mp4",
            "metadata": {
                SYSTEM_NOTICE_KEY: True,
                "media": [{"type": "video", "mime_type": "video/mp4", "uri": uri, "summary": "歩く動画"}],
            },
        },
    ]
    with patch("llm_clients.openai_message_preparer.video_summary_note") as summary_mock:
        body = client._build_body(messages)

    assert uploads == 1
    assert summary_mock.call_count == 0
    assert body["tools"] == [{"type": "video_read", "execution": "server"}]
    assert _all_video_ref_parts(body) == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-sophie1"},
    ]
    # 1st occurrence (user turn) keeps input_video_reference (prompt cache prefix preserved)
    user_item = body["input"][1]
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-sophie1"} in user_item["content"]
    # 2nd occurrence (tagged room_state notice) preserves invariant 6 fixed text and omits duplicate ref
    notice_item = body["input"][2]
    assert notice_item["role"] == "user"
    assert len(notice_item["content"]) == 1
    assert notice_item["content"][0]["type"] == "input_text"
    assert '<system pass="PassRoom7777">' in notice_item["content"][0]["text"]
    assert "歩く動画" in notice_item["content"][0]["text"]


def test_duplicate_video_across_user_turns_same_message_and_same_sha256_skips_summary_llm(tmp_path):
    """Duplicates in one message, later user turns, and distinct paths with same SHA-256."""
    payload = b"\x00\x00\x00\x18ftypmp42_identical_bytes"
    _p1, uri1 = _make_video(tmp_path, "clip_a.mp4", payload)
    _p2, uri2 = _make_video(tmp_path, "clip_SecretPass42.mp4", payload)
    uploads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/v1/files":
            uploads += 1
            return httpx.Response(200, json={"id": "file-dup1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    messages = [
        _head_msg("Head", passphrase="SecretPass42"),
        {
            "role": "user",
            "content": "同じ動画を2回貼ったよ",
            "metadata": {
                "media": [
                    {"type": "video", "mime_type": "video/mp4", "uri": uri1},
                    {"type": "video", "mime_type": "video/mp4", "uri": uri1},
                ],
            },
        },
        {"role": "assistant", "content": "確認したよ"},
        _video_user_msg(uri1, text="もう一回同じの"),
        _video_user_msg(uri2, text="別ファイルだけど中身同一"),
    ]
    with patch("llm_clients.openai_message_preparer.video_summary_note") as summary_mock:
        body = client._build_body(messages)

    assert uploads == 1
    assert summary_mock.call_count == 0
    assert _all_video_ref_parts(body) == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-dup1"},
    ]
    # 1st user message: text + 1st input_video_reference + 2nd duplicate text note
    first_parts = body["input"][1]["content"]
    assert first_parts[1] == {"type": "input_video_reference", "execution": "server", "file_id": "file-dup1"}
    assert first_parts[2] == {
        "type": "input_text",
        "text": f"[動画: {uri1} (既出の動画参照: file-dup1)]",
    }
    # 2nd user message: text + duplicate text note
    second_parts = body["input"][3]["content"]
    assert second_parts[1] == {
        "type": "input_text",
        "text": f"[動画: {uri1} (既出の動画参照: file-dup1)]",
    }
    # 3rd user message (same SHA-256, URI contains passphrase): passphrase redacted in duplicate note
    third_parts = body["input"][4]["content"]
    assert third_parts[1]["type"] == "input_text"
    assert "SecretPass42" not in third_parts[1]["text"]
    assert "(既出の動画参照: file-dup1)" in third_parts[1]["text"]


def test_evicting_first_video_message_promotes_second_via_cache_without_reupload(tmp_path):
    """After Metabolism evicts the first message, the later notice promotes to input_video_reference."""
    _p, uri = _make_video(tmp_path, "promote.mp4", b"\x00\x00\x00\x18ftypmp42_promote")
    uploads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/v1/files":
            uploads += 1
            return httpx.Response(200, json={"id": "file-evict1", "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    head = _head_msg("Head", passphrase="PassEvict123")
    msg1 = _video_user_msg(uri, text="最初の添付")
    notice2 = {
        "role": "system",
        "content": f"{SYSTEM_NOTICE_PASSPHRASE_PLACEHOLDER} 部屋の様子",
        "metadata": {
            SYSTEM_NOTICE_KEY: True,
            "media": [{"type": "video", "mime_type": "video/mp4", "uri": uri}],
        },
    }

    body_before = client._build_body([head, msg1, notice2])
    assert uploads == 1
    assert len(_all_video_ref_parts(body_before)) == 1
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-evict1"} in body_before["input"][1]["content"]
    assert len(body_before["input"][2]["content"]) == 1

    # Evict msg1 -> notice2 becomes first occurrence and reuses cached file_id without re-uploading
    body_after = client._build_body([head, notice2])
    assert uploads == 1
    assert _all_video_ref_parts(body_after) == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-evict1"},
    ]
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-evict1"} in body_after["input"][1]["content"]


def test_stale_file_recovery_with_duplicate_videos_reuploads_once_and_deduplicates_retry(tmp_path):
    """Stale 404 recovery invalidates once, re-uploads once, and deduplicates the retry request."""
    _p, uri = _make_video(tmp_path, "recover_dup.mp4", b"\x00\x00\x00\x18ftypmp42_recover_dup")
    upload_ids = iter(["file-stale1", "file-fresh2"])
    uploads = 0
    response_bodies: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/v1/files":
            uploads += 1
            return httpx.Response(200, json={"id": next(upload_ids), "expires_at": int(time.time()) + 86400})
        req_body = json.loads(request.read().decode("utf-8"))
        response_bodies.append(req_body)
        if len(response_bodies) == 1:
            return httpx.Response(
                404,
                json={"error": {"code": "file_not_found", "message": "No such file: file-stale1"}},
            )
        return httpx.Response(200, content=_completed_sse("recovered ok"))

    client = _make_client(handler)
    messages = [
        _head_msg(),
        _video_user_msg(uri, text="1回目"),
        _video_user_msg(uri, text="2回目"),
    ]
    out = client.generate(messages)

    assert out == "recovered ok"
    assert uploads == 2
    assert len(response_bodies) == 2
    assert _all_video_ref_parts(response_bodies[0]) == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-stale1"},
    ]
    assert _all_video_ref_parts(response_bodies[1]) == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-fresh2"},
    ]
    assert "(既出の動画参照: file-fresh2)" in response_bodies[1]["input"][2]["content"][1]["text"]


def test_wire_dedup_prebuilt_server_client_whitespace_and_mixed_with_attachments(tmp_path):
    """Wire defense-in-depth trims selectors, deduplicates server/client raw parts, and handles mixed/non-user/disallowed cases."""
    from llm_clients.openai_responses_wire import build_responses_input

    # 1. Raw server + client duplicate selectors with whitespace (no mutation of caller dicts)
    raw_server_1 = {"type": "input_video_reference", "execution": "server", "file_id": " file-raw1 "}
    raw_server_2 = {"type": "input_video_reference", "execution": "server", "file_id": "file-raw1"}
    raw_client_1 = {"type": "input_video_reference", "execution": "client", "video_id": " vid-raw1 "}
    raw_client_2 = {"type": "input_video_reference", "execution": "client", "video_id": "vid-raw1"}
    raw_msgs = [
        {"role": "user", "content": [raw_server_1, raw_client_1, {"type": "text", "text": "first"}]},
        {"role": "user", "content": [raw_server_2]},  # becomes empty -> fallback input_text ""
        {"role": "user", "content": [raw_client_2, {"type": "text", "text": "third"}]},
    ]
    _instr, items = build_responses_input(
        raw_msgs, passphrase="", system_placement="developer", log=logging.getLogger("test"),
    )
    assert raw_server_1["file_id"] == " file-raw1 "  # caller dict not mutated
    assert raw_client_1["video_id"] == " vid-raw1 "
    assert items[0]["content"] == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-raw1"},
        {"type": "input_video_reference", "execution": "client", "video_id": "vid-raw1"},
        {"type": "input_text", "text": "first"},
    ]
    assert items[1]["content"] == [{"type": "input_text", "text": ""}]
    assert items[2]["content"] == [{"type": "input_text", "text": "third"}]

    # 2. Mix of pre-built input_video_reference + SAIVerse attachment resolving to same file_id,
    #    plus a dropped pre-built ref (same msg also has metadata image) that must NOT suppress later attachment,
    #    plus assistant message with same video that must NOT suppress later user attachment.
    _p_mix, uri_mix = _make_video(tmp_path, "mix.mp4", b"\x00\x00\x00\x18ftypmp42_mix")
    _p_drop, uri_drop = _make_video(tmp_path, "drop.mp4", b"\x00\x00\x00\x18ftypmp42_drop")
    img_path = tmp_path / "pic.png"
    img_path.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    img_uri = f"saiverse://image/{img_path.name}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/files":
            raw = request.read()
            fid = "file-mix1" if b"mix.mp4" in raw else "file-drop1"
            return httpx.Response(200, json={"id": fid, "expires_at": int(time.time()) + 86400})
        return httpx.Response(200, content=_completed_sse("ok"))

    client = _make_client(handler)
    mixed_messages = [
        _head_msg(),
        # Pre-built server ref retained on early-continue path -> must seed seen_video_file_ids
        {"role": "user", "content": [{"type": "input_video_reference", "execution": "server", "file_id": " file-mix1 "}]},
        # Pre-built server ref in a message WITH metadata.media image -> pre-built ref is dropped by content_to_text,
        # so it must NOT suppress the later attachment resolving to file-drop1
        {
            "role": "user",
            "content": [{"type": "input_video_reference", "execution": "server", "file_id": "file-drop1"}, {"type": "text", "text": "with img"}],
            "metadata": {"media": [{"type": "image", "mime_type": "image/png", "uri": img_uri, "path": str(img_path)}]},
        },
        # Assistant role with drop.mp4 -> must NOT upload or suppress later user drop.mp4
        {
            "role": "assistant",
            "content": "asst video",
            "metadata": {"media": [{"type": "video", "mime_type": "video/mp4", "uri": uri_drop}]},
        },
        # Later user attachment resolving to file-mix1 -> deduplicated against pre-built msg[1]
        _video_user_msg(uri_mix, text="same as prebuilt"),
        # Later user attachment resolving to file-drop1 -> NOT suppressed, emits input_video_reference
        _video_user_msg(uri_drop, text="must stay native"),
    ]
    with patch("llm_clients.openai_message_preparer.video_summary_note", return_value="[動画: asst]"):
        body = client._build_body(mixed_messages)

    assert _all_video_ref_parts(body) == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-mix1"},
        {"type": "input_video_reference", "execution": "server", "file_id": "file-drop1"},
    ]
    assert "(既出の動画参照: file-mix1)" in body["input"][4]["content"][1]["text"]
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-drop1"} in body["input"][5]["content"]

    # 3. allow_server_video=False (function tool present) still falls back to _note_for_video without uploading
    uploads_disallowed = 0

    def handler_disallowed(request: httpx.Request) -> httpx.Response:
        nonlocal uploads_disallowed
        if request.url.path == "/v1/files":
            uploads_disallowed += 1
        return httpx.Response(200, content=_completed_sse("ok"))

    client_disallowed = _make_client(handler_disallowed)
    with patch("llm_clients.openai_message_preparer.video_summary_note", return_value="[動画: fallback]") as fb_mock:
        body_disallowed = client_disallowed._build_body(
            [_head_msg(), _video_user_msg(uri_mix, text="t1"), _video_user_msg(uri_mix, text="t2")],
            tools=[{"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}],
        )
    assert uploads_disallowed == 0
    assert fb_mock.call_count == 2
    assert _all_video_ref_parts(body_disallowed) == []


def test_standalone_dedup_empty_text_null_uri_and_untagged_notice(tmp_path):
    """Standalone build_message_content_with_attachments / user_content_to_responses_parts, empty text + uri=None, and untagged notice."""
    from llm_clients.openai_message_preparer import build_message_content_with_attachments
    from llm_clients.openai_responses_wire import user_content_to_responses_parts

    p, _uri = _make_video(tmp_path, "null_uri.mp4", b"\x00\x00\x00\x18ftypmp42_null_uri")
    att_null_uri = {"path": str(p), "mime_type": "video/mp4", "uri": None}

    # 1. Standalone build_message_content_with_attachments (no seen_video_file_ids passed):
    #    empty text + uri=None + duplicate video -> falls back to path (never "None"), zero summary LLM
    with patch("llm_clients.openai_message_preparer.video_summary_note") as summary_mock:
        parts = build_message_content_with_attachments(
            role="user",
            original_content="",
            attachments=[],
            supports_images=True,
            max_image_bytes=None,
            skip_summary=False,
            allowed_attachment_keys=None,
            message_index=0,
            video_attachments=[att_null_uri, att_null_uri],
            supports_video=True,
            video_part_style="responses",
            video_file_resolver=lambda _att: "file-standalone1",
        )
    assert summary_mock.call_count == 0
    assert parts == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-standalone1"},
        {"type": "text", "text": f"[動画: {p} (既出の動画参照: file-standalone1)]"},
    ]

    # 2. Untagged system notice (is_notice=True, notice_tagged=False) with duplicate video ->
    #    uses system_notice_media_note (no summary LLM call)
    notice_meta = {
        SYSTEM_NOTICE_KEY: True,
        "media": [{"type": "video", "mime_type": "video/mp4", "uri": "saiverse://video/untagged.mp4", "summary": "保存済み要約"}],
    }
    att_notice = {"path": str(p), "mime_type": "video/mp4", "uri": "saiverse://video/untagged.mp4"}
    with patch("llm_clients.openai_message_preparer.video_summary_note") as summary_mock:
        untagged_parts = build_message_content_with_attachments(
            role="user",
            original_content="通知本文",
            attachments=[],
            supports_images=True,
            max_image_bytes=None,
            skip_summary=False,
            allowed_attachment_keys=None,
            message_index=0,
            video_attachments=[att_notice, att_notice],
            supports_video=True,
            notice_metadata=notice_meta,
            notice_tagged=False,
            video_part_style="responses",
            video_file_resolver=lambda _att: "file-untagged1",
        )
    assert summary_mock.call_count == 0
    assert untagged_parts[1] == {"type": "input_video_reference", "execution": "server", "file_id": "file-untagged1"}
    assert untagged_parts[2]["type"] == "text"
    assert "保存済み要約" in untagged_parts[2]["text"]

    # 3. Standalone user_content_to_responses_parts (no seen_video_selectors passed) deduplicates within single content list
    wire_parts = user_content_to_responses_parts(
        [
            {"type": "input_video_reference", "execution": "server", "file_id": " file-solo1 "},
            {"type": "input_video_reference", "execution": "server", "file_id": "file-solo1"},
            {"type": "input_video_reference", "execution": "client", "video_id": " vid-solo1 "},
            {"type": "input_video_reference", "execution": "client", "video_id": "vid-solo1"},
        ],
        log=logging.getLogger("test"),
    )
    assert wire_parts == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-solo1"},
        {"type": "input_video_reference", "execution": "client", "video_id": "vid-solo1"},
    ]

