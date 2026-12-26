"""OpenAI / Anthropic multimodal payload rewriter for x99-doc-router.

Supports:
- OpenAI /v1/chat/completions: `image_url` (data URI) and `file` (`file_data` base64 PDF/DOCX/XLSX/PPTX/etc.)
- Anthropic /v1/messages: `image` and `document` (`source.type == "base64"`)
- OpenAI /v1/responses: `input_image` and `input_file`
Text-only requests bypass all routing with <2 ms overhead.
"""
from __future__ import annotations

import base64
import re
import time
from typing import Any

from config import DocRouterConfig
from router import DocRouter


_DATA_URI_RE = re.compile(r"^data:([^;,]+)?(?:;[^,]*)?;base64,(.+)$", re.DOTALL | re.IGNORECASE)
_HEADER_SAFE_RE = re.compile(r"[^A-Za-z0-9_,+().-]")


def _sanitize_header_value(val: str, max_len: int = 128) -> str:
    cleaned = _HEADER_SAFE_RE.sub("_", val or "")
    return (cleaned[:max_len] or "passthrough")


def _safe_b64decode(data: Any) -> bytes | None:
    if not isinstance(data, str):
        return None
    s = data.strip()
    if not s:
        return None
    try:
        return base64.b64decode(s, validate=False)
    except (ValueError, TypeError):
        return None


def _decode_data_uri(uri: Any) -> tuple[bytes, str] | None:
    if not isinstance(uri, str):
        return None
    m = _DATA_URI_RE.match(uri.strip())
    if not m:
        return None
    mime = (m.group(1) or "application/octet-stream").strip().lower()
    raw = _safe_b64decode(m.group(2))
    if raw is None:
        return None
    return raw, mime


def _ext_for_mime(mime: str, ptype: str) -> str:
    m = (mime or "").lower().split(";")[0].strip()
    if m == "application/pdf":
        return ".pdf"
    if "wordprocessingml" in m:
        return ".docx"
    if "spreadsheetml" in m:
        return ".xlsx"
    if "presentationml" in m:
        return ".pptx"
    if m == "text/csv":
        return ".csv"
    if m == "text/tab-separated-values":
        return ".tsv"
    if m == "text/html":
        return ".html"
    if m == "text/markdown":
        return ".md"
    if m == "application/json":
        return ".json"
    if m.startswith("text/"):
        return ".txt"
    if m == "image/jpeg":
        return ".jpg"
    if m == "image/webp":
        return ".webp"
    if m.startswith("image/"):
        return ".png"
    return ".png" if ptype == "image" else ".bin"


def _extract_user_prompt_text(body: dict[str, Any]) -> str:
    texts: list[str] = []
    msgs = body.get("messages")
    if isinstance(msgs, list):
        for msg in msgs:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            c = msg.get("content")
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") in ("text", "input_text") and isinstance(p.get("text"), str):
                        texts.append(p["text"])

    inp = body.get("input")
    if isinstance(inp, str):
        texts.append(inp)
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                texts.append(item)
                continue
            if not isinstance(item, dict):
                continue
            if item.get("type") in ("text", "input_text") and isinstance(item.get("text"), str):
                texts.append(item["text"])
                continue
            role = item.get("role")
            if role is not None and role != "user":
                continue
            c = item.get("content")
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") in ("text", "input_text") and isinstance(p.get("text"), str):
                        texts.append(p["text"])
    return "\n".join(texts[-2:])


def count_multimodal_parts(body: dict[str, Any]) -> int:
    cnt = 0
    msgs = body.get("messages")
    if isinstance(msgs, list):
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            c = msg.get("content")
            if isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") in ("image_url", "file", "image", "document", "input_image", "input_file"):
                        cnt += 1
    inp = body.get("input")
    if isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                continue
            if item.get("type") in ("input_image", "input_file", "image_url", "file"):
                cnt += 1
                continue
            c = item.get("content")
            if isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") in ("input_image", "input_file", "image_url", "file"):
                        cnt += 1
    return cnt


