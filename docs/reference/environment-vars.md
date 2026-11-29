# 環境変数

`.env`（リポジトリルート）で設定する。ここは**よく使う変数の抜粋**で、書き方の見本は [`.env.example`](../../.env.example)（コード内には他にも多数の `os.getenv` 参照がある）。

**「既定」の欄はコードが未設定時に使う値**（`.env.example` が同梱している値とは一致しないことがある。差がある行にはその旨を書いてある）。**読み手のいない変数はこの表に載せない** — 設定しても何も起きない変数を一覧に残すと、効かない設定を書いて原因を探す時間が生まれるため。⚠ `.env.example` 側には読み手を失ったキーがまだ残っている（2026-08-22 時点で `SAIVERSE_LLM_CONTEXT_DUMP` / `MEMORY_WEAVE_MAINTAIN_INTERVAL` など）ので、**「.env.example に書いてある＝効く」ではない**。効くかどうかの正はこの表とコードの `os.getenv`。

## フロントエンドのバックエンド接続先

この節の変数は **Next.js を起動するシェル**または **`frontend/.env.local`** に設定する。リポジトリルートの `.env` だけでは Next.js に渡らない。`npm run build` と `npm start` は同じ値で実行し、変更時は再ビルド・再起動する（通常 API の rewrite は build 時、Route Handler はサーバーで読み込むときに解決する）。`npm run dev` も設定変更後は再起動する。

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIVERSE_BACKEND_ORIGIN` | 旧名の値、なければ `http://127.0.0.1:8000` | 通常 API の rewrite とアドオンの設定・SSE・音声ファイル、MCP の HTTP 中継先（音声通話の WebSocket は別）。隔離テストは `http://127.0.0.1:18000` を明示する |
| `SAIVERSE_BACKEND_URL` | 未設定 | 非推奨の互換名。正式名が未設定・空文字・空白のみのときだけ使う |
| `NEXT_PUBLIC_SAIVERSE_BACKEND_WS_HOST` | ブラウザのホスト名 + `:8000` | 音声通話の直接 WebSocket 接続先。中継を通らず ORIGIN/URL からも導出しない。隔離時は `127.0.0.1:18000` を明示する（スキーム・パスなし、ブラウザから到達できる `host:port`） |

両名とも前後の空白を除いて判定し、両方が非空で異なる場合は正式名を採用してサーバーに警告する。警告に設定値は含めない。**両方が空なら通常環境の 8000 を向く**ので、名前の統一だけで隔離されるわけではない。

音声通話用の公開ホストは build 時にブラウザ用コードへ埋め込まれる。未設定・空白では通常環境の 8000 を向くため、隔離時は HTTP 用と WebSocket 用を両方設定し、変更時は再ビルド・再起動する。音声通話は画面のプロトコルに従い HTTP なら `ws`、HTTPS なら `wss` を使う。

HTTP 中継の設定値は `http://host:port` のような origin とし、末尾 `/`・パス・クエリ・フラグメントを含めない。URL の結合は従来どおり（rewrite は文字列連結、Route Handler はルート相対 URL）で、たとえば末尾 `/` を付けると rewrite は `//api`、パスを付けると rewrite にだけ接頭辞が残る。共通の base path は未対応で、今回も URL の正規化はしない。詳細: [intent](../intent/frontend_backend_origin.md)。

## バックエンドが受け付けるブラウザの接続 (Origin・Host)

この節の変数はリポジトリルートの `.env` に設定する (バックエンドが読む)。

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIVERSE_ALLOWED_ORIGINS` | 未設定 | カンマ区切り。URL の形 (`http://city.local:3000`) と、ホスト名だけの形 (`192.168.1.10`) を書ける。LAN に公開する起動 (`--listen-host` / `SAIVERSE_API_HOST` がループバック以外) では必須で、`OwnerAuthMiddleware` が状態を変える操作の `Origin` をこれと照らし合わせる。URL の形の値は、CORS と音声通話の WebSocket の `Origin` の検査 (`allowed_browser_origins`) にも入る。**LAN に公開していない起動では、ここに書いた値のホスト名が、バックエンドが受け付ける `Host` にも足される** (`AllowedHostMiddleware`。既定で受け付けるのは `localhost`・`127.0.0.1`・`::1` と、この端末自身の Tailscale の名前と IP) |

