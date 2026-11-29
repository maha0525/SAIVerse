# Claude 公式エクスポートの取り込み (claude_import)

**ステータス: 検証待ち** (2026-10-30 実装。まはーの実機検証待ち)

## なぜ作ったか

まはーは Claude (claude.ai) 上のペルソナ的な関係・会話・記憶を SAIVerse のペルソナへ
引き継ぎたい。ChatGPT 公式エクスポートの取り込みは既にある
(`tools/utilities/chatgpt_importer.py`) が、Claude のエクスポートは形が大きく違う:

1. 設定 → プライバシー → データをエクスポート、で期間を選んで実行
2. メールのリンクでダウンロードできるのは **manifest (JSON) のみ**
3. manifest の `data_files[].export_url` から **カテゴリ別の複数 ZIP** を個別に
   ダウンロードする (リンクは 24 時間で失効、一度使うと無効になることがある)

この「複数 ZIP に分かれ、manifest を経由する」手順がユーザーには分かりにくいので、
UI にカテゴリ別のドロップ枠と手順ガイドを置き、どの枠に何を入れるかを迷わせない
ことが機能要件と同格の目的である。

## 全体像 (端から端まで)

- **成果とあてにできること**: ユーザーは Claude で過ごした会話・プロジェクト・記憶を
  選択して SAIVerse のペルソナに移せる。取り込んだその日から自動想起が機能する
  (ChatGPT 取り込みと同じ契約: 取り込み + 後追い埋め込み)。
- **旅程**: Claude エクスポート ZIP → `claude_importer.py` (カテゴリ判定 + 解析) →
  preview API (選択一覧) → import API (背景タスク) → `SAIMemoryAdapter.append_persona_message`
  (スレッド suffix = 元の uuid、`embedding_chunks=EMBEDDING_DEFERRED`) →
  取り込み完了後に `import_chatlog._launch_import_embedding` が埋め込みを後追い生成。
  memories カテゴリだけは SAIMemory ではなく、全体記憶を**コア記憶**へ、それ以外を **Memopedia** へ転記する。
- **不変条件と所有権**:
  - 「取り込みは LLM を呼ばない・課金しない」(memory-migration.md の契約) を守る。
    埋め込みはローカルの EmbeddingGemma のみ。
  - 埋め込みの後追い生成・状態表示の所有者は `import_chatlog.py` (既存基盤)。本機能は
    それを**共用**し、複製しない。
  - スレッド suffix は元の Claude uuid。同じ会話を二度取り込めば二重になる (ChatGPT
    経路と同じ既知の性質で、ここでは変えない)。
  - Memopedia 転記は「Claude引っ越し」幹 (root_terms 配下) の下にだけ書き、既存ページは
    触らない。同名ページがあればスキップ (再転記で二重にならない)。
- **変更の置き場**: パーサーは `tools/utilities/claude_importer.py`
  (chatgpt_importer の `ConversationRecord`/`ConversationMessage` を共用し、
  下流 (API・取り込みタスク) が取り込み元を区別しなくて済む形に正規化する)。
  API は `api/routes/people/import_claude.py`。UI は `ClaudeImportPanel.tsx`
  (取り込み元の選択で「Claude 公式エクスポート」を選ぶと開く、取り込みの
  専用ウィンドウ ImportFlowModal の② —
  [import_flow_redesign.md](import_flow_redesign.md))。

## カテゴリ別の扱い (まはーの設計決定 2026-10-30)

| ZIP | 扱い |
|---|---|
| `conversations-*.zip` | 会話を選んでスレッドとして取り込み (ChatGPT 公式と同等の UX)。text ブロックのみ採用し、thinking / tool_use / tool_result / injected_prompt_block は捨てる。添付は `【添付: ファイル名】` の印だけ残す (中身は取り込まない — 肥大防止) |
| `claude_code_cloud-*.zip` | `channel_session_transcripts.json` をセッション単位で、`channels/messages.json` をチャンネル単位でスレッドに再構成。text を持つ発言のみ。ツール実行だけのセッションはスレッドにしない |
| `projects-*.zip` | プロジェクト指示 (prompt_template) を**スレッド冒頭の system メッセージ**に、資料 (docs) を続く system メッセージにしたスレッド。希望すれば選択プロジェクトの指示を**ペルソナのシステムプロンプト末尾に追記**できる (チェックボックス、既定 OFF) |
| `memories-*.zip` | 項目単位で選んで転記。**conversations_memory (全体記憶) はコア記憶**へ: Claude が常に参照していた記憶なので、`**見出し**` ごとに 1 件、`*小見出し*` があれば「見出し - 小見出し」で 1 件 (例「Brief history - Recent months: …」)。確認済み (confirmed=1) で追加し、同じ本文があればスキップ、追加した事実は知覚バッファでペルソナへ通知する (§5.1 のユーザー訂正と同じ扱い — 本人の記憶を通知なしで書き足さない)。容量目安を超えても切り詰めず、結果画面で知らせるだけ (コア記憶の原則)。**project_memories / memory_files は Memopedia**「Claude引っ越し」幹の下へ: 記憶ファイルの frontmatter は name → ページ名 (aliases は「name (別名, …)」で後置)、description → 概要、sources は捨て、その後ろを本文にする |
| `frames-*.zip` | **取り込み対象外** (生成された HTML 等の成果物)。UI では無効の行として明示 |
| manifest / `light_metadata-*.zip` | 取り込み対象外。アップロードされたら何であるか・どうすべきかを案内する |

補記:

