import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Dict, Mapping

if TYPE_CHECKING:
    from saiverse.persona_model_selection import ReapplyResult

LOGGER = logging.getLogger(__name__)

# Legacy directory-based configs
LEGACY_MODELS_DIR = Path("models")


# Map provider protocol to the legacy 'provider' field name used by factory.py.
# This lets provider_ref resolution emit a config that the existing factory
# code can consume without changes.
_PROTOCOL_TO_LEGACY_PROVIDER = {
    "openai_compat": "openai",
    "openai_responses": "openai",
    "ollama_compat": "ollama",
    "anthropic_native": "anthropic",
    "gemini_native": "gemini",
    "xai_native": "xai",
    "nvidia_nim": "nvidia_nim",
    "openai_codex": "openai_codex",
    # 反射判断の宛先には legacy 名が無い (llm_clients/factory.py は扱わない)。
    # protocol と同じ名前をそのまま置いて、legacy 側の既定 "ollama" に落ちないようにする。
    "jev_compat": "jev_compat",
}

# Fields on the model config that can be inherited from the provider when
# unset on the model. Tuple is (model_field, provider_field).
_INHERITABLE_FIELDS = [
    ("openai_compat_options", "openai_compat_options"),
    ("base_url", "base_url"),
    ("api_key_env", "api_key_env"),
    ("api_key_env_alternates", "api_key_env_alternates"),
    ("api_key_required", "api_key_required"),
    ("convert_system_to_user", "default_convert_system_to_user"),
    ("max_image_bytes", "default_max_image_bytes"),
    ("supports_images", "default_supports_images"),
    ("request_kwargs", "default_request_kwargs"),
    ("default_headers", "default_headers"),
    ("llama_server_binary", "llama_server_binary"),
    # 反射判断 (docs/intent/reflex_judgment.md) の方言の宣言 — 宛先の path・
    # 応答の欄の名前・対応する質問の型。宛先ごとに違うので provider 側に置き、
    # モデルが自分で書いていなければそのまま受け継ぐ。
    # この欄だけは「丸ごと置き換え」ではなく辞書の合成 (_merge_reflex_judgment)。
    ("reflex_judgment", "reflex_judgment"),
]

# 丸ごとの置き換えではなく、辞書のキー単位で合成する欄。
_DICT_MERGED_FIELDS = {"reflex_judgment"}


def _merge_reflex_judgment(resolved: Dict, provider: Mapping[str, Any]) -> None:
    """反射判断の方言を provider の宣言の上にモデルの宣言を重ねて解決する。

    他の継承フィールドと違い、この欄は「モデルが何か書いたら provider の宣言は全部
    無効」にしてはいけない。モデル側に ``"reflex_judgment": {}`` や ``{"path": ...}``
    のような部分的な宣言が書かれただけで provider の path・応答の欄の名前が消え、
    ``saiverse/reflex_judgment.py`` が未宣言として TypeSafe 基準仕様の既定へ落ちる —
    OpenRouter 系の宛先では、誰も気づかないまま間違った URL を呼ぶことになる。

    合成はキー単位 (浅い合成)。モデルが書いたキーだけがそのキーを上書きし、書かれて
    いないキーは provider の宣言が生き残る。
    """
    provider_dialect = provider.get("reflex_judgment")
    if not isinstance(provider_dialect, dict):
        return
    model_dialect = resolved.get("reflex_judgment")
    if model_dialect is None:
        resolved["reflex_judgment"] = dict(provider_dialect)
        return
    if not isinstance(model_dialect, dict):
        # 辞書でない宣言はモデル側の書き間違い。既存の挙動どおりそのまま残す
        # (反射判断側が「宣言なし」として扱い、設定ミスがそこで表に出る)。
        return
    resolved["reflex_judgment"] = {**provider_dialect, **model_dialect}


def _resolve_provider_ref(config: Dict) -> Dict:
    """If config has provider_ref, inherit fields from the referenced provider.

    Direct fields on the model config always take priority. Provider fields
    are used only when the corresponding model field is missing or None.

    If provider_ref points to an unknown provider, logs a warning and returns
    the original config (factory.py will fail later if required fields are
    missing — this surfaces broken refs at runtime rather than hiding them).

    Returns:
        Resolved config dict (a shallow copy if changes were made, otherwise
        the original dict).
    """
    if "provider_config_error" in config:
        config = {key: value for key, value in config.items() if key != "provider_config_error"}
    provider_ref = config.get("provider_ref")
    if not provider_ref:
        return config

    # Lazy import to avoid circular dependency with provider_configs
    from .provider_configs import get_provider

    provider = get_provider(provider_ref)
    if provider is None:
        LOGGER.warning(
            "Model references unknown provider_ref=%r; "
            "config will be used as-is (factory may fail if required fields are missing)",
            provider_ref,
        )
        return config

    resolved = dict(config)
    if provider.get("config_error"):
        resolved["provider_config_error"] = dict(provider["config_error"])
        resolved["provider"] = "invalid"
        resolved["protocol"] = "invalid"
        return resolved

    # Map protocol -> legacy provider field for factory.py compatibility
    protocol = provider.get("protocol")
    if protocol:
        if "protocol" not in resolved:
            resolved["protocol"] = protocol
        if "provider" not in resolved:
            resolved["provider"] = _PROTOCOL_TO_LEGACY_PROVIDER.get(protocol, protocol)

    # Inherit provider defaults for fields not set on the model
    for model_field, provider_field in _INHERITABLE_FIELDS:
        if model_field in _DICT_MERGED_FIELDS:
            continue  # handled below (key-by-key merge, not all-or-nothing)
        if resolved.get(model_field) is None and provider_field in provider:
            resolved[model_field] = provider[provider_field]

    _merge_reflex_judgment(resolved, provider)

    return resolved


