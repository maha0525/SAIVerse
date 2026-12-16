# Meta Model API (Muse) のネイティブ音声・動画入力対応と音声 MP3 正規化統一

**ステータス**: 検証待ち (2026-12-12 ローカルテストおよび隔離実 API 疎通確認 6 パターン通過。PR 取り込み・実機チャット確認待ち)
**関連**: [meta_muse_provider.md](meta_muse_provider.md) / [media_input_audio_video.md](archive/media_input_audio_video.md) / [system_notice_delivery.md](system_notice_delivery.md)

---

## 1. 利用者・ペルソナが得るものとシステム全体の経路

Meta Model API 直結の Muse 系会話モデル（`meta-muse-wonder-1.0` / `meta-muse-spark-1.3` / `meta-muse-spark-1.3-contributor` / `meta-muse-ember-1.1` / `meta-muse-ember-1.0` / `meta-muse-ember-1.0-long`）で、ユーザーがチャットに添付した音声・動画および Open 状態の音声・動画アイテムを、裏側の要約モデルによるテキスト要約ではなく、**Muse 本人へネイティブメディアとして直接渡せるようにする**。副次的に、Muse Ember 1.1 などの低単価モデルをグローバル設定の音声/動画要約モデルロール（`SAIVERSE_AUDIO_SUMMARY_MODEL` / `SAIVERSE_VIDEO_SUMMARY_MODEL`）として選べるようにもなる。

### エンドツーエンドの経路

1. **アップロード・正規化 (`api/routes/media.py`, `api/routes/chat.py`, `saiverse/ffmpeg_runner.py`)**:
   - 新規アップロード音声は同梱 ffmpeg（`libmp3lame`）で **MP3（32kbps モノラル 16kHz、`.mp3`、`audio/mpeg`）** に正規化して `~/.saiverse/audio/` へ保存する。MP3 は Meta Muse・Gemini・OpenAI・全ブラウザがそのまま読める共通形式であり、現段階では保存形式の切替設定は設けない（実運用で重さや遅延が出た場合に OGG 選択を再検討する）。
   - 新規アップロード動画は **MP4（H.264 480p 1FPS ＋ AAC 32kbps モノラル 16kHz、`.mp4`、`video/mp4`）** に正規化する。従来の Opus-in-MP4 はブラウザ（Safari 等）やクラウド側の MP4 デマルチプレクサで音声が読めないリスクがあるため、MP4 標準の AAC へ改める（90 秒動画で容量増は約 +90 KB）。
2. **再生配信と履歴復元 (`api/routes/media.py`, `api/routes/info.py`, `api/routes/chat.py`, `saiverse/media_utils.py`)**:
   - 従来の `audio/ogg` ハードコードを廃止し、共有ヘルパ `guess_audio_mime_type` / `audio_extension_for_mime` で拡張子から正確な MIME タイプ（`.mp3` → `audio/mpeg`、`.ogg` → `audio/ogg`、`.wav` → `audio/wav`）を返す。既存の `.ogg` ファイル・アイテム・履歴もそのまま再生・参照できる。
3. **送信前のオンデマンド変換キャッシュ (`saiverse/media_utils.py`, `saiverse/ffmpeg_runner.py`)**:
   - OpenAI 互換（Meta Muse）の Chat Completions 音声入力（`input_audio`）が受け付けるのは `mp3` と `wav` のみ。
   - コンテキストに過去の `.ogg`（またはその他の非 MP3/WAV 形式）音声が含まれる場合、`load_audio_for_openai_compat` が初回のみ同梱 ffmpeg で MP3 へ変換し、元ファイルの隣にサイドカーファイル `<元ファイル名>.mp3`（例: `20260518_xxx.ogg.mp3`）として永続キャッシュする。元ファイルは変更・削除しないため、Gemini とのモデル切替でも履歴が壊れない。
