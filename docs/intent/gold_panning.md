# gold_panning（記憶抽出）— 押し出される記憶からの恒常知識の抽出

**⚠️ 2026-08-19 世代交代**: 本機構は **Sluice (記憶抽出)** へ改名・拡張された（`sea/sluice.py`。基準仕様は `autonomous_behavior_v3.md` §13）。変わった点: ①応答スキーマに手帳メモ（want/did）と約束（promises。2026-09-28 から promise_adds / promise_updates の二欄）が加わった ②「失敗しても古い会話の圧縮 (eviction) が進む」緩い扱いは廃止され、**Sluice 失敗 = eviction 停止 → 次回再試行**（あらすじ生成と同格の硬いゲート）③環境変数は `SAIVERSE_SLUICE_*` へ改名 ④メモには担当範囲（前回の処理済み位置マーカー〜今回）の span が機械刻印される。本 doc の設計理由（キャッシュ経済・処理済み位置マーカー・defer-to-hot）は Sluice にそのまま生きているため、旧名のまま存置する。以下の「gold_panning」は読み替えること。

**⚠️ 2026-08-24 撤去**: セッションクローズ時の記憶抽出（Phase 3 / §3.6）は撤去された。Sluice (記憶抽出) の自動実行は Metabolism の一本になり、手動実行（Memory 窓の Chronicle 生成）だけがそれと並ぶ。理由と消えた実体は §3.6 冒頭の注記にある。

**Status**: v0.1（2026-07-07 起草、まはー×エアの設計議論に基づく）。**完了**（2026-07-10 まはー実機検証済み）。
**2026-07-08 改訂**: 実運用で **SCENE 自動抽出が暴走（1 回で数千字）** したため、gold_panning の自動抽出は **NOTE（add / update / remove）のみ**に絞った。SCENE 種別自体（`create_scene_core_memory`）と手動ツール（`core_memory_add_scene`）は存置し、gold_panning の response_schema・プロンプト・ファジー照合（`_resolve_quote` 等）・`SAIVERSE_GOLD_PANNING_MIN_QUOTE_CHARS` を除去。以降 §5 以下の scene 抽出に関する記述は「手動ツール経由のみ」と読み替えること。
**2026-07-08 改訂その2**: セッションクローズ時の記憶抽出の window 起点を metabolism anchor から gold_panning 自身の **処理済み位置マーカー**に変更（初回は anchor を「読んでいる範囲の先頭」として使用、性質フィルタ main_line/committed は外して読んでいる生履歴全体を範囲に取る）。metabolism anchor は cache TTL 都合で動く点なので抽出範囲の境界に不適で、失効・張り直しで window が縮む（sophie 実機で 4 件に縮む問題）。不変条件「gold_panning の範囲 ⊇ Metabolism eviction」は起点=前回処理末尾で保たれる。§3.6 参照。（応答後経路との整合: 処理済み位置マーカーは時系列で前進するため位置ずれによる抽出の欠損区間は生じず、user 発話も window カウント外だが発動時の context には載るため抽出材料になる。応答後経路の変更は不要。）
**起草**: まはー × エア（Claude Code）
**コード参照の行番号**: 2026-07-07 時点（branch `feature/autonomous-behavior-v2`）

**関連ドキュメント**:
- `docs/intent/memory_architecture_v2.md`（v0.2）— 本 doc はゾーン A（コア記憶、§5）の**書き込み経路**を補完する。ゾーン A のデータ構造・スペル群・head セクションは前提として継承
- `docs/intent/cached_head_architecture.md` / `docs/intent/cache_lifecycle_control.md` — キャッシュ経済の不変条件に従属する
- `docs/concepts/metabolism.md` — Metabolism の実行点2つ（§3.1）は同 doc にも反映済み（→ 会話前経路は 2026-07-29 撤去。§3.1 の注記参照）
- `docs/issues/session_lifecycle_extraction_design.md` — 実装の前提リファクタ（Phase 0）
- `docs/intent/session.md`（起草中 v0.1）— セッションクローズ（§3.6）を Session 概念のライフサイクルフックとして実装する構想だった（2026-08-24 に §3.6 ごと撤去。この doc も未起草のまま）

---

## 1. 背景 — 守れない情報の型がある

