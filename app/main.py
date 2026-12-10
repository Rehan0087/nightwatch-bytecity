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


def _json(status: int, body: dict) -> Response:
    return Response(content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"service": "night-watch", "status": "ok"}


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
