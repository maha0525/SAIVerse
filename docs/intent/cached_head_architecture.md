# Intent Document: Cached Head Architecture

**ステータス**: 起草中 (v0.1, 2026-05-13)
**位置付け**: foundational refactor。Phase 4' (`stackchan_vessel.md` A-3-c) で発覚した「Building 移動による spell 一覧変動が prompt cache を壊す」問題を、SAIVerse 全体の context 構築の原則として物理的に保証する仕組みに昇格させるための設計。
**前提**: `dynamic_state_sync.md` (A/B/C 状態モデル) / `persona_cognition/01_concepts.md` (ライン構造) / `persona_cognition/03_data_model.md` (METABOLISM_ANCHORS の per-model 設計)

---

## 1. これは何か / 何でないか

### これは何か

LLM に送るコンテキストの **head 部分 (= prompt cache が効く先頭領域)** を、構造化された Section の集合として組み立てる仕組み。各 Section は frozen snapshot からのみ render され、live state を直接参照することを型レベルで禁じる。snapshot は明示的な再構築イベント (Metabolism 等) でしか更新されないため、cache の効いている間は head が変動しない。

snapshot の値が live state から逸脱したとき (= 世界状態が変わったが head はまだ古い snapshot のとき)、各 Section が自身の差分検出ロジックで「末尾通知ラベル」を生成し、pipeline がそれを会話履歴末尾に注入する。これによりペルソナは head の古さを認識した上で新しい状態を知ることができる。

### これは何でないか

- 既存の `dynamic_state_sync.md` の置き換えではない。dynamic_state が扱う Building 世界状態 (items / occupants / memopedia / chronicle) は本機構の Section の一つとして取り込まれる
- LLM 呼び出し全体の cache 管理機構ではない。head 部分の構築方法を縛るだけで、conversation history 部分や Metabolism anchor 周りは既存機構をそのまま使う
- 新規の認知モデルではない。`persona_cognition/01_concepts.md` のライン構造の上に乗る実装基盤

### なぜ必要か

`persona_cognition/01_concepts.md` の不変条件 7「キャッシュヒット継続を最優先」を、コード上で**気をつけて守る** のではなく**物理的に違反不能にする** ため。