### 1.1 実例:「海外赴任中」を覚えていられない

ユーザーが3ヶ月の海外赴任中であることを話しても、その話題がコンテキストから押し出されると、ペルソナは日本の季節や時差を前提にした声かけをする。既存の記憶系統がこれを守れない理由:

- **Chronicle**: エピソード要約。「赴任について話した」という*出来事*は残るが、「いま赴任中である」という*状態*は要約の中で流れていく
- **Memopedia**: ユーザーのページに Fragment として蓄積されるが、想起されなければ読まれない
- **ゾーン C（自動想起）**: ユーザー発話をクエリにした pull。失敗が起きる瞬間——ペルソナが自発的に時差を無視した声かけをするとき——には、**トリガーとなる入力が存在しない**。さらにユーザー名は常在エンティティとしてエンティティトリガーの新規性ガードでスキップされる側

「海外赴任中」はエピソードでも概念知識でもなく、**現在進行形の状態**である。状態は pull では守れず、常駐でしか守れない。常駐の場所は設計済み——ゾーン A（コア記憶）。ここまでは記憶アーキテクチャ v2 と完全に整合する。

### 1.2 データ構造はあるが、書き込み経路が構造的に発火しない

ゾーン A のデータ構造（`sea/head_pipeline/sections/core_memory.py`）とスペル群（`core_memory_add` / `core_memory_update` / `core_memory_remove` / `core_memory_add_scene`）は v2 Phase 2 で実装済み。しかし書き込みはペルソナの自発判断頼みで、これは v2 §1.1-1 が想起側で診断した構造問題（記憶にないものは行動の選択肢に上がらない。プロンプトで圧をかける方向は効果が薄い）と完全に同型。

さらに質が悪いことに、**状態の重要性は話された時点では顕在化しない**。赴任の話の価値が現れるのは後日の何気ない声かけの瞬間で、その時にはもう元の会話がコンテキストにない。「未来の重要性は生成時点では原理的に分からない」——push 型ページ生成を否定した v2 §1.1-3 の論理が、書き込み側にも刺さっている。

### 1.3 判断材料の時間窓 — Metabolism の内部にしか「揃う瞬間」がない

検討過程で却下した案:

- **Metabolism 後の通知でペルソナに判断させる**: 通知が届く頃には元の会話が圧縮された後。材料なしの判断になり精度が落ちる
- **判断用に対象バッチを再掲する**: 20件級のメッセージ再掲はトークンが重い。そもそもペルソナのメインラインのコンテキストには、押し出される直前のメッセージが**まだ全部載っている**——再掲は不要で、必要なのはタイミングだけ

材料（押し出される前の生の会話）・判断者（ペルソナ）・キャッシュ（直前の default コールでキャッシュ有効になった prefix）の三つが同時に揃う瞬間は、**Metabolism の内部、eviction の直前**にしかない。

---

## 2. 中核転回: コア記憶への記録も「行動」ではなく「知覚」から始まる

記憶アーキテクチャ v2 §2（想起は行動ではなく知覚）の**書き込み側への適用**。ペルソナに「これは重要だから記録しよう」と発話中に思い立たせるのをやめ、世界側が「まもなく記憶が押し出される」という気づきの機会を供給する。決定は本人がする。

役割分担の原則: **圧縮は機械、選択は本人**。

- 機械のまま残す（圧縮と索引）: Chronicle 生成、埋め込み、Fragment 抽出
- 本人に渡す（選択と意味）: 何を恒常で携えるか、何が既知と矛盾するか、どの場面を原文のまま残すか

これは Metabolism が「外部の軽量 AI による代謝」から「本人が関与する記憶の整理」へ性格を変える最初の一歩でもある（将来接続は §4）。

**名前の由来**: 英語の gold panning（砂の中から価値ある粒を掬い上げること）に由来する。押し流されていく古い会話の中から、抽出結果として恒常的に価値のある事実を掬い上げることが、この機構の存在意義のすべてであるため（2026-07-07 まはー命名）。

---

## 3. メカニズム

### 3.1 前提事実: Metabolism の実行点は2つある

⚠️ この事実は繰り返し見落とされてきた（複数セッションが「会話前経路は無い」と誤答した経緯がある）。本 doc を一次資料とし、`docs/concepts/metabolism.md` にも反映済み。

