# OpenAI Responses API 明示的プロンプトキャッシュ対応（`prompt_cache_options` / `prompt_cache_breakpoint`）

**ステータス**: 🟣 検証待ち（実装・Exit-Gate レビュー修正完了）
**関連**:
- [openai_responses_provider.md](openai_responses_provider.md)（PR 2: `openai_responses` 正規プロバイダ・GPT-6 系＋`gpt-6.3-astra`）
- [openai_responses_video.md](openai_responses_video.md)（PR 3: `gpt-6.3-astra` 動画理解 `video_read`）
- [cache_lifecycle_control.md](cache_lifecycle_control.md)（Anthropic `explicit` / Gemini `gemini_explicit` のキャッシュ管理と UI 分離）
- [persist_realtime_and_recall.md](persist_realtime_and_recall.md)（明示境界を指定できないモデル向けの代替策 — 本件では採用しない）

## 1. 背景と発見した実機症状

2026-12-13 の実機検証（`gpt-6.3-astra`、モカ `persona_9_city_a`、2 ターン連続会話・4 分間隔）で以下を確認した：

- **Turn 1**: `input_items=111`, `in_tokens=57,557`, `cached=0`, `cache_write=55,683`（`\$0.613`）
- **Turn 2**: `input_items=113`, `in_tokens=57,235`, **`cached=19,847`**, **`cache_write=36,864`**（`\$0.394`）
- 実ログ（`llm_io.log`）を `prepare_openai_messages` + `build_responses_input` で突合した結果、**`input_items[0..107]`（テキスト計 `54,313` トークン＋動画参照）は 1 バイトの差異もなく完全一致**していた。
- 最初の差分は `input_items[108]`（Turn 1 で非永続の `__realtime_context__` と `__auto_recall__` が差し込まれていた位置）。
- GPT-5.6 以降の OpenAI プロンプトキャッシュはブレークポイント単位で動作し、既定の `implicit` モードでは OpenAI が「先頭の連続 `developer` ブロック末尾（今回 `19,847` トークン）」と「入力末尾（Turn 1 の `55,683` トークン）」にブレークポイントを置く。Turn 2 で `[108..109]` の非永続メッセージが消えたことで末尾ブレークポイントが外れ、`[107]` にはブレークポイントが書かれていなかったため、先頭 `developer` ブロックの `19,847` トークンしかヒットせず、会話履歴全体（`36,864` トークン）を 1.25× 単価で毎ターン書き直す構造になっていた。

まはーの設計判断（2026-12-13）：`persist_realtime_and_recall: true`（Gemini 4 Argon 向けの最終手段）で履歴を膨らませるのではなく、OpenAI Responses API が公式提供する **明示キャッシュ（`prompt_cache_options` + `prompt_cache_breakpoint`）** に対応する。

## 2. 一次仕様の確認結果（`openai 3.7.0` OpenAPI 生成型）

`.venv` 同梱の `openai 3.7.0`（`openai.types.responses`）で公式スキーマを一次確認した：

1. **`prompt_cache_options`**（トップレベル、`PromptCacheOptions`、`gpt-5.6` 以降対応。旧モデルへ送ると HTTP 400）：
   - `mode`: `"implicit"` | `"explicit"`。`"explicit"` にすると自動 implicit ブレークポイントが無効化され、明示ブレークポイントのみが使われる（明示ブレークポイントが 0 個ならキャッシュ書き込み自体を行わず通常 1.0× 入力になる）。
   - `ttl`: 現行スキーマの唯一のサポート値は `"30m"`（省略時既定も `"30m"`。キャッシュの最小保持時間）。
2. **`prompt_cache_breakpoint`**（コンテンツブロック内、`PromptCacheBreakpoint`）：
   - 厳密な形状は **`{"mode": "explicit"}`** のみ（`ttl` フィールドは持たず、リクエストの `prompt_cache_options.ttl` を継承する。トークンブロック丸めなしの厳密境界）。
   - **付与可能なコンテンツブロック種別は `input_text` / `input_image` / `input_file` のみ**。
   - `output_text`（`assistant` メッセージ）、`input_audio`、`input_video_reference`、`function_call`、`function_call_output`（文字列）、`configuration_update` には付与不可（付与すると HTTP 400）。
