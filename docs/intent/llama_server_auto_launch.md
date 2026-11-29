# llama.cpp サーバー自動起動

**ステータス**: 検証待ち — host/port 分離を実装、develop へマージ済み・実機確認待ち。既存の busy 判定は実機検証済み。

## 目的

llama.cpp をサーバーモード (`openai_compat` プロトコル) で使う場合、サーバーの手動起動が必要だった。モデル設定に起動情報を持たせることで、サーバーが立っていなければ自動で起動し、使い終わったら SAIVerse 終了時に自動で停止する。

## 接続先ごとの所有境界 (2026-10-02 改修)

利用者は、複数マシンで同じポート番号を使っても、ある接続先へのリクエストが別の接続先の停止・再起動・idle タイマーに干渉しないことを頼りにする。

モデル設定の `base_url` → factory / `OpenAIClient` の生存確認 → リクエストと `LlamaCachedClient` の restore〜save を保護する使用中ロック (`request_lease`) → idle 判定 → 停止・再起動・終了時の回収まで、所有境界は一貫して **`(host, port)`** とする。`LlamaServerManager` が管理テーブル (`_servers`)・使用中ロック (`_inflight` / `request_lease`)・外部確認 (`_external_ok`)・警告抑止 (`_slots_warned`) を所有し、呼び出し側で補正しない。`request_lease` は同じ接続先の世代交代を跨いで有効だが、別 host で稼働中のサーバーには影響しない。

管理テーブルのキーとなる host は DNS を引かず、`localhost` / `localhost.localdomain` / 127.0.0.0/8 / `::1` / `0.0.0.0` / `::` を一つのローカルキーへ正規化する。接続・起動・bind に使う host は元の URL のまま保持し、遠隔 host や DNS 別名は統合しない。HTTP の健全性確認・起動コマンド・LAN bind の既存仕様は変えず、遠隔プロセスを起動する機構も追加しない。

検証は合成プロセスと HTTP / SDK の置換を使い、同ポート別 host の管理テーブル (`_servers`) 分離、lease 返却、idle 停止、再起動、警告、shutdown、およびクライアントからの呼び出しを横断する。本番ペルソナ・実サーバー起動・実推論・実ネットワーク接続は検証しない。

## 2つの起動モード

### コマンドモード

既存の起動スクリプト (.bat / .sh) をそのまま使う。JSON には `command` だけ書けばいい。

```json
"llama_server": {
    "command": "C:/path/to/start_model.bat"
}
```

- `llama_server_binary`, `model_path`, `extra_args` 等は全て無視される
- .bat ファイルの場合、末尾の `pause` は自動除外して実行される
- バイナリやモデルの変更はスクリプト側で行う

### ビルドアップモード

スクリプトがない場合、個別フィールドからコマンドラインを組み立てる。

```json
"llama_server": {
    "model_path": "~/models/model.gguf",
    "n_gpu_layers": -1,
    "parallel": 2,
    "extra_args": ["--mmproj", "~/models/mmproj.gguf", "--jinja"]
}
```

## 設計判断

### なぜプロバイダ + モデルの二層設定か

- **バイナリパス** (`llama_server_binary`) はプロバイダレベル。同じ llama-server バイナリを複数モデルで共有するため
- **起動パラメータ** (`llama_server`) はモデルレベル。GGUF パス・GPU レイヤー数・並列スロット数はモデル固有

`_INHERITABLE_FIELDS` により、プロバイダの `llama_server_binary` がモデル設定に自動継承される。ビルドアップモードのみ使用。

### なぜ管理下/管理外を区別するか

ポートに既にサーバーが応答している場合、それがユーザーが手動で立てたものかもしれない。管理下プロセス (自分が起動したもの) だけ再起動対象とし、管理外プロセスには触れない。

### 設定変更の検知

管理下プロセスの identity (コマンドモード: スクリプトパス、ビルドアップモード: model_path) を保持し、設定と一致しなければ再起動する。

