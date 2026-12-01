import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

CONFIG_PATH = Path(os.environ.get("FAILOVER_CONFIG", Path(__file__).parent / "config.json"))
RETRYABLE_STATUSES = {400, 401, 402, 403, 404, 408, 410, 413, 422, 429}


def is_retryable_status(status: int) -> bool:
    return status in RETRYABLE_STATUSES or 500 <= status < 600


@dataclass
class RouteState:
    name: str
    base_url: str
    api_key: str
    default_model: str
    timeout: float = 45.0
    ttfb_timeout: float = 10.0
    supports_tools: bool = True
    supports_vision: bool = False
    max_tokens_cap: int | None = None
    cooldown_until: float = 0.0
    ok_count: int = 0
    fail_count: int = 0
    last_error: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)

    def is_cooling(self, now: float) -> bool:
        return now < self.cooldown_until

    def mark_ok(self) -> None:
        self.ok_count += 1
        self.cooldown_until = 0.0
        self.last_error = ""

    def mark_fail(self, cooldown_sec: float, reason: str) -> None:
        self.fail_count += 1
        self.cooldown_until = time.time() + cooldown_sec
        self.last_error = reason[:200]


def load_config(path: Path) -> tuple[list[RouteState], dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    routes = [
        RouteState(
            name=r["name"],
            base_url=r["base_url"].rstrip("/"),
            api_key=r["api_key"],
            default_model=r["default_model"],
            timeout=float(r.get("timeout", raw.get("default_timeout", 45.0))),
            ttfb_timeout=float(r.get("ttfb_timeout", raw.get("default_ttfb_timeout", 10.0))),
            supports_tools=bool(r.get("supports_tools", True)),
            supports_vision=bool(r.get("supports_vision", False)),
            max_tokens_cap=int(r["max_tokens_cap"]) if r.get("max_tokens_cap") else None,
            extra_headers=r.get("headers", {}),
        )
        for r in raw.get("routes", [])
        if r.get("enabled", True)
    ]
    return routes, raw


def cooldown_for_status(status: int, retry_after: str | None = None) -> float:
    if status in (413, 429):
        if retry_after and retry_after.isdigit():
            return min(max(float(retry_after), 5.0), 300.0)
        return 120.0
    if status in (401, 402, 403):
        return 3600.0
    if status in (404, 410):
        return 600.0
    if status in (400, 422):
        return 300.0
    return 30.0


def _has_images(messages: list[dict[str, Any]]) -> bool:
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("image_url", "image", "input_image"):
                    return True
    return False


def _flatten_content_to_text(content: list[Any]) -> str:
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            ptype = item.get("type")
            if ptype in ("text", "input_text") and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif ptype in ("image_url", "image", "input_image"):
                parts.append("[image]")
    return "\n".join(p for p in parts if p)


def _sanitize_payload_for_route(payload: dict[str, Any], route: RouteState) -> dict[str, Any]:
    out = dict(payload)
    if route.max_tokens_cap is not None:
        for key in ("max_tokens", "max_completion_tokens"):
            val = out.get(key)
            if isinstance(val, int) and val > route.max_tokens_cap:
                out[key] = route.max_tokens_cap
    if isinstance(out.get("messages"), list):
        sanitized_msgs: list[dict[str, Any]] = []
        for msg in out["messages"]:
            if not isinstance(msg, dict):
                sanitized_msgs.append(msg)
                continue
            new_msg = dict(msg)
            new_msg.pop("reasoning_content", None)
            new_msg.pop("extra_content", None)
            if not route.supports_vision and isinstance(new_msg.get("content"), list):
                new_msg["content"] = _flatten_content_to_text(new_msg["content"])
            sanitized_msgs.append(new_msg)
        out["messages"] = sanitized_msgs
    return out


def pick_candidates(
    routes: list[RouteState], needs_tools: bool = False, needs_vision: bool = False
) -> list[RouteState]:
    now = time.time()
    pool = [
        r
        for r in routes
        if (not needs_tools or r.supports_tools) and (not needs_vision or r.supports_vision)
    ]
    if not pool and needs_vision:
        pool = [r for r in routes if not needs_tools or r.supports_tools]
    if not pool:
        pool = routes
    ready = [r for r in pool if not r.is_cooling(now)]
    cooling = sorted((r for r in pool if r.is_cooling(now)), key=lambda r: r.cooldown_until)
    return ready + cooling


def resolve_model(route: RouteState, requested: str | None, attempt: int, cfg: dict[str, Any]) -> str:
    aliases: dict[str, str] = cfg.get("model_aliases", {})
    if not requested or requested in ("auto", "default", "vision"):
        return route.default_model
    if attempt > 0 and cfg.get("fallback_use_default_model", True):
        return route.default_model
    return aliases.get(requested, requested)


def build_headers(route: RouteState) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "curl/8.7.1",
    }
    if route.api_key:
        headers["Authorization"] = f"Bearer {route.api_key}"
    headers.update(route.extra_headers)
    return headers


ROUTES: list[RouteState] = []
CONFIG: dict[str, Any] = {}
HTTP_CLIENT: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global ROUTES, CONFIG, HTTP_CLIENT
    ROUTES, CONFIG = load_config(CONFIG_PATH)
    HTTP_CLIENT = httpx.AsyncClient(follow_redirects=True)
    try:
        yield
    finally:
        await HTTP_CLIENT.aclose()


