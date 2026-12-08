# 部屋を素早く切り替えると、チャット画面の上に、前の部屋の名前が残ることがある

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の F4)

## 何が食い違っているか

部屋の詳細 (名前・説明・いる人・置いてあるアイテム) は、サーバーの `GET /api/info/details?building_id=<部屋のID>` から取る。チャット画面 (`frontend/src/app/page.tsx`) は、部屋を切り替えるたびに、この同じ API を二つの別々の処理から呼んでいる。

1. `useBuildingDetails` (`frontend/src/lib/useBuildingDetails.ts`。右サイドバーとルームビューに出す部屋の詳細を取る処理)。
   - 応答が届いた時点で、まだ同じ部屋を見ているかを確かめ、別の部屋に移っていたら応答を捨てる。
   - 応答に「どの部屋を要求して得たか」を添えて持ち、いま見ている部屋と一致するときだけ使う。

   ```ts
   if (viewingBuildingIdRef.current !== targetId) return;
   setLoadedDetails({ buildingId: targetId, data });
   ```

2. `fetchBuildingInfo` (`page.tsx` の中。チャット画面の上に出す部屋の名前 `currentBuildingName` だけを取る処理)。
   - 応答が届いたら、どの部屋の応答かを確かめずに、そのまま名前を書き込む。

   ```ts
   const res = await apiFetch(`/api/info/details?building_id=${encodeURIComponent(bid)}`);
   if (res.ok) {
       const data = await res.json();
       setCurrentBuildingName(data.name || 'SAIVerse');
   }
   ```

部屋を切り替える処理 (`viewBuilding`、`handleSelectBuildingFromMap`、起動時、再接続時、建物が消されたときの移動、ゲームの復帰、サーバー側での移動の追従) は、どれも `fetchBuildingInfo` を呼び、さらに `setMoveTrigger` か部屋の ID の変更で `useBuildingDetails` にも取り直させる。同じ API への同じ要求が、切り替えのたびに 2 回送られている。

このほかに同じ API を呼んでいる場所が 5 か所ある。それぞれの、応答が届いたときの確かめ方は次のとおり。

- `page.tsx` の `handleNavigateBuildingFromLink` (移動のお知らせの部屋名のリンクを押したとき、その部屋が存在するかを先に確かめる処理)。部屋の存在を確かめるだけで、表示には使わない。
- `frontend/src/components/ChatOptions.tsx` (キャッシュの残り時間を見る画面で、部屋にいるペルソナを選ぶ一覧)。画面が閉じたり部屋が変わったりしたら、届いた応答を捨てる (`cancelled`)。
- `frontend/src/components/ItemModal.tsx` の 2 か所と、`frontend/src/components/PeopleModal.tsx`。確かめない。ただし、これらは開いている間に部屋が変わることが普通は無い画面である。

## 利用者やペルソナから見て、何が起きるか

部屋 A から部屋 B へ切り替えたとき、A を要求した応答が B を要求した応答より後に届くと、チャット画面の上の部屋の名前が A のままになる。右サイドバーとルームビューには B の内容が正しく出る。名前が直るのは、次に部屋を切り替えたときである (`fetchBuildingInfo` には、定期的に取り直す仕組みが無い)。

応答の順番が入れ替わるのは、二つの要求の間がとても短く、サーバーの応答の速さがばらついたときに限られる。例えば、サイドバーで部屋を続けて二回押したとき。実際に起きた記録は見つけていない。ペルソナへの影響は無い (表示だけの話で、サーバーの記録は変わらない)。

## 揃え方の選択肢

1. **`fetchBuildingInfo` をやめて、名前も `useBuildingDetails` の結果から出す。** 画面の上の名前を `buildingDetails?.name` から出す。要求が 1 回に減り、古い応答を捨てる確かめが名前にも効く。新しい部屋の応答が届くまでの短い間は名前が「まだ無い」状態になるので、その間に何を出すか (前の名前を出さず、例えば空にする) を決める必要がある。右サイドバーを開いているときは 10 秒ごとに取り直されるので、部屋の名前を変えたときにも画面の上の名前が追従するようになる。
2. **`fetchBuildingInfo` に、`useBuildingDetails` と同じ確かめを足す。** 応答が届いたときに、要求した部屋がいま見ている部屋 (`currentBuildingIdRef.current`) と同じかを確かめ、違えば捨てる。変更は小さいが、同じ API への要求が 2 回のまま残り、確かめの書き方も 2 か所に分かれたまま残る。
3. **今のまま残す。** 起きる条件は狭く、起きても次の切り替えで直る。

推奨は 1。同じ要求を 2 回送る必要が無く、確かめを書く場所が一つになる。`ItemModal.tsx` と `PeopleModal.tsx` の 3 か所は、開いている間に部屋が変わる経路が無いなら、今のままでよい。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- `fetchBuildingInfo` は、応答の部屋がいま見ている部屋と同じかを確かめない。
- `useBuildingDetails` は、確かめる。部屋の ID が変わるたびに取り直し、右サイドバーが閉じていても取り直す (取り直しの `useEffect` は `sidebarOpen` の値に関係なく動く)。
- 画面の上の名前 `currentBuildingName` を書き込むのは、`fetchBuildingInfo` と、建物が消されたときに `'SAIVerse'` に戻す 1 か所だけである。
- `handleNavigateBuildingFromLink` と `ItemModal.tsx` の 1 か所 (部屋のアイテムをまとめてしまう画面) は、`apiFetch` ではなく素の `fetch` で呼んでいる。この違いで何が変わるかは調べていない。

確かめていないこと:

- 実際の画面で、応答の順番が入れ替わって名前が残るのを再現したことは無い。
- `ItemModal.tsx` と `PeopleModal.tsx` を開いたまま部屋が変わる経路 (例えば、サーバー側の移動の追従) が本当に無いか。
