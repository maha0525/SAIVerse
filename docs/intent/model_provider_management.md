# Intent: モデル＆プロバイダ管理 UI

**ステータス**: 実装完了（Phase 1-4 完了、2026-05-11）。実機検証はまはー側で実施。§10（アプリ帰属ヘッダー）は実装済み・実機検証待ち。§12（プロバイダタブの API キー入力）は実機検証まで完了（2026-10-02）。§1 の不正なプロバイダ定義の利用停止・可視化は検証待ち（隔離回帰まで完了、develop へマージ済み・実機確認待ち）。§F の接続テスト診断の秘匿化は検証待ち（隔離回帰まで完了、コードレビュー・実機確認待ち）。

## これは何か

LLM プロバイダとモデル設定を、ユーザーが UI から完結的に追加・編集・複製・削除できるようにする。具体的には:

1. **カスタムプロバイダの UI 追加**: Kimi (Moonshot) / LM Studio / llama.cpp サーバーなど、OpenAI 互換または Ollama 互換のエンドポイントを `~/.saiverse/user_data/providers/<id>.json` として UI から作成
2. **モデルファイルの UI 編集**: builtin/expansion のモデルを UI から「編集」「複製」操作で `~/.saiverse/user_data/models/<id>.json` に派生させる
3. **チャット UI からの永続化**: `ChatOptions` で調整中の thinking_effort / cache TTL / parameters を「別名で保存」「上書き保存」でモデルファイル化
4. **接続テスト**: 新規プロバイダ作成時にエンドポイントへの疎通確認を 1 クリックで実行

## なぜ必要か

### 問題1: カスタムプロバイダ追加の敷居が高い

ユーザーから寄せられている「Kimi API と接続したい」「LM Studio と接続したい」「llama.cpp サーバーと接続したい」という要望に対し、現状の解決策は **モデル JSON を手動で書いてもらう** しかない。具体的な敷居:

- `~/.saiverse/user_data/models/` の存在を知る必要がある
- `provider`, `base_url`, `api_key_env`, `context_length`, `parameters` 等のスキーマを把握する必要がある
- API キーは別途 `.env` ファイルに環境変数として設定する必要がある
- 1つのプロバイダで複数モデルを使いたい場合、各モデル JSON に同じ `base_url` / `api_key_env` を重複記述する必要がある

OpenAI 互換 API を提供するサービス・ローカル LLM サーバーは今後も無限に増える（vLLM、SGLang、LiteLLM proxy、OpenRouter、Together AI、Fireworks 等）。その都度モデル JSON 手書きを案内するのは持続不能。

### 問題2: 既存モデル設定の編集が面倒

builtin モデル（例: `claude-opus-4-7.json`）の thinking_effort、cache TTL、temperature 等をユーザーが恒久的に変えたい場合、現状の手順は:

1. `builtin_data/models/claude-opus-4-7.json` を `~/.saiverse/user_data/models/` にコピー
2. テキストエディタで開いて該当フィールドを編集
3. `python scripts/...` で reload するか、サーバー再起動

これも UI で完結するべき作業。さらに、チャット UI で `ChatOptions` から調整した値（thinking_effort や cache 設定）は **その場限り** で、永続化したければ上記手順を別途踏む必要がある。試行錯誤と保存が分断されている。

### 問題3: プロバイダ情報がモデル JSON に分散

現状、`base_url` / `api_key_env` / `request_kwargs` / `convert_system_to_user` など **プロバイダ単位で共通の情報** を各モデル JSON に直書きしている (`saiverse/model_configs.py:80-200` 周辺の `factory.py` 分岐参照)。例えば LM Studio で 5 つのモデルを使うと、5 つの JSON に同じ `base_url: http://localhost:1234/v1` が重複する。LM Studio のポートを変更したくなったら 5 ファイル全部直す必要がある。

### 問題4: factory.py がプロバイダごとに if-elif で分岐

`llm_clients/factory.py:53-219` は `provider == "openai"`, `"anthropic"`, `"gemini"`, ... と分岐している。新しい「カスタム互換系」プロトコルを増やすには、Python コードに分岐を足す必要があり、UI 完結にならない。

## 守るべき不変条件

### 1. 3 層優先順位は維持する

`user_data/` > `expansion_data/` > `builtin_data/` の優先順位は、プロバイダ JSON ・モデル JSON ともに維持する。

**不正なプロバイダ定義の扱い**（[issue](../issues/malformed_provider_json_breaks_provider_list.md)）:

- **利用者が頼れる結果**: 上書きが壊れたとき、接続先・キー・モデルを勝手に切り替えない。その provider と参照モデルを「設定ファイルが壊れているため利用不可」と表示し、関係ない一覧とモデルは使えるままにする。ファイル自体は変更しない。
- **経路と責任**: 3 層の JSON 候補 → provider loader の検査と優先解決 → model loader の `provider_ref` 解決 → API / 管理画面 / 可用性判定 → 接続直前の検査。壊れた上位定義もファイル名と ID を占有する。読めない ID は filename stem を使い、同名の下位定義からは ID の対応だけを取り、接続情報は一切採用しない。全消費者が同じ停止状態を見る。
- **型の境界**: 根は辞書、ID は保存時と同じ英数字・`_`・`.`・`-` の非空識別子。`display_name` は省略時に ID を使い、明示 `null` と誤型は拒否する。`protocol` は実装の対応集合に含まれる文字列を必須とする（会話 factory の対応集合と、別実装を持つ反射判断専用 `jev_compat`）。`api_key_env_alternates` は省略、または非空文字列のみのリスト。`current_models` は省略・`null`、または非空文字列のみのリスト。`picker_group` は省略・`null`、または ID と同じ形の識別子。`base_url` / `api_key_env` の明示 `null` は任意項目として許す。`null` 自体は「認証なし」の宣言ではなく、手元の OpenAI 互換サーバーでは `api_key_required: false` が SDK のダミーキー利用を指定する。
- **運用**: API とプロバイダタブに、壊れたファイルの絶対パス・辿った層・理由を表示する。生の不正値、JSON 本文、例外本文、接続先・キー値は診断に含めない。参照モデルは一覧に残し、同じ理由を表示する。provider/model の原子的スナップショット公開は別課題だが、接続直前には現在の provider も検査し、古いモデル解決結果から壊れた設定を使わせない。
- **検証する旅程**: 同名 / 別名同一 ID / 同名異 ID / 三層の衝突、読めない JSON、null・誤型・未知 protocol・代替キー名を隔離ファイルから実ローダーへ通す。両モデル API に利用不可の参照モデルが残り、接続生成前に停止すること、修復後の reload で同じモデルが復帰することを確認する。外部 API や本番ペルソナは起動しない。

### 2. 既存モデル JSON は引き続き読める

すでに 100+ 個ある `builtin_data/models/*.json` には `provider` / `base_url` / `api_key_env` が直書きされている。新スキーマ `provider_ref` を追加するが、**直書きフィールドが指定されていればそれを優先**し、`provider_ref` のみが指定されている場合に参照先 JSON から継承する。後方互換は完全に維持。

### 3. API キー本体は環境変数のまま

UI 上で管理するのは「どの環境変数名（`api_key_env`）を使うか」だけで、キーの値そのものは `.env` ファイルまたは OS 環境変数で持つ。理由:

- キー値を JSON / DB に保存すると、バックアップ・git 管理・スナップショット時の漏洩リスクが上がる
- 現状の `GlobalSettingsModal` の環境変数タブが既に env 変数管理 UI を提供している（`api/routes/config.py` の `model_roles` 経由）。同じ仕組みに乗せれば追加のセキュリティ設計が不要
- env 変数方式なら CI/CD・Docker 環境でも標準的な扱いができる

### 4. builtin / expansion は不可変

builtin と expansion 配下の JSON はユーザー操作で書き換わってはいけない。「編集」アクションは常に **user_data へのコピーを作ってから編集** する。これにより:

- アップデート（`update.bat` の git pull）でユーザー編集が消えない
- expansion パッケージの更新が安全
- 「リセット」操作 = user_data の派生ファイルを削除するだけで済む

### 5. プロバイダ参照は 1 段階のみ

モデル JSON が参照するプロバイダは 1 段（`provider_ref: "lmstudio"`）のみ。プロバイダがさらに別プロバイダを参照する多段継承は許可しない。理由はループ検出やデバッグの複雑性に対するコスト効果が薄いため。

### 6. UI から作成可能なプロトコル範囲

Phase 1 では **OpenAI 互換** と **Ollama 互換** のみ。Anthropic 互換 / Gemini 互換 / ネイティブ llama.cpp / Codex OAuth 等は builtin プロバイダとして固定で同梱し、UI 作成対象外。Anthropic 互換 API（DeepSeek-Anthropic 互換等）は将来対応の余地として設計に残す。

### 7. プロバイダ削除時のモデル整合性

プロバイダを削除すると、それを参照するモデル JSON は壊れる。削除前に **参照しているモデル一覧を表示し、ユーザーに確認** を取る。強制削除した場合のモデル側の挙動は「ロード時に警告ログを出してスキップ」（既存の `model_configs.py:34` の missing field 扱いに準拠）。

