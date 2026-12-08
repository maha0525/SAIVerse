"""Tests for model_configs.py — provider resolution, cost calculation, config lookup."""
import os
import unittest
from unittest.mock import patch

from saiverse import model_configs


class TestGetModelProvider(unittest.TestCase):
    def test_known_model_returns_provider(self):
        # claude-sonnet-4-5 is configured as anthropic
        provider = model_configs.get_model_provider("claude-sonnet-4-5")
        self.assertEqual(provider, "anthropic")

    def test_unknown_model_raises_error(self):
        with self.assertRaises(ValueError) as ctx:
            model_configs.get_model_provider("nonexistent-model-xyz")
        self.assertIn("nonexistent-model-xyz", str(ctx.exception))


class TestGetContextLength(unittest.TestCase):
    def test_known_model_returns_configured_length(self):
        length = model_configs.get_context_length("claude-sonnet-4-5")
        self.assertEqual(length, 200000)

    def test_unknown_model_raises_error(self):
        with self.assertRaises(ValueError) as ctx:
            model_configs.get_context_length("nonexistent-model-xyz")
        self.assertIn("nonexistent-model-xyz", str(ctx.exception))


class TestCalculateCost(unittest.TestCase):
    def test_model_with_pricing(self):
        # claude-sonnet-4-5: input $3/1M, output $15/1M
        cost = model_configs.calculate_cost("claude-sonnet-4-5", 1_000_000, 1_000_000)
        self.assertAlmostEqual(cost, 18.0)

    def test_cached_tokens_discount(self):
        # 1M input with 500K cached (cached rate: $0.3/1M), no output
        cost = model_configs.calculate_cost("claude-sonnet-4-5", 1_000_000, 0, cached_tokens=500_000)
        # non-cached: 500K * $3/1M = $1.5, cached: 500K * $0.3/1M = $0.15
        self.assertAlmostEqual(cost, 1.65)

    def test_cache_write_tokens_premium(self):
        # 1M input with 500K cache_write (write rate: $3.75/1M), no output
        cost = model_configs.calculate_cost(
            "claude-sonnet-4-5", 1_000_000, 0, cache_write_tokens=500_000
        )
        # non-cached: 500K * $3/1M = $1.5, cache_write: 500K * $3.75/1M = $1.875
        self.assertAlmostEqual(cost, 3.375)

    def test_cache_write_1h_tokens_premium(self):
        # 1M input with 500K cache_write at 1h TTL (write rate: $6/1M), no output
        cost = model_configs.calculate_cost(
            "claude-sonnet-4-5", 1_000_000, 0,
            cache_write_tokens=500_000, cache_ttl="1h",
        )
        # non-cached: 500K * $3/1M = $1.5, cache_write: 500K * $6/1M = $3.0
        self.assertAlmostEqual(cost, 4.5)

    def test_cache_write_1h_fallback_to_5m_rate(self):
        # Model without 1h-specific pricing should use default cache_write rate
        cost_5m = model_configs.calculate_cost(
            "claude-sonnet-4-5", 1_000_000, 0,
            cache_write_tokens=500_000, cache_ttl="5m",
        )
        # non-cached: 500K * $3/1M = $1.5, cache_write: 500K * $3.75/1M = $1.875
        self.assertAlmostEqual(cost_5m, 3.375)

    def test_no_pricing_returns_zero(self):
        cost = model_configs.calculate_cost("nonexistent-model-xyz", 1_000_000, 1_000_000)
        self.assertEqual(cost, 0.0)

    def test_long_context_pricing_uses_standard_rates_at_threshold(self):
        # Grok 4.6 stays on the short-context tier through exactly 200K input.
        cost = model_configs.calculate_cost("grok-4.6", 200_000, 100_000)
        self.assertAlmostEqual(cost, 1.0)  # 0.2M * $2 + 0.1M * $6

    def test_long_context_pricing_switches_all_rates_above_threshold(self):
        # Once the prompt exceeds 200K, xAI bills every token at the long tier.
        cost = model_configs.calculate_cost(
            "grok-4.6", 250_000, 100_000, cached_tokens=50_000,
        )
        # regular input: 0.2M * $4, cached input: 0.05M * $1, output: 0.1M * $12
        self.assertAlmostEqual(cost, 2.05)

    def test_long_context_rates_fall_back_field_by_field(self):
        saved = model_configs.MODEL_CONFIGS
        try:
            model_configs.MODEL_CONFIGS = {
                "tiered-probe": {
                    "model": "tiered-probe",
                    "pricing": {
                        "input_per_1m_tokens": 1,
                        "cached_input_per_1m_tokens": 0.1,
                        "output_per_1m_tokens": 2,
                        "long_context_threshold_tokens": 10,
                        "long_context_input_per_1m_tokens": 3,
                    },
                }
            }
            cost = model_configs.calculate_cost(
                "tiered-probe", 20, 10, cached_tokens=5,
            )
        finally:
            model_configs.MODEL_CONFIGS = saved

        expected = (15 / 1_000_000) * 3 + (5 / 1_000_000) * 0.1 + (10 / 1_000_000) * 2
        self.assertAlmostEqual(cost, expected)

    @staticmethod
    def _codex_config_keys(configs):
        """Codex 設定を列挙する。

        provider_ref だけを見ると、legacy の provider フィールドしか持たない設定
        (factory は今もこれを有効な protocol として扱う) と、provider_ref を落とした
        user_data override を取りこぼす。
        """
        return [
            key for key, config in configs.items()
            if "openai_codex" in (config.get("provider_ref"), config.get("provider"))
        ]

    def test_subscription_backed_configs_are_unpriced(self):
        """Codex はサブスク課金なので、単価を書くと使用画面に架空の金額が出る。

        Codex 設定の API モデル名は従量課金版の設定キーと衝突するため、価格は
        必ず設定キー側 (codex-*) で引かれ、そこが無価格である必要がある。
        """
        codex_keys = self._codex_config_keys(model_configs.MODEL_CONFIGS)
        self.assertTrue(codex_keys, "no openai_codex models found — check the fixture set")
        for key in codex_keys:
            with self.subTest(model=key):
                self.assertIsNone(model_configs.MODEL_CONFIGS[key].get("pricing"))
                self.assertEqual(
                    model_configs.calculate_cost(key, 1_000_000, 1_000_000), 0.0
                )

    def test_legacy_provider_form_is_enumerated(self):
        """provider_ref を持たない Codex 設定も上の検査に入ること。

        legacy 形式 (provider フィールドのみ) と provider_ref を落とした user_data
        override はどちらも実在しうる。列挙が provider_ref だけを見ていると、
        そこに価格が書かれていても検査をすり抜ける。
        """
        configs = {
            "codex-legacy-form": {"model": "gpt-5.6-terra", "provider": "openai_codex"},
            "codex-ref-form": {"model": "gpt-5.6-terra", "provider_ref": "openai_codex"},
            "unrelated": {"model": "gpt-4.1", "provider": "openai"},
        }
        self.assertEqual(
            sorted(self._codex_config_keys(configs)),
            ["codex-legacy-form", "codex-ref-form"],
        )


