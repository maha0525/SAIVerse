# GPT-6.3 Astra ネイティブ動画理解（`video_read` `server` モード・PR 3）

**ステータス**: 🟣 検証待ち（PR 3 実装・Exit-Gate レビュー反映済み）
**関連**:
- [openai_responses_provider.md](openai_responses_provider.md)（PR 2: `openai_responses` 正規プロバイダ・`gpt-6.3-astra` 音声対応 — マージ済み）
- [phase_response_ui_and_tts.md](phase_response_ui_and_tts.md)（PR 1: Phase 3 段階 UI・Pulse 連結・TTS 打ち切り — マージ済み）
- [meta_muse_audio_video.md](meta_muse_audio_video.md)（動画正規化 480p/1fps MP4・要約フォールバック）
- [system_notice_delivery.md](system_notice_delivery.md)（合言葉付き途中通知と前方一致キャッシュ保護・不変条件 6）

## 1. 背景と目的

PR 2（#553）で公式 API キー認証の `openai_responses` プロバイダと `gpt-6.3-astra`（テキスト・画像・音声）をマージした。しかし `gpt-6.3-astra` のネイティブ動画理解は Chat Completions のインライン base64（`video_url`）とは仕組みが異なり、Responses API 専用の組み込みツール **`video_read`**（`server` モード または `client` モード）と `input_video_reference` を用いるため、PR 2 では `supports_video: false` のまま分離した。

まはー合意（2026-12-12）により、SAIVerse では今後を見据えて **`video_read` `server` モード（OpenAI Files API 経由）** を採用する。本 intent は 3 段階ロードマップの **PR 3** として、OpenAI Files API のアップロード・キャッシュ・期限管理・失効復旧・ツール競合回避・`gpt-6.3-astra` 動画有効化を一貫設計する。

## 2. OpenAI 公式仕様（一次確認済み）

1. **Files API アップロード（`POST {base_url}/files`）**:
   - `multipart/form-data`: `purpose="user_data"`, `file=<binary>`, `expires_after[anchor]="created_at"`, `expires_after[seconds]=<3600..2592000>`。
   - 個別ファイル上限は公式ドキュメント上で `512 MB`（`/files`）／`512 MiB`（Responses 仕様）と表記揺れがあるため、事前上限を `512 MiB` としつつ、サーバーが `413` を返した場合も安全に要約注記へフォールバックする。
   - 既定では `user_data` は手動削除まで永続保持されるため、`expires_after` の指定でプロセス異常終了時も孤児ファイルが残らない。
   - 返却 `FileObject`: `id`（`^file[a-zA-Z0-9_-]*$`, 1〜64 UTF-8 bytes）, `expires_at`（Unix 秒、省略・`null` になりうる）, `status`（`error` なら無効）。
   - 削除 API: `DELETE {base_url}/files/{file_id}`。
2. **Responses API リクエスト（`POST {base_url}/responses`）**:
   - `role: "user"` メッセージの `content` に `{"type": "input_video_reference", "execution": "server", "file_id": "file-..."}` を配置する（非 `user` ロール不可）。
   - トップレベル `tools` に `{"type": "video_read", "execution": "server"}` を **1 回だけ** 指定する（`additional_tools` 入力アイテムの対応ツール一覧に `video_read` は含まれないため、トップレベル `tools` へ置く）。
   - 公式 OpenAPI スキーマ（`responses/create` の `MediaInputItemList = array of ResponseMediaInputItem`）において、`ResponseMediaUserMessage`（`input_video_reference` / `input_audio`）と `ConfigurationUpdate`（`text.format: json_schema`）は同一ユニオン配列内に並存定義されている。実機検証でも Sluice（`configuration_update` + `video_read`）の疎通を確認対象とする。
   - **制約・運用前提**:
     - *"Each video must have a unique selector. Choose a distinct video_id or file_id."* — 同一リクエスト内の全 `input_video_reference` で `file_id`（`server`）／`video_id`（`client`）が一意である必要がある。SAIVerse ではチャット添付動画が同時に部屋の Open アイテムとして後続の `room_state` 知覚にも現れるため、リクエスト単位の重複排除が必須。
     - *"Hosted reads require unrestricted processing and cannot be combined with tools that require a client handoff."* — 関数呼び出し等のクライアント受け渡し型ツール（`function` / `custom` / `namespace` / `mcp` / `shell` / `apply_patch` / client `video_read` 等）と同時指定できない。
     - サーバーが単一応答内で `video_metadata_call` / `video_metadata_call_output` / `video_read_call` / `video_read_call_output` を実行し、最終回答（`commentary` / `final_answer`）を返す。
     - SAIVerse はステートレス（`store: false`）運用のため、過去の `video_read_call` / `video_read_call_output` は DB 保存せず、元の `user` 発言の `input_video_reference`（キャッシュ済み `file_id`）をそのまま履歴に残す。これにより入力プレフィックス一致は保たれる一方、後続ターンでモデルが動画を再確認したい場合は再 `video_read` が走る（フレーム・音声の標準入力トークン課金のみで追加ツール手数料なし）。

