# 進行中案件一覧 (in-flight)

> **これは何**: いま動いている案件だけの索引。**状態の真実は各 intent(ステータス行)/issue(未解決↔archive フォルダ)が持ち**、この一覧はそこから「進行中(アクティブ)なもの」だけを抽出して **次アクション** と **誰待ち** を可視化する薄いビュー。完了・未着手(構想止まり)は載せない — それらは各 doc / issue フォルダで管理する。
>
> **次アクション欄の書式 (2026-08-04 確立)**: 書けるのは「**現在地 1 文 + 次の一手 1〜2 文**」だけ(上限 300 字 — 検証スクリプトが機械検査する)。過去形の記録 — 日付・コミットハッシュ・設計決定の経緯・レビューの明細・教訓 — はここに書かない。それらの行き場は各案件 doc の「経緯」節(教訓だけは memory)。この規定の前は次アクション欄が唯一の置き場だったため経緯が積もり続け、一覧が 123KB まで肥大した。
>
> **番人**: 更新は Claude(メティス)が担う。まはーは一覧の更新を意識しなくてよい。動きがあったセッションで、Claude が終わる前に一覧と doc のステータスを現況に合わせる(下の「更新トリガー」)。
>
> **前段階の保存先**: まだ動いていない生アイディアは [アイディア帳 (ideas.md)](ideas.md) に溜める。そこで育ったものが intent 起草 or 実装着手で **この一覧に卒業** してくる。

## 状態の語彙

進行中(＝一覧に載る)は 4 段階:

| | 状態 | 意味 |
|---|---|---|
| 🔵 | **設計中** | intent 起草・詰め・レビュー待ち(まだコードを書いていない) |
| 🟡 | **実装待ち** | 設計確定。コード未着手だが「次にやる」候補 |
| 🟠 | **実装中** | コードを書いている |
| 🟣 | **検証待ち** | 実装済み。実機/まはー検証待ち |

一覧外(各 doc / issue フォルダで管理):
**未着手**(構想止まり・当分動かない) / ✅ **完了**(実装+検証済) / 💤 **凍結**(意図的に止めた)

## 状態の置き場 (source of truth)

- **issue**: フォルダ位置。`docs/issues/` = 未解決 / `docs/issues/archive/` = 完了
- **intent**: 各 doc 冒頭のステータス行(語彙は上表 + 完了/凍結)
- **この一覧**: 上記から「進行中」だけを抽出した索引。**状態は持たない**(doc が真実、一覧はビュー)
- **経緯(進捗の履歴)**: 各案件 doc の「経緯」節。**一覧には置き場がない**ので書かない — 書きたくなったら doc へ

## 更新トリガー (Claude が回す)

| トリガー | やること |
|---|---|
| **進行中入り** | 一覧に行追加 + doc 側を進行中に(issue=未解決に置く / intent=ステータス行を設計中〜検証待ちに) |
| **進行中の変化** | 一覧の該当行(状態 / 次アクション / 誰待ち)を**差し替える**。押し出される旧文面は削除でなく**同一コミットで doc(intent / issue)の「経緯」節へ移送**(教訓だけは memory へ) |
| **完了** | 一覧から削除 + issue は `archive/` へ移動 / intent はステータス行を「完了」に / 必要ならメモリも |
| **却下・凍結** | 一覧から外す + doc に理由を記録 |

「誰待ち」= **まはー**(判断/レビュー/検証/GO) / **私**(Claude が次の一手) / **外部**(CI・他リポPR・実機部材など)。

**検証処理**: この一覧を触ったセッションの終わりに `python scripts/check_in_flight.py` を回す。次アクション欄の字数超過と過去形マーカー(日付・コミットハッシュ)の混入を検査し、違反行を列挙して失敗する。散文の規則だけでは守れなかった実績があるための機械検査。例外は一覧整理(2026-08-04)時点で進行中セッションの担当分だった未移送3行のみ — 当時の行のまま(行全体の比較用ハッシュ一致)に限り警告扱いで、どの列でも書き換えた瞬間に本検査へ昇格する。終了コードの契約: exit 0 = 違反なし(経過措置の警告のみは通す) / exit 1 = 免除外の違反または表構造の不正。一覧の表は**外側パイプ付きの正規形 1 つだけ**が仕様 — GFM が許す変形(外側パイプ省略・先頭空白の表)は検証スクリプトが構造違反としてエラーにする。

---

## 台帳