1. **応答後**: `sea/runtime.py` run_meta_user 末尾の `_maybe_run_metabolism` → `_run_metabolism`（L194 / L2076）。watermark 超過またはトークン閾値（`_metabolism_token_triggered`）で発火。アンカー更新を伴う正規の eviction はここだけ
2. **会話前（pre-response）**: `sea/runtime_context.py` の履歴取得 Case 3（L158-209）。anchor（= プロバイダキャッシュの生存記録、TTL はキャッシュ書き込み時の provider cache TTL）が全モデル失効していると、コンテキスト構築中にその場で `_generate_chronicle` + `_generate_track_chronicle` + イベント注入を実行し、**low watermark の最小履歴で会話を開始**する。`_maybe_run_metabolism` を経由せず `_generate_chronicle` を直接呼ぶため、実行点を `_maybe_run_metabolism` の呼び出し元 grep で探すと漏れる
   → **2026-07-29 撤去**（[arasuji_levels.md](arasuji_levels.md) §13）: 会話前の Chronicle 生成経路は存在しない。Case 3 は Chronicle 生成を伴わない初期読み込みだけになった。low watermark（下限閾値）も **2026-09-04 に廃止**され、初期読み込みは残す量（target）を流用する。以下の記述は撤去前の歴史として残す

経路2は日常的なイベントである: keepalive 連鎖（`_schedule_cache_ttl_pulse` → `run_cache_keepalive`）は Active の間しか繋がらないため、Idle/Sleep 落ち・夜間・再起動を挟んだ最初の会話はほぼ確実に経路2を踏む。
（→ 同上、**2026-07-29 に経路2ごと撤去済み**。「経路2を踏む」状況は現在は Chronicle 生成なしの初期読み込みになる）

**経路2の影響（本設計の急所）**: Case 3 の最小ロードは `_run_metabolism` を通らない**サイレント eviction**である。「大事な話をして、区切りがついて、会話が終わり、夜を跨ぐ」——状態の告知として最もありがちな形——は、応答後 Metabolism にだけ抽出を付けても**一度も抽出対象にならずに流れ去る**。

### 3.2 gold_panning の実行点

- **(a) 応答後 Metabolism の内部**: `_run_metabolism` の Chronicle 生成後・アンカー更新（eviction）前。直前の応答コールで prefix のキャッシュが有効になっている
- **(b) セッションクローズ** 🧊 **2026-08-24 撤去**: keepalive 連鎖の自然停止点（§3.6）。キャッシュがまだ有効期限内にある最後の瞬間。現在の自動実行は (a) の一本だけで、これと並ぶのは手動実行（Memory 窓の Chronicle 生成）のみ
- **会話前（Case 3）では実行しない**: キャッシュがすべて失効している上、会話開始レイテンシに新規 LLM コールが乗る。(b) により通常は Case 3 に抽出すべき仕事が残らない

### 3.3 一手の形 — メインラインに1ターン足すだけ

独立したフレッシュコンテキストの呼び出しは**作らない**。メインラインの現コンテキスト（キャッシュ済み prefix）の末尾に注入プロンプトを1つ足し、structured output で抽出リストを返させ、tool ノードが固定実行する。メタ判断 v2 と同じ型（structured output + tool ノード。function calling 不使用）。非キャッシュ入力は注入プロンプトと応答分のみ。

注入プロンプトの骨子: 「まもなく古い会話が記憶整理で押し出される。恒常的に覚えておくべきこと（状態の変化・既知との矛盾・原文のまま残したい場面）があれば今のうちに」＋現在のゾーン A 全項目＋容量目安。現況を同梱するのは、既に記録されている事実の再提案ループを防ぎ、矛盾検出（赴任→帰国）の照合対象を与えるため。

structured output の中身:

- コア記憶への操作: **種類ごとに分けた三つの一覧** (`core_adds` / `core_updates` / `core_removes`)。参照は同梱の一覧の語をそのまま写す文字列 (`core:3`)。⚠️ 欄の基準仕様は [autonomous_behavior_v3.md §13.6](autonomous_behavior_v3.md) — 2026-08-24 に旧 `ops` 一本 (`op` + 整数の `memory_id`) から差し替えた ([issue](../issues/sluice_structured_output_digit_loop.md))
- **空リスト＝「今回は抽出結果なし」が正規の応答**。記録するのは例外であるという姿勢をプロンプトで維持する（毎バッチ何か記録したくなる圧への対抗）

