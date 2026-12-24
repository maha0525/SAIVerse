# プロジェクト構造

SAIVerse のディレクトリ構成を説明する。全体の概念関係は [`overview/landscape.md`](../overview/landscape.md)、各概念の実装入口は [`concepts/`](../concepts/README.md) を参照。

## ルート構造

```
SAIVerse/
├── main.py                 # エントリーポイント（City インスタンス起動）
├── sds_server.py           # SDS（ディレクトリサービス）エントリーポイント
├── setup.bat / setup.sh    # セットアップスクリプト
├── start.bat / start.sh    # 起動スクリプト
├── update.bat / update.sh  # アップデートスクリプト
├── requirements.txt        # Python 依存の意図 (下限と理由つきの上限。人が書く)
├── requirements.lock       # 検証済みのバージョンを全部固定した一覧 (機械生成。setup / update はこれを読む)
├── CLAUDE.md / AGENTS.md   # AI エージェント向け作業指示
│
├── saiverse/               # コアパッケージ（マネージャ・設定・ユーティリティ）
├── api/                    # FastAPI ルート定義
├── frontend/               # Next.js フロントエンド
├── persona/                # ペルソナ実装（PersonaCore）
├── sea/                    # SEA ランタイム（Playbook 実行エンジン）
├── manager/                # SAIVerseManager の Mixin 群
├── sai_memory/             # SAIMemory 記憶システム本体
├── saiverse_memory/        # SAIMemory アダプター
├── tools/                  # ツールレジストリ（ロード機構）
├── phenomena/              # Phenomena システム（外部イベント入口）
├── database/               # DB モデル・マイグレーション
├── llm_clients/            # LLM プロバイダクライアント
├── discord_gateway/        # Discord ゲートウェイ（任意）
│
├── builtin_data/           # 組み込みデフォルト（git 追跡・最低優先）
├── expansion_data/         # ユーザー導入の拡張パック（gitignore・中間優先）
│
├── docs/                   # ドキュメント
├── scripts/                # 保守スクリプト
├── tests/                  # テストスイート
├── test_fixtures/          # 隔離テスト環境
├── sbert/                  # 埋め込みモデル（embeddinggemma-2-q4/。存在すれば利用、なければ自動DL）
└── assets/                 # ロゴ・ガイド画像
```

> **重要**: ユーザーデータ（DB・カスタム設定・ペルソナ記憶）はリポジトリ外の `~/.saiverse/` に保存される（後述）。リポジトリ直下に `user_data/` があっても、起動時に `~/.saiverse/user_data/` へ移行される名残。

## リソースの3層優先順位

ツール・Playbook・Phenomena・モデル・プロバイダ等の拡張リソースは以下で解決される:

```
~/.saiverse/user_data/  >  expansion_data/<addon>/  >  builtin_data/
（最優先）                   （中間）                    （最低）
```

## 主要ディレクトリ

### saiverse/

世界の中核ロジック。かつてルート直下にあったマネージャ群はすべてこのパッケージに収まっている。