3. **書き込み上限と照合ルール**：
   - 1 リクエストあたりの新規キャッシュ書き込みは **最大 4 ブレークポイント**（`mode: "explicit"` 時は最新の最大 4 個、`mode: "implicit"` 時は implicit 1 個＋最新の最大 3 個）。
   - **重要（照合の罠回避）**: `mode: "explicit"` では **現在リクエスト内に `prompt_cache_breakpoint` が付いている位置だけがキャッシュ照合候補になる**（Anthropic のような暗黙の 20 ブロック後方探索はない）。したがって、前ターンで書き込んだ位置を次ターンで剥がすとキャッシュミスする。**現在ターンの安定末尾だけでなく直前の安定位置にもマーカーを残す**必要がある。

## 3. 不変条件

1. **既存 Anthropic / Gemini キャッシュ管理との完全非干渉（`type: "openai_explicit"`）**:
   - SAIVerse 既存の `cache.type == "explicit"` は Anthropic 専用の `5m`/`1h` TTL UI・keepalive 予約・`ContextPreviewModal` 表示と結合している。
   - Gemini が `"gemini_explicit"` を採った前例にならい、OpenAI Responses 明示キャッシュは **`cache.type = "openai_explicit"`** とする。
   - これにより Anthropic の 5m/1h セレクタ・keepalive・`enable_cache` トグルには一切干渉しない。
   - `sea/session_lifecycle.py:get_anchor_validity_seconds` のみ `cache_type == "openai_explicit"` に対して OpenAI の 30 分最小 TTL と整合する **`1800` 秒** を返す（既存の 1200 秒だと 20 分時点でキャッシュ生存中に head 再構築が走ってしまうため。Anthropic 用の `"5m"` / `"1h"` は絶対に読まない）。`touch_anchor_after_llm_call` は既存の Anthropic `"explicit"` 限定スキップを維持し、`openai_explicit` は成功時に無条件で anchor を touch する（`< 1024` tokens や `mode="implicit"` 上書き時に anchor 更新が止まるのを防ぐ）。
   - `api/routes/config.py:save_model_from_chat` では対象モデルの `cache.type == "openai_explicit"` なとき、ChatOptions の Anthropic 用 `req.cache_enabled` / `req.cache_ttl`（`"5m"` / `"1h"`）で `cache` を上書きしないガードを入れる（`"5m"` 汚染による HTTP 400 防止）。
2. **レガシーモデル・カスタムプロキシの安全保護（opt-in ゲート）**:
   - `OpenAIResponsesClient` は `explicit_prompt_cache: bool = False`（既定 `False`）を持ち、`llm_clients/factory.py` がモデル設定の `cache.type == "openai_explicit"` を検出したときのみ `explicit_prompt_cache=True` を渡す。
   - 同梱の GPT-6 系 8 モデル（`gpt-6.3-astra`, `responses-gpt-6.2-astra`, `responses-gpt-6.2-sol`, `responses-gpt-6.1-sol`, `responses-gpt-6.1-terra`, `responses-gpt-6-astra`, `responses-gpt-6-luna`, `responses-gpt-6-sol`）に `"cache": {"supported": true, "type": "openai_explicit", "default_enabled": true, "default_ttl": "30m", "ttl_options": ["30m"], "min_tokens": 1024}` を追加する。
   - ユーザーが `openai_responses` 上に旧モデル（GPT-5.5 以前等）や互換プロキシを手動定義しても、`cache.type` を明示しない限り `prompt_cache_options` / `prompt_cache_breakpoint` は一切送らず HTTP 400 を防ぐ。
   - `llm_clients/factory.py` は `get_cache_config()` の `"5m"` 既定値をそのまま渡さず、raw `config.get("cache")` が `type == "openai_explicit"` かつ `default_enabled is not False` のときだけ `explicit_prompt_cache=True` と検証済み TTL（`"30m"` のみ許容、それ以外は警告の上 `"30m"` 補正）を渡す。
   - `OpenAIResponsesClient` 側でも `prompt_cache_ttl` と `request_kwargs` / `extra_body` 内の `prompt_cache_options` を汎用コピーループより前に `pop` して厳密検証する：
     - 非 dict は警告して無視。
     - `mode == "implicit"` なら自動ブレークポイント付与を完全に抑止し、検証済みの `prompt_cache_options` を通す（オプトアウト可能）。
     - `mode == "explicit"` なら `explicit_prompt_cache=False` でも明示ブレークポイント付与を有効化する。
     - `ttl` は現在 OpenAI OpenAPI が許容する `"30m"` のみ通過させ、不正値（例：Anthropic 用の `"5m"` / `"1h"`）は警告して `"30m"` へ補正する（HTTP 400 防止）。
   - `OpenAICodexClient`（ChatGPT OAuth/SIWC 経路）には一切手を触れない。
