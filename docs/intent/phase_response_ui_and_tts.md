# Phase 分け応答の本格 UI・Pulse 視覚グルーピング・TTS 打ち切り切り替え

**ステータス**: 🟣 検証待ち（PR 1 実装・Exit-Gate レビュー完了）
**関連**:
- [codex_output_phase_passback.md](../issues/archive/codex_output_phase_passback.md)（`output_phases` の SAIMemory 保存・送り返し）
- [voice_tts_pipeline_streaming.md](voice_tts_pipeline_streaming.md)（Beat 単位 Pipeline Streaming・`persona_speak` フック）
- [voice_tts_playback_queue.md](voice_tts_playback_queue.md)（フロント再生キュー・`pulse_id` 単位 preempt）
- [screen_avatar.md](screen_avatar.md)（ルームビューの字幕・口パク連動）

## 1. 背景と目的

OpenAI の Responses API（`openai_codex` および後続で正規移行する `openai_responses`）では、GPT-5.4 / GPT-6 以降のモデルが 1 回の応答を複数の出力メッセージ（途中の経過報告・独り言 `phase: "commentary"` と最終回答 `phase: "final_answer"`）に分けて返す。

現状の SAIVerse は次 3 点に課題がある:

1. **チャット表示**: `commentary` と `final_answer` を改行で連結した 1 本の文字列としてそのまま表示しており、経過の独り言と最終回答の区別がつかない。
2. **スペルループ複数ラウンドの視認性**: 1 回の Pulse でスペルが挟まって複数 Beat（複数吹き出し）に分かれたとき、履歴 API が `pulse_id` を返さずフロントも「同じペルソナの連続か」しか見ていないため、**全く独立した別ターンの連続発言と、同じ Pulse 内のスペル連鎖発言が見分けられない**。
3. **ルームビューのフキダシと TTS 読み上げ**: `commentary` が流れている間も即座に反応を始めたい一方、`final_answer` が始まった後は `commentary` の続きを喋らせ続けず、即座に打ち切って `final_answer` へ切り替えたい。

本 intent は、正規 Responses API プロバイダ導入の前段（かつ既存の `openai_codex` にも即効く土台）として、これら 3 点を一貫した契約で実装する。

## 2. 設計方針（まはー確定事項 2026-12-12）

1. **Phase 分け応答の Codex 式 3 段階入れ子表示**
   - **完了後の既定（1 段目閉）**: 吹き出し上部に 1 行のまとめトグル（作業経過）を閉じた状態で置き、メイン領域には **`final_answer` の本文だけ**を表示する。
   - **1 段目展開（2 段目）**: まとめトグルを開くと、思考プロセス（折り畳みブロック）・活動ログ（折り畳みブロック）・`commentary` 本文（**`commentary` テキスト自体はさらに畳まない**）が並ぶ。`commentary` 内に書かれたスペルの結果（`<details class="spellResult">`）もその位置に収まる。`auto_recall` / `_reflexFallback` は従来どおり 1 段目の外（上）に残す。
   - **2 段目展開（3 段目）**: 思考プロセス・活動ログ・各スペル結果の中身を個別に開閉できる（完了後は既定で閉じた状態）。
   - **ストリーミング中の遷移**: `commentary` が流れている間は経過ブロックを展開状態でリアルタイム表示し、**`final_answer` の可視本文が初めて確定した瞬間に経過ブロックを 1 回だけ自動で折りたたみ、メイン領域を `final_answer` 表示へ切り替える**（その後のユーザー手動開閉は尊重し、`speak_persisted` での ID 付与や `syncAfterResponse` を跨いでも再マウントで失われない）。
   - **安全フォールバック**: `commentary` のみ（`final_answer` 不在）、中断 (`_interrupted`)、phase 情報なし、あるいは整合検証を通らない応答では、メイン領域が空にならないよう従来どおり全文を直接表示する。
