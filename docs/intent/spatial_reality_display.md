# Intent: ルームビューの外部立体ディスプレイ連動 (Sony ELF-MN1)

**ステータス**: 検証待ち — v0.1 (2026-12-23)。本体側の汎用ルームビュー状態ブリッジ (`/api/room-view/live`) と独立アドオン (`saiverse-srd-display-addon`) の実機連動・電源抜き差し自動復旧・`addon_data` 経由の Godot 4.8 自動取得構成・アドオン UI パネルまで実装済み。残りは SAIVerse 再起動後のアドオン UI パネル操作確認とブランチ統合判断。

**関連**:
- [screen_avatar.md](screen_avatar.md) — チャット画面のルームビューと VRM の正本配置 (設計 2〜4)
- [virtual_embodiment_godot.md](virtual_embodiment_godot.md) — Godot 3D 空間・VR 身体 (役割を分離する)
- [addon_extension_points.md](addon_extension_points.md) — 本体とアドオンの境界

## 一言で

チャット画面のルームビューが今映している部屋・ペルソナ・口の動きを、SAIVerse 本体のローカル窓口からリアルタイムで流し、独立アドオン (Godot 4.8 の卓上立体ビューア) がそれを受け取って Sony Spatial Reality Display Mini (`ELF-MN1`) に立体表示する。ブラウザ側ルームビューの見た目や動作、ペルソナの記憶・発話には一切触れない。

## 全体像 — 誰に何を約束するか

- **ユーザー**: PC でチャット画面を開いている横で、机の上の ELF-MN1 に同じ部屋の内装とペルソナが立体で立ち、目線が合い、喋りに合わせて口が動く。複数タブを開いていても既存の「アクティブクライアント」(`useActiveClientTab`) に追従する。VRM を持たないペルソナも外見画像の立体アクリルスタンド風カードで出る。
- **ELF-MN1 を使わないユーザー**: アドオンを入れない・起動しない限り、画面の見た目も通信負荷も変わらない。
- **ペルソナ**: 姿 (VRM・外見画像) は本体の持ち物の一か所だけ。ELF-MN1 に表示しても発話・記憶・ペルソナへ送る文面は変わらない。
- **保守**: 本体は ELF-MN1 固有の知識を一切持たず、汎用的な「ルームビュー状態のローカル配信口」だけを持つ。Godot 4.8 / Direct3D 12 / OpenXR 依存はすべて独立アドオンへ閉じ込める。

## 決まったこと (2026-12-23 まはーとメティスの決定)

- **用途**: PC 接続・固定視点の卓上ディスプレイとして、ルームビューと連動させる (持ち運び・3D 空間歩行は対象外)。
- **描画エンジン**: Godot 4.8 + Direct3D 12 + OpenXR。実機 PoC で公式 Unity アプリと同等以上の滑らかな視線追従と MToon VRM 描画を確認済み。
- **置き場所**: 既存の `saiverse-godot-vessel-addon` (Godot 4.6.3 / Vulkan / 3D 空間歩行 / Quest 2) とは別の独立アドオン (`saiverse-srd-display-addon`) に分ける。
- **ブラウザ側ルームビュー**: 隠したり止めたりせず無変更 (本体側への浸食を避ける)。
- **背景**: デフォルトで Building の内装画像をパネルの奥へ配置し、シンプル暗背景と切り替えられるようにする。
- **アイコンタクト**: 第 1 段階から入れる。卓上配置で視点が低いため、まはーの目の位置に合わせて首・頭と視線 (`lookAt` の `expression` 型と `bone` 型の両対応) を追従させる。
- **VRM が無いペルソナ**: 外見画像 (無ければアイコン) を立体アクリルスタンド風のカードで表示する。
- **複数タブ**: 既存の「アクティブクライアント」(`useActiveClientTab`) に合わせて追従し、同じ概念を二重実装しない。
- **起動動線**: アドオン設定・アドオン管理画面の専用 UI パネル (`ui/Panel.tsx`) および起動スクリプト (`launch_viewer.bat` / `launch_viewer.ps1`) からワンクリック起動・停止・再起動できる。Godot 4.8 本体はアドオンに同梱せず、`addon.json` の `setup.steps` (`download_file` + SHA256 検証 + `python_script` 展開) で永続データ (`~/.saiverse/user_data/addon_data/saiverse-srd-display-addon/godot/`) へ自動配置する。

## 設計

### 1. 本体側: 汎用ルームビュー状態ブリッジ (`/api/room-view/live`)