def load_configs() -> Dict[str, Dict]:
    """Load model configurations from user_data and builtin_data directories.
    
    Priority order:
    1. user_data/models/ (highest priority)
    2. builtin_data/models/
    3. models/ (legacy, for backwards compatibility)
    """
    from .data_paths import iter_files_with_layer, LAYER_USER_DATA, MODELS_DIR

    configs: Dict[str, Dict] = {}
    seen_keys: set[str] = set()

    # Load from user_data and builtin_data (the iterator handles priority and
    # reports which root each file came from)
    for config_file, layer in iter_files_with_layer(MODELS_DIR, "*.json"):
        try:
            config_data = json.loads(config_file.read_text(encoding="utf-8"))

            # Extract model ID from config (required field for API calls)
            model_id = config_data.get("model")
            if not model_id:
                LOGGER.warning("Model config %s missing 'model' field, skipping", config_file.name)
                continue

            # Which layer declared this model decides what credentials it may
            # name (see saiverse/provider_security.py). Taken from the root the
            # loader walked and written unconditionally, so a definition cannot
            # claim a layer it was not loaded from.
            config_data.pop("source", None)

            # Use filename (without extension) as config key
            config_key = config_file.stem
            if config_key not in seen_keys:
                resolved = _resolve_provider_ref(config_data)
                resolved["source"] = layer
                configs[config_key] = resolved
                seen_keys.add(config_key)
                LOGGER.debug("Loaded model config: %s (model=%s) from %s", config_key, model_id, config_file)
        except Exception as exc:
            LOGGER.warning("Failed to load model config from %s: %s", config_file.name, exc)

    # Fallback to legacy models/ directory if no configs loaded yet
    if not configs and LEGACY_MODELS_DIR.exists() and LEGACY_MODELS_DIR.is_dir():
        for config_file in sorted(LEGACY_MODELS_DIR.glob("*.json")):
            try:
                config_data = json.loads(config_file.read_text(encoding="utf-8"))
                model_id = config_data.get("model")
                if not model_id:
                    continue
                config_key = config_file.stem
                if config_key not in seen_keys:
                    config_data.pop("source", None)
                    resolved = _resolve_provider_ref(config_data)
                    # The legacy in-repo models/ directory predates the three
                    # layers; it is the owner's own checkout, so treat it as such.
                    resolved["source"] = LAYER_USER_DATA
                    configs[config_key] = resolved
                    seen_keys.add(config_key)
            except Exception as exc:
                LOGGER.warning("Failed to load model config from %s: %s", config_file.name, exc)

    LOGGER.info("Loaded %d model configurations", len(configs))
    return configs


MODEL_CONFIGS = load_configs()


def reload_configs() -> "ReapplyResult":
    """Reload model configurations from disk and update the global cache.

    Call this after adding, editing, or removing model JSON files
    to pick up changes without restarting the server.

    Returns the result of deciding every persona's speaking model again
    (``saiverse.persona_model_selection.ReapplyResult``): the personas that
    could not be switched, which the screen that made the change shows right
    away (``ReapplyResult.notices()``). Read the new definitions from
    ``MODEL_CONFIGS``.
    """
    # import はここで行う: session_lifecycle / persona_model_selection 側が設定を
    # 読むため、モジュール先頭に置くと循環参照になる。
    from saiverse.persona_model_selection import (
        MODEL_SETTINGS_LOCK,
        reapply_after_config_reload,
    )
    from sea.session_lifecycle import invalidate_cold_sweep_fingerprints

    global MODEL_CONFIGS
    # 定義の差し替えから決め直しまでを、設定のロックの中で一続きに行う
    # (docs/intent/persona_model_selection.md 決まったこと 5)。ロックの外で
    # 差し替えると、同時に保存された設定の決め直しが、新旧どちらの定義を見たか
    # 分からなくなる。取る順番は設定のロックが先、ペルソナの接続のロックが後。
    with MODEL_SETTINGS_LOCK:
        MODEL_CONFIGS = load_configs()
        LOGGER.info("Model configurations reloaded: %d models", len(MODEL_CONFIGS))

        # キャッシュ期限切れウィンドウの定期監視ワーカー (cold_sweep) は「前回と同じ状態なら結果も同じ」と判定して
        # 素通しするが、その前提はモデルの定義が変わらないことに依っている。書き換えの入口は複数
        # ある (作成・更新・削除・複製・chat から保存・reload-models ルート) が、
        # 全部この読み直しを通るので、記録を捨てる呼び出しはここに一本だけ置く。
        invalidate_cold_sweep_fingerprints()

        # モデルの定義が変わったら、動いているペルソナの話すモデルをその場で決め直し、
        # 作ってあった接続を捨てる (docs/intent/persona_model_selection.md 決まったこと
        # 11)。削除されたモデルを選んでいたペルソナは止まり、追加し直せば話せる。
        # 書いている途中の返事は、始めたときに保持した定義と接続で最後まで書く。
        # 入口がここに集まっているので、呼び出しもここに一本だけ置く。
        return reapply_after_config_reload()


def get_model_provider(model: str) -> str:
    config = MODEL_CONFIGS.get(model)
    if config is None:
        raise ValueError(
            f"Model config not found: '{model}'. "
            f"Check that a matching JSON file exists in builtin_data/models/ or user_data/models/."
        )
    return config.get("provider", "ollama")