3. **スキーマ適合と入力非破壊**:
   - `prompt_cache_breakpoint: {"mode": "explicit"}` は `type == "message"` かつ `role in ("developer", "user")` の要素のうち、`content` 配列内で末尾から探索して最初に見つかる **`type in ("input_image", "input_file")`** または **非空テキストの `type == "input_text"`（`isinstance(text, str) and bool(text)`）** のブロックにのみ付与する。空文字列のプレースホルダ `{"type": "input_text", "text": ""}` には付与しない。
   - `input_video_reference` や `input_audio` が末尾にあるメッセージ（例：`[input_text, input_video_reference]`）では、必ず手前の `input_text` ブロックに付与し、`input_video_reference` / `input_audio` には絶対に付与しない。動画のみ・音声のみで適格ブロックが無いメッセージはスキップする。
   - 付与時は必ず part dict（および親の content list / item dict）を浅くコピーし、呼び出し元の `messages` を破壊しない。
4. **最大 4 ブレークポイント配置規則（1 Head + 最大 3 安定履歴末尾）**:
   - 1 リクエストに付与する `prompt_cache_breakpoint` は **最大 4 個** に厳密制限する（初回コールドスタート時に先頭 `developer` ブロックが「最新 4 件」から押し出されるのを防ぎ、同時に 4 個上限制約も満たす）。
   - **動的領域（非永続領域）の検出**:
     - `prepare_openai_messages` の `keep_metadata_keys` に `("__realtime_context__", "__auto_recall__")` を追加する（`OUTPUT_PHASES_METADATA_KEY` と並べる）。
     - `build_responses_input` で `__realtime_context__` または `__auto_recall__` を持つメッセージから生成された最初の `input_items` 要素を特定する（`output_phases` 分割や `configuration_update` 挿入によるインデックスずれを防ぐため、`insert_configuration_update_format` 実行後に要素参照で位置を確定する）。
   - **配置アルゴリズム**:
     1. **Head アンカー（最大 1 枠）**: 先頭の連続する `role == "developer"` メッセージ群のうち、最後の適格メッセージ（`head_bp_idx`）。`post_dev_start` は先頭連続 `developer` 群の直後。
     2. **安定履歴領域の上限 `stable_limit_exclusive`**:
        - 動的要素が存在する（`first_dynamic_index is not None`）場合：`stable_limit_exclusive = first_dynamic_index`。
        - 動的要素が無い（Sluice の `configuration_update` 付き呼び出し、単発要約、リアルタイム情報・自動想起ともに OFF の会話など）場合：
          - 末尾に `role == "user"` メッセージ（およびその直前の `configuration_update`）がある場合はそれらを除いた位置を `stable_limit_exclusive` とする（`input_items` 長が 1 かつ `head_bp_idx is None` の単発 1 件ユーザー呼び出しでは `stable_limit_exclusive = 0` → ブレークポイント 0 個＋`mode: "explicit"` により、使い捨て単発呼び出しへの無駄な 1.25× `cache_write` 課金も防ぐ）。
          - 末尾が `user` 以外（例：`assistant` / `function_call_output`）の場合は末尾手前（`configuration_update` が末尾にあればその手前）までを安定領域とする。
     3. **履歴フロンティア＋長期 stride アンカー（残枠：Head ありなら最大 3 枠、Head なしなら最大 4 枠）**:
        - `range(post_dev_start, stable_limit_exclusive)` に含まれる適格メッセージ列を `eligible`（長さ `m`）とする。
        - 残枠 `slots`（Head ありなら `3`、Head なしなら `4`）に対し：
          - `m <= slots` なら `eligible` 全件を採用する。
          - `m > slots` なら、直近 `slots - 1` 件（Head ありなら `eligible[-2:]`＝直近 2 件、Head なしなら `eligible[-3:]`）を確保し、残り 1 枠を **決定論的な長期 stride アンカー** `eligible[((m - slots) // 8) * 8]`（`stride = 8`）に割り当てる。
        - これにより、リクエスト内最大 4 ブレークポイント上限とコールドスタート時の Head 書き込み保証を維持したまま：
          - 同一 Pulse 内のスペルループ（+0 シフト）および通常会話（+1 シフト）では直近 2 枠（`m-2`, `m-1`）で前ターンの厳密フロンティアに 100% ヒットする（先頭 `developer` なしの列では直近 3 枠となり +2 シフトまで厳密ヒット）。
          - 知覚バッチやスペル結果が重なる +2〜+7 シフトのターンでも、8 件グリッド上の `stride` アンカーが前ターンまでに書き込まれたキャッシュを拾い、Head のみ（19k）への全落ちを防ぐ（未書き込みの stride 境界を跨ぐ +3 以上のバースト時のみ Head にフォールバックし、次ターンで即座に新フロンティアへ復帰する）。
          - Sluice（`configuration_update`＋末尾抽出プロンプト）でも、安定履歴領域がライブ会話の直前フロンティアと一致するため、ライブ会話のキャッシュをそのまま引き継いでヒットする。