```
saiverse/
├── provider_protocols.py   # provider 検査・会話 factory・反射判断が共有する対応 protocol 名
├── saiverse_manager.py     # 中央オーケストレーター（SAIVerseManager）
├── occupancy_manager.py    # 移動・占有管理（OccupancyManager）
├── conversation_manager.py # 自律会話駆動（旧プロトタイプ・実質 no-op）
├── autonomy_manager.py     # 自律バイオリズムの大リズム（50分 tick）
├── event_scheduler.py      # スケジュール実行
├── clock.py                # 仮想クロック（時刻の一元供給源、一日シミュレータ用）
├── day_simulator.py        # DES ドライバ（仮想時刻でイベントキューを早回し）
├── day_plan.py             # 時間割の保存とコマ発火配線 + 日次予算台帳（自律行動 v2 §4.2/§4.5）
├── episodes.py             # 出来事（episode）の**読み取り専用**の口。書き込み API は 2026-08-22 に退役し、
│                           #   テーブルと既存行は旧データの残置として残る（v3 §7）
├── user_conversation.py    # ユーザーとの会話の入口。「いま会話中か」はメモリ内の会話状態、応答は main_line
│                           #   Pulse、終わりは沈黙タイマー。始まり／終わりはどこにも記録しない（2026-08-23 裁定）
├── voice_call.py           # 通話モード。ユーザーが押したときだけ Gemini Live API へセッションを張り、
│                           #   人格プロンプト＋記憶を積んで音声を中継し、終わりに文字起こしを SAIMemory と
│                           #   建物履歴へ追記する（voice_call.md。入口は api/routes/voice_call.py の
│                           #   WebSocket /api/voice/call）
├── task_book.py            # タスク帳（相手のある一件・期限つきの一件。v3 §4.1）
├── v3_shape_migration.py   # v0.3「形の層」への機械写し（LIFE_PURPOSE / 旧 Track の関心 / desire 候補 →
│                           #   コア記憶・手帳）。ペルソナ登録フックから一回だけ走る（v3 §9-8）
├── experience_inheritance.py # 継承エッジ（範囲ノード間の認識連続性 DAG、experience_structure §3.3 / W13）
├── day_scenario.py         # シナリオプレイヤー（一日シナリオの仮想時刻再生、自律行動 v2 §12）
├── day_report.py           # 一日レポート「一日新聞」（予定 vs 実績・成果物・予算の日次まとめ）
├── facility_map.py         # 型→公共施設の解決（Building ロールタグ、自律行動 v2 §6.1）
├── slot_kind_catalog.py    # コマ種別カタログ（kind は固定列挙でなく資源 3 層で増減する）
├── judgment_points.py      # 判断点コーディネータ（起床/セッション終了/イベント到着/就寝の動的スキーマ +
│                           #   起動、judgment_points.md）
├── llm_router.py           # ツール呼び出し判定
├── reflex_judgment.py      # 反射判断 — 状況と型付きの質問 (noul / choice / score) を渡すと確率・選択・数値だけが返る層。
│                           #   答える側はモデルの役割「反射判断」への割り当てで決まり、宛先の path・応答の欄の方言・
│                           #   対応する型は provider 設定の reflex_judgment 欄で宣言する（reflex_judgment.md）。
│                           #   最初の利用者は自動想起の選別（auto_recall_jev_rerank.md）
├── gemini_clients.py       # Router/LLM client共通のGemini SDK client構築
├── gemini_timing.py        # Gemini の DEBUG 計測（準備・HTTP 本文送信・応答待ち、本文を記録しない）
├── model_configs.py        # モデル設定管理
├── model_defaults.py       # 組み込みデフォルトモデル / モデル役割と環境変数の表 / 定義の無いモデル設定を警告の文面にする判定
├── model_picker.py         # モデルを選ぶ欄の並べ方を決める一か所（どのボタンに入るか・最初から出すか・並び順。model_picker.md）
├── persona_model_selection.py # ペルソナが話す標準モデルの決め方（一時上書き → 個別 → グローバル → 組み込み）の唯一の置き場 /
│                           #   設定を変えたときの決め直しとロック / 返事の始まりに決めるモデルと接続（ReplyModelBinding）/
│                           #   設定ファイルの無いモデル名を保存しない検査と知らせの文面（persona_model_selection.md）
├── provider_security.py    # provider credentialと接続先URLの束縛・SSRF境界
├── file_policy.py          # persisted pathのmanaged root境界
├── media_cleanup.py        # 未公開の新規文書ファイルの所有権と登録失敗時の後始末（commit 試行後は保持）
├── tls_trust.py            # HTTPS の信頼元を起動時に一度決める。OS の証明書ストアが空の環境
│                           #   （macOS の Python）で同梱 certifi へ退避し、urllib 経由の通信を救う
├── runtime_marker.py       # City単位process identity marker（保守操作の停止判定）
├── loop_stall_watch.py     # バックエンドのイベントループの遅れを監視するデーモンスレッド。5 秒以上止まったら
│                           #   各スレッドの実行位置（ファイル・行番号・関数名だけ。変数と行の文面は書かない）を
│                           #   timeout_diagnostics.log に書く。main.py の _lifespan から始まる（backend_stall_handling.md）
├── update_dependencies_alert.py # 起動前のパッケージの入れ直し（update_engine --check-complete）が失敗した
│                           #   記録を読み、画面のバナー（startup_alerts）に載せる警告にする
├── node_runtime_check.py   # 起動時にフロントエンドが動く node（Windows は `.node` があればそれ、無ければ PATH 上の node。macOS / Linux は PATH 上の node）の
│                           #   `node --version` を読み、画面上部のお知らせのバナー（startup_alerts）に
│                           #   載せる警告を 1 件まで返す。種類は重いほうから、重大度 critical の勧告の修正が無い（critical）、
│                           #   重大度 high の勧告の修正が無い（warning）、サポートが終わったバージョン（warning）の三つ。
│                           #   勧告は表 NODE_ADVISORIES、サポート中の系列と終了日は表 SUPPORTED_NODE_LINES に 1 行ずつ足す。
│                           #   environment_alerts.py が集める。文言は ui_message のキーで画面の言語に訳す
├── runtime_alerts.py       # 動作中に見つけた、部屋に結びつかない警告を runtime_alerts 表に書き（同じ識別キーは
│                           #   一枚にまとめて回数を数える）、常設 SSE（addon_events）で画面右下へ送る。
│                           #   ユーザーが閉じるまで残る（runtime_alerts.md）
├── system_notice_review.py # システム通知の移行が確認待ちにした記憶の行を集めて束ね、所有者が画面で選んだ
│                           #   操作（keep / system / user / delete）で確定する。件数に応じてバナーの警告を置き直す
├── meta_layer.py           # 判断 Pulse の共有基盤だけが残る（per-persona Lock / 判断ログ / 設定読み。
│                           #   v1 メタ判断の状況分類は 2026-08-14 に退役）
├── buildings.py            # Building モデルヘルパ
├── building_id_repair.py   # 区切り記号（/ \）を含む古い部屋 ID を起動時に付け替える（DB の参照・フォルダ・
│                           #   付け替えの記録 cities/<city>/building_id_renames.json）
├── building_leftover_cleanup.py # 消えた建物を指して残ったアイテムの置き場所・設置物・建物のリアルタイム
│                           #   スペルを起動時に片付ける（付け替えの後。アイテムは消さず、どこにも置かない状態へ）
├── building_retirement.py  # 建物を消すとき、残る会話などを特殊な ID（deleted_<ID>_<日時>）へ付け替えて
│                           #   元の ID を空ける（DB の参照・記憶の印・フォルダ。部品は building_id_repair と共有）。
│                           #   済まなかった続きと、昔消した建物の残骸は起動時に付け替える
├── data_paths.py           # パス管理（user_data/builtin_data）
├── persona_avatar_vrm.py   # ペルソナの VRM の置き場（personas/<id>/avatar/）の決まりと、ペルソナを消すときの後始末。
│                           #   受け取り・返す処理は api/routes/people/avatar_vrm.py
├── building_background_3d.py # Building の 3D 背景（GLB）の置き場（user_data/building_backgrounds/）の決まり、ファイルの検査、後始末。
│                           #   受け取り・返す処理は api/routes/building_background.py
├── playbook_scope.py       # 管理サービスと CLI が共有するパス→Playbook 公開範囲の推論（保存・CLI に非依存）
├── addon_*.py              # アドオン機構（loader/installer/registry 等）
├── addon_events.py         # 常設 SSE（/api/addon/events）の配信。アドオンのイベントと動作中の警告（runtime_alert）が載る
├── addon_context.py        # アドオンの案内（context_provider）の登録簿。読み手は head の addon_guidance セクション
├── observer_manager.py     # Observer（定期観測 Fixture）
└── ...                     # その他コアモジュール
```