`SAIVERSE_BACKEND_ORIGIN` に `localhost`・`127.0.0.1` 以外の名前を書いてバックエンドへ中継する場合は、その名前を `SAIVERSE_ALLOWED_ORIGINS` にも書く。書かないと、中継されたリクエストが 400 (`Request host is not allowed`) で断られる。

LAN に公開していない既定の起動で、画面を `localhost`・`127.0.0.1`・この端末自身の Tailscale の名前や IP 以外の名前 (LAN の IP、PC の名前、手前に置いたリバースプロキシの名前) で開く場合も、その名前を `SAIVERSE_ALLOWED_ORIGINS` に書く。書かないと、画面からの API の呼び出しが同じ 400 で断られる。

## SearXNG の導入・起動

この節は `.env` ではなく、セットアップ・起動スクリプトを実行するシェルの環境変数で指定する。通常は変更不要。既定版は `scripts/searxng_pin.json` で固定し、起動時に同じ版と依存の実 import を確認する。

| 変数 | 既定 | 説明 |
|---|---|---|
| `SEARXNG_REF` | pin の完全なコミット SHA | 検証・開発用の上書き。40桁の小文字 SHA のみ受理し、master やタグは拒否する |
| `SEARXNG_SRC_DIR` | `scripts/.searxng-src/<commit>` | ソースの保存先。別の版や管理記録のない既存ディレクトリは上書きせずエラーにする |
| `SEARXNG_VENV_DIR` | `scripts/.searxng-venv` | 専用 Python 環境 |
| `SEARXNG_SETTINGS_PATH` | `scripts/searxng_settings.yml` | 生成設定。既存の secret_key を引き継ぐ |
| `SEARXNG_USER_ENGINES_PATH` | `scripts/searxng_user_engines.yml` | 利用者のエンジン選択。隔離検証時はこれも専用の保存先へ向ける |
| `SEARXNG_LIMITER_PATH` | `scripts/limiter.toml` | セットアップ時に固定版からコピーする limiter 設定 |

相対保存先はリポジトリルート基準。上流との版の乖離への運用は別途検討し、自動更新や定期監視は行わない。

## セットアップ (setup.bat / setup.sh)