def get_provider_for_model(model: str) -> str | None:
    """Get the effective provider id for a model.

    Returns provider_ref if set, otherwise the legacy 'provider' field value.
    Returns None if neither is configured. Used by the UI to display which
    provider a model belongs to.
    """
    config = MODEL_CONFIGS.get(model, {})
    return config.get("provider_ref") or config.get("provider")


def get_context_length(model: str) -> int:
    config = MODEL_CONFIGS.get(model)
    if config is None:
        raise ValueError(
            f"Model config not found: '{model}'. "
            f"Check that a matching JSON file exists in builtin_data/models/ or user_data/models/."
        )
    return int(config.get("context_length", 120000))


#: Metabolism の 2 つの閾値 (文字数) の組み込み既定。
#: docs/intent/chronicle_eviction.md §4 — 全モデル一律。旧「モデルごとに
#: バラバラなメッセージ数」は切り分けの混乱の元だったため単位ごと統一した。
#:
#: - target (残す量): Metabolism で軽くする到達点 = 保護範囲。anchor 未確立時の
#:   初期読み込み量もこれを流用する。
#: - high (上限): 提示コンテキストがこれを超えたら Metabolism 発火。
#:
#: 差分の意味: high - target = 一回で削る量。
#:
#: 2026-07-30 に high 12万 → 20万・target 6万 → 10万 (まはーによる設計決定)。12万では実運用の
#: 会話が早々に上限到達していた。一回で削る量は 6万 → 10万字。
#: 2026-09-04 に target 10万 → 4万・high 20万 → 12万 (まはーによる設計決定)。残す量の主語が
#: 会話の行だけになった (知覚ブロックを数えない) ため、旧既定は大きすぎた。
#:
#: 2026-09-09 に target 4万 → 2万・high 12万 → 6万 (まはーによる設計決定、docs/intent/
#: presented_context_reduction.md 「まはーが決めること」1)。旧既定はユーザーの
#: 反応から**既定としては大きすぎた**ので、その組はプリセット「多い」へ降格した。
#: 2万字は日本語の会話で数十往復ほど。差 4万は、圧縮の発火を「たまに・まとめて」に
#: 保てる幅 (幅が狭いほど整理の LLM 呼び出しとキャッシュの読み直しが増える)。
#:
#: 廃止したキーはエラーを出さずに無視される (エラーにしない) — 旧 DB / 旧モデル JSON との
#: データ互換:
#:
#: - ``metabolism_low_chars`` (旧 3 閾値のうち低閾値 (low)、2026-09-04 廃止): 現役の役割が
#:   「anchor 未確立時の初期読み込み量」だけに縮んでおり、発話直前の最終防衛ライン
#:   (arasuji_levels.md §15-5) が窓を残す量まで埋め直すため効く場面が無かった。
#: - ``perception_target_chars`` / ``perception_high_chars`` (知覚の提示上限の
#:   2 つの閾値、2026-09-05 導入 → 2026-09-09 廃止): 「会話を圧縮しても減らせない項目」
#:   だった操作通知と現在地でない部屋の様子が、Metabolism 実行時の知覚データの短縮
#:   (sai_memory/presented_reduction.py) で減るようになったため、専用のしきい値を
#:   持つ理由が消えた。しきい値は「残す量 / 上限」の一系統だけになった。
BUILTIN_METABOLISM_TARGET_CHARS = 20_000
BUILTIN_METABOLISM_HIGH_CHARS = 60_000

#: 閾値 (watermark) のキー名 → 組み込み既定。全体設定 / API / UI が同じ組を使うための対応表。
METABOLISM_WATERMARK_KEYS: tuple[str, str] = (
    "metabolism_target_chars", "metabolism_high_chars",
)
BUILTIN_METABOLISM_DEFAULTS: dict[str, int] = {
    "metabolism_target_chars": BUILTIN_METABOLISM_TARGET_CHARS,
    "metabolism_high_chars": BUILTIN_METABOLISM_HIGH_CHARS,
}

#: 全体設定の画面が出す閾値 (watermark) のプリセット (2026-09-09 まはーによる設計決定、数字まで確定 —
#: docs/intent/presented_context_reduction.md 「まはーが決めること」1)。
#:
#: 「デフォルト」の段は組み込み既定そのものを参照するので、ここと
#: :data:`BUILTIN_METABOLISM_DEFAULTS` は食い違えない (契約テスト
#: tests/test_metabolism_global_defaults.py が固定する)。
#: どの段も 残す量 : 上限 = 1 : 3。幅 (上限 − 残す量) が整理の頻度を決めるので、
#: 小さい段ほど整理の LLM 呼び出しとキャッシュの読み直しが増えうる — 画面は
#: この注意書きを添えて出す。
#:
#: 定義はこの一枚だけに置き、全体設定の GET (``/api/config/metabolism-defaults``)
#: が応答へ載せて画面が読む。画面側に数字を書き写すと、既定を動かしたときに
#: 「プリセットのデフォルトだけ古い」という食い違いが生まれる。
METABOLISM_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "large", "label": "多い",
        "metabolism_target_chars": 40_000, "metabolism_high_chars": 120_000,
    },
    {
        "id": "default", "label": "デフォルト",
        "metabolism_target_chars": BUILTIN_METABOLISM_TARGET_CHARS,
        "metabolism_high_chars": BUILTIN_METABOLISM_HIGH_CHARS,
    },
    {
        "id": "small", "label": "少ない",
        "metabolism_target_chars": 10_000, "metabolism_high_chars": 30_000,
    },
)