### 3.4 scene は「指差し」— ペルソナは引用し、複製はシステムがやる

ペルソナが場面を残したいときは、structured output で**残したい場面の原文引用（1行そのまま）**を返す。システム側が `current_messages`（`_run_metabolism` の手元に握られている）に対して**ファジー照合**で message_id を解決し、既存の参照コピー経路（`core_memory_add_scene`）に流す。

- ペルソナの見ているコンテキストにはメッセージ id が振られていないため、id の直接指定はそもそも不可能。引用による指差しが唯一の橋
- v2 §5 の scene 原則（ペルソナに書き写させると言い換えドリフトで手本が劣化する→参照によるコピー）と一貫: 本人は指差すだけ、複製は決定論
- 照合はある程度緩くする（正規化した部分一致を基本に、揺れを許容。2026-07-07 まはー指定）。**照合に失敗したらサイレントに破棄せず**、抽出結果の返り値に失敗を明示する

### 3.5 モデルは default 固定

直前にメインラインで default モデルが喋っている（それが実行条件、§3.7）ため、**必ずキャッシュがある**。lightweight は同一 prefix のキャッシュを持たず、キャッシュなしのフルコンテキスト読み込みになる——節約のつもりが最も高くつく選択肢（2026-07-07 まはー決定）。品質ではなくキャッシュ経済が根拠であることに注意。

### 3.6 セッションクローズ（実行点 b）— 閉じるときに圧縮する 🧊 **2026-08-24 撤去**

> **⚠️ 2026-08-24 撤去決定（まはー）**: 会話終了検知（セッションクローズ）で Sluice (記憶抽出) を走らせる経路を**撤去した**。Sluice の自動実行は Metabolism（予算超過 / トークン閾値 / pending の再開）の一本になり、手動実行（Memory 窓の Chronicle 生成）だけがそれと並ぶ。本節の記述はすべて歴史的経緯として残す。
>
> 撤去の理由:
>
> - 「押し出される記憶は必ず Sluice を通る」というチェックポイントは Metabolism 側（古い会話の圧縮 (eviction) の適用ゲートと処理済み位置マーカー）が持っており、クローズ時の抽出は best-effort で何も守っていなかった。撤去しても不変条件は崩れない。（このチェックポイント自体は 2026-09-08 に撤回された — 現行の制約は「通っていない範囲を明示し、後から通せる」。[sluice_coverage_gaps.md](sluice_coverage_gaps.md)）
> - 鮮度を理由に Sluice の実行回数を増やさない。10 万字程度の範囲から重要な項目を抜き出せないモデルは、そもそも SAIVerse で動けない。
> - 期限の相対表現（「明日」）が誤変換されるリスクは、「各メッセージの日付が LLM に見えない」ことの問題であって、クローズ時の抽出を残す理由にはならない。本当に重大なら、日付が変わったときのシステム通知などで別途補強する案件になる。
> - 鮮度が要る記録の保存先は本人の手帳スペル（`pocketbook_open` / `pocketbook_write`）である。書くのは本人、押し出されるときの一括の拾い上げはチェックポイント（Metabolism 側の Sluice）、という役割分担になる。
> - 撤去直前のコードでも、クローズ時の抽出は `AUTONOMY_ENABLED=False` のペルソナにしか発火していなかった。自律 ON のペルソナはすでに Metabolism 一本で生きていたので、この撤去は OFF のペルソナを ON と同じ扱いに揃えることでもある。
>
> 消えた実体: `sea/sluice.py` の `run_session_close` / `_run_session_close_locked` / `get_close_min_messages`、`sea/runtime.py` の `_spawn_session_close`、`sea/session_lifecycle.py` の `run_session_close_for` / `_schedule_session_watchdog`、env `SAIVERSE_SLUICE_CLOSE_MIN_MESSAGES`。副作用として、クローズ時に走っていた `ensure_recall_embeddings` の catch-up（想起用埋め込みの取りこぼし回収）も無くなった — 埋め込み生成は Metabolism 内の 2 箇所と手動整理でだけ走る。この副作用の実幅は狭い: 埋め込み対象（Chronicle / Memopedia ページ / Fragment）を**作る**のは Chronicle 生成の実行点そのもので、そこでは毎回 `ensure_recall_embeddings` が呼ばれる。失われたのは「その場で埋め込みに失敗した分を、次の Chronicle 生成を待たず会話終了時に再試行する機会」だけで、しかもクローズ経路は `AUTONOMY_ENABLED=False` のペルソナでしか発火していなかった（自律 ON のペルソナは撤去前からこの機会を持っていない）。