2. **Spell ループ複数ラウンドの視覚的グルーピング（折りたたまない）**
   - スペル前の Beat にも重要な発言が含まれるため、**スペルループの各ラウンドの本文は一切折りたたまない**。
   - 画面上の可視メッセージ列で、同じ `persona_id` かつ同じ非空 `pulse_id` が連続する Beat 群を「同一 Pulse の連続発言」として視覚的に連結表示（左側の連結レール・狭い正マージン間隔・2 発目以降のヘッダ省略）し、別 `pulse_id` や `pulse_id` 欠損（旧 DB 行）の独立発言とは一目で区別できるようにする。
3. **ルームビューのフキダシ & TTS 読み上げの即開始＋打ち切り切り替え**
   - `commentary` 到着時点から即座にフキダシ表示と TTS 読み上げ（sub-speak）を開始し、反応速度を損なわない。
   - `commentary` 再生／表示の途中で発声可能な `final_answer` が到着したら、**フキダシは即座に `final_answer` へ切り替え（再生中・完了後の余韻時間も含め逆戻りしない）、TTS は当該 `message_id` の進行中・待機中 `commentary` 合成・再生のみを打ち切って `final_answer` を読み上げる**（同 Pulse の先行 Beat の音声は壊さない）。確定後に吹き出しへ残る保存済み `.wav` および「音声を再生成」の対象も `final_answer` 音声とする。
   - TTS 合成ワーカーを担う別アドオン `saiverse-voice-tts` も、SAIVerse 本体と対で後方互換な契約として同時改修する。
   - **既知スコープ境界**: Godot Vessel (`claim_message_voice=True`) および Stack-chan (`saiverse-stackchan-addon`) 側の専用 `reset_stream` / `audio_preempt` ハンドリングは後続とし、PR 1 では既存の安全動作（無害・両フェーズ読み上げ維持、および PCM 側ストリーム終了通知）を壊さない。

## 3. 不変条件

1. **SAIMemory の LLM 送り返し用 `output_phases` 契約を壊さない**: `llm_clients/output_phases.py` の `join_message_texts` / `output_phases_for_text` / `align_output_phases_to_spell_round` および SAIMemory 保存・`_build_input` 再分割は現行のまま一切変更しない。表示用の変換・整合検証は別関数（`prepare_display_output_phases` / `align_display_output_phases_to_spell_round` / `display_output_phases_for_text`）として分離し、`building_messages.metadata` 側に保存する。
2. **本文 (`content`) の完全性と非消失**: `building_messages.content` は従来どおり全 phase を連結した文字列を保持する（他ペルソナへの転写・検索・旧クライアント互換を保つ）。履歴 API (`serialize_history_message`) も `display_output_phases_for_text` で `content` と整合確認できたものだけ返し、UI が `commentary` を折りたたむのは「`commentary` と `final_answer` の両方に可視本文がある」場合だけとする。
3. **既存ストリーミング契約との後方互換**: LLM クライアントの `generate_stream` は、従来の `str` と `{"type": "thinking", "content": str}` に加えて `{"type": "phase", "phase": "commentary" | "final_answer" | None}` を yield できる。`str` チャンクの連結結果は `state["text"]` と常に一致する。`{"type": "phase", ...}` はメッセージ境界の `"\n"` より**前**に yield し、無句読点 `commentary` が境界 `"\n"` で不要な TTS 発火を起こさないようにする。
4. **アドオン後方互換と単一スレッド所有権**: `persona_speak` フックに追加する `reset_stream` / `phase` キーワード引数は省略可能とし、`reset_stream=True` の即時打ち切り信号は `text_for_voice=""`, `is_final=False` で送る。`saiverse-voice-tts` 内では `_MessageState`・`sd_stream`・`audio_stream` の生成・解体を 100% 単一ワーカースレッド所有とし、`speak_hook` スレッドは世代番号インクリメント・`abort_event.set()`・`audio_preempt` 通知・リセットジョブ投入のみを行う。
5. **DB マイグレーション不要**: `building_messages` テーブルは既に `pulse_id` 列と `metadata_json` 列を持つ（`database/models.py:877-908`）。新規列・テーブル追加は行わない。

## 4. アーキテクチャと各層の設計

### 4.1 LLM クライアント層（`llm_clients/openai_codex.py`・`llm_clients/output_phases.py`）

