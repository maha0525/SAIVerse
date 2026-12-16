"""Tests for MP3 audio normalization, cached OGG->MP3 conversion, MIME serving, and OpenAI-compat audio/video."""
from __future__ import annotations

import base64
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import media as media_api
from llm_clients import factory
from llm_clients.openai import OpenAIClient
from llm_clients.openai_message_preparer import (
    _MAX_INLINE_MEDIA_B64_BYTES,
    prepare_openai_messages,
)
from sai_memory.memory.storage import (
    HEAD_MESSAGE_KEY,
    SYSTEM_NOTICE_KEY,
    SYSTEM_NOTICE_PASSPHRASE_KEY,
)
from saiverse.ffmpeg_runner import (
    convert_audio_to_mp3,
    is_ffmpeg_available,
    normalize_audio,
    normalize_video,
    run_ffmpeg,
)
from saiverse.logging_config import _sanitize_messages_for_log
from saiverse.media_utils import (
    audio_extension_for_mime,
    guess_audio_mime_type,
    load_audio_for_openai_compat,
    openai_audio_cache_path,
)


def _make_sample_wav(path: Path, duration_sec: float = 1.0) -> Path:
    rc, _out, err = run_ffmpeg(
        ["-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}", str(path)]
    )
    assert rc == 0, f"failed to synthesize sample wav: {err}"
    return path


def _make_sample_video(path: Path, duration_sec: float = 1.0) -> Path:
    rc, _out, err = run_ffmpeg(
        [
            "-y",
            "-f", "lavfi", "-i", f"color=c=blue:s=320x240:d={duration_sec}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}",
            "-c:v", "libx264", "-c:a", "aac", "-shortest",
            str(path),
        ]
    )
    assert rc == 0, f"failed to synthesize sample video: {err}"
    return path


class TestAudioMimeHelpers:
    def test_guess_audio_mime_type_covers_mp3_ogg_wav(self):
        assert guess_audio_mime_type("voice.mp3") == "audio/mpeg"
        assert guess_audio_mime_type(Path("dir/legacy.ogg")) == "audio/ogg"
        assert guess_audio_mime_type("clip.wav") == "audio/wav"
        assert guess_audio_mime_type("track.flac") == "audio/flac"
        assert guess_audio_mime_type("unknown.xyz", fallback="audio/mpeg") == "audio/mpeg"

    def test_audio_extension_for_mime(self):
        assert audio_extension_for_mime("audio/mpeg") == ".mp3"
        assert audio_extension_for_mime("audio/mp3") == ".mp3"
        assert audio_extension_for_mime("audio/ogg") == ".ogg"
        assert audio_extension_for_mime("audio/ogg; codecs=opus") == ".ogg"
        assert audio_extension_for_mime("audio/wav; rate=16000") == ".wav"