この節も `.env` ではなく、`setup.bat` / `setup.sh` を実行するシェルの環境変数で指定する。

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIVERSE_ALLOW_NON_RECOMMENDED_PYTHON` | 未設定 | `1` のとき、Python 3.13 が見つからなくても止まらず、PATH の `python` (setup.sh は `python3`) で `.venv` を作って進める (警告を出す。動作は保証しない)。3.13 が見つかればそれを使う。この設定のあいだは、既存の `.venv` をその Python の系列を理由に作り直さない (壊れた `.venv` は作り直す)。起動時の画面のバナー「SAIVerse は Python 3.x で動いています」も、この値が `1` のときは出ない (バナーを消すだけなら `.env` に書けばよい。setup はこの値を `.env` からは読まず、その窓の環境変数からだけ読む)。`1` 以外の値は未設定と同じ。設定の仕方: Windows のコマンドプロンプトでは同じ窓で `set SAIVERSE_ALLOW_NON_RECOMMENDED_PYTHON=1` を打ってから `setup.bat`、Mac / Linux では `SAIVERSE_ALLOW_NON_RECOMMENDED_PYTHON=1 ./setup.sh`。[intent](../intent/dependency_management.md) §2-7 |

## LLM API キー / 接続

| 変数 | 説明 |
|---|---|
| `GEMINI_API_KEY` | Google Gemini（有料枠。推奨） |
| `GEMINI_FREE_API_KEY` | Gemini 無料枠用 |
| `OPENAI_API_KEY` | OpenAI |
| `CLAUDE_API_KEY` | Anthropic Claude。**キーを読むのはこの名前だけ**（`builtin_data/providers/anthropic.json` の `api_key_env` と `llm_clients/anthropic.py` の両方）。`ANTHROPIC_API_KEY` は初期セットアップウィザードの「キーが入っているか」の判定（`api/routes/tutorial.py`）でしか見られないので、これだけ設定しても実際の呼び出しは失敗する |
| `NVIDIA_API_KEY` | NVIDIA NIM |
| `XAI_API_KEY` | xAI (Grok) |
| `OPENROUTER_API_KEY` | OpenRouter |
| `SARASHINA_API_KEY` | Sarashina (SB Intuitions)。[取得・設定方法](../api-keys/sarashina.md) |
| `META_API_KEY` | Meta (Muse)。Meta の文書が例示する `MODEL_API_KEY` は読まない。[取得・設定方法](../api-keys/meta.md) |
| `OLLAMA_BASE_URL` | ローカル Ollama サーバー URL（未設定なら `OLLAMA_HOST` を見る） |

プロバイダごとの `api_key_env` は [プロバイダ一覧](providers.md) を参照。Kimi (Moonshot) のようにユーザーが自分で追加するプロバイダのキー名は、そのプロバイダ設定の `api_key_env` に書いた名前がそのまま使われる（組み込みの決め打ちは無い。手順は [custom_providers.md](../custom_providers.md) ケース 3）。

## SAIMemory / 記憶

想起用の埋め込みモデルは EmbeddingGemma 2 の 4bit 量子化 ONNX (768 次元) に固定で、CPU で動く。モデルや演算デバイスを選ぶ env は無い (2026-10-12 に `SAIMEMORY_EMBED_MODEL` / `_PATH` / `_DIM` / `_CUDA` を廃止し、設定されていても読まれない。経緯は [embedding_gemma2_migration](../intent/embedding_gemma2_migration.md))。

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIMEMORY_MEMORY` | `on` | 記憶機能の ON/OFF |
| `SAIMEMORY_MEMORY_LAST_MESSAGES` | `8` | 直近何件を文脈に載せるか（`.env.example` は `40` を同梱） |
| `SAIMEMORY_MEMORY_SEMANTIC_RECALL` | `true` | セマンティック想起 |
| `SAIMEMORY_MEMORY_TOPK` | `5` | 想起の上位件数 |
| `SAIMEMORY_MEMORY_RANGE_BEFORE` / `_AFTER` | `1` | 想起ヒット前後の取得件数（`.env.example` は各 `2` を同梱） |
| `SAIMEMORY_MEMORY_CHUNK_MIN_CHARS` / `_MAX_CHARS` | `120` / `480` | チャンク文字数 |
| `SAIVERSE_RECALL_SNIPPET_MAX_CHARS` | `8000` | 想起スニペットの最大文字数（通常）。stream / pulse は別名で `SAIVERSE_RECALL_SNIPPET_STREAM_MAX_CHARS`（`800`）/ `SAIVERSE_RECALL_SNIPPET_PULSE_MAX_CHARS`（`1200`） |
| `MEMORY_WEAVE_MODEL` | `gemini-3.1-flash-lite-preview` | Chronicle/Memopedia 生成・編纂 (curation) モデル。ペルソナ別 `MEMORY_WEAVE_MODEL` (DB) が優先 (`saiverse/memory_weave_llm.py`) |
| `MEMORY_WEAVE_BATCH_SIZE` | `20` | **本体では廃止 (W4)** — 生成は整列 + サイズ束ねに世代交代 (`SAIVERSE_CHRONICLE_BAND_BUDGET` 系へ)。本番経路では無視され、読むのは一括生成スクリプト `scripts/arasuji/build_arasuji_core.py` だけ |
| `MEMORY_WEAVE_CONSOLIDATION_SIZE` | `10` | **本体では廃止 (W4)** — 統合は列のあふれ束ねに世代交代。読み手は上と同じくスクリプトのみ |
| `SAIVERSE_CHRONICLE_BAND_BUDGET` | `10000` | 一次あらすじチャンクの標準被覆字数 U (体験の構造 §4-6・§11-8 のモック検証値)。整列計画・退場計画の基準単位 (`sai_memory/arasuji/alignment.py`)。**束ねの発火には使われない** (2026-07-27 世代交代 — 発火は `SAIVERSE_CHRONICLE_CHAR_BUDGET` の 1/4、[chronicle_consolidation](../intent/chronicle_consolidation.md) §3) |
| `SAIVERSE_CHRONICLE_MAX_BAND_CONSOLIDATIONS_PER_RUN` | `3` | 束ね (`bands.run_band_overflow`) **1 回の呼び出し**あたりの LLM コール上限 (安全弁、`sai_memory/arasuji/bands.py`)。名前の `PER_RUN` は互換のために残した旧称で、単位は Metabolism の走行ではない — 2026-09-03 から編纂はチャンク確定のたびに束ねを呼ぶので、大量編纂 1 走行の束ねの総数は確認ゲートで承認した dry 予測件数まで届く (走行全体のコスト上限は確認ゲートが担う) |
| `SAIVERSE_CHRONICLE_EMPTY_RESPONSE_RETRIES` | `3` | Chronicle の純生成 (一次あらすじのチャンク / 束ね / 吸収の語り直し) で LLM が**空応答**を返したときの総試行回数 (再試行を含む。`1` = 再試行しない)。推論モデルが出力を reasoning_content だけに書いて本文を空で閉じることが確率的にあるため (`sai_memory/arasuji/generator.py::generate_text_with_empty_retry`)。空応答以外の LLM エラー (rate limit / timeout / 認証) はここでは再試行しない。使い切ったら `empty_response` として失敗する |
| `SAIVERSE_CHRONICLE_CHAR_BUDGET` | `20000` | weave の General Chronicle 読み込みの文字数予算。超過時は年表を粗いレベルへ畳んで全期間をカバーする（最古を落とさない）。**この 1/4 が束ねの発火閾値 X を兼ねる** ([chronicle_consolidation](../intent/chronicle_consolidation.md) §3 — 発火と提示を同じノブに連動させる)。記憶アーキv2 §6.2 |
| `SAIVERSE_SLUICE_ENABLED` | `1` | スルース（Metabolism 時のコア記憶・手帳メモ・約束の採取。旧 gold_panning）の全体トグル。`0` で無効（defer-to-hot ごと従来挙動に戻る。無効時は採取なしで退場が進む）。intent `gold_panning.md`（旧名のまま）+ `autonomous_behavior_v3.md` §13 |
| `SAIVERSE_SLUICE_PENDING_CAP` | `1.5` | defer-to-hot 圧力弁。ウィンドウが high watermark のこの倍率を超えたらキャッシュが冷たくても Metabolism を実行する |
| `SAIVERSE_SLUICE_MAX_SPAN_CHARS` | `100000` | 一発のスルースの呼び出しに入れてよい担当範囲（パンマーカーから窓の末尾まで）の上限字数。超えていたらスルースを走らせず、退場はそのまま進め、窓から出る未見の範囲を memory.db の `sluice_skipped_spans` に記録する（後から通せる）。この値とは別に、スルースが実際に送る中身がそのモデルのコンテキスト長に入らないときも同じように飛ばす（後から通すジョブの刻みもモデルに入る量に合わせる — [issue](../issues/archive/sluice_skip_ignores_model_context.md)）。[sluice_coverage_gaps](../intent/sluice_coverage_gaps.md) 第一段 A |
| `SAIVERSE_METABOLISM_RATE_LIMIT_COOLDOWN_S` | `600` | Metabolism 系の LLM 呼び出し（スルース・編纂・束ね）がレート制限 (429) で失敗したあと、その persona の Metabolism を見送る秒数。[sluice_coverage_gaps](../intent/sluice_coverage_gaps.md) 第一段 C-1 |
| （旧 `SAIVERSE_GOLD_PANNING_*`） | — | **非推奨**（2026-08-19 の sluice 改名で置換）。上 2 つと同名対応（`ENABLED` / `PENDING_CAP`）の旧キーは、新キー未設定のときだけフォールバックとして読まれ、使用時に WARNING が出る（旧 `ENABLED=0` の環境が更新後に黙って採取を再開しないための設定移行）。優先順は 新キー > 旧キー > 既定。`SAIVERSE_SLUICE_*` へ移行すること |
| `SAIVERSE_MEDIA_RECALL_ENABLED` | `false` | 添付メディア（画像/音声/動画）の概要を自動想起の検索クエリに使うか。ON 時は添付があると概要生成を同期実行するため数秒待ちが発生する。UI（グローバル設定 > 環境）からも切替可 |
| `SAIVERSE_ROOM_VIEW_AUTO_SWITCH` | `false` | 画面の幅が狭いとき（スマホなど）に、ペルソナが喋っている間だけチャットのログからルームビューへ自動で切り替えるか。`true` / `1` / `yes` / `on` で ON。OFF でもヘッダーのボタンで切り替えられる。読むのは画面だけ（`GET /api/config/room-view-auto-switch`）。UI（グローバル設定 > 環境）からも切替可 |