## 3. 不変条件

1. **キャッシュ前方一致の保護と同一 `file_id` 再利用**:
   - 同一動画・同一 `(base_url, api_key)` に対してはローカル永続キャッシュから同一の `file_id` を再利用し、毎ターンの再アップロードおよび `file_id` 変更によるプロンプトキャッシュ破壊を防ぐ。
   - 単一ターン終了直後に `DELETE /files/{id}` は呼ばない（フォローアップ会話・Sluice 中にファイルが消えて再アップロード＆キャッシュミスするのを防ぐ）。代わりに Files API の `expires_after`（既定 24 時間 = 86,400 秒）で自動失効させる。24 時間経過後の再訪会話では次回ターン時に同期再アップロードされるため、チャンク送信＋キャンセル可能トランスポートで中断可能にする。
   - キャッシュファイル（`SAIVERSE_HOME/cache/openai_files.json`）には API キーの短縮ハッシュ（SHA-256 先頭 16 桁）のみを保存し、生 API キーは一切書き込まない。
   - **同一リクエスト内の動画セレクタ一意性（先出優先重複排除）**: 同一リクエスト内で同じ `file_id`（または `video_id`）が複数回出現した場合、**最初の 1 回目だけ**を `input_video_reference` として残し、2 回目以降は重複排除する（先出を書き換えないためプロンプトキャッシュ前方一致が壊れず、先出が Metabolism で押し出された後は 2 回目が自動で `input_video_reference` に昇格する）。タグ化システム通知の 2 回目以降は不変条件 6 の固定本文を触らずパートのみ省略し、通常 `user` 発言の 2 回目以降は要約 LLM を呼ばず `[動画: <uri> (既出の動画参照: <file_id>)]` のテキスト参照へ置き換える。さらにワイヤ層（`build_responses_input` / `user_content_to_responses_parts`）でも前後空白を正規化したうえで全 `input_video_reference` の重複セレクタを防御する。
2. **厳格なホワイトリストによるツール非競合（fail-closed・400 防止）**:
   - 呼び出し元 `tools` および `request_kwargs` / `extra_body` の `tools` をすべて検査し、サーバー完結型ホワイトリスト（`web_search`, `web_search_2025_08_26`, `web_search_preview`, `web_search_preview_2025_03_11`, `file_search`, `code_interpreter`, `image_generation`, `clock`、および `execution == "server"` を明示した `video_read` / `tool_search`）以外の要素（`function`, `custom`, `namespace`, `mcp`, `computer`, `shell`, `apply_patch`, client `video_read`, 非 dict・未知型）が 1 つでも含まれる場合、または `tool_choice` が `"none"` や `video_read` を実行不能にする強制指定の場合は、`input_video_reference` を埋め込まず（アップロードもせず）、既存の動画要約テキスト注記（`_note_for_video`）へフォールバックし、`video_read` ツールも付与しない。
   - `request_kwargs` / `extra_body` 由来の `tools` は破壊的にミューテートせず常に新しいリストへ組み直し、`tools: null` のような不正値も送出しない。