**2026-08-21〜22 に消えたモジュール**（新しいコードから参照しない）:

| 消えたもの | いまの持ち主 |
|---|---|
| `saiverse/track_manager.py` | 機構ごと退役。`ActionTrack` テーブルと既存行だけが読み取り専用の残置として残る（[track_retirement.md](../intent/track_retirement.md)）。`SAIVerseManager` に `.track_manager` はもう無い |
| `saiverse/activity_view.py` | ライフビュー UI と同時に退役。「暮らしの窓」としての作り直しは v0.4（[autonomous_behavior_v3.md](../intent/autonomous_behavior_v3.md) §9-9） |
| `api/routes/episodes.py` / `api/routes/people/{activity,autonomy,autonomous,life_settings,timetable_template,tasks}.py` | ルートごと削除。`people/life.py` に残るのは `/clips` だけ |
| フロント: `LifeView` / `LifeSettingsModal` / `TimetableTemplateModal` / `TasksModal` / `EventsTimeline` / `EventsModal` / `PersonaProfileModal` / `app/events/` | 同上。自律行動の運転面は v0.3 では UI ごと隠す方針（v3 §11） |

### api/

FastAPI のエンドポイント。ルートは `routes/` サブパッケージに分割されている。

```
api/
├── main.py           # FastAPI アプリ生成
├── deps.py           # 依存性注入
├── owner_auth.py     # LAN公開時の単一owner認証・Origin検査
├── file_safety.py    # upload hard limit・filename・path共通境界
├── routes/           # エンドポイント群
│   ├── chat.py       #   チャット（NDJSON ストリーミング）
│   ├── config.py     #   設定
│   ├── mcp.py        #   MCP
│   ├── addon*.py     #   アドオン（catalog / actions / events）
│   ├── admin.py      #   管理機能
│   ├── people/       #   ペルソナ別（記憶・想起・スケジュール・デバッグ等のサブパッケージ）
│   │   ├── pocketbook.py  #     手帳（アクティビティ + メモ）とタスク帳を読み取る API（読み取り専用）
│   │   └── avatar_vrm.py  #     ペルソナの VRM（3D アバター）の受け取り・返す・外す
│   └── ...
└── utils/
```