4. **LLM クライアント送信 (`llm_clients/factory.py`, `llm_clients/openai.py`, `llm_clients/openai_message_preparer.py`)**:
   - `protocol == "openai_compat"` でモデル設定の `supports_audio` / `supports_video` を `OpenAIClient` へ引き渡す。
   - `role == "user"` メッセージの音声を `{"type": "input_audio", "input_audio": {"data": "<base64>", "format": "mp3" | "wav"}}`、動画を `{"type": "video_url", "video_url": {"url": "data:video/mp4;base64,<base64>"}}` として送信する（Meta 公式 Chat Completions スキーマ準拠）。
5. **トークン見積もり整合 (`sea/sluice.py`)**:
   - `_media_rules` の `openai_compat` 分岐が `supports_audio` / `supports_video` を見て、対応時は `user` 以外の役割だけ注記として数えるように揃える。

---

## 2. 守るべき不変条件と所有境界

1. **前方一致キャッシュの保護 (Prefix Cache Invariance)**:
   - サイドカー `<name>.ogg.mp3` はファイル単位ロック（`_file_identity` キー）の下で同一ディレクトリ内の一時ファイルへ書き出してから `os.replace` で原子的に配置する。キャッシュ判定は `st_size > 0` かつ `st_mtime_ns >= source.st_mtime_ns` で行い、2 ターン目以降は毎回バイト単位で同一のファイルを読む。これにより、同一会話の繰り返し送信で base64 が揺れて Meta の自動プレフィックスキャッシュが割れることを防ぐ。
2. **形式判定の誠実さ (Magic vs Suffix)**:
   - `load_audio_for_openai_compat` は、明らかに別コンテナの拡張子（`.ogg` / `.oga` / `.opus` / `.flac` / `.aac` / `.m4a` / `.webm`）や、マジックバイトが MP3/WAV と矛盾するファイル（`OggS` / `fLaC` / `ftyp` 等）をそのまま `mp3`/`wav` と偽って送らない。必ず MP3 へ変換する。一方、単体テスト用のダミーバイト列を含む正当な `.mp3` / `.wav` は矛盾が無ければそのまま通す。
   - 読み取り専用ディレクトリ等でサイドカー保存に失敗した場合は警告ログを出して安全にフォールバックし、会話を落とさない。
3. **インライン容量ガードと非対応動画のフォールバック**:
   - Meta のインライン上限は 50 MB、動画は `video/mp4` のみ。`openai_message_preparer` は個々の音声・動画について base64 展開後サイズ（`ceil(len(data) * 4 / 3)`）が安全上限（45 MiB）を超える場合、または動画の MIME が `video/mp4` でない場合、バイナリ埋め込みをせず `audio_summary_note` / `video_summary_note` へ決定的にフォールバックする（静的なファイル単位判定なのでターンを跨いでキャッシュ境界が揺れない）。
4. **システム通知の決定性 (`system_notice_delivery.md` 不変条件 6) と二重注入防止**:
   - `LLMClient._inject_unsupported_media_summaries` は非対応種別（`not supports_audio` / `not supports_video`）だけを `present_system_notices` より前に処理する。
   - `openai_message_preparer` がシステム通知（タグ化 `role=user` および直接 `role=system`）へ補う説明の文の種別は、必ず `preparer_notice_kinds = ("image",) + (("audio",) if supports_audio else ()) + (("video",) if supports_video else ())` に限定する。これにより、`supports_audio` と `supports_video` の片方だけ真のモデルでも二重注入・欠落の両方を防ぐ。
   - タグ化通知では読み込みや変換の成否にかかわらず `system_notice_media_notes` をタグ内本文に固定し、埋め込めた部品だけを後ろに添える（画像と同じ契約）。
5. **本文が空のメディア発言と非 user 役割の保全**:
   - `role == "user"` の音声のみ・動画のみ発言（`content == ""`）は `is_empty_message` で捨てない。
   - `role != "user"`（`assistant` や `tool`）に音声・動画が付いている場合は、`input_audio` / `video_url` を埋め込まず要約注記に落とし、本文が空でも注記付きメッセージとして残す（`base.py` および `sea/sluice.py` の `_NON_USER_ROLES` と一致させる）。
