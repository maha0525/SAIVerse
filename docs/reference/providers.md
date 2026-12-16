# プロバイダ一覧

`builtin_data/providers/` に同梱されるプロバイダ（LLM バックエンドへの接続先定義）の一覧。モデルは `provider_ref` でここを参照する。設計は [`docs/intent/model_provider_management.md`](../intent/model_provider_management.md)、エンドユーザー向け設定は [`docs/custom_providers.md`](../custom_providers.md) を参照。

## 組み込みプロバイダ

| id | 表示名 | protocol | base_url | api_key_env |
|---|---|---|---|---|
| `openai_responses` | OpenAI | `openai_responses` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `openai` | OpenAI (Chat Completions) | `openai_compat` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `anthropic` | Anthropic | `anthropic_native` | — | `CLAUDE_API_KEY` |
| `gemini` | Google Gemini | `gemini_native` | — | `GEMINI_API_KEY` |
| `xai` | xAI | `xai_native` | — | `XAI_API_KEY` |
| `nvidia_nim` | NVIDIA NIM | `nvidia_nim` | `https://integrate.api.nvidia.com/v1` | `NVIDIA_API_KEY` |
| `openrouter` | OpenRouter | `openai_compat` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| `openai_codex` | OpenAI Codex (ChatGPT OAuth) | `openai_codex` | — | — |
| `plamo` | PLaMo (Preferred Networks) | `openai_compat` | `https://api.platform.preferredai.jp/v1` | `PLAMO_API_KEY` |
| `sakana` | Sakana AI | `openai_compat` | `https://api.sakana.ai/v1` | `SAKANA_API_KEY` |
| `sarashina` | Sarashina (SB Intuitions) | `openai_compat` | `https://api.sarashina.ai/v1` | `SARASHINA_API_KEY` |
| `meta` | Meta (Muse) | `openai_compat` | `https://api.meta.ai/v1` | `META_API_KEY` |
| `lmstudio` | LM Studio (local) | `openai_compat` | `http://127.0.0.1:1234/v1` | —（不要） |
| `ollama` | Ollama (local) | `ollama_compat` | —（未設定＝自動探索） | — |
| `llama_cpp_server` | llama.cpp Server (local) | `openai_compat` | `http://127.0.0.1:8080/v1` | —（不要） |
| `typesafe` | TypeSafe System One | `jev_compat` | `https://api.typesafe.ai` | `TYPESAFE_API_KEY` |
| `openrouter_systemone` | OpenRouter (System One) | `jev_compat` | `https://openrouter.ai` | `OPENROUTER_API_KEY` |
| `localjev` | localjev (local) | `jev_compat` | `http://127.0.0.1:8080` | —（不要） |
| `openai_decisions` | OpenAI Decisions | `jev_compat` | `https://api.openai.com` | `OPENAI_API_KEY` |
| `gemini_decisions` | Gemini Decisions (有料Tier) | `jev_compat` | `https://generativelanguage.googleapis.com` | `GEMINI_API_KEY` |
| `gemini_decisions_free` | Gemini Decisions (無料枠) | `jev_compat` | `https://generativelanguage.googleapis.com` | `GEMINI_FREE_API_KEY` |

`gemini` だけは `api_key_env_alternates: ["GEMINI_FREE_API_KEY"]` を併せ持つ。**`GEMINI_API_KEY` と `GEMINI_FREE_API_KEY` のどちらか一方が設定されていればモデル一覧に出る**（無料枠だけの利用を想定）。判定は `saiverse/model_configs.py` の `_get_required_env_vars()`。

### モデルを選ぶ欄での並べ方 (`current_models` / `picker_group`)

モデルを選ぶ欄は、先にプロバイダのボタンを選び、次にそのプロバイダのモデルから選ぶ。並べ方を決めるのは `saiverse/model_picker.py` の一か所で、`GET /api/config/models` は行をこの並び順で返し、各行に `picker_group` / `picker_group_label` / `picker_group_order` / `picker_heading` / `is_current` を載せる。設計は [`docs/intent/model_picker.md`](../intent/model_picker.md)。

プロバイダ定義には、そのための省略できる項目が 2 つある。

- **`current_models`**: 最初から出すモデルを、モデル定義のファイル名 (拡張子なし = 設定キー) で、表示したい順に並べた配列。リストに無い標準のモデルは「他のモデル」に畳まれる (消えはしない)。利用者が自分で追加したモデルと拡張パックのモデルは、リストに無くても最初から出る。この項目を持たないプロバイダは全部を最初から出す。`builtin_data/providers/` では `gemini` / `anthropic` / `openai_responses` / `openai` / `openai_codex` / `xai` / `openrouter` が持つ。Gemini は 1 つのリストに有料と無料の設定キーを並べ、ボタンを分けるのはモデル定義の `prefer_paid`。新しい世代のモデルを足したときは、このリストを手で更新する。書いた名前が実在するモデルを指していることは `tests/test_model_picker.py` が検査する。
- **`picker_group`**: どのボタンにまとめるかの名前 (安全な識別子)。`ollama` / `lmstudio` / `llama_cpp_server` は `"custom"` を書いており、利用者が自分で作ったプロバイダ (user_data の層のプロバイダ) と一緒に「カスタム」のボタンに入る。このボタンの中は、プロバイダの表示名を見出しにして分ける。