実在するルートの一覧は自動生成の [api-endpoints.md](../reference/api-endpoints.md) が正（この木は入口の説明で、網羅ではない）。

`people/pocketbook.py` の画面側の相方は `frontend/src/components/memory/PocketbookViewer.tsx`（メモリタブの「手帳」節）。v0.3 では両方とも読むだけで、訂正の口は持たない（[autonomous_behavior_v3.md](../intent/autonomous_behavior_v3.md) §13.2.1）。

### frontend/

入退室ログの画面表示は `src/lib/movementNotices.ts` が全体・Building の優先順位を解決し、`src/hooks/useMovementNoticeSettings.ts` が設定変更を追随する。`useMovementNoticeAutoScroll.ts` は表示される新着だけでスクロールを追尾する。全体の操作欄は `src/components/settings/MovementNoticeSetting.tsx`、部屋別の操作欄は `BuildingSettingsModal.tsx`。`src/lib/buildingSettingsSave.ts` が部屋設定の保存待ちを持ち、閉じ直したフォームも保存前の値を読み直さない。`HistoryContinuation.tsx` は非表示の通知だけのページでも生の履歴カーソルで過去へ進める入口を残す。記録やペルソナの処理から分離した表示設定である（[intent](../intent/movement_notice_visibility.md)）。

返事を待つ間のスピナーの文言は `src/lib/chatProgress.ts` だけが持ち、バックエンドの status イベントの段階 (`phase`、`sea/progress_events.py`) と画面の節目から決める。Playbook・ノードの名前は表示しない（[intent](../intent/chat_progress_display.md)）。

ルームビュー（いまいる Building の内装とペルソナの姿を映す枠）の描画は `src/components/RoomView.tsx` にある。置き場所を切り替える画面の幅の数値は `src/lib/roomViewPlacement.ts` にだけ定義してある（2000px 以上は `src/app/page.tsx` でチャットの横に独立して置き、それ未満は `RightSidebar.tsx` の中、1100px 未満で右サイドバーが横に出ていない間はログに重ねて切り替える）。自動で切り替える条件は React に依らない `src/lib/roomViewAutoSwitch.ts` に書いてあり、`useRoomViewAutoSwitch.ts` には、喋り始め・喋り終わり・利用者の操作をその関数へ渡す処理と、待ち時間のタイマーだけを置いている。部屋の詳細 (`GET /api/info/details`) の取得は `src/lib/useBuildingDetails.ts` に一本化してあり、`page.tsx` で一度だけ取得した結果を `RightSidebar` とルームビューへ渡す。右サイドバーのアイテム欄の「見える / 埋もれた」の分け方は、API から返る `visible_item_ids` / `buried_item_ids` をそのまま表示し、画面の側では数え直さない（[intent](../intent/screen_avatar.md)）。