6. **要約再入防止 (`__skip_audio_summary__` / `__skip_video_summary__`)**:
   - `scan_message_metadata` で画像・音声・動画それぞれの `__skip_*_summary__` フラグを別々に追跡する。Muse を音声/動画要約モデルに選んで変換失敗・フォールバックが起きても再帰要約を起こさない。
7. **他プロトコルの隔離と `user_data` 上書き耐性**:
   - `supports_audio` / `supports_video` の `OpenAIClient` 配線と `sea/sluice.py` の判定は `protocol == "openai_compat"` に限定し、`nvidia_nim` や `openai_codex` に波及させない。
   - `supports_audio: true` / `supports_video: true` は `providers/meta.json` ではなく各モデル定義 `builtin_data/models/meta-muse-*.json` に直接記載する（`gemini-*.json` と同方式。利用者が画面で `providers/meta.json` を上書きしていても全 Muse モデルで有効になる）。
8. **Muse Spark 1.3 の音声扱い**:
   - Meta 公式文書には「Muse Spark 1.3 の音声理解は現時点で不完全で品質が低下しうる（音声は 1.2 推奨）」と注意書きがあるが、実利用で品質を確かめるというまはーの明示判断により、`meta-muse-spark-1.3` および `meta-muse-spark-1.3-contributor` も `supports_audio: true` として扱う（注意点は `docs/api-keys/meta.md` に明記する）。

---

## 3. 変更対象と影響範囲

- `saiverse/ffmpeg_runner.py` — `normalize_audio` を出力拡張子に応じたエンコード（`.mp3`: `libmp3lame` 32k mono 16kHz / `.ogg`: `libopus` 24k mono 16kHz）に対応させ、長さチェックなしの `convert_audio_to_mp3` を追加。`normalize_video` の音声トラックを `aac` 32k mono 16kHz へ変更。
- `saiverse/media_utils.py` — `guess_audio_mime_type` / `audio_extension_for_mime`、およびサイドカーキャッシュ付き `load_audio_for_openai_compat` を追加。`_iter_typed_media` / `store_audio_bytes` の MIME・拡張子解決を揃える。
- `api/routes/media.py` / `api/routes/chat.py` / `api/routes/info.py` / `builtin_data/tools/get_visual_context.py` — 新規音声保存を `.mp3` (`audio/mpeg`) へ統一し、配信・履歴シリアライズ・Open アイテム取得で `guess_audio_mime_type` を使う。
- `llm_clients/openai_message_preparer.py` / `llm_clients/openai.py` / `llm_clients/factory.py` / `llm_clients/system_notice.py` — `supports_audio` / `supports_video` の受け渡し、`input_audio` / `video_url` の構築、システム通知・空本文・再入防止・サイズガードの実装。
- `sea/sluice.py` — `_NON_USER_ROLES` を追加し、`openai_compat` の `supports_audio` / `supports_video` を `_media_rules` に反映。
- `builtin_data/models/meta-muse-*.json` (6 ファイル) — `supports_audio: true`, `supports_video: true` を追加。
- `saiverse/model_defaults.py` / `frontend/src/i18n/messages.json` — 音声・動画要約モデルロールの説明を「Gemini 系のみ対応」から対応モデル一般（Gemini・Meta Muse 等）へ更新。
- ドキュメント: `docs/api-keys/meta.md`, `docs/reference/providers.md`, `docs/reference/api-endpoints.md`, `docs/intent/meta_muse_provider.md`, `docs/overview/in_flight.md`。

---

## 4. 検証の境界

