# OpenAI Responses API 正規プロバイダ導入と GPT-6.3 Astra 対応（PR 2）

**ステータス**: 🟣 検証待ち（PR 2 実装・Exit-Gate レビュー承認済み）
**関連**:
- [phase_response_ui_and_tts.md](phase_response_ui_and_tts.md)（PR 1: Phase 3 段階 UI・Pulse 連結・TTS 打ち切り — 完了・マージ済み）
- [model_provider_management.md](model_provider_management.md)（プロバイダ管理・使用量帰属・予約ヘッダー関所）
- [model_picker.md](model_picker.md)（モデル選択 UI の並べ方と `current_models`）
- [meta_muse_audio_video.md](meta_muse_audio_video.md)（音声 MP3 正規化・ネイティブメディア送信）
- [system_notice_delivery.md](system_notice_delivery.md)（合言葉付き途中通知と前方一致キャッシュ保護）

## 1. 背景と目的

SAIVerse の従量課金 OpenAI プロバイダ（`openai` / `openai_compat`）は Chat Completions API を使用しており、GPT-6 世代以降および最新の `gpt-6.3-astra` が提供する以下の機能を活用できていない。

1. **Phase 分け応答（`commentary` / `final_answer`）**: PR 1 で受け皿（3 段階折りたたみ UI・TTS 打ち切り・SAIMemory 送り返し）が完成したが、従量課金 API キー経路には Responses API クライアントが存在しない。
2. **GPT-6.2+ キャッシュ経済とキャッシュ破壊なしの構造化出力**: GPT-6.2 以降の Responses API ではトップレベル `instructions` が `input` の末尾に展開されキャッシュ対象外となるため、再利用する head は `input` 先頭の `developer` メッセージに置く必要がある。また GPT-6 以降では `configuration_update` 入力アイテムにより、トップレベル `text.format` を変えず（＝キャッシュ前方一致を壊さず）会話途中で構造化出力へ切り替えられる。
3. **`gpt-6.3-astra` ネイティブ音声入力**: Responses API の `input_audio`（`audio_url: "data:<mime>;base64,..."`、`.mp3`/`.ogg`/`.wav`/`.m4a`/`.webm` 対応）での音声理解。
4. **`verbosity` パラメータの UI 有効化**: 既存の GPT-6 モデル定義は `verbosity` に `"client_support": ["responses"]` を宣言済みだが、`api/routes/config.py` が `"chat"` をハードコードしているため画面に出せていなかった。

本 intent は、3 段階ロードマップの **PR 2** として、公式 API キー認証の正規 Responses API プロバイダ（`openai_responses`）と GPT-6 系＋`gpt-6.3-astra`（テキスト・画像・音声）を非破壊で導入する。`gpt-6.3-astra` の動画理解（`video_read` `server` モード＋OpenAI Files API ライフサイクル）は後続の **PR 3** に分離する。

## 2. 確定事項（まはー合意 2026-12-12）

1. **非破壊レイアウト（案 B-1）**:
   - 既存の `builtin_data/providers/openai.json`（`id: "openai"`, `protocol: "openai_compat"`）と既存モデル設定キー（`gpt-6.2-astra` 等）は一切改名・破壊せず残す。`openai.json` の変更は `display_name` を `"OpenAI (Chat Completions)"` にする点のみ。
   - 新規プロバイダ `builtin_data/providers/openai_responses.json`（`id: "openai_responses"`, `display_name: "OpenAI"`, `protocol: "openai_responses"`, `base_url: "https://api.openai.com/v1"`, `api_key_env: "OPENAI_API_KEY"`）を正規 OpenAI スロットとして追加する。
   - `saiverse/model_picker.py` の `FIXED_GROUP_ORDER` で `"openai_responses"` を `"openai"` / `"openai_codex"` の前に置く。
   - `frontend/src/components/common/ModelPicker.tsx` と `frontend/src/i18n/messages.json` も合わせて更新し、ボタン表示が `"OpenAI"`（`openai_responses`）／`"OpenAI (Chat Completions)"`（`openai`）／`"OpenAI (Codex)"`（`openai_codex`）で衝突しないようにする。