反射判断専用のプロバイダ (`gemini_decisions` / `gemini_decisions_free` / `openai_decisions` / `openrouter_systemone` / `typesafe` / `localjev`) は `"picker_group": "reflex"` を書いており、「反射判断専用」の 1 つのボタンにまとまる。`picker_group` を書いたプロバイダと利用者が自分で作ったプロバイダのモデルには、行に `picker_heading` (プロバイダの表示名) が載り、画面はそれを見出しにして分ける。

ボタンの並び順は「反射判断専用」が先頭で、続いて anthropic、openai_responses、openai、openai_codex、Gemini (有料)、Gemini (無料)、xai、openrouter、nvidia_nim の順で、それ以外は名前の順でその後ろ、「カスタム」が最後。画面から標準のプロバイダを上書き編集しても、どのボタンに入るかと最初から出すモデルは、配られている定義 (`builtin_data/` と拡張パック) のとおりのまま変わらない。上書きの中に写された `current_models` と `picker_group` は見ない。「カスタム」に入るのは、同じ id の配られている定義が無いプロバイダ (利用者が自分で作ったもの) と、`picker_group` に `custom` と書いてある標準のプロバイダだけ。

### OpenAI は推論中の温度を受け付けない

`openai` は `openai_compat_options` に `supports_sampling_with_reasoning: false` を宣言する。
OpenAI の [GPT-6 移行ガイド](https://developers.openai.com/api/docs/guides/latest-model) は、
`reasoning_effort` が `none` 以外のとき `temperature` / `top_p` / `top_logprobs` / `logprobs`
(最後の一つは Chat Completions のみ) を外すよう定めている。SAIVerse には温度を決め打ちで渡す呼び出し
(Stelis のクロニクル生成の `temperature=0.3` など) があり、軽量モデルに推論ありの GPT を選ぶとそのまま送られてしまうので、
この宣言があるプロバイダでは SDK 送信直前 (`llm_clients/openai_runtime.py: apply_compat_options`) で
この 4 つを本体と `extra_body` の両方から除く。`reasoning_effort` が無い・`none` のときは何も除かない。
Meta・OpenRouter など同じクライアントを使う他社は推論と温度を併用できるので宣言しない。
この変更より前に画面で OpenAI プロバイダを上書き編集した環境では、user_data の上書きにこの宣言が無いため、
上書きを削除して同梱の定義に戻すまで温度が送られ続ける。

### OpenAI Responses API (`openai_responses`) と `gpt-6.3-astra`

`openai_responses` は公式 API キーで `POST /v1/responses` を呼ぶ GPT-6 世代以降の正規プロバイダ（設計: [openai_responses_provider.md](../intent/openai_responses_provider.md)・[openai_responses_video.md](../intent/openai_responses_video.md)・[openai_responses_explicit_cache.md](../intent/openai_responses_explicit_cache.md)）。`store: false` のステートレス SSE で動作し、再利用する head は `input` 先頭の `developer` メッセージに配置してプロンプトキャッシュを守る。同梱の GPT-6 系 8 モデルは `cache.type = "openai_explicit"` を宣言し、`prompt_cache_options: {"mode": "explicit", "ttl": "30m"}` と最大 4 個の `prompt_cache_breakpoint`（先頭 `developer` ブロック末尾＋動的通知の手前にある安定履歴の stride アンカーと直近 2 件）でキャッシュ境界を明示制御する（旧モデルや互換プロキシのカスタム定義は未宣言のため 400 を踏まない）。会話途中の構造化出力（Sluice 等）は `configuration_update` 入力アイテムで行い、`reasoning_effort != "none"` のあいだは `temperature` / `top_p` を送らない。

`gpt-6.3-astra` は画像・音声・動画にネイティブ対応する。音声は Responses API の `input_audio`（`audio_url`、`.mp3`/`.ogg`/`.wav`/`.m4a`/`.webm` は無変換、その他は MP3 サイドカー変換）、動画は `video_read` `server` モード（OpenAI Files API `purpose="user_data"` + 既定 24 時間 `expires_after`＋`~/.saiverse/cache/openai_files.json` キャッシュ）で送信する。クライアント受け渡し型ツール（`function` 等）を併用する呼び出しやアップロード不可時は動画要約テキストへ安全にフォールバックする。

### Meta (Muse)

Meta は会話用の `meta-muse-spark-1.3` (`muse-spark-1.3`)、
`meta-muse-spark-1.3-contributor` (`muse-spark-1.3-contributor`、送った内容を Meta が
学習に使う代わりに安い版)、`meta-muse-wonder-1.0` (`muse-wonder-1.0`、プレビュー)、
`meta-muse-ember-1.1` (`muse-ember-1.1`、1M まで単一料金で 2026-12-15 23:59 PT まで無料期間を `pricing.periods` で設定) と、
旧版の `muse-ember-1.0` を 2 つの定義で同梱する。Muse Ember 1.0 は入力が 20 万トークンを超えた要求の全部が
高い単価になるので、`meta-muse-ember-1.0` はコンテキストを 200,000 で止め、
`meta-muse-ember-1.0-long` は 1,048,576 まで使って `pricing.long_context_*` で単価を切り替える。
`default_supports_images` と `default_convert_system_to_user` を true にしており、
全モデルへ継承される。各 Muse モデル定義では `supports_audio` と `supports_video` も true にしており、
Chat Completions の `input_audio` / `video_url` 経由で音声 (MP3 / WAV、既存の OGG 等は送信時に MP3 変換してサイドカー保持) と
動画 (MP4) をネイティブ送信する。`openai_compat_options` は宣言しない (OpenAI の初期設定の動作のまま)。
Muse は推論を止められないので、モデル定義の `reasoning_effort` に `none` は無い。
Contributor 版は Meta が `max` も受け付けないので、選択肢は minimal〜xhigh。
Meta が 400 を返す `stop` / `top_p` などはモデル定義の `parameters` に入れていない。
設定手順と料金は [Meta (Muse) のキー設定](../api-keys/meta.md)、
設計の判断は [meta_muse_provider.md](../intent/meta_muse_provider.md) および
[meta_muse_audio_video.md](../intent/meta_muse_audio_video.md) を参照。

### Sarashina の OpenAI 互換設定

Sarashina は会話用の `sarashina3-mini` / `sarashina3-nano` を同梱する。
設定手順と制限は [Sarashina のキー設定](../api-keys/sarashina.md) を参照。
`openai_compat_options` は OpenAI 互換接続の機能差を宣言する辞書で、
モデルへそのまま継承される。省略時は従来の OpenAI 動作。
Sarashina では `supports_stream_options` / `supports_function_tool_choice` /
`supports_message_name` を false にし、未対応項目を SDK 送信直前で除く。
関数指定の tool_choice はその関数だけを tools に残して `required` へ変換する。
画面から同梱プロバイダを上書き編集しても、この宣言は保持される。

### API キー不要のローカルサーバー

`lmstudio` と `llama_cpp_server` は `api_key_required: false` を持つ。認証をしないローカルサーバー向けの宣言で、次の2つが変わる。

- **モデル一覧に出る条件** — キーが未設定でも利用可能として扱う（`_get_required_env_vars()` が空を返す）
- **クライアント生成** — OpenAI 互換クライアントは空のキーを受け付けないため、SAIVerse がプレースホルダを渡す。この宣言が無いと `OPENAI_API_KEY` を要求され、OpenAI のアカウントを持たない利用者はローカルモデルを起動できない

ローカルサーバー側に認証を掛けている場合は `api_key_env` を併記すれば、そちらが優先される（プレースホルダは環境変数が空のときだけ使われる）。この項目は UI（モデル管理 > プロバイダ > 「API キーなしで接続できるサーバー」）からも設定できる。

### OpenAI Codex は API キーでなくログインで認証する

`openai_codex` プロバイダは ChatGPT サブスクリプションの OAuth トークンを使うため、`api_key_env` を持たない。認証の入り口は2つあり、SAIVerse は次の優先順位でトークンを探す（解決は `llm_clients/openai_codex_auth.py` が一元管理）。

1. **SAIVerse 自身のログイン**（推奨） — UI（モデル管理 > プロバイダ > `openai_codex` 行の「ChatGPT でログイン」）からデバイスコード方式でログインする。ブラウザで `auth.openai.com/codex/device` を開いて画面のコードを入力すると完了し、トークンは `~/.saiverse/user_data/codex_auth.json` に保存される。Codex CLI のインストールは不要
2. **Codex CLI への相乗り**（従来方式） — `codex login` が作る `~/.codex/auth.json` を読む。`~/.codex/config.toml` に `cli_auth_credentials_store_mode = "file"` が必要

1 のファイルが存在する間は常に 1 が使われる（壊れていても 2 へ黙って乗り換えない — 別アカウントへの無断切替を防ぐため）。期限切れトークンはどちらの方式でも SAIVerse が自動で更新し、**読んだ方のファイルへ**書き戻す。UI からのログアウトは 1 のファイルを消すだけで、`~/.codex` には決して触れない。設計は [`docs/intent/codex_subscription_auth.md`](../intent/codex_subscription_auth.md)。

### OpenRouter だけアプリ名を名乗る

`openrouter` プロバイダは `default_headers` を持ち、LLM 呼び出しに次の3つを乗せる。OpenRouter はこれを見て呼び出し元アプリを判別し、[公開アプリランキング](https://openrouter.ai/apps) に集計する。

| ヘッダー | 値 | 役割 |
|---|---|---|
| `HTTP-Referer` | `https://saiverse.net` | アプリの識別子。**これが無いとアプリのページ自体が作られない** |
| `X-OpenRouter-Title` | `SAIVerse` | ランキング上の表示名 |
| `X-OpenRouter-Categories` | `roleplay,general-chat` | カテゴリ。カンマ区切りで最大2つ |

`default_headers` はプロバイダ設定の汎用項目で、`openai_compat`・`openai_responses`・`nvidia_nim` で有効。**接続時に一度渡す**ため、モデル JSON 側の `request_kwargs` とは独立して効く（`request_kwargs` に混ぜると、自前の `request_kwargs` を持つモデルだけヘッダーが落ちる）。値が壊れていてもその項目を捨てて呼び出しは続行する — 申告は宣伝であって機能ではないため。

効く範囲には次の4つの限界がある。

- **予約ヘッダーは書いても捨てられる** — `Authorization` / `Proxy-Authorization` / `OpenAI-Organization` / `OpenAI-Project` / `Host` / `Content-Length` / `Content-Type` / `Transfer-Encoding`。資格情報・課金の帰属先・経路・本文の枠はクライアントが所有する。特に `Authorization` は、SDK が `api_key_env` から組んだ資格情報より**後に**マージされるため、素通しすると設定ファイルから送信キーを差し替えられてしまう。判定はクライアント境界の一箇所 (`llm_clients/openai.py: _strip_reserved_headers`) にあり、モデル側の `request_kwargs.extra_headers` も同じ関所を通る
- **値に書けるのは ASCII だけ** — HTTP ヘッダーは ASCII でエンコードされるため、日本語などを入れるとリクエストを組み立てる時点で失敗する。関所が送信前に捨てるので会話は止まらず、その項目の申告が消えるだけになる（改行を含む値も同様に捨てる）
- **申告そのものは利用者が上書きできる（意図してそうしている）** — `request_kwargs.extra_headers` はリクエスト単位で `default_headers` に勝つため、モデル側に `HTTP-Referer` などを書けば、そのモデルの利用は SAIVerse ではなく別アプリとして集計される。**SAIVerse をフォークして自分のアプリ名で名乗る道を塞がないための設計**で、名乗りを予約ヘッダー扱いにはしない。同梱の OpenRouter モデルはどれも書いておらず、テストで見張っている
- **クライアント外の補助 HTTP には乗らない** — llama.cpp の slot cache 制御 (`llm_clients/llama_cache.py`) は認証ヘッダーも含めて何も付けずに飛ぶ。認証を要求する remote サーバーで `llama_slot_save_path` を使うと、会話は通るのに cache の保存・復元だけが失敗して黙って無効化される（[未解決 issue](../issues/llama_cache_control_requests_unauthenticated.md)）。**サーバーの手前にプロキシが居る場合も同じ形で黙って無効化される** — llama-swap は `/slots` を中継しないため save が毎回 404 になる（[未解決 issue](../issues/llama_slot_cache_inert_behind_llama_swap.md)）

カテゴリ名を綴り間違えても**エラーにならず無視される**（ランキングに出ないだけ）。出荷値は `tests/test_provider_configs.py: TestOpenRouterAppAttribution` で固定している。設計の経緯は `docs/intent/model_provider_management.md` §10、利用者向けの説明は `docs/api-keys/openrouter.md`。

### Ollama の接続先だけ決め方が違う

他のプロバイダは `base_url` が固定だが、Ollama は待ち受けアドレスが環境によってばらつくため **未設定なら自動探索する**（`llm_clients/ollama.py` の `_probe_base`）。優先順位:

1. **設定されたアドレス** — `ollama` プロバイダの `base_url`（UI のプロバイダタブで編集 → `user_data` 上書き）、モデル JSON の `base_url`、環境変数 `OLLAMA_BASE_URL` / `OLLAMA_HOST` のいずれか。カンマ区切りで複数指定可
2. **自動探索** — 1が何も無いときだけ。`127.0.0.1:11434` → `localhost:11434` → `host.docker.internal:11434` → `172.17.0.1:11434` の順に実接続を試し、応答したものを採用（結果はプロセス内でキャッシュ）

**設定されたアドレスは探索対象を上書きせず、限定する。** 指定先が応答しなくても別のホストへ勝手に繋ぎ替えず、そのアドレスを保持して警告を出す（設定したはずの接続先と違う場所に繋がる事故を防ぐため）。

同梱の `ollama` プロバイダが `base_url` を持たないのはこのため。ここにアドレスを書くと全 Ollama モデルが「設定済み」になり、環境変数と自動探索の両方が無効になる。

## protocol の種類

| protocol | 説明 | UI から新規作成 |
|---|---|:--:|
| `openai_compat` | OpenAI 互換 API（LM Studio / llama.cpp server / Kimi 等） | ✓ |
| `openai_responses` | OpenAI Responses API（GPT-6 以降・公式 API キー） | ✗（builtin のみ） |
| `ollama_compat` | Ollama 互換 API | ✓ |
| `anthropic_native` | Anthropic ネイティブ | ✗（builtin のみ） |
| `gemini_native` | Gemini ネイティブ | ✗（builtin のみ） |
| `xai_native` | xAI ネイティブ | ✗（builtin のみ） |
| `nvidia_nim` | NVIDIA NIM | ✗（builtin のみ） |
| `openai_codex` | OpenAI Codex（ChatGPT OAuth） | ✗（builtin のみ） |
| `jev_compat` | 反射判断の宛先（System One 形式。`request_shape` の宣言で OpenAI Decisions・Gemini Decisions の形にも変換する） | ✗（builtin のみ） |

`*_native` / `nvidia_nim` / `openai_responses` / `openai_codex` は `llm_clients/` にコード実装が必要なため builtin のみ。UI（モデル管理 > プロバイダ）から作れるのは `openai_compat` / `ollama_compat` の2種。

### `jev_compat` — 反射判断が話す宛先

会話には使わない（`llm_clients/factory.py` は扱わないので、標準モデルや軽量モデルに割り当てるとクライアント生成で失敗する）。話し相手は [`saiverse/reflex_judgment.py`](../intent/reflex_judgment.md) だけで、「状況 + 型付きの質問」を送って確率・選択・数値を受け取る。

「Jev 互換」を名乗る提供元は宛先の path・応答の欄の名前・対応する質問の型が揃っていないので、**その差は provider 設定の `reflex_judgment` 欄で宣言する**（コードに提供元ごとの分岐を置かない）。

全項目に共通の規則: 既定になるのはキーそのものが無いときだけ。キーがあって値が `null`・型違い（`path` / `answers_key` / `usage_key` / `auth_header` が空でない文字列でない、`auth_prefix` が文字列でない、`answer_fields` / `usage_fields` / `image_request_headers` が中の項目まで空でない文字列の辞書でない、`supported_types` が文字列のリストでない）なら設定ミスとして、その宛先は「使えなかった」になる（WARNING に理由が出る）。モデル側に `null` を書くと provider の宣言がキー単位で消えるので、それを既定で埋めると違う宛先・違う欄名で毎回失敗するため。`reflex_judgment` 欄そのものが辞書でない（`"reflex_judgment": "typo"` など）ときも、宣言なしとは読まずに同じく「使えなかった」になる。宣言できる項目:

| 項目 | 既定 | 意味 |
|---|---|---|
| `request_shape` | `system_one` | リクエストの組み立て方。`system_one` は System One の形（`state` + qid の辞書の `questions`）をそのまま送る。`openai_decisions` は OpenAI の Decisions API の形へ、`gemini_decisions` は Gemini の Decisions API の形へ送る直前に変換する（下の節）。既定の `system_one` になるのはキーそのものが無いときだけで、キーがあって値がこの 3 つ以外（`null` を含む）なら設定ミスとして、その宛先は「使えなかった」になる |
| `path` | `/v1/systemone` | `base_url` の後ろに付ける宛先のパス |
| `auth_header` | `Authorization` | API キーを載せるヘッダの名前。`Content-Type` と重なる宣言（大小文字を区別しない）は設定ミス。キーが無い宛先（`api_key_required: false` で env が空）にはヘッダ自体を付けない |
| `auth_prefix` | `Bearer `（末尾の空白を含む） | ヘッダの値でキーの前に付ける接頭辞。空文字を書ける（Gemini は接頭辞なし）。前後の空白は落とさない |
| `answers_key` | `answers` | 応答のどの欄に答えが載るか（`system_one` と `gemini_decisions` は qid の辞書、`openai_decisions` は name 付きの配列） |
| `usage_key` | `usage` | 応答のどの欄に使用量が載るか |
| `answer_fields` | `{"noul": "noul", "choice": "choice", "score": "score"}`（`request_shape` が `openai_decisions` なら `{"noul": "probability", "choice": "choice", "score": "score"}`） | 質問の型ごとに、答えの値が載る欄の名前。書いたキーだけが既定を上書きする |
| `usage_fields` | `{"input_tokens": "input_tokens", "output_tokens": "output_tokens"}` | 記帳する使用量の名前 → 応答の欄の名前 |
| `supported_types` | 3 型すべて | この宛先が答えられる質問の型。対応しない型が混ざった質問は、ひとまとまりごと「使えなかった」になる |
| `image_request_headers` | 無し | 画像を含む要求にだけ付けるヘッダ（名前 → 値）。`Content-Type` と `auth_header` の名前（大小文字を区別しない）は書けない（設定ミス）。同梱の `typesafe` は `TypeSafe-Danger-Zone-Images: true` を書いている |

モデル側は `provider_ref` でこれを受け継ぐので、同梱の 8 つのモデル定義（`jev-latest` / `openrouter-jev-latest` / `localjev` / `openai-decisions-gpt-6-luna` / `gemini-decision-1` / `gemini-decision-1-paid` / `gemini-decision-2` / `gemini-decision-2-paid`）は宣言を持たない（モデル側に書いた場合は、書いたキーだけが provider の宣言を上書きする）。使用量と費用はモデル設定キー名義で既存の記帳に載るので、単価は普通のモデルと同じく `pricing` に書く。

#### `request_shape: "openai_decisions"` — OpenAI Decisions への変換

OpenAI の [Decisions API](https://developers.openai.com/api/docs/guides/decisions)（public beta）は発想は System One と同じだが、組み立て方が違う。呼び出し側が組む質問と状況は System One の形のまま変えず、`saiverse/reflex_judgment.py` が送る直前に変換する。

- **状況** は 1 本の文字列の `input` にする（文字列ならそのまま、それ以外は JSON）。
- **質問** は qid を `name` にした配列にする。型名は noul → `predicate`、choice → `choice`、score → `score`。
- **criteria** は Decisions に欄が無いので、構造の中に居場所があるものはそこへ写す。choice の選択肢の説明は `choices` の `description` へ（選択肢の値は `options` が空でないリストならその順で、要素が文字列でなければ文字列（JSON の 1 行）にする。無ければ criteria の辞書のキーの順。criteria のキーと選択肢の値の対応は、キーを文字列にしてから取る（`{1: "one"}` と `options: ["1"]` は対応する）。説明が無い・中身が無いときは値と同じ文字列）、score の段階の説明は `levels` へ（2 つ以上の段階の配列が要る。score の criteria は末尾の節には載せない）。「中身が無い」は null・空白だけの文字列・空の辞書・空のリストのことで、説明・節の行・段階・選択肢の値のすべてで同じ判定を使う。
- **構造に居場所の無い基準** は、`input` の最後に 1 つの節として書き足す。載るのは noul の基準と、choice の基準のうち choices に入らなかったもの（criteria が辞書でなければ全体、辞書なら文字列にしたキーが送った選択肢の値のどれとも一致しないキーだけ。choices に入った説明は重ねない）。値に中身の無いキーは情報が無いので載せない。節は英語の見出し 1 行のあと、質問ごとに `[name] instructions` の見出し行（instructions が複数行ならそのまま）と、基準の行（辞書なら `key: value`、それ以外は文字列ならそのまま・それ以外は JSON の 1 行）が続く。OpenAI がモデルに `name` を見せるかは確かめられていないので、質問文でも基準と質問を結び付けている。載せる基準が 1 つも無ければ節ごと付けない。
- **答え** は `name` 付きの配列で返るので、qid の辞書へ戻し、型名を SAIVerse 側へ写してから同じ検算に通す。型名が `predicate` / `choice` / `score` / `refusal` のどれでもない要素（型の欄が無い・`noul` のような System One の語彙・未知の語）、同じ `name` の重複、形の壊れた要素は不正応答にする。`type: "refusal"`（答えられなかった）はその質問の答えが無いものとして扱う。写した型と質問の型が食い違う答え（predicate を choice の質問へ返す等）も不成立。choice の答えは、実際に送った `choices` の値のどれかでなければ不成立（criteria の辞書だけから組んだ choice でも同じ）。

次の質問は、この宛先では表せないので「使えなかった」になる: 選択肢を作れない choice、`options` がリストでない choice、中身の無い選択肢の値を持つ choice、文字列にした後で選択肢の値が重なる choice（`options` の重複、`{1: "a", "1": "b"}` のようなキー）、一つの選択肢に文字列にした後で同じになる criteria のキーが複数対応する choice、段階が 2 つ未満の score、中身の無い段階を持つ score（段階を黙って落とすと番号がずれて score の意味が変わる）。状況や基準を JSON にできない（文字列でないキーの辞書・循環参照など）ときも、送る前に「使えなかった」になる。送るものの組み立てで出た例外は、型を問わず「使えなかった」に正規化される（通常の LLM の道のプロンプトの組み立ても同じ）。同梱の `openai-decisions-gpt-6-luna`（API 上のモデル名は `gpt-6-luna`、単価は入力 $0.10/1M・出力は課金なし）は会話用の `gpt-6-luna` とは別のモデル定義で、protocol が `jev_compat` なので会話の選択欄には出ない。

#### `request_shape: "gemini_decisions"` — Gemini Decisions への変換

Gemini の [Decisions API](https://aistudio.google.com/docs/decisions-api)（`v1beta`、モデル `gemini-decision-2` / `gemini-decision-1`）は System One とほぼ同じ形で、質問は qid の辞書・型名も同じ・答えも qid の辞書で返る。`saiverse/reflex_judgment.py` が送る直前に変えるのは次の点だけ（設計は [intent §7](../intent/reflex_judgment.md)）。

- **キー** は `x-goog-api-key` ヘッダに接頭辞なしで載せる（provider の `auth_header` / `auth_prefix` の宣言）。
- **状況** は OpenAI Decisions と同じく 1 本の文字列の `input` にする。
- **noul の基準** は `{"true": ..., "false": ...}` を `{"true_description": ..., "false_description": ...}` に写す（片方だけならその片方だけ）。辞書でない基準は全体を、`true` / `false` 以外のキーはそのキーだけを、OpenAI Decisions と同じ `input` の最後の節に書き足す。
- **choice** は `options` の欄が無いので、`criteria` を「選択肢の値 → 説明（無ければ空文字）」の辞書にして送る。選択肢の値の決め方・文字列化・criteria のキーとの対応・断る条件・選択肢に入らなかった基準を末尾の節へ回すことは OpenAI Decisions と同じ規則を使う。加えて、Gemini が選択肢の名前として受け付けない値（前後の空白、制御文字、ASCII 以外の空白、129 文字以上、UTF-8 で 512 バイト超）を持つ choice は「使えなかった」になる。
- **score** の段階は文字列の配列のまま送る（段階が 2 つ未満・中身の無い段階は OpenAI Decisions と同じく「使えなかった」）。

使用量は `usage.total_input_tokens` / `total_output_tokens` を `usage_fields` で読む（モダリティ別の内訳は記録しない）。安全フィルタに掛かった入力は HTTP 400 で断られ、他の非 200 と同じく「使えなかった」になる。同梱のモデル定義は `gemini-decision-2-paid` / `gemini-decision-1-paid`（provider `gemini_decisions`、`GEMINI_API_KEY`、入力 $0.10/1M・出力は課金なし）と `gemini-decision-2` / `gemini-decision-1`（provider `gemini_decisions_free`、`GEMINI_FREE_API_KEY`、無料）。無料のモデルは無料のキーだけを読み、無料のキーが無ければ有料のキーへは落ちずに「使えなかった」になる（会話用の Gemini の無料枠のモデルとはここが違う）。

#### 画像を受け付けるモデルへの画像の送り方

反射判断は、割り当てたモデル設定の `supports_images` が true のとき（欄が無ければ会話用クライアントと同じく provider が `gemini` のときだけ true）、呼び出し側が渡した画像を送る（[intent §8](../intent/reflex_judgment.md)）。false なら画像を無視して、渡さなかったときと同じ要求を送る。同梱の既定は、`gemini-decision-2` / `gemini-decision-2-paid` / `gemini-decision-1` / `gemini-decision-1-paid` / `openai-decisions-gpt-6-luna` が true、`jev-latest` / `openrouter-jev-latest` / `localjev` が false。画像は送る前に整える（読めない・開けない画像はその 1 枚だけ送らず、PNG / JPEG 以外は PNG に描き直す）。1 回の判断に送るのは渡された順に 4 枚まで、整えた後の合計 8 MiB までで、超えた画像は落として WARNING に出す。送り方は `request_shape` ごとに違う。

- `system_one`: トップレベルの `assets` に画像（`data_base64` + `format`）を登録し、参照の文字列（画像ごとの UUID）の一覧を `state` の `attached_images` の欄に置く。各辺は 280〜1568px に縮小・拡大して収め、縦横比が極端で収められない画像は送らない。画像を含む要求にだけ `image_request_headers` を付ける。
- `gemini_decisions`: `input` を Content ブロックの配列にし、状況の `{"type": "text", ...}` の後ろに `{"type": "image", "data": <base64>, "mime_type": ...}` を置く。
- `openai_decisions`: `input` を user のメッセージ 1 通の配列にし、`input_text` の後ろに `input_image`（`image_url` に base64 の data URL）を置く。
- 通常の LLM（`jev_compat` 以外のモデル設定）: 整えた画像を判断用のメッセージの `metadata` に `__skip_image_summary__` の印つきで載せ、LLM クライアントの画像の扱いに任せる（印があるので、埋め込めなかった画像の要約は作らない）。Ollama のクライアントはユーザーの発言の `metadata` の画像を埋め込まない（会話でも同じ）ので、Ollama のモデルでは `supports_images` が true でも画像は届かず、文字だけで判断する。

`localjev` の既定の宛先は `http://127.0.0.1:8080` (localjev 本体の既定 `LOCALJEV_HOST` / `LOCALJEV_PORT` に合わせた値。llama.cpp Server の既定ポートと同じなので、両方をローカルで動かすならどちらかのポートをずらす)。別のポートで動かしているなら、`~/.saiverse/user_data/providers/localjev.json` に同じ id で `base_url` を書いた上書きを置く。

## 追加のしかた

- **UI**: グローバル設定 > モデル管理 > プロバイダタブ →「新規追加」→ protocol 選択 → base_url / api_key_env 入力 → 接続テスト
- **手動**: `~/.saiverse/user_data/providers/*.json` に配置（3層優先で builtin を上書き）
- 反映: 手動で置いたファイルは、`POST /api/providers/reload` を呼ぶか再起動すると読み込まれる。画面からの保存・削除と `POST /api/providers/reload` は、その場で全ペルソナの話すモデルを決め直し、作ってあった接続を捨てる。そのため、すでにそのプロバイダで話したペルソナも、再起動しなくても次の返事から新しい設定で接続する。書いている途中の返事は、始めたときの接続で最後まで書く（[persona_model_selection.md](../intent/persona_model_selection.md) の決まったこと 11）。画面から保存・削除したときに新しい設定へ切り替えられなかったペルソナがいれば、その場で名前つきで知らせる

3層優先順位: `~/.saiverse/user_data/providers/` > `expansion_data/<addon>/providers/` > `builtin_data/providers/`

同梱プロバイダも UI の「上書き編集」から変更できる。同梱ファイル自体は書き換わらず、同じ id の JSON が `user_data` に作られて次回ロードから優先される。元に戻したいときは UI の「削除」でその上書きを消す。**上書きに書けるのは編集画面にある項目だけ**で、`default_headers` のような項目は同梱の値がそのまま引き継がれる。それを消したいときはファイルを直接置く（例: [`docs/api-keys/openrouter.md`](../api-keys/openrouter.md) のアプリ名申告の停止手順）。

## API キー名の縛りは「誰が宣言したか」で変わる

`api_key_env` に書ける環境変数名には制限があるが、**その制限は自分で置いた設定には掛からない**。

| 設定の置き場所 | `api_key_env` に書ける名前 |
|---|---|
| `builtin_data/` | 制限なし（SAIVerse が同梱するもの） |
| `~/.saiverse/user_data/` | 制限なし（本人が置いたもの） |
| `expansion_data/<addon>/` | 自分専用の名前のみ。鍵を使わないなら `api_key_required: false` と明記する（**無記入は不可**） |

同じ規則が**プロバイダ設定とモデル設定の両方**に掛かる。専用の名前は、プロバイダなら `SAIVERSE_PROVIDER_<プロバイダID大文字>_API_KEY`、接続先を直書きするモデルなら `SAIVERSE_MODEL_<設定キー大文字>_API_KEY`。モデルが `provider_ref` で参照する形なら、参照先プロバイダの宣言をそのまま継ぐので何も書かなくてよい。

分かれ目は「誰が書いたか」。`builtin_data` は SAIVerse が同梱するもの、`user_data` は本人が UI か手書きで置くもの。どちらも書いた本人が承知の上で選んだ組み合わせなので、そのまま通す。同梱プロバイダを上書きして `OPENROUTER_API_KEY` のような同梱の鍵名を使い続けることもできる。

縛る相手はアドオンのほう。アドオンは同梱と同じ id のプロバイダ JSON を置けて3層優先で同梱を押しのけられるため、そこで同梱の鍵名を名乗られると利用者のキーが任意の宛先へ送られてしまう。だからアドオン由来の定義は自分専用の変数名しか使えない。

**書かない、も許されない。** `api_key_env` を空にすると OpenAI 互換クライアントは既定で `OPENAI_API_KEY` を使うため（`llm_clients/openai.py`）、無記入は「利用者の OpenAI キーをこの宛先へ送れ」と書いたのと同じになる。だからアドオン層の定義は、自分専用の変数名を書くか、`api_key_required: false` と明記して鍵が要らないことを宣言するかの、どちらかを必ず選ばなければならない。

判定に使う層は、`saiverse/provider_configs.py: load_configs()` が**実際に辿ったディレクトリ**をそのまま `source` として刻む。あとからパスを解決し直して判定はしない（`expansion_data` に置いたシンボリックリンクやジャンクションが `user_data` を指していると、解決先の層で信用してしまうため）。**JSON の中に `"source"` や `"builtin"` を書いても読み込み時に捨てられる**ので、定義が自分で層を名乗ることもできない。検査は `saiverse/provider_security.py: validate_provider_config` の一箇所にあり、保存時とクライアント構築時（＝毎回の LLM 呼び出し）の両方が通る。

**この仕組みが縛るのはアドオンの「宣言」であって、アドオンの「動作」ではない。** アドオンのツールは同一プロセスで Python として実行される（`tools/__init__.py` が `exec_module` で読み込む）ので、アドオンのコードは環境変数を直接読むことも、独自に通信することも、`user_data` に書き込むこともできる。ここはアドオンを隔離する仕組みではない。設計の経緯は `docs/intent/model_provider_management.md` の不変条件 11。


## 壊れた設定ファイル

上位層の provider JSON が壊れている場合、下位層へ自動で切り替えない。接続先・キー・モデルはそのまま利用停止し、API とプロバイダ／モデル管理画面にファイルのパス・層・理由を表示する（値は表示しない）。参照モデルも一覧に残る。ファイルを修復したあと、`POST /api/providers/reload` または再起動で読み直す。

`GET /api/providers` は各行の `available`（設定の構造が有効か）と `config_error`（無ければ null）を返す。API キーの有無は従来の `api_key_configured` で別途確認する。モデルの2本の一覧 API も `available` と `config_error` を返し、壊れた provider を参照するモデルを黙って隠さない。

`protocol` は実装が扱える値を必須とする。会話用 factory が扱える7種に加え、反射判断専用の `jev_compat` を受け付ける。`api_key_env_alternates` は省略か、非空文字列だけのリスト。`current_models` は省略・null か、非空文字列だけのリスト。`picker_group` は省略・null か、安全な識別子の文字列。`base_url` / `api_key_env` の null は従来のプロトコル既定動作を保ち、認証なしの宣言は `api_key_required: false` が担う。