#: 全体設定の閾値 (watermark) 既定 (2026-09-03)。三層の真ん中:
#: 組み込み既定 < **全体設定** < モデル定義。キー無し / None = 未設定
#: (組み込み既定にフォールバックする)。
#:
#: 真実の置き場は DB (user_settings.METABOLISM_*_CHARS)。このモジュールは
#: DB を触らない約束なので、起動時 (saiverse_manager) と API の保存成功時に
#: ``set_global_watermark_defaults`` で写してもらう。
#:
#: **不変の写像を丸ごと差し替える** (clear → 逐次代入ではない)。読み手は
#: ``_current_global_defaults()`` で一枚の写像を取り、その一枚から閾値を解決する
#: (``resolve_metabolism_watermarks``) ので、差し替えの途中で「target は新・
#: high は旧」の混ざった組を観測しない (Codex 指摘 2026-09-03)。外から読むときは
#: ``get_global_watermark_defaults()`` を使う (この変数名は private)。
#:
#: 2026-07-30 に撤去した揮発性のグローバル上書き (会話ごとの画面に置かれ、効く範囲が
#: 不明瞭だった) とは別物 — こちらは永続の**既定**で、モデル定義に数値があれば
#: そちらが勝つ (docs/concepts/metabolism.md)。
_GLOBAL_WATERMARK_DEFAULTS: Mapping[str, int | None] = MappingProxyType(
    {key: None for key in METABOLISM_WATERMARK_KEYS}
)


def _current_global_defaults() -> Mapping[str, int | None]:
    """全体設定の閾値 (watermark) 既定の**現在の一枚** (不変)。読み手はこれを一度だけ取る。"""
    return _GLOBAL_WATERMARK_DEFAULTS


def _positive_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def set_global_watermark_defaults(values: Mapping[str, int | None]) -> None:
    """全体設定の閾値 (watermark) 既定を差し替える (2 キー以外は無視、正の整数以外は未設定扱い)。

    廃止済みのキー (``metabolism_low_chars`` / ``perception_target_chars`` /
    ``perception_high_chars``) が混ざっていてもエラーを出さずに無視する (旧 DB / 旧
    クライアントとのデータ互換)。

    新しい不変写像を作って一回の代入で差し替える — 読み手が持っている古い一枚は
    変化しない。2 つの閾値を一枚に収めているので、両方を変える保存でも
    「片方だけ新しい組」を読む瞬間が生まれない。
    """
    global _GLOBAL_WATERMARK_DEFAULTS
    _GLOBAL_WATERMARK_DEFAULTS = MappingProxyType({
        key: _positive_int_or_none(values.get(key))
        for key in METABOLISM_WATERMARK_KEYS
    })


def get_global_watermark_defaults() -> dict[str, int | None]:
    """全体設定の閾値 (watermark) 既定 (未設定は None) を 2 キーそろえて返す。"""
    current = _current_global_defaults()
    return {key: current.get(key) for key in METABOLISM_WATERMARK_KEYS}


def effective_watermark_defaults_from(
    global_defaults: Mapping[str, int | None],
) -> dict[str, int]:
    """全体既定の一枚を「キー無しのモデルが従う実効既定」(二キー) に均す。

    保存時検査は「その全体既定にしたら既存モデルはどうなるか」を調べるので、
    *提案中の* 全体既定でも同じ均し方ができる必要がある (api/routes/config.py の
    `_models_conflicting_with_defaults`)。
    """
    return {
        key: global_defaults.get(key) or BUILTIN_METABOLISM_DEFAULTS[key]
        for key in METABOLISM_WATERMARK_KEYS
    }


def get_effective_watermark_defaults() -> dict[str, int]:
    """キー無しのモデルが実際に従う既定 = 全体設定があればそれ、無ければ組み込み。

    UI の空欄プレースホルダとモデル保存時の検証 (api/routes/config.py) が使う。
    """
    return effective_watermark_defaults_from(_current_global_defaults())


def compose_watermark(
    config: Mapping[str, Any], key: str, effective_default: int,
) -> int | None:
    """モデル定義一つと既定一つから、閾値 (watermark) 一つを実行時と同じ規則で決める。

    キーが**無い**なら ``effective_default``。キーが有って ``null`` / 0 以下なら
    None = その閾値を持たない (モデル単位のオプトアウト)。数値に読めない値は
    ``effective_default`` に落ちる。全体既定の保存時に「既存モデルの部分上書きと
    矛盾しないか」を調べる側 (api/routes/config.py) もこの関数で組む — 実行時の
    解決とそこが二本に分かれると、検証は通るのに実行時は壊れる事故が起きる。
    """
    if key not in config:
        return effective_default
    val = config.get(key)
    if val is None:
        return None
    try:
        num = int(val)
    except (TypeError, ValueError):
        return effective_default
    return num if num > 0 else None


def compose_metabolism_watermarks(
    config: Mapping[str, Any], global_defaults: Mapping[str, int | None],
) -> tuple[int | None, int | None]:
    """モデル定義一つと全体既定の一枚から (target, high) を組む。"""
    effective = effective_watermark_defaults_from(global_defaults)
    target, high = (
        compose_watermark(config, key, effective[key])
        for key in METABOLISM_WATERMARK_KEYS
    )
    return target, high


def resolve_metabolism_watermarks(model: str) -> tuple[int | None, int | None]:
    """Metabolism の 2 つの閾値 (watermark: target, high) を**一枚の全体既定**から解決する。

    三層: モデル定義にキーが無いなら全体設定の既定、それも無ければ組み込み既定
    (一律)。キーが有って ``null`` / 0 以下なら None = その閾値を持たない (これは
    モデル単位のオプトアウトで、全体設定では表せない)。high が None のとき
    文字数による発火は起きず、``token_triggered`` だけが Metabolism を起こす
    (chronicle_eviction.md §4)。モデル定義に残っている廃止済みのキー
    (``metabolism_low_chars`` / ``perception_*_chars``) は読まない = エラーを出さずに
    無視される。

    全体既定は ``_current_global_defaults()`` を**一度だけ**読む。閾値を別々の
    getter で取ると、間に ``set_global_watermark_defaults`` が挟まったとき
    新旧の混ざった組になる — 組で要る呼び手 (sea/session_lifecycle.py)
    はこちらを使う。
    """
    config = MODEL_CONFIGS.get(model, {})
    return compose_metabolism_watermarks(config, _current_global_defaults())