2. **対象モデル範囲（GPT-6 以降のみ）**:
   - Responses API 同梱モデルは GPT-6 世代以降に限定する。GPT-5.6 以前は Chat Completions（`openai`）のまま維持する。
   - 新規追加する 8 モデル定義:
     - `gpt-6.3-astra`（Responses 専用キー、`supports_images: true`, `supports_audio: true`, `supports_video: false`）
     - 既存 GPT-6 系 7 モデルの Responses 版（別設定キーで共存）: `responses-gpt-6.2-astra` / `responses-gpt-6.2-sol` / `responses-gpt-6.1-sol` / `responses-gpt-6.1-terra` / `responses-gpt-6-astra` / `responses-gpt-6-luna` / `responses-gpt-6-sol`
   - `openai_responses.json` の `current_models` は `gpt-6.3-astra` を先頭に、`responses-gpt-6.2-astra`, `responses-gpt-6.2-sol`, `responses-gpt-6.1-sol`, `responses-gpt-6.1-terra`, `responses-gpt-6-astra`, `responses-gpt-6-luna` の 7 つを並べる（`responses-gpt-6-sol` は `openai.json` と同じく「他のモデル」枠）。
3. **構造化出力のキャッシュ保護**:
   - GPT-6 以降限定のため、通常応答からの JSON 突き返し／リトライ機構はスコープ外とする。
   - Responses API の `configuration_update` を使い、既存会話プレフィックスを壊さず構造化出力を行う。
4. **動画対応の境界**:
   - `gpt-6.3-astra` の `supports_video` は PR 2 では `false` とし、動画は既存フォールバック（要約テキスト注記）を維持する。`video_read` `server` モード＋Files API 管理は PR 3 で実装する。

## 3. 不変条件

1. **GPT-6.2+ キャッシュ前方一致の保護**:
   - `OpenAIResponsesClient` は、再利用される head を含む system メッセージを **トップレベル `instructions` には絶対に置かず**、`input` の `role: "developer"` メッセージとして元の順序で配置する。
   - 会話途中のシステム通知（head より後ろの `role: "system"`）は `accepts_mid_conversation_system("openai_responses", config) == False` により、`present_system_notices` で元の位置に合言葉付き `<system pass="...">` user メッセージへ変換する（不変条件 5・6 準拠、`openai_codex` と同一）。
   - `store` は常に `false` とする（ステートレス運用・Zero Data Retention 整合）。
2. **キャッシュを壊さない構造化出力（`configuration_update`）**:
   - 会話プレフィックスを引き継ぐ構造化呼び出し（元の `messages` に `HEAD_MESSAGE_KEY` が含まれる、または `input` に先行の `assistant` / `function_call` / `function_call_output` アイテムが存在する場合）では、トップレベル `text.format` を設定せず（通常会話と同じ `text` 形を保ち）、`{"type": "configuration_update", "text": {"format": {"type": "json_schema", "name": ..., "strict": True, "schema": ...}}}` を末尾の `user` メッセージ直前（末尾が `user` でなければ `input` 末尾）へ挿入する。
   - 会話プレフィックスを持たない単発の構造化呼び出し（`HEAD_MESSAGE_KEY` なし・先行ターンなし）では、トップレベル `text.format` に `json_schema` を設定する（単発呼び出し同士のキャッシュと互換性を両立）。
   - 構造化応答のパース時は、`output_phases` に `final_answer`（または phase なし）メッセージがあればそちらを最優先で解析し、`commentary` 内の `{...}` 断片による誤パースを防ぐ。さらに必須キー検証（`_validate_required_schema_keys` 相当）を通して欠損時に `InvalidRequestError` を送出する。