- **`_iter_chunks` の phase 通知**:
  - `response.output_item.added` (`type == "message"`) で、まず `_note_message(item, added=True)` して `phase = _normalize_phase(item.get("phase"))` を確定し、**境界改行 `"\n"` を yield する前に** `{"type": "phase", "phase": phase}` を yield する（前回通知済みと同じでなく非 `None` の場合、または新メッセージ境界で明示通知）。その後、必要なら境界改行 `"\n"` を yield する。
  - これにより、`final_answer` 開始直前の境界 `"\n"` が `commentary` 扱いで TTS 文区切り発火を起こす問題を防ぎつつ、`str` チャンク全結合 == `state["text"]` の不変条件を 100% 維持する。
  - `output_item.added` が欠けて `delta` の `item_id` 切替で気づいた場合や、delta 無しで `done`/`completed` のみ届いた場合も、`source_ids` と `message_texts` のペアごとに（`phase` → 必要なら `"\n"` → 本文）を個別 yield する。
- **表示用 `output_phases` の組み立てと検証（`llm_clients/output_phases.py`）**:
  - `display_output_phases_for_text(value, text)`:
    - `coerce_output_phases` 後、`output_phases_for_sent_text` で完全一致すれば即採用。
    - そうでなくても、各 entry の `text.strip()` が `text` 内に順に並び、entry 間および前後が純粋な空白・改行（例: `<user_only>...</user_only>\n\n` の 2 重改行境界）のみで構成され、非空白文字が 1 文字の過不足もなく一致する場合に採用する。`<in_heart>` やコードフェンスが phase 境界を跨いだ場合や編集済みメッセージでは不一致となり安全に `None` を返す。
  - `prepare_display_output_phases(phases, raw_text, *, display_text=None)`:
    - 単一 Beat（スペル無し）用。各 entry の `text` に `strip_in_heart(strip_marks(...))`（および `wrap_spell_blocks` が必要なら適用）を通し、空エントリを除いて `display_output_phases_for_text(..., expected_display_text)` で検証して返す。
  - `align_display_output_phases_to_spell_round(raw_text, phases, spell_blocks, display_text)`:
    - スペルあり Beat（`BeatSegment.text` = `"\n".join([text_before?, user_only_blocks..., text_after?])`）および上限超過 overflow 締め Beat 用。各 `<user_only>...</user_only>\n` ブロックをその `/spell` 行が存在した元メッセージへ帰属させ、`strip_in_heart(strip_marks(...))` を通したうえで `display_output_phases_for_text(..., expected_display_text)` で検証して返す。
  - `slice_display_output_phases_prefix(raw_text, phases, prefix_text)` / `strip_display_output_phases_prefix(phases, strip_prefix, remaining_display_text)`:
    - `_emit_bubble1_early` と `_emit_beat_segments(..., strip_prefix=...)` でも Phase 情報を維持するための前後スライス補助関数（不整合なら `None`）。
  - `extract_final_answer_text(phases)`:
    - `phases` に非空の `final_answer` エントリが 1 件以上あればその結合テキストを返す（非ストリーミング／`emit_say`／`regenerate_audio` での音声対象抽出用）。

### 4.2 SEA ランタイム層（`sea/runtime_llm.py`・`sea/runtime_emitters.py`・`sea/runtime.py`）