### ローカル自動検証で証明する範囲
- 実同梱 `ffmpeg` による WAV→MP3 正規化、OGG→MP3 オンデマンド変換と 2 回目以降のキャッシュヒット（ffmpeg 再実行なし・バイト列一致）、H.264+AAC MP4 正規化。
- `/api/media/upload-audio`, `/api/media/audio/{name}`, `/api/info/item/{id}`, `_store_audio_attachment`, `serialize_history_message` の MP3 新規保存およびレガシー OGG 互換再生。
- `OpenAIClient` + 実 OpenAI SDK + `httpx.MockTransport` で、`input_audio` (`format: "mp3"` / `"wav"`) と `video_url` (`data:video/mp4;base64,...`) が Meta Chat Completions 契約どおりの JSON で送出されること、および音声/動画のみメッセージ・システム通知・非 user 役割・サイズ超過/非 MP4 フォールバック・`__skip_*_summary__` 再入防止。
- `sea/sluice.py` のトークン見積もりとクライアント実挙動の一致、`nvidia_nim` / `openai_codex` 非影響、Gemini の MP3/OGG 両対応回帰。

### 実 API 疎通確認で証明した範囲（2026-12-12、隔離環境・ダミーメディアのみ）
- まはーの承認のもと、本番ペルソナ・DB に触れず隔離一時フォルダの合成音声（Windows TTS による発話）・合成動画で Meta 実 API (`https://api.meta.ai/v1/chat/completions`) を 6 パターン検証し、すべてエラーなく通過した:
  1. `muse-ember-1.1` + 新規 MP3 (32kbps mono 16kHz): 発話内容を正確に文字起こしできた。
  2. `muse-ember-1.1` + レガシー OGG → 自動変換キャッシュ (`.ogg.mp3`): サイドカーが生成され、変換後の音声を聞き取れた。
  3. `muse-ember-1.1` + 新規 AAC-in-MP4 動画: 背景色（映像）と AAC 音声トラックの発話の両方を正確に認識した。
  4. `muse-ember-1.1` + 旧 Opus-in-MP4 動画: 背景色と Opus 音声トラックの発話の両方をそのまま認識したため、既存動画のオンデマンド再エンコード／キャッシュ機構は不要と判断できた。
  5. `muse-spark-1.3` + 新規 MP3: エラーなく聞き取れた（発話の聞き取りにわずかな揺れはあるが実用の範囲）。
  6. `muse-spark-1.3` + 新規 AAC-in-MP4 動画: 背景色と動画内音声の両方を正確に認識した。

### 残る実機確認
- PR で `develop` へ取り込んだ後、実際の SAIVerse チャット画面（音声・動画添付、Open アイテム再生）と会話内での `muse-spark-1.3` の音声体感品質をまはーが確認する。

---

## 経緯

- 2026-12-12: まはーから Muse の音声・動画マルチモーダル対応の相談を受け、公式仕様（`media-understanding` / `muse-wonder` / `muse-spark` / `muse-ember` / Chat Completions スキーマ）と SAIVerse 実装を突合。Gemini も MP3 をネイティブに読めることを確認し、「新規アップロード音声は MP3 一本化（切替設定なし）＋ 既存 OGG は送信時に MP3 変換して横にキャッシュ ＋ `muse-spark-1.3` も音声対応扱い」の方針でまはーと合意。入口ゲートレビュー (`plan-reviewer`) の指摘を反映して実装し、出口ゲートレビュー (`code-reviewer`) の指摘 6 件（Windows 一時ファイル読込時の `OSError` 保護、パラメータ付き MIME 正規化、AAC ADTS 偽装判定、モデルロール説明文更新等）を修正して PASS。
- 2026-12-12: まはーの承認を得て隔離環境から Meta 実 API へ合成ダミー音声・動画 6 パターンを送信し、全件通過（新規 MP3・OGG→MP3 変換キャッシュ・新規 AAC-in-MP4・旧 Opus-in-MP4 のすべてで映像と音声を認識、`muse-spark-1.3` でも音声・動画とも認識成功）。旧 Opus-in-MP4 がそのまま通ったため動画側の変換キャッシュは不要と確定。