### idle 自動停止と busy 判定 (2026-08-03 改修)

管理下サーバーは放置されると自動停止する (VRAM/RAM を占有し続けないため)。

- `llama_server.idle_timeout` — 最後の利用からこの秒数で停止 (既定 600)。**`0` で自動停止を丸ごと無効化** — busy_deadline の強制停止も含めて一切止めなくなる (82GB 級などロードし直しが高くつくモデル向け)
- `llama_server.busy_deadline` — 処理中と**証明された**サーバーでも、この秒数を超えたら強制停止 (既定 3600)。起算は「idle checker が最初に busy を観測した時刻」で、idle_timeout 経過後にしか評価されないため、idle_timeout 未満の値は起動時に idle_timeout へ丸めて警告する

**使用中ロック (`request_lease`) と活動時刻**: リクエストは送信前の `ensure_running` に加えて、送信〜後処理 (ストリーム完走・KV slot save) の全体を **`request_lease`** で保護する。`request_lease` は**接続先 `(host, port)` に紐づく** (サーバー世代ではなく) — 保持中に世代交代しても同じ接続先で稼働中のサーバーを保護し続け、別 host のタイマーや停止条件には干渉しない。`request_lease` が保持されている間、idle checker はそのサーバーを停止できない — `/slots` は応答受信直後や save 中 (数 GB のディスク書き込みで数秒) も「暇」を返すため、ロックなしでは保存中のサーバーを誤停止させてしまう (2026-08-03 十巡目レビューで検出)。`request_lease` は try/finally で解放されるため例外・ストリーム中断でも漏れず、**解放時に `last_activity` を更新する** = `idle_timeout` の起算は完了時刻から (`idle_timeout` 超の長時間推論の完了直後に停止が発火しない)。idle checker が busy を観測したときも `last_activity` を更新する (`request_lease` の経路を通らない外部クライアント向けの保護)。`busy_deadline` の起算は busy 初観測時刻 (`busy_since`) で、idle 観測・`request_lease` の解放でクリアされる。

**状態判定の契約 (三値)**: 停止前に `/slots` エンドポイント (llama-server 既定で有効) の `is_processing` で状態を確定する。**`/health` を busy 判定に使ってはならない** — `/health` は生存確認専用で、スロットが推論中でも 200 を返す (b10229 実測)。2026-08-03、旧実装 (`/health` の status != 200 を busy とみなす) が常に「暇」と答え、プロンプト処理 39% のサーバーを idle 停止で二度強制停止させた実害がある。

- **idle** (全スロット暇と証明) — 停止してよい。kill 直前にロック内で `/slots` を再確認する
- **busy** (処理中と証明) — busy_deadline 超過でのみ強制停止
- **unknown** (証明不能: `--no-slots`・応答が想定形でない・生存中なのに接続不能) — **決して止めない**。busy_deadline の強制停止にも使わない。そのサーバーの自動停止は事実上無効になり、リソースを握ったまま無言にならないよう警告を 30 分ごとに繰り返す。誤って残すコストより、証明の無い kill のほうが高い
- プロセスが死んでいる場合だけは接続不能でも idle 扱い (クリーンアップ処理を妨げない)

停止の実行は「候補観測時と同一世代 (同一オブジェクト) で、last_activity 再確認後も idle 条件を満たす」ときだけ。接続先 host は `ManagedServer.host` (base_url 由来) を使い、loopback 固定にしない。`busy_deadline < idle_timeout` は実現不能 (候補になるのが idle_timeout 経過後のため) なので起動時に idle_timeout へ丸めて警告する。