app = FastAPI(title="llm-failover-proxy", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    now = time.time()
    return {
        "status": "ok",
        "routes": [
            {
                "name": r.name,
                "default_model": r.default_model,
                "supports_tools": r.supports_tools,
                "supports_vision": r.supports_vision,
                "cooling": r.is_cooling(now),
                "cooldown_remaining_s": max(0, round(r.cooldown_until - now, 1)),
                "ok_count": r.ok_count,
                "fail_count": r.fail_count,
                "last_error": r.last_error,
            }
            for r in ROUTES
        ],
    }


@app.get("/api/version")
async def api_version() -> dict[str, str]:
    return {"version": "0.1.0"}


@app.post("/admin/reload")
async def reload_routes() -> dict[str, Any]:
    global ROUTES, CONFIG
    ROUTES, CONFIG = load_config(CONFIG_PATH)
    return {"reloaded": len(ROUTES)}


@app.get("/v1/models")
async def list_models() -> dict[str, Any]:
    models = [
        {"id": "auto", "object": "model", "owned_by": "llm-failover-proxy"},
        {"id": "vision", "object": "model", "owned_by": "llm-failover-proxy"},
    ]
    seen = {"auto", "vision"}
    for r in ROUTES:
        if r.default_model not in seen:
            seen.add(r.default_model)
            models.append({"id": r.default_model, "object": "model", "owned_by": r.name})
    return {"object": "list", "data": models}


async def _try_non_stream(
    client: httpx.AsyncClient, route: RouteState, payload: dict[str, Any], attempt: int
) -> tuple[Response | None, str | None]:
    url = f"{route.base_url}/chat/completions"
    try:
        resp = await client.post(url, json=payload, headers=build_headers(route), timeout=route.timeout)
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
        route.mark_fail(20.0, reason)
        return None, reason

    if resp.status_code == 200:
        route.mark_ok()
        return (
            Response(
                content=resp.content,
                status_code=200,
                media_type=resp.headers.get("content-type", "application/json"),
                headers={
                    "X-Failover-Route": route.name,
                    "X-Failover-Attempts": str(attempt + 1),
                },
            ),
            None,
        )

    reason = f"HTTP {resp.status_code}: {resp.text[:160]}"
    if is_retryable_status(resp.status_code):
        cd = cooldown_for_status(resp.status_code, resp.headers.get("Retry-After"))
        route.mark_fail(cd, reason)
        return None, reason

    return (
        Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
            headers={"X-Failover-Route": route.name, "X-Failover-Attempts": str(attempt + 1)},
        ),
        None,
    )


async def _try_stream(
    client: httpx.AsyncClient, route: RouteState, payload: dict[str, Any], attempt: int
) -> tuple[StreamingResponse | None, str | None]:
    url = f"{route.base_url}/chat/completions"
    stream_ctx = client.stream("POST", url, json=payload, headers=build_headers(route), timeout=route.timeout)
    try:
        resp = await asyncio.wait_for(stream_ctx.__aenter__(), timeout=route.ttfb_timeout)
    except (asyncio.TimeoutError, httpx.TimeoutException, httpx.RequestError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
        route.mark_fail(20.0, reason)
        return None, reason

    if resp.status_code != 200:
        body = (await resp.aread()).decode("utf-8", errors="replace")
        await stream_ctx.__aexit__(None, None, None)
        reason = f"HTTP {resp.status_code}: {body[:160]}"
        if is_retryable_status(resp.status_code):
            cd = cooldown_for_status(resp.status_code, resp.headers.get("Retry-After"))
            route.mark_fail(cd, reason)
            return None, reason
        return (
            StreamingResponse(
                iter([body.encode("utf-8")]),
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "application/json"),
                headers={"X-Failover-Route": route.name, "X-Failover-Attempts": str(attempt + 1)},
            ),
            None,
        )

    byte_iter = resp.aiter_bytes()
    try:
        first_chunk = await asyncio.wait_for(byte_iter.__anext__(), timeout=route.ttfb_timeout)
    except StopAsyncIteration:
        first_chunk = b""
    except (asyncio.TimeoutError, httpx.TimeoutException, httpx.RequestError) as exc:
        await stream_ctx.__aexit__(None, None, None)
        reason = f"TTFB/StreamError {type(exc).__name__}: {exc}"
        route.mark_fail(20.0, reason)
        return None, reason

    route.mark_ok()

    async def event_stream():
        try:
            if first_chunk:
                yield first_chunk
            async for chunk in byte_iter:
                yield chunk
        finally:
            await stream_ctx.__aexit__(None, None, None)

    return (
        StreamingResponse(
            event_stream(),
            status_code=200,
            media_type="text/event-stream",
            headers={
                "X-Failover-Route": route.name,
                "X-Failover-Attempts": str(attempt + 1),
                "Cache-Control": "no-cache",
            },
        ),
        None,
    )


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    assert HTTP_CLIENT is not None
    body = await request.json()
    requested_model = body.get("model")
    is_stream = bool(body.get("stream", False))
    needs_tools = bool(body.get("tools"))
    messages = body.get("messages")
    needs_vision = (requested_model == "vision") or (
        _has_images(messages) if isinstance(messages, list) else False
    )

    candidates = pick_candidates(ROUTES, needs_tools=needs_tools, needs_vision=needs_vision)
    errors: list[dict[str, str]] = []

    for attempt, route in enumerate(candidates):
        payload = _sanitize_payload_for_route(body, route)
        payload["model"] = resolve_model(route, requested_model, attempt, CONFIG)
        if is_stream:
            res, err = await _try_stream(HTTP_CLIENT, route, payload, attempt)
        else:
            res, err = await _try_non_stream(HTTP_CLIENT, route, payload, attempt)

        if res is not None:
            return res
        errors.append({"route": route.name, "error": err or "unknown"})

    return JSONResponse(
        status_code=503,
        content={"error": {"message": "All upstream routes failed", "details": errors}},
    )