> **⚠️ 2026-07-29 一部撤去決定**: 本節の「Chronicle の前倒し生成」は [arasuji_levels.md](arasuji_levels.md) §13 で撤去が決定された。前提だった「起点失効で提示範囲が縮む (Case 3)」自体が廃止され、Chronicle 生成の自動発火は予算超過の一本になったため、前倒しする仕事が消滅した。この時点では、セッションクローズにおける **gold_panning 本体（状態事実の抽出）はこの決定の対象外で、引き続き有効**とされていた（その抽出自体が上の 2026-08-24 の設計決定で撤去された）。

§3.1 のサイレント eviction による抜け漏れを塞ぐ本命。圧縮する場所を「次に開くとき」（Case 3）から「閉じるとき」に移す:

- keepalive 連鎖の自然停止点（persona が Active でなくなる／失効間際でキャッシュの有効期限延長をやめる判定）＝キャッシュがまだ有効期限内にある最後の瞬間に、クローズ処理として gold_panning ＋ Chronicle の前倒し生成を走らせる
- 翌朝の Case 3 は未処理なしで即 return し、最小ロードだけして会話が始まる。「会話前 Metabolism」は構造としては残るが中身が空になる——経路を削除する改修ではなく**仕事を前倒しで奪う**形なので、クローズが飛んだ場合（クラッシュ・強制終了）は現行の Case 3 がそのままフォールバックとして生きる。その場合 gold_panning のみ諦める（Chronicle は Case 3 で生成されるため記憶自体は失われない。コア記憶化の機会を稀に逸するだけ）
- 副作用として、失効後の一言目が Chronicle 生成を待たされる現状の会話開始レイテンシも改善する
- 認知モデルとしても「寝る前にその日を振り返る」であり、「起き抜けに昨日を他人に整理される」現状より自然

ガード: 前回抽出以降の新規 main_line メッセージが下限（初期案 10 件）未満ならスキップする。短いセッションのたびに振り返らせない。

**非 explicit キャッシュ（Gemini 等）対応（2026-07-07 追記。2026-08-24 に撤去済み — 定期監視ワーカー (session watchdog) の予約は explicit だけに戻り、非 explicit では `schedule_cache_ttl_pulse` が何も予約しない）**: TTL 発火の予約は当初 `cache_type == "explicit"`（Anthropic）限定で、Gemini（`gemini_explicit`）ではクローズが構造的に発火しなかった。対応として TTL 発火を「定期監視ワーカー (session watchdog)」に一般化: 非 explicit でも予約し（間隔は anchor validity 20分 ×(1-threshold_ratio) ≒ 14分）、発火時に not Active ならクローズ（全型共通）、Active ＋ explicit なら keepalive（従来）、Active ＋ 非 explicit なら **LLM を呼ばずタイマーのみ再予約**（keepalive する実キャッシュがないため）。非 explicit の予約は `SAIVERSE_GOLD_PANNING_ENABLED` でゲート（定期監視ワーカーの唯一の目的がクローズ時の抽出のため）。`keep_cache_alive` 設定は keepalive 専用のままで定期監視ワーカーには適用しない。

### 3.7 defer-to-hot — 実行条件と繰り延べ

gold_panning が安い条件は「直前の成功コールと同じ（main_line, default）prefix に一手足すだけ」が成立していること。これは Pulse の種類ではなく**直前のコールが何だったか**で決まる（キャッシュ切れ後の最初の Pulse でも、その応答コール自体が prefix のキャッシュを有効にするので末尾はキャッシュ有効期限内にある）。

