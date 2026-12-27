"""x99-doc-router: Offline CPU document deconstruction & adaptive vision routing sidecar.

Listens strictly on 127.0.0.1:8095:
- OpenAI/Anthropic compatible proxy -> http://127.0.0.1:8080 (Strata v2.2.4)
- Standalone REST API: POST /v1/doc/parse, POST /v1/doc/route-preview, GET /health, GET /stats
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import time
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from config import DocRouterConfig
from engines import OfflineEnginePool, read_manifest_summary
from openai_proxy import count_multimodal_parts, rewrite_inference_payload
from router import DocRouter


_REQ_STRIP_HEADERS = frozenset({
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
    "accept-encoding",
})

_RESP_STRIP_HEADERS = frozenset({
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
    "content-encoding",
})


class _PayloadTooLargeError(Exception):
    pass


def _check_content_length(request: Request, max_bytes: int) -> None:
    cl = request.headers.get("content-length")
    if cl is None:
        return
    try:
        n = int(cl)
    except ValueError:
        return
    if n > max_bytes:
        raise _PayloadTooLargeError(f"Content-Length {n} exceeds limit {max_bytes}")


async def _read_body_limited(request: Request, max_bytes: int) -> bytes:
    _check_content_length(request, max_bytes)
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise _PayloadTooLargeError(f"Request body exceeds limit {max_bytes}")
        buf.extend(chunk)
    return bytes(buf)


async def _idle_unload_loop(
    stop_event: asyncio.Event,
    pool: OfflineEnginePool,
    router: DocRouter,
    interval_s: float = 60.0,
) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            # Unload idle ONNX engines to reclaim ~435 MiB RSS while preserving the byte-bounded
            # parsed document result cache (independent of loaded engine sessions).
            await asyncio.to_thread(pool.maybe_unload_idle)


async def _extract_doc_request(request: Request, cfg: DocRouterConfig) -> tuple[bytes, str, str, str, str, int]:
    ctype = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in ctype:
        # Enforce bounded read BEFORE multipart parsing to prevent unbounded buffering OOM
        mp_limit = cfg.max_body_bytes + 4 * 1024 * 1024
        raw_req = await _read_body_limited(request, mp_limit)
        request._body = raw_req
        form = await request.form()
        try:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                raise ValueError("Missing multipart file field 'file'")
            raw = await up.read()
            if len(raw) > cfg.max_body_bytes:
                raise _PayloadTooLargeError("file exceeds max_body_bytes")
            filename = getattr(up, "filename", None) or "upload.bin"
            mime = getattr(up, "content_type", None) or ""
            mode = str(form.get("mode") or request.headers.get("x-doc-pipeline") or "auto")
            prompt = str(form.get("prompt") or "")
            try:
                batch_hint = max(1, int(form.get("batch_hint") or 1))
            except (TypeError, ValueError) as e:
                raise ValueError(f"Invalid batch_hint: {e}") from e
            return raw, filename, mime, mode, prompt, batch_hint
        finally:
            await form.close()

    # JSON base64 payload: base64 expands bytes by 4/3; bound raw JSON body before parsing!
    json_limit = int(cfg.max_body_bytes * 1.4) + 1024 * 1024
    raw_req = await _read_body_limited(request, json_limit)
    try:
        payload = json.loads(raw_req.decode("utf-8"))
    except Exception as e:
        raise ValueError(f"Invalid JSON payload: {e}") from e
    if not isinstance(payload, dict):
        raise ValueError("JSON payload must be an object")

    b64 = payload.get("file_base64") or payload.get("data_base64") or ""
    if not isinstance(b64, str) or not b64.strip():
        raise ValueError("Missing 'file_base64' in JSON payload")
    if b64.startswith("data:") and "," in b64:
        b64 = b64.split(",", 1)[1]
    try:
        raw = base64.b64decode(b64.strip(), validate=False)
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid base64 in 'file_base64': {e}") from e
    if len(raw) > cfg.max_body_bytes:
        raise _PayloadTooLargeError("file exceeds max_body_bytes")

    filename = str(payload.get("filename") or "document.bin")
    mime = str(payload.get("mime") or "")
    mode = str(payload.get("mode") or request.headers.get("x-doc-pipeline") or "auto")
    prompt = str(payload.get("prompt") or "")
    try:
        batch_hint = max(1, int(payload.get("batch_hint") or 1))
    except (TypeError, ValueError) as e:
        raise ValueError(f"Invalid batch_hint: {e}") from e
    return raw, filename, mime, mode, prompt, batch_hint


def _effective_budgets(cfg: DocRouterConfig) -> dict[str, Any]:
    budgets = dict(cfg.thresholds.effective_pdf_budgets())
    budgets["text_max_chars"] = int(cfg.text_max_chars)
    return budgets


def create_app(
    cfg: DocRouterConfig | None = None,
    pool: OfflineEnginePool | None = None,
    router: DocRouter | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    idle_check_interval_s: float = 60.0,
) -> Starlette:
    cfg = cfg or DocRouterConfig.load()
    pool = pool or OfflineEnginePool(cfg)
    router = router or DocRouter(cfg, pool)
    start_ts = time.time()

    @asynccontextmanager
    async def lifespan(app: Starlette):
        transport = http_transport or httpx.AsyncHTTPTransport(retries=0)
        app.state.http = httpx.AsyncClient(
            base_url=cfg.upstream_url,
            timeout=httpx.Timeout(cfg.upstream_timeout_s, connect=10.0),
            transport=transport,
            trust_env=False,
        )
        app.state.doc_sem = asyncio.Semaphore(max(1, cfg.max_concurrent_requests))
        stop_ev = asyncio.Event()
        idle_task = asyncio.create_task(_idle_unload_loop(stop_ev, pool, router, idle_check_interval_s))
        try:
            yield
        finally:
            stop_ev.set()
            idle_task.cancel()
            try:
                await idle_task
            except asyncio.CancelledError:
                pass
            await app.state.http.aclose()

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({
            "status": "ok",
            "service": "x99-doc-router",
            "offline": True,
            "manifest_verified": pool.manifest_verified,
            "uptime_s": round(time.time() - start_ts, 1),
            "upstream": cfg.upstream_url,
            "exposed_models": cfg.exposed_models,
            "engine_backend": cfg.engine_backend,
            "pdf_backend": cfg.pdf_backend,
            "ocr_version": cfg.ocr_version,
            "num_threads": cfg.num_threads,
            "loaded_engines": pool.loaded_engines(),
            "rss_mib": pool.rss_mib(),
            "models_manifest": read_manifest_summary(cfg.model_root),
        })

    async def stats(request: Request) -> JSONResponse:
        return JSONResponse({
            "service": "x99-doc-router",
            "stats": router.get_stats(),
            "thresholds": cfg.thresholds.__dict__,
            "effective_budgets": _effective_budgets(cfg),
        })

    async def list_models(request: Request) -> JSONResponse:
        now = int(time.time())
        data = [
            {"id": m, "object": "model", "created": now, "owned_by": "x99-doc-router"}
            for m in cfg.exposed_models
        ]
        return JSONResponse({"object": "list", "data": data})

    async def doc_parse(request: Request) -> JSONResponse:
        try:
            raw, filename, mime, mode, prompt, batch_hint = await _extract_doc_request(request, cfg)
            async with request.app.state.doc_sem:
                res = await asyncio.to_thread(
                    router.route_document, raw, filename, mime, mode, prompt, batch_hint, False
                )
            return JSONResponse({
                "filename": res.filename,
                "file_kind": res.file_kind,
                "primary_route": res.primary_route,
                "cache_hit": res.cache_hit,
                "total_ms": res.total_ms,
                "markdown": res.markdown,
                "images_for_vlm": res.images_for_vlm,
                "ordered_blocks": res.ordered_blocks,
                "items": res.items,
                "page_stats": res.page_stats,
                "warnings": res.warnings,
                "budget_summary": res.budget_summary,
            })
        except _PayloadTooLargeError as e:
            return JSONResponse({"error": str(e)}, status_code=413)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception as e:
            return JSONResponse({"error": f"doc_parse failed: {e}"}, status_code=500)

    async def doc_route_preview(request: Request) -> JSONResponse:
        try:
            raw, filename, mime, mode, prompt, batch_hint = await _extract_doc_request(request, cfg)
            async with request.app.state.doc_sem:
                res = await asyncio.to_thread(
                    router.route_document, raw, filename, mime, mode, prompt, batch_hint, True
                )
            return JSONResponse({
                "filename": res.filename,
                "file_kind": res.file_kind,
                "primary_route": res.primary_route,
                "cache_hit": res.cache_hit,
                "total_ms": res.total_ms,
                "items": res.items,
                "page_stats": res.page_stats,
                "warnings": res.warnings,
                "budget_summary": res.budget_summary,
            })
        except _PayloadTooLargeError as e:
            return JSONResponse({"error": str(e)}, status_code=413)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception as e:
            return JSONResponse({"error": f"route_preview failed: {e}"}, status_code=500)

    async def proxy_inference(request: Request) -> Response:
        try:
            raw_body = await _read_body_limited(request, cfg.max_body_bytes)
        except _PayloadTooLargeError as e:
            return JSONResponse({"error": str(e)}, status_code=413)

        extra_headers: dict[str, str] = {}
        fwd_bytes = raw_body
        is_stream = False
        is_json_body = False

        if request.method == "POST" and raw_body:
            try:
                body_obj = json.loads(raw_body.decode("utf-8"))
            except Exception:
                body_obj = None
            if isinstance(body_obj, dict):
                is_json_body = True
                is_stream = bool(body_obj.get("stream"))
                header_mode = request.headers.get("x-doc-pipeline")
                has_mm = count_multimodal_parts(body_obj) > 0
                try:
                    if has_mm:
                        async with request.app.state.doc_sem:
                            rewritten, extra_headers = await asyncio.to_thread(
                                rewrite_inference_payload, body_obj, request.url.path, header_mode, router, cfg
                            )
                    else:
                        rewritten, extra_headers = rewrite_inference_payload(
                            body_obj, request.url.path, header_mode, router, cfg
                        )
                    fwd_bytes = json.dumps(rewritten, ensure_ascii=False).encode("utf-8")
                except Exception:
                    fwd_bytes = raw_body
                    extra_headers = {
                        "X-Doc-Router-Decision": "rewrite_error_passthrough",
                        "X-Doc-Router-Items": "0",
                        "X-Doc-Router-Warnings": "0",
                    }

        fwd_headers = {
            k: v for k, v in request.headers.items() if k.lower() not in _REQ_STRIP_HEADERS
        }
        fwd_headers["accept-encoding"] = "identity"
        if is_json_body:
            fwd_headers["content-type"] = "application/json"

        client: httpx.AsyncClient = request.app.state.http
        target_path = request.url.path + (f"?{request.url.query}" if request.url.query else "")

        if is_stream:
            req = client.build_request(request.method, target_path, headers=fwd_headers, content=fwd_bytes)
            try:
                up_resp = await client.send(req, stream=True)
            except httpx.TimeoutException:
                return JSONResponse({"error": "upstream inference timed out"}, status_code=504)
            except httpx.HTTPError as e:
                return JSONResponse({"error": f"upstream inference unavailable: {e}"}, status_code=502)

            try:
                resp_headers = {
                    k: v for k, v in up_resp.headers.items() if k.lower() not in _RESP_STRIP_HEADERS
                }
                resp_headers.update(extra_headers)

                async def _stream_gen():
                    try:
                        async for chunk in up_resp.aiter_bytes():
                            yield chunk
                    finally:
                        await up_resp.aclose()

                return StreamingResponse(
                    _stream_gen(),
                    status_code=up_resp.status_code,
                    headers=resp_headers,
                    media_type=up_resp.headers.get("content-type", "text/event-stream"),
                )
            except Exception:
                await up_resp.aclose()
                raise

        try:
            up_resp = await client.request(request.method, target_path, headers=fwd_headers, content=fwd_bytes)
        except httpx.TimeoutException:
            return JSONResponse({"error": "upstream inference timed out"}, status_code=504)
        except httpx.HTTPError as e:
            return JSONResponse({"error": f"upstream inference unavailable: {e}"}, status_code=502)

        resp_headers = {
            k: v for k, v in up_resp.headers.items() if k.lower() not in _RESP_STRIP_HEADERS
        }
        resp_headers.update(extra_headers)
        return Response(
            content=up_resp.content,
            status_code=up_resp.status_code,
            headers=resp_headers,
            media_type=up_resp.headers.get("content-type", "application/json"),
        )

    return Starlette(
        debug=False,
        lifespan=lifespan,
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/stats", stats, methods=["GET"]),
            Route("/v1/models", list_models, methods=["GET"]),
            Route("/v1/doc/parse", doc_parse, methods=["POST"]),
            Route("/v1/doc/route-preview", doc_route_preview, methods=["POST"]),
            Route("/v1/chat/completions", proxy_inference, methods=["POST"]),
            Route("/v1/messages", proxy_inference, methods=["POST"]),
            Route("/v1/responses", proxy_inference, methods=["POST"]),
            Route("/v1/completions", proxy_inference, methods=["POST"]),
        ],
    )


if __name__ == "__main__":
    import uvicorn

    cfg = DocRouterConfig.load()
    application = create_app(cfg=cfg)
    uvicorn.run(
        application,
        host=cfg.bind_host,
        port=cfg.bind_port,
        log_level="info",
        access_log=True,
    )