class TestModelSupportsImages(unittest.TestCase):
    def test_vision_capable_model(self):
        self.assertTrue(model_configs.model_supports_images("claude-sonnet-4-5"))

    def test_non_vision_model(self):
        self.assertFalse(model_configs.model_supports_images("nim-nemotron-3-ultra"))


class TestAugust2026ModelCatalog(unittest.TestCase):
    def test_new_model_ids_context_and_pricing(self):
        expected = {
            "claude-opus-5": ("claude-opus-5", 1_000_000, 5, 25),
            "grok-4.6": ("grok-4.6", 500_000, 2, 6),
            "sakana-namazu-v1.0": ("sakana-namazu-v1.0", 262_144, 1.9, 6),
            "openrouter-deepseek-v4-pro-0813": (
                "deepseek/deepseek-v4-pro-0813", 1_048_576, 0.435, 0.87,
            ),
            "openrouter-meta-muse-spark-1.2": (
                "meta/muse-spark-1.2", 1_048_576, 1.25, 4.25,
            ),
            "openrouter-qwen3.8-max": (
                "qwen/qwen3.8-max-0902", 1_000_000, 2, 6,
            ),
            "openrouter-deepseek-v4-flash-latest": (
                "~deepseek/deepseek-v4-flash-latest", 1_048_576, 0.079996, 0.252,
            ),
        }

        for config_key, (api_model, context, input_rate, output_rate) in expected.items():
            with self.subTest(model=config_key):
                config = model_configs.get_model_config(config_key)
                self.assertEqual(config.get("model"), api_model)
                self.assertEqual(config.get("context_length"), context)
                self.assertEqual(config.get("pricing", {}).get("input_per_1m_tokens"), input_rate)
                self.assertEqual(config.get("pricing", {}).get("output_per_1m_tokens"), output_rate)

    def test_sonnet_5_permanent_price_and_cache_rates(self):
        pricing = model_configs.get_model_pricing("claude-sonnet-5")
        self.assertIsNotNone(pricing)
        self.assertEqual(
            {
                key: pricing[key]
                for key in (
                    "input_per_1m_tokens",
                    "cached_input_per_1m_tokens",
                    "cache_write_per_1m_tokens",
                    "cache_write_1h_per_1m_tokens",
                    "output_per_1m_tokens",
                )
            },
            {
                "input_per_1m_tokens": 2,
                "cached_input_per_1m_tokens": 0.2,
                "cache_write_per_1m_tokens": 2.5,
                "cache_write_1h_per_1m_tokens": 4,
                "output_per_1m_tokens": 10,
            },
        )