- Metabolism 条件が成立しても、直前の成功コールが（main_line, default）でなければ実行せず **pending** を立てる（例: メタ判断系 Pulse の末尾 (tail) でトークン閾値フラグを拾ったケース）
- **Gemini（`gemini_explicit`）の注記（2026-07-07）**: Gemini では anchor が cache hit/miss と無関係に毎コール touch され（TTL 1200秒）、キャッシュ有効判定はほぼ常に True になる。これは記録テーブル (DB) 上は実キャッシュ状態（AUTO モードは毎コール即削除）を反映していないが、Gemini にはキャッシュ失効時と有効時のコスト非対称がそもそも存在しない（キャッシュ作成無料・毎コール張り直しで常にキャッシュ価格）ため、「常にキャッシュ有効扱い＝繰り延べない」は経済的に正しい挙動であり修正不要と判断した
- 次に条件を満たす Pulse の末尾で pending を消化する
- **圧力弁**: pending のままウィンドウが膨らみ続けると毎 Pulse の入力コストが痛いため、ハードキャップ（high watermark の 1.5 倍）超過で「キャッシュ失効状態でも実行」へフォールバックする。その一回のキャッシュなし実行コストは、繰り延べ続けて毎ターン肥大ウィンドウを読むコストより安い。圧力弁経由の実行は明示ログを残す。**単位は文字数**（2026-07-25、[chronicle_eviction.md](chronicle_eviction.md) §4 で watermark がメッセージ数から文字数の3つの閾値へ移行した）。上限閾値 (high) が未設定（= token 閾値のみで発火する設定）のときは目標閾値 (target) を基準に判定する

### 3.8 記録 — 抽出時の発話記録は「出来事の通知」として本人の記憶に残す

判断ターンはペルソナの記憶に残す（2026-07-07 まはー決定）。形式は **event_message 型のシステム通知**（role=user、content を `<system>` タグでラップした「何が起きたか」のナレーション＋本人の弁の引用、tags=["internal","event_message","gold_panning"]）で、line_role=main_line / scope は抽出ありなら committed・なしなら discardable。ゾーン A の各項目に「いつ・なぜ記録したか」の来歴が残り、後の整理・矛盾解消で効く。

> **現状 (2026-10-28)**: 形は role=system・タグ無し本文 + 識別用の metadata `__system_notice__` = `sluice_capture` に改めた (tags `["internal","event_message","sluice"]` と line_role / scope の規則はそのまま。`sea/sluice.py`)。システム通知を role=system へ一本化した改修による ([system_notice_delivery.md](system_notice_delivery.md))。保存済みの user＋`<system>` ラップ形式の記録は、起動時の移行で同じ形へ書き換わる。下の「user＋`<system>`」の記述は当時の形の記録で、「機構の記録を assistant 名義にしない」理由は変わらない。

**なぜ assistant 名義にしないか（2026-07-07 まはー指摘で v1 初版から変更）**: 記録を role=assistant で書くと、メインラインの anchor 復元では paired_action_text（プロンプトのスナップショット）が展開されないため、**プロンプトの見えない裸の assistant 発話**としてペルソナのコンテキストに立つ。コンテキスト内の assistant メッセージは最強の口調形成力を持つ（scene 種別の設計根拠と同じ機構）ので、ペルソナが「自分は普段からこういう構造化された文を自発的に喋る」と自己像を学習してしまう。機構が代筆する記録は本人の発話ではなく「世界で起きたことの報告」であり、event_message の確立形式に乗せるのが正しい。

副次効果: event_message タグにより General Chronicle 生成・scene 切り出し・キーワード検索から自動除外される。これは意図した挙動（初版では記録が Chronicle に「本人の会話」として混入するバグがあった）。メタ判断の確定独白（`meta_judgment_finalize.py`）も同じ理由で同時に user＋`<system>` タグでのラップ形式へ変更した（line_role / scope / promote の判定キーは無変更。judge プロンプトへの過去判断の再掲は `meta_judgment_log.judgment_thought`（ラップ前の生独白）を読む別経路のため影響なし）。

注入プロンプト自体は transient（末尾通知と同じ面）。キャッシュ整合の注意: gold_panning の直後は必ずコンテキスト再構築が起きる（(a) は直後に eviction、(b) は直後にセッション終端）ため、プロンプト非永続による prefix 不整合は実害にならない。

### 3.9 スコープ