- **`_consume_pipeline_stream` (`sea/runtime_llm.py`)**:
  - 状態変数: `current_phase: Optional[str] = None`、`saw_commentary_tts = False`、`preempted_to_final = False`、`final_answer_start_pos: Optional[int] = None`、`final_phase_pending_body = False`。
  - `isinstance(chunk, dict)`:
    - `type == "thinking"` → 既存どおり `streaming_thinking`。
    - `type == "phase"` → `next_phase = normalize_phase(chunk.get("phase"))`。もし `next_phase == "final_answer"` かつ `current_phase != "final_answer"` なら、`final_phase_pending_body = True` を立てて境界 `"\n"` や未送出 `commentary` 残余を TTS に流さないガードに入る。`current_phase = next_phase`。
    - その他の未知 `dict` は無視して `text_chunks` に積まない（`TypeError` 防止）。
  - `str` チャンク受信時:
    - `text_chunks.append(chunk)`、`streaming_chunk` へ（`current_phase` が非 `None` なら `"phase": current_phase` を添えて）送出。
    - `pipeline_msg_id` が有効なとき:
      - `current_phase == "final_answer"` かつ `final_phase_pending_body` が真のとき:
        - `chunk` が境界の空白/改行のみなら、未送出 `commentary` を発火させずスキップし、`last_emit_pos = len(_buf)` へ進める（`spell_line_start` もクリア）。
        - 非空白文字が届いた瞬間に `final_phase_pending_body = False`、`final_answer_start_pos = chunk_start_pos`、`last_emit_pos = chunk_start_pos`、`spell_line_start = None` にセット（未送出の `commentary` 残余を無発火で破棄）。
      - **軽量ハイブリッド TTS 打ち切り条件（アプローチ C）**:
        - `saw_commentary_tts` が真、`not preempted_to_final`、`current_phase == "final_answer"`、`final_answer_start_pos is not None` のとき:
        - `final_buf = _buf[final_answer_start_pos:]` を検査し、(1) 先頭が `/` 始まり（`/spell` / `/quick_spell` 候補でまだ改行未確定）でない、(2) 未閉鎖 `<in_heart>` 内でない、(3) `_SPELL_PATTERN` 行を除外した可視部分に対して `_has_voiceable_content(strip_marks(strip_in_heart(...)))` が真になった瞬間に 1 回だけ `preempted_to_final = True` とし、`sub_seq += 1` + `runtime._emit_sub_speak(..., sub_text="", sub_seq=sub_seq, phase="final_answer", reset_stream=True)` を即時発火する。
        - なお、もし文区切りが先に確定して `_emit_fragment` が `current_phase == "final_answer"` で発火しようとしているのにまだ `not preempted_to_final` なら、その直前でも確実に `reset_stream=True` を 1 回だけ撃つ。
      - `current_phase == "commentary"` で `_emit_fragment` が実際に発火したら `saw_commentary_tts = True` を立てる。
  - ツールモードのストリーミングループ（`sea/runtime_llm.py:6345`）でも `isinstance(chunk, dict)` の `phase` / 未知 dict を処理し、`streaming_chunk` に `"phase"` を載せる。
- **表示用 `output_phases` の全確定経路への配線**:
  - `BeatSegment` に `display_output_phases: Optional[List[Dict[str, Any]]] = None` を追加。
  - `_run_spell_loop`: ラウンド Beat（`align_display_output_phases_to_spell_round`）、`/quick_spell` 終端、上限超過 overflow 締め Beat、通常締め Beat（`prepare_display_output_phases`）すべてに `display_output_phases` を付与（`text_stream_error` 時は `None`）。
  - `_emit_bubble1_early` / `_emit_beat_segments(..., strip_prefix=...)` / `_build_say_metadata` / `_close_streaming_beat` / 通常ストリーミング完了 (`streaming_complete`) / 非ストリーミング完了 / ツールモード完了 / `_lg_say_node` (`sea/runtime.py`) のすべてで、`building_messages.metadata["output_phases"]` と SSE イベント (`streaming_complete` / `say`) に `display_output_phases` を載せる。
  - `streaming_complete` には正規化済み `output_phases`（および `display_content` 差分がある場合の `content`）を載せ、フロントの `syncAfterResponse` キー突合ズレも防ぐ。
- **`emit_sub_speak` / `emit_say` / `emit_speak` / `emit_speak_finalize` (`sea/runtime_emitters.py`)**:
  - `emit_sub_speak` に `phase: Optional[str] = None`, `reset_stream: bool = False` を追加。`reset_stream=True` のときは `sub_text == ""` でも短絡せず `dispatch_hook("persona_speak", ..., text_raw="", text_for_voice="", sub_seq=sub_seq, is_final=False, phase=phase, reset_stream=True)` を発火。
  - `emit_say` / `emit_speak` / `emit_speak_finalize(final_voice_text=None)` で `metadata["output_phases"]` に非空の `final_answer` が含まれる場合は、`text_for_voice` も `strip_user_only(strip_in_heart(strip_marks(final_answer_text)))` に絞る（非ストリーミング・ツールモードでも `commentary` を読み上げない）。