3. **構造化出力（Sluice 等）との共存**:
   - 自動付与した `{"type": "video_read", "execution": "server"}` は呼び出し元の `use_tools`（ツール検出モード）や `response_schema`（`configuration_update` / `text.format`）を**絶対に抑止しない**。`video_read` 自動追加は `response_schema` と呼び出し元ツール用 `tool_choice` / `parallel_tool_calls` 構築の**後**に行い、呼び出し元 `tools` が無いときは `tool_choice` / `parallel_tool_calls` / `_store_tool_detection` に一切触れない。
4. **失効・外部削除 `file_id` の精密判定と 1 回限り CAS 自動復旧**:
   - `POST /responses` が `InvalidRequestError` / `ModelNotFoundError`（元の `_ResponsesHTTPError` が 400 または 404）で失敗し、かつ `used_video_files` が非空のときのみ、**`model_not_found` および動画コーデック／形式非対応エラーを明示除外**したうえで、(a) 応答本文に参照 `file_id` が含まれる、(b) `error_code in {"file_not_found", "invalid_file", "resource_not_found"}`、(c) `error_payload.param` に `"file_id"` が含まれる、(d) 本文に `"file"` かつ不存在・失効語（`"not found"`, `"no such"`, `"does not exist"`, `"expired"`, `"deleted"`, `"unavailable"`）が含まれる、のいずれかを満たす場合のみ復旧を発火させる。
   - キャッシュ無効化は Compare-And-Swap（`invalidate(cache_key, expected_file_id=file_id)`）で行い、並行スレッドが先に再アップロードした新しい `file_id` を誤って消さない。
   - 再構築（再アップロード、または再アップロード失敗時の要約注記フォールバック）と再送は **最大 1 回限り**（無限ループ禁止）。
5. **中断・認証・課金エラーの即時伝播とファイル単位フォールバック**:
   - `ExecutionCancelledException`・`AuthenticationError`（401/403）・`PaymentError`（402/quota）は `_prepare_messages` の汎用例外ラップに飲ませず即座に再送出する（動画要約生成経路からの再帰課金も防止）。
   - 個別動画の読込失敗・512 MiB 超・非動画 MIME／ヘッダ・ファイル起因アップロード失敗（400/413/415/422・一時障害リトライ枯渇・`status="error"`）は警告ログ（API キー秘匿）を出して `None` を返し、動画要約テキスト注記へ安全にフォールバックする。
6. **`system_notice` 不変条件 6・非 `user` ロール・`sea/sluice.py` 整合**:
   - タグ化システム通知（`is_notice and notice_tagged`）では、アップロード成否にかかわらず合言葉タグ内の動画説明テキストを固定し、解決できた `input_video_reference` だけをタグ後ろのパートとして追加する。
   - 非 `user` ロール（`assistant` / `system` / `tool`）の動画はアップロードせず要約注記のみとする（`sea/sluice.py:_media_rules` の `_NON_USER_ROLES` と厳密一致）。
7. **SSE サーバーツール出力と Phase 応答の非干渉**:
   - サーバー側で発生する `video_metadata_call` / `video_metadata_call_output` / `video_read_call` / `video_read_call_output` アイテムは `iter_responses_chunks()` でクライアント `function_call` と混同せず、`commentary` / `final_answer` の Phase 分離・`output_phases` 保存を壊さない。

## 4. 各層の設計

### 4.1 OpenAI Files API クライアント＆キャッシュ（`llm_clients/openai_files.py` 新設）

- **定数**:
  - `MAX_OPENAI_FILE_BYTES = 512 * 1024 * 1024`（512 MiB）
  - `DEFAULT_FILE_TTL_SECONDS = 86400`（環境変数 `SAIVERSE_OPENAI_FILE_TTL_SECONDS` で上書き可、不正値は警告＋既定、有効範囲 `[3600, 2592000]` にクランプ）
  - `EXPIRY_SAFETY_MARGIN_SECONDS = 300`（失効 5 分前から期限切れ扱い）
  - `MAX_CACHE_ENTRIES = 512`、`MAX_STAT_DIGEST_ENTRIES = 512`
  - `VALID_FILE_ID_RE = re.compile(r"^file[a-zA-Z0-9_-]{0,60}$")`