### 8. チャット UI の試行錯誤体験を壊さない

`ChatOptions` の操作感は変えない。「別名で保存」「上書き保存」ボタンは追加するが、既存のスライダー・入力欄の挙動・即時反映は維持。詳細編集は別 UI に飛ばすことで、チャット UI 自体の情報密度を増やさない。

モデル編集の閾値 (watermark) 設定は専用欄が単独所有する。追加設定 JSON に書いた閾値 (watermark) は、保存時に空の専用欄へ引き取り (null は `none`)、入力済みの専用欄を優先する。引き取り後は JSON の同名キーを除き、保存失敗後に欄を空にしても復活させない。編集・複製の読み込み時に専用欄へ写せない型 (文字列・真偽値・配列・オブジェクト) は、元の値のまま JSON に残し、保存時の入力エラーで知らせる。既存モデルの読み込み → 画面入力 → 専用欄 → 保存 API → user_data のモデル定義という経路で、ユーザーの指定がサイレントに失われないことを守る。既存の保存 API の検証・モデルへの反映は変えない。根拠は [閾値 (watermark) JSON issue](../issues/model_editor_drops_watermark_keys_from_json.md) の確定方針。

### 9. モデル固有の API 契約をモデル定義からプロバイダ境界まで保つ

モデル JSON の `parameters` は UI 表示だけでなく、実際の API request capability と一致しなければならない。上位の SEA runtime、メディア要約、keepalive などは共通 `LLMClient` 契約として `temperature` を渡すことがあるため、非対応モデルの JSON からスライダーを消すだけでは送信を防げない。

- **最終結果**: ユーザーとペルソナは、選択したモデルの最新 API 契約に適合したリクエストだけが送られ、非対応パラメータや不正な会話末尾による回避可能な 400 を受けない。
- **ライフサイクル**: builtin / expansion / user_data のモデル定義 → `model_configs` の優先解決 → factory による client 構築 → runtime からの呼び出し時 override → provider request 構築 → 外部 API、という全経路で同じ capability を維持する。
- **責任境界**: モデル JSON は capability の基準仕様 (正)、provider client は最終送信時の検証担当とする。UI に項目がないことだけを安全境界にせず、直接引数や古い user override が来ても provider が非対応値を送らない。
- **会話の完全性**: provider が不正な末尾 role を自動で user role に変えたり、架空の user message を追加したりしてはならない。API が禁止する prefilled model turn は送信前に検出し、原因が追える `invalid_request` とログで停止する。
- **関数呼び出しの同一性**: 上流が発行した tool call ID は Gemini の `FunctionCall.id` / `FunctionResponse.id` まで同一値で運ぶ。名前だけの照合へ情報を落とさない。
- **ツール定義の入力形式**: ツールの `ToolSchema` → OpenAI/Gemini 向けカタログ → SEA の名前選別 → クライアントの request serializer、という経路で、選択したツールを落とさず届ける。入力形式の基準仕様は `LLMClient.tool_spec_format()` とし、クラス名・提供元名・モデル JSON から推測しない。OpenAI / Anthropic / Ollama / NIM / Codex / xAI は OpenAI の function dict、Gemini は `types.Tool` を受け取り、必要な wire 形式への変換は各クライアントが持つ。wrapper は内側の宣言を委譲し、SEA は wrapper の内部を覗かない。未宣言・未知の形式は送信前に明示エラーにし、Gemini へ暗黙にフォールバックしない。これはモデルの tool calling 可否とは別の、クライアントへの入力契約である。
    - **確認の境界**: 合成カタログから名前選別、Codex の Responses body / Anthropic・xAI の変換 / Gemini の SDK 型までを外部通信なしで確認する。新しい派生クラスと多段 wrapper でも同じ契約を保つ。永続データ・設定の移行は不要。実 API の応答・本番ペルソナとの会話はこの隔離検証には含めない ([issue](../issues/tools_spec_dispatch_by_class_name.md))。
- **使用量の帰属**: 使用量と費用は API モデル名ではなく設定キー (JSON のファイル名) に帰属させる。Codex のようなサブスクで賄われる設定は従量課金版と同じ API モデル名を持つため、API 名で価格を引くと課金されていない呼び出しに従量単価が付く。`LLMClient.config_key` を価格引き当ての基準仕様とし、client 側が `_store_usage(model=...)` で API 名に差し替えてはならない。
- **検証**: モデル JSON の価格・capability 読み込み、runtime 由来の sampling override 除去、通常 user 終端の通過、model 終端のローカル拒否、function call/response ID の往復を、外部 API を呼ばないテストで境界横断して確認する。

#### Claude Haiku 5.5 の追加 (2026-10-08)

モデル選択 → native Anthropic request → 使用量の費用計算まで、既存の §9 の契約を適用する。会話モデルの既定値・ユーザー設定は変更しない。画像モデルの既定値は別途 [画像生成モデル](image_generation_models.md) の確認済み方針に従う。

- `claude-haiku-5.5` は API ID `claude-haiku-5-5`、1M context / 128K output、adaptive thinking / medium を使う。manual budget は使わない。
- `supports_sampling_parameters: false` と `supports_assistant_prefill: false` を provider 境界へ運び、呼び出し時の sampling override を除去し、assistant 終端は内容を書き換えずローカルで拒否する。
- effort はモデル定義の `parameters.thinking_effort.options` を許可集合にし、初期設定・環境変数・UI 更新すべてで同じ制約を適用する。`xhigh` を非対応の旧モデルへ送らない。 Opus 4.5 は `low` / `medium` / `high` を定義し、既存の手動思考予算と併用する。
  - 追加検収で、旧定義の選択肢欠落を非対応と見なしてしまい、Opus 4.5 の有効な effort も除外してしまう回帰を修正。原因は宣言の不足、欠落と非対応の混同、拒否ケースだけに偏った旧モデル検査の3点。宣言を送信の許可条件にするときは、既存の有効値が残る肯定ケースと禁止値の否定ケースを同じ経路で確認する。