現状、`sea/runtime_context.py` は live state (`SPELL_TOOL_SCHEMAS` dict、`persona.current_building_id`、addon load 状態、building system instruction の DB 直読み等) を直接参照して system prompt の各 section をリクエスト毎に組み立てている。各 section の入力が偶然安定しているから cache が効いているだけで、誰かが「現在の building を反映してこう」と修正を加えると即 cache 破壊につながる (Phase 4' / A-3-c で実際にやらかした)。

ドキュメントや memory に「気をつけろ」と書くだけでは、新規 section 追加時に必ず守られる保証はない。section の関数シグネチャレベルで live state アクセスを不可能にし、差分通知の責務もインターフェース契約に組み込むのが本機構の目的。

---

## 2. 設計原則

### head は snapshot 経由でのみ構築される

各 Section は `SectionSnapshot` (構造化された frozen 値) を入力にとり、`RenderedSection` (テキスト + media のセット) を出力する `render` 関数を持つ。`render` の引数は snapshot のみ。live state (`SPELL_TOOL_SCHEMAS` 等の global、persona 属性、DB) には触れない。

これにより「render 関数のシグネチャを見るだけで live state 依存があるかどうかが分かる」状態になる。新規 section 追加時に live state を取り出そうとすると、そもそも引数に渡されてないので物理的に書けない。

### snapshot は明示的なイベントでしか更新されない

`SectionSnapshot` は `capture(LineHeadInput)` で 1 回作られ、その後は frozen。snapshot 更新タイミングは以下のみ:

- **Metabolism** (= 既存の anchor 更新タイミング、最も基本的なリセット点)
- **Section が `refresh_on_events` で明示宣言したイベント** (例: visual context section が building entry を宣言する等)

それ以外の場面では snapshot は変更不可。section の `render` を何回呼んでも同じ snapshot を見るので同じ文字列が返る = head が安定して cache hit が継続する。

### 差分通知は Section interface に組み込む

各 Section は `diff_to_notifications(old_snapshot, new_snapshot) -> list[NotificationLabel]` を必ず実装する。これがない section は registry に登録できない。これにより「render は書いたが差分通知忘れた」を型レベルで防ぐ。

pipeline は定期的に各 section の `capture(live)` を呼んで「もし今 snapshot を更新するならどうなるか」を見て、saved snapshot との diff から `diff_to_notifications` でラベルを得る。空 list が返れば通知不要 (= 内部実装の変動など見せる必要がないやつ)、何か返れば末尾に 1 メッセージとして注入する。

### ⚠️ 新規 Section を context に出すには「2 つのチェックポイント」を通す (2026-06-29 追記)

`register_default_sections` で registry に登録しただけでは、その Section は **capture と差分通知は走るが、context には一切描画されない**。実際に LLM へ送るには、登録に加えて以下 2 つに名前を通す必要がある:

1. **`runtime_context.prepare_context` の `enabled_sections`** — render 対象の allowlist。`if reqs.system_prompt:` 等の固定セットに入れる ([[feedback_head_fixed_per_persona_model_no_gating]]: 用途で出し分けず固定追加)。
2. **`integration._compose_messages` の `SYSTEM_PROMPT_SECTION_NAMES`** (または `MEMORY_WEAVE_SECTION_NAME` / `SELF_VIEW_SECTION_NAME` の独立メッセージ枠) — composition 時にどの message へまとめるかの分類。画像を添付する Section はシステムプロンプトにまとめられない (添付できるのは独立したメッセージだけ) ので、独立メッセージ枠に置く。(旧 `VISUAL_CONTEXT_SECTION_NAME` の枠は 2026-09-06 の部屋の描画の退役で消え、2026-09-25 に自分の外見とインベントリの枠 `SELF_VIEW_SECTION_NAME` として戻った — §5.2。)

どちらか一方でも漏れると「登録済み・capture 済み・差分通知だけ出る・本文は届かない」という静かな欠落になる。実際 `autonomy_modes` / `life_purpose` / `open_notes` がこの 2 つ目を漏らして長く描画されていなかった。新規 Section 追加時は **registry 登録 + 上記 2 つのチェックポイント** をセットで必ず確認する。

**逆向きも同じ (2026-09-25 追記)**: Section を**退役**させるときは、その Section が運んでいた中身を全部数え上げ、それぞれの新しい運び手を確かめる。2026-09-06 の `VisualContextSection` の退役では「部屋の様子は知覚が運ぶから重複」という部屋の観点だけで判断し、同じメッセージが運んでいた自分の外見とインベントリが 19 日間どこからも届かなかった。組み上がったコンテキスト (LLM に渡るメッセージ列) に「ペルソナが自分について知っているべき事実」が載っていることは `tests/test_head_self_view.py` の境界テストが実際の `prepare_context` を通して確かめる (持ち物・外見に加えて、人格・コア記憶・スペル一覧)。

### ライン単位で snapshot を持つ

`persona_cognition/01_concepts.md` の通り、メインライン / サブラインは別モデルで動き、独立した prompt cache を持つ。head snapshot もライン単位で持たないと整合が取れない。

key は最低限 `(persona_id, line_id)`。入れ子ラインは親の snapshot を派生として持つ (= 親をコピーして子のモデルで動かす設計に合わせる)。

---

## 3. アーキテクチャ

### 3.1. Section interface

```python
@dataclass(frozen=True)
class MediaRef:
    path: str
    mime_type: str
    role: str  # "image" | "audio" | ...


@dataclass
class RenderedSection:
    text: str | None
    media: list[MediaRef] = field(default_factory=list)


@dataclass
class NotificationLabel:
    kind: str   # "building_image_changed" 等の機械可読ラベル
    label: str  # ペルソナに見せる文 (例: 「この場所の内装が変わりました」)
    media: list[MediaRef] = field(default_factory=list)  # 必要なら新コンテンツを tail に attach


class HeadSection(Protocol):
    name: str
    refresh_on_events: frozenset[EventType]  # 既定 = frozenset() (= Metabolism のみ)

    def capture(self, ctx: LineHeadInput) -> SectionSnapshot:
        """live state を snapshot に焼く。
        ctx 経由でしか world にアクセスできない (= live state 参照は ctx の interface で限定される)。
        """

    def render(self, snapshot: SectionSnapshot) -> RenderedSection | None:
        """snapshot から head に乗せる内容を作る。snapshot 以外参照不可。"""

    def diff_to_notifications(
        self, old: SectionSnapshot, new: SectionSnapshot,
    ) -> list[NotificationLabel]:
        """snapshot 間の差分を末尾通知のラベル列に変換する。"""
```

`SectionSnapshot` は Section ごとの構造化型 (各 Section が自前で定義)。文字列強制しない。media identity (path / hash / mime_type) や、occupants list 等の構造化データをそのまま持てる。

### 3.2. LineHeadInput

`capture` に渡される引数。world への参照を限定的に提供する。

```python
@dataclass
class LineHeadInput:
    persona_id: str
    line_id: str
    line_role: str           # "main_line" | "sub_line" | ...
    model_key: str           # キャッシュ key 識別 (per-model anchor 紐付け)
    current_building_id: str | None
    # ... 他、各 Section が必要とする scoped accessor 群

    # 内部的には manager / db への参照を保持するが、外部に直接漏らさない
    # (Section は ctx の method 経由でしか world にアクセスできない)
```

ここに渡される情報の粒度が「各 Section が capture 時に見ていい live state」を定義する。

### 3.3. LineHeadSnapshot

ラインごとの head snapshot 全体。

```python
@dataclass
class LineHeadSnapshot:
    persona_id: str
    line_id: str
    line_role: str
    model_key: str
    captured_at: float
    snapshot_version: int               # 監査用、bump で世代識別
    sections: dict[str, SectionSnapshot]  # section.name -> snapshot
```

永続化は `(persona_id, line_id)` 単位。再起動を跨いで cache を維持するため DB に保存する (= 既存 `PersonaBuildingState` テーブルと類似のレイヤー、ただしライン単位)。

> **現状 (2026-10-28 追記)**: 永続化の単位はその後 `(persona_id, model_key)` へ変わり、テーブルは `session_head_snapshot` (`database/models.py` の `SessionHeadSnapshot`) になった ([beat_execution_context.md](beat_execution_context.md) §3.1)。この行は `PASSPHRASE` 列にシステム通知の合言葉を持つ ([system_notice_delivery.md](system_notice_delivery.md) 不変条件 3)。合言葉は head の作り直し (`HeadPipeline.capture_all`) のたびに再生成し、一部の Section だけを再取得する経路では引き継ぐので、snapshot と同じ有効期間を持つ。head の本文には仮置きの記号 (`{{SYSTEM_NOTICE_PASSPHRASE}}`) だけを書き、実際の値は head の system メッセージの metadata で運んでクライアント層の最終変換でだけ差し込む。説明文は `SystemNoticeSection` (`sea/head_pipeline/sections/system_notice.py`) が出す。

### 3.4. Section registry

```python
class HeadSectionRegistry:
    def register(self, section: HeadSection, order: int) -> None: ...
    def all_sections(self) -> list[HeadSection]: ...  # order 順
    def by_name(self, name: str) -> HeadSection | None: ...
```

Section の登録は startup 時に集中させる (アドオン由来 Section は addon_loader が登録)。order で head 内の出現順を制御。

### 3.5. Pipeline 挙動

```
[snapshot 構築タイミング]
  - 初回 (Pulse 開始時に snapshot が存在しない)
  - Metabolism 発火 (anchor 更新)
  - Section の refresh_on_events に該当するイベント発生
  ↓
  for section in registry:
      snapshot.sections[section.name] = section.capture(ctx)
  permaに save (DB)

[各 Pulse 起動時の差分チェック]
  for section in registry:
      if section.dirty or pipeline.periodic_backstop_due:
          new = section.capture(ctx)
          labels = section.diff_to_notifications(saved.sections[section.name], new)
          if labels:
              accumulated_labels.extend(labels)
              saved.sections[section.name] = new  # B 相当の更新
  if accumulated_labels:
      inject_tail_notification(accumulated_labels)

[head 構築 (= LLM 呼び出し直前)]
  rendered_parts: list[RenderedSection] = []
  for section in registry.all_sections():  # order 順
      r = section.render(saved.sections[section.name])
      if r is not None:
          rendered_parts.append(r)
  head_messages = compose_messages(rendered_parts)  # text + media を message dict 列に
```

### 3.6. refresh_on_events

各 Section は cache を切る権利を持つイベントを `refresh_on_events` で明示宣言する。デフォルトは空 (= Metabolism のみ)。

宣言可能なイベント例:

| EventType | 意味 |
|---|---|
| `building_entered` | ペルソナが Building に入った |
| `system_prompt_edited` | ペルソナ / Building の SYSTEM_INSTRUCTION が UI で編集された |
| `addon_loaded` / `addon_unloaded` | アドオン load / unload で tool registry が変動 |
| `model_changed` | ペルソナが使うモデルが切り替わった |
| `appearance_changed` | ペルソナの外見画像が差し替わった |
| `spell_toggled` | スペル不使用モードが切り替わった (docs/intent/spell_disabled_mode.md §4-2 — 保存で値が実際に変わったときだけ発火) |

「全 Section が `refresh_on_events` を空にする」のがデフォルト挙動 = 平時は Metabolism までキャッシュが効き続ける。例外的に refresh が必要な Section だけ明示的に宣言する。

これにより「addon load で全部 cache 切れた」のような無自覚な破壊を、宣言の有無で監査できる。Section 設計時に「これは Metabolism まで待っていいか、それとも即 refresh が必要か」を必ず考えさせる。

---

## 4. ライン単位の扱い

### 4.1. メインライン (ペルソナ単位 1 本)

`persona_cognition/01_concepts.md` 不変条件: メインキャッシュはペルソナ全体で 1 本、Track 横断連続。

→ メインラインの `LineHeadSnapshot` は `(persona_id, line_id="main")` で一意。Track 切り替えで head は変わらない (Track のコンテキストは会話履歴本体 + 末尾通知で表現)。

### 4.2. サブライン (起点ライン単位)

起点サブラインは Track 内のサブキャッシュを連続蓄積する (= 起点が複数並走しうる場合は複数本)。

→ 起点サブラインごとに `LineHeadSnapshot` を持つ。`line_id` は起点識別子。Track 内に複数並走する起点があれば snapshot も並走する。

### 4.3. 入れ子ライン

入れ子ラインは親のコンテキストをコピーして開始、子の生存期間中だけ存在、`report_to_parent` で完了して消える。

→ 入れ子ラインの snapshot は親 snapshot をコピーして start。子の生存期間中は frozen のまま (子のモデルが違っても snapshot 内容は基本不変、ただし render 時に model-specific 加工は許容)。子完了で snapshot も破棄。

入れ子の中で更に入れ子を呼ぶ場合は再帰的にコピー派生する。

### 4.4. モデル切替 (per-model anchor との接続)

既存の `AI.METABOLISM_ANCHORS` は `{"model": {"anchor_id": ..., "updated_at": ...}}` の per-model 設計。本機構はこれと組み合わせて、ペルソナがメイン / サブ両方のモデルを持つ場合に**ライン × モデル**の組で snapshot を保存する。

`LineHeadSnapshot.model_key` がこの紐付けを担う。同一ライン内でモデルが切り替わる (= 通常起きないが、設定変更で発生しうる) 場合は `model_changed` イベントで snapshot 再構築。

---

## 5. 既存資産との関係

### 5.1. dynamic_state_sync

既存の `DynamicStateManager` は Building 世界状態 (items / occupants / memopedia / chronicle) を扱う。

→ これは本機構の **Section 群** として再解釈される。例えば `BuildingItemsSection` / `BuildingOccupantsSection` / `MemopediaIndexSection` / `ChronicleIndexSection` の 4 Section に分解、各々が capture / render / diff を持つ。

既存の `BuildingStateSnapshot` / `compute_diff` / `format_event_message` のロジックは Section 内に移植される。`PersonaBuildingState` テーブルは `LineHeadSnapshot` の永続化先に統合 or 並走 (移行戦略は実装時に判断)。

**在室者の差分の訂正 (2026-09-07)**: `BuildingOccupantsSection` が部屋替えのときに出していた「〜がいます」(移動先の同席者を全員並べる通知) は退役した。誰が居るかは移動先の「部屋の様子」に含まれていて、二重に語ることになるため ([room_state_packages.md](room_state_packages.md) §6-2「到着時は状態を、滞在中は出来事を」の役割分担のうち、消したのは到着時の状態側)。ラベル自体は `deliver=False` (`NotificationLabel` のフラグ = 検知はするが文は届けない) で残す — 比較の基準 (`last_notified`) を新しい部屋の顔ぶれまで進めないと、以後の入退室の差分が古い部屋との比較になって出なくなるため。同じ部屋に居るあいだの「入室しました / 退室しました」は本物の出来事なので従来どおり届ける。**再会の想起はこのラベルからは発火しない** — 同日中に発火点を Pulse の頭の同席チェック (`integration.inject_copresence_recall` が `manager.occupants` のいまの顔ぶれを見る) へ移した。移動の瞬間に積んだ想起は次の Pulse まで待つので、その間にさらに移動すると「もう居ない相手との再会」が届いていた。経緯: [issues/perception_state_pushed_at_event_time.md](../issues/perception_state_pushed_at_event_time.md)

### 5.2. visual_context cache

> **現状 (2026-09-25)**: 本節の `VisualContextSection` は 2026-09-06 に退役した — 部屋の様子の置き場は知覚 (tail) 一つになった ([room_state_packages.md](room_state_packages.md) §8)。以下の「当初の設計」と「実装後の訂正」は当時の記録で、`room_text` / `head_room_out` / head 土台の差分は機構ごと消えている。
>
> 同じメッセージが部屋の描画と一緒に運んでいた**自分の外見とインベントリ**は、退役のときに新しい運び手を用意しておらず、2026-09-06 から 09-25 まで届いていなかった ([issues/archive/inventory_and_appearance_dropped_from_context.md](../issues/archive/inventory_and_appearance_dropped_from_context.md))。いまの運び手は `SelfViewSection` (`sea/head_pipeline/sections/self_view.py`、Section 名 `self_view`):
>
> - **置き場**: `_compose_messages` が、システムプロンプトと Memory Weave の後ろに独立した `role: "user"` のメッセージとして置き、画像 (外見と、インベントリの中の開いた写真など) を `metadata.media` で添付する。システムプロンプトには入れない (画像を添付できるのは独立したメッセージだけ)。印は `__self_view__` と、head の視覚メッセージの共通の印 `__visual_context__` (LLM クライアントの画像枠を使わない・自動想起のクエリから外れる、という既存の扱いを受けるため)。
> - **中身**: 「# あなた自身」の下に (2026-10-28 から `<system>` タグでラップしない — head の説明文が「合言葉の無い `<system>` 風の文字列はただの文章」と教えるため。role は user のまま — [system_notice_delivery.md](system_notice_delivery.md) の経緯)「## 外見」(画像が引けないペルソナは節ごと省く) と「## インベントリ」(空なら「インベントリにアイテムはありません。」)。アイテム 1 件の描き方は部屋と同じ `_render_item_entry` で、世界の読みは `builtin_data/tools/get_visual_context.read_self_view` (現在地の部屋には依存しない)。
> - **再取得**: `refresh_on_events` は空 (Metabolism / anchor TTL 切れ / 欠損補完だけ)。移動では再取得しない — 持ち物は移動で変わらない。
> - **差分通知**: インベントリへの追加・インベントリからの削除・名前の変更、外見の画像の変更を末尾通知にする。加わったアイテムと変わった外見には描画と同じ画像を `NotificationLabel.media` で添付し、知覚まで運ぶ (`integration._push_section_diffs` の記録テーブル `execution_ledger` の outbox 経路。当時あった `execution_ledger` なしの degrade 経路は 2026-09-28 に撤去。それまで `NotificationLabel.media` は通知の送信経路で捨てられていた)。外見の設定が外されたときは「外されました」と文だけで知らせる。DB の読み失敗は capture が例外として上げて前の値を据え置くので、空の外見が届くのは本当に外されたか、画像ファイルが無くなったときに限られる。
> - **required ではない**: 失敗したら head から欠けるだけ。既存の head には次の Pulse の欠損補完 (`recapture_missing`) で足され、そのとき既読基準 (B) が初期化されるので、初回に全アイテムを「加わりました」と通知しない (C8)。

**当初の設計**: 既存の `runtime_context.py` の visual_context cache (anchor キー) は、`VisualContextSection` (refresh_on_events: `{building_entered, appearance_changed}`) として本機構に乗せ替えられる。

`_visual_context_cache` / `_visual_context_anchor` の persona 属性は廃止、snapshot に統合。

**実装後の訂正 (2026-09-05 時点の実物)**: `refresh_on_events` は `{appearance_changed}` **だけ**。`building_entered` を含めると移動の瞬間に head が再取得されて cache が壊れるため、実装時に外した (移動の事実は末尾通知で届き、visual_context は次の Metabolism まで前の Building を見せ続ける — 意図したトレードオフ。理由はコード側の NOTE にある)。この「移動しても再取得しない」性質を、`sai_memory/room_state.py` が積極的に使っている: snapshot は head 用の姿に加えて `building_id` と `room_text` (同じ瞬間の同じ部屋を知覚バッファの記法で書いたもの) を持ち、入室時の「部屋の様子」がその姿との差分だけで済むようにする ([perception_buffer.md](perception_buffer.md) §10.8.1)。`room_text` は head には描画しない。二つの姿は `build_visual_contexts` で**一度の世界の読み**から作る (二度読むと、head の姿と差分の土台が別時点になる)。

`render_head_messages` は描画のために snapshot を pin する。この pin から「head がどの部屋を見せているか」を受け取るための出力引数 (out-param) が `head_room_out` で、知覚の提示判断がそれを使う — 後から読み直すと、間に走った Metabolism / TTL の再取得で**送った head とは別の**部屋を見てしまうため。

### 5.3. system prompt の各 section

`runtime_context.py` の以下を Section 化:

| 既存 section | 移行後の Section | refresh_on_events |
|---|---|---|
| 1. common_prompt 展開 | `CommonPromptSection` | (なし、Metabolism のみ) |
| 2. ## あなたについて | `PersonaSelfSection` | `{system_prompt_edited, appearance_changed}` |
| 3. ## Building 名 | `BuildingSection` | `{building_entered, system_prompt_edited}` |
| 4. ## 利用可能なPlaybook | `AvailablePlaybooksSection` | `{addon_loaded, addon_unloaded}` |
| 6. ## スペル | `SpellListSection` | `{addon_loaded, addon_unloaded}` |
| (アドオンからの案内) | `AddonGuidanceSection` (2026-10-12、スペル一覧の直後) | (なし、Metabolism のみ) |
| (visual_context) | ~~`VisualContextSection`~~ (2026-09-06 退役、§5.2) | — |
| (自分の外見とインベントリ) | `SelfViewSection` (2026-09-25、独立した user メッセージ、§5.2) | (なし、Metabolism のみ) |
| (memory_weave) | `MemoryWeaveSection` | (Metabolism のみ) |

**判断プロンプトからの移設 (2026-07-30)**: 判断点の状況テキスト (tail) が毎回貼り直していた静的な一覧も Section 化した — `FacilitiesSection` (## 行ける場所) と `PurposeBacklogSection` (## 進行中のことと、やりたいこと)。どちらも `refresh_on_events` は空 (Metabolism のみ) で、凍結中の増減は `diff_to_notifications` が末尾通知で届ける。**一覧を head に置くことと変動通知は必ずセット** — 通知が無ければ head は「無くなったものを載せ続け、増えたものを隠し続ける」記録になる。DeskSection とは方針が逆で、**ペルソナ本人が増やしたものも通知する** (head が凍結している以上、本人が知っていることと head の記述が合っているかは別問題)。`PurposeBacklogSection` は旧 `LifePurposeSection` の「第一階層の短いメニュー」を統合した (同じ Track を head 内で二度並べない。しかも旧メニューは差分通知を持たず、放置すると通知される一覧とされない一覧が同じ head で食い違う)。詳細: docs/issues/judgment_static_lists_to_head.md

**アドオンからの案内 (2026-10-12)**: アドオンが manifest の `context_provider` で返す案内 (例: Godot 仮想身体の部屋でだけ使える全身エモートの記法) を `AddonGuidanceSection` (## アドオンからの案内) が head に置く。スペル一覧と同じく Metabolism まで凍結し、部屋の移動・アドオンの有効化と無効化・設定の変更で案内が増えた・消えた・変わったことは `diff_to_notifications` が知覚へ届ける。案内が新しく現れたときと変わったときの通知には head と同じ本文を同梱する — head が凍結している間は、通知が本文を運ぶ唯一の情報源だから。一度はリアルタイム情報 (毎ターン差し替わる末尾メッセージ) に載せたが、それでは案内が消えたことが出来事として残らず、過去に自分が書いた記法を使い続ける恐れがあったので移した ([addon_speak_hooks.md](addon_speak_hooks.md))。

Phase 4' で問題になった「spell list が building 移動で変わる」は本機構では `SpellListSection.refresh_on_events` に `building_entered` を含めない限り起きない。building 単位 visibility は実行時 gate (MCP tool wrapper) で enforce、spell 一覧自体は Metabolism まで凍結。

### 5.4. METABOLISM_ANCHORS / metabolism_anchor_message_id

既存の per-model anchor 機構はそのまま使う。本機構は anchor 更新を「Metabolism イベント」として受け取り、全 Section に capture を走らせて snapshot を更新する。

---

## 6. 不変条件

### C1. Head section は snapshot 経由でのみ構築される

`HeadSection.render(snapshot)` 以外の経路で head 文字列を組み立てることを禁止。`runtime_context.py` を本機構経由に書き換える際、live state を直接読む既存実装は順次撤去する。

### C2. Section 登録には capture / render / diff_to_notifications の 3 つが揃っている必要がある

`HeadSectionRegistry.register` は Protocol を満たす実装のみ受け付ける。1 つでも欠ければ型エラー / 登録拒否。これにより「差分通知忘れ」を物理的に防ぐ。

### C3. snapshot 更新は明示イベント経由のみ

Metabolism または `refresh_on_events` に列挙されたイベントでしか snapshot は再構築されない。これ以外の経路で `LineHeadSnapshot` を mutate するコードを書かない。

### C4. LineHeadSnapshot はライン単位で独立

メインライン / サブライン / 入れ子ラインそれぞれが独立した snapshot を持つ。あるラインの snapshot 更新が他ラインの cache を破壊しない。

### C5. 差分通知は末尾注入 (= cache 安定領域の外)

`diff_to_notifications` の結果は会話履歴の末尾に message として注入される。head の中に混ぜない。これにより head 不変条件を保ったまま「世界状態は変わってる」事実をペルソナに届ける。

### C6. デフォルトは「Metabolism まで cache を維持」

Section の `refresh_on_events` 未指定 = 空 frozenset = Metabolism のみで更新。例外的に refresh する場合は明示宣言、レビュー時にも理由がわかる。

### C7. required Section を欠いた head で LLM を実行しない (fail-closed、W6 / SEA 監査 S6、2026-07-21)

人格の同一性を担う Section (`required = True`: common_prompt / persona_self / core_memory) の **capture 失敗 (既存値なし)・render 失敗・snapshot 永続化失敗**が残っている間は、`render_head_messages` が `HeadNotReadyError` を投げ、`prepare_context` がそれを LLM 実行前に伝播させて Pulse を中断する。人格に属さない発話が本人履歴へ確定する経路を塞ぐのが目的。2026-10-28 からはシステム通知の読み方の Section (`system_notice`) も `required = True` にした — 欠けると、合言葉付きの通知 (または会話の途中の system) が読み方の説明無しで届くため (docs/intent/system_notice_delivery.md)。運用の細目:

- **失敗と空は別物**。空の snapshot を正しく capture して render が None を返すのは正規挙動 (head に出ないだけ)。fail-closed の対象は失敗のみ。
- **capture 失敗の痕跡は None ではなく欠損**。既存値があれば据え置き (stale-but-real = 直近の正しい snapshot で走る)、無ければ key を置かず `LineHeadSnapshot.capture_failures` に理由を書き込む。`ensure_snapshot` は None 値も欠損として認識し、**欠損 Section だけ** `recapture_missing` で毎呼び出し再試行する (= 復旧後の自己修復。capture_all での全再構築は 1 Section の持続故障で毎 Pulse の head 再構築 = cache 破壊 + 通知基準リセットに化けるため禁止)。
- **persist は commit 成否を返す** (`store.save` → bool。DB commit 失敗 / required Section の serialize 失敗 / required の実体値欠損は **DB に書き込まずに** False — 既存の正常な永続行を欠損行で上書きしない)。旧版の upsert は版条件付き UPDATE 一文で拒否 (並行保存の巻き戻り封鎖)。失敗が残る間は `ensure_persisted` が再試行し、成功するまで LLM を止める — 保存できていない head で応答を確定させると、restart 時に旧 head へサイレントにロールバックした事実と矛盾するため。ここでの不変条件は「durable な版 >= 描画する版」の**単調性**であって版の厳密一致ではない (restart が前進方向にしか動かなければ S6 の害は起きない)。optional Section の serialize 失敗は省いて保存し、restart 後の欠損再 capture で自己回復する。
- **optional Section の失敗は degrade** (警告ログ + head から欠落) し、次 Pulse の再 capture で自動回復する。
- required Section は capture 内で読み取り例外を無視して空を返してはならない (core_memory の旧実装が該当 — DB 読み失敗が「コア記憶ゼロの本人」に化けていた)。構造的な不在 (SAIMemory 未初期化等) だけを空として返す。
- 中断時のフォールバック先: 会話 Pulse は呼び出し元へエラー、判断点・作業コマ・schedule は記録テーブル (`execution_ledger`) の failed 行 (再試行あり)、keepalive は既存の失敗隔離で degrade。Sluice (記憶抽出、旧 gold_panning) は 2026-08-19 に失敗 = 古い会話の圧縮 (eviction) 停止 → 次回 Metabolism 再試行の厳格な扱いへ昇格した (autonomous_behavior_v3.md §13.3)。

回帰: `tests/test_head_fail_closed.py`。

### C8. 通知の既読基準 (last_notified) は通知の送信で進め、確認済み範囲だけ圧縮する (2026-08-17 / 2026-10-18)

Memopedia の保存通知は対象ページの索引項目だけを運ぶ (2026-10-18)。この場合は
そのページの状態だけを B に合成し、全体の時刻基準を進めない。別ページの未通知
変更は backstop が拾い続ける。合成はメモリ上と未ロードの保存行で共通とする。
詳細と検証: [beat_execution_context.md §3.3](beat_execution_context.md#33-head-操作の内容型通知issue-head_mutation_notification_gap-の解)。

差分通知の基準値 B (`last_notified`) を動かしてよいのは、**通知の送信が durable に確定した瞬間** (`flush_diffs` の前進 / `advance_last_notified`) と、**B がまだ無い Section の初期化** (初回 capture / 新規登録 / 欠損復帰 — 初回に全内容を「増えた」と通知するスパムの防止) だけ。snapshot の再取得 (`capture_all`) は A を最新化するだけで B に触らない。

通知した事実を変えない既読記録の圧縮は例外とする (2026-10-18)。Memopedia の
since-aware 走査で未通知差分ゼロだった時は、他モデルもそれぞれの基準から
差分を調べ、未ロードの行を含めて差分ゼロの B を圧縮・保存する。
全差分を送信した後も同じ圧縮を行う。時刻基準は走査開始の一秒前までに留め、
境界以降のページ版を残して秒精度の時刻と本文編集IDで比較する。部分通知だけで
全体の基準を進めない。走査失敗・未確定の送信・read-only preview では圧縮しない。
これにより通常の periodic backstop で古いページ別既読を回収し、毎回セッション開始
以降の全変更を取得したり保存し直したりしない。

背景: 旧実装は capture_all が B を新 A にリセットしており (「通知済み = 直近 capture」)、anchor TTL 切れの Pulse 頭・Metabolism 発火・手動の記憶整理がこのリセットを踏むたび、前回の送信以降に起きた差分が**通知されないまま既読化**されていた。実害: エリスの入退室通知が 2026-07-17 (§6-3b で model_key 解決が直り TTL 判定が実働開始) から 1 ヶ月間全滅。「A を最新に撮った」と「その差分を届けた」は別の事実であり、混ぜてはならない。

付随する規約 (Codex レビュー 2026-08-17 で同系統 3 件を修正完了):

- **B は A から独立した記録** — capture 失敗で A の key が省かれても、その Section の B は削除しない (削除すると復旧後に故障期間中の差分が届かない)。
- **event 再 capture (`capture_for_event`)・欠損復帰 (`recapture_missing`) も同じ**: B が無い Section だけ初期化し、既存 B は据え置く。
- **store への保存は「保存時点の最新 in-memory B」を書く** — 古い B のコピーを抱えた保存が遅れて着地して、並行する送信が進めた durable B を巻き戻さないよう、(persona, model) 単位で保存を排他制御（直列実行）し、保存直前に B を読み直す。B は単調にしか進まないので「新しい B + 古い A の版」は無害、逆は再起動後の再通知重複になる。
- **通知の送信経路は記録テーブル (`execution_ledger`) の一本だけ (2026-09-28)** — 以前は `execution_ledger` が無い環境向けに知覚へ直接 push する degrade 経路があったが、本番の manager は `execution_ledger` を無条件に持つのでこの経路は走らず、直すとき片方だけ直して割れる温床だったため撤去した。SAIMemory 未 ready などの送信失敗は、`execution_ledger` の送信ハンドラが例外を送出して outbox に pending のまま残し、チェックポイント / 回復 tick が引き継ぐ。
- **「検出 → `execution_ledger` に積む → B 前進」はペルソナ単位で一本に並べる (2026-09-26)** — ペルソナ P の Pulse 頭と、別のペルソナが P の部屋へ入ってきたときの検知 (`saiverse/dynamic_state.on_building_entered`、P の Beat ロックは取らない) が同時に走ると、同じ古い B から同じ差分を見つけて二回積んでいた。ペルソナ単位の通知ロックの中で三つを行い、後から来た側は進んだ B と比べる。ツール成功時の内容型通知 (`notify.py`) も同じロックに入る。**送信 (`execution_ledger` の即時送信) はロックを離してから行う** — 移動の送信ハンドラは `execution_ledger` の送信ロックを握ったまま他人の検知に入るので、通知ロックを握ったまま送信ロックを取ると逆順でデッドロックする。ロック順序は「`execution_ledger` の送信ロック → 通知ロック → 保存ロック → pipeline のロック」の一方向。経緯: [issues/archive/head_diff_notification_duplicate_delivery.md](../issues/archive/head_diff_notification_duplicate_delivery.md)
- **B の前進は、メモリに読み込まれていないモデルの組にも及ぶ (2026-09-26)** — B はペルソナとモデルの組ごとに保存され、再起動後はそのとき使うモデルの組だけが読み込まれる。読み込まれた組だけを進めると、DB にだけある別モデルの組が古い B のまま残り、後でそのモデルが読み込まれたときに同じ差分を再送信していた。`advance_last_notified_many` (一回の送信で届けた Section をまとめて受け取る。単数版の `advance_last_notified` はその委譲) は、メモリ上の組に加えて DB にだけある同じペルソナの組の B も、届けた Section の分だけ進める。DB の処理は Section の数によらず一回 (入室の送信処理は `execution_ledger` の送信ロックを握ったまま走るので、ここで往復を重ねると他のペルソナの送信処理まで待たせる)。DB からの読み込み (`load_from_store`) も通知ロックの中で行い、進める途中に古い組が読み込まれるのを防ぐ。経緯: 同 issue のケース 4。
- **再取得はメモリに組が無いとき、先に DB の B を読み込む (2026-09-26)** — 再起動後、差分検知の読み込み (`ensure_snapshot`) より先にスペルの切り替え・Metabolism などの再取得 (`dispatch_event` → `capture_all`) が来ると、`capture_all` はメモリに組が無いのを「B の無い初回」と扱い、DB に残っていた未送信の変化の B を撮ったばかりの値で上書きしていた (その変化は二度と届かない — 上の「capture_all は B に触らない」の違反)。`capture_all` はメモリに組が無ければ撮る前に `load_from_store` で読み込み、DB に行が本当に無いときだけ B を初期化する。撮影から保存までは通知ロックの中で行い、B の前進と並べる (新しいモデルの初回撮影が B の前進に割り込まれて古い値で上書きされる隙間もこれで閉じた)。`capture_all` は通知ロックを取るので、pipeline のロックや保存ロックを握ったまま呼ばない (`capture_for_event` はロックを離してから `capture_all` へフォールバックする)。経緯: 同 issue のケース 5。
- **B の保存失敗は止めない。保存に失敗した B が DB から読まれると、まれに一回重複する (2026-09-26 まはー承認)** — `execution_ledger` への登録が通った直後に B の保存だけが失敗し、B が保存し直される前にその行が DB から読まれると、古い B から同じ差分を再検出してもう一度届ける。読まれる場面は二つ: メモリ上の組の保存 (`save_last_notified`) が失敗した後の再起動と、DB にだけある組の保存 (`save_notified_sections_for_other_models`) が失敗した後にそのモデルへ切り替えたとき (再起動を挟まなくても起きる)。後者は前者と同じ失敗の別の現れとして、2026-09-26 に私 (メティス) の判断でこの受け入れに含め、まはーに報告した。自己回復の範囲は二つで違う: メモリ上の組の B は次の送信や再取得のたびに最新値で保存し直されるので、重複が出るのはその間に読まれた場合だけ。DB にだけある組の B は、同じ Section の B が次に進むまで古いまま残る (別の Section の送信や再取得では書き直されない) ので、それまでにそのモデルへ切り替えると一回重複する。`execution_ledger` と B を一つの書き込みにまとめれば塞げるが、二つの仕組みを結ぶ複雑さに見合わないとして受け入れた (元は 2026-07-21 の W6 引き継ぎに Fable の判断として記録されていたもの)。

- **並べても閉じない残り (2026-09-26 受け入れ)** — ツールが書き込んでから内容型通知を出すまでの間に差分検知が先に同じ変化を見つけた回は、変化の知らせとツール側の知らせの二通りが届く (ツール側は B を見ずに必ず出す)。詳細は同 issue の「現在の状態」。

回帰: `tests/test_head_pipeline.py` (capture_all / METABOLISM dispatch / capture_for_event / recapture_missing の基準据え置き、保存時の B 読み直し)、`tests/test_head_pipeline_anchor_ttl.py` (TTL 切れ再 capture 後の送信)、`tests/test_head_mutation_notify.py` (outbox 積みの確定後前進)、`tests/test_head_diff_notify_serialization.py` (同時検知で一回しか積まれない、送信処理は通知ロックの外)。

---

## 7. 実装方針 (Phase 分け)

実装規模が大きいため段階的に進める。Intent 確定後に詳細スケジュールを立てる前提で、現時点の粗いフェーズ分けのみ記す。

本機構は既存 `runtime_context.py` を**置き換える**形で導入する。長期の並走期間は持たない (= 並走は移植作業中の数セッションに限定、機能フラグや旧/新比較経路を恒久的に残さない)。

### Phase 1: 基盤導入

- `HeadSection` Protocol + `LineHeadInput` / `LineHeadSnapshot` / `RenderedSection` / `NotificationLabel` の型定義
- `HeadSectionRegistry` 実装
- pipeline (capture / diff チェック / render) の skeleton
- `LineHeadSnapshot` の DB 永続化 (新テーブル or 既存 `PersonaBuildingState` 拡張)
- Metabolism / 各 `refresh_on_events` の dispatch 経路

この時点ではまだ `runtime_context.py` を本機構経由に切り替えない (= 型と pipeline の準備のみ)。

### Phase 2: 既存 section の移植 + 切替

`runtime_context.py` の各 section を `HeadSection` 実装に置き換え、pipeline 経由で head を構築するように切り替える。優先順:

1. `SpellListSection` (Phase 4' / A-3-c で問題化した本命)
2. `BuildingSection` (system_instruction 直読みを snapshot 経由に)
3. `PersonaSelfSection`
4. `AvailablePlaybooksSection`
5. `VisualContextSection` (既存 anchor cache を統合)
6. `MemoryWeaveSection`
7. `CommonPromptSection`

優先順に Section を実装しつつ、最後に `runtime_context.py` の head 構築箇所を一気に pipeline 経由に差し替える。`runtime_context.py` の live state 直読み経路は削除して旧/新の二重実装を残さない。

### Phase 3: dynamic_state の Section 化

`DynamicStateManager` の Building 世界状態を Section 群に分解、本機構に乗せ替え。既存 `PersonaBuildingState` テーブルは `LineHeadSnapshot` の永続化に統合 (= テーブル併存しない)。

### Phase 4: Phase 4' / A-3-c の再実装

`SpellListSection` の `building_ids` フィルタを「実行時 gate (MCP tool wrapper) + diff_to_notifications で『使える/使えなくなったスペル』を末尾通知」の形で実装。head は building 不変。

---

## 8. 未確定事項 / 検討事項

### 8.1. `LineHeadInput` の interface 粒度

`capture` が world state にアクセスするための ctx をどこまで提供するか。あまり広くすると live state 直参照が可能になり原則が崩れる。あまり狭くすると section が表現できる内容が限られる。

→ 実装着手前に既存 `runtime_context.py` の section 群が何を参照しているか棚卸しして、最小限の accessor set を決める。

### 8.2. 差分チェックの周期

各 Pulse 起動時に全 Section の `capture` を走らせると重い。dirty flag + event-driven invalidation で抑える。

→ pipeline に `mark_dirty(section_name)` を持たせ、refresh_on_events の hook がこれを叩く。periodic backstop も持つが頻度は控えめ (例: 10 Pulse に 1 回)。

### 8.3. 入れ子ラインの snapshot 派生コスト

入れ子ラインが大量に生まれる場合、親 snapshot のコピーコストが効く。

→ 実用上、入れ子ラインの生存期間は短く同時数も限定的なので問題視しない見込み。実装時に measure。

### 8.4. テストでの snapshot 安定性検証

snapshot が「変わるべきでないタイミングで変わってない」ことを自動テストできるようにしたい。

→ Section 単位の "snapshot stability test" を pattern として整備。同じ input で複数回 capture して snapshot 同値性を確認、関係ないイベント発火で snapshot が変わらないことも確認。

---

## 9. 関連ドキュメント

- [`dynamic_state_sync.md`](dynamic_state_sync.md) — A/B/C 状態モデル (本機構が一般化する)
- [`persona_cognition/01_concepts.md`](persona_cognition/01_concepts.md) — ライン構造 (本機構が乗る基盤)
- [`persona_cognition/03_data_model.md`](persona_cognition/03_data_model.md) — METABOLISM_ANCHORS / per-model anchor
- [`stackchan_vessel.md`](stackchan_vessel.md) — Phase 4' で本問題が顕在化した経緯 (A-3-c)
- `feedback_generic_foundation_first.md` — 汎用基盤を先に作る設計哲学

---

## 改訂履歴

- v0.1 (2026-05-13): 起草。Phase 4' / A-3-c の cache 破壊問題を契機に foundational refactor として整理。Section interface + LineHeadSnapshot + refresh_on_events の 3 点セットで物理的な不変条件強制を狙う。
- 2026-09-25: `SelfViewSection` を追加 (自分の外見とインベントリ、独立した user メッセージ)。2026-09-06 の `VisualContextSection` 退役で届かなくなっていた二つを戻す。§2 のチェックポイントの説明・§5.2・§5.3 の表を現状に合わせ、退役時の「運んでいた中身の数え上げ」と組み上がったコンテキストの境界テストを §2 に追記。`NotificationLabel.media` が通知の送信経路で捨てられていたのを知覚まで運ぶよう配線した。
- 2026-10-12: `AddonGuidanceSection` を追加 (アドオンからの案内、§5.3)。前日にリアルタイム情報へ載せた Godot 仮想身体の全身エモート記法の案内を、スペル一覧と同じ head + 差分通知の道へ移した。

## 経緯 (2026-10-01 in_flight 管理記録より移送)

- 2026-10-01 (管理記録から外した): 管理記録から外した。同じ仕組み (§C8) を 2026-09-26 に広げた「部屋や持ち物の変化の知らせが、二回届く・再起動後に消えることがある」の行と、実機で見るものが同じ (入退室の知らせが届き、再取得や再起動のあとも消えないこと) なので、そちらへ寄せた。 管理記録から移した旧文面: 「再取得 (TTL 切れ / Metabolism / 手動整理) が既読基準を上書きして入退室通知が消える欠陥は、「配送だけが基準を進める」形へ修正済み・回帰緑 (intent C8)。次 = バックエンド再起動後、まはーの入退室でエリスに [システム通知] が届くかを実機確認する。」(誰待ち: まはー (実機検証))
- 2026-10-01 (管理記録から外した): 完了として管理記録から外した。2026-10-01 にまはーが実機で「入退室の知らせはしばらく見ているけど適切。消えてもいない」と確かめた。この行に寄せてあった head 通知の既読基準 (cached_head_architecture §C8) の確認も、これで済んだ。 管理記録から移した旧文面: 「同時に調べた回の二重、読み込まれていないモデルの二重、再起動後の再取得による喪失を直した変更は v0.3.15 として発行済み。次 = まはーの実機で、入退室や持ち物の変化の知らせが一回だけ届くことと、再起動や記憶の整理をはさんでも消えないことを確かめる (head 通知の既読基準の確認もこれで兼ねる)。」(誰待ち: まはー (実機確認))