- **状態ハブ (`saiverse/room_view_live.py`)**:
  - `publisher` (ブラウザのチャット画面) と `viewer` (ローカルの外部ビューア) を繋ぐインメモリの中継ハブ。
  - `viewer` の接続数が変わると、全 `publisher` に `{"type": "subscribers", "count": N}` を通知する。
  - `publisher` から `state` (`tab_id`, `building_id`, `persona_id`, `persona_name`, `speaking`, `voiced`) を受け取ると、本体の既存関数でローカルファイルパスを解決して `snapshot` を組み立て、全 `viewer` へ配信する:
    - VRM: `saiverse/persona_avatar_vrm.py` の `current_vrm_file` (`AI.AVATAR_3D_ENABLED` が `False` のときは `None` にして立ち絵カードへ揃える)。
    - Building 内装画像・ペルソナ外見画像: `api/routes/info.py` の `_resolve_stored_image_path`。
  - `publisher` から `mouth` (`tab_id`, `persona_id`, `level`, `speaking`, `voiced`) を受け取ると、最新スナップショットと `tab_id`・`persona_id` が一致するときだけ全 `viewer` へ転送する。
- **認証と公開範囲 (`api/routes/room_view_live.py`)**:
  - `role=publisher`: `api/routes/voice_call.py` の `authorize_connection` と同じ認証・Origin 検証を適用。
  - `role=viewer`: **ループバック接続 (`127.0.0.1` / `::1`) のみ許可**。ローカルファイルパスを返すため、LAN/リモートからの `viewer` 接続は拒否する。
- **フロントエンド (`frontend/src/lib/useRoomViewLiveMirror.ts`)**:
  - `page.tsx` から `isActiveClientTab`・`tabId`・閲覧中の `buildingDetails`・ルームビューに表示中のペルソナ ID・`speakingId`・`voicedId` を渡す。
  - `subscribers === 0` の間は状態も音量も一切送らない。`subscribers > 0` かつ `isActiveClientTab === true` の間だけ、状態変化時に `state` を送り、`speaking || voiced` の間だけ約 20fps で [voiceLevelMeter.ts](../../frontend/src/lib/voiceLevelMeter.ts) の音量を `mouth` として送る。
  - `RoomView.tsx` の見た目・3D 描画ロジックは変えず、手動選択中のペルソナ ID を親へ伝えるコールバック (`onShownPersonaChange`) のみ追加する。

### 2. 独立アドオン: `saiverse-srd-display-addon` (`expansion_data/saiverse-srd-display-addon/`)

- **構成**:
  - `addon.json`: アドオン定義 (`setup.steps` による Godot 4.8 公式リリースからの SHA256 検証付き自動取得・展開、`uninstall.steps`、`params_schema`)。
  - `scripts/extract_godot.py`: `download_file` で取得した Godot 4.8 zip を `addon_data/saiverse-srd-display-addon/godot/` へ安全展開。
  - `api_routes.py`: アドオン管理・ELF-MN1 (`SNY0879`) 接続検知・ビューア状態確認・監視付き起動／停止／再起動 API (`/api/addon/saiverse-srd-display-addon/status|launch|stop|restart`)。
  - `ui/Panel.tsx` + `ui/theme.module.css`: アドオン管理モーダル内で動作する操作パネル (状態表示・起動/再起動/停止ボタン・操作キー早見表)。
  - `launch_viewer.ps1` / `launch_viewer.bat`: 自動復旧スーパーバイザ付き起動ランチャー (ELF-MN1 電源抜き差し・モニタ構成変化・`OpenXR for SRD Display Window` の DPI 位置ズレ・`xr_runtime_server` 終了を検知し、`WM_CLOSE` で綺麗に閉じて実機復帰後に自動再起動)。
  - `srd-viewer/`: Godot 4.8 + Direct3D 12 + OpenXR プロジェクト。
- **立体視描画 (PoC で検証済みの方式)**:
  - `XROrigin3D.world_scale = 1.0` のまま Sony ランタイムの 10 倍座標を受け取り、左右の目の位置を均一に `× 0.1` して実寸メートルへ換算 (Godot 4.8 で `world_scale = 0.1` にすると IPD のみ縮小され頭位置が 10 倍のまま残る現象を回避)。
  - 2 つの `SubViewport` (オフアクシス視錐台カメラ) で左右の目を描画し、XR パスの全画面シート (`VIEW_INDEX`) へ出力。顔ロスト時は直近の有効な目の位置を保持して灰色化を防ぐ。
