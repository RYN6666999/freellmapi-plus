interface RouteConfig {
  name: string;
  base_url: string;
  api_key: string;
  default_model: string;
  supports_tools?: boolean;
  ttfb_timeout?: number;
  headers?: Record<string, string>;
}

interface Env {
  ROUTES_JSON: string;
  PROXY_ACCESS_KEY: string;
  DEFAULT_TTFB_MS?: string;
}

const RETRYABLE_STATUSES = new Set([400, 401, 402, 403, 404, 408, 410, 422, 429, 500, 502, 503, 504]);
const cooldownMap = new Map<string, number>();

const CORS_HEADERS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Authorization, Content-Type, x-api-key",
};

function jsonResp(data: unknown, status = 200, extra: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...CORS_HEADERS, ...extra },
  });
}

function cooldownForStatus(status: number, retryAfter: string | null): number {
  if (status === 429) {
    const sec = retryAfter && /^\d+$/.test(retryAfter) ? Number(retryAfter) : 60;
    return Math.min(Math.max(sec, 5), 300) * 1000;
  }
  if (status === 401 || status === 402 || status === 403) return 3600_000;
  if (status === 404 || status === 410) return 600_000;
  if (status === 400 || status === 422) return 30_000;
  return 20_000;
}

function parseRoutes(env: Env): RouteConfig[] {
  const parsed = JSON.parse(env.ROUTES_JSON || "[]");
  return Array.isArray(parsed) ? parsed : parsed.routes || [];
}

function pickCandidates(routes: RouteConfig[], needsTools: boolean): RouteConfig[] {
  const now = Date.now();
  const pool = routes.filter((r) => !needsTools || r.supports_tools !== false);
  const activePool = pool.length > 0 ? pool : routes;
  const ready = activePool.filter((r) => (cooldownMap.get(r.name) ?? 0) <= now);
  const cooling = activePool
    .filter((r) => (cooldownMap.get(r.name) ?? 0) > now)
    .sort((a, b) => (cooldownMap.get(a.name) ?? 0) - (cooldownMap.get(b.name) ?? 0));
  return [...ready, ...cooling];
}

function checkAuth(req: Request, env: Env): boolean {
  if (!env.PROXY_ACCESS_KEY) return true;
  const auth = req.headers.get("Authorization") || "";
  const xKey = req.headers.get("x-api-key") || "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7).trim() : xKey.trim();
  return token === env.PROXY_ACCESS_KEY;
}

function resolveModel(route: RouteConfig, requested: string | undefined, attempt: number): string {
  if (!requested || requested === "auto" || requested === "default") return route.default_model;
  return attempt > 0 ? route.default_model : requested;
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    if (req.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    const url = new URL(req.url);

    if (url.pathname === "/api/version" && req.method === "GET") {
      return jsonResp({ version: "0.1.0" });
    }

    if (!checkAuth(req, env)) {
      return jsonResp({ error: { message: "Unauthorized" } }, 401);
    }

    const routes = parseRoutes(env);

    if (url.pathname === "/health" && req.method === "GET") {
      const now = Date.now();
      return jsonResp({
        status: "ok",
        routes: routes.map((r) => {
          const until = cooldownMap.get(r.name) ?? 0;
          return {
            name: r.name,
            default_model: r.default_model,
            supports_tools: r.supports_tools !== false,
            cooling: until > now,
            cooldown_remaining_s: Math.max(0, Math.round((until - now) / 1000)),
          };
        }),
      });
    }

    if (url.pathname === "/v1/models" && req.method === "GET") {
      const seen = new Set<string>(["auto"]);
      const data: Array<{ id: string; object: string; owned_by: string }> = [
        { id: "auto", object: "model", owned_by: "llm-failover-proxy" },
      ];
      for (const r of routes) {
        if (!seen.has(r.default_model)) {
          seen.add(r.default_model);
          data.push({ id: r.default_model, object: "model", owned_by: r.name });
        }
      }
      return jsonResp({ object: "list", data });
    }

    if (url.pathname === "/v1/chat/completions" && req.method === "POST") {
      const body = (await req.json()) as Record<string, unknown>;
      const requestedModel = typeof body.model === "string" ? body.model : undefined;
      const isStream = Boolean(body.stream);
      const needsTools = Array.isArray(body.tools) && body.tools.length > 0;
      const defaultTtfbMs = Number(env.DEFAULT_TTFB_MS || "10000");

      const candidates = pickCandidates(routes, needsTools);
      const errors: Array<{ route: string; error: string }> = [];

      for (let attempt = 0; attempt < candidates.length; attempt++) {
        const route = candidates[attempt];
        const payload = { ...body, model: resolveModel(route, requestedModel, attempt) };
        const headers: Record<string, string> = {
          "Content-Type": "application/json",
          "User-Agent": "curl/8.7.1",
          ...(route.headers || {}),
        };
        if (route.api_key) {
          headers["Authorization"] = `Bearer ${route.api_key}`;
        }

        const ttfbMs = route.ttfb_timeout ? route.ttfb_timeout * 1000 : defaultTtfbMs;
        const targetUrl = `${route.base_url.replace(/\/$/, "")}/chat/completions`;

        try {
          const upstream = await fetch(targetUrl, {
            method: "POST",
            headers,
            body: JSON.stringify(payload),
            signal: AbortSignal.timeout(isStream ? ttfbMs : 45_000),
          });

          if (upstream.status === 200) {
            cooldownMap.delete(route.name);
            const respHeaders = new Headers(CORS_HEADERS);
            respHeaders.set("Content-Type", upstream.headers.get("content-type") || (isStream ? "text/event-stream" : "application/json"));
            respHeaders.set("X-Failover-Route", route.name);
            respHeaders.set("X-Failover-Attempts", String(attempt + 1));
            return new Response(upstream.body, { status: 200, headers: respHeaders });
          }

          const errText = (await upstream.text()).slice(0, 160);
          if (RETRYABLE_STATUSES.has(upstream.status)) {
            cooldownMap.set(route.name, Date.now() + cooldownForStatus(upstream.status, upstream.headers.get("Retry-After")));
            errors.push({ route: route.name, error: `HTTP ${upstream.status}: ${errText}` });
            continue;
          }

          return new Response(errText, {
            status: upstream.status,
            headers: { "Content-Type": "application/json", ...CORS_HEADERS },
          });
        } catch (err) {
          cooldownMap.set(route.name, Date.now() + 20_000);
          errors.push({ route: route.name, error: String(err).slice(0, 160) });
        }
      }

      return jsonResp({ error: { message: "All upstream routes failed", details: errors } }, 503);
    }

    return jsonResp({ error: { message: "Not Found" } }, 404);
  },
};
