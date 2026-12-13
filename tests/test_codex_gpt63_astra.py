"""Offline contract tests for Codex GPT-6.3 Astra and Codex phase-note cleanup."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from api.routes import config as config_route
from llm_clients.factory import get_llm_client
from llm_clients.openai_codex import OpenAICodexClient, SUPPORTED_REASONING_EFFORTS
from saiverse import data_paths, model_configs, provider_configs

ROOT = Path(__file__).resolve().parents[1]
MODEL_KEY = "codex-gpt-6.3-astra"
EXPECTED_PHASE_SPELL_NOTE = (
    "\nSpell機能はcommentary内でも有効である。"
    "commentaryにスペルを書いた場合、その場では実行が留保されfinal_answer後に実行される。"
    "二重実行を避けるため、commentaryに書いたのと同じスペルをfinal_answerに再度書いてはいけない。"
)


@pytest.fixture
def builtin_configs(monkeypatch, tmp_path):
    """Load actual bundled files, never a developer's overrides or cached providers."""
    monkeypatch.setattr(data_paths, "USER_DATA_DIR", tmp_path / "user_data")
    monkeypatch.setattr(data_paths, "EXPANSION_DATA_DIR", tmp_path / "expansion_data")
    monkeypatch.setattr(data_paths, "BUILTIN_DATA_DIR", ROOT / "builtin_data")
    monkeypatch.setattr(provider_configs, "PROVIDER_CONFIGS", provider_configs.load_configs())
    configs = model_configs.load_configs()
    monkeypatch.setattr(model_configs, "MODEL_CONFIGS", configs)
    return configs


def test_codex_gpt63_astra_definition_and_picker_order(builtin_configs):
    raw = json.loads((ROOT / "builtin_data/models" / f"{MODEL_KEY}.json").read_text(encoding="utf-8"))
    provider = json.loads((ROOT / "builtin_data/providers/openai_codex.json").read_text(encoding="utf-8"))

    assert provider["current_models"][0] == MODEL_KEY
    assert raw["model"] == "gpt-6.3-astra"
    assert raw["display_name"] == "GPT-6.3 Astra Codex"
    assert raw["provider_ref"] == "openai_codex"
    assert raw["context_length"] == 272000
    assert raw["supports_images"] is True
    assert "pricing" not in raw

    effort_spec = raw["parameters"]["reasoning_effort"]
    assert effort_spec["type"] == "enum"
    assert effort_spec["options"] == ["low", "medium", "high", "xhigh", "max"]
    assert effort_spec["default"] == "medium"

    config = builtin_configs[MODEL_KEY]
    assert config["provider"] == "openai_codex"
    assert not config.get("api_key_env")
    assert model_configs.calculate_cost(MODEL_KEY, 1_000_000, 1_000_000) == 0


def test_codex_gpt63_astra_reasoning_effort_ui_and_max_serialization(builtin_configs):
    assert "max" in SUPPORTED_REASONING_EFFORTS

    ui_specs = config_route._build_ui_parameter_specs(MODEL_KEY)
    assert "reasoning_effort" in ui_specs
    assert ui_specs["reasoning_effort"]["type"] == "dropdown"
    assert ui_specs["reasoning_effort"]["options"] == ["low", "medium", "high", "xhigh", "max"]
    assert ui_specs["reasoning_effort"]["default"] == "medium"

    config = builtin_configs[MODEL_KEY]
    client = get_llm_client(MODEL_KEY, config["provider"], config["context_length"], config)
    assert isinstance(client, OpenAICodexClient)
    assert client.config_key == MODEL_KEY

    messages = [{"role": "system", "content": config["system_prompt"]}, {"role": "user", "content": "Hello"}]
    with patch.object(client, "_load_auth", side_effect=AssertionError("auth forbidden")), \
         patch.object(client, "_ensure_session", side_effect=AssertionError("network forbidden")):
        body_default = client._build_body(messages, None, None, None, None)
        client.configure_parameters({"reasoning_effort": "max"})
        body_max = client._build_body(messages, None, None, None, None)

    assert body_default["model"] == "gpt-6.3-astra"
    assert body_default["reasoning"] == {"summary": "auto", "effort": "medium"}
    assert body_max["reasoning"] == {"summary": "auto", "effort": "max"}


def test_all_codex_models_drop_outdated_phase_display_note_and_keep_spell_rule():
    codex_files = sorted((ROOT / "builtin_data/models").glob("codex-*.json"))
    assert len(codex_files) >= 12
    phase_marker = "[応答の phase について]"
    for path in codex_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        prompt = data.get("system_prompt") or ""
        assert "表示上の区別はない" not in prompt, path.name
        assert "並んでひとつのメッセージとしてユーザーに表示される" not in prompt, path.name
        assert phase_marker in prompt, path.name
        assert prompt.split(phase_marker, 1)[1] == EXPECTED_PHASE_SPELL_NOTE, path.name