ルームビューの 3D アバター（VRM）を描く処理は `src/components/VrmAvatar.tsx` にある。3D を描くライブラリ three と、VRM を読むライブラリ `@pixiv/three-vrm` を import する場所は `src/lib/vrmAvatarEngine.ts` と、そこからだけ使う `src/lib/roomOccupancy.ts`（3D 背景の家具がある所を調べる。テストは `scripts/test-room-occupancy.cjs`）だけにしてあり、`VrmAvatar.tsx` からは、`vrmAvatarEngine.ts` を必要になったときにだけ読み込む（動的 import。VRM を持たないペルソナしかいない画面に three を読み込ませないため）。読み込んだ VRM と、3D を描く領域（canvas）は `vrmAvatarEngine.ts` の中に一組だけあり、画面にルームビューが複数あるときも、canvas を置くのはそのうち一つだけにする。three に依らない計算（カメラの構図、口の開き、まばたき、体とは別の骨格（armature）に付いた服の骨（bone）の選び方）は `src/lib/vrmAvatarMath.ts` にあり、テストは `scripts/test-vrm-avatar-math.cjs` で行う。VRM の入れ替えは `SettingsModal.tsx` の「3D アバター (VRM)」の欄から行う。同じモジュールが、Building の 3D 背景（GLB）も描く。3D 背景の入れ替えは `BuildingBackground3dField.tsx`（Building の設定画面の「3D 背景」の欄）から行う。口を声の音量に合わせるための、鳴っている声と音量の読み取りは `src/lib/voiceLevelMeter.ts` にある。audio 要素のイベントを受け取るだけで再生には触らず、`clientActions/playAudio.ts`（自動で鳴る声）と `AddonBubbleButtons.tsx`（「音声を再生」ボタン）の audio 要素に付ける。テストは `scripts/test-voice-level-meter.cjs` で行う。

`next.config.ts` の通常 API rewrite と `src/app/api/{addon,mcp}/` の Route Handler は、`backend-origin.cjs` の共通関数でバックエンドの接続先を選ぶ。正式名・旧名・既定値の順序と不一致の警告はここに集約し、SSE やメディア転送は各 Route Handler が持つ。`scripts/test-backend-origin.cjs` が設定と全経路を fake fetch で検査し、`scripts/test-backend-origin-http.cjs` が実 Next.js から fake 18000 への中継を検査する（[intent](../intent/frontend_backend_origin.md)）。

### scripts/

SearXNG のセットアップは `setup_searxng.ps1` / `.sh` から共通の `searxng_install.py` を呼ぶ。`searxng_pin.json` が採用コミットの正典、`searxng_config.py` が取得・設定マージ・起動の参照先を揃える。固定したバージョンの公式 ZIP を `.searxng-src/<commit>/` へ取得し、依存は専用 `.searxng-venv/` へ導入する（[intent](../intent/searxng_installation.md)）。更新のときは `update_engine.py` の `update_dependencies`（パッケージを入れ直す関数）も同じ `searxng_install.py check` / `setup` を呼ぶ（[intent](../intent/update_completes_with_new_code.md)）。

`setup.bat` / `setup.sh` は Python 3.13 を名指しで探し、`.venv` の確かめ・作り直し・後片付けを `setup_venv.py` に、アドオンのパッケージの入れ直し (新しい `.venv` を作った回の、本体の `.venv` に入れる step の走らせ直しと、アドオン専用の Python 環境の作り直し) を `rebuild_addon_envs.py` に任せる。setup.bat が表示する日本語と英語の文は `setup_messages/` にある。`.venv`・アドオン専用の環境・SearXNG の venv を消す・改名する前に書き、全部終わってから消す「やりかけの記録」(`.setup_in_progress/` の中の、一つにつき一つのファイル) の読み書きは `setup_in_progress.py` (標準ライブラリだけ) にある（[intent §2-7](../intent/dependency_management.md)）。

