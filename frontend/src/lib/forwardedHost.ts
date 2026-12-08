/**
 * Route Handler がバックエンドへ送り直すリクエストに、ブラウザがこの画面の
 * サーバーへ送った Host を X-Forwarded-Host として付ける。
 *
 * バックエンド (api/owner_auth.py の AllowedHostMiddleware) は、LAN に公開して
 * いない起動で、Host と X-Forwarded-Host が決まった名前であることを確かめる。
 * Route Handler は fetch でリクエストを作り直すので、バックエンドから見える
 * Host は中継先の名前になる。元の Host をここで渡さないと、画面のポートを
 * 通ったリクエストにはその検査が効かない。
 *
 * 呼び出し元が自分で付けてきた X-Forwarded-Host は使わない (必ず上書きする)。
 * rewrites の中継 (next.config.ts) は、Next.js が同じヘッダーを自分で付ける。
 */
export function setForwardedHost(outgoing: Headers, incoming: Headers): void {
    outgoing.delete("x-forwarded-host");
    const host = incoming.get("host");
    if (host) {
        outgoing.set("x-forwarded-host", host);
    }
}