## 反射判断（型付きの質問に確率だけで答える判断層）

詳細: [`docs/intent/reflex_judgment.md`](../intent/reflex_judgment.md)、最初の利用者は [`docs/intent/auto_recall_jev_rerank.md`](../intent/auto_recall_jev_rerank.md)

自由記述の要らない判断（自動想起の選別など）を、文章を組み立てるモデルではなく「状況と型付きの質問を渡すと確率だけが返る」宛先に任せる層。**env でこの層を切り替える設定は無い** — 答える側はグローバル設定の「モデルロール」で反射判断の役割にどのモデルを割り当てるかで決まる（2026-09-20 に env ベースの実験設定をこの形へ載せ替えた）。

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIVERSE_REFLEX_JUDGMENT_MODEL` | 未設定（役割なし） | 反射判断の役割に割り当てるモデル設定キー。未設定のあいだ反射判断は動かない（黙って費用が発生する経路を作らないため）。UI（グローバル設定 > モデルロール > 反射判断）からも設定でき、設定ファイルの無い名前は保存されない |
| `SAIVERSE_REFLEX_TIMEOUT_SECONDS` | `5` | 反射判断を何秒まで待つか（1〜60）。この時間内に判定が返らなかったターンは従来の想起方式へ戻り、その回の判定の費用だけが残る。**モデルごとには置かない**（2026-09-21 裁定: これは「どのくらい待ったらフォールバックを発動させるか」のパラメータで、モデル依存の需要はほぼ無い）。UI（グローバル設定 > モデルロール）からも設定でき、呼び出しのたびに読むので次のターンから効く。未設定・数値として読めない値・0 以下は既定の 5 秒で動き続ける（壊れた値は WARNING を 1 行出す） |
| `TYPESAFE_API_KEY` | 未設定 | 同梱の `typesafe` プロバイダ（TypeSafe 公式の System One）の API キー。反射判断にそのプロバイダのモデルを割り当てたときだけ読まれる |

自動想起でこの層を使うかは、**ペルソナ設定の「自動想起を強化する」トグル**（DB の `AI.AUTO_RECALL_ENHANCED`、既定 OFF）で決まる。トグルが ON で、かつ反射判断の役割にモデルが割り当たっているときだけ、会話ターンごとに判断の呼び出しが 1 回発生し、直近の会話本文 (1 件あたり 500 字まで) と候補記憶の本文抜粋 (1 件あたり 200 字。過去の会話メッセージの逐語抜粋と、その発話者ロール・時刻を含む) が宛先へ送られる。呼び出しが使えなかったターンは WARNING を 1 行出して従来のしきい値方式へ戻る。**時間内に答えなかったせいで戻ったターンだけ**は、そのターンの返事のそばに画面の注記が 1 行出る（表示だけで、会話履歴・建物の記録・ペルソナの記憶のどれにも残らない）。直近 20 回の呼び出しのうち 3 回以上が時間切れなら、モデル設定の警告欄（グローバル設定の画面）にも出る（プロセス内の記録なので再起動で消える）。判定の細かいつまみ（候補の下限 0.62 / 採用に必要な確率 0.5 / 判断材料に入れる会話 6 件）は実験で決めた定数で、`sea/auto_recall.py` に書いてある（env の口は持たない。候補の下限 0.62 は埋め込みモデルの EmbeddingGemma 2 への移行で据え直した暫定値）。待ち時間だけは上の `SAIVERSE_REFLEX_TIMEOUT_SECONDS` で変えられる。

## バックアップ

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIVERSE_DB_BACKUP_ON_START` | `true` | 起動時に saiverse.db をバックアップ（推奨） |
| `SAIVERSE_DB_BACKUP_KEEP` | `10` | 保持するバックアップ数 |
| `SAIMEMORY_BACKUP_ON_START` | `true` | 起動時に persona memory.db を rdiff-backup |