保守操作の実装。`update.bat` / `update.sh` / PowerShell / UI更新はいずれも同じupdate engineへ委譲する。`start.bat` / `start.sh` も起動前に `update_engine.py --check-complete` を呼び、更新が途中で死んでいれば同じ engine で仕上げてから起動する（[issue](../issues/v0229_update_bat_truncates_after_git_pull.md)）。古い更新処理で更新されて `update_dependencies` の一部が行われていない環境では、同じ検査が新しいリリースを取らずに `update_dependencies` だけを一度やり直す（[intent](../intent/update_completes_with_new_code.md)）。

```
scripts/
├── snapshot.py             # world snapshot format v2のsave/inspect/restore/delete
├── update_engine.py        # fail-closed共通updater（snapshot・phase停止・rollback・health）
├── self_update.py          # 旧入口互換wrapper
└── gen_reference_docs.py   # 自動生成reference docs
```

### persona/

ペルソナの実装。

```
persona/
├── core.py           # PersonaCore メインクラス
├── bootstrap.py      # 初期化
├── history.py / history_manager.py # 履歴
├── mixins/           # 機能別ミックスイン（generation / history）
└── tasks/            # タスク管理（storage.py / store.py。現状ほぼ未運用）
```

### sea/

SEA ランタイム（Playbook 実行エンジン、LangGraph ベース）。**Playbook の JSON ファイル自体は `builtin_data/playbooks/` にあり、この配下にはない。**

```
sea/
├── runtime.py            # 実行エンジン本体（SEARuntime）
├── runtime_llm.py        # LLM ノード実行 / Spell loop（_run_spell_loop）
├── runtime_*.py          # engine / graph / nodes / runner / state / context / emitters
├── langgraph_runner.py   # LangGraph 統合
├── playbook_models.py    # ノード定義スキーマ（LLMNodeDef / ToolNodeDef 等）
├── pulse_controller.py   # PulseController（優先度制御・割り込み）
├── progress_events.py    # チャット画面の「いま何をしているか」の段階 (status の phase)。文言はフロントの lib/chatProgress.ts（chat_progress_display intent）
├── reply_stop_exit.py    # 返事が途中で止まった回の後始末（最後に保存した発言へ印と中断の通告を一回だけ。reply_stop_exit intent）
├── host_notice.py        # 部屋の記録へ host 名義の一行を置く共通の書き手（中断の通告と、発言できなかった回の知らせが使う）
├── no_utterance_notice.py # エラー・サーバーの停止で発言が生まれなかった回の知らせ（部屋の記録の一行 + 画面だけの詳細。書く部屋が無い回は右下の知らせ。no_utterance_error_notice intent）
├── pulse_context.py      # PulseContext（Aspect / line 階層）
├── mode_spell_permissions.py # モード別 Spell 許可
├── work_session.py       # 予算付き作業セッションランナー（自律行動 v2 §4.3）。**休眠** — v3 §8 で退役予定で、
│                         #   出来事を開く／閉じる処理は 2026-08-22 に no-op 化済み
├── mcp_tool_refresh.py   # 頭での per_persona MCP ツール一覧の取得（mcp_addon_integration §I）
├── session_lifecycle.py  # Anchor / Metabolism / Chronicle 生成（Session の節目管理）
├── sluice.py             # スルース（退場の関所での採取: コア記憶 / 手帳のメモ / 約束。旧 gold_panning）
├── eviction_plan.py      # 退場計画（純関数。episode 単位・文字数三水位）
├── window_refill.py      # 読み戻しの計画（純関数。残す量を下回る窓の開き直し — arasuji_levels §15）
├── session_window.py     # 提示コンテキストと圧縮区間の digest 置き換え
├── cancellation.py       # キャンセル
├── tool_wait.py          # ツールを待つ関数（4 か所の待ち場所で共通。停止ボタン・終了処理の合図ならツールが戻らなくても抜ける。stop_button intent）
└── head_pipeline/        # head（キャッシュの効く安定領域）の構築
    ├── pipeline.py / registry.py / store.py / types.py / integration.py
    └── sections/         #   各 Section（common_prompt / persona_self / building 等。
                          #   self_view = 自分の外見とインベントリ、独立した user メッセージ。
                          #   addon_guidance = アドオンからの案内、増減は差分通知で届く。
                          #   system_notice = システム通知の読み方、文面はモデルの届け方で出し分け）
```