class TestSeptember2026ModelCatalog(unittest.TestCase):
    def test_new_model_ids_context_and_pricing(self):
        expected = {
            "claude-sonnet-5.5": ("claude-sonnet-5-5", 1_000_000, 2, 10),
            "claude-opus-5.5": ("claude-opus-5-5", 1_000_000, 4, 20),
            "gpt-6-sol": ("gpt-6-sol", 272_000, 2, 10),
            "gpt-6-luna": ("gpt-6-luna", 272_000, 0.1, 0.5),
            "gpt-6.1-sol": ("gpt-6.1-sol", 272_000, 2, 10),
            "grok-4.7": ("grok-4.7", 500_000, 2, 6),
        }

        for config_key, (api_model, context, input_rate, output_rate) in expected.items():
            with self.subTest(model=config_key):
                config = model_configs.get_model_config(config_key)
                self.assertEqual(config.get("model"), api_model)
                self.assertEqual(config.get("context_length"), context)
                self.assertEqual(config.get("pricing", {}).get("input_per_1m_tokens"), input_rate)
                self.assertEqual(config.get("pricing", {}).get("output_per_1m_tokens"), output_rate)

    def test_cache_rates(self):
        cached = {
            "claude-sonnet-5.5": 0.1,  # halved on 2026-10-08 (official pricing page)
            "claude-opus-5.5": 0.2,
            "gpt-6-sol": 0.2,
            "gpt-6-luna": 0.01,
            "gpt-6.1-sol": 0.1,
            "grok-4.7": 0.5,
        }
        for config_key, rate in cached.items():
            with self.subTest(model=config_key):
                pricing = model_configs.get_model_pricing(config_key)
                self.assertEqual(pricing["cached_input_per_1m_tokens"], rate)

    def test_claude_5_5_cache_write_rates_and_minimum(self):
        # Opus 5.5 は Opus 5 より安く、Sonnet 5.5 は Sonnet 5 と同額。
        # 両方とも最小キャッシュ長は 512 tokens (Sonnet 5 は 1024、Opus 5 は 4096)。
        write_rates = {
            "claude-sonnet-5.5": (2.5, 4),
            "claude-opus-5.5": (5, 8),
        }
        for config_key, (write_5m, write_1h) in write_rates.items():
            with self.subTest(model=config_key):
                config = model_configs.get_model_config(config_key)
                pricing = config["pricing"]
                self.assertEqual(pricing["cache_write_per_1m_tokens"], write_5m)
                self.assertEqual(pricing["cache_write_1h_per_1m_tokens"], write_1h)
                self.assertEqual(config["cache"]["min_tokens"], 512)

    def test_default_thinking_effort_follows_each_model(self):
        # Sonnet 5.5 は high、Opus 5.5 は medium が既定。設定値と UI 既定値が食い違うと、
        # UI で触っていないペルソナだけ別の深さで走る。
        defaults = {"claude-sonnet-5.5": "high", "claude-opus-5.5": "medium"}
        for config_key, effort in defaults.items():
            with self.subTest(model=config_key):
                config = model_configs.get_model_config(config_key)
                self.assertEqual(config["thinking_type"], "adaptive")
                self.assertEqual(config["thinking_effort"], effort)
                self.assertEqual(config["parameters"]["thinking_effort"]["default"], effort)

    def test_gpt_6_default_reasoning_is_medium(self):
        for config_key in ("gpt-6-sol", "gpt-6-luna", "gpt-6.1-sol"):
            with self.subTest(model=config_key):
                config = model_configs.get_model_config(config_key)
                self.assertEqual(config["parameters"]["reasoning_effort"]["default"], "medium")

    def test_gpt_6_1_sol_has_no_reasoning_off_switch(self):
        # 6.1 Sol は none / minimal を受け付けない。選択肢に置くと 400 になる。
        options = model_configs.get_model_config("gpt-6.1-sol")["parameters"]["reasoning_effort"]["options"]
        self.assertNotIn("none", options)
        self.assertNotIn("minimal", options)

    def test_grok_4_7_shares_grok_4_6_tiered_pricing(self):
        pricing = model_configs.get_model_pricing("grok-4.7")
        self.assertEqual(pricing["long_context_threshold_tokens"], 200_000)
        cost = model_configs.calculate_cost("grok-4.7", 250_000, 100_000, cached_tokens=50_000)
        # regular input: 0.2M * $4, cached input: 0.05M * $1, output: 0.1M * $12
        self.assertAlmostEqual(cost, 2.05)

    def test_codex_variants_of_gpt_6_are_subscription_backed(self):
        # Codex 版は API 名 (gpt-6-sol / gpt-6-luna / gpt-6.1-sol) が API 版の設定キーと
        # 衝突する。価格は設定キー (codex-*) 側で引かれ、そこが無価格であること。
        for config_key, api_model in (
            ("codex-gpt-6-sol", "gpt-6-sol"),
            ("codex-gpt-6-luna", "gpt-6-luna"),
            ("codex-gpt-6.1-sol", "gpt-6.1-sol"),
        ):
            with self.subTest(model=config_key):
                config = model_configs.MODEL_CONFIGS[config_key]
                self.assertEqual(config.get("model"), api_model)
                self.assertEqual(config.get("provider_ref"), "openai_codex")
                self.assertEqual(config.get("context_length"), 272_000)
                self.assertIsNone(config.get("pricing"))