## RSS フィード取り込み

詳細: [`docs/intent/rss_feed_intake.md`](../intent/rss_feed_intake.md)

| 変数 | 既定 | 説明 |
|---|---|---|
| `SAIVERSE_FEED_FETCH_INTERVAL_SEC` | `10800` | フィードスタンドの既定の取得間隔（秒）。スタンドごとの設定（設置物モーダルの「配信の設定」）が無いスタンドに使う。取得ワーカーは固定の 600 秒刻みで起き、前回の取得の試み（成功・失敗とも）からこの間隔が経った購読だけを取得する（起動直後にも一度刻む）。600 未満は 600 に引き上げ（警告を出す）、上限は 604800（7 日）。手動取得（`POST /api/feeds/fetch`）は間隔に関わらず全購読を取得する |
| `SAIVERSE_FEED_FETCH_TIMEOUT` | `15` | 取得 1 リクエストのタイムアウト（秒）。不正値は既定へ |
| `SAIVERSE_FEED_CYCLE_BUDGET_SEC` | `300` | 取得サイクル全体（全購読の逐次取得）の壁時計予算（秒）。超過で残り購読の取得を打ち切る（取得済みぶんの表示更新・配送・剪定は実行）。0 以下で無制限 |
| `SAIVERSE_FEED_MAX_BYTES` | `10485760` | フィード応答の最大サイズ（バイト）。超過は取得失敗 |
| `SAIVERSE_FEED_MAX_ITEMS_PER_PUSH` | `3` | 1 回の配送で購読 1 本からペルソナの知覚に積む新着記事数の上限の既定。スタンドごとの設定があればそちらが優先。0 以下で配送無効 |
| `SAIVERSE_FEED_MAX_PENDING` | `10` | ペルソナの知覚バッファに未消化のまま溜められるフィード記事数の上限。到達中は配送を見送る |
| `SAIVERSE_FEED_ITEM_KEEP` | `200` | 購読ごとに保存する記事数の上限（古い側から剪定）。0 以下で剪定無効 |
| `SAIVERSE_FEED_MAX_SUBSCRIPTIONS_PER_FIXTURE` | `10` | 施設 1 つが持てる購読数の上限 |
| `SAIVERSE_FEED_ALLOW_PRIVATE` | 未設定 | `1` でローカル/プライベート宛フィード URL の取得を許可（自宅サーバー等の上級者向け。既定は SSRF 防止のため拒否） |