@pytest.mark.skipif(not is_ffmpeg_available(), reason="bundled ffmpeg not available")
class TestFfmpegNormalizationAndConversion:
    def test_normalize_audio_mp3_and_ogg(self, tmp_path):
        wav = _make_sample_wav(tmp_path / "src.wav")

        mp3_out = tmp_path / "out.mp3"
        ok, err = normalize_audio(wav, mp3_out, max_duration=300.0)
        assert ok, err
        assert mp3_out.stat().st_size > 0
        _, _, probe = run_ffmpeg(["-i", str(mp3_out)])
        assert "mp3" in probe.lower()

        ogg_out = tmp_path / "out.ogg"
        ok, err = normalize_audio(wav, ogg_out, max_duration=300.0)
        assert ok, err
        assert ogg_out.read_bytes()[:4] == b"OggS"

    def test_normalize_video_uses_aac_audio_track(self, tmp_path):
        src = _make_sample_video(tmp_path / "raw.mp4")
        out = tmp_path / "norm.mp4"
        ok, err = normalize_video(src, out, max_duration=90.0)
        assert ok, err
        assert out.stat().st_size > 0
        _, _, probe = run_ffmpeg(["-i", str(out)])
        stream_lines = "\n".join(line for line in probe.splitlines() if "Stream #" in line).lower()
        assert "h264" in stream_lines
        assert "aac" in stream_lines
        assert "opus" not in stream_lines

    def test_convert_audio_to_mp3_and_sidecar_cache_hit(self, tmp_path):
        wav = _make_sample_wav(tmp_path / "src.wav")
        ogg = tmp_path / "legacy.ogg"
        ok, err = normalize_audio(wav, ogg, max_duration=300.0)
        assert ok, err

        sidecar = openai_audio_cache_path(ogg)
        assert sidecar == tmp_path / "legacy.ogg.mp3"
        assert not sidecar.exists()

        # First load converts once and persists the sidecar atomically.
        first_bytes, first_fmt = load_audio_for_openai_compat(ogg, "audio/ogg")
        assert first_fmt == "mp3"
        assert first_bytes and len(first_bytes) > 0
        assert sidecar.exists()
        assert sidecar.read_bytes() == first_bytes

        # Second load hits the sidecar without re-invoking ffmpeg and returns identical bytes.
        with patch(
            "saiverse.ffmpeg_runner.convert_audio_to_mp3",
            side_effect=AssertionError("ffmpeg must not run on cache hit"),
        ):
            second_bytes, second_fmt = load_audio_for_openai_compat(ogg, "audio/ogg")
        assert second_fmt == "mp3"
        assert second_bytes == first_bytes

        # Updating source mtime invalidates stale sidecar and regenerates.
        time.sleep(0.02)
        ogg.write_bytes(ogg.read_bytes())
        called = []
        real_convert = convert_audio_to_mp3

        def _spy_convert(src, dst):
            called.append((src, dst))
            return real_convert(src, dst)

        with patch("saiverse.ffmpeg_runner.convert_audio_to_mp3", side_effect=_spy_convert):
            third_bytes, third_fmt = load_audio_for_openai_compat(ogg, "audio/ogg")
        assert third_fmt == "mp3"
        assert third_bytes
        assert len(called) == 1

    def test_concurrent_ogg_loads_convert_only_once(self, tmp_path):
        wav = _make_sample_wav(tmp_path / "src.wav")
        ogg = tmp_path / "concurrent.ogg"
        ok, err = normalize_audio(wav, ogg, max_duration=300.0)
        assert ok, err

        calls = []
        real_convert = convert_audio_to_mp3

        def _counting_convert(src, dst):
            calls.append(1)
            return real_convert(src, dst)

        results = []
        errors = []
        barrier = threading.Barrier(4)

        def _worker():
            try:
                barrier.wait(timeout=5)
                results.append(load_audio_for_openai_compat(ogg, "audio/ogg"))
            except Exception as exc:
                errors.append(exc)

        with patch("saiverse.ffmpeg_runner.convert_audio_to_mp3", side_effect=_counting_convert):
            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        assert not errors
        assert len(results) == 4
        assert len(calls) == 1
        first_data = results[0][0]
        assert all(data == first_data and fmt == "mp3" for data, fmt in results)

    def test_magic_mismatch_forces_conversion(self, tmp_path):
        wav = _make_sample_wav(tmp_path / "src.wav")
        ogg = tmp_path / "actual_ogg.ogg"
        ok, err = normalize_audio(wav, ogg, max_duration=300.0)
        assert ok, err

        # Disguise OGG bytes behind a .mp3 filename; magic check must catch OggS and convert.
        disguised = tmp_path / "disguised.mp3"
        disguised.write_bytes(ogg.read_bytes())

        data, fmt = load_audio_for_openai_compat(disguised, "audio/mpeg")
        assert fmt == "mp3"
        assert data and not data.startswith(b"OggS")
        assert openai_audio_cache_path(disguised).exists()

    def test_read_only_sidecar_dir_falls_back_to_temp_conversion(self, tmp_path):
        wav = _make_sample_wav(tmp_path / "src.wav")
        ogg = tmp_path / "readonly.ogg"
        ok, err = normalize_audio(wav, ogg, max_duration=300.0)
        assert ok, err

        with patch("tempfile.NamedTemporaryFile", side_effect=PermissionError("read-only dir")):
            data, fmt = load_audio_for_openai_compat(ogg, "audio/ogg")
        assert fmt == "mp3"
        assert data and len(data) > 0
        assert not openai_audio_cache_path(ogg).exists()