### 4.3 履歴 API（`api/routes/chat.py`）

- `ChatMessage` モデルに 2 項目を追加:
  - `pulse_id: Optional[str] = None`（`msg.get("pulse_id")` から設定）
  - `output_phases: Optional[List[Dict[str, Any]]] = None`（`metadata.get("output_phases")` を `display_output_phases_for_text(..., content)` で整合検証して設定）
- `serialize_history_message` が `pulse_id` と検証済み `output_phases` を返す（`api/routes/world.py` のセッションログも共用）。

### 4.4 フロントエンド UI（`frontend/src/lib/messagePhases.ts`・`page.tsx`・`page.module.css`・`playAudio.ts`・`useClientActions.ts`）

- **純粋ヘルパモジュール新設（`frontend/src/lib/messagePhases.ts`）**:
  - `OutputPhaseEntry = { phase: 'commentary' | 'final_answer' | null; text: string }`
  - `appendStreamingPhaseChunk(phases, chunk, phase)`: `phase === 'final_answer'` 到着直後の先頭単独 `"\n"`（境界改行）で空エントリを作らず無視しつつ、同一 phase 末尾へ連結・異 phase で新規追加。
  - `hasVisibleFinalAnswer(text)`: `<in_heart>...</in_heart>`・未閉鎖 `<in_heart>`・先頭 `/spell` / `/quick_spell` 候補行を除いた可視文字が 1 文字以上あるか判定（ストリーミング中の誤自動折りたたみ・字幕誤切替を防止）。
  - `splitDisplayPhases(phases, fallbackContent, isStreaming)`:
    - `commentaryEntries` と `finalEntries` を分離。
    - `hasCollapsibleCommentary`: `commentaryEntries.length > 0 && hasVisibleFinalAnswer(finalText)`。
    - `isCommentaryLive`: `isStreaming && commentaryEntries.length > 0 && !hasVisibleFinalAnswer(finalText)`。
    - `visibleMainText`: `hasVisibleFinalAnswer(finalText)` なら `finalText`、それ以外は `fallbackContent`。
  - `selectRoomViewCaptionText(msg)`: `streamingSpeech` / `audioSpeech` / 余韻時間の末尾 `assistant` メッセージ（第 3 分岐）すべてで共通使用し、可視 `final_answer` があれば `final_answer` のみ、未到着の `commentary` 中は `commentary` 本文を返す。
  - `computePulseChainFlags(visibleMessages)`: 非表示移動通知を除いた**可視メッセージ列**上で、前後メッセージとの同一 `speakerId` かつ同一非空 `pulse_id` を判定（`pulse_id` 欠損・異 `pulse_id`・異話者・可視システム通知・エラーでは必ず連結を切る）。
- **安定キーと専用 1 段目折りたたみコンポーネント（`page.tsx` + `PhaseWorkDetails`）**:
  - ストリーミング生成バブルに不変の `_clientKey` を付与し、`key={msg._clientKey || msg.id || idx}` として `speak_persisted` や `syncAfterResponse` の `id` 付与でカード全体が再マウントされないようにする。
  - `PhaseWorkDetails` コンポーネント: ローカル `isOpen` state を `onToggle` で同期しつつ、`prevLive === true && !isLive` の遷移エッジで **1 回だけ** `setIsOpen(false)` する（完了済み履歴は初期値 `false`、ライブ `commentary` 中は初期値 `true`）。2 段目の `thinkingBlock` / `activityBlock` も 1 段目完了時は既定閉とする。
  - `streaming_chunk` / `streaming_complete` / `say`（重複・新規双方）/ `syncAfterResponse` / `cancelled` / `auto_recall` のすべてで `pulse_id` / `_pulse_id` / `output_phases` / `_streamingPhases` / `content` を整合同期する。
  - コピーボタンと `AddonBubbleButtons` の `messageText` には `visibleMainText` を渡す。
  - 新設 UI ラベルはすべて `frontend/src/i18n/messages.json`（ja / en）と `uiText(...)` / `data-i18n` で登録する。