- **VRM 読み込みと表現**:
  - `RuntimeVrmLoader` で別スレッド `prepare()` → メインスレッド `finish()`。VRM 1.0 のランタイム読み込み時にスキンのバインドポーズと衝突して腰・靴が 180° ねじれるリターゲットを無効化し、モデル本来のボーン構造と正面 (`+Z`) をそのまま使う。
  - 別 armature に分かれた服・髪 (follower skeleton) の姿勢追従にも対応。
  - 読み込み済み VRM を最大 3 体まで LRU キャッシュし、同じ部屋でのペルソナ切り替えを高速化。
  - **アイコンタクト**: ELF-MN1 で取得したユーザーの目の位置へ向けて、`neck` / `head` ボーンを穏やかな角度制限付きで追従させ、さらに VRM の `lookAt` 種別に応じて `expression` (`lookUp`/`lookDown`/`lookLeft`/`lookRight`) と `bone` (`leftEye`/`rightEye`) の両方で視線を合わせる。
  - **待機・口パク**: 呼吸の微揺れ、自動まばたき、`voiced` 中は音量連動・音声なし `speaking` 中は時間開閉で `aa` 表情を駆動。
  - **VRM 無し時**: 外見画像 (無ければアイコン) を厚みと控えめな台座の付いた立体アクリルスタンド風カードとして表示。
  - **内装背景**: デフォルトで Building の内装画像をパネル奥の背景面へ立体配置 (`B` キーでシンプル暗背景と切替)。
  - **設定保存**: ズーム・奥行き・上下位置・明るさ・背景 ON/OFF・アイコンタクト ON/OFF を `user://srd_viewer_settings.json` へ保存。

## 必ず守る不変条件

1. アドオン未導入・未起動の利用者に対し、ブラウザ UI の見た目や不要な通信を増やさない。
2. VRM・内装画像・外見画像の正本は SAIVerse 本体の一か所に留める。
3. 本体は ELF-MN1 固有のコードや設定を持たない。
4. `role=viewer` の WebSocket はループバック接続 (`127.0.0.1` / `::1`) に限定し、ローカルファイルパスを外部へ露出しない。
5. 複数タブの主従判定は既存の `useActiveClientTab` に一本化し、二重実装しない。
6. ペルソナの記憶・発話・プロンプトには一切触れない。

## 検証の道筋

- **自動テスト**:
  - Python (`pytest`): `RoomViewLiveHub` の購読通知・パス解決 (`AVATAR_3D_ENABLED=False` のフォールバック含む)・`role=viewer` のループバック限定拒否・`role=publisher` の認証チェック・`mouth` のタブ/ペルソナ一致フィルタ。
  - `ruff check`、フロントエンド TypeScript / ビルド検査。
- **隔離環境＋実機 (ELF-MN1)**:
  - 本番とは分けたテスト環境または安全な閲覧操作で、チャット画面の部屋移動・ペルソナ切替・複数タブのアクティブクライアント切替・VRM 有無 (立体 VRM ↔ アクリルスタンド風カード)・内装背景・アイコンタクト・口パクが ELF-MN1 上で連動することを確かめる。
  - `XR_RUNTIME_JSON` 環境変数指定でのランタイム起動可否を確認する。

## 経緯

- **2026-12-23**: まはーが ELF-MN1 を購入。Godot 4.6.3 では `No usable depth swap chain format available` で OpenXR 初期化不可だったが、Godot 4.8-stable + Direct3D 12 + Sony OpenXR ランタイム 1.0.40 での実機 PoC に成功。ランタイム VRM リターゲットねじれ (`do_retarget=false`) と Godot 4.8 `world_scale` 非対称スケーリング (IPD と頭位置の分離) を実測で特定・修正し、公式アプリ以上の滑らかな視線追従を確認したことで Godot 4.8 独立アドオン路線を確定。
- **2026-12-23 (実機検証での発見)**: Sony OpenXR ランタイムで `XR_RUNTIME_JSON` を明示指定して起動すると白領域が黄・紫へ色分離する現象を A/B 切り分けで特定したため、既定では `XR_RUNTIME_JSON` を指定せず OS のアクティブランタイムを使う仕様に変更。また、MToon 輪郭線の逆スケール補正 (`worldNormalLength`) がミニチュア縮小時に輪郭線を約 13 倍へ膨らませていた点、SpringBone のワールド空間シミュレーションがミニチュア縮小時にボディコライダーを約 14 倍へ膨らませてスカートを跳ね上げていた点 (`springbone_simulate_in_local_space = true` で解消)、床・台座・内装壁の接地関係と ELF-MN1 物理フレーム内への立体飛び出しカメラ基準ズームを実機フィードバックで修正し、本番 SAIVerse チャット画面との実機連動を確認済み。
- **2026-12-23 (自動復旧・配布設計・UI パネル)**: タスクバー切替や ELF-MN1 電源抜き差し時に Sony の `OpenXR for SRD Display Window` が 1.5 倍 DPI 座標 (`x=5760`) へズレて半分黒・半分デスクトップ背景になる現象と、`xr_runtime_server` 終了後も Godot が残る現象をログ・座標実測で特定。DPI 対応 Win32 監視スーパーバイザ (`launch_viewer.ps1`) と Godot 側セッション喪失検知・`F5` 即時リセット (`main.gd`) を実装し、電源抜き差し自動復旧を実機確認済み。また Godot 4.8 バイナリをアドオン同梱にせず、`addon_data/saiverse-srd-display-addon/godot/` へ公式リリースから SHA256 検証付きで自動取得する `setup.steps` 構成と、アドオン管理 UI パネル (`ui/Panel.tsx`) を追加。