3. **Responses ワイヤ層の一元化（重複実装の禁止）**:
   - SSE バイト増分デコード・イベント集約・Phase 境界通知・`output_phases` 検証・`usage`（`cached_tokens` + `cache_write_tokens`）抽出・ツール変換・メッセージ降ろしは共通モジュール `llm_clients/openai_responses_wire.py` に 1 か所で持つ。
   - `OpenAICodexClient` と `OpenAIResponsesClient` の双方がこの共通モジュールを使い、`OpenAICodexClient` の既存動作（`instructions` 配置・OAuth/SIWC・既存例外型・既存テスト全件）を一切壊さない。
4. **既存設定・既存モデルの非破壊互換**:
   - `openai`（`openai_compat`）および `openai_codex` の既存モデル設定・価格・動作は変更しない。
   - 既存のペルソナ設定（`gpt-6.2-astra` 等を保存済み）はそのまま動き続ける。
5. **セキュリティ・キャンセル・使用量帰属の同格性**:
   - `default_headers` および `request_kwargs.extra_headers` は `llm_clients/openai.py` と同一の `_strip_reserved_headers` 関所を通す（`Authorization` / `OpenAI-Organization` / `OpenAI-Project` 等の上書き防止）。
   - HTTP クライアントは `httpx.Client` に `install_cancellable_transport` を噛ませ、`ExecutionCancelledException` で即時中断可能とする。エラー本文や診断ログに API キーが漏れないよう秘匿する。
   - `usage` は `client.config_key` 帰属で `_store_usage(input_tokens=..., output_tokens=..., cached_tokens=..., cache_write_tokens=...)` へ記録する。OpenAI Responses API の `input_tokens` は `cached_tokens` と `cache_write_tokens` を内包するため（一次確認済み）、`saiverse/model_configs.py: calculate_cost` の `non_cached_input = max(0, input_tokens - cached_tokens - cache_write_tokens)` と厳密一致し、`sea/runtime_context.py` のキャッシュ書込試算 (`estimated_cost_worst_usd`) とも整合する。なお PR 2 でも PR 1 と同じく DB マイグレーションは行わず、`LLMUsageLog` には計算済みの `COST_USD` と `CACHED_TOKENS` を保存する（`cache_write_tokens` 単独列の永続化はスコープ外）。
6. **推論中のサンプリングパラメータ抑止**:
   - OpenAI GPT-6 移行ガイドに従い、`reasoning_effort` が `"none"` のときだけ `temperature` / `top_p` を送る。`"none"` 以外（`"minimal"` / `"low"` / `"medium"` / `"high"` / `"xhigh"` / `"max"`）または未指定時は `temperature` / `top_p` を送らない（Chronicle 生成等の固定 `temperature=0.3` 呼び出しでの 400 防止）。

## 4. 各層の設計

### 4.1 共通 Responses ワイヤ層（`llm_clients/openai_responses_wire.py` 新設）

`llm_clients/openai_codex.py` から純粋な Responses API ワイヤ処理を切り出し、`OpenAICodexClient` と `OpenAIResponsesClient` で共用する。

- `HttpxResponseAdapter`: `httpx.Response` を `.iter_content()` / `.ok` / `.status_code` / `.headers` / `.text` / `.close()` に適合（`openai_codex.py` から移動し再公開）。
- `ResponsesStreamFailedError(RuntimeError)`: `response.failed` / `response.incomplete`（`content_filter` 等）の構造化詳細（`error_dict`, `reason`, `status`）を運ぶ内部例外。`OpenAIResponsesClient` は `SafetyFilterError` / `ContextLengthExceededError` / `RateLimitError` / `ServerError` 等へ変換し、`OpenAICodexClient` は従来どおり `RuntimeError(f"Codex response failed: ...")` に写す。
- `iter_sse_events(resp)`: `codecs.getincrementaldecoder("utf-8")(errors="replace")` による UTF-8 マルチバイト安全な SSE パーサ。
- `iter_responses_chunks(resp, *, log, diagnostics=None, token_to_redact=None)`:
  - `response.output_text.delta` / `.done`、`response.reasoning_summary_text.delta` / `response.reasoning_text.delta`、`response.output_item.added` / `.done`、`response.function_call_arguments.delta`、`response.completed`、`response.incomplete`、`response.failed` を処理。
  - `phase` 通知を境界 `"\n"` より前に yield し、`str` 連結 == `state["text"]` の不変条件と `output_phases` 検証を維持。
  - `response.completed` と `response.incomplete` の双方から `usage`（`usage_input`, `usage_output`, `usage_cached`, **`usage_cache_write`** = `input_tokens_details.cache_write_tokens`）と `output`（`output_text` および `refusal` パート）を抽出し、`incomplete_reason`（`max_output_tokens` / `content_filter` 等）と `refusal_text` を `state` に保持する。課金が発生した応答の `usage` は打ち切り・拒否時でも落とさない。
