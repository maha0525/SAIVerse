# Intent: Stack-chan Avatar Pipeline（Phase 4.5）

**ステータス**: v0.1 ドラフト（2026-05-14 起草、 同日 Phase 4.5-a/b の skeleton 実機疎通確認まで完了）

**関連**: `docs/intent/stackchan_vessel.md` の Phase 4.5 として詳細化。stackchan_vessel.md §H「Avatar 連動」と Phase 5/6 の前提を再構成する。

## v0.4/v0.5 計画と現実のズレ

stackchan_vessel.md §H では「stackchan-mcp の `set_avatar` / `set_blink` / `set_mouth` で基本的な表情制御は可能」「Phase 5 でペルソナ感情パラメータ → Avatar 表情マッピング層」「Phase 6 で TTS エンベロープから set_mouth_sequence を叩く口パク」と書かれていた。これは stackchan-mcp 側の avatar 描画が完成している前提に立っている。

実機検証 (Phase 4', 2026-05-14) の過程で確認できた事実は、stackchan-mcp の firmware リソース `firmware/main/boards/stackchan/avatar_images.cc` の **14 種類すべての avatar 画像が `{0x00, 0x00}` の 1×1 黒ピクセル placeholder のまま** ということ。コメントには `Replace with real 160×120 RGB565 art before shipping to production.` と明記されている。

つまり SAIVerse 側で感情パラメータ → set_avatar のマッピング層や TTS → set_mouth_sequence の同期ロジックを書いても、デバイスに送信されるコマンド自体は ESP32 まで届くが、描画される画像が 1×1 黒ピクセルなので **画面には何も表示されない**。intent doc §H と Phase 5/6 の前提が崩れている。

## このドキュメントは何か

stackchan-mcp 側の avatar 描画機構を SAIVerse 主導で完成させ、ペルソナの「顔」を Stack-chan の LCD に表示するための設計と実装計画。

具体的には:

1. **動的 avatar セット転送機構**: firmware に焼き込まない、SAIVerse から WiFi 経由で push、ESP32 は PSRAM に展開
2. **2 モード対応**: layered (14 シンボル合成) / matrix (90 枚から選択)
3. **画像生成パイプライン**: 元顔 1 枚から表情差分を一括生成する addon UI
4. **upstream PR**: stackchan-mcp 本流に動的 avatar セット転送機構 + デフォルト art 1 セットを PR

stackchan-mcp の avatar_images.cc の placeholder TODO 解決と、SAIVerse のペルソナ別 avatar 要件を同時に満たす。stackchan-mcp が本来やりたかったであろう完成状態 (= 固定 14 シンボル方式) も内包する形で、上位機能 (= 動的セット転送 + ペルソナ別 + 画像生成 AI 親和) を追加する設計。

## これは何でないか

- **Vessel 描画の汎用基盤ではない**。最初は Stack-chan 1 機種に特化した実装にする。将来別 Vessel (= 2D 表示、別 robot) が増えた時に共通機構として切り出すかは Vessel 機能自体の汎用化フェーズで再検討する。中身の関数レベルでは共通化できる部分が出るかもしれないが、それは vessel 汎用化時の話。
- **動画 / リアルタイム生成ではない**。静止画 90 枚 (matrix mode) または 14 枚 (layered mode) のセットで構成する。表情遷移はセット内の画像切替で表現する。
- **TTS 同期の精密実装ではない**。Phase 6 の口パク (= set_mouth_sequence の TTS エンベロープ同期) は本書の射程外。本書は「口パクが実装された時に実際に口が動く土台」を整える。
- **upstream stackchan-mcp の置き換えではない**。upstream の API (set_avatar / set_eyes / set_mouth) は非破壊で残す。layered mode として既存ユーザーは継続利用できる。

## 設計の核

### 1. avatar セットを動的転送リソースとして扱う

stackchan-mcp 本来の方式は「14 シンボルを firmware に焼き込む」だった。これは upstream 視点で見ても物足りない (= ユーザーが avatar を変えたい時に firmware 焼き直しが必要)。

新方式:

- avatar セット = 「mode + format + 画像群」のアーカイブ
- SAIVerse から gateway 経由で ESP32 に push
- ESP32 は PSRAM (8 MB) に展開して保持
- ペルソナ憑依時にセット切替 → 該当ペルソナの avatar セットを再 push

これにより:
- ペルソナ別 avatar が成立 (firmware 焼き直し不要)
- avatar 制作 (= 画像生成) は SAIVerse 側で完結
- upstream に「動的 avatar セット転送 API」だけを PR、デフォルト art は同梱

### 2. layered / matrix の 2 モード

avatar セット metadata に `mode` フィールドを持たせ、firmware は mode に応じて描画ロジックを分岐する。

**layered mode (14 シンボル)**:
- 構成: full-face 6 (idle/happy/thinking/sad/surprised/embarrassed) + eyes 3 (open/half/closed) + mouth 5 (closed/half/open/e/u)
- 描画: face を base layer、eyes と mouth を overlay で重ねる
- メモリ: 14 × 38 KB ≈ 537 KB (raw) / 130 KB (PNG)
- 利点: 既存 stackchan-mcp 互換、部分更新が可能 (口だけ更新 = Phase 6 口パクで描画コスト低)、art リソース少なくて済む
- 用途: シンボリックな表情で十分なケース、画像生成に頼らない手描き art

**matrix mode (90 枚)**:
- 構成: 6 (face) × 3 (eyes) × 5 (mouth) = 90 枚の組み合わせ画像
- 描画: 現在の `(face, eyes, mouth)` 状態から該当する 1 枚を選んで全画面更新
- メモリ: 90 × 38 KB ≈ 3.3 MB (raw) / 約 1 MB (PNG)
- 利点: 画像生成 AI と親和性が高い (= 元顔 + 表情指示で一括生成可能)、自然な顔の表現 (合成の不自然さなし)
- 用途: 写実的 / 高品質な avatar、ペルソナ別の固有顔

mode は **avatar セット単位で固定**。ペルソナ憑依時にセットごとロードする方式と整合する。「ペルソナ A は matrix mode、ペルソナ B は layered mode」のような混在は可能。

### 3. 画像生成パイプラインは addon 内の単発機能、段階的生成でコスト最適化

avatar 制作 UI は saiverse-stackchan-addon の管理画面に単独機能として実装する。汎用 SAIVerse 機能 (= 他の Vessel や 2D 表示にも使える generic な「ペルソナ視覚化セット生成」基盤) にはしない。

理由:
- Vessel ごとに表情の解像度・symbol セット・描画特性が違う可能性が高い
- 早すぎる抽象化を避ける (= 1 機種で動かしてから汎用化を検討)
- Vessel 汎用化フェーズで関数レベルの共通化は別途検討する

UI が扱う入力 / 出力:
- 入力: 元顔画像 1 枚 (= idle face として扱う) + mode 選択
- 出力 (matrix mode): 90 枚の組み合わせ画像
- 出力 (layered mode): 14 個のパーツ画像 (face × 6 + eyes × 3 + mouth × 5)

**段階的生成フロー (コスト最適化)**:

90 枚または 14 枚を一気に生成すると、品質に納得できなかった場合に無駄な API コストが発生する。これを避けるため、生成は 2 段階に分ける:

1. **Step 1: 表情差分 5 種を先行生成 + レビュー**
   - 元顔 = idle として扱い、残り 5 種 (happy / thinking / sad / surprised / embarrassed) のみを生成
   - ユーザーがプレビューを見て **OK (続行) / NG (キャンセル)** を選択
   - NG の場合はここで終了、後続生成のコストを払わない
2. **Step 2: OK なら本生成**
   - matrix mode: 6 表情 × 目 3 × 口 5 = 90 枚を一括生成 (Step 1 の 6 表情を base として再利用)
   - layered mode: 目 3 + 口 5 = 8 パーツを生成 (Step 1 の表情 6 種と合わせて 14 個揃う)

将来拡張の余地として「Step 1 のレビュー時に気に入らない表情だけ再生成」できる UI に拡張可能な構造にしておく (= 1 個ずつの再生成 API を内部に持つ、最初の UI は全体 OK/NG のみで露出)。

画像生成 backend は SAIVerse 既存の `image_generator` ツール (`nano_banana_2` / `nano_banana_pro` / `gpt_image_1_5` / `gpt_image_2` / `grok_imagine` 等の backend 切替を内部でサポート) を流用する。具体的にどの backend を使うかは UI から選択可能にする。

## 不変条件

1. avatar art は WiFi 経由で動的に切り替えられる (firmware 焼き直し不要)
2. 90 枚 matrix mode と 14 シンボル layered mode はどちらも単一の avatar セット metadata schema で表現できる
3. upstream stackchan-mcp の既存 14 シンボル API (set_avatar / set_eyes / set_mouth) は非破壊で残す。layered mode として動く
4. ペルソナ別 avatar の永続化は SAIVerse 側 (addon storage) で扱う。stackchan-mcp 本流にはペルソナという概念を漏らさない
5. avatar セット転送は再実行しても安全 (冪等)。「現在ロード中のセット」と「これからロードするセット」のハッシュが一致したらスキップして良い
6. avatar セットの転送中に表情切替コマンドが来た場合、転送完了まで待つ (= 中途半端な描画を出さない)
7. matrix mode 90 枚 / layered mode 14 枚は完全なセット。一部欠けは許容しない (= デフォルトフォールバックを decoder 内に持たない、欠けは作成時のバリデーションで弾く)

## 設計

### A. avatar セット metadata schema

avatar セットは zip / tar アーカイブとして addon storage に保持する。アーカイブ内 `manifest.json`:

```json
{
  "version": 1,
  "name": "air-default",
  "mode": "matrix",
  "format": "png",
  "resolution": [160, 120],
  "checksum": "sha256:...",
  "symbols": {
    "idle_open_closed": "img/idle_open_closed.png",
    "idle_open_half":   "img/idle_open_half.png",
    "...": "..."
  }
}
```

- `mode`: `"layered"` または `"matrix"`
- `format`: `"rgb565"` (raw) または `"png"`。PNG は ESP32 側で decode して PSRAM に展開
- `symbols`: ファイル名規約
  - layered: `face_<name>` (6 個) + `eyes_<state>` (3 個) + `mouth_<shape>` (5 個) = 14 エントリ
  - matrix: `<face>_<eyes>_<mouth>` (90 エントリ)

セット転送時、SAIVerse は manifest を読んで gateway 経由で push する。

### B. firmware 側拡張

stackchan-mcp の firmware fork で以下を実装。

#### B-0. 既存実装の活用と並存構造

`feature/dynamic-avatar-set` ブランチ作成 (2026-05-14) 後に確認したところ、stackchan-mcp の firmware には既に下記が用意されていた:

- `avatar_images.{cc,h}`: 1×1 黒ピクセル placeholder の static const tables (upstream 現状)
- `avatar_images.local.{cc,h}`: CMakeLists.txt で `if(EXISTS ${STACKCHAN_LOCAL_AVATAR_CC})` により上書き可能な local override 機構
- `firmware/scripts/avatar_convert/convert_avatars.py`: PIL で PNG を読み込んで 160×120 RGB565 に downscale + LVGL C 配列を吐く事前変換スクリプト
- `CONFIG_LV_USE_PNG` / `BMP` / `GIF` 全部 unset (= LVGL の runtime decoder は無効)、OTA partition は ~3.9 MB

つまり upstream の想定は「ビルド前に PNG → RGB565 変換 → 静的に焼き込む」フローで、`avatar_images.local.cc` で差し替える既存ユーザーが居る可能性がある。我々の動的セット転送はこれと並存させる:

| 層 | 何 | 何のため | 既存維持 |
|---|---|---|---|
| 1. placeholder | `avatar_images.cc` の 1×1 黒ピクセル | 起動時の保険、AvatarSet 未ロード時の表示 | はい |
| 2. local static override | `avatar_images.local.{cc,h}` (CMake で差し替え) | 静的 art を焼きたいユーザー向け、firmware 焼き直し前提 | はい |
| 3. dynamic avatar set | 新規 `AvatarSet` クラス (本書の B-1〜B-3) | 動的にロードされる PSRAM 上の art セット、ペルソナ別 / multi-character 対応 | (新規) |

`StackChanBoard::AvatarImageFor(face)` は、AvatarSet がロード済みであれば AvatarSet の lookup を返し、未ロードであれば既存の static const table (= placeholder or local override) を返す形に書き換える。これにより:

- upstream の現行ユーザー (静的 art 派) は何も壊れない (load_avatar_set を呼ばなければ static 経路のまま)
- SAIVerse のような動的ユーザーは load_avatar_set で AvatarSet を埋めて、表情遷移が AvatarSet 経由になる

format に関しては firmware は **raw RGB565 のみ** をサポートする。CONFIG_LV_USE_PNG が unset である理由 (= OTA partition 圧迫を避ける、decoder 追加で flash サイズが膨らむ) を尊重し、PNG → RGB565 変換は gateway 側で行う (`convert_avatars.py` のロジックを gateway に取り込む)。

#### B-1. avatar セットローダ

転送経路は **HTTP fetch** (案 A、§C 参照)。device → gateway 方向の HTTP GET で raw RGB565 payload を受け取る。既存音声 WS とは独立した経路を取ることで、音声経路 (= PR1/2/3) への影響を絶対にゼロにする。

経路:
1. gateway から `avatar_set_fetch` WS message を受信 (URL / token / mode / checksum / expected_size を含む)
2. device 側で ESP-IDF http_client で HTTP GET、`Authorization: Bearer <token>` ヘッダ付き
3. chunked transfer で受信しながら PSRAM 上の staging buffer に書き込む
4. 受信完了後 SHA256 検証
5. `AvatarSet::Load(mode, buffer, size)` を呼んで lv_image_dsc_t テーブルを構築
6. 旧 set buffer は AvatarSet::Load 内で解放される (= 新 buffer 確保後の swap)
7. `avatar_set_loaded` WS message を gateway に返す (ok/error/checksum)

`AvatarSet` クラス本体は `firmware/main/boards/stackchan/avatar_set.{h,cc}` に実装済み (2026-05-14)。HTTP fetch + WS message handling は別途 `protocols/websocket_protocol.cc` 拡張 + 新規 `avatar_set_fetcher.{cc,h}` 等で実装する。

#### B-2. mode 別描画ロジック

`StackChanBoard::SetAvatarExpression(face, eyes, mouth)`:

- mode == layered:
  - `lv_img_set_src(face_obj, &face_table[face])`
  - `lv_img_set_src(eyes_obj, &eyes_table[eyes])`
  - `lv_img_set_src(mouth_obj, &mouth_table[mouth])`
- mode == matrix:
  - `idx = face * 15 + eyes * 5 + mouth`
  - `lv_img_set_src(full_obj, &matrix_table[idx])`

現在の `(face, eyes, mouth)` 状態を内部で保持し、変化があれば再描画。

#### B-3. PSRAM 容量管理

- 8 MB PSRAM の使用上限を 5 MB と定める (xiaozhi-esp32 base の他用途と共存)
- matrix mode 1 MB (PNG) + layered mode 130 KB (PNG) のどちらも余裕
- 容量超過時は load_avatar_set がエラーを返す (= addon 側で警告表示)

### C. gateway 側 MCP tool 拡張 + 転送プロトコル

転送経路は **HTTP fetch** (案 A、2026-05-14 確定)。既存音声 WS (= PR1/2/3) と分離するため、既存の `capture_server.py` HTTP server に avatar セット配信 endpoint を追加し、device 側は WS notify を受けてから HTTP GET で取得する。OTA (`firmware/main/ota.cc`) と同じパターン。

#### C-1. `load_avatar_set` MCP tool

```python
@tool
async def load_avatar_set(
    archive_path: str,          # gateway-local path to a raw RGB565 file
    mode: str,                  # "layered" or "matrix"
    timeout: float = 60.0,
) -> dict:
    """avatar セットを ESP32 にロードする。

    1. archive_path のファイルを raw RGB565 として読み、サイズと mode を検証
    2. payload を gateway HTTP server に staging (one-time URL + bearer token + SHA256)
    3. ESP32 に WS で fetch 指示を送信 (type=avatar_set_fetch)
    4. ESP32 が HTTP GET で取得 → SHA256 検証 → AvatarSet::Load
    5. ESP32 から WS 完了通知 (type=avatar_set_loaded) を待つ
    6. 結果を返す

    Returns:
        {"ok": bool, "checksum": str, "bytes_transferred": int,
         "error": str | None}
    """
```

引数を bytes ではなくファイルパスで受ける理由:

- MCP の I/O は JSON ベースで、 大きな bytes は base64 等で膨らむ。 数 MB の RGB565 を base64 化すると ~33% 増 (matrix で ~4.4 MB) で MCP transport の負荷が無視できない
- gateway は subprocess として addon と同居するので、 ローカルファイルシステム経由がもっとも素直 (= addon が tempfile に書き出して archive_path を渡す)
- gateway 側で `convert_avatars.py` 同等の PNG → RGB565 変換を **行わない** 方針 (= addon 側で完了させる)。 これにより stackchan-mcp 本流に Pillow 等の重い依存を持ち込まずに済み、 upstream PR の受け入れ性が高まる

挙動:

- size 検証 (`mode=layered` なら 537,600 bytes、`mode=matrix` なら 3,456,000 bytes)。 不一致なら fetch せずエラー
- SHA256 を計算して staging
- 既存 set と checksum 一致なら fetch スキップして即 ok を返す (= 再実行しても安全 / 冪等、 不変条件 #5)。 ※ 現状の skeleton 実装はこの最適化を含まず、 都度 fetch する。 follow-up で対応

#### C-2. HTTP staging endpoint

既存 `gateway/stackchan_mcp/capture_server.py` を拡張:

- `GET /avatar_set/{short_id}` を追加
- `Authorization: Bearer <one-time token>` を検証
- raw RGB565 bytes を `Content-Type: application/octet-stream` で返す (chunked transfer encoding)
- 一度取得されたら staging を破棄 (or 短時間 TTL で GC)
- 認証 token は load_avatar_set 呼び出しごとに gateway が runtime 生成 (= 新規 env var は不要)

#### C-3. WS 通知プロトコル

**gateway → device (avatar_set_fetch)** — 既存 WS text frame で送信:

```json
{
  "type": "avatar_set_fetch",
  "url": "http://<vision_host>:<port>/avatar_set/<short_id>",
  "token": "<one-time bearer>",
  "mode": "layered",
  "checksum": "sha256:abcd1234...",
  "expected_size": 537600
}
```

**device → gateway (avatar_set_loaded)** — 既存 WS text frame で送信:

```json
{
  "type": "avatar_set_loaded",
  "checksum": "sha256:abcd1234...",
  "ok": true,
  "error": null
}
```

エラー時の挙動:

- HTTP fetch 失敗 → device は旧 set を保持、`{ok: false, error: "fetch_failed: ..."}`
- checksum mismatch → 旧 set を保持、`{ok: false, error: "checksum_mismatch"}`
- PSRAM allocate 失敗 → 旧 set を保持、`{ok: false, error: "psram_oom"}`
- fetch 中の WS 切断 → fetch を中断、device 側で in-progress 状態をクリア、再度 `avatar_set_fetch` が来れば再試行

#### C-4. 転送中の表情切替の扱い (不変条件 #6)

device 側で fetch in-progress 中は `SetAvatarExpression` 系の呼び出しを保留:

- fetch 中に届いた face / eyes / mouth 変更は最後の 1 個だけ pending として保持
- fetch 成功時: `AvatarSet::Load` 後に pending の状態を新 set で apply
- fetch 失敗時: pending の状態を旧 set で apply (= 新 set が乗らなかったので旧 set のまま)

これにより、転送中に「中途半端な描画」が表示されることがない。

#### C-5. `set_avatar` 等の既存 tool は維持

- layered / matrix どちらの mode でも `set_avatar(face=...)` は同じインターフェース
- device 側 (stackchan.cc) で AvatarSet の `mode()` を見て B-2 のロジックに振り分け
- AvatarSet 未ロード時は既存 static const table (= placeholder or local override) を参照する fallback 経路を維持
- 既存 stackchan-mcp ユーザーは破壊的変更を受けない

### D. SAIVerse addon 側

saiverse-stackchan-addon に以下を実装:

#### D-1. avatar セット永続化

- addon storage に `avatar_sets/<persona_id>/<set_name>/` でアーカイブと manifest を保持
- ペルソナ憑依時 (= Vessel Building 入室時) に該当ペルソナの avatar セットを load
- 同じセットを連続 load する場合は checksum 比較でスキップ

#### D-2. ペルソナ憑依時の自動ロード

- `OccupancyManager.on_persona_entered(building_id, persona_id)` フックで avatar セット選択
- Vessel Building の `physical_vessel_id` がセットされていて、当該ペルソナに avatar セットが定義されていれば load

#### D-3. UI 構造

addon の `ui/Panel.tsx` (= AddonManagerModal の AddonCard 内に動的読み込みされる管理画面) に「Avatar 制作」 ボタンを追加。 押すと専用 modal が開き、 modal 内で 6 段階の段階順 UI (= 段階バー + 戻る/進む) を進める。 Panel の既存セクション (= Stack-chan ペアリング管理) とは分離し、 Panel 本体の巨大化を避ける。

modal 内 UI 構成:

- **ヘッダ**: ペルソナ選択 + セット名入力 + mode 選択 (layered / matrix) + 共通プロンプト編集 (= セット単位、 D-5 参照)
- **段階バー**: ① 元顔 / ② 表情差分 5 種 / ③ 目・口差分 / ④ トリミング / ⑤ リサイズ + 変換 / ⑥ 転送。 段階間は「戻る」 「次へ」 で移動、 完了済み段階はクリックで再訪可能
- **段階本体**: 段階ごとに「生成 / アップロード / 既存ファイル利用」 をラジオで選択、 入力欄が切り替わる
- **連続実行ボタン**: ④⑤⑥ は途中で人間判断が要らないので「最後まで実行」 ボタンで自動チェーン
- **zip / フォルダ直接投入**: 段階バーで「④から開始」 を選んで zip / フォルダパスを指定。 中身を WIP の `04_trimmed/` 相当に展開してから ④ 以降を実行 (= D-7 参照)
- **バリエーション一覧**: modal 内に「保存済みセット」 タブを置き、 ペルソナの全セット (= 衣装違い / 髪型違い) を並べる。 各セットを「開く / 削除 / WIP のみ削除 / アクティブにする」 できる (= D-8 参照)

#### D-4. 各段階の仕様

**① 元顔生成** (= idle face base):

- 入力経路: (a) 生成: 自由文プロンプト + オプションで参照画像 / (b) 任意画像アップロード / (c) 既存セットから流用
- 生成プロンプトは「共通プロンプト + 段階別追加自由文 (例: 『正面顔、 中立表情、 明るい背景』)」 を連結して image_generator backend に渡す
- 出力: 1 枚の PNG、 WIP `01_face/face.png` に保存
- 並列度: 1 (= 1 枚のみ)

**② 表情差分 5 種生成** (= happy / thinking / sad / surprised / embarrassed):

- 入力経路: (a) 生成: ①の元顔を参照画像に、 表情ごとの追加自由文を上乗せ / (b) 任意画像 5 枚アップロード / (c) 既存セット流用
- 生成プロンプトは「共通プロンプト + 表情別追加自由文 (= ユーザー編集可能、 初期値はテンプレ提供)」 を image_generator の `input_images=[01_face/face.png]` と組み合わせ
- 出力: 5 枚の PNG、 WIP `02_expressions/{happy,thinking,sad,surprised,embarrassed}.png` に保存
- 並列度: 5 (= 同時並列、 rate limit に応じて調整可能)
- **単発再生成 UI**: 5 枚プレビューに各画像の「再生成」 ボタン、 押すと該当 1 枚を追加自由文編集して再生成
- **完了判定**: 5 枚すべてユーザー確認済みで「③へ進む」 が活性化 (= ②で固めてから ③ に進むことを保証、 ②画像を base にする ③ の派生生成が無駄にならない依存方向の保護)

**③ 目・口差分生成** (matrix mode = 84 枚、 layered mode = 8 パーツ):

matrix mode の場合:

- 入力: ②の各表情画像 6 枚 (idle 含む) を base に、 目 3 種 (open / half / closed) × 口 5 種 (closed / half / open / e / u) の組み合わせ 15 通りを派生生成
- 各表情 base × 15 = 90 枚、 base 自身 (eyes=open, mouth=closed) は ②の表情画像と同じなので 14 枚 × 6 = 84 枚を新規生成
- 生成プロンプト: 「共通プロンプト + 表情別追加自由文 + 目状態 + 口状態」、 image_generator の `input_images=[表情 base]` で参照
- **口の半開き 2 段戦略**:
  1. 1 段目 (default): プロンプトに「わずかに唇と唇が離れている、 閉じ画像と開き画像の中間補完として使える画像」 と明示
  2. 厳しければ 2 段目 (fallback): 開き画像 (mouth=open) を先に生成しておき、 半開き生成時に閉じ画像 + 開き画像の両方を `input_images` に渡す
- 並列度: 5-10 (= rate limit と cost を考慮、 設定可能)
- 出力: WIP `03_matrix/{face}_{eyes}_{mouth}.png` に 84 枚保存

layered mode の場合:

- 入力: ①の元顔を base に、 目 3 種 + 口 5 種 = 8 パーツを生成
- 出力: WIP `03_layered/{eyes_<state>, mouth_<shape>}.png` の 8 枚 (face 6 枚は ②から流用)

**単発再生成 UI**: 90 枚 (matrix) / 14 枚 (layered) のプレビューに各画像の「再生成」 ボタン (= D-6 参照)

**④ 一括トリミング**:

- WIP `02_expressions/` + `03_matrix/` (または `03_layered/`) の全画像に対して、 共通のトリミング範囲を適用
- UI: 1 枚をプレビューに表示、 範囲を矩形指定 (= 中央 4:3 = 160:120 比率のプリセット + 微調整スライダ)
- 適用: 全画像に同じ範囲を一律適用 (= 表情遷移で顔がズレないため、 1 枚ずつ微調整は提供しない)
- 出力: WIP `04_trimmed/` に同名で保存
- zip 直接投入経路: 外部から提供された画像 zip / フォルダを `04_trimmed/` の場所に展開すれば、 ⑤⑥ から開始可能 (= D-7 参照)

**⑤ リサイズ + RGB565 変換**:

- WIP `04_trimmed/` の全画像を 160×120 にリサイズ + RGB565 little-endian raw bytes に変換 (= 既存 `firmware/scripts/avatar_convert/convert_avatars.py` のロジックを addon backend に取り込む)
- 1 枚あたり 160 × 120 × 2 bytes = 38,400 bytes
- 連結: matrix mode は 90 枚を `face_index * 15 + eyes_index * 5 + mouth_index` 順で連結 (= firmware 側 `AvatarSet::GetMatrix` の lookup と一致)、 layered mode は face 6 + eyes 3 + mouth 5 を所定順で連結
- 出力: `<set_dir>/avatar.bin` (= 確定品、 既存 schema)、 `<set_dir>/manifest.json` を同時生成 (= `{"mode": ..., "checksum": "sha256:..."}` + 任意 tag フィールド = D-8 参照)
- WIP は ⑤後も保持 (= 削除しない、 再変換 / 後段失敗時の再実行 / 衣装違いセット派生の base として活用)

**⑥ Stack-chan 転送**:

- 既存 `avatar_loader.py` の `_call_load_avatar_set(archive_path=<set_dir>/avatar.bin, mode=<manifest.mode>)` を流用
- 結果が ok なら完了、 エラー時は modal にエラー表示

#### D-5. 共通プロンプト構造

セット単位で「共通プロンプト」 を 1 個保持し、 各段階 / 各画像の生成プロンプトはこれに「段階別追加自由文」 を連結する二層構造。

理由:

- ペルソナの基本キャラ性 (= 顔立ち / 髪色 / 服装) はセット内全画像で共通させたい (= 表情切替時の見た目一貫性を保つ)
- 衣装違い / 髪型違いで別セットを作る場合、 共通プロンプトはセットごとに変えられる (例: 「赤い着物」 / 「ショートヘア」)

保存先: `wip/metadata.json` 内に `common_prompt` + 各段階の `extra_prompts: {stage_id: {target: extra_text}}` を持つ。 ユーザー編集可能。

初期値テンプレ (= addon 同梱):

- 共通プロンプト: ペルソナの DEFAULT_PROMPT (= persona 設定の見た目記述部分) を抽出した雛形
- 各表情の追加自由文: 表情別テンプレ (例: happy = "smiling, eyes slightly narrowed, corners of mouth raised")
- 目・口の追加自由文: 状態別テンプレ (例: mouth_half = "lips slightly parted, halfway between closed and open ...")

#### D-6. 単発再生成

② 段階完了時 (= 5 枚揃った時) と ③ 段階完了時 (= 84 枚 / 8 パーツ揃った時、 ④ 前) の 2 段階で発火。 各画像プレビューに「再生成」 ボタン、 押すと:

- 該当画像の追加自由文を編集可能な小 modal が出る (= 共通プロンプトは編集対象外、 追加自由文だけ変える)
- 「再生成実行」 で image_generator 単発呼び出し → 完了後にプレビューを差し替え

②で再生成して固めてから ③ に進む設計により、 ② の画像を base にする ③ の生成が無駄にならない。 ③ の単発再生成は ④ に進む前にやれば、 ④⑤⑥ のチェーンが古い画像基準で進むのを防げる。

#### D-7. WIP 永続化

addon storage の構造:

```
~/.saiverse/addons/saiverse-stackchan-addon/avatar_sets/
└── <persona_id>/
    └── <set_name>/
        ├── manifest.json          ← 確定品 (load_avatar_set 用、 既存 schema)
        ├── avatar.bin             ← 確定品 (RGB565 raw 連結、 既存 schema)
        └── wip/
            ├── metadata.json      ← 進捗状態 + 共通プロンプト + 各段階の追加自由文
            ├── 01_face/face.png
            ├── 02_expressions/{happy,thinking,sad,surprised,embarrassed}.png
            ├── 03_matrix/{face}_{eyes}_{mouth}.png         (matrix mode)
            │   または 03_layered/{eyes_<s>, mouth_<m>}.png  (layered mode)
            └── 04_trimmed/{③ と同構造}
```

`wip/metadata.json` の内容例:

```json
{
  "version": 1,
  "mode": "matrix",
  "common_prompt": "...",
  "extra_prompts": {
    "01_face": {"face": "..."},
    "02_expressions": {"happy": "...", "thinking": "...", "sad": "...", "surprised": "...", "embarrassed": "..."},
    "03_matrix": {"happy_open_closed": "...", "happy_open_half": "...", "...": "..."}
  },
  "trim_rect": {"x": 0, "y": 0, "width": 1024, "height": 768},
  "completed_stages": ["01_face", "02_expressions"],
  "current_stage": "03_matrix"
}
```

- 中断時 (= modal を閉じた / セッション切れ) でも `wip/` を読めば再開可能
- ⑤ で確定品を書き出した後も `wip/` を保持 (= ④ や ⑤⑥ の再実行 / 後で衣装違いを派生したい時の base として活用)
- WIP の削除はバリエーション一覧 UI 側に「WIP のみ削除」 「セットごと削除」 ボタンを置く
- ユーザー命名 + 削除 UI で容量管理してもらう前提 (= 中間 PNG × 90 枚 × バリエ数 = 数十 MB / セット 程度の規模)

#### D-8. 複数バリエーション保持 + 拡張余地

セット名 (= `<set_name>`) をユーザー命名で複数並列保持。 既存 `avatar_loader.py` の `find_persona_set` は既に `set_name` 引数を受け取る構造になっているが、 `on_persona_entered_building` ハンドラは `DEFAULT_SET_NAME="default"` 固定で呼んでいる。 複数バリエーション対応には:

- AddonConfig もしくは avatar_sets 配下に「ペルソナ別アクティブセット名」 を保持する仕組みを追加 (例: `<persona_id>/_active.json = {"set_name": "..."}`、 もしくは AddonConfig の `active_avatar_sets: {persona_id: set_name}`)
- `on_persona_entered_building` がアクティブセット名を引いて `find_persona_set(persona_id, active_set_name)` を呼ぶ
- バリエーション一覧 UI から「このセットをアクティブにする」 ボタンで切り替え

manifest.json に自由 tag フィールドを追加 (= 拡張余地):

```json
{
  "mode": "matrix",
  "checksum": "sha256:...",
  "tags": ["yukata", "long-hair", "blushing"]
}
```

- tags はユーザー命名の自由文字列リスト
- 将来「ペルソナの State (= 気分 / 状況 / 服装) に応じて動的にセット選択」 機能を追加する時、 tags を condition として使う想定
- Phase 4.5-d 射程外、 schema に余地だけ残す

### E. upstream PR ストーリー + デフォルト art の依頼

stackchan-mcp 本流への PR を 2 段階に分けて出す:

#### E-1. PR-A: 動的 avatar セット転送機構

- firmware 側の avatar セットローダ + PSRAM テーブル管理
- gateway 側の load_avatar_set MCP tool
- 既存 set_avatar / set_eyes / set_mouth との互換維持
- 既存 14 シンボル方式 = layered mode のサブセットとして動く構造で書く

#### E-2. PR-B: matrix mode 対応

- mode 切替対応、matrix mode 描画ロジック
- PR-A の延長として位置づける

#### デフォルト art は upstream メンテナに依頼

`avatar_images.cc` の placeholder TODO を埋める「ｽﾀｯｸﾁｬﾝ標準キャラの layered mode 1 セット (14 個)」は、文字通り stackchan-mcp の **「顔」** になるリソース。これを我々 (SAIVerse 側) が作って PR するのは越権で、デフォルトキャラのデザイン判断は upstream メンテナ (= 如月もちさん) が握るべき領域。

我々のスタンス:

- PR-A / PR-B で「動的 avatar セット転送機構 + 2 モード対応」のインフラだけを upstream に届ける
- デフォルト art については「PR-A/B で導入される avatar セット形式 (layered mode の manifest schema) に沿った art を作っていただければ、placeholder TODO が解決します」と如月もちさんに伝える形にする
- SAIVerse のユーザー体験としては独自 avatar (= addon の画像生成パイプラインで作るペルソナ別 avatar) があれば成立するので、デフォルト art の completion はクリティカルパス上にない

## Phase 分割

### Phase 4.5-a: firmware 拡張

- stackchan-mcp firmware fork (既存の `temp/stackchan-mcp` を流用、新ブランチ `feature/dynamic-avatar-set`)
- avatar セットローダ + PSRAM テーブル管理
- mode 別描画ロジック (layered / matrix 両対応)
- 既存 set_avatar / set_eyes / set_mouth の挙動を新ロジック上に再構築
- 実機検証: layered mode のテストセット (= placeholder データを実 art に置き換えた最小セット) で表情切替が成立すること

### Phase 4.5-b: gateway MCP tool 拡張

- gateway fork (firmware と同じリポジトリ内)
- load_avatar_set MCP tool 実装
- 転送プロトコル (chunked WS binary)
- 進捗 push 機構
- 実機検証: SAIVerse の MCP client から load_avatar_set を呼んで実機にセットが乗ること

### Phase 4.5-c: addon storage + ペルソナ別 avatar 永続化

- addon storage schema (avatar_sets テーブル / ファイル構造)
- ペルソナ憑依フック (OccupancyManager イベント購読)
- 同セット連続 load のスキップ判定
- 実機検証: 2 ペルソナを交互に憑依させて avatar セットが切り替わること

### Phase 4.5-d: 画像生成 UI (段階的生成フロー)

実装を 5 ステップに分割。 各ステップ完了時点で実機検証可能な単位にする。

**4.5-d-1: addon backend (WIP 永続化 + REST API)**

- `expansion_data/saiverse-stackchan-addon/avatar_pipeline.py` を新規追加
- WIP storage schema 実装 (= D-7、 `<set_dir>/wip/metadata.json` + 各段階のファイル配置)
- REST API endpoint:
  - `GET /avatar_sets/<persona_id>` (バリエーション一覧)
  - `POST /avatar_sets/<persona_id>/<set_name>` (新規セット作成)
  - `GET /avatar_sets/<persona_id>/<set_name>` (WIP 含む状態取得)
  - `DELETE /avatar_sets/<persona_id>/<set_name>` (セット削除、 query で WIP のみ削除指定可)
  - `POST /avatar_sets/<persona_id>/<set_name>/stages/<stage_id>` (段階別実行)
  - `POST /avatar_sets/<persona_id>/<set_name>/stages/<stage_id>/regenerate` (単発再生成)
  - `POST /avatar_sets/<persona_id>/active` (アクティブセット切替)
- 検証: API 単体で WIP の生成 / 取得 / 削除がラウンドトリップで成立

**4.5-d-2: 段階 ①②③ の画像生成**

- avatar_pipeline.py に各段階の生成関数を実装 (= 共通プロンプト + 段階別追加自由文の連結ロジック)
- image_generator backend の並列呼び出し (= `asyncio.gather` + `Semaphore` で並列度制御、 設定可能)
- 単発再生成 API
- 口の半開き 2 段戦略 (= default プロンプト → fallback で開き画像参照)
- 初期値テンプレ (= 共通プロンプト雛形 + 表情別 / 状態別の追加自由文テンプレ) を addon 同梱
- 検証: ペルソナ 1 体に対して ①→②→③ を end-to-end で実行、 90 枚 (matrix) または 14 個 (layered) が WIP に揃うこと

**4.5-d-3: 段階 ④⑤⑥ (トリミング / 変換 / 転送)**

- ④ 一括トリミング (= Pillow で範囲指定 crop、 全画像一律)
- ⑤ リサイズ + RGB565 変換 (= 既存 `convert_avatars.py` ロジック取り込み、 avatar.bin 連結 + manifest.json 生成 + sha256 計算)
- ⑥ load_avatar_set 呼び出し (= 既存 `avatar_loader.py` の `_call_load_avatar_set` を流用)
- 検証: 4.5-d-2 で揃えた WIP から ④→⑤→⑥ を実行、 ESP32 LCD に独自顔が表示されること

**4.5-d-4: UI 統合 (Panel から専用 modal)**

- `ui/Panel.tsx` に「Avatar 制作」 ボタン追加
- 新規 `ui/AvatarPipelineModal.tsx` (= 段階バー + 戻る/進む + 各段階の入力 UI + プレビュー + 単発再生成 UI + 「最後まで実行」 ボタン)
- 共通プロンプト編集 UI + 各段階の追加自由文編集 UI
- バリエーション一覧 タブ (= ペルソナの全セット表示 + 開く / 削除 / WIP のみ削除 / アクティブにする)
- 検証: UI から操作のみで 4.5-d-2 / 4.5-d-3 のフローが完走できること

**4.5-d-5: zip 直接投入 + アクティブセット切替**

- zip / フォルダパス指定で `04_trimmed/` に展開する経路 (= 「④から開始」)
- 展開時の構造バリデーション (= 必要枚数 + ファイル名規約)
- `avatar_loader.py` 側にアクティブセット名引きロジック追加 (= D-8 参照、 `_active.json` または AddonConfig 経由)
- バリエーション一覧 UI からアクティブ切替 + ペルソナ憑依時に切替後セットがロードされる連動確認
- 検証: 同ペルソナに 2 バリエーション作成 → アクティブ切替 → Vessel 入室で別の顔が表示されること。 加えて完成画像 zip を ④ から投入 → ⑥ まで通って LCD 表示できること

### Phase 4.5-e: upstream PR + デフォルト art 依頼

- PR-A (動的 avatar セット転送機構) を stackchan-mcp 本流に提出
- PR-B (matrix mode 対応) を PR-A merge 後または並行で提出
- 如月もちさんに「PR-A/B で導入される avatar セット形式に沿ったデフォルト art を作っていただければ placeholder TODO が解決」と伝える (= デフォルト art は upstream メンテナの作業として位置づける)
- merge を待つ間は SAIVerse fork (`temp/stackchan-mcp`) を `mcp_servers.json` で参照

完了後、Phase 5 (Avatar 感情連動) と Phase 6 (口パク) の前提が成立する。

## Phase 4.5-d 実装の確定仕様 (2026-05-17 追補)

Phase 4.5-d-1 〜 4.5-d-5 の実装を進める過程で、 まはー の実機検証で確定 / 改訂した事項を以下に集約する。 元の D-3 〜 D-8 / Phase 分割の方針は維持しつつ、 細部はここで明示する。

### A. デフォルト backend = `gpt_image_2` quality `low`

実機検証で gpt-image-2 が `quality="low"` でも目パチ口パク用途で十分な品質、 1 枚 約 ¥2、 SAIVerse ユーザーは OpenAI key 持ってる前提が多いと判断。 default は `image_model="gpt_image_2"` / `image_quality="low"` で確定。 Debug フラグで `nano_banana_2` / `pro` / `gpt_image_1_5` / `grok_imagine` に切替可能。

### B. ③ プロンプト構築の最終仕様

複数の事故 (= 2 枚並び生成 / アクセサリが勝手に追加 / happy で half が open より開く / 目閉じが意図せず発生) を経て、 ③ のプロンプト構築は以下に確定:

1. **`constraint` 文 (= 必ず prepend、 `metadata.extra_prompts["03_constraint"]["all"]` で上書き可)**:

   > 参照画像をもとに、 瞬き・口パクアニメーションをさせるための差分画像制作である。 構図・ポーズ・表す感情・服装などは一切変えないこと。 さらに、 目と口のうち以下に指定がある側のみを指定に合わせて変更し、 指定がない側 (目または口) は参照画像から完全にそのままにすること。

   「表す感情」 を維持要素に追加 (= ②長文表情テンプレと「mouth open」 が矛盾する事故防止)、 「指定がない側は参照画像から完全にそのまま」 を明示 (= eyes=open 等で目プロンプト省略時に AI が目を変えてしまう事故防止)。

2. **common_prompt は ③ で default OFF** (= `metadata.apply_common_prompt_to_stage3 = False`)。 ③ は目・口差分だけが目的、 共通プロンプトの外見記述 (アクセサリ等) が差分で勝手に追加される事故を防ぐ。 Debug toggle で ON 可能。

3. **face 記述は端的化** (= `_stage3_face_label(face)`: `"sad expression"` / `"happy expression"` 等、 idle は `"neutral expression"`)。 ②の長文テンプレ (= 「Sad expression, downcast eyes, slight frown, lips drawn together」 等) は ③ に持ち込まない。

4. **eyes=open / mouth=closed のセル → 該当プロンプト省略**。 参照画像と同じ状態に「触る指示」 を一切渡さない。

5. **eyes != "open" のセルに `eye_modify_hint` (= default テンプレ「参照画像はこの表情における目の最大開き状態である。 そこから目の開きを減少させて指定の状態にすること」) を追加**。 happy 等で half が open より開く事故を防ぐ。

6. **layered の eyes=open / mouth=closed は generate せず ① face.png を copy で対応** (= matrix の base copy と同じ発想)。

### C. ②③ の単発実行 + face_filter + skip_existing

- `params.only_target` で 1 target だけ生成 (= ②②③ 共通、 まはー が「単発で試す」 用途)
- `params.face_filter` で同 face の 14 件だけ生成 (= matrix 専用、 内部実行単位)
- `params.skip_existing` で既存 PNG はタスクから除外 (= 失敗後の resume、 金ドブ回避)
- ②③ の base copy (= matrix の `<face>_open_closed`、 layered の `eyes_open` / `mouth_closed`) は generate せず ①face / ②expression を copy

### D. アニメーションプレビュー (= modal トップに常設)

「現状ひとつずつ見てレビュー」 では破綻 frame が分からない問題への対応。 modal トップに `AnimationPreviewSection` を配置:
- **表情 select** (= 6 face)
- **目 mode**: 瞬き ON (= open → half → closed → half → open ループ、 自然な間隔 1.5-4 秒、 各 frame 60-100ms) / 常時 open / 常時 half / 常時 closed
- **口 mode**: 口パク (= open/half/closed ランダム 80-200ms) / 常時 closed / 全ランダム (= e/u 含む 5 種、 wild 検証用)
- **速度** slider 0.25x - 3.0x
- **source 優先順位**: `04_trimmed` (= ④完了済み) > `03_matrix` / `03_layered`
- matrix mode: 1 img の src 切替、 layered mode: face/eyes/mouth の 3 layer overlay (= firmware と同じ重ね方)

### E. ④ トリミング: 視覚的 rect editor + variant 単位

- **`TrimRectVisualEditor`** (= 新規 component): 参照画像 + 半透明シアン rect overlay + 8 ハンドル drag/resize + 4:3 アス比固定 toggle
- drag 中は内部 state、 mouseup で 1 回 commit (= 60Hz HTTP 連射防止 + アス比維持 clamp で画像端で「アス比維持したまま伸び止まる」)
- **trim_rect_overrides の key 意味**:
  - matrix: face name (例: `happy`、 同 face の 15 セルは同 rect で十分)
  - layered: target name (例: `eyes_open`、 14 個別)
- `VariantOverridesSection` で 6 face (matrix) / 14 target (layered) を一覧表示、 各 row 折り畳み式
- ④ trim 時の `params.face_filter` で同 face の 14-15 セルだけ trim 可能 (= 単発調整サイクルを短くする)

### F. ⑥ 自動転送 (= 手動 ⑥ 撤去)

`finalize_avatar_set` の最後で「該当ペルソナが Vessel Building 内にいるか」 を `avatar_loader.is_persona_in_vessel(persona_id)` で判定 → True なら内部で `transfer_avatar_set` を呼ぶ。 in-vessel 状態は `on_persona_entered_building` / `on_persona_exited_building` hook で in-memory に記録。

- Vessel 内ペルソナ: ⑤ 確定で即時転送 (= LCD 反映が即時)
- Vessel 外ペルソナ: 次回入室時に Phase 4.5-c の自動 load で転送

手動 ⑥ ボタンは UI から撤去。 backend `transfer_avatar_set` 関数と `POST /transfer` endpoint は残してある (= 将来「device プレビュー」 機能と組み合わせて再活用予定)。

段階構成は実質 ① → ② → ③ → ④ → ⑤ の 5 段階に変更。 frontend「④⑤ 連続実行」 ボタンで ④ trim + ⑤ finalize + (auto) ⑥ transfer まで一気通貫。

### G. 502 timeout 回避 (= per-target parallel chain)

旧「face 単位 batch」 方式 (= face_filter で 14 件まとめて 1 リクエスト) は 1 リクエスト 5-7 分で Next.js dev server の rewrite proxy timeout に当たり 502 を返す問題があった。 backend は実行を続行するが frontend は「終わった」 と認識。

修正: 「全件実行」 と「強制再生成」 chain を **per-target parallel chunk** に変更:
- 各 target を `regenerate_target` endpoint で 1 件ずつ generate (= 1 リクエスト 25-30 秒、 proxy timeout 圏外)
- 並列度 = `metadata.parallelism` (= default 5)、 chunk 並列で Promise.all、 1 件失敗が他に影響しない
- 84 件 ÷ 並列 5 ≈ 17 batch × 30 秒 = 約 9 分で完走
- 進捗を target 単位で「完了 N/total、 失敗 M (例: target1, target2)」 表示
- chain 中は 5 秒間隔で `fetchInfo()` polling (= 各 target 完了が preview に反映)
- 「強制再生成」 は **face checkbox UI** で対象 face を選んで実行可能 (= 「idle は既に確定したので skip」 用、 まはー要望)

### H. OpenAI billing 例外を 402 で扱い chain 即停止

`openai.BadRequestError` で `code=billing_hard_limit_reached` / `insufficient_quota` / `rate_limit_exceeded` を検出した時は HTTPException 402 (= Payment Required) で返し、 frontend chain が即停止 + dialog 表示。 残り task で同 error 繰り返す無駄を防ぐ。

billing overview URL は `https://platform.openai.com/settings/organization/billing/overview` (= 残高確認 + チャージ + limit 設定が 1 ページで完結、 残高切れ ≠ limit 設定到達のどちらでも対応可)。

### I. ロギング基準 (= memory「ロギングは実装時点で」 を守る)

実装中に「再現してログ追加」 で手戻りが多発したため、 以下を全 endpoint / 全パイプラインで徹底:

- **`_generate_one` 呼び出し前**: model / aspect / quality / refs / prompt 全文を INFO ログ
- **`_generate_one` 例外時**: OpenAI SDK の `status_code` / `code` / `type` / `body` / `response.text` を抽出して ERROR ログ + stack trace
- **api_routes 全 endpoint**: 受信時 INFO (= persona / set / stage / target / params)、 既存 catch (`ValueError` / `FileNotFoundError` / `NotImplementedError`) に WARNING / EXCEPTION 追加、 末尾に generic `except Exception: _unhandled(op, exc)` で詳細 ERROR ログ + 500 + detail 返却
- **`_unhandled()` 共通ヘルパ**: 例外型 / status / code / body / response_text を抽出、 billing 系は 402 で chain abort

### J. cache buster (= サムネ更新)

`AvatarPipelineManager.touch_updated_at(persona_id, set_name)` を追加。 `execute_stage` / `regenerate_target` の `try/finally` の finally 節で touch (= 失敗時にも touch、 「失敗後再表示で古画像が browser cache される」 事故防止)。 frontend は `?t=${metadata.updated_at}` で cache buster URL を組み立てる。

### K. 単発ボタンに inline spinner

modal 上部の busy バーは grid を下方 scroll 中だと視界に入らないので、 各 cell の「再生成」 / 「単発 trim」 等の単発ボタンを `AsyncButton` component で wrap。 click 中はボタン自体が「生成中...」 / 「trim 中...」 + disabled + 緑 highlight に。 押した本人のボタンで即 feedback。

### L. 全件実行 chain の backend lock (= 並列 cost 倍増防止)

`AvatarPipelineManager._set_exec_locks: dict[(persona_id, set_name), Lock]` で同 persona+set の `execute_stage` 並列実行を順次化。 chain 中に proxy timeout で frontend が再送した場合も backend で 1 face ずつ処理される (= OpenAI cost 倍増 + base copy 競合事故の防止)。 `regenerate_target` には適用しない (= per-target chain で並列度 5 を生かすため)。

### M. ① アップロードのアス比は crop 矩形から導出 + ④ rect の比例スケール適用 (2026-06-10)

**事故**: ① で外部画像を 4:3 にトリミングしたのに ②③ が 1:1 で生成された。
原因は 2 段:

1. ① アップロードパネルのアス比セレクト (`targetAspect`) と crop 矩形が別
   state で、 `TrimRectVisualEditor` が lockAspect ON 時に crop 枠を (④ 用の
   ハードコード) 4:3 へ自動補正する一方、 セレクトは推奨値 1:1 のままだった
2. submit はセレクト値をそのまま `target_aspect` として送り、 backend は
   crop 矩形 (4:3) で face.png を保存しつつ `metadata.aspect_ratio="1:1"`
   を記録 → ②③ が 1:1 生成

**設計判断 (= 再発防止の不変条件)**:

- **crop 矩形が single source of truth**。 ユーザーが見て調整した切り出し
  範囲 = 真実で、 セレクトは「crop 枠を refit する入力」 + 「現在の実アス比
  表示」 に格下げ
  - UI: crop 変更のたびに `closestSupportedAspect(w, h)` でセレクト表示を
    同期、 submit も最終 crop から導出した値を送る
  - backend (`upload_face_image`): `crop_rect` 指定時は実寸から
    `closest_supported_aspect` を導出して metadata に保存 (= UI 側の値は
    信用しない 2 重ガード、 食い違えば WARNING ログ)
- **`TrimRectVisualEditor` の lock アス比は prop 化** (`lockAspectRatio`、
  default "4:3")。 ④ は ⑤ の 160×120 出力に合わせ 4:3 のまま、 ① は選択中
  の target アス比を渡す (= ④ 用の 4:3 自動補正が ① で誤発火しない)
- **④ trim rect はピクセル絶対座標をやめ、 「編集時の参照画像サイズ
  (`ref_width`/`ref_height`) 付き座標」** にする。 `_trim_one` は適用先画像の
  サイズが ref と違えば比例スケールして適用
  - 理由: ① 手動アップロード由来の face.png は crop 実寸 (例 851×639)、
    ②③ 生成画像は backend 固定サイズ (例 gpt 4:3 = 1536×1152) でピクセル
    サイズが違う。 同 face の 15 セルに同 rect を絶対座標で当てると、 base
    copy セル (= face.png 由来) だけ切り出し位置がズレる
  - ref 無し rect (= 既存セットの保存値) は従来通り絶対座標で適用
    (後方互換)

## 設計判断の理由

### なぜ動的転送機構を新設するか (固定焼き込みじゃダメか)

SAIVerse の認知モデルでは複数ペルソナが同じ Vessel に憑依する想定 (= persona_cognitive_model.md)。固定焼き込みだと「どのペルソナでも同じ顔」になり、認知モデルの「Vessel Building = 身体」メタファーの説得力が失われる。「ペルソナの顔がない」体験は v0.4 で立てた目標 (intent doc §「最初のリリースで成立させる体験」5番) から見て大きな後退になる。

動的転送機構を作るコストは、firmware に WS binary frame ハンドラ + PSRAM テーブル管理を足す程度。upstream PR で本流に取り込まれれば、他の stackchan-mcp ユーザーにも独自 avatar の道が開ける = upstream への貢献としても価値が大きい。

### なぜ layered / matrix の 2 モードを両方サポートするか

- **layered mode**: upstream stackchan-mcp の既存方式と互換、art リソースが少なくて済む、Phase 6 口パクで部分更新できる利点。シンボリックなキャラデザ (= ｽﾀｯｸﾁｬﾝ標準キャラ) には適している
- **matrix mode**: 画像生成 AI の現実的な能力 (= 元顔 + 表情指示で表情差分を作るのは得意、パーツ分解は苦手) と整合する、写実的 / 高品質 avatar に適している

どちらかに絞ると「既存 stackchan-mcp ユーザーが不満」または「画像生成 AI フローと噛み合わない」のどちらかが残る。両方サポートする設計コストは mode フラグ + 描画分岐だけで小さい。

### なぜ画像生成パイプラインを vessel 汎用基盤にしないか

Vessel ごとに描画特性が大きく違う:
- Stack-chan: 160×120 LCD、表情符号化に向く
- 仮想 2D ペルソナ (将来想定): 高解像度、フルボディ、ポーズ差分も
- 別 robot (将来想定): RGB 7セグ、LED マトリックス等の極端に低解像度な表現

これらを generic な「ペルソナ視覚化セット生成」で扱おうとすると、抽象化が早すぎて Vessel ごとに特殊化が必要な部分が出てくる。早すぎる抽象化を避け、まず Stack-chan 1 機種で動かしてから、共通化できる関数 (例: 画像生成 API 呼び出し / 進捗管理 / プレビュー) を切り出す方が筋がいい。

### なぜ upstream PR を 2 段階に分けて、デフォルト art は依頼にとどめるか

- PR-A (動的セット転送) だけ単独で merge 可能。既存ユーザーへの破壊的変更ゼロ
- PR-B (matrix mode) は PR-A 依存だが、PR-A だけ merge されても layered mode の改善として成立する
- デフォルト art (placeholder TODO の解決) は stackchan-mcp の「顔」になるリソース。デザイン判断は upstream メンテナの領域で、我々が PR で提供するのは越権。我々は形式 (manifest schema + layered mode) だけを整え、art は依頼で渡す

2 段階に分けることで、merge スピードを最大化しつつ、SAIVerse 側は PR-A/B が merge された時点で本流に切り替えられる。デフォルト art の completion は SAIVerse のユーザー体験に対してクリティカルパス上にない (= ペルソナ別 avatar で代替できる) ので、依頼ベースで構わない。

### なぜ画像生成を 2 段階 (Step 1 + Step 2) に分けるか

90 枚を一気に生成して品質に納得できなかった場合、API コストが無駄になる。表情差分 5 種を先行で生成してレビューさせれば、「この元顔から良い差分が作れるか」を最小コストで確認できる。Step 1 で NG ならそこで終了、後続の 84 枚 / 8 パーツの生成コストは払わない。

最初の UI 露出は Step 1 全体の OK/NG のみに絞る理由は、「気に入らない 1 枚だけ再生成」UI の設計負荷が想定以上にかかる可能性があるから (= プレビュー UI 上で個別画像をクリックして再生成 → 差し替え保存 → 結果プレビュー再描画 のフロー)。内部 API は 1 枚再生成に対応する構造にしておき、UI 拡張は実機検証の体感で「もう一段欲しい」と思った時に追加する。

## 関連ドキュメント

- `docs/intent/stackchan_vessel.md` — Vessel 統合本体、§H と Phase 5/6 の前提を本書が再構成する
- `docs/intent/llama_cpp_multimodal_slot_save_fork.md` — fork 運用の前例、同じパターンで stackchan-mcp fork も運用する
- `docs/intent/multimodal_input_pipeline.md` — MediaBuffer 経路、take_photo の戻り値はこちら経由
- `docs/intent/persona_cognitive_model.md` — Vessel = 身体メタファー、ペルソナ別 avatar の動機

## 進捗 (2026-05-14)

### 完了

**Phase 4.5-a (firmware 拡張) — 全工程完了** (= 当初予定の Phase 4.5-a を全て満たす状態):

- AvatarSet 動的セット転送機構 (HTTP fetch + SHA256 + PSRAM Load)
- 全 3 軸 (face / eyes / mouth) を AvatarSet 経由で lookup、 layered mode は upstream Phase 2 と同じ「単一画像表示」、 matrix mode は GetMatrix で合成画像を一発描画
- 表情/口/瞬きの状態を index ベースで追跡 (`current_face_index_` / `current_eyes_index_` / `current_mouth_index_`)、 active_layer_ で「今表示中のレイヤ」を選択
- 不変条件 #6 (fetch 中の保留機構): `avatar_fetch_in_progress_` フラグ + `PendingAvatarState` で、 fetch 中の `set_avatar` / `set_avatar("off")` / `set_mouth` / `set_blink` を pending に記録、 完了後に最後の意図だけ apply。 並行 fetch は `error="fetch_in_progress"` で拒否
- autonomous animation (blink / TTS lipsync / mouth_seq) は fetch 入口で全部 quiesce、 完了後に `ApplyPendingAvatarAfterFetch` 経由で blink_desired_ を見て自然再開

**Phase 4.5-b (gateway 拡張) — skeleton 完了 + 実機疎通済み**: load_avatar_set MCP tool が SAIVerse spell → ESP32 LCD まで通った。 再実行時の冪等性 (checksum 一致時の fetch スキップ) は未実装、 follow-up

実機動作確認できた要素 (2026-05-14 13:00 頃):

- end-to-end: SAIVerse spell → gateway HTTP staging → ESP32 が `avatar_set_fetch` WS notify を受けて HTTP GET → SHA256 検証 → AvatarSet::Load (PSRAM 確保) → avatar_set_loaded WS で応答 → LCD に新画像が描画される
- 初回 idle face (白背景) 表示 → `load_avatar_set` で happy セット転送 → 黄色背景の "face/happy" 画像に切替

主要 commit:

- `stackchan-mcp` (fork: maha0525/stackchan-mcp)
  - `feature/dynamic-avatar-set` (= PR-A/B 出す予定): `2dcfe5a` (AvatarSet + Fetcher scaffold) → `3bd241c` (WS handler) → `e6ff313` (gateway load_avatar_set tool) → `98f34b0` (CI trigger for feature/**+dev/**+dispatch) → `d9a402c` (SendText public) → `a42fe0b` (`%zu` → `%u` fix) → **`f3a988b` (face/eyes/mouth 統合 + matrix mode)** → **`5cd11a6` (fetch 中の表情切替保留機構)**
  - `dev/integration` (= PCM stream + avatar 統合、 実機テスト用、 SAIVerse の mcp_servers.json が参照中): 上記を順次 merge 済み (最新 = `4973f69` merge)
- `SAIVerse` 本体 (`feature/memory-notes-and-organize` ブランチ、 ローカル commit のみ): `37b455c` (intent doc 起草) → `6c89235` (intent doc HTTP fetch refine) → `547ffab` (mcp_client.py で subprocess stderr を session log dir に forward) → `f7fe3cd` (進捗反映 + ハンドオフ)
- `saiverse-stackchan-addon` (= addon repo): `449679a` (Phase 4' A-3-c building_ids 反映 + Phase 4.5 動作確認準備、 mcp_servers.json で git ref を `@dev/integration` に切替 + `scripts/generate_test_avatar_set.py` 追加)

### Phase 4.5-c 完了 (= addon storage + 憑依時自動ロード)

実装した要素:

- 本体 `OccupancyManager.move_entity` から AI 移動成功時に `persona_entered_building` server_hook を dispatch (= `addon_hooks.KNOWN_EVENTS` に追加)
- addon に `avatar_loader.py` 追加。 ハンドラ `on_persona_entered_building` が:
  - AddonConfig の `vessel_building_id` と入室先 building_id を照合、 Vessel Building 以外は早期 return
  - addon storage `avatar_sets/<persona_id>/<set_name>/{avatar.bin, manifest.json}` を解決
  - 直前と同 checksum なら skip (in-memory cache、 SAIVerse 再起動でリセット)
  - 本体 MCP client の `saiverse-stackchan-addon__stackchan` インスタンスに `call_tool("load_avatar_set", ...)` を投げる (= ThreadPoolExecutor の worker thread から `asyncio.run_coroutine_threadsafe` で MCP loop に bridge)
- multi-persona テスト用の seeding スクリプト `scripts/seed_persona_avatar_set.py` を追加 (= `--tint-hue` で persona ごとに HSV 回転して視覚的に区別、 manifest 自動生成)

### Phase 4.5-d 完了 (2026-05-17)

`expansion_data/saiverse-stackchan-addon/` に下記を実装、 frontend 統合 + 実機検証で `air_city_a` ペルソナの avatar セット (matrix mode、 gpt_image_2 low) end-to-end 動作確認:

- `avatar_pipeline.py` (storage + state machine) / `avatar_generator.py` (① ② ③ 生成) / `avatar_finalizer.py` (④ trim / ⑤ finalize / ⑥ transfer / zip import / ① upload / 参照画像管理) / `api_routes.py` (全 endpoint + bootstrap)
- `ui/AvatarPipelineModal.tsx` (= 段階バー Wizard + アニメプレビュー + 視覚的 trim editor + variant overrides + face checkbox + AsyncButton + Lightbox)
- 118 件 unittest pass、 ruff pass、 frontend tsc pass

最終仕様の詳細は「Phase 4.5-d 実装の確定仕様 (2026-05-17 追補)」 章 A〜L 参照。 段階構成は実質 ① 〜 ⑤ (= ⑥ 自動転送に統合)、 60Hz HTTP 連射 bug / 502 timeout / billing 切れ / サムネ cache / dead code 等を実機検証で順次解消。

### 残作業 — Phase 4.5-e

- **4.5-e**: upstream PR-A (動的セット転送機構) / PR-B (matrix mode) 提出 + 如月もちさんにデフォルト art 依頼

### 次フェーズ候補 (= まはー検証 2026-05-17 で言及あり)

- **device 上での見え方プレビュー機能**: ③ アニメーションプレビューを Stack-chan device 側でも動かす (= 「Vessel に居なくても device で表示確認」 機能、 backend `transfer_avatar_set` endpoint を再活用予定)

### Phase 4.5-a 完了後の Push 状況 (= 次セッション初手の判断材料)

`stackchan-mcp` fork の `feature/dynamic-avatar-set` と `dev/integration` はローカル commit のみで origin に未 push。 push トリガで CI が走る (`build.yml` の feature/**/dev/** trigger)。 ローカル ESP-IDF で `idf.py build && idf.py app-flash` する分には push 不要。 PR-A/B 提出フェーズ (4.5-e) で push が必須になる。

### 次セッション向け操作 cheatsheet

#### Stack-chan firmware build + flash (= 修正サイクル)

ローカル ESP-IDF (推奨、 incremental ビルドで数十秒):

```powershell
# PowerShell tool 経由で実行 (= MSys/MinGW Bash は ESP-IDF 非サポート)
$env:IDF_TOOLS_PATH = "C:\Espressif"
. C:\Espressif\frameworks\esp-idf-v5.5.4\export.ps1 | Out-Null
Set-Location C:\Users\shuhe\workspace\SAIVerse\temp\stackchan-mcp\firmware
idf.py build               # incremental (変更ファイルのみ再 compile)
idf.py -p COM3 app-flash   # app partition のみ (NVS 保持 = WiFi 設定そのまま)
```

注意点:

- **`idf.py app-flash` を使う** — NVS partition を保持するので WiFi/トークン再設定不要。 `esptool write_flash 0x0 merged-binary.bin` は NVS まで上書きする (= captive portal で再設定が必要、 開発サイクルでは避ける)
- `temp/stackchan-mcp/firmware/sdkconfig.defaults.local` に `CONFIG_COMPILER_OPTIMIZATION_DEBUG=y` 設定済み (= panic backtrace が addr2line で clean に解析できる)
- ビルド成果物: `temp/stackchan-mcp/firmware/build/xiaozhi.elf` (= addr2line 用)、 `build/merged-binary.bin` (= 初回 flash 用、 NVS 消える)
- 過去履歴: feedback_esp32_merged_flash_wipes_nvs.md / feedback_esp_idf_nano_printf_no_zu.md

CI 経由 (= ローカル使えない場合の fallback、 ~6 min):

```bash
gh run list --repo maha0525/stackchan-mcp --branch <branch> --limit 3
gh run download <run_id> --repo maha0525/stackchan-mcp -D /tmp/fw_avatar  # run_in_background=true 推奨
```

#### Serial output capture

stack-chan の COM3 出力を session log dir に流す常駐スクリプト:

```bash
/c/Users/shuhe/workspace/SAIVerse/.venv/Scripts/python.exe \
  /c/Users/shuhe/workspace/SAIVerse/temp/stackchan_serial_capture.py
# run_in_background=true で起動。 出力先: ~/.saiverse/user_data/logs/<最新>/stackchan_serial.log
```

flash 前に必ず kill して COM3 解放:

```powershell
Get-WmiObject Win32_Process -Filter "name='python.exe'" |
  Where-Object { $_.CommandLine -like "*stackchan_serial_capture*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

#### Panic 解析手順 (= ESP32 crash 再現時)

1. serial log で `Guru Meditation Error` を grep
2. `Backtrace: 0x... 0x... ...` の address を取って addr2line で symbol 解析:

```bash
/c/Espressif/tools/xtensa-esp-elf/esp-14.2.0_20260121/xtensa-esp-elf/bin/xtensa-esp-elf-addr2line.exe \
  -e /c/Users/shuhe/workspace/SAIVerse/temp/stackchan-mcp/firmware/build/xiaozhi.elf \
  -f -p 0x<addr1> 0x<addr2> ...
```

注意: **debug build じゃないと addr2line は混乱する** (= release `-Os` で aggressive inline され symbol が beste-effort で誤割り当て)。 sdkconfig.defaults.local の `CONFIG_COMPILER_OPTIMIZATION_DEBUG=y` で OK。

#### SAIVerse の subprocess log 確認

`tools/mcp_client.py` 改修 (547ffab) で、 stackchan-mcp gateway の log (= `Gateway started: WS on 0.0.0.0:18765`、 `ESP32 ready: ...` 等) が以下のファイルに流れる:

```
~/.saiverse/user_data/logs/<session>/mcp_subprocess_saiverse-stackchan-addon__stackchan.log
```

#### 環境構成のメモ

- AddonConfig (saiverse.db の `addon_config` テーブル) 値: `gateway_ws_port=18765`、 `gateway_capture_port=8766`、 `vision_host=192.168.0.127`、 `master_token` / `pcm_token` 既設定、 `vessel_building_id=stackchan_room`
- mcp_servers.json (addon repo) は git ref を `@dev/integration` 指定中。 PR-A/B が upstream merge されたら upstream tag に戻す
- ESP32 device: MAC `44:1b:f6:df:58:e0`、 COM3 で接続中、 WiFi + WS URL `ws://192.168.0.127:18765` + Authorization Token (= master_token) で captive portal 設定済み。 NVS 保持で再設定不要

#### 重要な memory 参照

特に Phase 4.5 関連で踏んだ罠 (全部 memory 化済み):

- `feedback_esp_idf_nano_printf_no_zu.md` — ESP-IDF nano-printf の `%zu` バグ
- `feedback_esp32_merged_flash_wipes_nvs.md` — flash 戦略 (`idf.py app-flash` vs `esptool write_flash`)
- `feedback_check_fork_specific_changes.md` — fork で新 branch を upstream/main から派生するとき fork-only 改変が落ちる
- `feedback_artifact_source_branch.md` — 実機 flash 用 artifact は dev/integration から (feature/* は upstream PR 用)
- `feedback_mcp_servers_spell_tools_required.md` — addon に新 MCP tool を gateway 側に追加するなら mcp_servers.json の `spell_tools` にも entry をセットで追加
- `feedback_bash_tool_internal_error_on_conflict.md` — Bash tool の `H.replace` 内部 error は出力で発生 (コンフリクト marker や HEREDOC の特殊文字)。 出力リダイレクト or `-F file` で回避