## モデル / ランタイム

| 変数 | 説明 |
|---|---|
| `SAIVERSE_DEFAULT_MODEL` | グローバル設定の標準モデル。ペルソナが話す標準モデルは「チャット画面の一時上書き → ペルソナ個別の標準モデル → この値 → 組み込みの既定モデル」の順に、空でない最初のものになる。選ばれたモデルの設定ファイルが無ければ代わりのモデルでは動かず、そのペルソナは選び直すまで止まる。UI（グローバル設定の「モデルロール」）で変えると再起動しなくても効き、設定ファイルの無いモデル名は保存されない（[persona_model_selection.md](../intent/persona_model_selection.md)） |
| `SAIVERSE_DEFAULT_LIGHTWEIGHT_MODEL` | グローバル設定の軽量モデル（個別の軽量モデルを持たないペルソナが使う。空なら組み込みの既定モデル）。設定ファイルが無い・繋げないときは標準モデルへ代わりに回さず、軽量モデルを使う作業が止まる |
| `SAIVERSE_IMAGE_SUMMARY_MODEL` | 添付画像と文書の要約に使うモデル（グローバル設定「モデルロール」タブの画像要約モデル）。未設定なら組み込みの既定の軽量モデル（`BUILTIN_DEFAULT_LITE_MODEL`）。全ペルソナ共通で、ペルソナごとの設定は無い（`saiverse/media_summary.py`） |
| `SAIVERSE_AUDIO_SUMMARY_MODEL` | 添付音声の要約に使うモデル（同タブの音声要約モデル）。未設定時と適用範囲は上と同じ |
| `SAIVERSE_VIDEO_SUMMARY_MODEL` | 添付動画の要約に使うモデル（同タブの動画要約モデル）。未設定時と適用範囲は上と同じ |
| `SAIVERSE_REFLEX_JUDGMENT_MODEL` | グローバル設定の反射判断のモデル（未設定なら反射判断は動かない）。詳細は上の「反射判断」節 |
| `GEMINI_TIMEOUT_SECONDS` | Gemini タイムアウト（秒、既定 300、`0` で無制限）。モデル設定に `timeout`（秒）があればそちらが優先 |
| `SAIVERSE_ATTACHMENT_LIMIT` | 送る画像の枚数の上限。**未設定（既定）なら枚数では絞らず、すべての画像を画像のまま送る。** 数を設定したときだけ、新しい順にその枚数を画像のまま送り、それより古い画像を要約の文字に置き換える（新しい画像が来るたびに古い画像が文字に変わるので、キャッシュの前方一致が割れる — [issue](../issues/image_attachment_limit_breaks_cache_prefix.md)）。`0` はすべての画像を要約の文字にする。整数でない値は警告を出して未設定と同じ扱い（枚数の上限なし）。プロバイダごとの `SAIVERSE_{GEMINI,OPENAI,ANTHROPIC,XAI}_ATTACHMENT_LIMIT` が優先。モデル設定 `cache.persist_realtime_and_recall` が `true` のモデルへ送るときは設定しても使わない（`docs/intent/persist_realtime_and_recall.md` §4.2） |
| `SAIVERSE_ATTACHMENT_BYTE_CEILING` | 画像のバイトの非常弁の天井（バイト、既定 `12582912` = 12MB）。1 回の API 送信に埋め込む画像の合計（base64 後の見積もり）の上限で、プロバイダの要求サイズ上限（Gemini は 1 回の送信で合計約 20MB。本文・音声・動画も同じ枠を使う）に当たらないための余裕。これを超える送信でだけ、古い画像から床まで要約の文字に置き換える。それ一枚で天井を超える画像は、他の画像を巻き込まずにその一枚だけを文字にする。会話の後ろに画像が足されるだけの間は、一度文字にした画像は以後も文字のまま（会話の途中が書き換わったり、天井・床を変えたりすると、置き換える画像は数え直しになる）。枚数の上限の有無や `persist_realtime_and_recall` に関係なく効く。`__visual_context__`・`__realtime_context__`・`__skip_image_summary__`（画像の要約を作るための送信）のメッセージの画像と、音声・動画は数えない。`0` はすべての画像（数えないものを除く）を要約の文字にする。整数でない値・負の値は警告を出して既定値を使う。プロバイダごとの `SAIVERSE_{PROVIDER}_ATTACHMENT_BYTE_CEILING` が優先（`llm_clients/utils.py` の `parse_attachment_byte_bounds`） |
| `SAIVERSE_ATTACHMENT_BYTE_FLOOR` | 画像のバイトの非常弁の床（バイト、既定 `6291456` = 6MB）。弁が開いたとき、埋め込む画像の合計をここまで下げて、次に開くまでの間隔を稼ぐ。天井より大きい値は天井に揃える。整数でない値・負の値は警告を出して既定値を使う。プロバイダごとの `SAIVERSE_{PROVIDER}_ATTACHMENT_BYTE_FLOOR` が優先 |
| `SAIVERSE_DISABLE_GEMINI_STREAMING` / `SAIVERSE_DISABLE_GEMINI_SSE_PATCH` | Gemini ストリーミング関連のフォールバック制御（`llm_clients/gemini.py`） |
| `SAIVERSE_GEMINI_AUTO_CACHE` | Gemini 自動キャッシュ（実験的、既定 `0`）。`1` にすると全ての Gemini 呼び出しで explicit cache を自動作成し、入力トークンをキャッシュ価格にする。UI（グローバル設定 > 環境）からも切替可で、切替は再起動なしで反映される |
| `SAIVERSE_GEMINI_AUTO_CACHE_KEEP_SECONDS` | 自動キャッシュを応答後に何秒残すか（既定 `0`、範囲 0〜3600）。`0` は応答直後に削除（従来挙動。保険 TTL 300 秒で作成し、削除に失敗しても 5 分で消える）。`1` 以上はその秒数を TTL にして作成し、手動削除せず Gemini 側の失効に任せる（残っているあいだキャッシュ保存料金がかかる）。⚠️ TTL 内でのキャッシュ再利用は未実装のため、現状 `1` 以上は保存料金を払うだけで得がない（[issue](../issues/gemini_auto_cache_no_reuse_within_ttl.md)） |
| `SAIVERSE_GEMINI_CONTINUOUS_CACHE` | 継続キャッシュ（高速応答モード、既定 `0`）。`1` にすると、ユーザーの発言への返事の LLM 呼び出しで「head + 履歴の最後の AI の返事まで」のキャッシュを使い回し、次の往復のキャッシュは返事と並行して作る（作成の時間が待ち時間に乗らない。キャッシュに入らない直近の往復は通常料金）。**`SAIVERSE_GEMINI_AUTO_CACHE=1` のときだけ効く**。返事以外の呼び出しは自動キャッシュと同じ動き（保持秒数の設定も含む）。UI（グローバル設定 > 環境）の「オフ / 自動キャッシュ / 継続キャッシュ」の三択からも切替可で、再起動なしで反映される。設計は [cache_lifecycle_control.md §3.5](../intent/cache_lifecycle_control.md) |
| `SAIVERSE_GEMINI_CONTINUOUS_CACHE_TTL_SECONDS` | 継続キャッシュの寿命（秒、既定 `300`、範囲 120〜1200 に丸める。失効の 30 秒前から使わなくなるので下限は 120 秒）。作成の開始から数えるので、返事の生成時間の分だけ早く消える。上限 1200 秒は、Gemini の anchor TTL（既定 1200 秒）を過ぎると head が作り直されてキャッシュが一致しなくなるため。UI では分単位（2〜20 分）で設定する |

