/**
 * cloudflare_ogp_redirect_worker.js
 *
 * `?u=<URL>` を受け取り、そのまま 302 で転送するだけの最小リダイレクタ。
 * 以前のクローラ判定・OGP 代理取得・ホスト許可リスト等の「直接発火」まわりは
 * すべて撤去してある。
 *
 *   https://<worker>/?u=https://example.com/item/1
 *
 * デプロイ: Workers & Pages → Create Worker → このファイルを貼り付け → Deploy
 */

export function resolveDest(searchParams) {
  const raw = (searchParams.get("u") || "").trim();
  if (!raw) return { error: "u (転送先 URL) がありません" };
  let dest;
  try { dest = new URL(raw); } catch (_) { return { error: "u が URL として不正です" }; }
  if (dest.protocol !== "https:" && dest.protocol !== "http:") return { error: "u は http/https のみ許可" };
  return { dest };
}

export async function handle(request) {
  const url = new URL(request.url);
  if (url.pathname !== "/") return new Response("Not Found", { status: 404 });

  const { dest, error } = resolveDest(url.searchParams);
  if (error) {
    return new Response(error, {
      status: 400,
      headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
    });
  }

  return new Response(null, {
    status: 302,
    headers: {
      Location: dest.toString(),
      "Cache-Control": "no-store",
      "Referrer-Policy": "no-referrer",
    },
  });
}

export default {
  async fetch(request) {
    return handle(request);
  },
};
