"""Tests for persona_id / name validation on the per-persona file param endpoints.

persona_id は 2026-08-16 の文字種契約より前に作られた日本語 ID が在籍し続けるため、
``_validate_persona_id`` はフォルダ名としての安全性だけを問う。addon_name / param_key
は ``_validate_names`` で従来通り ASCII 英数字 + ``_`` ``-`` に限る。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class ValidatePersonaIdTests(unittest.TestCase):
    def setUp(self):
        from fastapi import HTTPException  # noqa: PLC0415

        from api.routes.addon import _validate_persona_id  # noqa: PLC0415

        self._validate = _validate_persona_id
        self._http_exc = HTTPException

    def test_japanese_ids_pass(self):
        for value in ["そら_city_a", "空_city_a", "エア", ".hidden"]:
            with self.subTest(value=value):
                self._validate(value)

    def test_ascii_id_passes(self):
        self._validate("air_city_a")

    def test_unsafe_ids_rejected(self):
        for value in [
            "a/b",
            "a\\b",
            "..",
            "a\x00b",
            "a\nb",
            "alice.",
            "alice ",
            ".",
            "CON",
            "con.txt",
            "NUL",
            "",
        ]:
            with self.subTest(value=value):
                with self.assertRaises(self._http_exc) as ctx:
                    self._validate(value)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("persona_id", ctx.exception.detail)


class ValidateNamesTests(unittest.TestCase):
    def test_non_ascii_addon_name_rejected(self):
        from fastapi import HTTPException  # noqa: PLC0415

        from api.routes.addon import _validate_names  # noqa: PLC0415

        with self.assertRaises(HTTPException) as ctx:
            _validate_names("音声アドオン", "ref_audio")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_ascii_names_pass(self):
        from api.routes.addon import _validate_names  # noqa: PLC0415

        _validate_names("saiverse-voice-tts", "ref_audio")


class PersonaFileEndpointTests(unittest.TestCase):
    """アップロード差し替え時の旧拡張子掃除と Cache-Control: no-store 付与を検証する。"""

    def _run(self, coro):
        import asyncio  # noqa: PLC0415

        return asyncio.run(coro)

    def test_get_persona_file_sets_cache_control_no_store(self):
        import json  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        from unittest.mock import MagicMock, patch  # noqa: PLC0415

        from api.routes import addon as addon_module  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "ref_audio.wav"
            wav.write_bytes(b"RIFF1234WAVE")

            row = MagicMock()
            row.params_json = json.dumps({"ref_audio": str(wav)})
            db = MagicMock()
            db.query.return_value.filter.return_value.first.return_value = row

            schema = addon_module.AddonParamSchema(
                key="ref_audio",
                label="参照音声",
                type="file",
                accept="audio/wav,audio/mpeg",
                persona_configurable=True,
            )

            with (
                patch.object(addon_module, "_get_file_param_schema", return_value=schema),
                patch.object(addon_module, "_get_session", return_value=db),
            ):
                resp = self._run(
                    addon_module.get_persona_file(
                        "saiverse-voice-tts", "lucia_city_a", "ref_audio", _manager=MagicMock(),
                    )
                )

            self.assertEqual(resp.headers.get("cache-control"), "no-store")
            self.assertEqual(Path(resp.path), wav)

    def test_upload_replace_different_extension_removes_old_file(self):
        import io  # noqa: PLC0415
        import json  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        from unittest.mock import AsyncMock, MagicMock, patch  # noqa: PLC0415

        from starlette.datastructures import Headers, UploadFile  # noqa: PLC0415

        from api.routes import addon as addon_module  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "inputs" / "personas" / "lucia_city_a"
            dest_dir.mkdir(parents=True, exist_ok=True)
            old_wav = dest_dir / "ref_audio.wav"
            old_wav.write_bytes(b"OLD_WAV_DATA")

            row = MagicMock()
            row.params_json = json.dumps({"ref_audio": str(old_wav)})
            db = MagicMock()
            db.query.return_value.filter.return_value.first.return_value = row

            schema = addon_module.AddonParamSchema(
                key="ref_audio",
                label="参照音声",
                type="file",
                accept="audio/wav,audio/mpeg",
                max_size_mb=50,
                persona_configurable=True,
            )

            upload = UploadFile(
                file=io.BytesIO(b"NEW_MP3_DATA"),
                filename="voice.mp3",
                headers=Headers({"content-type": "audio/mpeg"}),
            )

            reconnect_mock = AsyncMock()
            with (
                patch.object(addon_module, "_get_file_param_schema", return_value=schema),
                patch.object(addon_module, "_resolve_file_dir", return_value=dest_dir),
                patch.object(addon_module, "_get_session", return_value=db),
                patch.object(addon_module, "_reconnect_addon_mcp", reconnect_mock),
            ):
                result = self._run(
                    addon_module.upload_persona_file(
                        "saiverse-voice-tts",
                        "lucia_city_a",
                        "ref_audio",
                        file=upload,
                        _manager=MagicMock(),
                    )
                )

            new_file = Path(result["path"])
            self.assertTrue(new_file.is_file())
            self.assertEqual(new_file.read_bytes(), b"NEW_MP3_DATA")
            self.assertFalse(old_wav.exists(), "previous extension file must be cleaned up")
            reconnect_mock.assert_awaited_once_with("saiverse-voice-tts")

    def test_upload_replace_same_extension_keeps_new_file(self):
        import io  # noqa: PLC0415
        import json  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        from unittest.mock import AsyncMock, MagicMock, patch  # noqa: PLC0415

        from starlette.datastructures import Headers, UploadFile  # noqa: PLC0415

        from api.routes import addon as addon_module  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "inputs" / "personas" / "lucia_city_a"
            dest_dir.mkdir(parents=True, exist_ok=True)
            wav = dest_dir / "ref_audio.wav"
            wav.write_bytes(b"OLD_WAV_DATA")

            row = MagicMock()
            row.params_json = json.dumps({"ref_audio": str(wav)})
            db = MagicMock()
            db.query.return_value.filter.return_value.first.return_value = row

            schema = addon_module.AddonParamSchema(
                key="ref_audio",
                label="参照音声",
                type="file",
                accept="audio/wav,audio/mpeg",
                max_size_mb=50,
                persona_configurable=True,
            )

            upload = UploadFile(
                file=io.BytesIO(b"NEW_WAV_DATA"),
                filename="voice.wav",
                headers=Headers({"content-type": "audio/wav"}),
            )

            reconnect_mock = AsyncMock()
            with (
                patch.object(addon_module, "_get_file_param_schema", return_value=schema),
                patch.object(addon_module, "_resolve_file_dir", return_value=dest_dir),
                patch.object(addon_module, "_get_session", return_value=db),
                patch.object(addon_module, "_reconnect_addon_mcp", reconnect_mock),
            ):
                result = self._run(
                    addon_module.upload_persona_file(
                        "saiverse-voice-tts",
                        "lucia_city_a",
                        "ref_audio",
                        file=upload,
                        _manager=MagicMock(),
                    )
                )

            new_file = Path(result["path"])
            self.assertEqual(new_file, wav)
            self.assertTrue(new_file.is_file())
            self.assertEqual(new_file.read_bytes(), b"NEW_WAV_DATA")
            reconnect_mock.assert_awaited_once_with("saiverse-voice-tts")

    def test_delete_persona_file_reconnects_mcp_only_when_removed(self):
        import json  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        from unittest.mock import AsyncMock, MagicMock, patch  # noqa: PLC0415

        from api.routes import addon as addon_module  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "ref_audio.wav"
            wav.write_bytes(b"WAV_DATA")

            row = MagicMock()
            row.params_json = json.dumps({"ref_audio": str(wav), "other": "keep"})
            db = MagicMock()
            db.query.return_value.filter.return_value.first.return_value = row

            reconnect_mock = AsyncMock()
            with (
                patch.object(addon_module, "_get_session", return_value=db),
                patch.object(addon_module, "_reconnect_addon_mcp", reconnect_mock),
            ):
                res = self._run(
                    addon_module.delete_persona_file(
                        "saiverse-voice-tts", "lucia_city_a", "ref_audio", _manager=MagicMock(),
                    )
                )

            self.assertEqual(res, {"deleted": True})
            self.assertFalse(wav.exists())
            self.assertEqual(json.loads(row.params_json), {"other": "keep"})
            reconnect_mock.assert_awaited_once_with("saiverse-voice-tts")

            # 未設定キーの削除では不要な再接続を走らせない
            reconnect_mock.reset_mock()
            with (
                patch.object(addon_module, "_get_session", return_value=db),
                patch.object(addon_module, "_reconnect_addon_mcp", reconnect_mock),
            ):
                self._run(
                    addon_module.delete_persona_file(
                        "saiverse-voice-tts", "lucia_city_a", "ref_audio", _manager=MagicMock(),
                    )
                )
            reconnect_mock.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