- メッセージ・パート・ツール変換:
  - `flatten_content_text(content)`
  - `user_content_to_responses_parts(content, *, log)`: `text` → `input_text`、`image_url` → `input_image`、Responses 形式 `input_audio`（`audio_url` / `file_id`）の素通し、さらに万一 Chat Completions 形式 `{"type": "input_audio", "input_audio": {"data": ..., "format": ...}}` が渡った場合も `{"type": "input_audio", "audio_url": "data:<mime>;base64,..."}` へ正規化。
  - `to_responses_tools(tools, *, log)` / `to_responses_tool_choice(tool_choice)`: Chat Completions `function` ツール定義および `{"type": "function", "function": {"name": ...}}` の `force_tool_choice` を Responses API のフラット形式へ変換。既にフラットな定義や組み込み型ツール（将来の `video_read` 等）も素通し可能。
  - `build_responses_input(messages, *, passphrase="", system_placement="developer", log)`: `system_placement="developer"` なら `role == "system"` を `{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": ...}]}` として `input` 内に配置し `instructions=""` を返す。`system_placement="instructions"` なら `OpenAICodexClient` と完全同一の `instructions` 収集を行う。`assistant` の `output_phases` 送り返し・`tool_calls`・`tool`（`function_call_output`）・合言葉伏せ字を両クライアントで共通適用。
  - `OpenAICodexClient` の既存プライベートメソッド（`_iter_chunks`, `_build_input`, `_build_body`, `_user_content_to_parts`, `_to_responses_tools`, `_HttpxResponseAdapter`, `_extract_json_object_candidate`）は互換の委譲ラッパ／再公開として維持し、既存テストのモンキーパッチや直接呼び出しを壊さない。
  - `extract_json_object_candidate(text)` / `parse_structured_output(state, response_schema, *, log)`: `output_phases` 内の `final_answer`（または phase なし）テキストを最優先で解析し、次に `message_texts[-1]`、最後に全文を試す。必須キー検証（`validate_required_schema_keys`）も行う。

### 4.2 公式 `OpenAIResponsesClient`（`llm_clients/openai_responses.py` 新設）

- **認証・接続**:
  - `api_key_env`（既定 `"OPENAI_API_KEY"`）または明示 `api_key`（`api_key_required: false` のプレースホルダ対応）。未設定時は `AuthenticationError`。
  - `base_url`（既定 `"https://api.openai.com/v1"`）の末尾スラッシュを整え `{base_url}/responses` へ POST。
  - `default_headers` と `request_kwargs.extra_headers` を `_strip_reserved_headers` で検疫し、小文字正規化で重複ヘッダーを防ぐ（`extra_headers` が `default_headers` を上書き）。
  - `timeout`（既定 `300.0` 秒、モデル設定の `timeout` で上書き可）。`install_cancellable_transport(httpx.Client(timeout=effective_timeout, follow_redirects=False))`。
  - リトライは `openai_runtime.call_with_retry`（`MAX_RETRIES=3`, `INITIAL_BACKOFF=1.0`）で **HTTP 応答開始前（ストリームチャンクを 1 つも yield する前）に限定して** 429 / 5xx / ネットワーク・タイムアウトを一元リトライする（途中出力後の二重生成を防止、401/402/400/中断は即終了）。`openai` SDK 例外には依存せず、`httpx` のステータスコード・エラー JSON の `error.code`・`is_context_length_error` から `llm_clients/exceptions.py` の適切なサブクラス（`ContextLengthExceededError` / `PaymentError` / `RateLimitError` / `LLMTimeoutError` / `ServerError` / `AuthenticationError` / `SafetyFilterError` / `InvalidRequestError`）へ変換し、送った API キー文字列をエラー文から確実に赤塗り秘匿し、`resp.close()` を `finally` で保証する。