- **Pulse 視覚グルーピング（`page.module.css`）**:
  - 既存の正マージン規約（`page.module.css:270-294`）を厳守し、負マージンは一切使わない。
  - `pulseChainContinued`（`samePulseAsPrev`）のみヘッダ省略＋狭い正マージン (`0.3rem`)、左側に縦の連結レール（疑似要素）をライト／ダーク両テーマ対応で描画する。
- **フロント音声打ち切り（`playAudio.ts` & `useClientActions.ts` & `page.tsx`）**:
  - `stopAudioForMessage(messageId)`: `playbackQueue` から `item.messageId === messageId` のみ除去・`resolve()` し、`currentItem?.messageId === messageId` のときのみ再生停止 → `clearWatchdog()` → `void startNext()`（空なら `notifyPlaybackChange()` で RoomView 口パク解除）。**同一 `pulse_id` の他 Beat (`msg_1`) は絶対に切らない**。
  - `playAudioExecutor`: `shouldPreemptForNewPulse(pulseId)` なら従来どおり `preemptCurrentPulse`；それ以外で `event.data?.preempt === true` かつ `event.message_id` があるときは、同一 `message_id` の旧待機・再生中アイテムのみを停止・除去（再生中が同一 `message_id` なら先頭差し替え `unshift`、別 Beat が再生中なら末尾維持）して新ストリームへ切り替える。
  - `stopAudioExecutor` (`action: "stop_audio"`) を `useClientActions.ts` に登録。
  - `page.tsx` の `useAddonEvents` で `event.event === 'audio_preempt'` のペイロードが `addonMetadata[msg_id][addon]` の `audio_path`/`audio_stream_url` 等を汚染しないようガードする。

### 4.5 `saiverse-voice-tts` アドオン側の対改修（`c:\Users\shuhe\workspace\saiverse-voice-tts`）

- **`speak_hook.py`**:
  - `_enabled`、`claim_message_voice`、`auto_speak` の 3 チェックを**すべて通過した後**で `reset_stream = bool(_kwargs.get("reset_stream", False))` を処理し、`reset_tts_stream(message_id, pulse_id=pulse_id)` を呼ぶ。