class TestDirectAudioAndFailureFallbacks:
    def test_direct_mp3_and_wav_skip_ffmpeg(self, tmp_path):
        mp3 = tmp_path / "clip.mp3"
        mp3.write_bytes(b"ID3" + b"\x00" * 32)
        wav = tmp_path / "clip.wav"
        wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

        with patch(
            "saiverse.ffmpeg_runner.convert_audio_to_mp3",
            side_effect=AssertionError("ffmpeg must not run for direct MP3/WAV"),
        ):
            assert load_audio_for_openai_compat(mp3, "audio/mpeg") == (mp3.read_bytes(), "mp3")
            assert load_audio_for_openai_compat(wav, "audio/wav") == (wav.read_bytes(), "wav")

    def test_ffmpeg_unavailable_returns_none(self, tmp_path):
        ogg = tmp_path / "voice.ogg"
        ogg.write_bytes(b"OggS" + b"\x00" * 32)
        with patch("saiverse.ffmpeg_runner.is_ffmpeg_available", return_value=False):
            assert load_audio_for_openai_compat(ogg, "audio/ogg") == (None, None)


class TestMediaRoutesAndHistoryServing:
    @pytest.mark.skipif(not is_ffmpeg_available(), reason="bundled ffmpeg not available")
    def test_upload_audio_saves_mp3_and_serves_both_mp3_and_legacy_ogg(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        wav = _make_sample_wav(tmp_path / "upload.wav")

        app = FastAPI()
        app.include_router(media_api.router, prefix="/api/media")
        with TestClient(app) as api:
            resp = api.post(
                "/api/media/upload-audio",
                files={"file": ("voice.wav", wav.read_bytes(), "audio/wav")},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["filename"].endswith(".mp3")
            assert body["mime_type"] == "audio/mpeg"

            served_mp3 = api.get(body["url"])
            assert served_mp3.status_code == 200
            assert served_mp3.headers["content-type"].startswith("audio/mpeg")

            # Legacy .ogg file still serves as audio/ogg.
            legacy_ogg = tmp_path / "audio" / "legacy_old.ogg"
            legacy_ogg.write_bytes(b"OggS" + b"\x00" * 32)
            served_ogg = api.get("/api/media/audio/legacy_old.ogg")
            assert served_ogg.status_code == 200
            assert served_ogg.headers["content-type"].startswith("audio/ogg")

    def test_store_audio_attachment_and_history_serialization(self, tmp_path, monkeypatch):
        from api.routes.chat import (
            AttachmentData,
            _store_audio_attachment,
            serialize_history_message,
        )

        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        att = AttachmentData(data="", filename="voice.wav", type="audio", mime_type="audio/wav")
        manager = MagicMock()
        manager.create_item_for_user.return_value = "item-audio-mp3"

        def _fake_normalize(src, dest, max_duration=300.0):
            dest.write_bytes(b"ID3mp3bytes")
            return True, ""

        with patch("saiverse.ffmpeg_runner.is_ffmpeg_available", return_value=True), \
             patch("saiverse.ffmpeg_runner.normalize_audio", side_effect=_fake_normalize):
            saved = _store_audio_attachment(b"wav", att, manager, "b1", sync_summary=False)

        assert saved["uri"].endswith(".mp3")
        assert saved["mime_type"] == "audio/mpeg"
        assert saved["path"].endswith(".mp3")

        # History serialization preserves mime_type or infers from extension when omitted.
        manager.user_display_name = "Tester"
        manager.state.user_avatar_data = None
        serialized_mp3 = serialize_history_message(
            manager,
            {
                "role": "user",
                "content": "hi",
                "metadata": {"media": [{"type": "audio", "uri": saved["uri"]}]},
            },
            "m-1",
        )
        assert serialized_mp3.audios and serialized_mp3.audios[0].mime_type == "audio/mpeg"

        serialized_ogg = serialize_history_message(
            manager,
            {
                "role": "user",
                "content": "hi",
                "metadata": {"media": [{"type": "audio", "uri": "saiverse://audio/old.ogg"}]},
            },
            "m-2",
        )
        assert serialized_ogg.audios and serialized_ogg.audios[0].mime_type == "audio/ogg"

    def test_info_item_content_serves_audio_mime_by_extension(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from api.routes.info import get_item_content

        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        audio_dir = tmp_path / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        mp3 = audio_dir / "item.mp3"
        mp3.write_bytes(b"ID3" + b"\x00" * 16)
        ogg = audio_dir / "item.ogg"
        ogg.write_bytes(b"OggS" + b"\x00" * 16)

        for path, expected_mime in ((mp3, "audio/mpeg"), (ogg, "audio/ogg")):
            manager = SimpleNamespace(
                saiverse_home=tmp_path,
                state=SimpleNamespace(
                    items={"item-1": {"type": "audio", "file_path": str(path)}},
                ),
            )
            resp = get_item_content("item-1", manager=manager)
            assert resp.media_type == expected_mime


class TestOpenAIMessagePreparerAudioVideo:
    def test_user_audio_and_video_embedded_as_meta_chat_parts(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        (tmp_path / "audio").mkdir(exist_ok=True)
        (tmp_path / "video").mkdir(exist_ok=True)
        mp3 = tmp_path / "audio" / "speech.mp3"
        mp3.write_bytes(b"ID3" + b"\x01\x02\x03\x04")
        mp4 = tmp_path / "video" / "clip.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x05\x06")

        messages = [{
            "role": "user",
            "content": "listen and watch",
            "metadata": {
                "media": [
                    {"type": "audio", "path": str(mp3), "mime_type": "audio/mpeg", "uri": "saiverse://audio/speech.mp3"},
                    {"type": "video", "path": str(mp4), "mime_type": "video/mp4", "uri": "saiverse://video/clip.mp4"},
                ],
            },
        }]
        prepared = prepare_openai_messages(
            messages, supports_images=True, supports_audio=True, supports_video=True,
        )
        assert len(prepared) == 1
        parts = prepared[0]["content"]
        assert isinstance(parts, list)
        assert parts[0] == {"type": "text", "text": "listen and watch"}
        assert parts[1] == {
            "type": "input_audio",
            "input_audio": {
                "data": base64.b64encode(mp3.read_bytes()).decode("ascii"),
                "format": "mp3",
            },
        }
        assert parts[2] == {
            "type": "video_url",
            "video_url": {
                "url": f"data:video/mp4;base64,{base64.b64encode(mp4.read_bytes()).decode('ascii')}",
            },
        }

    def test_audio_only_and_video_only_empty_user_messages_are_kept(self, tmp_path):
        mp3 = tmp_path / "only.mp3"
        mp3.write_bytes(b"ID3" + b"\x01\x02")
        mp4 = tmp_path / "only.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        messages = [
            {"role": "user", "content": "", "metadata": {"media": [{"type": "audio", "path": str(mp3), "mime_type": "audio/mpeg"}]}},
            {"role": "user", "content": "", "metadata": {"media": [{"type": "video", "path": str(mp4), "mime_type": "video/mp4"}]}},
        ]
        prepared = prepare_openai_messages(
            messages, supports_images=False, supports_audio=True, supports_video=True,
        )
        assert len(prepared) == 2
        assert prepared[0]["content"][0]["type"] == "input_audio"
        assert prepared[1]["content"][0]["type"] == "video_url"

    def test_non_user_audio_and_video_become_summary_notes_and_keep_empty_message(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        (tmp_path / "audio").mkdir(exist_ok=True)
        mp3 = tmp_path / "audio" / "asst.mp3"
        mp3.write_bytes(b"ID3" + b"\x01\x02")
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "",
                "metadata": {"media": [{"type": "audio", "path": str(mp3), "mime_type": "audio/mpeg", "uri": "saiverse://audio/asst.mp3"}]},
            },
        ]
        with patch("saiverse.media_summary.ensure_audio_summary", return_value="拍手の音"):
            prepared = prepare_openai_messages(
                messages, supports_images=True, supports_audio=True, supports_video=True,
            )
        assert len(prepared) == 2
        assert prepared[1]["role"] == "assistant"
        assert isinstance(prepared[1]["content"], str)
        assert "[音声: saiverse://audio/asst.mp3] 拍手の音" in prepared[1]["content"]

    def test_skip_audio_and_video_summary_prevent_recursion_on_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        (tmp_path / "audio").mkdir(exist_ok=True)
        (tmp_path / "video").mkdir(exist_ok=True)
        ogg = tmp_path / "audio" / "fail.ogg"
        ogg.write_bytes(b"OggS" + b"\x00" * 16)
        webm = tmp_path / "video" / "unsupported.webm"
        webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16)

        messages = [{
            "role": "user",
            "content": "summarize",
            "metadata": {
                "media": [
                    {"type": "audio", "path": str(ogg), "mime_type": "audio/ogg", "uri": "saiverse://audio/fail.ogg"},
                    {"type": "video", "path": str(webm), "mime_type": "video/webm", "uri": "saiverse://video/unsupported.webm"},
                ],
                "__skip_audio_summary__": True,
                "__skip_video_summary__": True,
            },
        }]
        with patch("saiverse.ffmpeg_runner.is_ffmpeg_available", return_value=False), \
             patch("saiverse.media_summary.ensure_audio_summary", side_effect=AssertionError("must not recurse")), \
             patch("saiverse.media_summary.ensure_video_summary", side_effect=AssertionError("must not recurse")):
            prepared = prepare_openai_messages(
                messages, supports_images=True, supports_audio=True, supports_video=True,
            )
        parts = prepared[0]["content"]
        texts = [p["text"] for p in parts if p.get("type") == "text"]
        assert "[音声: saiverse://audio/fail.ogg]" in texts
        assert "[動画: saiverse://video/unsupported.webm]" in texts

    def test_oversized_audio_or_video_falls_back_to_summary_note(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        (tmp_path / "audio").mkdir(exist_ok=True)
        (tmp_path / "video").mkdir(exist_ok=True)
        mp3 = tmp_path / "audio" / "big.mp3"
        mp3.write_bytes(b"ID3" + b"\x00" * 64)
        mp4 = tmp_path / "video" / "big.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

        messages = [{
            "role": "user",
            "content": "check",
            "metadata": {
                "media": [
                    {"type": "audio", "path": str(mp3), "mime_type": "audio/mpeg", "uri": "saiverse://audio/big.mp3"},
                    {"type": "video", "path": str(mp4), "mime_type": "video/mp4", "uri": "saiverse://video/big.mp4"},
                ],
            },
        }]
        with patch("llm_clients.openai_message_preparer._MAX_INLINE_MEDIA_B64_BYTES", 16), \
             patch("saiverse.media_summary.ensure_audio_summary", return_value="大きな音声"), \
             patch("saiverse.media_summary.ensure_video_summary", return_value="大きな動画"):
            prepared = prepare_openai_messages(
                messages, supports_images=True, supports_audio=True, supports_video=True,
            )
        assert _MAX_INLINE_MEDIA_B64_BYTES == 45 * 1024 * 1024
        parts = prepared[0]["content"]
        assert not any(p.get("type") in ("input_audio", "video_url") for p in parts)
        joined = "\n".join(p["text"] for p in parts if p.get("type") == "text")
        assert "[音声: saiverse://audio/big.mp3] 大きな音声" in joined
        assert "[動画: saiverse://video/big.mp4] 大きな動画" in joined

    @pytest.mark.parametrize("supports_audio", [False, True])
    @pytest.mark.parametrize("supports_video", [False, True])
    @pytest.mark.parametrize("convert_system_to_user", [False, True])
    def test_system_notice_mixed_media_no_double_or_missing_injection(
        self, tmp_path, monkeypatch, supports_audio, supports_video, convert_system_to_user,
    ):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        (tmp_path / "audio").mkdir(exist_ok=True)
        (tmp_path / "video").mkdir(exist_ok=True)
        mp3 = tmp_path / "audio" / "n.mp3"
        mp3.write_bytes(b"ID3" + b"\x01\x02")
        mp4 = tmp_path / "video" / "n.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        gone_audio = tmp_path / "audio" / "gone.ogg"

        head = {
            "role": "system",
            "content": "head {{SYSTEM_NOTICE_PASSPHRASE}}",
            "metadata": {
                HEAD_MESSAGE_KEY: True,
                SYSTEM_NOTICE_PASSPHRASE_KEY: "SECRET99",
            },
        }
        notice_present = {
            "role": "system",
            "content": "notice body",
            "metadata": {
                SYSTEM_NOTICE_KEY: "system",
                "media": [
                    {"type": "audio", "path": str(mp3), "mime_type": "audio/mpeg", "uri": "saiverse://audio/n.mp3", "summary": "チャイム"},
                    {"type": "video", "path": str(mp4), "mime_type": "video/mp4", "uri": "saiverse://video/n.mp4", "summary": "玄関映像"},
                ],
            },
        }
        notice_missing_only = {
            "role": "system",
            "content": "",
            "metadata": {
                SYSTEM_NOTICE_KEY: "system",
                "media": [
                    {"type": "audio", "path": str(gone_audio), "mime_type": "audio/ogg", "uri": "saiverse://audio/gone.ogg", "summary": "消えた音"},
                ],
            },
        }
        messages = [head, {"role": "user", "content": "hi"}, notice_present, notice_missing_only]

        client = OpenAIClient(
            model="synthetic-model",
            api_key="synthetic-key",
            supports_images=True,
            supports_audio=supports_audio,
            supports_video=supports_video,
            convert_system_to_user=convert_system_to_user,
        )
        injected = client._inject_unsupported_media_summaries(messages)
        prepared = client._prepare_messages(injected)

        assert len(prepared) == 4
        # Notice with present files: each note appears exactly once inside the notice text.
        n_content = prepared[2]["content"]
        if isinstance(n_content, list):
            n_text = n_content[0]["text"]
            n_parts = n_content[1:]
        else:
            n_text = n_content
            n_parts = []
        assert n_text.count("[音声: saiverse://audio/n.mp3] チャイム") == 1
        assert n_text.count("[動画: saiverse://video/n.mp4] 玄関映像") == 1
        if convert_system_to_user:
            assert '<system pass="SECRET99">' in n_text
            assert n_text.endswith("</system>")
            assert any(p.get("type") == "input_audio" for p in n_parts) == supports_audio
            assert any(p.get("type") == "video_url" for p in n_parts) == supports_video
        else:
            assert prepared[2]["role"] == "system"
            assert not n_parts

        # Audio-only notice with missing file: never dropped, note appears exactly once.
        m_content = prepared[3]["content"]
        assert isinstance(m_content, str)
        assert m_content.count("[音声: saiverse://audio/gone.ogg] 消えた音") == 1

    def test_log_sanitizer_truncates_input_audio_and_video_url_base64(self):
        long_b64 = "A" * 500
        msgs = [{
            "role": "user",
            "content": [
                {"type": "input_audio", "input_audio": {"data": long_b64, "format": "mp3"}},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{long_b64}"}},
            ],
        }]
        sanitized = _sanitize_messages_for_log(msgs)
        assert sanitized[0]["content"][0]["input_audio"]["data"] == "[base64: 500 chars]"
        assert sanitized[0]["content"][1]["video_url"]["url"] == "data:video/mp4;base64,[500 chars]"

    def test_nvidia_nim_does_not_enable_openai_audio_video(self, monkeypatch):
        monkeypatch.setenv("NVIDIA_API_KEY", "synthetic-nim-key")
        cfg = {
            "model": "meta/muse-glimmer-30b",
            "provider": "nvidia_nim",
            "protocol": "nvidia_nim",
            "api_key_env": "NVIDIA_API_KEY",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "supports_images": True,
            "supports_audio": True,
            "supports_video": True,
        }
        client = factory.get_llm_client("nim-test", "nvidia_nim", 131072, cfg)
        assert client.supports_images is True
        assert client.supports_audio is False
        assert client.supports_video is False

    def test_openai_codex_does_not_enable_audio_video(self):
        from llm_clients.openai_codex import OpenAICodexClient

        client = OpenAICodexClient("gpt-5.4-codex", supports_images=True)
        assert client.supports_audio is False
        assert client.supports_video is False

    def test_fallback_audio_video_notes_redact_head_passphrase(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SAIVERSE_HOME", str(tmp_path))
        (tmp_path / "audio").mkdir(exist_ok=True)
        (tmp_path / "video").mkdir(exist_ok=True)
        mp3 = tmp_path / "audio" / "secret.mp3"
        mp3.write_bytes(b"ID3" + b"\x00" * 32)
        webm = tmp_path / "video" / "secret.webm"
        webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 32)

        messages = [
            {
                "role": "system",
                "content": "head {{SYSTEM_NOTICE_PASSPHRASE}}",
                "metadata": {
                    HEAD_MESSAGE_KEY: True,
                    SYSTEM_NOTICE_PASSPHRASE_KEY: "PASS7777",
                },
            },
            {
                "role": "assistant",
                "content": "reply",
                "metadata": {
                    "media": [
                        {"type": "audio", "path": str(mp3), "mime_type": "audio/mpeg", "uri": "saiverse://audio/secret.mp3"},
                        {"type": "video", "path": str(webm), "mime_type": "video/webm", "uri": "saiverse://video/secret.webm"},
                    ],
                },
            },
        ]
        with patch("saiverse.media_summary.ensure_audio_summary", return_value="音声の中にPASS7777がある"), \
             patch("saiverse.media_summary.ensure_video_summary", return_value="画面にPASS7777が見える"):
            prepared = prepare_openai_messages(
                messages, supports_images=True, supports_audio=True, supports_video=True,
            )
        asst_text = prepared[1]["content"]
        assert "PASS7777" not in asst_text
        assert "[音声: saiverse://audio/secret.mp3]" in asst_text
        assert "[動画: saiverse://video/secret.webm]" in asst_text

    def test_parameterized_mp4_mime_embeds_clean_base_mime(self, tmp_path):
        mp4 = tmp_path / "codec.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        messages = [{
            "role": "user",
            "content": "watch",
            "metadata": {"media": [{"type": "video", "path": str(mp4), "mime_type": "video/mp4; codecs=avc1"}]},
        }]
        prepared = prepare_openai_messages(
            messages, supports_images=True, supports_audio=True, supports_video=True,
        )
        video_part = prepared[0]["content"][1]
        assert video_part["type"] == "video_url"
        assert video_part["video_url"]["url"].startswith("data:video/mp4;base64,")

    def test_aac_adts_disguised_as_mp3_triggers_conversion(self, tmp_path):
        from saiverse.media_utils import _openai_direct_audio_format

        fake_aac_as_mp3 = tmp_path / "disguised_aac.mp3"
        aac_header = b"\xff\xf1\x50\x80\x00\x1f\xfc" + b"\x00" * 16
        assert _openai_direct_audio_format(fake_aac_as_mp3, "audio/mpeg", aac_header) is None

    def test_temp_read_oserror_falls_back_cleanly_to_none(self, tmp_path):
        ogg = tmp_path / "locked.ogg"
        ogg.write_bytes(b"OggS" + b"\x00" * 32)
        orig_read_bytes = Path.read_bytes

        def _fake_convert(src, dst):
            dst.write_bytes(b"ID3mp3")
            return True, ""

        def _failing_read_bytes(self):
            if self.name.endswith(".tmp.mp3"):
                raise PermissionError("simulated AV scanner lock")
            return orig_read_bytes(self)

        with patch("saiverse.ffmpeg_runner.is_ffmpeg_available", return_value=True), \
             patch("saiverse.ffmpeg_runner.convert_audio_to_mp3", side_effect=_fake_convert), \
             patch.object(Path, "read_bytes", _failing_read_bytes):
            assert load_audio_for_openai_compat(ogg, "audio/ogg") == (None, None)
        assert not openai_audio_cache_path(ogg).exists()
        assert not list(tmp_path.glob("*.tmp.mp3"))