- **`OpenAIFileCache`（2 層ロック + パス別メモリ隔離）**:
  - 永続ファイル: `get_saiverse_home() / "cache" / "openai_files.json"` を操作ごとに動的解決。インメモリ辞書も解決済み `cache_path` 単位で分離し、`SAIVERSE_HOME` 切替テスト間で状態が絶対に漏れない。
  - 2 層ロック:
    - `_store_lock`: ローカル JSON の read-modify-write と同一ディレクトリ一時ファイル＋`os.replace` の原子更新専用（Windows の共有違反・ロストアップデート防止）。
    - `_inflight_locks[(cache_path, cache_key)]`: ネットワーク I/O を伴うアップロード重複排除専用。取得時は `lock.acquire(timeout=0.5)` ループ＋`raise_if_llm_stopped()` でキャンセル待機を即時中断可能にする。
  - キャッシュキー: `f"{base_url.rstrip('/')}|{api_key_fp}|{sha256_hex}"`。
  - チャンク SHA-256（1 MiB 単位読み込み）＋インメモリ stat→SHA-256 キャッシュ `(resolved_path, st_size, st_mtime_ns) -> sha256_hex` で 2 ターン目以降のディスク読込とメモリスパイクを回避。
  - `invalidate(cache_key, *, expected_file_id=None)` による CAS 無効化を提供。
- **`upload_video_file(...) -> Optional[UploadedFileRef]`**:
  - 呼び出し元の `httpx.Client`（`OpenAIResponsesClient._ensure_http_client()`）を受け取って使用し、`install_cancellable_transport` とテスト用 `MockTransport` の双方を統一適用。
  - 前置検証: `raise_if_llm_stopped()`、通常ファイル存在・`0 < size <= 512 MiB`、動画 MIME／拡張子検証＋既知非動画マジック（`%PDF-`, PNG, JPEG, Ogg, FLAC, ID3, RIFF WAVE）拒否（テスト用短ダミー MP4 は許容）。
  - `POST {base_url}/files` は `with path.open("rb") as stream:` でストリーム送信（リトライ毎に `stream.seek(0)`）、`data={"purpose": "user_data", "expires_after[anchor]": "created_at", "expires_after[seconds]": str(ttl)}`、`files={"file": (basename, stream, mime)}`。
  - ヘッダは非予約ヘッダ＋`Authorization`＋`Accept: application/json`（`Content-Type` は付けず `httpx` の multipart 生成に委ねる）。`extra_query` も伝播。
  - リトライは一時的 429（非 quota）/ 5xx / ネットワーク障害のみ `openai_runtime.call_with_retry`。401/403 は `AuthenticationError`、402/quota は `PaymentError`、`ExecutionCancelledException` は即時送出。その他失敗・`status=="error"`・ID 形式違反は API キー秘匿ログを出して `None` を返す。`expires_at` が `null` / 欠落なら `int(time.time()) + ttl` を補完。
- **`delete_uploaded_file(...) -> bool`**:
  - `VALID_FILE_ID_RE.fullmatch(file_id)` を必須検査（パス走査防止）してから `DELETE {base_url}/files/{file_id}` を実行。2xx または 404 なら CAS 無効化して `True`。

### 4.2 メッセージ準備層（`llm_clients/openai_message_preparer.py`）

- `prepare_openai_messages` および `build_message_content_with_attachments` に後方互換キーワード引数を追加:
  - `video_part_style: str = "chat"`（既定 `"chat"` は既存 `video_url` と完全同一）
  - `video_file_resolver: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None`
  - `seen_video_file_ids: Optional[Set[str]] = None`（`build_message_content_with_attachments` に追加。`prepare_openai_messages` がリクエスト単位の集合を共有し、単独呼び出し時も `"responses"` ならローカル集合で先出優先重複排除する）