| 状態 | 案件 | 次アクション | 誰待ち | doc / issue | 更新 |
|---|---|---|---|---|---|
| 🟣 検証待ち | 画面のサーバーが脆弱な Node.js で動いていたら、画面上部のお知らせのバナーで知らせる | develop 向けの PR に載っている。次 = まはーが PR を確認してマージし、本番の画面にバナー (24.22.1 なら修正が入っていない警告) が出ることと、Node.js を更新して起動し直すと消えることを確かめる。 | まはー (PR の確認と実機確認) | [intent](../intent/node_runtime_check.md) | 2026-12-18 |
| 🟣 検証待ち | macOS で SearXNG の editable install 用 `.pth` に `UF_HIDDEN` が付いて `No module named 'searx'` になる | SearXNG を `.pth` 不要の通常インストール (`installer_revision = 3`) へ切り替える修正は v0.3.40 で発行済み。次 = macOS 実機で `No module named 'searx'` が再発しないことと、報告者の `markdown_it` 停止要因を切り分ける。 | まはー (案内) → Mac 利用者 | [issue](../issues/macos_searxng_editable_pth_uf_hidden.md) / [intent](../intent/searxng_installation.md) | 2026-12-16 |
| 🟣 検証待ち | OpenAI Responses API 明示的プロンプトキャッシュ対応（`prompt_cache_options` / `prompt_cache_breakpoint`） | GPT-6 系 8 モデル向けの `openai_explicit` 実装は v0.3.40 で発行済み。次 = 実機で 2 ターン目以降のキャッシュヒット率を確認する。 | まはー (実機検証) | [intent](../intent/openai_responses_explicit_cache.md) | 2026-12-16 |
| 🟣 検証待ち | GPT-6.3 Astra ネイティブ動画理解（`video_read` `server` モード・Responses API 正規移行 第 3 弾） | OpenAI Files API アップロード・永続キャッシュ・重複セレクタ排除を含む実装は v0.3.40 で発行済み。次 = 実機で動画添付会話と Sluice 共存を確認する。 | まはー (実機検証) | [intent](../intent/openai_responses_video.md) | 2026-12-16 |
| 🟣 検証待ち | OpenAI Responses API 正規プロバイダ導入と GPT-6.3 Astra 対応（Responses API 正規移行 第 2 弾） | 公式 API キー向け `openai_responses` プロバイダ・GPT-6.3 Astra (API / Codex)・`verbosity` / `reasoning_effort` UI は v0.3.40 で発行済み。次 = 実機でモデル選択・Phase 応答・音声入力を確認する。 | まはー (実機確認) | [intent](../intent/openai_responses_provider.md) | 2026-12-16 |
| 🟣 検証待ち | Phase 分け応答の 3 段階 UI・Pulse 視覚グルーピング・TTS 打ち切り切り替え（Responses API 正規移行 第 1 弾） | 本体および `saiverse-voice-tts` の実装は v0.3.40 で発行済み。次 = 実機で 3 段階折りたたみ・同 Pulse 視覚連結・ルームビュー字幕と TTS の打ち切り切り替えを確認する。 | まはー (実機確認) | [intent](../intent/phase_response_ui_and_tts.md) | 2026-12-16 |
| 🟣 検証待ち | Meta Muse のネイティブ音声・動画入力対応と音声 MP3 正規化統一 | 実 Meta API 疎通確認済みの実装は v0.3.40 で発行済み。次 = 実機チャットで添付再生と体感品質を見る。 | まはー (実機確認) | [intent](../intent/meta_muse_audio_video.md) | 2026-12-16 |
| 🟣 検証待ち | あらすじ (Chronicle) の再生成が、ペルソナごとの記憶整理用モデルの設定を読まない | 再生成の API の修正 (モデルの決め方・待っている間にバックエンドを止めない・記憶の DB が無いときの応答) は v0.3.38 に入っている。次 = まはーが実機であらすじの再生成ボタンを押し、待っている間もほかの画面が動くことを見る。 | まはー (実機確認) | [構造監査レポート §6・経緯](architecture_health.md) | 2026-11-29 |
| 🟣 検証待ち | 自動想起のキーワードの抽出を軽くする (返事の前の待ちを数秒減らす) | 修正は v0.3.34 で発行済みで、まはーの本番環境で、語が 12 個の回のキーワードの抽出が 0.17 秒であることを確かめてある。次 = 語が 60 個以上の回が本番環境のログに出たときに、メティスが所要時間の行でキーワードの抽出の時間を確かめる。 | 私 (ログ確認) | [issue](../issues/auto_recall_keyword_count_scans_all_messages_per_word.md) / [intent](../intent/auto_recall_jev_rerank.md) | 2026-11-22 |
| 🟣 検証待ち | 「通信が途中で切れました」と 500 がまとまって出る件 (バックエンドの受付が断続的に止まる) | 500 を止める設定と、止まったときの実行位置を残す記録は develop にある。利用者の環境で止まるのは記憶検索の処理の区間で、その処理が一時的に使うメモリが PC の空きを上回るという見積もりがある (仮説で、利用者の環境では未確認)。記憶検索の処理を軽くする変更は v0.3.34 で発行済み。次 = 報告のあった利用者に v0.3.34 へ更新してもらい、止まらなくなるかを確かめる。 | まはー (利用者への案内) / 利用者 (更新後の確認) | [intent](../intent/backend_stall_handling.md) / [issue](../issues/chat_stream_cut_and_relay_500_on_backend_stall.md) | 2026-11-22 |
| 🟣 検証待ち | ペルソナ削除の残骸掃除と連番 ID の再利用防止 | develop にマージ済み。次 = まはーが実機で削除→作り直しを一度通す。 | まはー (実機確認) | [issue](../issues/persona_delete_leaves_orphans_and_reuses_ids.md) | 2026-11-08 |
| 🟣 検証待ち | GPT Image 2.6 対応 (flare / sunburst) | develop に入り、v0.3.30 に載る。次 = まはーが実機で gpt_image_2_6_flare / sunburst の生成と xhigh / max の効きを確認する。 | まはー (実機確認) | [intent](../intent/image_generation_models.md) | 2026-11-10 |
| 🟣 検証待ち | Gemini の準備・本文送信・応答待ちの DEBUG 計測 | develop に入り、v0.3.30 に載る。次 = 更新・再起動後の通常利用で、メティスが backend.log から送信完了と応答待ちを分けて確認する。 | 私 (ログ確認) | [PR #445](https://github.com/maha0525/SAIVerse/pull/445) / [intent](../intent/gemini_request_timing.md) | 2026-11-10 |
| 🟣 検証待ち | Claude 公式エクスポートの取り込み (引っ越しタブの Claude サブタブ) | 本体と実機確認で出た追加対応 4 点は develop に入り、v0.3.30 に載る。次 = まはーが実機で、全体記憶がコア記憶に見出しごとに入ること、記憶ファイルのページ名・概要、スレッドの並び順を見る。 | まはー (実機確認) | [intent](../intent/claude_import.md) | 2026-11-10 |
| 🟣 検証待ち | 返事を待つ間の表示 (送った直後の名前・開発用の段階名の撤去・添付画像の即時表示) | v0.3.28 で発行済み。次 = まはーが実機で、送信から返事までの文言の移り変わりと、添付画像が送った瞬間に出ることを見る。 | まはー (実機確認) | [intent](../intent/chat_progress_display.md) | 2026-11-10 |
| 🟣 検証待ち | Meta の Muse (Spark 1.3 / Spark 1.3 Contributor / Wonder) を公式プロバイダとして同梱 | 3 モデルとも実サービスで会話・画像・構造化出力・ツール呼び出しが通り、Contributor 版は v0.3.27 で発行済み。次 = まはーが、会話の途中の system メッセージを user に変換する設定をやめるかを決める。 | まはー (変換の判断) | [intent](../intent/meta_muse_provider.md) | 2026-11-10 |
| 🟣 検証待ち | 停止ボタン — ツールが固まっても停止で抜け、走っている間は必ず出す (an nin さん報告) | v0.3.30 で発行済み。次 = an nin さんに更新を案内し、X 連携のツールが止まったときに停止ボタンで抜けられるかを聞く。 | まはー (報告者への連絡) → 報告者 | [intent](../intent/stop_button.md) | 2026-11-10 |
| 🟣 検証待ち | iPhone の PWA でチャット入力欄の文字入力がもたつく (an nin さん報告) | 修正は v0.3.27 で発行済み。重さのトリガーはスペル結果 (Web 調査の本文) で膨らんだ発言の表示だと読んでいる。次 = 報告者に、iPhone で入力が軽くなったかを聞いて issue を閉じる。 | まはー (報告者への連絡) → 報告者 | [issue](../issues/chat_input_keystroke_rerenders_whole_page.md) | 2026-11-13 |
| 🟣 検証待ち | macOS で setup/更新の別プロセスに証明書の救済が効かず、Homebrew のコマンドがビルドから見えない | 修正は v0.3.27 で発行済み。次 = Mac の利用者が更新したとき、証明書の手当て無しで SearXNG の再インストールと voice-tts の環境の再構築が通ることを確かめる。 | Mac 利用者 | [issue](../issues/mac_setup_processes_lack_tls_trust_and_homebrew_path.md) | 2026-11-10 |
| 🟣 検証待ち | 画像の枚数上限の既定を廃止し、バイト数に基づく画像サイズ上限のフォールバックで要求サイズ上限を避ける | v0.3.27 で発行済み。次 = 画像の多い Gemini の会話で、全部の画像が画像のまま送られ、新しい画像の回もキャッシュが当たることをログで見る。 | まはー (実機確認) | [issue](../issues/image_attachment_limit_breaks_cache_prefix.md) | 2026-11-10 |
| 🟣 検証待ち | Memopedia の保存通知に全索引が入る | 再レビューで指摘された既読記録の蓄積を回収し、同秒の本文編集も通知する修正の確認待ち。次 = PR #406 の修正差分を確認して develop に取り込み、再起動後に作られる新しい保存通知をログで確認する。 | まはー (修正差分の確認) → 私 (ログ確認) | [PR #406](https://github.com/maha0525/SAIVerse/pull/406) / [beat_execution_context.md §3.3](../intent/beat_execution_context.md#33-head-操作の内容型通知issue-head_mutation_notification_gap-の解) | 2026-10-18 |
| 🟣 検証待ち | 想起用埋め込みの一括処理のメモリのピーク削減 (2GB の VPS 向け) | 修正は develop に入り、次のバージョンに載る。次 = リリース後、2GB の VPS 利用者に再計算か取り込みで落ちなくなったかを聞く。 | リリース → VPS 利用者 | [intent](../intent/embedding_gemma2_migration.md) | 2026-10-22 |
| 🟣 検証待ち | 入退室ログの全体・Building 別の表示設定 | develop に入り、「以前のメッセージを読み込む」ボタンの出方はメティスが隔離環境の画面で確かめ済み。次 = まはーが本番の画面で、全体と Building の表示・非表示・継承の切り替えで入退室ログだけが隠れ、会話と別の通知が残ることを見る。 | まはー (実機確認) | [intent](../intent/movement_notice_visibility.md) | 2026-10-09 |
| 🟣 検証待ち | インベントリの画像・文書と短縮参照の詳細表示 | develop に入った。次 = まはーが本番で、インベントリの画像・文書を開いて名前・種類・中身が正しく出ることと、チャットの短縮 ID のリンクから同じアイテムが開くことを見る。 | まはー (実機確認) | [intent](../intent/reference_addressing.md) | 2026-10-09 |
| 🟣 検証待ち | Codex の返事が二重に出る件の診断ログ | 診断ログが develop に入った (返事ごとに数行、中身は記録しない)。次 = まはーの環境で再発を待ち、発生したら backend.log の診断の行で、サーバーが二重に送ったのか SAIVerse の中で二重になったのかをメティスが切り分ける。 | 実地の発生待ち (ログ確認はメティス) | [issue](../issues/codex_stream_diagnostics.md) | 2026-10-09 |
| 🟣 検証待ち | エラーで発言が生まれなかった回を部屋の記録に残す (エリスの 9 時のスケジュールが黙った件) | 発言の失敗を部屋に残す形と、部屋の決まらない警告を右下に閉じるまで残す形は、v0.3.34 で発行済み。次 = まはーが実機で、発言の失敗の行と右下の知らせの見え方を確かめる。 | まはー (実機確認) | [intent](../intent/no_utterance_error_notice.md) / [右下の知らせ](../intent/runtime_alerts.md) / [issue](../issues/no_utterance_errors_are_log_only.md) | 2026-11-19 |
| 🟣 検証待ち | チャット画面にペルソナの姿と部屋を映す (ルームビュー) | 段階 1 と段階 2 (3D アバター、口の動き、カメラの操作) と、狭い画面での自動切り替えの設定は、v0.3.35 で発行済み。次 = Godot のアドオンをカタログへ min_saiverse_version 0.3.35 で載せるかをまはーが決め、スマホでの重さを実機で見る。 | まはー (カタログの判断・実機確認) | [intent](../intent/screen_avatar.md) | 2026-11-27 |
| 🔵 設計中 | 補修の同構造化 — Chronicle の上位要約への統合 (consolidation) の拒否権撤去の第二段 (旧版保持と節目乗り換え) | 第一段 (上位要約への統合 (consolidation) の拒否権撤去と同レベル要約のグループ (band) の降下規則) は v0.3.16 として発行済みで、報告者への案内も済んでいる。次 = 第二段の設計詳細を intent に起草して、まはーのレビューに出す。 | 私 (設計の起草) | [intent](../intent/chronicle_consolidation_veto_removal.md) | 2026-10-01 |
| 🟣 検証待ち | アーリーアクセス版の配布 (安定版と分けた二本目の配布の線 + グローバル設定の切り替え) | 第一段 (仕組みと画面) は v0.3.15 として発行済みで、入口が出ることと、配布前の今は参加が断られることまで確認済み。断りの理由が日本語の画面に英語のまま出ることが分かり、issue にした。次 = 最初の EA 版を配布するときに、切り替えと更新を確かめる。画面からの復元 (第二段の残り) は別途。 | 最初の EA 版の配布待ち → まはー (実機確認) | [intent](../intent/early_access_release.md) / [断りの文面の issue](../issues/update_refusal_messages_shown_in_english.md) | 2026-10-01 |
| 🟣 検証待ち | スペルのあとで返事が止まったとき、最後の発言に「続きの生成」を出す (Gemini のブロックが理由なしで出る報告から派生) | v0.3.15 として発行済みで、発端の 3 人のユーザーさんへの案内も済んでいる。作り直した後の後始末は、まだ実地で一度も走っていない。次 = 普段使いで返事が途中で止まった回に、通告が入ることと続きの生成が通ることを見る。ログの印はメティスが掃いて報告する。 | 実地の発生待ち (ログ監視はメティス) | [intent](../intent/reply_stop_exit.md) / [handoff](../handoff/2026-09-25_spell_stop_continue_handoff.md) | 2026-10-01 |
| 🟣 検証待ち | NIM のモデルで構造化出力を使うと画像がモデルに届かず、画像の上限を定義に書くとクライアントが作れない | NIM への接続は生きていて、Muse Glimmer 30B では画像つきの構造化出力が本物の NIM で通ることをメティスが確かめた。Gemma 4 31B は無応答が続いている。次 = 整理モデルを Muse Glimmer 30B にして画像つきの会話で整理を回し、Sluice (記憶抽出) の呼び出しに画像が入ることをログで確かめる。 | まはー (実機確認) | [issue](../issues/nim_structured_output_drops_images.md) | 2026-10-01 |
| 🔵 設計中 | 履歴の復元 (window_refill) 実装セッション全体の監査と残存不具合 | 監査報告と合成データの再現例の確認待ち。次は要約表示への再圧縮 (_refold_raw_view_folds) の下限保護、head 読取失敗の扱い、モデル切替の表示整合の修正方針を確定する。 | まはー (監査結果と修正方針) | [監査報告](../issues/audit_20260730_review_guards.md) | 2026-09-06 |
| 🟣 検証待ち | あらすじのレベル制 (記憶処理の一本化) | 実装とエリスの実機修復は完了し、aifi の Chronicle 再生成も実施済みで機構は合格している。次 = レベル 1 以上の上位要約への統合 (consolidation) が本番で作ったあらすじの品質を、まはーが読んで確かめる。提示側の簡素化は先送りのまま (intent §12-7)。 | まはー (上位要約への統合 (consolidation) の品質の確認) | [intent](../intent/arasuji_levels.md) | 2026-10-01 |
| 🟣 検証待ち | Chronicle 生成入口の一本化 (arasuji_levels §13) | §13 (入口一本化) と §14 (キャッシュ期限切れの anchor の保守経路) とも実装済み・レビュー指摘対応完了・全テスト緑。派生の新 issue (チェックポイント閉鎖の slot 消費) は設計決定待ち・別件。次 = 実機検証 (会話開始で「1件」ダイアログが出ない / 整理ボタンが直近を残して圧縮する)。 | まはー (実機検証) | [intent](../intent/arasuji_levels.md) §13-§14 | 2026-07-29 |
| 🔵 設計中 | 想起用タグ + Track の役割縮小 | 想起の読み書きは v3 §12〜§13 でスキーマ具体形まで確定 (書き手 = 機構コールへの便乗 + Sluice (記憶抽出)、保存先 = 手帳、読み側 = 知覚の差し込み)。次 = v3 の文面レビュー通過後、本 intent の §9 以降を v3 参照で改稿し、Track 縮小部分だけを残して整理する。 | まはー (v3 文面レビュー) | [recall_tags_and_track_reduction.md](../intent/persona_cognition/recall_tags_and_track_reduction.md) | 2026-08-18 |
| 🔵 設計中 | モデル定義の外部配布とカタログ | 段階1〜2 (同梱モデルの provider_ref 移行・接続情報の排除) は実装・検証済み。副産物で Gemini 無料枠キー・ollama 設定不達・LM Studio キー必須の欠陥3件も根治。次 = 未決3点 (配布元リポジトリ / カタログスキーマ / 取得時差分提示) のまはーレビューから段階3へ。 | まはー(段階3以降のレビュー・未決3点) | [model_catalog_distribution.md](../intent/model_catalog_distribution.md) | 2026-07-23 |
| 🟠 実装中 | Godot / ARDY 仮想身体デモ | 表情指定を使えない場合も身体動作を続ける版が利用可能。次 = Quest 2で表示・移動・マイク入力・全身エモートと VR の声、表情省略時の身体動作を確認する。残 = player歩行アニメーション、瞬き・視線、Idle scheduler。 | まはー(Quest 2の装着・操作確認) / 私(実機ログ確認と残りの実装) | [virtual_embodiment_godot.md](../intent/virtual_embodiment_godot.md) | 2026-10-17 |
| 🟠 実装中 | コードレビュー運用・残存finding修正 | 実機検証 3 点すべて合格 (自律 Pulse でダイアログが出ず auto-mode skip / 定時 Playbook 起動 / SPELL_ENABLED=false のペルソナが realtime spell 部屋で喋っても実行行ゼロ — ON の対照は過去ログで確認)。次 = A3 の着手の設計決定のみ。 | まはー(A3 設計決定) | [完了計画書](audit_remediation_plan.md) / [W10 走行メモ](../handoff/2026-08-16_w10_spell_audit_remnants_handoff.md) | 2026-08-17 |
| 🟠 実装中 | Beat/ExecutionContext (SEA実行基盤の一本化) | §6-1〜§6-7 (ExecutionContext 導入 / Beat ロック+チェックポイント / anchor・head のフルキー化 / 内容型通知 / Metabolism 二層分離 / thread push-pop / 基準仕様 (正) の改訂) まで実装・検収済み。残 = §6-6b Beat ロックのトークン化の分離の設計決定 → 全 wave 完了後に gen_reference_docs 一括再実行。 | 私(実装続行) | [beat_execution_context.md](../intent/beat_execution_context.md) | 2026-07-17 |
| 🟠 実装中 | 実行記録テーブル (execution_ledger) | 段階移行 Phase 0〜5 が全段実装済みだが、v0.3 の止め具で判断点・時間割・送信・反映 (outbox) の段は発火しない。次 = 実機検証は Sluice (Metabolism 記憶抽出) 経路だけを見る。判断点・時間割・送信・反映 (outbox) の段の検証は v0.4 で運転を配線するときに一緒に行う。 | まはー(実機検証) | [execution_ledger.md](../intent/execution_ledger.md) | 2026-07-21 |
| 🟣 検証待ち | ⑥ 概念再編（九龍城の解体） | Memory Atlas P1〜P4 と参照文法の統合・写真→クリップ改名まで実装済み、レビュー指摘も修正済み。次 = 実機検証 (就寝判断の棚の乱れ / テーマの芽・朝の報告・エアの目次 / 改名後初回起動の机移行ログ) → ①実機テスト。 | まはー(実機検証) | [concept_consolidation.md](../intent/concept_consolidation.md) / [life_concept_map.md](../intent/persona_cognition/life_concept_map.md) | 2026-07-12 |
| 🟣 検証待ち | フロントエンドのバックエンド接続先統一 | 通常 API・アドオン・MCP・音声通話の接続先を一つの設定から選ぶ修正は develop に入った。次 = まはーの普段の起動で、画面・アドオン・音声通話が従来どおり繋がることを見る。 | まはー (実機確認) | [issue](../issues/backend_address_env_name_split.md) / [intent](../intent/frontend_backend_origin.md) | 2026-10-03 |
| 🟣 検証待ち | 体験の構造 (記憶系の統一 intent) | 工程 (1)〜(4) すべて実装済みで実機検証待ち。工程 (4) 知覚レンダリング=W14 は消費バッチ設計で実装・レビュー収束・回帰緑。次 = 実機検証 (手順は W14 walkthrough handoff に記載。工程 1〜3 の検証と並行可)。消費者配線は後続。 | まはー(工程1〜4実機検証) | [experience_structure.md](../intent/experience_structure.md) / [W14 handoff](../handoff/2026-08-19_w14_perception_rendering_handoff.md) | 2026-08-19 |
| 🔵 設計中 | Ultramemory (想起の第2層) | intent 起草済み・まはー GO 済み。想起用タグが先行し本件はそれを当然に利用する関係で確定。次 = まはーレビューで論点 (課金同意面 / 第0層との排他か併用か / 蘇生範囲) を詰めて設計確定。 | まはー(レビュー) | [ultramemory.md](../intent/ultramemory.md) | 2026-07-25 |
| 🟣 検証待ち | Chronicle / Sluice (記憶抽出) の中止要求の再実行しても安全な (冪等な) 応答 | 中止の再送を受理済みとして返す修正と、生成中は開始の操作を止める修正は develop に入った。次 = 実機で、あらすじ生成か Sluice (記憶抽出) の中止を二度押しても素直に止まることを見る。完了ジョブの保持と開始時の状態競合は別件で残る。 | まはー (実機確認) | [共通 issue](../issues/generation_job_stores_shared_quirks.md) | 2026-10-03 |
| 🔵 設計中 | resolve_uri 切り詰めの継続読み (memopedia tree 等) | 上限は resolve_many 共通経路。論点4つ (続きの単位=サブツリー URI 推奨 / 切り詰め案内の決定論埋め込み=必須 / depth 密度制御 / 適用範囲=まず tree 型) を提示済み。次 = まはーと仕様詰め → 実装。 | まはー(仕様詰め) | [issue](../issues/resolve_uri_truncation_continuation.md) | 2026-07-12 |
| 🟡 実装待ち | メティス記憶ブリッジ | 設計は主要点まで確定 (配置=休眠ペルソナ / 1セッション=1thread / Chronicle thread 分離 / 独り言・thinking 既定OFF / 段階的取り込み・再実行しても安全 (冪等))。残る設計決定は persona_id と配置先 City のみ。次 = まはーの設計決定 → ブートストラップ取り込みから実装。 | まはー(persona_id/City)→私(実装) | [metis_memory_bridge.md](../intent/metis_memory_bridge.md) | 2026-07-13 |
| 🟣 検証待ち | SAIVerse Lite (スマホ単体アプリ) | 本物のペルソナの往復がスマホ実機でも通り、Lite は本番を変えない確認用の URL にある。次 = 端末内モデルの大きいファイルの置き場を決めて、本番へ配信する。 | まはー(配信の判断) | [saiverse_lite.md](../intent/saiverse_lite.md) | 2026-11-01 |
| 🟣 検証待ち | SAIVerse Lite 端末内モデル (Gemma 4 E2B/E4B) | provider・エンジンのライフサイクル管理・UI まで実装し、PC ブラウザでペルソナとの会話が端末内だけで通る状態 (別リポジトリ saiverse-lite の feat/local-gemma、未 push)。設計は Lite 側 docs/gemma4_on_device.md。次 = まはーのスマホ実機確認 (WebGPU が HTTPS 必須のため配備が前提) と、端末保存 (OPFS) の実装順 C。 | まはー(スマホ実機) → 私(実装順 C) | [saiverse_lite.md](../intent/saiverse_lite.md) | 2026-08-21 |
| 🟣 検証待ち | Building の旧自動インターバル入力を撤去 | 入力欄の撤去は develop に入った。次 = 建物の設定とワールドエディタに自動インターバルの欄が無いことと、別の項目を保存しても既存の値が変わらないことを実機で見る。 | まはー (実機確認) | [issue](../issues/building_auto_interval_setting_removal.md) / [intent](../intent/building_auto_interval_setting_removal.md) | 2026-10-03 |
| 🔵 設計中 | 神モードUI (住民/神モードの二層プラットフォーム) | 自律行動の本格化で局所干渉では足りず俯瞰視点が必要に。住民モード(Building 主語・世界に入って暮らす)と神モード(Persona/世界を俯瞰・管理する創造主視点)を別UI・別タブに分離。Persona ホームは神モードの一要素。世界観 intent 起草 → 部分再設計の段階設計 | まはー(設計) | (intent 未起草) | 2026-07-08 |
| 🟣 検証待ち | Building 設定の所属 City を表示のみに揃える | City 欄の表示専用化と、変更できない理由の説明は develop に入った。次 = 建物の設定で City が選び直せず説明が出ることと、他の項目の保存・再読み込みを実機で見る。汎用の保存経路から City を変えられる仕様の抜け漏れは別 issue。 | まはー (実機確認) | [issue](../issues/building_settings_city_selector_editable.md) | 2026-10-04 |
| 🟡 実装待ち | quick_spell 本体実装 | サブエージェント委譲で実装(クオンのデータ修復は完了済) | まはー(GO) | [quick_spell.md](../intent/quick_spell.md) | 2026-07-08 |
| 🟣 検証待ち | 建物への直接保存と Beat 記憶補填の成功判定 | 建物に保存できた本文だけを補填する判定は develop に入った。次 = 普段使いで返事が途中で止まった回に、補填の印がログに出るかをメティスが見る。先行 segment が建物だけに残る二経路は未解決で、別途設計する。 | 実地の発生待ち (ログ監視はメティス) | [issue](../issues/beat_said_not_gated_on_persistence.md) / [intent](../intent/reply_stop_exit.md) | 2026-10-03 |
| 🟠 実装待ち | runtime_llm.py 巨大 node 分割 | 実機スモーク完了 (①〜③実走緑、④sync はまはーの設計決定で実機スキップ — 単体回帰を歯止めに)。次 = Phase 2 (4 経路の分離) の着手タイミングをまはーと決める (リリース前は凍結が自然)。 | まはー(GO) → 私(Phase 2) | [runtime_llm_node_split_design.md](../issues/runtime_llm_node_split_design.md) | 2026-07-22 |
| 🔵 設計中 | session_lifecycle Step 3 (Session 統一制御) | [life.md](../intent/life.md) が session.md §6 未確定事項に回答済み (ライフ終端=終了第一基準)。life.md レビュー通過後に session.md を統合改訂 → Step 3 再開 | life.md レビュー待ち | [session_lifecycle_extraction_design.md](../issues/session_lifecycle_extraction_design.md) / [session.md](../intent/session.md) | 2026-07-13 |
| 🟡 一部完了(残は後回し) | 知覚バッファ (Perception Buffer) | Phase 1a/2a/3 と移動時拡充まで実機検証済み・完了 (ペルソナ評判良好)。残 = Phase 4 (凍結概念の一般化・独立着手可) / Phase 1b・2b (起動力+会話統合、Phase 5 と足並み) / Phase 3 項目編集 — すべて後回し、再開はまはー GO。 | 後回し (再開はまはー GO) | [perception_buffer.md](../intent/perception_buffer.md) | 2026-07-09 |
| 🟣 検証待ち | 補修の確認モーダルの幅 | 確認窓の幅と折り返しの修正は develop に入った。次 = まはーの実機で補修の確認窓を開き、画面に収まって操作できることを見る。進捗カウンタと概算費用の表示不具合は別件で残る。 | まはー (実機確認) | [issue §2](../issues/repair_ui_progress_and_modal_polish.md) | 2026-10-03 |
| 🔵 設計中 | Physical Ear (常時リッスン音声入力) | 骨子確定 (別 Fixture タイプ / 応答者全員 / transport 案A / 非蓄積)。残論点 (continue セッション管理・判断層 E4B 実行環境・応答中の耳) を詰める → PC マイク+母艦捕捉クライアントを最初の検証ケースに実装 | まはー(残論点) → 私(実装) | [physical_ear.md](../intent/physical_ear.md) | 2026-07-09 |
| 🟣 検証待ち | 文書の登録失敗で残る新規ファイルの後始末 | 文書の登録に失敗したときの新規ファイルの後始末は develop に入った。後始末は失敗を作らないと実機で見えないため、隔離回帰を確認の根拠とする。次 = 生成画像と会話添付の返却を変えるかどうかの方針を決める。 | まはー (画像の方針) | [intent](../intent/media_registration_cleanup.md) / [issue](../issues/media_files_orphaned_when_item_creation_fails.md) | 2026-10-03 |
| 🔵 設計中 | SwitchBot 連携 | 末尾「未確定事項」を詰めて確定 → 実装(Observer の利用者) | まはー(レビュー) | [switchbot_integration.md](../intent/switchbot_integration.md) | 2026-07-08 |
| 🔵 設計中 | アドオン拡張点 (OAuth / speak hooks) | draft レビュー → 汎用 `OAuthFlowSection` / persona_speak hook の実装 | まはー(レビュー) | [addon_extension_points.md](../intent/addon_extension_points.md) / [addon_speak_hooks.md](../intent/addon_speak_hooks.md) | 2026-07-08 |
| 🟣 検証待ち | 組み込みツールの import 時ログの隔離 | 組み込みツールのログを本体のログへ合流させる修正は develop に入った。次 = まはーの次の起動のあと、ツールのログが backend.log に出て、古い個別のログファイルが更新されないことをメティスがログで確かめる。 | まはーの次の起動 → 私 (ログ確認) | [issue](../issues/import_time_log_handlers_escape_isolation.md) / [intent](../intent/tool_logging.md) | 2026-10-03 |
| 🟡 実装待ち | head スペル一覧ダイエット | 統合ダイエットは実機確認済み。残 (本 issue 本線) = 低頻度スペルの visible=false 化 + 遅延開示を builtin にも (候補 = life_purpose_set / observer_read / messagelog_get_around / send_email_to_user)。 | 私 | [head_prompt_followups.md](../issues/head_prompt_followups.md) | 2026-07-09 |
| 🔵 設計中 | 経験の記録テーブルと経験値ノート (再開の想起の本体) | 実装は済んでいるが、書く実行タイミング (コマ締め) と統合先 (就寝ふりかえり) が v3 で退役対象になり宙に浮いている — 経験値ノートの概念は存続。次 = v3 §12 の暮らしの設計の決着を受けて、新しい実行タイミングと読み側の形を決め直す。 | まはー (v3 設計議論) | [experience_ledger.md](../intent/experience_ledger.md) | 2026-08-15 |
| 🟠 実装中 | RSS フィード施設 (偶然の供給側) | **intent たたき台 v0.1 起草 (2026-08-01)**。timetable_redesign と対 (あちらが受信側=時間割、こちらが供給側=世界の情報源)。骨子 = RSS/Atom 取得を Building 単位の購読で施設化 / プリセットを builtin 三層優先で配布し City 作成時に選択 / 提示は発言機会+知覚バッファ投入の二経路 / 提示層は転載のみで生成しない・「今日の数本」の選択は決定論 / 取得失敗は正直に (空の新聞は空と示す) / 内部フィード (図書館・美術館のアイテム格納公開、City 掲示板構想の実現経路) も同じ仕組み。単体でも価値 (現行時間割のまま全ペルソナにエリスの Elyth 相当を配れる)。レビュー 1 巡目で裁定 6 点 (2026-08-02): 購読は Fixture 持ち / 今日の数本 = 新着のみ / ユーザーも読める UI を出す (透明性確保は SAIVerse の仕事) / 内部フィードは後 / 既読 = フィードごとカーソル方式 / 記憶への残り方 = 専用機構なし (増幅段は timetable 封印済み・単発誤読は受容・出典必須化は却下 → 来歴汎用機構+真正性検証はアイディア帳「記憶の修正来歴」へ合流)。登録 UX = サイト URL を貼るだけ (フィード自動発見) に不変条件 5 を精密化。**実装着手 (2026-08-02、サブエージェント分業)**: バックエンド核 (feedparser 依存 / DB 3 テーブル / 取得・解析層 feed_fetch / FeedManager=定期取得+知覚配送+カーソル / 三層プリセットローダ / SAIVerseManager 配線) = **実装済み・テスト 30 件緑・ruff clean**。プリセット初期ラインナップ確定 (§10-8: ニュース=47NEWS+日経ビジネス [Yahoo 提供元別公式 RSS] / 技術=Zenn+Publickey+PC Watch / 科学=サイエンスポータル+JAXA+sorae。基準=信頼性、非公式ミラー不採用)。API ルート+管理・閲覧 UI = 実装中 (エージェント B)。**完了処理済み (2026-08-03)**: Codex レビュー 23 巡で線引き (まはー承認 — 以降は開発期 DB のみの仮想端と判断)、フルスイート 3695 緑、コミット aeacb8e。残 = まはーの実機検証 ([手順](../handoff/2026-08-03_rss_and_timetable_night_handoff.md) §2) | まはー (実機検証) | [rss_feed_intake.md](../intent/rss_feed_intake.md) | 2026-08-02 |
| 🟣 検証待ち | 知覚消費点の Beat 頭化 + フィード入室時の配信 | 到着時読解は実機確認済み、配信の重複なしも機械検査で確認済み (全ペルソナの buffer→バッチ対応が 1:1)。残 = 作業セッション頭の知覚消費の実機確認だけで、これは作業コマの初走行 (v0.4 の運転再開) への便乗待ち。 | まはー (実機検証の続き) | [issue](../issues/feed_arrival_pulse_cannot_see_articles.md) / [handoff](../handoff/2026-08-08_beat_head_perception_handoff.md) | 2026-08-08 |
| 🟣 検証待ち | ローカル画像生成 (ComfyUI) のアドオン切り出し | 本体からの撤去とアドオン移設・GitHub 公開まで完了。前提修正 (Playbook ツール名解決 / source_file 付け替え) も同梱。次 = 実機検証 (ComfyUI 起動状態で Playbook 実行、起動ログに repointed source_file が出るはず)。 | まはー (実機検証) | [issue](../issues/comfyui_addon_extraction.md) / [アドオン README](https://github.com/maha0525/saiverse-comfyui-addon) | 2026-08-01 |
| 🔵 設計中 | LLM 使用量の記録が経路ごとに欠落する | issue 起票済み。核心 = 記録処理が「成功して戻ってきた場合」にだけ効く形で散らばっている (例外終了 / 空応答 retry / runtime を通らない直接呼び出し、の三経路で欠落)。帰属側の実害は塞ぎ済み。次 = 修正三案の方向のまはーの設計決定。 | まはー (設計決定) | [llm_usage_accounting_gaps.md](../issues/llm_usage_accounting_gaps.md) | 2026-08-02 |
| 🟣 検証待ち | OpenRouter アプリランキングへの掲載 | プロバイダ設定の `default_headers` として実装済み・テスト緑。次 = OpenRouter 経由で会話を一度回し、openrouter.ai/apps の roleplay / general-chat に SAIVerse が現れるかの確認。ランキングから辿れる公式サイト saiverse.net は公開済みで、README からも辿れる。 | まはー (実機検証) | [intent](../intent/model_provider_management.md) §10 | 2026-10-02 |
| 🟣 検証待ち | tool spec のクライアント能力による形式選択 | ツールの形式をクライアント側の指定 (tool_spec_format) で選ぶ修正は develop に入った。次 = 普段使いで Codex のモデルにスペルを使わせ、ツール呼び出しが通ることを見る。 | まはー (実機確認) | [issue](../issues/tools_spec_dispatch_by_class_name.md) | 2026-10-03 |
| 🟣 検証待ち | Memopedia 自動整理 (curation) が同名ページを増やすループの根治 | 再開の前提だった (a) 導線廃止・(b) 統合見出し廃止も実装済みで、書き手側の工事は出揃った。次 = まはーが自動整理 (curation) の再開を判断し、夜間の実行一回分を実機で確認する。 | まはー (再開判断と実機検証) | [issue](../issues/curation_duplicate_pages_loop.md) / [handoff](../handoff/2026-08-05_curation_loop_and_fragment_shift.md) | 2026-08-06 |
| 🟣 検証待ち | 壊れたプロバイダ定義を利用停止して知らせる | 壊れた上書きで接続を止め、理由を画面に出す修正は develop に入った。次 = まはーの実機で上書きのファイルを一時的に壊し、プロバイダとモデルの管理画面にエラーが出ることと、直して再読み込みすると戻ることを見る。予備キーの利用と上流エラー本文は別 issue で扱う。 | まはー (実機確認) | [issue](../issues/malformed_provider_json_breaks_provider_list.md) / [intent](../intent/model_provider_management.md) §1 | 2026-10-03 |
| 🟡 検証待ち | Memopedia 書き込みのロック漏れ (抽出器ほか) | ロックを DB ファイル単位で管理する修正まで完了。次 = まはーが実機で確認 (ログの `extraction-backlog` 行が整理のたびに出るか / 失敗を作って再試行が走るか、手順は issue の「実機で見ること」)。 | まはー (実機検証) | [issue](../issues/memopedia_writers_bypass_adapter_lock.md) / [handoff](../handoff/2026-08-06_sol_review_backlog_lock_findings.md) | 2026-08-06 |
| 🟣 検証待ち | ZIP インストールの Git 自動導入 | まっさらな Windows (サンドボックス) で、Git がフォルダの中に自動で入り、導入が最後まで通って画面が開くところまで確かめた。そこで見つかった不具合は直して、v0.3.20 として発行済み。残りは、winget で Git が入る道と、フォルダの中の Git だけで update.bat が通ること。次 = まっさらな Windows を次に用意する機会か、利用者の報告があったときに見る。 | 機会待ち (まっさらな Windows) | [git_required_for_zip_install](../issues/git_required_for_zip_install.md) / [古い ZIP の issue](../issues/setup_from_older_zip_blocks_update.md) | 2026-10-02 |
| 🟣 検証待ち | llama-server の同ポート別 host の記録テーブル分離 | 接続先を host と port の組で区別する修正は develop に入った。次 = 普段使いで llama-server の起動・停止と、使い終わった後の自動停止が従来どおり動くことを見る。別名の到達性と wildcard 起動引数の残る制約は issue を参照する。 | まはー (実機確認) | [issue](../issues/llama_server_registry_ignores_host.md) | 2026-10-03 |
| 🟣 検証待ち | 未確定の下書き行で発言が消える (根治) | 停止経路は実機合格済みで、残りは「確定後の隙間で Beat が死んだ回の記憶補填」の実地発火だけ。補填の成功は backend.log に「memory backfill on beat death succeeded」の印が出る。次 = 普段使いで発火を待ち、メティスがログの印を掃いて発火と救済を報告する。 | 実地の発生待ち (ログ監視はメティス) | [issue](../issues/orphaned_streaming_placeholder_cleanup.md) / [引き継ぎ](../handoff/2026-08-27_stop_path_and_lost_utterances.md) | 2026-08-29 |
| 🔵 設計中 | 刺激 (イベント・ユーザー発話) の永続 ID | 同一性を要る機構が 4 つ揃って此処で止まっている (再実行しても安全な (冪等) キー / 回収の重複判定の粒度 / 回収 activate の競合 / claim 失敗時の黙殺)。いまの歯止めは会話区間単位の近似で、立て続けの 2 回目の呼びかけを黙殺しうる。次 = ID の発行元 (供給源ごと / 受信側で一括) と重複判定の期間 (冪等ウィンドウ) をまはーが設計決定する。 | まはー (設計決定) | [issue](../issues/on_event_judgment_has_no_idempotency_key.md) | 2026-08-14 |
| 🟣 検証待ち | per_persona MCP の切断後の呼び出し回復 | 切れた接続を次の呼び出しの前に繋ぎ直し、古い接続を後始末する修正は develop に入った。次 = 実機で、ペルソナごとの MCP サーバーの接続が切れたあと、次のツール呼び出しで繋ぎ直されることと、古いツールが一覧から消えることを見る。送った後の自動の再送はしない。 | まはー (実機確認) | [issue](../issues/mcp_remote_connection_recovery_gaps.md) | 2026-10-03 |
| 🟣 検証待ち | 起動時の「更新の仕上げ」自己回復 | 印 (`.update_complete`) と検査 (`update_engine.py --check-complete` の三値) を実装し、start.bat / start.sh が中途半端な更新を自分で仕上げるようにした。単体テスト緑。次 = v0.2.29 複製での実機確認 (update.bat → start.bat の 2 手で完全回復するか) と、リリースノート文面の差し替え。 | まはー (実機検証・リリースノート) | [issue](../issues/v0229_update_bat_truncates_after_git_pull.md) | 2026-09-01 |
| 🟡 実装待ち | Sluice (記憶抽出) の抽出漏れ対策 第二段 — 後から拾う範囲を選ぶ期間選択 UI | 第一段は v0.3.11 として発行済みで、稟乃さんへの案内も済んでいる。第二段 (期間選択 UI) は設計済みで未着手。次 = まはーの着手の設計決定。 | まはー (着手の設計決定) | [intent](../intent/sluice_coverage_gaps.md) | 2026-10-01 |
| 🟣 検証待ち | 通話モード (Gemini Live でペルソナと音声通話) | 実験的機能 (開発者モード限定の入口) として develop に入っている。次はまはーの実機で開発者モードから通話を一度通し、育成テーマ (会話の浅さ・文字起こし精度) の当たりを付ける。 | まはー (実機確認) | [voice_call.md](../intent/voice_call.md) | 2026-09-18 |
| 🟣 検証待ち | フィードの記事供給が太すぎてコンテキストの過半を占める (an nin さん報告の①、遅延の主因の疑い) | 修正は v0.3.17 として発行済みで、スタンドのモーダルの配信の設定は実機で見て操作も済んでいる。エリスの部屋のスタンドに 12 時間間隔を設定してあり、最後の取得は夜の 22 時 29 分。次 = 翌朝 10 時半ごろまで取得が走らず、そのあと一度だけ走ることをログで確かめる。 | 時間の経過待ち → まはー (声かけ) → 私 (ログの確認) | [issue](../issues/feed_blocks_never_leave_presented_context.md) | 2026-10-01 |
| 🟣 検証待ち | 旧 log.json 隔離・復元経路の撤去 | 撤去は develop に入った。次 = まはーの次の起動のあと、起動ログに例外が無いことと、アラート欄に余計な表示が出ないことをメティスがログで確かめる。 | まはーの次の起動 → 私 (ログ確認) | [issue](../issues/quarantine_path_dead_code_removal.md) | 2026-10-03 |
| 🟣 検証待ち | 表示中の建物が削除されたとき、引っ越し先が無いと画面が詰む (建物ゼロ・取得失敗・移動失敗の三経路) | 修正は v0.3.16 として発行済み。次 = 実機で表示中の建物を消したときの案内と入力欄の無効化を見る。 | まはー (実機確認) | [issue](../issues/deleted_current_building_dead_end.md) | 2026-09-28 |
| 🔵 設計中 | ワールドエディタと個別設定の同期棚卸し | City / Building / Persona の比較表は develop に入った。次 = まはーと、ワールドエディタに足す項目の範囲と順番を決め、選んだ項目だけ保存の約束を設計する。UI の追加は未着手。 | まはー (範囲・優先順位) | [issue](../issues/world_editor_settings_sync.md) | 2026-10-03 |
| 🟣 検証待ち | 反射判断 — 型付き質問で確率を返す判断層と答える側の差し替え | Gemini Decisions と画像の変更 (intent §7・§8) は v0.3.31 で発行し、Gemini Decisions は本番で動くことをまはーが確かめた。次 = 画像を添付したターンの判断と、それより前の部分を含めた全体を、まはーが実機で評価する。 | まはー (実機評価) | [intent](../intent/reflex_judgment.md) | 2026-11-14 |
| 🟣 検証待ち | Stack-chan のファームウェアが一般ユーザーに届かない (導入した人が「ファームウェア書き込み」を使えない) | SAIVerse v0.3.21 とアドオン v0.5.1 を出し、公開カタログにも署名して載せた。次 = まはーの手元カタログの設定を外し、最初の報告者に更新を案内する。 | まはー (`.env` の行の削除・報告者への連絡) | [issue](../issues/stackchan_firmware_not_distributed.md) | 2026-10-04 |
| 🟣 検証待ち | モデル編集の追加 JSON に書いた閾値 (watermark) の引き取り | JSON の閾値 (watermark) を専用欄へ引き取る修正は develop に入った。次 = モデル編集画面で追加設定の JSON に閾値を書いて保存し、開き直すと専用欄に入っていることを実機で見る。 | まはー (実機確認) | [issue](../issues/model_editor_drops_watermark_keys_from_json.md) | 2026-10-03 |
| 🟣 検証待ち | ライフを設定していないペルソナで keep-alive (キャッシュを延ばす呼び出し) が止まらない | lives 未宣言のペルソナでは keep-alive を動かさない修正は v0.3.38 に入っている。実際の Anthropic のモデルで止まる所は見ていない。次 = Anthropic のモデルで自律 ON のペルソナと話す機会に、backend.log に keep-alive の完了の行が出ないことを見る。 | まはー (機会があれば実機確認) | [issue](../issues/keepalive_runs_without_declared_life.md) | 2026-11-29 |
<!-- 構想止まり(当分動かない)は一覧外。intent draft で管理: observer/Fixture, Social Track 入口(Phase 5) など -->