- **パラメータとボディ構築（`_build_body`）**:
  - 常に `"store": False`, `"stream": True`（同期 `generate` も SSE ストリームを消費して集約することで、長考モデルでのアイドルタイムアウトや `output_phases` / reasoning 取得の経路を一本化）。
  - `configure_parameters` で受け付けるキー:
    - `reasoning_effort`（`"none"`, `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`）→ `effort == "none"` 時は `{"effort": "none"}` のみ、それ以外（`"minimal"` 以上または未指定）は `{"summary": "auto", ...}` とする。
    - `verbosity`（`"low"`, `"medium"`, `"high"`）→ `body["text"]["verbosity"]`（`configuration_update.text` は `format` のみを持つため、トップレベル `text.verbosity` と衝突・消失しない）。
    - `max_output_tokens`（互換のため `max_completion_tokens` / `max_tokens` も受け付け、`max_output_tokens` に正規化）。さらに **`generate(..., max_output_tokens=...)` / `generate_stream(..., max_output_tokens=...)` の per-call `max_output_tokens` をインスタンス値より優先して送信し、`response_token_limit()` は `None`（基底実装のまま）を返す**（`GeminiClient` と同一契約。これにより `sea/sluice.py` が `max_output_tokens=4096` を渡したときにモデル上限 `128000` で入力予算が不当に削られず、Sluice の出力暴走抑止も効く）。
    - `temperature` / `top_p`（`effort == "none"` のときだけ送信、それ以外は落とす）
    - `parallel_tool_calls`（ツール送信時）
    - `prompt_cache_key`（指定されていれば送信）
  - `request_kwargs` のうち非予約の追加ボディ項目（`extra_body` 含む）もマージ（`extra_headers` / `timeout` は接続オプションへ分離）。
  - 構造化出力（`response_schema` あり・`tools` なし）:
    - **`has_head_message = any(is_head_system_message(m) for m in messages)` は必ず `prepare_openai_messages`（`metadata` 除去）より前に評価する。**
    - `has_cached_prefix`（`has_head_message`、または `input_items` に `assistant` / `function_call` / `function_call_output` あり）なら、トップレベル `text.format` は触れず `configuration_update` を末尾 `user` メッセージ直前（末尾が `user` でなければ `input` 末尾）に挿入。
    - それ以外はトップレベル `body["text"]["format"]` に設定。
  - `generate_stream` / `generate` / `generate_with_tool_detection` / `prefer_minimal_reasoning` / `tool_spec_format`（`"openai"`）を実装。
    - `prefer_minimal_reasoning()`: `OpenAIClient` と同じく、設定済みの `reasoning_effort` は上書きせず、未設定モデルでも下限（`"none"` / `"minimal"` / `"low"`）を推測しない安全動作とする。
    - ツールモードで `function_calls` と可視本文 `state["text"].strip()` の双方が存在する場合は `{"type": "both", "content": ..., "tool_name": ..., "tool_args": ..., "raw_tool_call": ...}` を格納し（`sea/runtime_llm.py:6725, 7095` 対応）、ツール前の `commentary` 本文を消さない（本文が空なら `{"type": "tool_call", ...}`）。
    - `incomplete_reason == "content_filter"` または `refusal_text` 検出時は、`usage` 記録後に `SafetyFilterError` を送出する。
    - `generate` の空応答時は `LLMEmptyResponseError`（`OpenAIClient` と整合）。
    - `generate` の `history_snippets` も `OpenAIClient` と整合。
    - `generate_stream` は `force_tool_choice`（Responses フラット形式へ変換、空 `tools` 時は無視） / `history_snippets` / `max_output_tokens` / `tools`（明示 `tools` 指定時のみツール送出）を受け付ける。