### manager/

SAIVerseManager の Mixin クラス群。

```
manager/
├── admin.py          # 管理機能
├── background.py     # バックグラウンド処理（inter-city DB polling — multi-city 凍結で不起動）
├── gateway.py        # Gateway 連携
├── history.py        # 履歴管理
├── initialization.py # 初期化
├── items.py          # アイテム
├── persona.py / persona_events.py # ペルソナ管理・イベント
├── runtime.py        # ランタイム
├── sds.py            # SDS 連携
├── state.py / user_state.py # 状態管理
└── visitors.py       # 訪問者管理（inter-city — multi-city 凍結で入口封鎖済み）
```

### sai_memory/

SAIMemory 記憶システム本体（per-persona の `memory.db`）。

```
sai_memory/
├── memory/           # 生ログ（Thread/Message）・recall・entity_extractor・pocketbook（手帳: アクティビティ +
│                     #   メモ）・continuity（連続性の刻印）
├── arasuji/          # Chronicle（あらすじ）生成（generator/storage/context）
├── memopedia/        # Memopedia（知識グラフ。core/storage/generator）
├── core_memory.py    # コア記憶（記憶アーキv2 ゾーンA。memory.db 同居）
├── perception_buffer.py # 知覚バッファ（未消費知覚を溜め Pulse 消費で放出。memory.db 同居）
├── room_state.py     # 「部屋の様子」の再訪差分と、付記と同一 tx で走る提示文面の移管
├── presented_reduction.py # 会話以外の内容を Metabolism の瞬間だけ縮める（用の済んだ操作通知を
│                     #   下ろす／現在地でない部屋の様子を一行へ。提示だけ・台帳は無傷）
├── clips.py / purpose_tags.py # クリップ（土地参照の統一プリミティブ、旧 marks）・目的タグ（memory.db 同居）
├── unified_recall.py # 統合想起
├── vector_codec.py   # 記憶の検索用のベクトルを保存用のバイト列 (float32) に変える・戻す関数（vector 列の読み書きはここだけ）
├── embedding_migration.py # 埋め込みモデル移行（古い長さのベクトルの検出と 4 系統の作り直し。起動時判定・reembed API・CLI が共有）
├── backup.py         # rdiff-backup
├── config.py / cli.py / logging_utils.py
└── README.md
```

### tools/

ツールの**ロード機構**。組み込みツールの定義は `builtin_data/tools/` にある。

```
tools/
├── __init__.py       # レジストリ（TOOL_REGISTRY。3層から読み込み）
├── core.py           # コア
├── context.py        # contextvars でペルソナ/マネージャ参照を注入
├── confirmation.py   # 発動確認
├── fuzzy.py          # Spell の fuzzy パース
├── mcp_client.py / mcp_config.py # MCP クライアント・設定
├── adapters/         # アダプタ
└── utilities/        # ユーティリティ
```

**ツールの優先順位**: `~/.saiverse/user_data/tools/` > `expansion_data/<addon>/tools/` > `builtin_data/tools/`

### llm_clients/

LLM プロバイダごとのクライアント（`get_llm_client` で生成）と、送る直前の変換。一覧は [reference/providers.md](../reference/providers.md)。

```
llm_clients/
├── factory.py        # get_llm_client（protocol からクライアントを選ぶ）
├── base.py           # クライアントの共通の基底
├── gemini.py / anthropic.py / openai.py / openai_codex.py / nvidia_nim.py / ollama.py / xai.py # 各プロバイダ
├── anthropic_request_builder.py / openai_message_preparer.py # 送る形の組み立て
├── system_notice.py  # 送る直前の変換（present_system_notices。システム通知の届け方・合言葉。system_notice_delivery intent）
└── attached_documents.py # ユーザーが添付した文書の本文を、送る直前に発言の後ろへ足す（present_system_notices の最初の段。user_attachment_delivery intent）
```

