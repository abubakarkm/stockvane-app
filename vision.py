"""Read a photo of a paper delivery note with Claude (optional).

Needs ANTHROPIC_API_KEY in Render's Environment settings. Without it, the photo option explains how to turn it on.
"""
import base64
import json
import os
import re

import httpx

PROMPT = """This is a photo of a supplier delivery note or invoice for a shop.
List every product line with the quantity delivered.
Reply with JSON only, no other text, in this exact shape:
{"reference": "<delivery note or invoice number, or empty>",
 "lines": [{"code": "<barcode, EAN or item code if shown, else empty>", "description": "<product description>", "qty": <whole number delivered>}]}
Ignore prices, totals, addresses and anything that is not a product line. If a quantity is unreadable, use 0."""


class VisionError(Exception):
    pass


def enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def read_delivery_note(image: bytes, media_type: str) -> tuple[str, list[dict]]:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise VisionError("Photo reading isn't switched on. Add ANTHROPIC_API_KEY in Render's Environment settings.")
    if media_type not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
        raise VisionError("Please upload a JPG or PNG photo.")
    if len(image) > 5 * 1024 * 1024:
        raise VisionError("That photo is too large (max 5 MB). Take it again at a lower resolution.")
    body = {
        "model": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
        "max_tokens": 2000,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                         "data": base64.b64encode(image).decode()}},
            {"type": "text", "text": PROMPT}]}],
    }
    try:
        r = httpx.post("https://api.anthropic.com/v1/messages", json=body, timeout=60,
                       headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    except httpx.HTTPError as exc:
        raise VisionError("Couldn't reach the AI service. Try again, or use another method.") from exc
    if r.status_code >= 400:
        raise VisionError(f"The AI service returned an error ({r.status_code}). Check the API key and spending limit.")
    text = "".join(part.get("text", "") for part in r.json().get("content", []) if part.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise VisionError("Couldn't read any product lines from that photo. Try a clearer, flatter photo.")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise VisionError("Couldn't read the delivery note. Try a clearer photo.") from exc
    rows = []
    for ln in data.get("lines", []):
        try:
            qty = int(float(ln.get("qty") or 0))
        except (TypeError, ValueError):
            qty = 0
        rows.append({"barcode": str(ln.get("code") or ""), "sku": str(ln.get("code") or ""),
                     "name": str(ln.get("description") or ""), "stock": str(qty)})
    return str(data.get("reference") or "")[:100], rows