- `_build_video_part(att, *, video_part_style, video_file_resolver)` および `_resolve_video_part_with_dedup(att)`:
  - `"responses"` かつ `video_file_resolver` が非 `None` なら `file_id = video_file_resolver(att)` を呼び、初出なら `{"type": "input_video_reference", "execution": "server", "file_id": file_id}` を返す。既出 `file_id` はタグ化通知なら重複パートを省略、通常 `user` 発言なら要約 LLM を呼ばず `[動画: <uri> (既出の動画参照: <file_id>)]`（合言葉伏せ字済み）を返す。解決失敗（`None`）時は `_note_for_video(att)` へフォールバック。

### 4.3 ワイヤ層（`llm_clients/openai_responses_wire.py`）

- `build_responses_input()` がリクエスト単位の `seen_video_selectors: Set[Tuple[str, str]]` を保持し、`user_content_to_responses_parts(..., seen_video_selectors=...)` へ渡す。`ptype == "input_video_reference"` について `execution == "server"` の `file_id.strip()` および `execution == "client"` の `video_id.strip()` を非破壊で正規化したうえで先出優先に重複排除する。

### 4.4 クライアント層（`llm_clients/openai_responses.py`）

- `_http_client_lock` によるスレッドセーフな `_ensure_http_client()` と、非予約ヘッダ共有ヘルパ `_build_base_headers()`。
- `_prepare_messages(self, messages, *, video_file_resolver=None)`: `video_part_style="responses"` を渡し、`except (ExecutionCancelledException, LLMError): raise` を汎用 `except Exception` の手前に配置。
- `_build_body_with_video_refs`（および既存互換の `_build_body(...) -> Dict[str, Any]`）:
  - `merged_cfg` から `tools` / `tool_choice` を安全に取り出し（元辞書を破壊しない）、呼び出し元 `tools` と合算してホワイトリスト判定＋`tool_choice` 整合判定を行う。
  - 許可条件を満たすときのみ `video_file_resolver` を渡して動画解決・`used_video_files`（`file_id -> cache_key`）を収集。
  - `response_schema` と呼び出し元 `tool_choice` / `parallel_tool_calls` を構築した**後**で、`input_items` に `input_video_reference`（`execution == "server"`）が 1 件以上あれば `{"type": "video_read", "execution": "server"}` を重複なしで新しい `body["tools"]` リストへ追加。
- `_open_stream_with_video_recovery`: `generate()` / `generate_stream()` の双方で失効 `file_id` の精密判定＋CAS 無効化＋1 回限り再構築・再送を実施。
- `delete_uploaded_file(file_id: str) -> bool` を公開。

### 4.5 モデル設定・ドキュメント

- `builtin_data/models/gpt-6.3-astra.json`: `"supports_video": true` へ変更。
- `docs/reference/providers.md`・`docs/overview/in_flight.md` を更新。

## 5. テストと検証計画（すべてオフライン・隔離環境）