- 自律 Pulse の Metabolism でも同様に走る（v2 §6.3 が自律中の Chronicle 生成を直したのと同じ理由。自律稼働中に知った状態変化も守る）
- **失敗隔離**: gold_panning の失敗（LLM エラー・照合失敗・tool 失敗）は Metabolism 本体（アンカー更新）もセッション終了も妨げない。Chronicle 生成と同じ try/except 囲い
- **Sluice (記憶抽出) は窓をそのまま読む (材料を絞らない)**: かつてこの行には「スペル結果は Chronicle 生成対象外なので、古い会話の圧縮 (eviction) 前に Sluice が見ていることが許容の根拠」と書かれていたが、その前提ごと 2026-08-29 のまはーの設計決定で変わった — スペル結果・通知も Chronicle 生成の材料と要約済み範囲に入る ([arasuji_levels.md](arasuji_levels.md) §7-1)。Sluice が窓を絞らず読むこと自体は、Chronicle 生成と独立の価値 (恒常知識の抽出漏れ防止) として変わらず維持する

---

## 4. v1 のスコープと将来接続

**v1**: 状態事実の抽出（note の add）＋既存項目の update / remove（矛盾解消・陳腐化整理）＋ scene の指差し。

状態事実の note には日付を含める運用をプロンプトで促す（例:「2026年6月頃〜 ユーザーは海外赴任中（9月帰国予定）」）。状態は期限切れするため、帰国の話が出たときに現況同梱（§3.3）の矛盾検出が「c:N と矛盾」として拾い、update を提案できる。

**この一手にぶら下がる将来用途**（v1 では実装しない。拡張時も「一手」であることは維持し、ターン数を増やさない）:

- **ゾーン A 容量整理の実行機会** — v2 §5 は「目安超過時の整理はペルソナの判断に委ねる」としたが、判断の*機会*はどこにも設計されていなかった。ここがその機会になる（update/remove が ops にある時点で実質半分実現している）
- **open_notes の手入れ** — 済んだメモの掃除。同じ拍に乗る
- **Memopedia キュレーション** — 知識農園（v2 §9）の操作語彙（harvest/merge/archive…）には農夫がいなかった。この一手が農夫の作業時間に育つ。索引の head 掲示廃止で「訪れて手入れする場所」になったナレッジベースに、定期的に訪れる本人の足が生える

---

## 5. 不変条件

1. **gold_panning はキャッシュが有効期限内にある瞬間にのみ走る**（defer-to-hot）。圧力弁経由のキャッシュ失効状態での実行は明示ログを伴う例外
2. **gold_panning の失敗が Metabolism 本体・セッション終了を止めない**
3. **会話前（Case 3）経路で gold_panning を実行しない** — 会話開始レイテンシに新規 LLM コールを乗せない
4. **scene は参照によるコピーのみ**（ペルソナに書き写させない）。照合失敗はサイレントに破棄せず結果に明示する
5. **「抽出なし」が正規の応答であり続ける** — 抽出を促す圧をプロンプトに入れない
6. **編集主体はペルソナ**（v2 §5 継承）。システムは機会と材料を供給するだけで、コア記憶への自動書き込みをしない
7. **モデルは（persona, default）固定** — lightweight への切替・出し分けをしない。**注記 (2026-08-24)**: 組成とコールは呼び出し元の Metabolism が窓を取得したセッションの model に揃える（窓・圧縮・anchor 行は (persona, model) ごと — 別 model で組むと古い会話の圧縮 (eviction) 計画の窓と Sluice 入力が別物になる）。本項「tier 分岐を書かない」の意味は「判断の質を軽量 tier へ落とす分岐を書かない」であって、セッションの model への統一を妨げない
8. **SAIMemory に残す記録テキストで内容を省略しない**（2026-07-07 まはー指摘で追加）— システム側の切り詰めは記録の捏造になる。プレビュー・省略は UI 表示層でのみ行う
9. **機構が代筆する記録を assistant 名義で永続化しない**（2026-07-07 まはー指摘で追加）— プロンプトの見えない assistant メッセージは「自分は普段こう喋る」という自己像の誤学習源になる。ペルソナ名義（role=assistant）で残ってよいのは、本人がラインの流れの中で実際に発話したものだけ。機構側の記録はシステム通知の形式（2026-10-28 から role=system・タグ無し本文 + `__system_notice__` — [system_notice_delivery.md](system_notice_delivery.md)。それより前は event_message 形式の user＋`<system>`）で書く