- **`tools/speak/playback_worker.py`**:
  - `_TTSWorker` にスレッド安全な `_state_lock` 保護の `_message_generations: Dict[str, int]`・`_message_abort_events: Dict[str, threading.Event]`・`_preempt_next_gen: Dict[str, int]` を導入（既存テストの `__new__` 生成互換のためヘルパ経由で遅延初期化）。
  - `_Job` に `generation: int = 0`、`_MessageState` に `generation: int = 0`・`abort_event: threading.Event` を持たせ、新設 `_ResetJob(message_id, pulse_id, generation)` をキュー投入する。
  - **`reset_message_stream(message_id, pulse_id)`（フック側スレッド）**:
    1. ロック下で `new_gen = generations[msg_id] + 1`、`generations[msg_id] = new_gen`、`_preempt_next_gen[msg_id] = new_gen`。
    2. 実行中 `abort_event` があれば `.set()`（音声を送り出すペースの調整・音声合成・スピーカーへの書き込みで待っている処理が、すぐに待つのをやめる）。
    3. `emit_addon_event("saiverse-voice-tts", "audio_preempt", message_id=message_id, data={"pulse_id": pulse_id, "reason": "phase_final_answer"})` を即発火。
    4. `_ResetJob(message_id, pulse_id, new_gen)` を `_queue` へ投入。
  - **ワーカー単一スレッド側（`_run` / `_process` / `_play_streaming`）**:
    - `_ResetJob` を受け取ったら、残存している `state.generation < job.generation` のアイドル `_MessageState` を `_teardown_message_state` で確実に解体（`sd_stream` / `audio_stream` / `pcm_stream` クローズ、旧 `collected` 破棄）。
    - `_process` 入口で `job.generation < current_gen` なら即スキップ。また `state` が旧 generation のまま残っていれば先に teardown する。
    - 音声合成は、全エンジン共通の `tools/speak/engine/interruptible.py` を通して呼ぶ。合成を別スレッドで動かし、`abort_event` が立ったらワーカーだけがすぐに先へ進む。各エンジンの側には打ち切りの処理を持たせない（エンジンと待ちの種類ごとに個別に対処すると、必ず漏れが残る）。
    - ワーカーが先へ進んだ後も別スレッドに残っている合成処理では、エンジンから制御が戻った時点で、接続を閉じる・子プロセスの残りの応答を読み捨てる、という後始末をして終了する。**同じエンジンを同時に二つの合成で使わない**ため、この後始末が終わるまで次の合成を始めない。依頼ごとに独立した接続を使うクラウドのエンジン（`concurrent_requests = True`）では、待たずに次を始める。
    - したがって最終回答の声が出るまでの時間は、クラウドのエンジンでは途中経過の合成に左右されない。モデルが一つしかないローカルの GPT-SoVITS / Irodori と外部 GPT-SoVITS サーバーでは、途中だった一文の合成が終わるまで待つ（途中経過の声はその前に止まっている）。
    - ストリーミング再生（`_play_streaming`）が打ち切られたときは、スピーカーと配信を閉じる処理（`_teardown_message_state`）を行ったうえで **`True` を返す**。一括合成でのやり直しはせず、「この吹き出しに音声は無い」という画面への知らせ（`notify_no_audio`）も出さない。
    - 打ち切りのときの `_teardown_message_state` は、MP3 の配信を閉じて消し、PCM の配信は開いたまま、送り終えていない音だけを捨てる。StackChan は一つの `message_id` の音声を一度しか受け取り始めないので、PCM の配信を閉じると最終回答の声が届かない。PCM の配信は、一文の合成が失敗したときも閉じず、発話が終わったときに閉じる。StackChan アドオンが既に gateway へ送った途中経過の声（数秒ぶん）は取り消せず、鳴り終わってから切り替わる。
    - 打ち切りのたびに増える番号（`generation`）が最新かの確認と、`audio_ready` / `audio_completed` の送信は、番号を増やす側と同じロックの中で行う。古い声の知らせが、画面に声を止めさせる知らせ（`audio_preempt`）の後に出ないようにするため。
    - `_preempt_next_gen` は `_notify_stream_ready` と非ストリーミング `_notify_audio_ready` の**双方**で `job.generation >= preempt_gen` のとき消費して `data["preempt"] = True` を付与し、さらに全終端経路（`notify_no_audio`・`_finalize_message_state`・非ストリーミング完了・エラー終了）で確実にクリアしてリークを防ぐ。
    - 非ストリーミング経路でも `engine.synthesize()` 復帰後に `job.generation < current_gen` なら即破棄する。
- **`tools/speak/audio_stream.py` & `api_routes.py`**:
  - `_StreamContext` に `version: Optional[str]` と per-context `encode_lock: threading.Lock` を追加し、`lameenc.Encoder.encode()` / `flush()` を保護。
  - `open_stream(message_id, sample_rate, version=None)`・`has_stream(message_id, version=None)`・`subscribe(message_id, version=None)` でバージョン指定時は不一致を拒否（`stream_audio` の `?v=...` クエリを検証し、旧 `commentary` URL 遅延取得が新 `final_answer` ストリームを二重再生するレースを防止）。
  - `regenerate_audio` の DB フォールバック（`api_routes.py:330`）でも `found.get("metadata", {}).get("output_phases")` から `final_answer` 抽出を優先する。
- **`addon.json`**:
  - `client_actions` に `stop_audio`（`event: "audio_preempt"`, `action: "stop_audio"`, `requires_active_tab: false`, `requires_enabled_param: "client_side_playback"`, `on_failure_endpoint` なし）を追加する。

## 5. 検証計画

