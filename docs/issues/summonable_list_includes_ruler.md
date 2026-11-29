# 人物の画面の「呼ぶ」一覧に、ゲームの Region の Ruler が出てくる

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の A7)

## 何が食い違っているか

「いまの部屋に呼べるペルソナの一覧」を作る規則が、二つの場所に書かれている。

1. `manager/runtime.py` の `RuntimeService.get_summonable_personas` (呼べるペルソナの名前の一覧を返す関数)。派遣中のペルソナと、もう同じ部屋にいるペルソナを除き、さらに特殊なペルソナ (`persona_role` が入っているもの。いまは Region RPG の GM である Ruler だけ) を除く。

   ```python
   if not p.is_dispatched and p.current_building_id != here
   # 特殊ペルソナ (Ruler 等) は通常世界の召喚対象にしない
   and p.persona_role is None
   ```

2. `api/routes/people/summon.py` の `get_summonable_personas` (画面が呼ぶ `GET /api/people/summonable`)。`manager.personas` を自分で順に見て、派遣中のペルソナと、同じ部屋にいるペルソナだけを除く。`persona_role` は見ない。

画面 (`frontend/src/components/PeopleModal.tsx` の「呼ぶ」タブ) が使っているのは 2 の方である。1 の関数は `manager/admin.py` と `saiverse/saiverse_manager.py` から名前で取り出せるようにしてあるが、リポジトリの中で実際に呼んでいる場所は見つからなかった。Ruler を除く規則は、使われていない側にだけある。

## 利用者やペルソナから見て、何が起きるか

ゲームの Region を作って Ruler を置いた利用者が、別の部屋で人物の画面を開くと、「呼ぶ」タブに Ruler が並ぶ。Ruler は `saiverse/saiverse_manager.py` の Ruler を作る処理で、Region の控室 (ゲームの入口になる部屋) を私室として作られ、そこに常駐する前提で動いている (`manager/runtime.py` の `_build_responding_personas` の説明書き「Ruler は控室に常駐したまま Region 内全 Building の発話を受ける」)。

呼ぶボタンを押すと、`summon_persona` (`manager/runtime.py`) は Ruler かどうかを確かめずに移動させるので、Ruler は控室を離れて利用者の部屋へ来る。そのあとゲームの部屋で何が起きるか (控室にいない Ruler がゲームの発話をどう受けるか) は、コードを読んでも確かめていない。

Ruler を作っていない利用者には、何も起きない。

## 揃え方の選択肢

1. **画面の一覧も Ruler を除く (manager 側の規則に揃える)。** API が `get_summonable_personas` の規則を使うようにする。選ぶと、「呼ぶ」タブから Ruler が消える。Ruler を呼びたい利用者は呼べなくなる。
2. **Ruler も呼べるものとする (API 側の動きに揃える)。** manager 側の規則を消す。いまの画面の見え方は変わらない。Ruler が控室を離れることを、ゲームの仕組みが受け止められるかを別に確かめる必要がある。
3. **一覧からは除き、呼ぶ処理そのもの (`summon_persona`) でも Ruler を断る。** 選ぶと 1 と同じ見え方に加え、画面以外の経路 (スペルなど) からも Ruler は呼べなくなる。

書き手の推奨は 1 である。Ruler を除く規則は、Ruler を作ったときに、控室に常駐する前提に合わせて意図して足されたものに見えるからである。ただし、画面以外から Ruler を呼ぶ経路があるかは確かめていないので、3 まで要るかはオーナーの判断に委ねる。

## 確かめたこと・確かめていないこと

確かめたこと:

- 二つの関数の中身と、画面が 2 の API を呼んでいること (`PeopleModal.tsx` の `apiFetch('/api/people/summonable?...')`)。
- 1 の関数を呼ぶ場所が、リポジトリの Python のコードに無いこと (名前を取り出す代入と、包むだけの関数だけがある)。
- Ruler は `persona_role="ruler"` で作られ、ほかに `persona_role` を入れて作る場所は無いこと。
- `summon_persona` は `persona_role` を見ないこと。

確かめていないこと:

- Ruler を呼んで控室から動かしたときに、ゲームの進行が実際に崩れるか。
- 2026-09-09 の検証の棚卸し (`docs/audits/2026-09-09_product_verification_inventory/inventory.md`) にも同じ指摘が書かれているが、そこから先に判断が出たかは見つけていない。