### 4.3 `gpt-6.3-astra` ネイティブ音声入力（`saiverse/media_utils.py`・`llm_clients/openai_message_preparer.py`・`sea/sluice.py`）

- **`saiverse/media_utils.py`**:
  - `load_audio_for_openai_responses(path, mime_type) -> Tuple[Optional[bytes], Optional[str]]` を追加。
  - Responses API がネイティブ対応する 5 コンテナ（`.mp3` → `audio/mpeg`, `.wav` → `audio/wav`, `.ogg`/`.oga`/`.opus` → `audio/ogg`, `.m4a` → `audio/mp4`, `.webm` → `audio/webm`）は、音声拡張子／MIME とマジックバイト検査 (`_detect_audio_container`) の整合を確認して無変換で直接読み込む（`.mkv` や動画 `.mp4` などの非音声コンテナ誤透過を防ぎつつ、既存の `.ogg` 録音も新規 `.mp3` 録音も ffmpeg 変換不要）。
  - それ以外（`.flac`, `.aac`, `.aiff` 等）は既存の `load_audio_for_openai_compat` へ委譲し、永続サイドカー `.mp3` キャッシュ経由で `(bytes, "audio/mpeg")` を返す。
- **`llm_clients/openai_message_preparer.py`**:
  - `prepare_openai_messages` にキーワード引数 `audio_part_style: str = "chat"`（既定 `"chat"` で既存全呼び出しと 100% 互換）を追加。
  - `audio_part_style == "responses"` のとき:
    - `role == "user"` の埋め込み対象音声を 1 回だけ `load_audio_for_openai_responses` で読み込み・キャッシュ（二重読込しない）し、単一ファイル上限 `50 MiB`（`data:<mime>;base64,` プレフィックス＋base64 長 `<= 52,428,800` バイト）を超えるクリップは要約注記へフォールバック。
    - リクエスト全体のインライン音声データ URL 長合計に対して `attachment_positions_to_replace(..., ceiling=48 MiB, floor=36 MiB)` を適用し、通常ターンのキャッシュ前方一致と最新クリップの聴取を両立させる（`select_embedded_attachment_keys` と同じく `role != "user"`・`__skip_audio_summary__`・`__realtime_context__`・`__visual_context__` は対象外）。
    - 埋め込み形式は `{"type": "input_audio", "audio_url": f"data:{mime};base64,{b64}"}`。
- **`sea/sluice.py`**:
  - `_media_rules_for_model` の `openai_compat` 相当分岐 4 箇所すべて（`image_limit`, `audio_note_roles`, `video_note_roles`, `max_image_bytes`）に `"openai_responses"` を追加し、`OpenAIResponsesClient` の実送信と一致させる。

### 4.4 プロトコル・ファクトリ・プロバイダ管理・モデル定義・UI 配線

- `saiverse/provider_protocols.py`: `SUPPORTED_LLM_PROTOCOLS` に `"openai_responses"` を追加。
- `saiverse/model_configs.py`:
  - `_PROTOCOL_TO_LEGACY_PROVIDER["openai_responses"] = "openai"`（`get_cache_config` が `supported=True, type="implicit", min_tokens=1024` となり、`is_local_model=False` も一致）。
  - `_get_required_env_vars`: `if kind in ("openai", "openai_compat", "openai_responses"): return ["OPENAI_API_KEY"]`。
- `llm_clients/factory.py`:
  - `elif protocol == "openai_responses":` 分岐を追加し、`OpenAIResponsesClient` を生成（`supports_images`, `supports_audio`, `supports_video`, `base_url`, `api_key_env`, `api_key`（`api_key_required is False` 時）, `default_headers`, `timeout`, `request_kwargs`, `max_image_bytes`（既定 5MB）, `max_image_embeds` を渡す）。
  - `default_headers` 警告対象外に `"openai_responses"` を追加。