def compose_watermark_map(
    config: Mapping[str, Any], global_defaults: Mapping[str, int | None],
) -> dict[str, int | None]:
    """2 つの閾値 (watermark) を**素のまま** (実行時の救済を掛けずに) キー付きで組む。保存時検査の入力。

    実行時の解決 (:func:`compose_metabolism_watermarks`) と同じ関数
    (:func:`compose_watermark`) を通す — 検査と実行が二本に分かれると、検証は
    通るのに実行時は壊れる組が保存できる。
    """
    effective = effective_watermark_defaults_from(global_defaults)
    return {
        key: compose_watermark(config, key, effective[key])
        for key in METABOLISM_WATERMARK_KEYS
    }


def _metabolism_chars(model: str, key: str) -> int | None:
    """閾値 (watermark) 一つを解決する (単発の getter 用。組で要るなら resolve_… を使う)。"""
    config = MODEL_CONFIGS.get(model, {})
    effective = effective_watermark_defaults_from(_current_global_defaults())
    return compose_watermark(config, key, effective[key])


def get_metabolism_target_chars(model: str) -> int | None:
    """目標閾値 (target watermark) = Metabolism 後に到達したい文字数 (``metabolism_target_chars``)。"""
    return _metabolism_chars(model, "metabolism_target_chars")


def get_metabolism_high_chars(model: str) -> int | None:
    """上限閾値 (high watermark) = Metabolism 発火の文字数 (``metabolism_high_chars``)。

    None は「文字数では発火しない」(token_triggered のみ) を意味する。
    """
    return _metabolism_chars(model, "metabolism_high_chars")


def get_metabolism_token_threshold(model: str) -> int | None:
    """Get the token threshold that triggers metabolism.

    When usage.input_tokens exceeds this value after a successful LLM call,
    metabolism is triggered. Returns None if not configured (time-based fallback).
    """
    config = MODEL_CONFIGS.get(model, {})
    val = config.get("metabolism_token_threshold")
    if val is not None:
        return int(val)
    return None


def get_max_image_embeds(model: str) -> int | None:
    """Get the maximum number of image embeds for a model.

    Returns None if not configured (no limit on image embeds).
    """
    config = MODEL_CONFIGS.get(model, {})
    val = config.get("max_image_embeds")
    if val is not None:
        return int(val)
    return None


def get_model_display_name(model: str) -> str:
    """Get display name for a model, falling back to model ID if not set."""
    config = MODEL_CONFIGS.get(model, {})
    return config.get("display_name", model)


def get_model_choices() -> list[str]:
    """Get list of available model IDs."""
    return list(MODEL_CONFIGS.keys())


def get_model_choices_with_display_names() -> list[tuple[str, str]]:
    """Get list of (model_id, display_name) tuples for UI dropdowns."""
    return [(model_id, get_model_display_name(model_id)) for model_id in get_model_choices()]


def get_model_config(model: str) -> Dict:
    return MODEL_CONFIGS.get(model, {})


def model_supports_images(model: str) -> bool:
    config = get_model_config(model)
    return bool(config.get("supports_images"))


def model_supports_audio(model: str) -> bool:
    config = get_model_config(model)
    return bool(config.get("supports_audio"))


def model_supports_video(model: str) -> bool:
    config = get_model_config(model)
    return bool(config.get("supports_video"))


def get_model_parameters(model: str) -> Dict[str, Dict[str, Any]]:
    config = get_model_config(model)
    params = config.get("parameters")
    if isinstance(params, dict):
        return params
    return {}


def get_model_parameter_defaults(model: str) -> Dict[str, Any]:
    defaults: Dict[str, Any] = {}
    for name, spec in get_model_parameters(model).items():
        if isinstance(spec, dict) and "default" in spec:
            defaults[name] = spec.get("default")
    return defaults


def get_model_system_prompt(model: str) -> str:
    """Get the additional system prompt defined in model config.

    Returns an empty string if not configured.
    """
    config = get_model_config(model)
    return config.get("system_prompt", "") or ""


def get_structured_output_backend(model: str) -> str | None:
    """Get structured output backend for a model (e.g., 'xgrammar', 'outlines')."""
    config = get_model_config(model)
    return config.get("structured_output_backend")


def supports_structured_output(model: str) -> bool:
    """Check if a model supports structured output.

    Returns True by default unless explicitly set to False in model config.
    """
    config = get_model_config(model)
    # Default to True unless explicitly set to False
    return config.get("supports_structured_output", True)