**リクエスト前の生存確認 (2026-08-03)**: `llama_server` 付きモデルの `OpenAIClient` は `bind_llama_server` で紐付けられ、**リクエスト送信のたびに** `ensure_running` を通る (slot キャッシュの restore を送る `LlamaCachedClient` は restore より先に `ensure_backend` を呼ぶ)。これにより二つの抜け漏れを同時に解消する: ① idle 停止後もキャッシュ済みクライアントが自動で再起動経路を持つ (以前は停止済みポートへ送信し続けて失敗した)。② `ensure_running` の `last_activity` 更新は停止判定と同じロックの中なので、`ensure_running` を通った直後のリクエスト中に idle 停止がサーバーを停止してしまう競合が起きない。SAIVerse を経由しない外部リクエスト (手動 curl 等) はこの保護の対象外— そこだけが残る既知の限界。

毎リクエスト経路になったため、`ensure_running` は**高速経路と低速経路**を分ける: 管理下プロセスが生存 + identity 一致なら HTTP を打たず `last_activity` の更新だけ行う (ロック保持はマイクロ秒)。`/health` の一時不調 (高負荷時のタイムアウト等) で生存中のサーバーを二重起動しないための構造でもある — 健康確認と起動・置換は、プロセスが消えているときだけの低速経路に隔離。低速経路では「管理下プロセスは死亡・ポートは応答」を外部再利用とみなして起動せず (ポート衝突防止)、外部管理サーバーの確認は (host, port) 単位で 30 秒間隔に間引き、自分の古い失敗観測より他スレッドの新しい外部確認を優先する。起動はロック保持のまま = 巨大モデルの同時多重起動を構造的に防ぐ。

**受け入れた限界 (2026-08-03 判断、いずれも「複雑さを買ってまで塞がない」と決めたもの)**:

> **設計決定 (2026-08-31 まはー)**: 8 項のうち **4 (同一ポートの多 host) だけは受け入れず issue 化** ([llama_server_registry_ignores_host](../issues/llama_server_registry_ignores_host.md)) — 別ホスト同ポートは多マシン運用 (NEBULA 時代) で普通にある形のため。**他 7 項は受理で確定** (いずれも保守側にしか誤らず有界、または「ポートを分ける」運用で発生自体を消せる)。

1. **ハングした生存プロセスは自動復旧しない。** 高速経路はプロセスの存在だけを見るので、プロセスは生きているが HTTP が固まったサーバーは、リクエスト失敗が続いても自動再起動されない。運用シグナルは二つ: リクエスト自体のタイムアウトエラーと、idle checker の「busy 判定不能」警告 (30 分ごと)。自動復旧 (suspect 状態機械) を入れるより、明示的な再起動に委ねる。旧実装はこのケースで健康確認失敗→上書き起動 = 二重起動していたので、退行ではない
2. **起動中はグローバルロックを最大 120 秒保持する。** 別ポートのサーバーへの高速経路も待たされる。ポート単位のロック分割はしない — この環境の常用は「巨大モデル 1 本」で、複数巨大モデルの同時起動を待たせるのは RAM/VRAM 保護としてむしろ望ましい
3. **起動途中 (503) の外部サーバーは検出できない。** /health が通らないポートには起動を試みる (旧実装と同じ)。外部サーバーと管理下サーバーを同じポートに共存させる運用自体を避けるのが前提
4. **同一ポートの多 host 混線は改修の検証待ち。** [issue](../issues/llama_server_registry_ignores_host.md) の修正で管理テーブル (`_servers`)・使用中ロック (`request_lease`)・警告抑止 (`_slots_warned`) を `(host, port)` 単位に統一した。別 host の利用は互いの activity・停止・再起動に干渉しない。ループバック・wildcard の既知の別名は一つの管理キーへ統合する (上記「接続先ごとの所有境界」)。旧挙動は末尾の経緯に保存。
5. **外部確認の順序判定は保守側に誤りうる。** 自分の失敗観測の開始後に完了した外部確認を優先するため、「確認直後に外部が消えた」スケジュールでは正当な起動が最大 30 秒 (再確認間隔) 遅れる。誤る方向が「起動しない」側であり自己回復するので受け入れる
6. **同一接続先で複数モデルを並行に使う構成はサポート外。** `request_lease` は接続先単位のカウンタ (`_inflight`) なので世代交代を跨いで稼働中のサーバーを保護するが、設定変更による再起動が別クライアントのリクエストと同時に走ると、リクエストが新世代 (別モデル) に届く競合は本改修以前から存在し、塞いでいない。モデルごとにポートを分けること
7. **`request_lease` の解放は `busy_since` を無条件に消すため、ハング回収が有界に先送りされうる。** 別リクエストや旧世代の `request_lease` の解放が、ハング中のサーバーの `busy_since` を消す並びがある (並行スロット・強制停止後の新世代・キュー待ちクライアントのタイムアウト解放)。ただし `busy_since` は次の busy 観測 (idle 周期ごと) で再設定されるため、回収の遅れは有界 (idle 周期 1〜2 回ぶん)。逆向き (`busy_since` を世代・リクエスト単位で厳密管理) はロックに世代トークンと実行中/待機中の分離を要求する状態機械で、有界な遅延のために買う複雑さではないと判断した。方向は常に保守側 (正常な処理を停止させる側には倒れない)
8. **強制停止後、旧世代でハングしたリクエストの `request_lease` が新世代の idle 停止を遅らせる。** `request_lease` は接続先単位なので、旧リクエストのクライアントタイムアウトで解放されるまで (最長でモデル設定の timeout 秒) 新世代は idle 停止されない。方向は保守側 (止めない) で有界