class TestFindModelConfig(unittest.TestCase):
    def test_find_by_config_key(self):
        key, config = model_configs.find_model_config("claude-sonnet-4-5")
        self.assertEqual(key, "claude-sonnet-4-5")
        self.assertEqual(config.get("provider"), "anthropic")

    def test_find_by_api_model_name(self):
        key, config = model_configs.find_model_config("deepseek/deepseek-v4-flash")
        self.assertTrue(key)
        self.assertEqual(config.get("model"), "deepseek/deepseek-v4-flash")

    def test_not_found(self):
        key, config = model_configs.find_model_config("nonexistent-model-xyz-abc")
        self.assertEqual(key, "")
        self.assertEqual(config, {})


class TestIsLocalModel(unittest.TestCase):
    def test_unknown_model_is_not_local(self):
        # Unknown models return False (no config = no fallback to ollama)
        self.assertFalse(model_configs.is_local_model("nonexistent-model-xyz"))

    def test_anthropic_is_not_local(self):
        self.assertFalse(model_configs.is_local_model("claude-sonnet-4-5"))


class TestSupportsStructuredOutput(unittest.TestCase):
    def test_default_true(self):
        # Models without explicit config default to True
        self.assertTrue(model_configs.supports_structured_output("claude-sonnet-4-5"))

    def test_explicit_false(self):
        self.assertFalse(model_configs.supports_structured_output("openrouter-nemotron-3-ultra-550b-a55b-free"))