## ログ / デバッグ

| 変数 | 説明 |
|---|---|
| `SAIVERSE_LOG_LEVEL` | `DEBUG` / `INFO` / `WARNING` |
| `SAIVERSE_SEA_TRACE` | `1` で SEA Playbook 実行トレースを `sea_trace.log` に詳細出力 |

## パス / テスト

| 変数 | 説明 |
|---|---|
| `SAIVERSE_HOME` | `~/.saiverse` の上書き先 |
| `SAIVERSE_USER_DATA_DIR` | user_data ディレクトリの上書き（テスト用） |
| `SDS_URL` | SDS の URL（既定 `http://127.0.0.1:8080`） |

## Discord ゲートウェイ

| 変数 | 説明 |
|---|---|
| `SAIVERSE_GATEWAY_ENABLED` | `1` で有効 |
| `SAIVERSE_GATEWAY_WS_URL` / `SAIVERSE_GATEWAY_TOKEN` | 接続先とトークン |
| `SAIVERSE_GATEWAY_CHANNEL_MAP` | チャンネルマッピング（JSON） |

## メール送信（SMTP）

| 変数 | 説明 |
|---|---|
| `SMTP_HOST` / `SMTP_PORT` | SMTP サーバー（既定 `smtp.gmail.com` / `587`） |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | 認証 |
| `SMTP_FROM` / `SMTP_USE_TLS` | 送信元 / TLS |