def _make_image_part_like(orig_part: dict[str, Any], data_url: str, style: str) -> dict[str, Any]:
    if style == "anthropic":
        dec = _decode_data_uri(data_url)
        if dec is None:
            return orig_part
        raw, mime = dec
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": mime,
                "data": base64.b64encode(raw).decode("ascii"),
            },
        }
    if style == "responses":
        return {"type": "input_image", "image_url": data_url}
    detail = "auto"
    if isinstance(orig_part.get("image_url"), dict) and orig_part["image_url"].get("detail"):
        detail = orig_part["image_url"]["detail"]
    return {"type": "image_url", "image_url": {"url": data_url, "detail": detail}}


def _make_text_part(text: str, style: str) -> dict[str, Any]:
    if style == "responses":
        return {"type": "input_text", "text": text}
    return {"type": "text", "text": text}


def _rewrite_content_list(
    parts: list[Any],
    style: str,
    router: DocRouter,
    mode: str,
    prompt_text: str,
    batch_hint: int,
    decisions: list[str],
) -> list[Any]:
    new_parts: list[Any] = []
    idx = 0
    for part in parts:
        if not isinstance(part, dict):
            new_parts.append(part)
            continue
        ptype = part.get("type")

        raw_bytes: bytes | None = None
        mime = ""
        filename = ""

        # 1. OpenAI chat image_url
        if ptype == "image_url":
            iu = part.get("image_url")
            url = iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else "")
            dec = _decode_data_uri(url)
            if dec is not None:
                raw_bytes, mime = dec
                idx += 1
                filename = f"image_{idx}{_ext_for_mime(mime, 'image')}"
        # 2. OpenAI chat file attachment (PDF / DOCX / XLSX / PPTX / TXT)
        elif ptype == "file" and isinstance(part.get("file"), dict):
            fobj = part["file"]
            filename = str(fobj.get("filename") or f"attachment_{idx+1}")
            fdata = fobj.get("file_data")
            dec = _decode_data_uri(fdata)
            if dec is not None:
                raw_bytes, mime = dec
            else:
                raw_bytes = _safe_b64decode(fdata)
                if raw_bytes is not None:
                    mime = "application/octet-stream"
            idx += 1
        # 3. Anthropic image / document
        elif ptype in ("image", "document") and isinstance(part.get("source"), dict):
            src = part["source"]
            if src.get("type") == "base64" and src.get("data") is not None:
                raw_bytes = _safe_b64decode(src.get("data"))
                mime = str(src.get("media_type") or ("application/pdf" if ptype == "document" else "image/png"))
                idx += 1
                ext = _ext_for_mime(mime, ptype)
                title = str(part.get("title") or "").strip()
                if title:
                    filename = title if "." in title else f"{title}{ext}"
                else:
                    filename = f"{ptype}_{idx}{ext}"
        # 4. OpenAI Responses API input_image / input_file
        elif ptype == "input_image" and isinstance(part.get("image_url"), str):
            dec = _decode_data_uri(part["image_url"])
            if dec is not None:
                raw_bytes, mime = dec
                idx += 1
                filename = f"input_image_{idx}{_ext_for_mime(mime, 'image')}"
        elif ptype == "input_file":
            filename = str(part.get("filename") or f"input_file_{idx+1}")
            fdata = part.get("file_data")
            dec = _decode_data_uri(fdata)
            if dec is not None:
                raw_bytes, mime = dec
            else:
                raw_bytes = _safe_b64decode(fdata)
                if raw_bytes is not None:
                    mime = "application/octet-stream"
            idx += 1

        if raw_bytes is None:
            new_parts.append(part)
            continue

        try:
            res = router.route_document(
                raw_bytes,
                filename=filename,
                mime=mime,
                mode=mode,
                prompt_text=prompt_text,
                batch_hint=batch_hint,
                dry_run=False,
            )
        except Exception:
            decisions.append("error_passthrough")
            new_parts.append(part)
            continue

        decisions.append(res.primary_route)

        if res.file_kind == "image" and res.primary_route == "direct_vlm":
            new_parts.append(part)
            continue

        # True inline text-image interleaving preserving exact original document & spatial positions!
        if res.ordered_blocks:
            for blk in res.ordered_blocks:
                if blk.get("type") == "text":
                    txt = blk.get("text") or ""
                    if txt:
                        new_parts.append(_make_text_part(txt, style))
                elif blk.get("type") == "image":
                    if res.file_kind == "image" and blk.get("source") == "fallback_vlm":
                        new_parts.append(part)
                    else:
                        new_parts.append(_make_image_part_like(part, blk["data_url"], style))
        else:
            if res.markdown:
                new_parts.append(_make_text_part(res.markdown, style))
            for vimg in res.images_for_vlm:
                if res.file_kind == "image" and vimg.get("source") == "fallback_vlm":
                    new_parts.append(part)
                else:
                    new_parts.append(_make_image_part_like(part, vimg["data_url"], style))

    return new_parts