---

## 6. 実装フェーズ

- **Phase 0（準備リファクタ、2026-07-07 実装済み）**: SessionLifecycle 抽出（`docs/issues/session_lifecycle_extraction_design.md` Step 1。`sea/session_lifecycle.py` 新設＋SEARuntime 委譲シム、挙動不変）。`docs/concepts/metabolism.md` への実行点2つの明記
- **Phase 1（本丸、2026-07-07 実装済み・実機検証待ち）**: 実行点 (a) — 応答後 Metabolism 内の一手（`sea/gold_panning.py`）。note の add / update / remove ＋ defer-to-hot ＋ pending 圧力弁。設定は `SAIVERSE_GOLD_PANNING_*` env（`docs/reference/environment-vars.md`）
- **Phase 2（2026-07-07 実装済み・実機検証待ち）**: scene の指差し（NFKC 正規化部分一致 → SequenceMatcher 比率 0.8 の2段照合 → `create_scene_core_memory` 接続）
- **Phase 3（2026-07-07 実装済み・実機検証待ち）**: 実行点 (b) — セッションクローズ。組み込み箇所は `run_cache_keepalive` の not-Active 分岐（§7-6 の決定参照）。クローズ処理は EventScheduler の dispatch スレッドを占有しないよう別スレッド委譲（`SEARuntime._spawn_session_close`）。本体は `sea/gold_panning.py run_session_close`（マーカーガード＋ in-flight ガード＋ Chronicle 前倒し force 生成）。**2026-07-29: このうち Chronicle 前倒し force 生成は撤去決定。2026-08-24: 残っていた抽出（pan）も含めて Phase 3 は丸ごと撤去された（§3.6 冒頭の注記参照）**

Phase 1 単体でも「会話が続いている限りの状態変化」は守れる。Phase 3 は「会話が途切れる直前に話された状態変化」まで抽出対象を届かせる狙いだったが、2026-08-24 に撤去され、その仕組みは Metabolism（実行点 a）のチェックポイント一本に戻った。

---

## 7. 未決事項（実装時に決めて実測で調整）

1. 注入プロンプトの文言（「記録するのは例外」の姿勢の出し方、ゾーン A 現況＋容量目安の同梱形式）
2. pending 圧力弁のキャップ値（初期案 high watermark の 1.5 倍）
3. クローズ時スキップの下限メッセージ数（初期案 10 件）
4. scene ファジー照合の実装（正規化部分一致を基本に、失敗時のフォールバックをどこまで持つか）と許容度
5. 判断ターンの line/scope/タグの詳細設計（メタ判断の確定独白と完全同型にするか、専用タグを切るか。タグを切る場合は `event_message` 系タグ設計のレビューを経る）
6. ~~クローズフックの正確な組み込み箇所~~ → **決定（2026-07-07 実装時）**: `run_cache_keepalive` の「persona not Active」分岐に組み込む。理由: (1) Idle ペルソナのユーザー会話でも LLM コールごとに `ttl:{persona_id}` 発火が予約されるため、**会話の休止そのもの**が TTL×(1-threshold_ratio) 後にこの分岐へ届く（stop_autonomy 側に組み込むと取りこぼす）。(2) anchor がまだキャッシュ有効期限内である可能性が高い唯一の自然停止分岐。**連鎖の自然終了**: クローズ内の抽出が touch → 次の TTL 発火を1回だけ再予約するが、次回は「前回抽出以降の新規メッセージ」マーカーガード（`persona._gold_panning_last_pan_id`）で抽出スキップ→ touch なし→連鎖終了。マーカーは memory.db の既存 KV（`embed_metadata`、キー `gold_panning_last_pan_id`）に永続化する（2026-07-07 まはー指摘で in-memory から変更。再起動のたびに余分な抽出コールが走るのを防ぐ。メッセージ id と同じ DB に置くので memory.db のリストアでもずれない）。余分な発火はちょうど1回。Chronicle 前倒しは抽出と独立に実行する（キャッシュが期限切れでも Chronicle だけは済ませ、Case 3 に残る仕事を最小化する）