1. `tests/llm_clients/test_openai_responses.py` の既存アサーション更新（`gpt-6.3-astra` の `supports_video: true`、`sluice._media_rules` の `_NON_USER_ROLES`）＋新規動画テスト追加:
   - `POST /files` multipart 形式（`purpose=user_data`, `expires_after[anchor]=created_at`, `expires_after[seconds]`）・非 JSON Content-Type・非予約ヘッダ・`extra_query` 伝播・5xx リトライ時 `seek(0)` 完送・`expires_at=null` 補完・`status="error"` 拒否。
   - `input_video_reference`（`execution: "server"`, `file_id`）とトップレベル `tools: [{"type": "video_read", "execution": "server"}]`（重複なし、`tool_choice` 非強制、元 `request_kwargs["tools"]` 非破壊）。
   - キャッシュヒット（同一 `file_id` 再利用）・永続キャッシュ再読込・`SAIVERSE_HOME` 別メモリ隔離・API キー別分離・生 API キー非保存。
   - 並行マルチスレッド（同一動画単一アップロード・異動画並列保存の整合性）・ロック待機中＆アップロード中の `ExecutionCancelledException` 即時中断。
   - 期限切れ／安全マージン内エントリの再アップロード。
   - 失効 `file_id` の精密復旧（400/404 参照 ID 不存在で CAS 無効化→再アップロード→1 回限り再送成功、再アップロード失敗時は要約フォールバック再送、2 回目失敗は無限ループ禁止、404 `model_not_found` や 400 動画コーデック不正では**誤再送しない**）。
   - `DELETE /files/{id}`（200 / 404 キャッシュ掃除、不正 `file_id` パス走査拒否）。
   - 512 MiB 超・空ファイル・非動画 MIME／ヘッダ（PDF 等）・413／400 アップロード失敗時の動画要約フォールバック。
   - 認証 401/403・課金 402/quota・`ExecutionCancelledException` の即時伝播。
   - 非 `user` ロール動画のアップロード抑止＆要約注記、タグ化システム通知（不変条件 6）での固定テキスト＋動画参照併存。
   - `response_schema`（Sluice 相当）＋動画あり履歴で `configuration_update` と `video_read` 共存（`generate()` が dict 返却、`_store_tool_detection` 非汚染）。
   - ホワイトリスト外ツール（`function`, `custom`, `namespace`, `mcp`, `shell`, `apply_patch`, client `video_read`, 未知型）および `tool_choice="none"` 併用時に動画アップロードせず要約フォールバック＋`video_read` 非付与。
   - SSE ストリーム内に `video_metadata_call` / `video_read_call` / `video_read_call_output` と `commentary` / `final_answer` Phase が混在しても正常集約・Phase 分離されること。
2. 周辺テスト確認: `ruff check`、`scripts/check_in_flight.py`、`pytest` 関連スイート全通過。

## 6. 経緯

- 2026-12-12: まはーと Responses API 移行 3 段構成を合意。`gpt-6.3-astra` 動画理解は `video_read` `server` モードで PR 3 とする方針を決定。
- 2026-12-13: PR 2（#553）が develop にマージ。公式 OpenAI `tools-video-understanding.md`・`responses/create` スキーマ・`files/create`・`files/delete` 仕様を一次確認し、本 intent を起草。Entry-Gate レビューの指摘（ホワイトリスト型ツール競合判定、`merged_cfg` 非破壊・`tool_choice` 整合、失効 `file_id` 精密判定＋CAS 無効化、2 層ロック＋`SAIVERSE_HOME` 別メモリ隔離＋キャンセル可能ロック待機＋チャンク SHA-256、パス走査防止、`MediaInputItemList` + `ConfigurationUpdate` 一次スキーマ確認）をすべて反映。
- 2026-12-13: Exit-Gate 独立コードレビューの P1 1 件（`_is_stale_video_file_error` の `invalid_file` 形式誤検知・裸 `param_is_file_id`・`file_search`/`profile` 誤一致・`file-1`/`file-10` 境界一致修正）および P2 4 件＋衛生 2 件（`allow_server_video` ゲートと `tool_choice.execution` 厳密化、`_is_payment_files_error` ファイル名誤爆防止と 403 優先順統一、`OpenAIFileCache` の `(mtime_ns, size, ino)` 署名と `os.fdopen` 保護、複数動画リトライ失敗時の追加 CAS 掃除、削除キャッシュ検証テスト、台帳同期）をすべて修正・検証完了。
- 2026-12-14: 実機（`sophie_city_a`）でチャット添付動画と後続の `room_state` 知覚に同一動画が含まれ、同一 `file_id` の `input_video_reference` が 2 個送出されて 400（`Each video must have a unique selector. Choose a distinct video_id or file_id.`）になる不具合を確認。`openai_message_preparer.py` の先出優先重複排除＋`openai_responses_wire.py` のセレクタ正規化＆重複防御を追加。