### database/

データベース関連。

```
database/
├── models.py         # SQLAlchemy モデル
├── api_server.py     # DB API サーバー（inter-city / persona-proxy ルートは凍結封鎖: 503）
├── migrate.py        # マイグレーション（自動バックアップ付き）
├── system_notice_migration.py # システム通知の旧形式データの移行（起動時に自動。本体 DB + 各ペルソナの記憶 DB）
├── seed.py           # 初期データ（⚠️ 全データ削除）
├── backup.py         # 起動時バックアップ
├── building_messages.py # Building メッセージ
├── schema_sync.py    # スキーマ同期
├── paths.py          # DB パス管理
└── session.py        # セッション
```

**現在の DB 格納場所**: `~/.saiverse/user_data/database/saiverse.db`

### builtin_data/

組み込みデフォルト（git 追跡・最低優先）。

```
builtin_data/
├── tools/            # 組み込みツール定義（*.py 直下）
├── playbooks/        # 組み込み Playbook（同梱一覧は reference/playbook-catalog.md）
│   ├── public/       #   稼働中の Playbook 群（判断点 / 会話メインライン / 能力 / サブ内部）
│   └── archive/      #   退役済みの保管庫（読み込まれない）
├── slot_kinds/       # 組み込みコマ種別カタログ（時間割の kind 語彙）
├── models/           # 組み込みモデル設定（1モデル1JSON）
├── providers/        # 組み込みプロバイダ設定（接続先定義）
├── phenomena/        # 組み込み Phenomena
├── prompts/          # 組み込みプロンプト
├── feeds/            # 組み込み RSS フィードのプリセット
├── icons/            # 組み込みアイコン
├── cities.json       # City 初期設定
└── seed_data.json    # シード用データ
```

## メモリー画面の表示

Next.js の画面実装。`src/components/memory/PulseTimelineViewer.tsx` は Pulse の一覧・詳細・既存タグ編集を担い、同じディレクトリの `PulseTimelineViewer.module.css` がテーマ別の役割色と長文の折り返しを持つ。中立色の正典は `src/app/globals.css`。隔離した表示・操作の回帰確認は `scripts/test-pulse-timeline-theme.cjs`（[表示 intent](../intent/pulse_timeline_display.md)）。

## アイテムの閲覧

`frontend/src/components/ItemReferenceModal.tsx` は URI の短縮 ID とインベントリの
UUID を詳細 API で解決し、正しい名前・種類を `ItemModal.tsx` へ渡す。
`InventoryModal.tsx` のカードは閲覧専用でこれを開く。チャットリンクも同じ
解決経路を使い、現在 Building の一覧や DOCUMENT の推測には依存しない。

## ユーザーデータ（`~/.saiverse/`）

ユーザーデータはリポジトリ外に保存される（`SAIVERSE_HOME` env で変更可）。

```
~/.saiverse/
├── user_data/              # ユーザーカスタム（最優先）
│   ├── database/           #   saiverse.db（本番 DB）
│   ├── tools/ playbooks/ models/ providers/ phenomena/ prompts/ icons/
│   ├── addon_data/<id>/    #   アドオン永続データ
│   └── logs/               #   セッションログ
├── personas/<id>/          # ペルソナ別記憶（memory.db / tasks.db）
├── cities/<city>/          # 都市・建物のログ
├── image/ documents/       # アップロード画像・文書
├── snapshots/              # 検証済みworld snapshot ZIP（restore/update正典）
├── backups/                # persona memory.db個別backup（world snapshotとは独立）
└── .runtime/               # 稼働Cityごとのprocess identity marker
```

**移行**: 起動時に `main.py` が旧 `user_data/`（リポジトリ内）を `~/.saiverse/user_data/` へ自動移行する。テスト時は `SAIVERSE_USER_DATA_DIR` で上書きできる。

## 次のステップ

- [概念リファレンス](../concepts/README.md) - 各概念の実装入口
- [ツールの追加](./adding-tools.md) - 新しいツールの実装
- [Playbook 作成](./creating-playbooks.md) - 独自 Playbook の作成
- [俯瞰地図](../overview/landscape.md) - 概念どうしの関係