- `api/routes/providers.py`:
  - `_run_connection_test` の送信分岐（line 421）とモデル一覧パース分岐（line 454）の双方で `protocol in ("openai_compat", "openai_responses")` を共通処理（`GET {base_url}/models` + `Bearer` 認証）し、プロバイダ画面の「接続テスト」が `openai_responses` でも動くようにする。
  - `VALID_UI_PROTOCOLS` はネイティブ系と同じく builtin 専用（変更しない）。
- `api/routes/config.py`:
  - `get_config` と `set_model` に重複しているパラメータ仕様構築を共通ヘルパ `_build_ui_parameter_specs(model_key)` にまとめ、モデルの解決済み protocol（`llm_clients.factory.resolve_protocol`）が `"openai_responses"` なら `"responses"`、それ以外は `"chat"` で `client_support` を判定する。
- `saiverse/model_picker.py` / `frontend/src/components/common/ModelPicker.tsx` / `frontend/src/i18n/messages.json`:
  - `FIXED_GROUP_ORDER` に `"openai_responses"` を `"openai"` の直前へ追加。
  - `ModelPicker.tsx` の `groupLabel` に `case 'openai_responses':` を追加し、`messages.json` に `groupOpenaiResponses`（`"OpenAI"`）を追加、`groupOpenai` を `"OpenAI (Chat Completions)"` へ更新。
- `builtin_data/providers/openai_responses.json`（新設） / `builtin_data/providers/openai.json`（`display_name` のみ更新）。
- `builtin_data/models/`（8 ファイル新設）:
  - `gpt-6.3-astra.json` + `responses-gpt-6.2-astra.json` / `responses-gpt-6.2-sol.json` / `responses-gpt-6.1-sol.json` / `responses-gpt-6.1-terra.json` / `responses-gpt-6-astra.json` / `responses-gpt-6-luna.json` / `responses-gpt-6-sol.json`。
  - すべて `system_prompt: ""`（PR 1 で 3 段階 Phase UI がネイティブ対応済みのため Codex 時代の旧注記は載せない）、`context_length: 272000`（272k 超の長文割増を既定で踏まない設計 — 既存 GPT-6 系と統一）、`parameters` は `reasoning_effort`（各モデルの既存選択肢に厳密一致、`gpt-6.3-astra` は `["low", "medium", "high", "xhigh", "max"]` / default `"medium"`）・`verbosity`（`client_support: ["responses"]`）・`max_output_tokens`（推論トークン込み上限のため `min: 32, max: 128000, step: 1, default: 16384`。per-call 優先により Sluice 予算には干渉しない）、`pricing` には公式 30m `cache_write_per_1m_tokens`（1.25×）および該当モデルの長文ティア（`long_context_*`）を明記。

## 5. テストと検証計画（すべてオフライン・隔離環境）

1. **新規単体テスト `tests/llm_clients/test_openai_responses.py`**:
   - `developer` メッセージ配置（トップレベル `instructions` 非送出）と途中システム通知の合言葉タグ化。
   - `configuration_update` 構造化出力（会話プレフィックスあり時はトップレベル `text.format` 不変＋末尾 `user` 直前に挿入／単発時はトップレベル `text.format`／`commentary` 混在時に `final_answer` JSON を優先解析／必須キー欠落で `InvalidRequestError`）。
   - Phase ストリーミング（`{"type": "phase"}` が境界 `"\n"` より前、`output_phases` 保存と次ターン送り返し、delta なしフォールバック）。
   - `reasoning`（`effort` 各値＋`max`、`effort == "none"` 時の `summary` 抑止と `temperature` 許可、`effort != "none"` 時の `temperature`/`top_p` 抑止）。
   - `text.verbosity` 送信、`max_output_tokens` 送信と `response_token_limit()`、`prompt_cache_key` 送信。
   - ツール呼び出し（`function_call` / `function_call_output`、ストリーム・非ストリーム双方）。
   - `gpt-6.3-astra` 音声入力（`.mp3`/`.ogg`/`.wav`/`.m4a`/`.webm` の無変換 `audio_url`、`.flac` 等の ffmpeg→MP3 フォールバック、50 MiB 単一クリップ上限・48 MiB/36 MiB 合計ヒステリシス上限、非 user ロールは要約注記）。
   - `usage` の `cached_tokens` / `cache_write_tokens` 抽出と `calculate_cost`（標準ティア＋272k 超長文ティア）。
   - 予約ヘッダー除去（`default_headers` / `extra_headers`）、キャンセル（`ExecutionCancelledException`）、HTTP エラー分類（401/402/429/5xx/context_length/content_filter）と API キー秘匿、リトライ動作。