5. **単発呼び出し・キャッシュ無効時でも安全**:
   - `explicit_prompt_cache=True` で `body["prompt_cache_options"]` を組み立てる際、既定値は `{"mode": "explicit", "ttl": "30m"}`（`cache.default_ttl` 由来、または `request_kwargs` 指定値を尊重）。
   - ブレークポイントが 0 個になった場合も `mode: "explicit"` を送ることで、OpenAI 側の自動 `implicit` 書き込み（1.25×）を避けて通常入力（1.0×）で処理される。

## 4. 変更対象ファイル

1. `llm_clients/openai_responses_wire.py`:
   - `DYNAMIC_CACHE_METADATA_KEYS = ("__realtime_context__", "__auto_recall__")`（定数）
   - `build_responses_input(..., dynamic_items_out: Optional[List[Dict[str, Any]]] = None)` — 既存呼び出しと 100% 後方互換のまま、動的メッセージ由来の生成アイテム参照を収集。
   - `apply_explicit_prompt_cache_breakpoints(input_items, *, dynamic_items=None) -> int` — 純粋関数として最大 4 ブレークポイント配置ロジックを実装（`input_text` / `input_image` / `input_file` のみ対象、非破壊コピー）。
2. `llm_clients/openai_responses.py`:
   - `OpenAIResponsesClient.__init__` に `explicit_prompt_cache: bool = False`, `prompt_cache_ttl: Optional[str] = None` を追加。
   - `_prepare_messages` の `keep_metadata_keys` に `DYNAMIC_CACHE_METADATA_KEYS` を追加。
   - `_build_body_with_video_refs` で `prompt_cache_options`（`request_kwargs` / `extra_body` との優先関係・バリデーション）と `apply_explicit_prompt_cache_breakpoints` を統合（`insert_configuration_update_format` の後に配置）。
   - 送信ログ `POST ...` に `cache_mode=... cache_bps=...` を追加し、実機ログで明示キャッシュの稼働とブレークポイント数を一目で確認できるようにする。
