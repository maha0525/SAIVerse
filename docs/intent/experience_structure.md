# Intent: 体験の構造 — 包含の木・digest・継承 DAG

**ステータス**: 実装中 (v0.5 2026-07-22 — **工程(3) = W13 (継承 DAG の構造 + 範囲オープン時の機械的な DB 書き込み) 実装済み・実機検証待ち** (2026-07-22)。**工程(2) = W4 実装済み・実機検証待ち**: Chronicle 生成の episode 整列化 (alignment/executor/bands)、恒等転写・恒等圧縮・サイズ基準の統合 (consolidation)・列のあふれ処理・上位ノード境界保護・既存データ移行バックフィル・Track Chronicle 生成廃止。**工程(1) (a') = W1 実装済み・実機検証待ち** (2026-07-19、コミット e0ee4ff)。残る工程(3)(4) は計画書 W13/W14。上位要約への統合 (consolidation) アルゴリズム=モック検証済み確定・digest正準=咀嚼層・移行=再生成なし移行・継承エッジ=アクティブスレッド選択型・MAv2=並置・知覚側=薄く保持し実装分離)
**位置付け**: 記憶系の最上位 intent。生ログ・Chronicle・Memopedia・episode・知覚バッファ・メティス記憶ブリッジの取り込みを **一つの構造** の下に統合する。個別文書はここを指す参照に格下げされる (§10)。
**前提**: [concept_consolidation.md](concept_consolidation.md) (Memory Atlas) / [persona_cognition/judgment_points.md](persona_cognition/judgment_points.md) §6 ((a') 統合) / [metis_memory_bridge.md](metis_memory_bridge.md) / [../issues/chronicle_cross_thread_mixing.md](../issues/chronicle_cross_thread_mixing.md) / [../issues/memory_continuity_graph.md](../issues/memory_continuity_graph.md)

---

## 1. 病巣の診断 — なぜ多方面の問題がここに収束するか

2026-07-18 の実機観測と設計対話で、別々に見えていた問題群が二つの混同に還元された:

1. **圧縮単位が体験単位と一致していない**。Chronicle 生成は 20 メッセージのバッチで切る (トークン都合) が、ペルソナの体験は episode で区切れている。→ スレッド混線 (「γの後にδ」の時系列の嘘)、digest の二重圧縮 (episode digest がバッチあらすじに再圧縮される)、同一事実の 4 重記述。
2. **会話ログが保管庫と提示コンテキストを兼ねている**。正式な置き場のないもの (システム通知・判断状況文の paired_action・digest) が全部会話ログに直接挿入され、以後の全 Pulse のコンテキストに乗り続ける。→ 通知洪水、判断状況文の残存 (実測: 7/16 の状況文が 7/18 のプロンプトに滞留)、知覚バッファ→会話ログ直挿しの場当たり的な暫定構造。

head は capture→store→render で既にこの規律を卒業している (統合工事 §6)。本 intent は同じ規律を記憶の残り全部に通す。

## 2. 存在論 — 体験と射影の三層

ペルソナの**体験** (情報より抽象的な原初) がまずあり、それをどの方向から見るかで異なる層が見える:

| 層 | 射影の方向 | 実体 |
|---|---|---|
| **事実層** | 事実方向 | 生ログ (messages) |
| **咀嚼層** | (解釈の手前の必須工程) | Chronicle ツリー = 範囲ノード × digest |
| **解釈層** | 解釈方向 (複数あって当然) | 意味の地図 (Memopedia)・目的の地図 (目的の木) |

- **地図と土地はどちらも情報**であり、属性差ではなく**射影方向の差**。Atlas の「地図の閲覧室」はこの整理で完成する。
- **時間の地図 (Chronicle) だけは解釈を持たない**。強いて言えば咀嚼。咀嚼物だけから解釈すると見誤るため、**解釈層への書き起こし (Memopedia Fragment 抽出等) は必ず咀嚼前の生ログまで見られる必要がある** (現行の entity_extractor は既にこれを満たす — 生ログから抽出している)。
- episode / life は事実として存在するのではなく、**体験を解釈する手前に必要な範囲指定**。digest はその範囲に付く装飾 — LoD 制御におけるローポリモデル。

## 3. 構造 — 木は一本、関係は二つ

### 3.1 包含の木 (範囲ノードの階層)

```
時代 ⊃ life ⊃ episode ⊃ 子episode (必要時のみ) ⊃ … ⊃ 生ログ (葉)
```

- 範囲ノードは**解釈の道具**なので、システムが統合 (consolidation) 用の範囲ノード (チャンク) を作成することに制約は設けない。すべての digest は何らかの範囲ノードに付く — 例外なし。
- **再帰の下限**: 葉は「生ログを直接持つ episode」。pulse / beat はノードにしない — それらは実行の粒度で、実行記録テーブル (execution_ledger) の管轄。物語の最小単位は episode。
- pulse は**関節**として使う (§6)。

### 3.2 digest — 全ノード共通の装飾 (Chronicle との統合)

- **Chronicle と digest は同一概念として統合する**。構造の名は **Chronicle ツリー**、中身は全部 **digest**。
- Lv 番号は廃止。深さは木から創発する導出値 (実装の `level` 列は導出キャッシュに格下げ)。「Lv2-1」問題は木の深さ一次元で既に解決済み (混線 issue) — その最終形。
- digest の出自はメタデータで区別: `episode` (閉じ判断が原本から生成) / `batch` (押し出し時の統合 (consolidation) 生成) / `identity` (恒等圧縮 = 生のまま) / `label` (presence の自明ラベル)。
- **親ノードの圧縮ビュー = 子ノードたちの digest の列**。子を unfold すれば再帰的に降りる — bridge §4-4 の LoD 折りたたみは機能として後付けせず、この構造から導出される。読み取り処理 (unfold) は origin_episode 層0タグで生ログまで到達する ((a') で新設する episode 読み取りスペルがその原始関数)。
- **digest の正準の置き場は咀嚼層の保存先 (memopedia 側 / 専用ストア) であって messages ではない** (まはーの設計決定 2026-07-18)。理由: digest は解釈用に作られる生成物で**事実ではない**。「digest をこのように記述した」というメタ判断は事実なので message として残ってよい — この区別を混同しない。コンテキスト構築処理は「圧縮された episode」を認識して digest を咀嚼層から引いてレンダリングする。(a') 実装への影響: レンダラが載るまでの暫定期は digest を message にも置く二重化が要る可能性 — W1 実装時に確定。
- 既存部品との対応: 作業セッション digest ((a') で post_session が原本から書く) = episode ノードの digest。**day_report (一日新聞) = life ノードの digest**。あらすじのあらすじ = 時代ノードの digest。「あらすじ」の語は UI 表示名として残してよいが、概念語は digest に統合。

### 3.3 継承 DAG (認識の連続性) — 木と独立な第二の関係

体験は必ずしも直列でない。範囲ノードに**継承エッジ** (0..n 親) を張る:

- **継承 ≠ 時刻**。従来は created_at を継承の代用品にしていたことが時系列の嘘の根本原因。時刻は属性に降格し、語り (咀嚼) の文脈は継承エッジに従う。
- エッジには**層の型**がある: **事実層の継承** (生ログごと繋がる — スレッド継続・リプランティング) / **咀嚼層の継承** (メモリ・digest 経由で知っている)。連続性は 0/1 でなく強度 (bridge §1.3 のテセウスの船の存在論) — エッジの層がその強度の形式化。
- **同一機構で表現されるもの**: ①会話の分岐・再生成 (ユーザー要望 — 分岐点は元スレッドの特定メッセージ = pulse 関節にアンカー) ②並列体験の統合 (γδ→ε: εは両方を咀嚼層エッジで親に持つ) ③SAIVerse Lite への一時引っ越しと帰還マージ ④メティス取り込み (transcript の parentUuid がエッジ原料 — 保全済み)。
- SAIVerse 内部では「起きない前提」だったが、分岐・再生成の実装で前提ごと消える。**ネイティブ構造として置く** (取り込み用の特例にしない)。
- 生成規律: **咀嚼は継承チェーンに閉じる** (コンテキスト参照は継承祖先のみ)。bridge §3.5 の「thread スコープ生成」はこの近似だった — 一般解に置き換わる。
- 読み規律: 注入・UI は時刻順に並べてよいが、並列だった枝は並列と分かる形で提示する。

## 4. 圧縮の原則 (七本柱)

1. **eviction 時圧縮 (古い会話の押し出し時)**: 圧縮は「生ログが提示コンテキストから押し出される (eviction) 瞬間」に行う。作業セッション = クローズ即 (volatile でフレームごと終了・押し出し → (a') の 1:1 digest)。会話 = Metabolism 押し出し時。presence = ラベルのみ。
   - **不変条件 (絶対・下限)**: 押し出された (eviction) 生ログは、**必ずどこかの一次あらすじに入る**。この原則の核心は「押し出されたものだけを Chronicle 生成する」という上限ではなく、「押し出されたものは必ず Chronicle 生成されている」という下限。押し出し範囲に要約漏れの欠損区間が空くこと (想起が拾えない = 実質消失) が最も重篤な失敗。
   - **eviction (古い会話の圧縮) の粒度と計算方法** (2026-07-25 設計確定): eviction の対象は時系列の一本線ではなく **episode 単位** (open episode は単独で pulse 関節細分 §6 により部分 digest、closed episode 同士はまたいで統合する)、基準量はメッセージ数ではなく**文字数の 3 段階の閾値** (低 = 直近の保護範囲 / 目標 / 高)。基準仕様 (正) は [chronicle_eviction.md](chronicle_eviction.md)。
   - (旧案の記録: 2026-07-24 に一度ここへ入れた「一次あらすじの端数を提示中の生ログを最小限巻き込んで確定する (二重化受容)」は、open episode を分断する欠陥で撤回 — 経緯は chronicle_eviction §7)
2. **原子であって量子ではない**: episode は分割禁止・**結合可**。Lv.1 相当の digest は「連続する 1 個以上の episode を覆う」。豆粒 episode (一言会話等) は隣接の未圧縮 episode と統合する — 統合した方が物語として正しい記憶になる。
3. **恒等圧縮**: 閾値未満で統合する相手もいない範囲 (digest 済み episode に挟まれた豆粒等) は**生のまま 一次あらすじとして置く** (LLM コールなし)。zip の stored ブロックと同じ — 圧縮の目的関数は提示面積の最小化であって要約という儀式ではない。1000 字スキップ (Track Chronicle) の一般化。
4. **同一レベルの再圧縮禁止**: digest を**同じレベルの** digest の材料にしない (現行の「digest がバッチあらすじの材料として再消費される」構造は廃止)。統合的な語り直しは**上位ノードの役割** (親の digest が子の digest 群を統合 (consolidation) する — レベルが違うから正当)。
   - **禁止は同一レベルに限る** (2026-07-25 明確化): 上位への統合 (consolidation) は禁止の例外ではなく**この機構の本体**。限定を落とした「digest を再圧縮しない」という引用は、「一度 digest になった範囲はもう上へ圧縮できない」という**存在しない行き止まり**を作る。実害が出た例 = chronicle_eviction §8「圧縮区間そのものを上へ圧縮 (統合) する道が無い」はこの誤読から生まれていた (圧縮区間の一次あらすじは未統合のまま一次あらすじの列にあるので、通常の列のあふれで二次あらすじへ統合される — 道は最初からあった)。引用するときは必ず「同一レベルの」を付ける。
5. **連続統合のみ**: 非連続な範囲を一つの digest に統合 (consolidation) しない (偽の隣接 = 時系列の嘘と同罪)。継承チェーンを跨ぐ統合も同様に禁止。
6. **統合 (consolidation) はレベルでなくサイズ、駆動は列のあふれ** (2026-07-18 詰め): 木に層は無く、各ノードは**サイズ** (要約対象の生ログ量 — 単位は文字数が暫定推し、メッセージ数/pulse 数はメタデータ併記) を持つ。episode / life / 時代は一部ノードの**意味ラベル**であって必須の下限 (階層) ではない (自律行動しないペルソナのデータ領域は無名チャンクのみで構成される — life 層を通らない分布は正常)。
   - **トリガー = 第1原則の再帰適用**: 提示コンテキストは階層ごとにある (生ログの提示コンテキスト → 一次あらすじの列 → その上の列 → …)。ある列の古い端が提示予算からあふれて押し出される (eviction) とき、それが上位への統合 (consolidation) のトリガー。タイマー・個数ルールは置かない。
   - **統合方法 = サイズで次数を決める** (幾何級数、底は 10 が暫定): 押し出される (eviction) 端から連続ノード列を合計サイズが次の次数に達するまで統合 (consolidation) して親を作る。**既に上の次数のノードは境界として**巻き込まない (旧 Lv3 等は再要約されない = 移行の約束が構造的に守られる)。統合の範囲が life の子集合と一致すればその親は life ノード (意味ラベル付き)、しなければ無名チャンク。
   - 検証: 自律行動しないペルソナではこの機構が現行の 20→200→2000 と同じ振る舞いに退化する (底10・最小単位≒20)。「10 life で時代」も導出既定値に降格。
7. **最古をサイレントに落とさない** (memory_architecture_v2 §10-4 から輸入): レンダリングの予算がどれだけ厳しくても、提示は粒度を粗くして全期間をカバーする。人生の冒頭がサイレントに消えることは統合 (consolidation) でも読み込みでも起きてはならない。

## 5. バッチ生成の位置づけ

バッチ生成 (Metabolism の一括処理) は廃止ではなく**降格**: episode に分かれていないデータ領域 (旧データ・未分割インポート・episode 間の隙間) のフォールバック。run 分割ルールは「20 件で機械的に切る」から「**episode を原子として、意味のある量に達するまで統合 (consolidation) する**」に置き換わる。

## 6. 巨大 episode — pulse 関節による内部細分

- episode の長さに縛りはない (マラソン会話・取り込み thread 丸ごと等)。**長さを理由に episode を分割しない** — episode は出来事の記録であり、保管都合で事実側を歪めるのは §1-2 の混同の再発。意味的な再分割 (メティスの分割エディタ) は事実の訂正であり正当。
- 巨大 episode は**内部に子 episode を生やして**部分圧縮する。切る位置は **pulse 関節** (認知の一巡の境界) — 原子ルールの再帰形: 「圧縮はどの階層の単位の内部も切らない。統合 (consolidation) するときは episode を丸ごと、区切るときは pulse を丸ごと」。
- 開いたままの episode でも、押し出される範囲を「丸ごと eviction 済みの pulse 群」単位で子 episode 化して部分 digest にできる (eviction 時圧縮の原則は範囲単位で効く)。
- 全体像 (episode 総括 digest) は部分 digest 群を統合 (consolidation) する親ノードとして自然に構成される。
- 取り込み素材 (CC transcript) には parentUuid の往復構造 = pulse 相当の関節が最初から記録されている。

## 7. 知覚・通知 (病巣の後半) — 方向のみ確定、詳細は後続

- 知覚バッファのイベント・システム通知は**イベント記憶領域への書き込み (DB 記録)** とし、コンテキストへは**レンダリング (整形変換) を通してのみ**乗せる。会話ログへの直接挿入 (event_message 直挿し) は段階的に廃止。
- レンダリング原則: 新しいうちは逐語、古ければ集約 (窓集計新聞のパターンを一般化)。通知は所属範囲 (episode / life) に紐づき、範囲の eviction (古い会話の圧縮) と共に digest へ圧縮 (要約に置き換え) される。
- 判断の状況文 (paired_action) のような処理記録は実行記録テーブル (execution_ledger) の管轄に寄せ、会話ログへの混入対象から外す方向 (W1 で finalize を触る際に検討)。
- **この節は薄い**。機構詳細 (バッファのスキーマ・レンダラの位置・移行) は本 intent の改訂または子 intent で詰める。

## 8. 実行記録テーブル (execution_ledger) との責任分界

- **実行記録テーブル (execution_ledger)** = 実行の粒度 (pulse / beat) の機械的記録 —「何が実行されたか」。
- **本構造** = 物語の粒度 (episode 以上) の体験的真実 —「私に何が起きたか」。
- episode は両者の境界 (接点): ペルソナにとって意味を持つ最小単位、かつ機械が完全に記述できる最大単位。

## 9. 既存部品との対応表 (バラバラに作られていた正しい部品)

| 既存部品 | 本構造での位置 |
|---|---|
| 作業セッション digest + (a') 統合 | episode ノードの digest (1:1、クローズ時) |
| day_report (一日新聞) | life ノードの digest |
| あらすじのあらすじ | 時代ノードの digest |
| Track Chronicle 1000字スキップ | 恒等圧縮の前例 (§4-3 に一般化) |
| Sluice (記憶抽出、旧 gold_panning) | eviction (古い会話の圧縮) 時の解釈層抽出 (咀嚼と別軸で共存) |
| 窓集計新聞 | 知覚レンダリングの前例 (§7) |
| thread スコープ生成 (bridge §3.5) | 継承チェーン閉じ生成の近似 → 一般解へ |
| 中間ノード方式 (thread ノード) | 包含の木の thread 範囲ノード |
| episode 読み取りスペル ((a') 新設) | LoD unfold の原始関数 |
| 層0タグ origin_episode | 葉→範囲の帰属 (読み取り用の参照キー) |
| parentUuid 保全 (bridge §3.2) | 継承エッジの原料 |

## 10. 統合・格下げされる文書

- [../issues/chronicle_cross_thread_mixing.md](../issues/chronicle_cross_thread_mixing.md) — 案 C は §4/§3.3 に一般化されて統合。issue は本 intent への参照に格下げ
- [../issues/memory_continuity_graph.md](../issues/memory_continuity_graph.md) — §3.3 に統合
- [metis_memory_bridge.md](metis_memory_bridge.md) §3.5 — 生成・格納・読み込みは本構造の最初の利用者として読み替え
- [memory_architecture_v2.md](memory_architecture_v2.md) — 関係の整理が必要 (設計決定 §11-6)
- [persona_cognition/judgment_points.md](persona_cognition/judgment_points.md) §6 (a') — 本構造の episode digest 生成の実装第一号 (W1 で先行実装)

## 11. 設計決定事項

**解決済 (2026-07-18 まはーの設計決定)**:

2. **digest の正準の置き場 = 咀嚼層の保存先** (§3.2 に反映)。digest は解釈の生成物で事実ではない — messages に混ぜない
3. **移行 = 再生成なし**。既存ユーザーの大量 Chronicle は無駄にしない — 新アーキテクチャの語彙 (サイズ値等) をバックフィルして新形式へ移行させる。~~要約済み範囲 (coverage) は arasuji_progress の記録から復元~~ → **実装時確定 (2026-07-21 W4)**: arasuji_progress は last_processed 一点のみで範囲を持たず不成立。coverage_chars は source_ids → messages 実測 (Lv2+ は子の合計)、欠損 source は content 長 × 10 の圧縮率近似 + `coverage_estimated` マーカー (`bands.backfill_coverage`)
4. **継承エッジ**: ε 型は「どのスレッドを直接の元として続きを始めるか」を選ぶ (既定 = 最終発言が最新のスレッド、明示選択で上書き — ChatGPT インポートのアクティブスレッド選択と同型の前例あり)。直接継続の親 = 事実層エッジ、他の親 = 咀嚼層エッジ。選択さえあれば DB への書き込みは範囲が開いた瞬間に機械的に行われる
5. **時代の生成 = 個数/期間ルールでなくサイズ+あふれ駆動** (§4-6 に一般化して反映)。life 層は必須の下限 (階層) ではない
7. **単位=文字数・次数の底=10 は暫定 OK** (モックで検証)

8. **上位要約への統合 (consolidation) アルゴリズム = モック検証済み・確定** (2026-07-19 まはーの設計決定): air_city_a の実ログ (messages 2,698 / episodes 60 / 旧Lv1×188・Lv2×15・Lv3×1) を予算可変のインタラクティブ可視化で確認。U=1万字・B=10 で初期状態 (更地) から 32 提示ノード (統合 191 回)、「現状から」でも旧 depth-1 ノードの時代化 (同じ次数どうしの統合) が正しく発動。豆粒が連なるケースは 28 ノードで 1 チャンク (個数でなくサイズ判定の効果が可視で確認された)。この仕様で本実装へ。既存 Lv 中央値 (9,708字 / 11.4万字 / 136万字) が U=1万・B=10 をほぼ実測支持している点も記録

6. **memory_architecture_v2 との関係 = 並置** (2026-07-19 まはーの設計決定)。境界線: ゾーン A (コア記憶)・ゾーン C (自動想起)・Memopedia 再編・インポート・農園は MAv2 の管轄のまま。**Chronicle の生成の単位とトリガーは本 intent へ移管** (MAv2 §6.1 に移管注記済み — 産物のフラクタル性と既存データ非破壊は両文書共通の不変)。MAv2 §6.2 の読み込み予算制は「粗いノードが無いデータ領域」のフォールバックとして共存。3 ゾーンモデルは不変 — 本 intent のコンテキスト提示はゾーン B の中身の世代交代 (位置=head・更新契機=Metabolism/anchor 量子化・キャッシュ安定性は不変)。MAv2 不変条件 §10-4 を本 intent §4 に輸入 (下記 7 原則目)

10. **Track Chronicle = 廃止方向** (2026-07-19 まはーの設計決定): 独立生成キューとしての Track Chronicle は完全廃止の直感、廃止は早めでよい。ただしそれが解こうとしていた本丸 —「同一 Track の episode 間で『この前は何やったんだっけ』を即座に思い出す」— は未解決のまま残る (机メモは前日つなぎで実質機能していない)。この再訪問題は別 issue [track_episode_continuity.md](../issues/track_episode_continuity.md) で扱う (episode digest 正準化後の purpose 射影による読み取り機能が有力候補)
1. **知覚側のスコープ = 本 intent に薄く保持、実装は分離** (2026-07-19 まはーの設計決定): §7 は診断と原則 (翻訳のみ・直挿し段階的廃止) を持つに留め、詳細設計と実装は [perception_buffer.md](perception_buffer.md) の後続 Phase に置く (子 intent 新設なし)。実装は圧縮側と完全分離 — event_message は既に Chronicle 材料から除外されており、知覚レンダラは現行の直挿しと共存できる (構造的依存なし・手戻りなし)。intent の肥大回避も理由の一つ

(残る未確定は §11-9 = presence 極小 episode の提示枠の占有のみ — 実装時の小物)
9. **presence 等の極小 episode の提示枠の占有** (モックで観測): サイズ 1 字の presence episode が class0 の提示枠を食う。実装時に「ラベル digest は提示予算に数えない」か「提示予算を字数ベースにする」かを決める (小物)

## 12. 実装工程 — [完了計画書](../overview/audit_remediation_plan.md) に一本化 (2026-07-19 まはーの設計決定)

工程の真実は計画書が一枚で持つ (二重管理しない)。対応関係:

0. 上位要約への統合 (consolidation) アルゴリズムのモック可視化 — **済** (§11-8)
1. (a') episode digest 生成の第一号 + 読み取りスペル = **計画書 W1 同工区 — 実装済み・実機検証待ち** (2026-07-19、コミット e0ee4ff)。digest 専用コール廃止 (3→2)・post_session が原本から digest 生成・原本注入コールローカル化・`saimemory.append_digest` による書き込み + `set_digest_ref` 後段確定・`episode_read` スペル (origin_episode 専用列 + `get_messages_by_origin_episode`)
2. Chronicle 生成の episode 整列化 (バッチ降格 + 統合 (consolidation) ルール + 恒等圧縮) = **計画書 W4 — 実装済み・実機検証待ち** (2026-07-21)。整列計画 `sai_memory/arasuji/alignment.py` + チャンク実行 `executor.py` + 列のあふれ統合・既存データ移行 `bands.py`。旧 20 件バッチ経路 (ArasujiGenerator ほか) と Track Chronicle 生成 (§11-10) は撤去。走行メモ = [W4 handoff](../handoff/2026-07-21_w4_metabolism_ledger_handoff.md)。**実機検証で §4-6 の不変条件 (次数 k ≒ U×B^(k-1)) が破れていることが判明 (2026-07-24)**: 一次あらすじの実測が 9〜6,344 字 — eviction (古い会話の圧縮) の刻み幅が U より細かいとき、§4-2 で「隣接と統合する」べき豆粒が §4-3 の恒等圧縮に落ちる (端数を次の eviction まで持ち越す保存先が無い) → [`chronicle_undersized_lv1_chunks`](../issues/chronicle_undersized_lv1_chunks.md)
3. 継承エッジの仕組み (テーブル + DB 書き込み) = **計画書 W13 — 実装済み・実機検証待ち** (2026-07-22)。`episode_inheritance` テーブル (子→親 0..n、層 = fact/digest、anchor_ref = 分岐点の pulse 関節、UNIQUE(子,親,層))。`open_episode(predecessors=...)` が範囲オープンの同一 tx で機械的に書き込む (§11-4) — 選択なしはエッジ 0 本 = 直列の縮退で既存データ無害。操作は `saiverse/experience_inheritance.py` (record_edges / get_parents / get_children / get_ancestors)。回帰 = `tests/test_experience_inheritance.py` 21 件。**残 = 消費者の配線** (継承チェーン閉じ生成・分岐再生成 UI・メティス取り込み) は後続 wave
4. 知覚レンダリング = **計画書 W14** (perception_buffer 後続 Phase) — **実装済み・実機検証待ち** (2026-08-19。設計 = 2026-08-18 まはーの設計決定: DB 記録テーブル正準 + 圧縮判断は会話の eviction (古い会話の圧縮) に便乗 (同時実行)、レビューで消費バッチ設計へ改訂。基準仕様 (正) = [perception_buffer.md](perception_buffer.md) §10。判断の状況文 (paired_action) の会話ログ退去は [別 issue](../issues/paired_action_still_resident_in_conversation_log.md) に分離)

## 経緯: 体験の構造 (記憶系の統一 intent) (2026-08-04 in_flight 管理表より移送)

> 管理表の構造再設計 (次アクション欄=前向きのみ) に伴い、それまで管理表セルに積もっていた経緯の全文をここへ移した。時系列の生の堆積であり、整理はしていない。

2026-07-18〜19 の設計対話の結晶。
三層 (事実/咀嚼/解釈)・Chronicle ツリー (包含の木×digest 統合、Lv 廃止)・圧縮七原則・継承 DAG (層付きエッジ)。
**v0.4: 全主要設計決定完了** — digest正準=咀嚼層 / 移行=再生成なし移行 / 継承エッジ=アクティブスレッド選択型 / 上位要約への統合 (consolidation) アルゴリズム=サイズ+列のあふれ駆動 (air 実ログのモック可視化でまはー検証済み、U=1万字・B=10) / MAv2=並置 (境界線記録済) / Track Chronicle=廃止方向 (再訪問題は [track_episode_continuity](../issues/track_episode_continuity.md) へ分離) / 知覚側=§7 に原則のみ・実装は perception_buffer 後続 Phase に分離。
実装順=§12: (0)モック済 → **(1) (a')=W1 同工区で実装済・実機検証待ち(2026-07-19、コミットe0ee4ff)**: digest専用コール廃止(3→2)・post_sessionが原本からdigest生成・原本注入コールローカル化・`saimemory.append_digest`による書き込み+`set_digest_ref`後段確定・`episode_read`スペル(origin_episode専用列) → **(2) Chronicle生成のepisode整列化=W4で実装済・実機検証待ち(2026-07-21)**: 整列計画(alignment)+チャンク実行(executor: 恒等転写/恒等圧縮/LLM統合、チャンク単一tx)+列のあふれ統合・既存データ移行(bands: 親子単一tx・上位ノード保護境界・coverage backfill)+eviction 時圧縮(evict boundary)+退役のepisodeスナップ+Track Chronicle生成廃止(§11-10)。
圧縮七原則を回帰固定 → **(3) 継承エッジの構造=W13で実装済・実機検証待ち(2026-07-22)**: `episode_inheritance`テーブル(子→親0..n・層=fact/digest・anchor_ref=分岐点pulse関節・UNIQUE(子,親,層))+`saiverse/experience_inheritance.py`(record_edges/get_parents/get_children/get_ancestors)+`open_episode(predecessors=)`が範囲オープンの同一tx(session=予約txにも便乗・同時実行)で機械的書き込み。
選択なし=エッジ0本=直列の縮退で既存データ無害。
回帰=tests/test_experience_inheritance.py 21件。
消費者配線(継承チェーン閉じ生成・分岐再生成UI・メティス取り込み)は後続 → (4) 知覚レンダリング(W14)