class TestRequiredEnvVars(unittest.TestCase):
    """The availability gate behind GET /models.

    A model with several accepted key names must stay available when ANY of
    them is set. Gemini is the live case: the provider declares
    api_key_env=GEMINI_API_KEY plus api_key_env_alternates=[GEMINI_FREE_API_KEY],
    and a free-tier-only setup must still see Gemini models.
    """

    def _gate(self, config):
        saved = model_configs.MODEL_CONFIGS
        try:
            model_configs.MODEL_CONFIGS = {"probe-model": config}
            return model_configs._get_required_env_vars("probe-model")
        finally:
            model_configs.MODEL_CONFIGS = saved

    def test_alternates_are_returned_alongside_primary(self):
        names = self._gate({
            "provider": "gemini",
            "api_key_env": "GEMINI_API_KEY",
            "api_key_env_alternates": ["GEMINI_FREE_API_KEY"],
        })
        self.assertEqual(names, ["GEMINI_API_KEY", "GEMINI_FREE_API_KEY"])

    def test_primary_alone_when_no_alternates(self):
        names = self._gate({"provider": "openai", "api_key_env": "OPENAI_API_KEY"})
        self.assertEqual(names, ["OPENAI_API_KEY"])

    def test_alternates_deduplicated_and_type_checked(self):
        names = self._gate({
            "provider": "gemini",
            "api_key_env": "GEMINI_API_KEY",
            "api_key_env_alternates": ["GEMINI_API_KEY", "", None, "OTHER_KEY"],
        })
        self.assertEqual(names, ["GEMINI_API_KEY", "OTHER_KEY"])

    def test_local_models_need_no_key(self):
        self.assertEqual(self._gate({"provider": "ollama"}), [])

    def test_builtin_gemini_model_accepts_either_key(self):
        # Regression guard: migrating gemini models to provider_ref must not
        # collapse the gate down to the paid key alone.
        names = model_configs._get_required_env_vars("gemini-3.6-flash")
        self.assertIn("GEMINI_API_KEY", names)
        self.assertIn("GEMINI_FREE_API_KEY", names)

    def test_free_key_alone_keeps_gemini_available(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GEMINI_API_KEY", "GEMINI_FREE_API_KEY")}
        env["GEMINI_FREE_API_KEY"] = "test-free-key"
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(model_configs.is_model_available("gemini-3.6-flash"))


class TestProviderRefInheritance(unittest.TestCase):
    def test_alternates_inherited_from_provider(self):
        resolved = model_configs._resolve_provider_ref({
            "model": "probe", "provider_ref": "gemini",
        })
        self.assertEqual(resolved.get("api_key_env"), "GEMINI_API_KEY")
        self.assertEqual(
            resolved.get("api_key_env_alternates"), ["GEMINI_FREE_API_KEY"],
        )

    def test_model_fields_win_over_provider(self):
        resolved = model_configs._resolve_provider_ref({
            "model": "probe",
            "provider_ref": "gemini",
            "api_key_env": "CUSTOM_KEY",
        })
        self.assertEqual(resolved.get("api_key_env"), "CUSTOM_KEY")

    def test_builtin_models_carry_no_connection_info(self):
        """Connection details belong to the provider, not the model.

        builtin models must not pin base_url/api_key_env themselves — that is
        what lets an external catalog be refused those fields later.
        """
        from saiverse.data_paths import BUILTIN_DATA_DIR, MODELS_DIR
        import json

        offenders = []
        for path in sorted((BUILTIN_DATA_DIR / MODELS_DIR).glob("*.json")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("llama_server") or raw.get("llama_slot_save_path"):
                continue  # local llama.cpp templates legitimately pin a port
            if raw.get("base_url") or raw.get("api_key_env"):
                offenders.append(path.stem)
        self.assertEqual(offenders, [])



class TestMuseEmberCatalog(unittest.TestCase):
    """Muse Ember は入力が 200k を超えた要求の全部が高い単価になる 2 段の料金。
    200k で止める定義と、1M まで使って単価を切り替える定義の 2 つで同梱する。"""

    def test_both_definitions_call_the_same_model(self):
        short = model_configs.get_model_config("meta-muse-ember-1.0")
        long = model_configs.get_model_config("meta-muse-ember-1.0-long")
        for config in (short, long):
            self.assertEqual(config["model"], "muse-ember-1.0")
            self.assertEqual(config["provider_ref"], "meta")
            self.assertNotIn("none", config["parameters"]["reasoning_effort"]["options"])
            self.assertIn("max", config["parameters"]["reasoning_effort"]["options"])
            self.assertEqual(config["parameters"]["max_completion_tokens"]["max"], 524_288)
        self.assertEqual(short["context_length"], 200_000)
        self.assertEqual(long["context_length"], 1_048_576)

    def test_short_definition_is_always_billed_at_the_base_rate(self):
        self.assertAlmostEqual(
            model_configs.calculate_cost(
                "meta-muse-ember-1.0", 200_000, 1_000_000, cached_tokens=100_000,
            ),
            0.1 * 0.1 + 0.004 * 0.1 + 0.5,
        )

    def test_long_definition_switches_the_whole_request_above_200k(self):
        key = "meta-muse-ember-1.0-long"
        self.assertAlmostEqual(
            model_configs.calculate_cost(key, 200_000, 1_000_000), 0.02 + 0.5,
        )
        self.assertAlmostEqual(
            model_configs.calculate_cost(key, 200_001, 1_000_000, cached_tokens=100_000),
            0.100001 * 0.3 + 0.1 * 0.012 + 1.5,
        )


class MuseEmber11Tests(unittest.TestCase):
    """Muse Ember 1.1 は 1M まで長文割増なしの単一定義。2026-12-15 23:59 PT まで無料期間。"""

    def test_definition_uses_single_1m_config(self):
        config = model_configs.get_model_config("meta-muse-ember-1.1")
        self.assertEqual(config["model"], "muse-ember-1.1")
        self.assertEqual(config["provider_ref"], "meta")
        self.assertEqual(config["context_length"], 1_048_576)
        self.assertNotIn("none", config["parameters"]["reasoning_effort"]["options"])
        self.assertIn("max", config["parameters"]["reasoning_effort"]["options"])
        self.assertEqual(config["parameters"]["max_completion_tokens"]["max"], 524_288)
        self.assertNotIn("long_context_threshold_tokens", config["pricing"])

    def test_free_period_and_flat_standard_pricing(self):
        from datetime import datetime, timezone

        key = "meta-muse-ember-1.1"
        during_free = datetime(2026, 12, 15, 7, 58, tzinfo=timezone.utc)
        just_before_end = datetime(2026, 12, 16, 7, 58, 59, tzinfo=timezone.utc)
        at_end = datetime(2026, 12, 16, 7, 59, tzinfo=timezone.utc)

        for ts in (during_free, just_before_end):
            pricing = model_configs.get_model_pricing(key, at=ts)
            self.assertEqual(pricing["input_per_1m_tokens"], 0.0)
            self.assertEqual(pricing["cached_input_per_1m_tokens"], 0.0)
            self.assertEqual(pricing["output_per_1m_tokens"], 0.0)
            self.assertEqual(pricing["period_ends_at"], "2026-12-16T07:59:00+00:00")
            self.assertEqual(
                model_configs.calculate_cost(
                    key, 500_000, 1_000_000, cached_tokens=200_000, at=ts,
                ),
                0.0,
            )

        after_pricing = model_configs.get_model_pricing(key, at=at_end)
        self.assertNotIn("period_ends_at", after_pricing)
        self.assertEqual(after_pricing["input_per_1m_tokens"], 0.07)
        self.assertEqual(after_pricing["cached_input_per_1m_tokens"], 0.002)
        self.assertEqual(after_pricing["output_per_1m_tokens"], 0.35)
        self.assertAlmostEqual(
            model_configs.calculate_cost(
                key, 500_000, 1_000_000, cached_tokens=200_000, at=at_end,
            ),
            0.3 * 0.07 + 0.2 * 0.002 + 0.35,
        )


if __name__ == "__main__":
    unittest.main()
