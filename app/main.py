"""Night Watch: the HTTP service. GET /health and POST /decide."""
import json
import logging
import os

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .engine import Registry
from .validation import ApiError, validate

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None)
registry = Registry()
_keepalive = {"url": None, "ok": 0, "failed": 0, "last_ok": None}


def _json(status: int, body: dict) -> Response:
    return Response(content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


async def _keep_alive():
    """Render's free plan sleeps after 15 idle minutes, which would drop in-memory nights and
    make the next request wait for a cold start. Ping our own public URL so it never idles."""
    import asyncio
    import httpx
    import time
    url = os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    _keepalive["url"] = url
    if not url:
        return
    async with httpx.AsyncClient(timeout=10) as c:
        while True:
            await asyncio.sleep(int(os.environ.get("KEEPALIVE_SECONDS", "240")))
            try:
                r = await c.get(url.rstrip("/") + "/health")
                r.raise_for_status()
                _keepalive["ok"] += 1
                _keepalive["last_ok"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            except Exception as e:  # pragma: no cover
                _keepalive["failed"] += 1
                log.warning("keep-alive ping failed: %r", e)


@app.on_event("startup")
async def _startup():
    import asyncio
    app.state.keepalive = asyncio.ensure_future(_keep_alive())


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"service": "night-watch", "status": "ok", "nights": len(registry.sessions), "keepalive": _keepalive}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _json(400, {"error": "MALFORMED_JSON"})
    try:
        validate(ev)
        status, body = await registry.handle(ev)
    except ApiError as e:
        return _json(e.status, {"error": e.code})
    return _json(status, body)


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception):  # pragma: no cover
    log.exception("unhandled error")
    return JSONResponse({"error": "INTERNAL"}, status_code=500)