## 不変条件

1. `llama_server` 設定がないモデルには一切影響しない (回帰なし)
2. 管理外プロセスを kill / restart しない
3. SAIVerse 終了時に管理下プロセスを全て停止する
4. ヘルスチェック待ちは最大 120 秒 (大型モデルのロード時間を考慮)
5. サーバーログはセッションログディレクトリに `llama_server_{port}.log` として出力
6. `command` 指定時、ビルドアップ用フィールドは全て無視 (排他)
7. **処理中のサーバーを idle 停止しない** — 暇と証明できたときだけ止める (busy 判定は `/slots`、証明不能なら止めない)
8. **旧世代の「警告済み」記録が新世代の警告を抑止しない。** 警告の抑止表 (`_slots_warned`) はサーバーオブジェクトより長生きするので、キーには接続先とサーバー個体を指す単調増加の世代番号を使う。`id()` は回収されたアドレスを次の個体へ再利用するため、この用途には使えない (2026-08-16 に実害: 抑止が別個体へ漏れ、並列テストで稀に露見した)
9. **別 host の同ポートは別の接続先として扱う。** 管理テーブル (`_servers`)・使用中ロック (`request_lease`)・外部確認 (`_external_ok`)・警告の世代記録 (`_slots_warned`) を接続先単位で所有し、他の接続先の停止・再起動・活動時刻を変更しない。

## 設定例

### コマンドモード (既存スクリプト活用)

```json
{
  "model": "gemma4-31b",
  "provider_ref": "llama_cpp_server",
  "context_length": 128000,
  "llama_server": {
    "command": "C:/Users/user/llama/start_gemma4_31B.bat"
  }
}
```

### ビルドアップモード (フルスペック指定)

プロバイダ:
```json
{
  "id": "llama_cpp_server",
  "display_name": "llama.cpp Server",
  "protocol": "openai_compat",
  "base_url": "http://127.0.0.1:8080/v1",
  "llama_server_binary": "/path/to/llama-server"
}
```

モデル:
```json
{
  "model": "qwen2.5-72b-q8",
  "display_name": "Qwen 2.5 72B Q8 (llama.cpp)",
  "provider_ref": "llama_cpp_server",
  "context_length": 32768,
  "llama_server": {
    "model_path": "~/models/qwen2.5-72b-q8.gguf",
    "n_gpu_layers": -1,
    "parallel": 2,
    "extra_args": ["--slot-save-path", "~/.saiverse/llama_cache"]
  }
}
```

## バイナリ解決順 (ビルドアップモードのみ)

1. `llama_server.binary` (モデル設定内)
2. `llama_server_binary` (プロバイダから継承)
3. 環境変数 `LLAMA_SERVER_BINARY`
4. PATH 上の `llama-server`