3. `llm_clients/factory.py`:
   - `protocol == "openai_responses"` 分岐で `config.get("cache")` を読み、`type == "openai_explicit"` かつ `default_enabled is not False` のとき `explicit_prompt_cache=True`（および `default_ttl` があれば `prompt_cache_ttl`）を渡す。
4. `sea/session_lifecycle.py`:
   - `get_anchor_validity_seconds` に `if cache_type == "openai_explicit": return 1800` を追加（Anthropic の `"5m"` / `"1h"` は読まず、OpenAI の 30 分最小 TTL と整合する固定 `1800` 秒を返す）。
5. `api/routes/config.py`:
   - `save_model_from_chat` で `cache.type == "openai_explicit"` のモデルに対して ChatOptions の Anthropic 用 `req.cache_enabled` / `req.cache_ttl` が上書きされないようガードする。
6. `builtin_data/models/*.json`（8 ファイル）:
   - `gpt-6.3-astra.json` および `responses-gpt-6-*.json` 7 件に `"cache"` ブロックを追加（LF 維持）。
7. `docs/overview/in_flight.md` / `docs/reference/providers.md`:
   - 進行中案件の登録とプロバイダ仕様の同期。
8. `tests/llm_clients/test_openai_responses_explicit_cache.py`（新規）:
   - 実ログ再現テスト（モカ Turn 1→Turn 2→Turn 3 相当：動画 `input_video_reference` 末尾、知覚繰り上がり、リアルタイム情報・自動想起の消滅で、Turn 2 に Turn 1 のフロンティア位置が必ず残ること）。
   - Sluice（`configuration_update` + 抽出プロンプト）でライブ会話とブレークポイント位置が一致すること。
   - スペルループ（同一 Pulse 内 2 周目以降）で動的領域の手前に固定され続けること。
   - `input_audio` / `input_video_reference` / `output_text` / `function_call` / `function_call_output` / `configuration_update` に絶対に `prompt_cache_breakpoint` が付かないこと。
   - 動画のみ（テキストなし）ユーザー発言をスキップして手前の適格メッセージに打つこと。
   - 1 リクエスト最大 4 ブレークポイント上限（Head 1 + 履歴末尾最大 3、Head なしなら最大 4）。
   - 単発 2 メッセージ（`developer` + `user`）→ Head のみ 1 個、単発 1 メッセージ（`user` のみ）→ 0 個＋`mode: "explicit"`。
   - レガシー／カスタムモデル（`explicit_prompt_cache=False`）では `prompt_cache_options` も `prompt_cache_breakpoint` も一切送らないこと。
   - `request_kwargs` による `mode: "implicit"` オプトアウト／`mode: "explicit"` オプトイン。
   - 呼び出し元の `messages` / `content` dict が破壊されないこと。
   - `factory.py`・全 8 モデル JSON・`get_cache_config`・`get_anchor_validity_seconds`（1800s）・Anthropic keepalive / `cache-status` との非干渉。

## 5. 経緯

- 2026-12-13: `gpt-6.3-astra` 実機検証で Turn 2 のキャッシュヒットが `19,847 / 57,235`（`developer` ブロック末尾のみ）に留まる事象をログから特定。原因は GPT-5.6+ の `implicit` キャッシュ末尾ブレークポイントが非永続のリアルタイム情報・自動想起の後ろに置かれ毎ターン外れていたこと。まはーと明示キャッシュ（`prompt_cache_breakpoint`）採用を合意し、本 intent を起草。
- 2026-12-13: Entry-Gate 設計レビュー（`REVISE`）の指摘 4 件（`default_ttl="5m"`/`save_model_from_chat` 汚染ガード、`request_kwargs` の `prompt_cache_options` 先行 `pop`・検証、4 枠上限内での `stride=8` 長期アンカー導入、空 `input_text` のスキップ）とリポジトリ横断 grep をすべて反映して実装。
- 2026-12-13: オフライン回帰テスト＋実ログ再生ドライラン・Exit-Gate コードレビュー（P1 ゼロ、P2 2 件＋Minor 4 件を修正反映）を完了し、検証待ちへ移行。
