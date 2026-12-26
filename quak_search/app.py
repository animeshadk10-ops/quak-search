"""FastAPI application implementing the agent-search/1 HTTP contract."""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from quak_search.cache import PageCache
from quak_search.fetcher import FetchError, Fetcher
from quak_search.models import (
    CONTRACT_VERSION,
    ErrorCode,
    ErrorEnvelope,
    FindRequest,
    FindResponse,
    InspectRequest,
    InspectResponse,
    OpenRequest,
    OpenResponse,
    SliceSummary,
    WarningItem,
)
from quak_search.parser import PageDocument, parse_document
from quak_search.search import SearchEngine

FIND_MAX_BYTES = 60_000
INSPECT_MAX_BYTES = 60_000
OPEN_MAX_BYTES = 240_000


def _error_response(status_code: int, code: ErrorCode, message: str) -> JSONResponse:
    envelope = ErrorEnvelope.make(code, message)
    return JSONResponse(status_code=status_code, content=envelope.model_dump())


def _bounded_json_response(payload: dict[str, Any], max_bytes: int) -> Response:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) <= max_bytes:
        return Response(content=raw, media_type="application/json", status_code=200)
    # Trim list fields if needed so we never exceed contract byte caps
    trimmed = dict(payload)
    for key in ("results", "outline"):
        if isinstance(trimmed.get(key), list):
            items = list(trimmed[key])
            while items and len(json.dumps({**trimmed, key: items}, ensure_ascii=False).encode("utf-8")) > max_bytes:
                items.pop()
            trimmed[key] = items
    if isinstance(trimmed.get("content"), str):
        warnings = list(trimmed.get("warnings") or [])
        warnings.append({"code": "partial", "detail": "Content truncated to fit 256 KiB reply cap."})
        trimmed["warnings"] = warnings
        budget = max(1024, max_bytes - len(json.dumps({**trimmed, "content": ""}, ensure_ascii=False).encode("utf-8")) - 64)
        encoded = trimmed["content"].encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        trimmed["content"] = encoded
    return Response(
        content=json.dumps(trimmed, ensure_ascii=False).encode("utf-8"),
        media_type="application/json",
        status_code=200,
    )


async def _parse_and_validate(request: Request, model_cls: type[Any]) -> tuple[Any | None, JSONResponse | None]:
    try:
        raw = await request.json()
    except Exception:
        return None, _error_response(400, "unsupported", "Request body must be valid JSON.")
    if not isinstance(raw, dict):
        return None, _error_response(400, "unsupported", "Request body must be a JSON object.")
    if raw.get("contract") != CONTRACT_VERSION:
        return None, _error_response(400, "unsupported", f"Unsupported contract: expected {CONTRACT_VERSION}.")
    try:
        return model_cls.model_validate(raw), None
    except ValidationError as exc:
        return None, _error_response(400, "unsupported", f"Invalid request fields: {exc.errors()[0]['msg']}")


def create_app(
    fetcher: Fetcher | None = None,
    engine: SearchEngine | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application for agent-search/1."""
    active_fetcher = fetcher or Fetcher(cache=PageCache())
    active_engine = engine or SearchEngine(fetcher=active_fetcher)

    app = FastAPI(title="Quak Search", version="0.1.0", docs_url=None, redoc_url=None)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/find")
    async def find_endpoint(request: Request) -> Response:
        req, err = await _parse_and_validate(request, FindRequest)
        if err is not None:
            return err
        try:
            results = await active_engine.find(req)
        except FetchError as exc:
            return _error_response(exc.status_code, exc.code, exc.message)  # type: ignore[arg-type]
        except Exception as exc:
            return _error_response(500, "internal", f"Search failed: {exc}")
        payload = FindResponse(results=results).model_dump()
        return _bounded_json_response(payload, FIND_MAX_BYTES)

    async def _load_document(url: str, query: str, account: Any) -> PageDocument:
        page = await active_fetcher.fetch(url, account=account)
        return parse_document(
            url=page.url,
            content_bytes=page.body_bytes,
            content_type=page.content_type,
            query=query,
            status_code=page.status_code,
        )

    @app.post("/inspect")
    async def inspect_endpoint(request: Request) -> Response:
        req, err = await _parse_and_validate(request, InspectRequest)
        if err is not None:
            return err
        try:
            doc = await _load_document(req.url, req.query, req.account)
        except FetchError as exc:
            return _error_response(exc.status_code, exc.code, exc.message)  # type: ignore[arg-type]
        except Exception as exc:
            return _error_response(500, "internal", f"Inspect failed: {exc}")

        outline = [
            SliceSummary(slice_id=s.slice_id, kind=s.kind, title=s.title, tokens=s.tokens)
            for s in doc.slices
        ]
        payload = InspectResponse(outline=outline, warnings=list(doc.warnings)).model_dump()
        return _bounded_json_response(payload, INSPECT_MAX_BYTES)

    @app.post("/open")
    async def open_endpoint(request: Request) -> Response:
        req, err = await _parse_and_validate(request, OpenRequest)
        if err is not None:
            return err
        try:
            doc = await _load_document(req.url, "", req.account)
        except FetchError as exc:
            return _error_response(exc.status_code, exc.code, exc.message)  # type: ignore[arg-type]
        except Exception as exc:
            return _error_response(500, "internal", f"Open failed: {exc}")

        target = next((s for s in doc.slices if s.slice_id == req.slice_id), None)
        if target is None:
            return _error_response(404, "not_found", "No such slice.")

        payload = OpenResponse(
            slice_id=target.slice_id,
            kind=target.kind,
            content=target.content,
            date=doc.date,
            warnings=list(doc.warnings),
        ).model_dump()
        return _bounded_json_response(payload, OPEN_MAX_BYTES)

    return app