def rewrite_inference_payload(
    body: dict[str, Any],
    route_path: str,
    header_mode: str | None,
    router: DocRouter,
    cfg: DocRouterConfig,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Rewrite model alias & any multimodal/document attachments on a shallow copy.

    Returns (rewritten_body, ASCII-sanitized observability_headers).
    """
    t0 = time.perf_counter()
    out = dict(body)

    req_model = str(out.get("model") or "")
    mode = (header_mode or "").strip().lower() or "auto"
    if req_model.endswith("-doc-force"):
        mode = "pipeline"
        out["model"] = cfg.upstream_model
    elif req_model in cfg.exposed_models or req_model.endswith("-doc"):
        out["model"] = cfg.upstream_model

    mm_count = count_multimodal_parts(out)
    if mm_count == 0:
        return out, {
            "X-Doc-Router-Decision": "text_passthrough",
            "X-Doc-Router-Items": "0",
            "X-Doc-Router-Ms": f"{(time.perf_counter() - t0) * 1000.0:.1f}",
        }

    prompt_text = _extract_user_prompt_text(out)
    decisions: list[str] = []

    if route_path == "/v1/messages":
        style = "anthropic"
    elif route_path == "/v1/responses":
        style = "responses"
    else:
        style = "openai"

    if isinstance(out.get("messages"), list):
        new_msgs = []
        for msg in out["messages"]:
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                m2 = dict(msg)
                m2["content"] = _rewrite_content_list(
                    msg["content"], style, router, mode, prompt_text, mm_count, decisions
                )
                new_msgs.append(m2)
            else:
                new_msgs.append(msg)
        out["messages"] = new_msgs

    if style == "responses" and isinstance(out.get("input"), list):
        new_in = []
        for item in out["input"]:
            if isinstance(item, dict) and isinstance(item.get("content"), list):
                i2 = dict(item)
                i2["content"] = _rewrite_content_list(
                    item["content"], "responses", router, mode, prompt_text, mm_count, decisions
                )
                new_in.append(i2)
            elif isinstance(item, dict) and item.get("type") in ("input_image", "input_file", "image_url", "file"):
                new_in.extend(
                    _rewrite_content_list([item], "responses", router, mode, prompt_text, mm_count, decisions)
                )
            else:
                new_in.append(item)
        out["input"] = new_in

    summary = ",".join(decisions[:8]) if decisions else "passthrough"
    if len(decisions) > 8:
        summary += f",+{len(decisions) - 8}"
    headers = {
        "X-Doc-Router-Decision": _sanitize_header_value(summary),
        "X-Doc-Router-Items": str(len(decisions)),
        "X-Doc-Router-Ms": f"{(time.perf_counter() - t0) * 1000.0:.1f}",
    }
    return out, headers