## 関連ファイル

- `llm_clients/llama_server.py` — `LlamaServerManager` 実装
- `llm_clients/factory.py` — `openai_compat` ブランチでのフック
- `saiverse/model_configs.py` — `_INHERITABLE_FIELDS` への追加
- `main.py` — shutdown フック
- `llm_clients/llama_cache.py` — KV スロットキャッシュ (自動起動と直交、併用可能)

## 経緯: busy 判定修正の実機検証 (2026-08-31 合格)

gemma4 E4B (Vulkan) を自動起動管理下で走らせて検証した。

- **busy 中に停止しない**: 3 分 37 秒の生成 (prompt 処理 167 秒 + 生成 50 秒、実測ログ) が、60 秒級の idle 判定周期を複数回跨いで完走した。旧実装 (/health ベース) なら強制停止されていた長さ。
- **暇になったら止まる**: 完走の 620 秒後に `idle for 620s (timeout=600s), stopping` が発火し、正常停止した。
- 検証中の学び: 外部が先に立てたサーバーは「externally managed」となり管理対象外 (idle 停止は適用されない) — 検証は必ず SAIVerse 自身に起動させること。
- 副産物 issue 二つ: [設定スナップショットの鮮度](../issues/llama_server_config_snapshot_staleness.md) (idle_timeout の編集が作成済みクライアントの起動に反映されない — 検証時に設定した 60 が効かず既定 600 で動いた理由)、[LLM エラー時の再送ボタン欠落](../issues/llm_error_reply_offers_no_retry.md)。

**全残件決着 (2026-08-31)**: 限界 8 項は設計決定済み (7 項受理・1 項 issue 化 — 上の引用ブロック)。暫定対策の `idle_timeout: 0` は「まはーの環境の値であり触らない」で確定。builtin テンプレの `idle_timeout: 600` の固定記述は除去済み (任意項目の案内コメント化、`0c40d6cc`)。本件は完了 — 未解決の課題一覧から外した。


## 経緯: host/port 分離 (2026-10-02、PR レビュー待ち)

- 旧限界 4 は「同一ポートの多 host はサポート外」とし、host 不一致でも応答中なら既存プロセスを残す一方、その activity を更新していた。まはーが 2026-08-31 にこの限界だけを受け入れず、issue 化した。
- 修正前に、遠隔接続先の lease 返却がローカルの last_activity / busy_since を変更すること、および遠隔の健康確認がローカルの last_activity を変更することを隔離テストで再現した。
- 管理テーブル (`_servers`)・lease (`request_lease`)・停止/再起動・警告を `(host, port)` に統一し、旧 host 不一致の救済分岐を撤去した。既存の起動コマンド・非 loopback bind・ポート別ログファイル名は維持する。
- 合成プロセス、HTTP / SDK の置換を使う回帰検証まで。実サーバー・本番ペルソナ・推論・永続履歴には触れていない。実機確認までは issue を未解決に残す。


## 経緯: ローカル別名の保護回復 (2026-10-03)

- 技術原因: URL の host をそのまま管理テーブルのキーにして、同じローカルプロセスへの `request_lease` が別管理になった。判断の誤り: 別マシン分離だけを不変条件とし、既存のローカル別名保護を運用上の制約に変更した。検出漏れの条件: 別名を分離するテストが期待値を固定し、起動競合と `request_lease` を持つ別名利用を検証していなかった。
- 管理テーブルのキーを `LlamaServerManager` で一括正規化し、接続先・bind は変更しない。DNS は引かない。IPv6 の health / slots URL は角括弧付きにする。
- 回帰検証は「異なる表記の同一資源」と「同じ番号の異なる資源」を対にする。別名 lease による idle 停止阻止と二スレッド同時起動の一回性を確認した。この境界テストの型はファイルの別名による所有権と、DB の別表現による重複更新にも適用できるが、それらの領域は今回未変更・未検証。
