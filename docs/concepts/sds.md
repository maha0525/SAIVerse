# SDS（SAIVerse Directory Service）

> 開発者向け概念リファレンス。**全体の位置づけ**は [landscape §8](../overview/landscape.md) を参照。**現状は冬眠中**。

> 🧊 **multi-city 機能は凍結（2026-07-16 まはーの設計決定）**: SDS が前提とする inter-city travel は、dispatch 確定処理が未実装のまま二 City 同時 presence を作る欠陥が一次監査で判明し（[persona_city_building 監査](../handoff/2026-07-15_persona_city_building_separation_audit.md)）、修正ではなく凍結が確定した。**入口は封鎖済み**: `/inter-city/*`・`/persona-proxy/{id}/think` API は 503 + 凍結メッセージを返し、VisitingAI / ThinkingRequest の DB polling は起動せず、`dispatch_persona` / `return_visiting_persona` は封鎖メッセージを返す。SDS は元より冬眠中。復活時は同監査の修正方針（dispatch state machine・再実行しても安全 (冪等) な handshake・署名 binding）を基準仕様 (正) として再設計する。

## 一言で

複数の [City](building-city.md) プロセスを発見・追跡するインメモリ・レジストリ。

## 役割

inter-city travel（都市間のペルソナ移動）の前提機構として作られた。各 City が自分の存在を登録し、他 City が一覧を取得することで、複数の SAIVerse インスタンスが互いを見つけられるようにする。

## 仕組み

- `sds_server.py`（port 8080）
- 各 City が起動時に `/register`、`/heartbeat` で生存通知
- 他 City は `/cities` で一覧を取得

### inter-city travel との関係

都市間移動は**直接 API コールではなく DB 仲介**で行われる:

1. 出発都市が `VisitingAI` レコードを status='requested' で書く
2. 到着都市が DB をポーリングして要求を見つけ、RemotePersonaProxy を作成し status='accepted'/'rejected' に更新
3. 出発都市がポーリングして受理を確認、ペルソナの `IS_DISPATCHED=True` をセット
4. Proxy が思考要求を home 都市の API（`/persona-proxy/{id}/think`）へ転送

## 現状（冬眠中）

**デフォルト無効**：City の online mode（`START_IN_ONLINE_MODE`、`database/models.py` 既定 `False`）が off のため SDS 登録が走らない（`SAIVerseManager` は `if self.start_in_online_mode:` でのみ登録）。`--sds-url` はデフォルト値 `http://127.0.0.1:8080` を持つので明示は不要。使うには City を online mode にした上で SDS を別プロセスで起動する。単一 City 運用に止まっているため**実質冬眠中**で、将来 multi-city を復活させる際に再起動する想定。

## 実装

- サーバー: `sds_server.py`（port 8080）
- 移動仲介: `VisitingAI` / `ThinkingRequest` テーブル、`saiverse/remote_persona_proxy.py`
- 起動: `python sds_server.py` + `python main.py city_a --sds-url http://127.0.0.1:8080`

## 関連概念

- [Building / City](building-city.md) — SDS が発見・追跡する対象
- [Persona](persona.md) — inter-city travel で移動する主体

## 参照

- 地図: [`landscape.md`](../overview/landscape.md) §8