def find_model_config(query: str) -> tuple[str, Dict]:
    """Find model config by model ID or filename.

    Searches in order:
    1. Exact match on config key (filename without .json)
    2. Exact match on config["model"] value (API model name)
    3. Exact filename match from file system
    4. Partial match on model ID suffix (e.g., "qwen3-coder" matches "qwen/qwen3-coder-480b...")

    Args:
        query: Model ID, filename, or partial match

    Returns:
        Tuple of (config_key, config) or ("", {}) if not found
    """
    # 1. Exact match on config key (filename)
    if query in MODEL_CONFIGS:
        return query, MODEL_CONFIGS[query]

    # 2. Exact match on config["model"] value (API model name)
    for config_key, config in MODEL_CONFIGS.items():
        if config.get("model") == query:
            return config_key, config

    # 3. Check exact filename match - load config directly from file
    from .data_paths import get_data_paths, MODELS_DIR

    for models_path in get_data_paths(MODELS_DIR):
        config_file = models_path / f"{query}.json"
        if config_file.exists():
            try:
                config_data = json.loads(config_file.read_text(encoding="utf-8"))
                model_id = config_data.get("model", query)
                # Return the query (filename) as the resolved ID so caller knows which file was used
                # But include the actual model ID in the config for API calls
                return query, config_data
            except Exception:
                LOGGER.warning("Failed to load model config from %s", config_file, exc_info=True)

    # 4. Partial match on model ID (query is suffix or contains)
    for model_id, config in MODEL_CONFIGS.items():
        # Check if query matches the part after "/" (e.g., "qwen3-coder-480b" matches "qwen/qwen3-coder-480b")
        if "/" in model_id:
            suffix = model_id.split("/", 1)[1]
            if query == suffix or suffix.startswith(query):
                return model_id, config

    return "", {}



def _pricing_instant(at: datetime | None = None) -> datetime:
    """Normalize to UTC; legacy naive usage timestamps mean host-local time."""
    return (at or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _raw_model_pricing(model: str) -> Dict[str, Any] | None:
    config = get_model_config(model)
    pricing = config.get("pricing")
    if isinstance(pricing, dict):
        return pricing
    _, config = find_model_config(model)
    pricing = config.get("pricing") if config else None
    return pricing if isinstance(pricing, dict) else None


def _pricing_periods(pricing: Dict[str, Any]) -> list[tuple[datetime, datetime, dict]]:
    """Validate the whole schedule: ambiguous/broken schedules use base prices."""
    periods = pricing.get("periods", [])
    try:
        if not isinstance(periods, list):
            raise ValueError
        result = []
        for period in periods:
            if not isinstance(period, dict):
                raise ValueError
            start = datetime.fromisoformat(period["starts_at"])
            end = datetime.fromisoformat(period["ends_at"])
            if start.tzinfo is None or end.tzinfo is None or start >= end:
                raise ValueError
            rates = period["rates"]
            if not isinstance(rates, dict) or not rates:
                raise ValueError
            for key, value in rates.items():
                # Currency cannot change across a storage reservation or a tier.
                if key == "long_context_threshold_tokens":
                    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                        raise ValueError
                elif key.endswith("_per_1m_tokens") or key == "cache_storage_per_1m_tokens_per_hour":
                    if (not isinstance(value, (int, float)) or isinstance(value, bool)
                            or not math.isfinite(value) or value < 0):
                        raise ValueError
                else:
                    raise ValueError
            result.append((start.astimezone(timezone.utc), end.astimezone(timezone.utc), rates))
        result.sort(key=lambda period: period[0])
        if any(left[1] > right[0] for left, right in zip(result, result[1:])):
            raise ValueError
        return result
    except (KeyError, TypeError, ValueError, OverflowError):
        LOGGER.warning("Invalid pricing periods; using unchanged base pricing")
        return []


def _resolve_pricing(pricing: Dict[str, Any], periods: list, at: datetime) -> Dict[str, Any]:
    resolved = {key: value for key, value in pricing.items() if key != "periods"}
    for start, end, rates in periods:
        if start <= at < end:
            resolved.update(rates)
            # The UI states when this limited-time price stops applying.
            resolved["period_ends_at"] = end.isoformat()
            break
    return resolved


def get_model_pricing(model: str, *, at: datetime | None = None) -> Dict[str, Any] | None:
    """Return a fresh effective price snapshot, without changing model settings.

    Optional pricing.periods override base rates on [starts_at, ends_at).
    While a period applies, ``period_ends_at`` (UTC ISO-8601) names its end.
    Bounds require ISO-8601 offsets. Missing, expired or malformed schedules
    fall back to base rates. Omitted ``at`` uses now; naive legacy event times
    use the host's local timezone, matching UsageTracker's existing timestamps.
    Input-length tiers are selected by calculate_cost after date resolution.
    """
    pricing = _raw_model_pricing(model)
    if pricing is None:
        return None
    return _resolve_pricing(pricing, _pricing_periods(pricing), _pricing_instant(at))


def calculate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_ttl: str = "",
    *,
    log_details: bool = True,
    at: datetime | None = None,
) -> float:
    """Calculate cost in USD for a given token usage.

    Args:
        model: Model ID (config key)
        input_tokens: Number of input tokens (total including cached and cache_write)
        output_tokens: Number of output tokens
        cached_tokens: Number of tokens served FROM cache (cache read, discounted rate)
        cache_write_tokens: Number of tokens written TO cache
        cache_ttl: Cache TTL used ("5m" or "1h"). Affects write cost for Anthropic.
        log_details: Emit per-call DEBUG details. Estimates may disable this.
        at: Event timestamp; omitted for a current-price estimate.

    Returns:
        Cost in USD. Returns 0.0 if pricing not configured (e.g., local models).

    Note:
        Token breakdown for Anthropic:
        - cached_tokens: Read from cache (0.1x rate)
        - cache_write_tokens: Written to cache (1.25x rate for 5m, 2x rate for 1h)
        - remaining: Regular input tokens (1x rate)

        For Gemini/OpenAI (implicit caching):
        - cached_tokens: Read from cache (discounted rate)
        - cache_write_tokens: 0 (no explicit write cost)
    """
    pricing = get_model_pricing(model, at=at)
    if log_details:
        LOGGER.debug("[DEBUG] calculate_cost: model=%s, pricing=%s", model, pricing)
    if not pricing:
        if log_details:
            LOGGER.debug("[DEBUG] No pricing found for model: %s", model)
        return 0.0

    long_context_threshold = pricing.get("long_context_threshold_tokens")
    use_long_context_rates = (
        isinstance(long_context_threshold, int)
        and not isinstance(long_context_threshold, bool)
        and input_tokens > long_context_threshold
    )
    rate_prefix = "long_context_" if use_long_context_rates else ""

    input_rate = pricing.get(
        f"{rate_prefix}input_per_1m_tokens",
        pricing.get("input_per_1m_tokens", 0.0),
    )
    output_rate = pricing.get(
        f"{rate_prefix}output_per_1m_tokens",
        pricing.get("output_per_1m_tokens", 0.0),
    )
    # Cached tokens (read): use explicit cached rate if configured, otherwise same as input rate
    cached_rate = pricing.get(
        f"{rate_prefix}cached_input_per_1m_tokens",
        pricing.get("cached_input_per_1m_tokens", input_rate),
    )
    # Cache write tokens: use TTL-specific rate if available
    # A tier may set only its own 1h write rate (e.g. a dated long-context override).
    tier_1h_key = f"{rate_prefix}cache_write_1h_per_1m_tokens"
    if cache_ttl == "1h" and (tier_1h_key in pricing or "cache_write_1h_per_1m_tokens" in pricing):
        cache_write_rate = pricing.get(tier_1h_key, pricing.get("cache_write_1h_per_1m_tokens"))
    else:
        cache_write_rate = pricing.get(
            f"{rate_prefix}cache_write_per_1m_tokens",
            pricing.get("cache_write_per_1m_tokens", input_rate),
        )

    # Non-cached input tokens (input_tokens includes cached + cache_write, so subtract both)
    non_cached_input = max(0, input_tokens - cached_tokens - cache_write_tokens)

    non_cached_cost = (non_cached_input / 1_000_000) * input_rate
    cached_cost = (cached_tokens / 1_000_000) * cached_rate
    cache_write_cost = (cache_write_tokens / 1_000_000) * cache_write_rate
    output_cost = (output_tokens / 1_000_000) * output_rate

    total = non_cached_cost + cached_cost + cache_write_cost + output_cost
    currency = pricing.get("currency", "USD")
    if log_details:
        LOGGER.debug(
            "[DEBUG] Cost calculated: %.6f %s (tier=%s, non_cached_in=%d @ %.4f, cached=%d @ %.4f, cache_write=%d @ %.4f, out=%d @ %.4f)",
            total, currency, "long" if use_long_context_rates else "standard",
            non_cached_input, input_rate, cached_tokens, cached_rate,
            cache_write_tokens, cache_write_rate, output_tokens, output_rate,
        )
    return total