- 入力10万token超の単価は入力・出力・cache read・5分/1時間cache writeすべてに適用する。1時間cache writeも長文tierを優先し、未指定モデルは既存の1時間単価へ戻る。
- Chronicle の費用見積もりは各計画呼び出しの推定入力で料金帯を選ぶ（末尾の圧縮は既存callbackが合計材料のみを返すため、一回あたり平均材料で概算）。ContextPreview の出力単価も表示中の入力長を使う。見積もりからの料金計算は `log_details=False` で呼び出し単位のDEBUG詳細を省き、通常の利用量計算のログは維持する。
- adaptive モデルでは、旧 `thinking_budget` による `max_tokens` 引き上げを行わない。この修正は既存 adaptive モデルにも適用する。
- 設定読み込み、request構築、10万token/20万token境界の料金・見積もりを隔離テストで確認する。実APIの応答・本番ペルソナの動作はこの検証に含めない。
- 根拠: [仕様](https://platform.claude.com/docs/en/models/haiku-5-5/overview)、[移行条件](https://platform.claude.com/docs/en/models/haiku-5-5/migration-guide)、[料金](https://platform.claude.com/docs/en/about-claude/pricing)、[cache最低長](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)。

### 10. アプリ名の通知 (`default_headers`) — 接続に属し、会話には属さない

一部のバックエンドは、呼び出し元アプリを名乗るヘッダーを受け取り、それを公開ランキングに集計する。OpenRouter がこれで、`HTTP-Referer`（アプリの識別子）・`X-OpenRouter-Title`（表示名）・`X-OpenRouter-Categories`（カテゴリ、カンマ区切りで最大2つ）を送ったアプリだけが `openrouter.ai/apps` に載る。SAIVerse はここに `roleplay` と `general-chat` の二枚看板で並ぶことで、同種のアプリを探しているユーザーからの発見経路を得る。

- **最終結果**: SAIVerse を OpenRouter 経由で使うユーザーは、自分の利用が SAIVerse というアプリの利用として集計されることを、事前に知った上で使える。集計されるのはトークン量であって会話の内容ではない。
- **責任境界**: ヘッダーは**接続（プロバイダ）に属する**。リクエストパラメータ (`request_kwargs`) ではない。プロバイダからの継承はフィールド単位なので、ヘッダーを `request_kwargs` に混ぜると、自前の `request_kwargs` を持つモデル（GLM-5 が reasoning をこの形で有効化している）だけが送信対象から漏れる。同じ理由で、モデル JSON 側に個別記載させる形も採らない — OpenRouter モデルが1枚増えるたびに書き忘れによる仕様の抜け漏れになる。
- **不変条件**: アプリ名の通知は宣伝目的であり機能ではない。**ヘッダーの不備で会話が止まってはならない。** 壊れた値は警告付きで除去し、呼び出しはそのまま通す (`llm_clients/openai.py: _strip_reserved_headers`)。この約束は型だけ検べても守れない — HTTP ヘッダーは ASCII でエンコードされるので、日本語を書いた `str` は型として正しいまま送信時に例外を投げて会話を止める。**「壊れている」の判定は、送信路が受け付ける形かどうかで決める。**
- **資格情報の所有権**: ヘッダーは**接続の身元を名乗る入れ物であって、資格情報を差し替える入れ物ではない**。OpenAI SDK は設定由来のヘッダーを自前のヘッダーより後にマージする (per-request `extra_headers` > client `default_headers` > `api_key` 由来の認証) ため、`Authorization` を素通しすると `api_key_env` で解決したキーではない値が送信され、§9「使用量の帰属」と `provider_security` の接続先検証 (`api_key_env` と `base_url` しか見ない) を設定ファイルから迂回できてしまう。予約ヘッダーは除去する — 資格情報 (`Authorization` / `Proxy-Authorization`)、**課金の帰属先** (`OpenAI-Organization` / `OpenAI-Project`。SDK が環境変数から設定する。誰に請求されるかを設定ファイルが決められるのは、API キーを差し替えられるのと同じ欠陥)、経路と本文の枠 (`Host` / `Content-Length` / `Content-Type` / `Transfer-Encoding`)。
- **検証処理は一箇所、入口は全部そこを通す**: 上の判定は `llm_clients/openai.py: _strip_reserved_headers` だけが持ち、`default_headers` と `request_kwargs.extra_headers` の**両方**が通る。片方だけ守ると、不変条件が一方の経路で真・他方で偽になり、それは不変条件ではない。設定を読む側 (`factory`) は形だけ検べて中身の可否を判定しない — 二箇所に同じ規則を置けば必ず片方が古くなる。
- **経路の網羅**: SDK を通らない経路を作ったら、そこにも明示的に乗せる。NVIDIA NIM の structured output は生 HTTP でヘッダーを手組みしており、放置すると「structured output を頼んだときだけヘッダーが変わる」形になっていた。**同じ経路は body 側でも同じ抜け漏れを起こしていた** (モデルの `extra_body` が欠落する — [issue](../issues/archive/nim_structured_output_drops_request_kwargs.md))。2026-09-11 に SDK 経路との組み立て共有で根治した: 生 HTTP 経路も `build_request_kwargs` の結果を `llm_clients/openai_runtime.py: split_sdk_request_options` で SDK と同じようにボディと SDK 専用の指定に分け、`extra_body` はボディへ、`extra_headers` はヘッダーへ、`extra_query` は URL へ写す。構造化出力が持ち主のキー (`model` / `messages` / `n` / `tools` / `tool_choice`) だけは設定で上書きできない — SDK 経路では `extra_body` が勝つので、ここだけは意図した違い。`request_kwargs.timeout` はこの経路でも効く (正の数ならその秒数、未設定なら 120 秒。数値でない値や 0 以下は送る前に失敗する)。未設定のときの待ち時間だけは SDK 経路の既定と異なる。LLM 呼び出しではない補助 HTTP (llama.cpp の slot cache 制御) はヘッダーが乗らないうえ認証も付かず、認証付きサーバーで cache がサイレントに失敗する ([issue](../issues/llama_cache_control_requests_unauthenticated.md))。
- **透明性**: 他人の API キーで送られる通知なので、集計対象になることを `docs/api-keys/openrouter.md` に明記する。説明なしに計上しない。
- **名乗りは奪わない**: 予約ヘッダーに**帰属ヘッダー自体は含めない**。モデルの `extra_headers` で `HTTP-Referer` を書けば、その利用は SAIVerse ではなく書いた人のアプリとして集計される — これは仕様の抜け漏れではなく意図した設計。守るのは資格情報と課金の帰属先であって、SAIVerse のランキング順位ではない。**そして SAIVerse は OSS なので、ここを塞いでもコードを書き換えれば済む** (まはーの設計決定 2026-08-04)。塞ぎきれないものに歯止めを置くと、目的を達成しないまま利用者の自由だけが削れる。宣伝の都合で防御を足したくなったら、まずそれが本当に防げるものかを問う。
- **静かに失敗する性質**: 認識されないカテゴリ名は OpenRouter 側で**エラーにならず無視される**。綴りを間違えてもランキングに出ないだけで、API 呼び出しは成功し続ける。出荷物のヘッダー値はテストで固定する (`tests/test_provider_configs.py: TestOpenRouterAppAttribution`)。

### 11. 資格情報の束縛は「同梱かどうか」ではなく「どの層が宣言したか」で決める

API キーを無関係な送信先と結び付けさせない、という束縛は維持する。ただし**誰から守るのかを基準に据え直す**。

分かれ目は**誰がその定義を書いたか**である。`builtin_data/` は SAIVerse が同梱するもの、`user_data/` は本人が UI か手書きで置くもので、どちらも「API キー名と送信先の組」を承知の上で選んでいる。SAIVerse が本人から本人を守る筋合いは無い。守るべき相手は**持ち込まれた定義**——アドオンが同梱と同じ id のプロバイダ JSON を置くと3層優先で同梱を押しのけられるため、そこで同梱の API キー名を名乗られると利用者のキーが任意の宛先へ送られる。

- **最終結果**: 利用者は自分のプロバイダ設定を UI から自由に編集できる。同梱プロバイダを上書きしても、同梱の API キー名(`OPENROUTER_API_KEY` 等)をそのまま使い続けられる。一方、アドオンが**同梱を装った JSON を置く**ことで利用者の既知のキーを自分の宛先へ向けることはできない。
- **保護範囲の限界(明示)**: これはアドオンの**宣言**を縛るものであって、アドオンの**動作**を縛るものではない。アドオンのツールは同一プロセスで `exec_module` により実行されるため、アドオンのコードは `os.environ` を直接読み、独自に通信し、`user_data/` へ書き込むこともできる。これは旧設計でも同じで、本変更が広げた面ではない。**アドオンのコードを未信頼として扱うなら、それは別プロセス/権限制御という別の機構の仕事であり、この不変条件を「アドオンの隔離」と読んではならない。**
- **責任境界**: 層の判定は `provider_configs.load_configs()` が**実際に辿ったルート**をそのまま `source` として記録する(`data_paths.iter_file_candidates_with_layer()`)。読み込み後にパスから導出し直してはならない — `expansion_data/` 配下の symlink や Windows junction が別層へ解決されると、置いた場所ではなく解決先の層で信用してしまう。ファイル内に書かれた `source` / `builtin` は読み込み時に捨てる。層情報 (`source`) の記録が無い設定は信用しない(fail-closed)。
- **非信頼層では「書かない」も許さない**: `api_key_env` を空にすると OpenAI 互換クライアントは `OPENAI_API_KEY` へフォールバックする (`llm_clients/openai.py`)。したがって未記入は中立ではなく「利用者の既定キーをこの `base_url` へ送れ」という宣言と同義になる。非信頼層の定義は、名前空間付き変数を名乗るか `api_key_required: false` を明記するかの**いずれかを必ず選ばせる**。歯止めの条件をプロトコル種別で書いてはならない — 目的は「非信頼の定義が、自分で名指ししていない資格情報を送らせないこと」であって、特定プロトコルの都合ではない。
- **モデル設定にも同じ層を記録する**: 資格情報を送るかどうかを決めるのはプロバイダだけではない。モデル JSON も `base_url` を直書きでき、その場合 `api_key_env` を書かなければクライアントが同梱の変数へフォールバックする。したがってモデルも `model_configs.load_configs()` で `source` を記録し、**接続先を自分で名指しする非信頼層のモデルには、プロバイダと同じ二択（自分専用の `SAIVERSE_MODEL_<キー>_API_KEY` を名乗るか、本物の `api_key_required: false` を明記するか）を課す**。`user_data` のモデルは本人が書いたものなので従来どおり自由。ファイル内に書かれた `source` は読み込み時に捨てる。
    - この規則を「同梱モデルに該当例が無いから不要」と判断してはならない。出荷物に無いことは、利用者やアドオンが後から足すモデルへの境界を何ら保証しない。
- **名前空間の一意性**: `SAIVERSE_PROVIDER_<ID>_API_KEY` の `<ID>` は非英数字を `_` に置き換えるため、`addon-bar` と `addon_bar` は同じ変数名になる。非信頼層の定義が他パッケージ用に設定された変数を読めてしまうので、衝突する id が同時に読み込まれている場合は非信頼側を拒否する。
- **反映の範囲**: プロバイダやモデルの設定を保存・削除・再読込すると、その場で全ペルソナの話すモデルを決め直し、作ってあった LLM クライアント（通常用と軽量用の両方）を捨てる（`saiverse/model_configs.py` と `saiverse/provider_configs.py` の `reload_configs` から `saiverse/persona_model_selection.py` の `reapply_after_config_reload`）。**次の返事から新しい設定で動く。** 書いている途中の返事は、返事の始まりに決めたモデルと接続で最後まで書く（`ReplyModelBinding`）。削除したモデルを選んでいたペルソナはその場で止まり、追加し直せば再起動しなくても話せる。決め方と反映の全体は [`persona_model_selection.md`](persona_model_selection.md)。2026-09-11 までは、すでに動いているペルソナが作成済みのクライアントを持ち続け、再起動まで前の接続先へ送っていた（[`docs/issues/provider_change_does_not_reach_live_personas.md`](../issues/provider_change_does_not_reach_live_personas.md)）。
- **保存経路と実送信経路は別扱い**: 保存 (`PUT`/`POST /api/providers`) は user_data へ保存されるため本人の宣言として扱う。一方、接続テスト (`POST /api/providers/test`) は**指定された環境変数の値を指定されたホストへ実際に送る**。既定の loopback 起動では owner 認証が入らない (`main.py` は LAN モード時のみ `OwnerAuthMiddleware` を付ける)。**`provider_id` はリクエスト本文の一値にすぎないので、既知の id を名乗るだけでその層の信頼を得てはならない** — さもなくば `provider_id: "openrouter"` と他人の `base_url` の組で同梱キーを任意の宛先へ送れる。信頼を引き継ぐのは、`base_url` と `api_key_env` の両方が保存済みの値と一致するときだけ。変更した組み合わせは非信頼として扱う (変数名を書かない疎通確認は何も送らないので従来どおり通る)。保存はできるがテストは通らない組み合わせが生じるが、秘密の実送信を先に緩める側には寄せない。
- **不変条件**: 判定基準は `provider_security.validate_provider_config` の一箇所に置く。保存時だけの検査にしてはならない — 同じ関数が `llm_clients/factory.py` の client 構築時にも呼ばれるため、保存経路だけを緩めると「保存は通るのに次の発話でエラーになる」状態になる。
- **旧設計との差**: 2026-08-04 以前は `builtin` フラグの有無で判定していた。UI の上書き編集は保存前にこのフラグを除外するため、`api_key_env` を持つ同梱プロバイダ8種は**値を変えずに保存するだけで必ず 400** になっていた(不変条件 4 が定めた「編集 = user_data へコピーしてから編集」が成立していなかった)。またフラグがファイル内の記述から読まれていたため、アドオンが `"builtin": true` と自筆するだけで束縛を通過できた。
- **検証**: 同梱12種すべてが無変更の保存で 200 を返すこと、アドオン層の定義が同梱の API キー名を借りられないこと、ファイル内に書かれた層指定 (`source` / `builtin`) が無視されること、層情報 (`source`) の記録が無い設定が拒否されること、上書き後もそのプロバイダを参照するモデルが構築できることを、外部 API を呼ばないテストで固定する(`tests/test_provider_configs.py: TestCredentialLayerBinding`)。

### 12. プロバイダタブの API キー入力 (2026-09-27)

**ステータス**: 完了 (2026-10-02 にまはーが実機で、キー設定の欄と、Gemini の有料枠・無料枠の二つの欄を確認した)。

**問題**: API キーの値を親切な形で入力できるのは初回チュートリアルの API キー画面だけで、そこは `api/routes/tutorial.py` の手書きリスト (7 サービス) に固定されている。後から増えたプロバイダ (例: TypeSafe) のキーは、環境設定の生の環境変数リストまで自力でたどり着かないと入れられなかった。プロバイダの編集画面にあるのは「どの環境変数からキーを読むか」という変数名の欄だけで、値の入り口が無い。

**設計**: プロバイダ一覧の各行に「キー設定」ボタンを置き、行の下にインラインの入力パネルを開く。

- 出す条件は「`api_key_env` を持ち、protocol が `openai_codex` でない」。プロバイダ定義から機械的に導くので、**今後プロバイダが増えても手書きリストの追従が要らない** (これがチュートリアル側との本質的な違い)。Codex はキーでなくログインで認証するので既存のログインボタンのまま。
- 保存は環境設定画面と同じ API 経路 (`POST /api/admin/env` → `write_env_updates`) に流す。`.env` への書き込み・`os.environ` の即時反映・全ペルソナの LLM クライアント破棄まで既存処理がやるので、**再起動なしで次の返答から効く**。
- キーの値は取得も表示もしない。設定済みかどうかは既存の KEY OK / キー未設定バッジと placeholder (「設定済み - 変更する場合のみ入力」) で示す。
- 取得方法ガイド (`docs/api-keys/*.md`) があるプロバイダにはリンクを出す。対応表は環境変数名をキーにするので、同じ変数を共有するプロバイダ (OpenRouter 系 2 種) にも自動で効く。TypeSafe のガイドは本件で新設した。
- 実装はフロントエンドのみ (`ProviderManagementPanel.tsx`)。バックエンドは既存 API で足りた。

**検証済み (2026-09-27、隔離テスト環境)**: ボタンの出し分け (キー不要・Codex に出ない) / ダミー変数での保存 → `.env` へ追記 1 行のみ・バッジ即時更新・知らせ表示 / ライト・ダーク両テーマの表示 / 取得方法リンクの出し分け。実機 (本番環境) での確認はまはー待ち。

**2026-10-01 追補 — キーの変数を二つ以上持つプロバイダ**: まはーの実機確認で、Gemini は有料枠のキーの欄しか出ず、無料枠のキーを設定できないことが分かった ([issue](../issues/archive/provider_key_panel_ignores_alternate_keys.md))。上の設計は「プロバイダはキーを読む変数を一つ持つ」前提で書かれていたが、Gemini の定義は `api_key_env` (有料枠) に加えて `api_key_env_alternates` (無料枠) を持つ。直した後の形は次のとおり。

- プロバイダ一覧の API (`api/routes/providers.py`) は、キーを読みうる変数を全部 `api_key_envs` として返す (主の変数が先頭、続けて alternates。各変数が設定済みかどうかも返す)。alternates の読み方は、モデルが使えるかの判定 (`saiverse/model_configs.py` の `_get_required_env_vars`) と同じ規則にし、両者が食い違わないことをテストで固定した。
- 「キー設定」のパネルは、変数ごとに「ラベル・取得方法リンク・入力欄・保存ボタン」を一組ずつ出す。Gemini の二組には「有料枠」「無料枠」の名前を添える (変数名をキーにした対応表。対応表に無い変数には何も足さない)。
- 保存は変数一つずつ。欄が二組以上あるプロバイダは、保存してもパネルを開いたままにする (もう片方も続けて入れられるように)。一組だけのプロバイダは今までどおり閉じる。
- 一覧の「KEY OK」のバッジは、どれか一つでも設定されていれば出す。モデルが使えるかの判定と同じ基準に揃えた (それまでは主の変数だけを見ていたので、無料枠のキーだけで Gemini を使っている利用者には「キー未設定」と出ていた)。
- 同梱のプロバイダを画面から編集して作られる上書き定義にも alternates は引き継がれる (テストで確認)。画面から新規に作るプロバイダは、キーの変数を一つだけ持つ。

**検証済み (2026-10-01、隔離テスト環境)**: Gemini の行に欄が二つ出ること / 無料枠だけにダミーの値を保存 → バッジが KEY OK に変わり、無料枠の欄だけが「設定済み」の表示になり、パネルは開いたまま / キーの変数が一つのプロバイダ (Anthropic) は今までと同じ見え方 / ライト・ダーク両テーマの表示。

## 設計

### A. プロバイダ JSON スキーマ

新規ディレクトリ: `~/.saiverse/user_data/providers/` および `builtin_data/providers/`

スキーマ例（OpenAI 互換）:

```json
{
  "id": "lmstudio",
  "display_name": "LM Studio (local)",
  "protocol": "openai_compat",
  "base_url": "http://localhost:1234/v1",
  "api_key_env": "LMSTUDIO_API_KEY",
  "default_request_kwargs": {},
  "default_convert_system_to_user": false,
  "default_supports_images": false,
  "default_max_image_bytes": 5242880
}
```

スキーマ例（Ollama 互換）:

```json
{
  "id": "ollama-remote",
  "display_name": "Ollama (Remote)",
  "protocol": "ollama_compat",
  "base_url": "http://192.168.1.10:11434"
}
```

スキーマ例（builtin、Anthropic 純正）:

```json
{
  "id": "anthropic",
  "display_name": "Anthropic",
  "protocol": "anthropic_native",
  "api_key_env": "CLAUDE_API_KEY"
}
```

どの層のファイルかは**ファイル自身には書かない**。読み込み時に `source` として記録される（不変条件 11）。

**フィールド説明**:

- **`id`**: プロバイダ一意識別子（ファイル名 stem と一致させる）
- **`protocol`**: `openai_compat` / `ollama_compat` / `anthropic_native` / `gemini_native` / `xai_native` / `openai_codex` / `nvidia_nim`。UI 作成可能なのは前2つのみ
- **`base_url` / `api_key_env`**: 該当プロトコルが必要とする接続情報
- **`api_key_env_alternates`**: `api_key_env` の代わりに受け付ける環境変数名の配列。**どれか1つでも設定されていればそのモデルは利用可能**として扱う。Gemini が該当（`GEMINI_API_KEY` に加えて無料枠の `GEMINI_FREE_API_KEY`）。判定は `saiverse/model_configs.py` の `_get_required_env_vars()` → `is_model_available()` で、`GET /api/models` がモデル一覧に出すかどうかを決める
- **`api_key_required`**: `false` なら認証しないバックエンド（LM Studio / llama.cpp server などのローカルサーバー）。キー未設定でもモデル一覧に出し、OpenAI 互換クライアントにはプレースホルダのキーを渡す（SDK が空キーを拒否するため）。`api_key_env` が併記され、その環境変数が設定されていればそちらが優先される
- **`default_*`**: モデル JSON 側で `request_kwargs` / `convert_system_to_user` 等が未指定の場合のフォールバック値
- **`current_models`** / **`picker_group`**: モデルを選ぶ欄の並べ方。`current_models` は最初から出すモデルの設定キーを表示したい順に並べた配列、`picker_group` はまとめるボタンの名前。どちらも省略できる。決め方は `saiverse/model_picker.py`、設計は [model_picker.md](model_picker.md)、一覧は [providers.md](../reference/providers.md)
- **`default_headers`**: そのバックエンドへの全リクエストに乗せるヘッダー（文字列のペア）。リクエストごとの引数ではなくクライアント生成時に渡すので、`request_kwargs` とは独立して効く。OpenRouter のアプリ帰属ヘッダーがこれ（§10）。`openai_compat` と `nvidia_nim` で有効
- **`source`**（JSON には書かない・読み込み時に付く）: そのファイルを読み出した層（`builtin` / `expansion` / `user_data`）。資格情報の許容範囲をここで決める（不変条件 11）。**ファイルに書いても捨てられる。** API 応答の `builtin` フィールドはこれを `source == "builtin"` として導出した表示用の値で、UI はこれを見て「上書き編集」表示と削除の可否を決める

### B. モデル JSON の `provider_ref` 対応

新フィールド `provider_ref` を追加。解決順序:

1. モデル JSON に `base_url` / `api_key_env` 等が直書きされていればそれを使う（既存挙動）
2. 直書きがなく `provider_ref` があれば、参照先プロバイダ JSON から継承
3. 両方ない場合は従来通り `provider` フィールドの builtin デフォルト

例:

```json
{
  "model": "qwen2.5-72b-instruct",
  "display_name": "Qwen 2.5 72B (LM Studio)",
  "provider_ref": "lmstudio",
  "context_length": 32768,
  "parameters": {
    "temperature": { "type": "slider", "min": 0, "max": 2, "default": 0.7 }
  }
}
```

`provider_ref` 解決後、内部的には旧 `provider` / `base_url` / `api_key_env` が埋まった状態と等価になる。`factory.py` から見れば既存の dict と同じ構造。

実装場所: `saiverse/model_configs.py` に `_resolve_provider_ref(config: dict) -> dict` を追加し、`load_configs()` 内で各モデル設定読み込み時に解決を実行する。

### C. プロバイダ設定モジュール

新規モジュール: `saiverse/provider_configs.py`

API:

```python
def load_configs() -> dict[str, dict]: ...
def reload_configs() -> dict[str, dict]: ...
def get_provider(provider_id: str) -> dict | None: ...
def save_provider(provider_id: str, config: dict) -> None: ...  # user_data に書く
def delete_provider(provider_id: str) -> None: ...  # user_data からのみ削除可
def list_models_using_provider(provider_id: str) -> list[str]: ...  # 削除前確認用
def is_builtin(provider_id: str) -> bool: ...
```

`load_configs()` は `iter_file_candidates_with_layer(PROVIDERS_DIR, "*.json")` で 3 層の候補を受け取り、構造検査を通った候補だけでファイル名・ID の優先順位を確定する（不変条件 1）。走査したルートが `(path, layer)` で返るので、その `layer` をそのまま `source` として記録する。**ファイル内に書かれた `source` / `builtin` は捨てる**（不変条件 11）。API 応答の `builtin` フィールドは `source == "builtin"` から導出した表示用の値。

### D. factory.py の更新

`llm_clients/factory.py` の分岐を以下のように変更:

```python
def get_llm_client(model: str, provider: str, context_length: int, config: dict | None = None) -> LLMClient:
    if config is None:
        config = get_model_config(model)

    # provider_ref 解決後の config が来る前提（model_configs.py 側で解決済み）
    protocol = config.get("protocol") or _legacy_provider_to_protocol(config.get("provider"))

    if protocol == "openai_compat":
        return _build_openai_client(model, config, context_length)
    elif protocol == "ollama_compat":
        return _build_ollama_client(model, config, context_length)
    elif protocol == "anthropic_native":
        return _build_anthropic_client(model, config, context_length)
    # ... 以下既存
```

`_legacy_provider_to_protocol()` は `provider == "openai"` → `"openai_compat"`、`"ollama"` → `"ollama_compat"`、その他はそのまま native 扱いにする後方互換マッピング。既存モデル JSON は `protocol` フィールドを持たないため、必ずこの経路を通る。

各 `_build_*_client()` 関数は現状の if-elif ブロックの中身を関数化したもの。ロジック変更はせず分割のみ。

### E. API エンドポイント

新規ルート: `api/routes/providers.py`

| メソッド | パス | 用途 |
|---------|------|------|
| GET | `/api/providers/` | プロバイダ一覧（builtin / user / expansion バッジ付き） |
| GET | `/api/providers/{id}` | プロバイダ詳細 |
| POST | `/api/providers/` | プロバイダ新規作成（user_data へ） |
| PUT | `/api/providers/{id}` | プロバイダ更新（builtin の場合は自動で user_data コピーに切り替えて編集） |
| DELETE | `/api/providers/{id}` | プロバイダ削除（user_data 配下のみ可） |
| POST | `/api/providers/{id}/test` | 接続テスト（後述） |
| GET | `/api/providers/{id}/models` | このプロバイダを参照するモデル一覧 |
| POST | `/api/providers/reload` | ディスクから再読み込み |

既存 `api/routes/config.py` のモデル管理エンドポイントを拡張:

| メソッド | パス | 用途 |
|---------|------|------|
| POST | `/api/config/models/` | モデル新規作成（user_data へ） |
| PUT | `/api/config/models/{key}` | モデル更新（builtin/expansion なら user_data コピー作成→編集） |
| DELETE | `/api/config/models/{key}` | モデル削除（user_data 配下のみ可） |
| POST | `/api/config/models/{key}/clone` | モデル複製（新しい key で user_data に保存） |
| POST | `/api/config/models/save-from-chat` | チャット UI の現在設定を新規モデル化（後述） |

### F. 接続テスト

`POST /api/providers/{id}/test` の実装:

- **OpenAI 互換**: `GET {base_url}/models` を Bearer token 付きで叩く。200 が返れば成功、レスポンスのモデル一覧を返す（フロントで「あなたのプロバイダは X 個のモデルを公開しています」と表示してモデル作成支援）
- **Ollama 互換**: `GET {base_url}/api/tags` を叩く。同様にモデル一覧を返す
- タイムアウト 5 秒、エラー時はステータスコード・エラーメッセージを構造化して返す

接続テストの結果はサーバー側で保存しない（その時点の疎通確認のみ）。

**失敗診断の境界**（[上流本文の反射 issue](../issues/archive/provider_connection_test_reflects_upstream_error_body.md)）:

- **利用者が頼れる結果**: 接続失敗の原因を判断でき、上流が資格情報や未知の機密値を本文・例外に含めても、接続テストの応答やその実装の診断ログへ転載されない。
- **経路と責任**: 保存済み provider / 作成・編集フォーム → 共通の `_run_connection_test` → 接続先・資格情報の検査 → HTTP → API 応答 → 管理画面。共通関数が表示可能な診断を組み立て、UI に伏せ字処理を押し付けない。接続先の信頼検査は従来どおり送信前に行い、この修正で緩めない。
- **診断の内容**: HTTP コードは残し、3xx は追跡しないリダイレクト（URL・http/https）、400 はリクエストまたは認証の形式、401 は認証、403 は権限、404 はパス（`/v1` の有無）、405 はメソッド（プロトコル設定）、429 は利用制限、5xx はプロバイダ側の障害という固定の説明を返す。その他の非 200 は URL・プロトコル設定の確認を促す。上流本文・reason phrase・HTTP/通信/解析の例外本文・接続先 URL・任意の protocol 値は診断へ埋め込まない。タイムアウト・接続失敗・通信エラー・予期しないエラーも固定文にし、JSON 解析失敗や予期しない例外の自前ログには例外本文や traceback を付けない。
- **送信前の設定診断**: `validate_provider_url` / `validate_provider_config` が自前で組み立てる `ValueError` は、そのまま利用者へ返す。平文 HTTP・名前解決・非公開アドレス・資格情報の紐付けを切り分けるホスト名や環境変数名は残し、環境変数の値は読まない。URL 構文・port 解析の標準ライブラリ例外は userinfo 等を引用し得るため、validator 側で該当箇所だけ安全な診断へ変換する。呼び出し側で自前診断を一律に上書きして消さない。
- **変えない範囲と限界**: 成功時のモデル一覧と、200 応答の JSON が読めなくても疎通成功を返す既存挙動は維持する。通常の HTTP ライブラリのアクセスログ（httpx の INFO に出る URL と、上流が返した reason phrase）はこの診断境界とは別で、ログ全体の秘匿化を保証する変更ではない。全体の logger 設定を一時変更して並行リクエストのログを消すことはしない。
- **検証する旅程**: 隔離した保存済み / フォームの両 API に、OpenAI / Ollama 互換の fake HTTP 応答を通す。ダミー資格情報と未知の機密マーカーの反射、3xx/400/401/403/404/405/429/5xx・その他ステータスの固定文、実 validator の診断到達と不正 URL の秘密非反射、接続・通信・JSON 解析・予期しない例外を確認する。本物の資格情報、外部サーバー、本番ペルソナは使わない。実ブラウザ表示は 2026-10-08 に隔離環境の画面で確認した (作成フォームと保存済みの編集画面)。実プロバイダへの疎通は別の実機確認とする。

### G. フロントエンド UI

新規セクション「モデル管理」を `GlobalSettingsModal` の新タブとして追加（独立画面化はしない、既存パターン踏襲）。

タブ内構成:

```
┌─────────────────────────────────────────────┐
│ [プロバイダ] [モデル]                       │
├─────────────────────────────────────────────┤
│ プロバイダタブ:                              │
│  ┌────────────────────────────────────────┐ │
│  │ OpenAI         [builtin]  [接続テスト] │ │
│  │ Anthropic      [builtin]  [接続テスト] │ │
│  │ LM Studio (local) [user]  [編集][削除] │ │
│  │ + 新規プロバイダ作成                    │ │
│  └────────────────────────────────────────┘ │
│                                              │
│ モデルタブ:                                  │
│  ┌────────────────────────────────────────┐ │
│  │ Filter: [All] [Anthropic] [LM Studio]  │ │
│  │ ────────────────────────────────────── │ │
│  │ Claude Opus 4.7 [builtin]              │ │
│  │   ↳ [編集 → user_data コピー作成]      │ │
│  │   ↳ [複製]                             │ │
│  │ Qwen 2.5 72B (LM Studio) [user]        │ │
│  │   ↳ [編集] [削除]                      │ │
│  │ + 新規モデル作成                        │ │
│  └────────────────────────────────────────┘ │
└─────────────────────────────────────────────┘
```

新規プロバイダ作成モーダル:

- プロトコル選択（OpenAI 互換 / Ollama 互換）
- ID（slug 形式、ファイル名になる）
- 表示名
- base_url
- api_key_env（OpenAI 互換のみ、Ollama 互換は通常不要）
- 「接続テスト」ボタン → 成功時に「モデルを取り込む」ボタン表示

新規モデル作成モーダル:

- プロバイダ選択（プルダウン）
- モデル ID（API 呼び出し時の名称）
- 表示名
- context_length
- supports_images チェックボックス
- parameters（temperature 等のスライダー定義、Phase 1 では JSON エディタ。構造化フォームは将来検討）
- pricing（任意、入力支援あり）
- cache 設定（プロバイダが対応している場合のみ表示）

料金が入力長で切り替わるモデルは、通常単価に加えて
`pricing.long_context_threshold_tokens`（この値を**超えた**リクエストから切替）と
`pricing.long_context_{input,cached_input,cache_write,output}_per_1m_tokens` を持てる。
単価はリクエスト全体に適用し、長文側で省略した種類は通常単価へフォールバックする。
これはプロバイダ請求と使用量画面の概算を一致させるためのモデルカタログ側の責務である。

#### 日付による料金切替（2026-10-10）

利用者が見る見積もりと、新しく保存する使用量の費用は、同じモデル設定と同じ適用時刻から決める。
設定の三層読込 → `get_model_pricing(model, at=...)` → 入力長の料金帯 → DB 記録 / 概算 API → 画面、
という経路で料金を統一する。料金解決は `model_configs` が所有し、UI に日付判定を重複実装しない。
保存済み `COST_USD` は再計算しない。既定モデル・旧モデル ID・ペルソナ・ユーザー設定は移行しない。
現在の高い通常単価は、日付対応まで安全側に見積もるための意図的な設定だった。

- `pricing` 直下の従来単価を通常料金として残し、任意の `periods` に
  `{starts_at, ends_at, rates}` を並べる。開始を含み終了を含まない区間。
  両端はオフセット付き ISO-8601 必須。`rates` は上書きする数値単価と任意の長文閾値のみ。
  省略した単価は通常料金を継承する。期間選択後に長文料金帯を選ぶ。
- 期間の未設定・空・期間外は従来料金。不正な日時・負数・非有限値・重複期間などは警告し、
  **期間表全体を不採用**にして通常料金へ戻す。順序は問わない。通貨は期間では変更しない。
  設定取得・保存は未解決の元 JSON を使い、表示用の解決結果を書き戻さない。
- DB 記録は使用量のイベント時刻、見積もりと料金一覧は評価時点を使う。省略時は現在。
  既存の naive `datetime.now()` と互換にするため、naive datetime はホストのローカル時刻として扱う。
  オフセット付き datetime は同一の瞬間として UTC に正規化する。過去 DB の時刻表現は変更しない。
- キャッシュ保管は既存の TTL 全体の前払い見積もりを維持し、作成時刻から TTL 終了までを
  料金境界で分割して時間按分する。作成時刻は provider の `create_time` を優先し、
  欠落時は create API 完了時刻を使う。生成終了後の DB 記録時刻から TTL を開始し直さない。
  継続キャッシュ（#385）は provider の失効時刻を使うため、前払いする予約区間を
  `[expire_at − TTL, expire_at)` に統一する。削除成功時からその区間の終わりまでを
  同じ日付料金で時間按分して負の記録を追加する（予約開始より前なら開始へ丸める）。
  削除イベントの日時と返金区間の開始は別に保持し、DB 記録が遅れても区間をずらさない。
  自動キャッシュの早期削除返金は未実装のまま。過去の予約料金自体は書き換えない。
- Gemini 3.6 / 3.8 Flash paid の標準料金について、2026-10-10 に
  [公式料金表](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash)の
  2026-12-31 までの割引を確認した。入力 / 出力 / cache read は 1M tokens あたり
  $0.75 / $3.75 / $0.075、保管は 1M tokens・1時間あたり $0.50。
  期間外の通常料金は従来の $1.50 / $7.50 / $0.15 / $1.00 を維持する。
- Gemini 4 Argon (`gemini-4-argon.json`、有料 Tier のみ) は 2026-10-14 に
  [公式料金表](https://ai.google.dev/gemini-api/docs/pricing)で、2026-11-30 までの導入価格
  $2.00 / $10.00 / $0.10 (入力 / 出力 / cache read、1M tokens あたり) と、12 月 1 日からの
  $4.00 / $20.00 / $0.20 を確認した。通常料金に 12 月からの単価を置き、導入価格を期間に置く。
  明示キャッシュ非対応 (暗黙キャッシュのみ) なので保管料金は持たない。期間の両端は
  下の保守的境界と同じ考え方で、開始 `2026-10-13T00:00:00Z` (モデルページの更新日)、
  終了 `2026-11-30T10:00:00Z` (UTC+14 で 12 月 1 日になる瞬間) とした。
- GPT-5.6 Sol (`gpt-5.6-sol.json`) は 2026-11-12 に
  [公式のモデルページ](https://developers.openai.com/api/docs/models/gpt-5.6-sol)で、2026-11-30 までの
  期間限定の料金 $4.00 / $20.00 / $0.40 (入力 / 出力 / cache read、1M tokens あたり) を確認した。
  通常料金は従来の $5.00 / $30.00 / $0.50 を維持し、期間限定の料金を期間に置く。期間の両端は
  下の保守的境界と同じ考え方で、開始 `2026-11-12T00:00:00Z` (確認日)、終了 `2026-11-30T10:00:00Z`
  (UTC+14 で 12 月 1 日になる瞬間) とした。GPT-5.6 Terra / Luna は同じ日に通常料金と一致を確認した。
- **アプリ側の保守的境界**: 公式の開始日と終了タイムゾーンは確認できない。
  開始 `2026-10-10T00:00:00Z` はこの確認日から見積もりを適用するローカル方針で、
  provider の割引開始日ではない。終了 `2026-12-31T10:00:00Z` は、最も早く1月1日になる
  UTC+14 に合わせ、時間帯が不明でも割引を遅くまで適用しないためのアプリ側の安全寄りの判断。
  **Google の公式切替時刻ではない**。期間が適用されている間だけ、料金解決は区間の終わりを
  `period_ends_at` として返し、料金表示はそれを利用者の言語と時間帯で「期間限定の料金 (〜まで)」と
  併記する。期間の外では何も出さない。モデル設定に表示用の自由文は持たせない
  (2026-10-12 レビュー: 日本語固定の注記が英語表示にも出て、割引終了後も残り続けたため)。
  モデル選択画面は表示中60秒ごととタブ復帰時に単価を再取得する。ContextPreview は取得時の見積もり。
  公式時刻が判明したら期間表を更新する。3.7 の転送先は 3.8 だが料金継承の根拠はないため変更しない。
- Sakana Namazu v1.0 (`sakana-namazu-v1.0`) は、2026-11-02 の Sakana 公式料金改定通知に基づき、
  **2026-12-01 10:00 JST (`2026-12-01T01:00:00Z`)** から、1M tokens あたり
  入力 / cache read / 出力・思考を $0.95 / $0.15 / $4 から **$1.90 / $0.30 / $6** に切り替える。
  新単価を通常料金、旧単価を切替時刻までの期間上書きに置く。旧単価の開始
  `0001-01-01T00:00:00+00:00` は日時型の下限を表す技術的な境界で、サービス開始日ではない。
  これにより従来の過去時刻での計算を維持し、根拠のない旧料金の適用開始日を設けない。
  保存済み費用の再計算、ユーザー上書きの変更、検索・コード実行料金の変更は行わない。
  この改定の一次資料は公式通知メール（2026-11-02）。確認時点の
  [公開料金ページ](https://console.sakana.ai/pricing) は旧料金のみで、将来料金の掲載は未確認。
  本番 API や請求結果は検証せず、同梱 JSON から料金解決・使用量の DB 記録までを隔離テストする。
- 検証は開始/終了の直前・一致・直後、タイムゾーン、期間外/不正期間、長文料金帯、
  cache read/write/保管の境界按分、user_data の設定優先、元設定の不変性、
  イベント時刻から保存済み費用を経由した使用量 API と現在料金 API までを隔離環境で通す。
  実請求や本番ペルソナによる検収は別で、ここでは外部 LLM を呼ばない。

### H. チャット UI 連携

`ChatOptions.tsx` への追加:

- **「別名で保存」ボタン**: 現在表示中のモデル設定 + 編集中のパラメータを新規モデル JSON 化。モーダルで新しい `display_name` と key 名を入力させる
- **「このモデルに上書き保存」ボタン**:
  - user_data モデルの場合: 直接上書き
  - builtin/expansion モデルの場合: 「このモデルは builtin です。user_data にコピーを作成して編集します」と確認ダイアログ → user_data コピーを作って上書き
- **「詳細編集」リンク**: モデル管理 UI のモデル編集モードを **チャット UI の上にモーダル重ねで開く**（チャット UI は閉じない）。編集完了後にモデル管理モーダルを閉じれば元のチャット UI に戻る

「別名で保存」「上書き保存」のリクエストは `POST /api/config/models/save-from-chat` または既存の `PUT /api/config/models/{key}` に流す。チャット UI の状態（current_values）をそのままペイロードに含める。

### I. ディレクトリ構成

```
builtin_data/
├── providers/
│   ├── anthropic.json       ← protocol: anthropic_native（層は読み込み時に付く）
│   ├── gemini.json          ← protocol: gemini_native
│   ├── openai.json          ← protocol: openai_compat (公式 OpenAI)
│   ├── ollama.json          ← protocol: ollama_compat (localhost:11434)
│   ├── nvidia_nim.json      ← protocol: nvidia_nim
│   ├── xai.json             ← protocol: xai_native
│   └── openai_codex.json    ← protocol: openai_codex
└── models/                  ← 既存 100+ JSON、当面は触らない（互換性）

~/.saiverse/user_data/
├── providers/
│   ├── lmstudio.json        ← ユーザーが UI で作成
│   ├── kimi.json
│   └── llama-cpp-server.json
└── models/
    ├── qwen-via-lmstudio.json    ← provider_ref: "lmstudio"
    ├── kimi-k2.json              ← provider_ref: "kimi"
    └── claude-opus-4-7-tweaked.json  ← builtin からコピーして編集
```

### J. データベース変更なし

プロバイダ・モデル設定は JSON ファイルのまま。DB スキーマ変更不要。

## 設計判断の理由

### なぜ provider_ref を独立 JSON にするか（Q2 の答え）

選択肢として「プロバイダ概念は UI 入力支援だけにし、保存時は各モデル JSON に展開する」もあったが、独立 JSON 方式を採った理由:

- **1 プロバイダ変更 → 全モデル波及**: LM Studio のポートを変更したい時、プロバイダ JSON 1 つを直すだけで参照する全モデルに反映される
- **API キー env 変数名の集約**: プロバイダ単位で `api_key_env` を持てば、複数モデルを使うユーザーが env 変数名を覚え直さなくて済む
- **プロバイダ削除時の整合性チェックが可能**: 「このプロバイダを使っているモデル」を逆引きできる
- **既存仕組みとの互換**: モデル JSON 側の直書きフィールドを優先する仕様にすることで、100+ 個の既存 builtin モデルを書き換えずに済む

### なぜ API キーを環境変数のままにするか

UI で API キー値そのものを保存する選択肢もあったが、以下の理由で env 変数方式を維持:

- **既存仕組みの再利用**: `GlobalSettingsModal` の環境変数タブが既に存在する。プロバイダ作成時に「`LMSTUDIO_API_KEY` を設定してください」と促し、env タブへのリンクを置けば UX は完結
- **セキュリティ**: JSON / DB に平文保存するとバックアップ・スナップショット・git 経由の漏洩リスクが増える。暗号化保存するなら鍵管理の問題が発生
- **CI/CD・Docker 互換**: env 変数なら標準的な秘匿情報の扱い方に乗れる
- **ローカル LLM サーバーは API キー不要**: LM Studio や llama.cpp サーバーはデフォルトで認証なし。`api_key_env` を空にすれば dummy key (`"sk-no-key-required"` 等) を OpenAIClient 内部で使う既存挙動が活きる

### なぜ Anthropic 互換を Phase 1 に入れないか

DeepSeek が Anthropic 互換 API を出す等、需要は今後発生し得るが:

- 現時点でユーザーから明示的な要望は OpenAI 互換系（Kimi/LMStudio/llama.cpp）のみ
- Anthropic クライアントは thinking_effort / cache TTL 等の固有機能が多く、汎用「Anthropic 互換プロバイダ」として整理するには既存 `AnthropicClient` の設計レビューが必要
- 互換系 Anthropic API がどこまで純正 API の機能を再現するかは実装ごとにまちまちで、汎用化の難易度が高い

将来的に追加するときは `protocol: "anthropic_compat"` を増やすだけの設計余地は残してある。

### なぜ builtin の直接編集を許さないか

選択肢として「builtin JSON を直接書き換え可能」もあったが:

- `update.bat` の git pull で builtin が上書きされ、ユーザー編集が消える
- リポジトリ管理されているファイルが手元で書き換わると git 状態が汚れる
- 「builtin に戻したい」操作が「リポジトリから再取得」と等価になり、編集をリセットする標準的な手段がない

「編集 → 自動で user_data コピー作成」フローなら、リセット = user_data ファイル削除で完結する。

### なぜ接続テストを MVP に含めるか

新規プロバイダ作成時に「設定して保存 → 別画面でモデルを作って割り当て → チャットで初めて呼び出して失敗」という長いフィードバックループは UX として苦しい。プロバイダ作成画面で即座に疎通確認できれば:

- base_url のタイポ（末尾 `/v1` 忘れ等）が即座に判明
- API キー env 変数が未設定なことに気付ける
- レスポンスから取得したモデル一覧で、モデル作成画面のモデル ID プルダウンを補助できる

実装コストも低い（プロトコルごとに 1 エンドポイント叩くだけ）。

### なぜチャット UI に編集本体を置かず、モデル管理 UI に引き継ぎとするか（Q3 の答え）

`ChatOptions` に thinking_effort / cache / parameters の全フィールド編集を押し込むと:

- チャット UI が情報過多になり、本来の試行錯誤体験が損なわれる
- 同じ編集 UI が「チャット内」「モデル管理画面」の 2 箇所に存在することになり、保守コストが倍

チャット UI は「現在使っている値の試行錯誤＋その値を保存する 2 操作」に絞り、フル編集はモデル管理 UI に集約する。

### なぜプロトコルを `openai_compat` / `ollama_compat` の 2 種に分けるか

LM Studio は OpenAI 互換 API を提供するため `openai_compat` で扱える。Ollama 互換 API も提供しているが、SAIVerse からは `OpenAIClient` で十分動作する。それでも分けたのは:

- Ollama 互換サーバー（`OllamaClient`）は API キー不要・コンテキスト長指定方法が異なる等、`OpenAIClient` と挙動差がある
- Ollama 互換であることをユーザーが明示できると、UI で適切な接続テスト（`/api/tags` vs `/v1/models`）を実行できる
- 将来的に Ollama 固有機能（ローカルモデルのプル等）を UI から触る余地を残せる

## スコープ

### Phase 1 — バックエンド基盤

1. `~/.saiverse/user_data/providers/` および `builtin_data/providers/` ディレクトリ概念を追加（`saiverse/data_paths.py` に `PROVIDERS_DIR` 追加）
2. `saiverse/provider_configs.py` 新規実装（`load_configs` / `get_provider` / `save_provider` / `delete_provider` / `list_models_using_provider` / `is_builtin`）
3. builtin プロバイダ JSON を `builtin_data/providers/` 配下に作成（anthropic, gemini, openai, ollama, llama_cpp, nvidia_nim, xai, openai_codex の 8 個）
4. `saiverse/model_configs.py` の `load_configs()` で `_resolve_provider_ref()` を実行し、`provider_ref` 指定時にプロバイダ JSON からフィールドを継承
5. `llm_clients/factory.py` を `protocol` フィールドベースの分岐に変更（`_resolve_protocol()` + `_LEGACY_PROVIDER_TO_PROTOCOL` で後方互換）。各分岐の関数化は実施せず、既存ロジックに触らない方針で最小変更とした（関数分割は将来 Phase で検討）
6. テスト: 既存全モデル JSON が新ロード経路で同じ挙動になること、`provider_ref` 解決の優先順位、プロバイダ削除時の参照モデル列挙

### Phase 2 — API

7. `api/routes/providers.py` 新規実装（一覧・詳細・作成・更新・削除・接続テスト・参照モデル列挙・reload）
8. `api/routes/config.py` 拡張（モデル CRUD、複製、save-from-chat）
9. `_get_required_env_vars()` を `provider_ref` 経由でも env 変数を解決できるよう更新
10. テスト: API レベルの CRUD、builtin → user_data 自動コピー、接続テスト

### Phase 3 — フロントエンド

11. `GlobalSettingsModal` に「モデル管理」タブ追加
12. `ProviderManagementPanel.tsx` 新規（プロバイダ一覧・編集モーダル・接続テスト）
13. `ModelManagementPanel.tsx` 新規（モデル一覧・フィルタ・編集モーダル・複製・削除）
14. `ProviderEditor.tsx` / `ModelEditor.tsx` 新規（フォーム、parameters JSON エディタ）
15. `ChatOptions.tsx` に「別名で保存」「上書き保存」「詳細編集」ボタン追加
16. UX 検証: 新規プロバイダ作成 → 接続テスト → モデル作成 → チャットで使用、の一連の流れがスムーズか

### Phase 4 — ドキュメント整備

17. `CLAUDE.md` の「Model Configuration」セクション更新（provider_ref、UI 操作、protocol 一覧）
18. `docs/getting-started/` に「カスタムプロバイダ追加ガイド」を追記（Kimi・LM Studio・llama.cpp サーバー の具体例）
19. `README.md` の機能リストに記載

### 将来 Phase（範囲外、メモのみ）

- **モデル単位の任意fallback chain**（2026-07-16、まはー構想）:
  - 各model configから、障害時に切り替える別modelを順序付きで指定できるようにする。
  - fallback先は同一provider・paid modelに限定しない。free→paid、重量級→軽量、remote→local、別providerへの切替を同じ仕組みで表現する。
  - 現行routerのように「free失敗時は固定paid clientへ切替」「一度成功するとprocess全体をpaidへ固定」する暗黙policyは廃止し、requestごとにmodel configの明示chainを評価する。
  - failure分類は例外文字列substringではなくproviderの型付きstatus/retry metadataを使う。認証・入力不正・content policy等、fallbackしても解決しない失敗はchainを進めない。
  - streaming開始後や外部tool副作用後にはmodel fallbackでrequest全体を再実行しない。fallback可能なのはLLM出力・副作用がまだ確定していない境界だけとする。
  - chainの循環、存在しないmodel、利用不能credential、最大段数をload時に検証する。実行logには元model、選択先、分類済み理由を本文なしで残す。
  - paid modelを含むchainは明示opt-inとし、将来はbudget/cost ceilingもchain policyへ持たせる。
  - **今回（監査第二陣）は新規実装しない**。まず暗黙のprocess-global paid固定を停止し、明示設定なしではfallbackしない安全な暫定形へ直す。その後、本項を基準仕様としてUI・schema・runtimeを設計する。
- `llm_clients/factory.py` の各 `if protocol == ...` 分岐を `_build_*_client()` 関数に分割するリファクタ（Phase 1 では分岐条件の変更のみで保留）
- Anthropic 互換プロトコル（DeepSeek-Anthropic 互換等）対応
- Gemini 互換プロトコル対応
- プロバイダごとの推奨パラメータプリセット（OpenRouter 用、vLLM 用 等）
- プロバイダの export / import（JSON ファイルダウンロード・アップロード、コミュニティ共有）
- 接続テスト時に取得したモデル一覧から「全モデルをまとめて作成」ボタン

## 検証観点

実機検証で必ず通すケース:

- **新規プロバイダ作成（OpenAI 互換）**: LM Studio をローカルで起動 → UI でプロバイダ作成 → 接続テスト成功 → モデル作成 → チャットで応答取得
- **新規プロバイダ作成（Ollama 互換）**: Ollama を別マシンで起動 → リモート IP でプロバイダ作成 → 接続テスト成功
- **接続失敗の挙動**: base_url タイポ・API キー env 未設定の場合、エラー内容が UI に表示される
- **builtin モデル編集**: Claude Opus 4.7 の thinking_effort を編集 → user_data にコピーが作成される → 編集前の builtin は変わらない
- **チャットからの保存**: ChatOptions で temperature を変更 → 「別名で保存」→ 新規モデルがリストに出現
- **チャットからの上書き（builtin）**: ChatOptions で値変更 → 「上書き保存」→ 確認ダイアログ → user_data コピー作成 → 上書き
- **プロバイダ削除時の参照確認**: 使用中のプロバイダを削除しようとすると、参照モデル一覧が表示されて警告
- **`provider_ref` 解決**: プロバイダの base_url を変更 → 参照する全モデルが新 base_url で動作
- **既存 builtin モデルの後方互換**: 100+ 個の既存モデルが従来通り読み込まれ、API 経由で利用可能
- **削除されたプロバイダを参照するモデル**: ロード時に警告ログ → モデル管理 UI で「壊れた参照」警告表示 → 修復 UI から別プロバイダに付け替え可能

## 補足: 設計上の前提

OpenAI 互換 API の機能差は provider の `openai_compat_options` で宣言し、
参照モデルへ継承する。`supports_stream_options` / `supports_function_tool_choice` /
`supports_message_name` / `supports_sampling_with_reasoning` は省略時 true、false のときだけ SDK 送信直前で変換する。
`supports_sampling_with_reasoning: false` は `reasoning_effort` が `none` 以外のときに `temperature` などの
サンプリング指定を除く宣言で、同梱では `openai` だけが持つ (理由は `docs/reference/providers.md`)。
特定関数の強制はその関数一つと `required` に変換して意味を保持する。
モデルに同欄を直接書いた場合は辞書全体が provider より優先する。
Sarashina の接続・モデル・検証は [sarashina_provider.md](sarashina_provider.md) を参照。
Meta (Muse) の接続・モデル・検証は [meta_muse_provider.md](meta_muse_provider.md) を参照。

- **接続テストはサーバー側から実行**: フロントから直接 `localhost:1234` 等を叩くと、SAIVerse が別マシンで動いていてユーザー PC で LM Studio が動いている場合に接続できない。サーバー側 API として実装することで「SAIVerse が見える場所」での疎通確認になる
- **expansion_data のプロバイダも対象**: 将来的にアドオンが独自プロバイダを同梱する余地として、`expansion_data/<addon>/providers/` も `iter_files()` の対象に含める
- **既存の `is_model_available()` との関係**: 環境変数チェックは引き続き機能。`provider_ref` 経由で `api_key_env` を解決した後、既存ロジックがそのまま使える
- **`get_provider_for_model()` ヘルパー**: UI での「このモデルはどのプロバイダを使っているか」表示用に、新規ヘルパーを `model_configs.py` に追加（`provider_ref` 優先、なければ `provider` フィールドから推定）

## 経緯 (2026-10-01 in_flight 記録テーブルより移送)

- 2026-10-01 (記録テーブルの行を差し替えた): PR #320 はマージ済みで v0.3.15 に載った (release_history の v0.3.15 の範囲) ので、PR 確認待ちの文面を外した。 記録テーブルから押し出した旧文面: 「実装・隔離環境での画面と保存の確認まで完了し、PR を作って確認待ちにする。次 = まはーが PR の内容を確認してマージし、実機のプロバイダタブでキー設定ボタンと保存の反映を見る。」(誰待ち: まはー (PR 確認 → 実機確認))
- 2026-10-01 (記録テーブルの行を差し替えた): 2026-10-01 のまはーの実機確認で、Gemini の無料枠のキーを設定できない不具合が見つかったので、検証待ちから実装待ちへ戻した。 記録テーブルから押し出した旧文面: 「v0.3.15 として発行済み。次 = 実機のプロバイダタブで、キー設定ボタンと保存の反映を見る。」(誰待ち: まはー (実機確認))
- 2026-10-02 (記録テーブルの行を差し替えた): 公式サイト https://saiverse.net が公開され (ページが開くことを確認)、README に公式サイトへのリンクを足したので、OpenRouter アプリランキングの行から「サイトのデプロイ待ち」を外した。 記録テーブルから押し出した旧文面: 「ランキングから辿れる saiverse.net はデプロイ待ちで、それまで宣伝としては半分。」(誰待ち: まはー (実機検証) / 外部 (サイトデプロイ))