2. **既存・周辺テスト拡張**:
   - `tests/test_provider_configs.py`: `openai_responses` プロバイダ・プロトコル解決・`api_key_env` 既定・`default_headers` 警告抑止。
   - `tests/test_model_picker.py`: `openai_responses` が `openai` / `openai_codex` より前に並び、`current_models` が全件実在し、`openai`（Chat Completions）の既存モデルが非破壊であること。
   - `tests/test_api_config.py`（または config ルートテスト）: `client_support: ["responses"]` の `verbosity` が `openai_responses` モデルでは返り、`openai_compat` モデルでは引き続き隠れること。
   - `tests/test_api_providers.py`（または providers ルートテスト）: `openai_responses` の接続テストが `/models` を叩けること。
   - 既存 `tests/llm_clients/test_openai_codex_*.py`, `tests/llm_clients/test_openai_audio_video.py`, `tests/test_codex_output_phases.py`, `tests/test_phase_ui_and_tts.py`, `tests/test_gpt_62_models.py`, `tests/test_tool_spec_dispatch.py`, `tests/test_sluice.py`, `tests/test_system_notice*.py` の全通過確認。
   - フロントエンド: `npx tsc --noEmit` / `npm test` / `npm run build`（`ModelPicker.tsx` と `messages.json` 変更分）。

## 6. 経緯

- 2026-12-12: まはーと Responses API 移行方針を確定（案 B-1 非破壊配置、GPT-6 以降限定、`configuration_update` によるキャッシュ保護構造化出力、`gpt-6.3-astra` 音声は PR 2・動画 `video_read` `server` モードは PR 3）。
- 2026-12-13: PR 1（#551・`saiverse-voice-tts` #17・#552）完了・マージ。PR 2 ブランチ `feature/openai-responses-provider` を作成し、関連契約を調査のうえ本 intent を起草。Entry-Gate レビューの指摘（per-call `max_output_tokens` 優先と `response_token_limit()=None`、ツール時 `"both"` 返却、`response.incomplete` での usage 抽出、`refusal`→`SafetyFilterError`、音声ヒステリシス除外条件と単位統一、`providers.py` 2 箇所、`sluice.py` 4 箇所、DB 非変更明記）をすべて反映して実装。
- 2026-12-13: Exit-Gate 独立コードレビューの P1 5 件（`drain_error_body` のキャンセル伝播と `_send_once` クローズ保証、呼出冒頭の tool/usage 状態クリア、`output_phases` 確定時の `full_text` フォールバック禁止、`_build_body` のトークン上限エイリアス一括 pop と `cfg_reasoning`/`cfg_text` バリデーション、未知拡張子＋`audio/ogg` fallback 遮断）と P2 4 件（`tool_call_id` 引き継ぎ、`Accept` 小文字衝突と `request_kwargs.timeout`/`extra_query`、429 quota 非リトライ統一、`ProviderEditorModal` `/v1` ヒント等）をすべて修正・回帰テスト追加。
- 2026-12-13: PR #553 の Codex レビュー指摘（SSE 終端イベント未受信 EOF での確定防止）を修正し develop へマージ。実機確認待ちへ移行し、動画対応は PR 3（`openai_responses_video.md`）へ引き継ぎ。