def calculate_cache_storage_cost(
    model: str, cached_tokens: int, ttl_seconds: float, *, at: datetime | None = None,
) -> float:
    """Estimate the full reserved TTL, prorating each effective price interval.

    ``at`` is the reservation start (now when omitted). This keeps the existing
    up-front accounting, without applying a promotional rate beyond its expiry.
    Continuous-cache refunds apply this same calculation to the unused interval.
    Auto-cache refunds remain unimplemented; stored charges are never repriced.
    See docs/intent/cache_lifecycle_control.md.
    """
    if cached_tokens <= 0 or ttl_seconds <= 0:
        return 0.0
    pricing = _raw_model_pricing(model)
    if not pricing:
        return 0.0
    start = _pricing_instant(at)
    end = start + timedelta(seconds=ttl_seconds)
    periods = _pricing_periods(pricing)
    boundaries = sorted({start, end} | {
        bound for pstart, pend, _ in periods for bound in (pstart, pend)
        if start < bound < end
    })
    total = 0.0
    for left, right in zip(boundaries, boundaries[1:]):
        rate = _resolve_pricing(pricing, periods, left).get("cache_storage_per_1m_tokens_per_hour", 0.0)
        if rate > 0:
            total += (cached_tokens / 1_000_000) * rate * ((right - left).total_seconds() / 3600.0)
    return total


def _get_required_env_vars(model: str) -> list[str]:
    """Return the environment variable names required for a model's API key.

    Returns an empty list for local models (ollama, llama_cpp) that need no key.
    For models with multiple possible keys (e.g. Gemini), returns all alternatives
    — the model is available if ANY of them is set.
    """
    config = MODEL_CONFIGS.get(model, {})
    provider = config.get("provider", "")

    # Providers that declare no authentication (local servers such as LM Studio
    # or llama.cpp, which speak the OpenAI protocol but accept any key).
    if config.get("api_key_required") is False:
        return []

    # Local models need no API key
    if provider in ("ollama", "llama_cpp"):
        return []

    # Explicit api_key_env in config takes priority. Alternates (inherited from
    # the provider via provider_ref, e.g. Gemini's free-tier key) are additional
    # accepted names — the model is available if ANY of them is set, so they
    # must be returned alongside the primary name rather than replaced by it.
    api_key_env = config.get("api_key_env")
    if api_key_env:
        names = [api_key_env]
        alternates = config.get("api_key_env_alternates")
        if isinstance(alternates, list):
            names.extend(
                alt for alt in alternates
                if isinstance(alt, str) and alt and alt not in names
            )
        return names

    # Provider / protocol defaults. A hand-written user_data config may declare
    # only an explicit protocol (no provider, no api_key_env); the factory's
    # clients then read their own default env names (e.g. the OpenAI client
    # falls back to OPENAI_API_KEY). Availability — and the secret masking in
    # saiverse/reflex_judgment.py, which asks this same table which values to
    # mask — must see those names too, so match on the explicit protocol first
    # and fall back to the legacy provider name.
    protocol = config.get("protocol")
    kind = protocol if isinstance(protocol, str) and protocol else provider
    if kind in ("anthropic", "anthropic_native"):
        return ["CLAUDE_API_KEY"]
    if kind in ("gemini", "gemini_native"):
        return ["GEMINI_API_KEY", "GEMINI_FREE_API_KEY"]
    if kind in ("openai", "openai_compat", "openai_responses"):
        return ["OPENAI_API_KEY"]
    if kind in ("xai", "xai_native"):
        return ["XAI_API_KEY"]
    if kind == "ollama_compat":
        # Local protocol: no key by default (mirrors the provider check above).
        return []

    # Unknown provider/protocol, or one that authenticates outside env keys
    # (openai_codex = OAuth) — assume available (don't hide by mistake).
    return []