- **「Claudeへの指示」(ユーザー設定のカスタム指示) はエクスポートに含まれない**
  (実データで確認: users.json は氏名・メール・電話のみ)。そのため「指示をシステム
  プロンプトへ追記」はプロジェクト指示 (prompt_template) に対してのみ提供する。
  ユーザー設定の指示を移したい場合は手で貼るしかない旨を user-guide に書いた。
- どの枠にドロップされてもカテゴリは中身から自動判定する (`detect_category`)。枠と
  中身が食い違えば 400 + `detected_category` で正しい枠を案内する。ファイル名は
  判定に使わない (リネームされても壊れない)。
- **古い形の 1 つの ZIP** (2026-07 頃まで。最上位に conversations.json・
  memories.json・projects.json・users.json が並ぶ — memories.json の最上位は
  `[{conversations_memory, project_memories, account_uuid}]` の配列。形は SAIVerse
  Lite が 2026-07-15 に実物で記録したもの、projects.json の形は記録が無く、今の
  1 件 1 ファイルと同じ要素の配列として読む) も受ける (2026-11-17)。ZIP に入って
  いる種類を全部数え、ドロップされた枠の種類が入っていればそれを読む。読まなかった
  ほかの取り込める種類はプレビューの `also_contains` で返し、画面が「このファイル
  には○○も入っています。同じファイルをその枠にも入れると取り込めます」と知らせる。
  それまでは、名前の並びで最初に当たった一つに決め打ちしていたので、記憶と
  プロジェクトはどの枠からも読めず (記憶の枠にドロップすると「会話の枠へ」と断られた)、
  最上位の users.json が先頭に来ると ZIP ごと「アカウント情報のみ」として断って
  いた。展開した memories.json / projects.json を単体で投げ込んだ場合も、最上位の
  配列を見て判定する。

## 検証の旅程

- 合成データ: `tests/test_claude_importer.py` (カテゴリ判定・各カテゴリの解析・
  frames/manifest の案内・Memopedia 転記を再実行しても二重にならないこと (冪等性))。
- 実データ: まはーの実エクスポート (2026-10-30 版、全 6 ZIP) で解析を通し、
  conversations 99 件 / claude_code 2 スレッド / projects 2 件 (指示 1 件) /
  memories 17 項目が出ることを確認。隔離 `SAIVERSE_HOME` で conversations 1 件
  (52 メッセージ) の取り込みを疎通済み。
- **未決 (2026-11-17)**: 発言の本文を content の text ブロックから取るか、
  発言の `text` 欄から取るか。本体は text ブロック優先 (無いときだけ `text` 欄)。
  SAIVerse Lite の旧記録 (2026-07-15、実物の 94 会話で確認と記載) は「ツールを
  使ったターンでは `text` 欄のほうが広い」としていたが、何が広いのか (見えている
  本文か、非対応の部品の置き換え文か) は残っていない。本体の合成の見本は逆に
  「ツールのターンは `text` 欄が空」で、どちらの見本も実物から写した記録が無い。
  決め方: 実物の conversations で、発言ごとに `text` 欄と text ブロックの結合を
  比べ、`text` 欄にだけある部分を見る。それが見えている本文なら規則を変え、
  置き換え文なら今の規則のままにする。
- **未検証の境界**: 実 UI からの一連の操作 (ドロップ → 選択 → 取り込み → スレッド
  選択)、および埋め込みの後追い生成はまはーの実機で確認する (この sandbox は
  埋め込みモデルを取得できない)。

## 経緯

- 2026-10-30: まはーの依頼で新設。設計と初版実装 (ブランチ feature/claude-export-import)。
- 2026-10-30: まはーの実機確認 (develop マージ後) を受けて 4 点を追加対応 (ブランチ feature/claude-import-refinements)。(1) 取り込み枠のアイコンがエクスポート向き (上矢印) だった → 取り込み向き (下矢印) に。(2) 取り込み後の「どのスレッドから続けるか」が API の返す順 (順序の約束なし) のままでばらばらだった → ChatGPT 取り込みと共通で最終発言の新しい順に並べる。(3) 記憶ファイルの frontmatter (name / description / sources / aliases) が本文にそのまま入っていた → ページ名・概要に振り分け。(4) 全体記憶を Memopedia の 1 ページではなく見出しごとのコア記憶に。
- 2026-10-31: Codex レビュー (PR #443) を修正。コア記憶追加の知覚通知に取り込み共通の reduce_key を付けていたため、ペルソナが消費する前に 2 回取り込むと先の回の通知が集約されて届かなかった → 各通知はその回の追加だけで自己完結しているので reduce_key を付けない (集約しない)。実際の知覚バッファで 2 件が残る回帰テストを追加。
- 2026-10-30: Codex レビュー (PR #442) の 2 件を修正。(1) 取り込み失敗で選択画面に戻ったときエラーが見えず、原因不明のまま再実行して重複取り込みを招きうる → 結果表示を全フェーズ共通にした。(2) 展開済みの claude_code_cloud 単体 JSON が一時ファイル名のせいで 0 件になる → 単体 JSON は要素のキーで transcript / チャンネル発言 / チャンネル一覧を判別する。全カテゴリの単体 JSON を一時名で読む回帰テストを追加。
- 2026-11-10 (v0.3.30 のリリース準備で進行中案件一覧 (in_flight.md) を現況化): 追加対応の PR #443 が develop に入り、本体の PR #442 と一緒に v0.3.30 の範囲に入った。進行中案件一覧の旧文面 — 次アクション「本体は develop に入り、実機確認で出た 4 点の追加対応はブランチ feature/claude-import-refinements の PR にある。次 = まはーが PR を確認し、実機で全体記憶がコア記憶に見出しごとに入ること、記憶ファイルのページ名・概要、スレッドの並び順を見る。」/ 誰待ち「まはー (PR 確認と実機確認)」。