1. **Python 単体・結合テスト（SAIVerse）**:
   - `openai_codex._iter_chunks`: `commentary` → `final_answer` で `{"type": "phase"}` が境界 `"\n"` より前に出て、`str` 全結合 == `state["text"]`・`output_phases` 非破壊・delta-less (`done`/`completed`) 複数 phase 対応を確認。
   - `llm_clients/output_phases.py`: `prepare_display_output_phases`・`align_display_output_phases_to_spell_round`（`</user_only>\n\n` 2 重改行境界・`<in_heart>`・`==marks==`・phase 跨ぎ `<in_heart>` での `None` 退避）・`display_output_phases_for_text`・前後スライス。
   - `sea/runtime_llm.py` / `sea/runtime_emitters.py`: 無句読点 `commentary` が境界 `"\n"` で TTS 誤発火しないこと、`/spell` 分割チャンク `"/"` や `<in_heart>` のみ `final_answer` で無音打ち切りされないこと、実発声 `final_answer` 到着時に `reset_stream=True` が 1 回だけ発火すること、非ストリーミング `emit_say` で `final_answer` のみ音声化されること、ツールモードで `dict` チャンク `TypeError` が起きないこと。
   - `api/routes/chat.py`: `serialize_history_message` が `pulse_id` と整合検証済み `output_phases` を返し、不一致時は `None` に倒すこと。
2. **Frontend テスト・型チェック・ビルド**:
   - `frontend/scripts/test-message-phases.cjs`: phase 分割、境界 `\n` 無視、`/spell`・`<in_heart>` ガード、RoomView 字幕（ライブ・音声再生中・余韻時間）、可視メッセージ列上の Pulse 連結判定（同 pulse / 異 pulse / 欠損 pulse_id / 非表示移動通知スキップ / 可視通知区切り）。
   - `frontend/scripts/test-play-audio-preempt.cjs`: 同 pulse 別 Beat (`msg_1`) を壊さずに `msg_2` のみ `stop_audio` / `preempt: true` で切り替わること、`notifyPlaybackChange` が `null` を通知すること。
   - `npm test` + `npx tsc --noEmit` + `npm run build` + i18n キー検証。
3. **`saiverse-voice-tts` テスト**:
   - `tests/test_stream_preempt.py`: アイドル `_MessageState` 再利用防止、`abort_event.wait` 即時解除、旧 generation ジョブスキップ、`audio_preempt` + `audio_ready(preempt=True, 新?v=...)`、非ストリーミングフォールバック時の `preempt` 付与と全終端クリア、`claim_message_voice=True` / `auto_speak=False` で誤 `audio_preempt` しないこと、`audio_stream` バージョン不一致 404、`regenerate_audio` フォールバックでの `final_answer` 抽出、既存 `test_no_audio_notice.py`・`test_manifest.py` 含む全件パス。

## 6. 経緯

- 2026-12-12: まはーとの設計相談で、OpenAI Responses API の正規移行（案 B-1、GPT-6 以降限定）の前段として、Codex 式 3 段階 Phase UI・Spell ループの同一 Pulse 視覚グルーピング（折りたたまない）・ルームビューフキダシ＆TTS 打ち切り切り替えを第 1 弾として切り出す方針が確定。
- 2026-12-12: Entry-Gate レビュー (`APPROVE WITH REVISIONS`) を実施し、C1〜C6・I1〜I6・M1〜M3（`voice-tts` 単一スレッド所有＋世代管理、非ストリーミング `preempt` 網羅、`message_id` 限定打ち切り、`phase` 先行 yield、軽量ハイブリッド打ち切り判定、`</user_only>\n\n` 表示整合検証、React 安定キー＋遷移エッジ制御、RoomView 余韻時間対応）をすべて本 intent に取り込んで実装着工。
- 2026-12-12: SAIVerse・`saiverse-voice-tts` 両リポジトリで実装と全テストを完了。Exit-Gate コードレビュー指摘 10 件（Important 4・Minor 6）を解消し、再検収で `APPROVE` を取得。PR 1 を起票して実機検証待ちへ移行。
- 2026-12-13: `saiverse-voice-tts` 側を作り直した。初版では「合成を待つ間ワーカーが止まる」という同じ指摘に、エンジンと待ちの種類ごとに個別に対処していたため、8 回レビューしても指摘が無くならなかった。打ち切りの処理を `interruptible.py` の一か所に移し、クラウドと外部 GPT-SoVITS のエンジンは元の実装に戻した（§4.5）。作り直しの途中で、初版では PCM の配信を閉じていたため StackChan に最終回答の声が届かないことと、打ち切りの 3 秒後にローカルの合成プロセスを落としてモデルを読み込み直していたことも分かり、あわせて直した。