def get_model_config_error(model: str) -> dict[str, str] | None:
    """Return the provider failure, including one published since model reload."""
    from .provider_configs import get_provider

    config = MODEL_CONFIGS.get(model, {})
    provider_ref = config.get("provider_ref")
    provider = get_provider(provider_ref) if provider_ref else None
    if provider and provider.get("config_error"):
        return provider["config_error"]
    return config.get("provider_config_error")


def is_model_available(model: str) -> bool:
    """Check if a model's required API key is configured.

    Returns True if:
    - The model needs no API key (local models), or
    - At least one of the required env vars is set, or
    - The provider is unknown (don't hide by mistake).
    """
    if get_model_config_error(model):
        return False
    env_vars = _get_required_env_vars(model)
    if not env_vars:
        return True
    return any(os.environ.get(var) for var in env_vars)


def required_api_key_env_names(model: str) -> list[str]:
    """このモデルの認証に使われうる環境変数名の一覧 (空 = キー不要)。

    :func:`is_model_available` と同じ表 (``_get_required_env_vars``) を公開する薄い口。
    宣言された ``api_key_env`` だけでなく、代替キー名 (``api_key_env_alternates``) と
    宣言の無い旧形式の provider 既定キー名も含む。反射判断
    (saiverse/reflex_judgment.py) が「実際に認証に使われたかもしれないキーの値」を
    ログ・例外メッセージから漏れなく伏せるために使う。
    """
    return list(_get_required_env_vars(model))


def is_local_model(model: str) -> bool:
    """Check if a model is a local model (Ollama or llama.cpp).

    Local models have zero API cost.
    Returns False if the model config is not found.
    """
    config = MODEL_CONFIGS.get(model)
    if config is None:
        return False
    return config.get("provider") in ("ollama", "llama_cpp")


def get_rate_limit_config(model: str) -> Dict[str, Any] | None:
    """Get rate limit configuration for a model.

    Returns:
        Dict with keys:
            - rpd: int (requests per day limit)
            - reset_timezone: str (timezone for daily reset, e.g. "America/Los_Angeles")
        Or None if no rate limit configured.
    """
    config = get_model_config(model)
    rate_limit = config.get("rate_limit")
    if isinstance(rate_limit, dict) and rate_limit.get("rpd"):
        return rate_limit
    return None


def get_cache_config(model: str) -> Dict[str, Any]:
    """Get cache configuration for a model.

    Returns:
        Dict with keys:
            - supported: bool (whether model supports caching)
            - default_enabled: bool (default cache state)
            - default_ttl: str (e.g., "5m", "1h")
            - ttl_options: list[str] (available TTL options)
            - type: str ("explicit" or "implicit")
            - min_tokens: int (minimum tokens for caching)
            - persist_realtime_and_recall: bool (default False) — リアルタイム
              情報と自動想起を、送った時点でペルソナのデータに残し、次の
              ターン以降も同じ位置に同じ文面で送るか
              (docs/intent/persist_realtime_and_recall.md §3)。ON にするのは
              キャッシュの境目をこちらから指定できず、キャッシュの割引が大きい
              モデル (2026-10 時点の組み込みでは Gemini 4 Argon)。
    """
    config = get_model_config(model)
    cache = config.get("cache", {})

    # Determine if caching is supported based on provider
    # Use direct config lookup to avoid ValueError when model config is missing
    provider = config.get("provider")
    default_supported = provider in ("anthropic", "gemini", "openai")

    return {
        "supported": cache.get("supported", default_supported),
        "default_enabled": cache.get("default_enabled", True),
        "default_ttl": cache.get("default_ttl", "5m"),
        "ttl_options": cache.get("ttl_options", ["5m"]),
        "type": cache.get("type", "explicit" if provider == "anthropic" else "implicit"),
        "min_tokens": cache.get("min_tokens", 1024),
        "persist_realtime_and_recall": bool(
            cache.get("persist_realtime_and_recall", False)
        ),
    }


def supports_cache(model: str) -> bool:
    """Check if a model supports prompt caching."""
    return get_cache_config(model).get("supported", False)


def get_cache_ttl_options(model: str) -> list:
    """Get available cache TTL options for a model."""
    return get_cache_config(model).get("ttl_options", ["5m"])


def get_cache_write_rate(model: str) -> float:
    """Get cache write cost rate per 1M tokens.

    For Anthropic:
        - 5m TTL: 1.25x input rate
        - 1h TTL: 2x input rate (not yet supported)

    Returns 0.0 if not configured (implicit caching has no write cost).
    """
    pricing = get_model_pricing(model)
    if not pricing:
        return 0.0
    return pricing.get("cache_write_per_1m_tokens", 0.0)
