"""Files the user sent, kept for good so the coach can look them up later.

Every PDF, and every image sent as a file (not a compressed photo), is saved
under data/<slug>/library/ and listed in index.json. Unlike attachments.py,
nothing here is deleted on /new. Each file is read once by a model into a
plain-text copy (<id>.txt), which the coach's read_saved_file tool returns,
so a menu or a programme can be used again without sending it again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import attachments
import config

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = 40_000
_SUFFIXES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
}

TRANSCRIBE_PROMPT = (
    "Copy this document into plain text so it can be read later without the file. "
    "Keep every heading, item, number and unit exactly as written, and keep table rows "
    "together on one line each, with the column names first. Do not summarise, explain "
    "or add anything. Reply with the text only."
)


def folder(slug: str) -> Path:
    return config.DATA_DIR / slug / "library"


def _index_path(slug: str) -> Path:
    return folder(slug) / "index.json"


def entries(slug: str) -> list[dict]:
    try:
        data = json.loads(_index_path(slug).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _write_index(slug: str, rows: list[dict]) -> None:
    path = _index_path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()[:120] or "file"


def add(slug: str, raw: bytes, *, mime_type: str, file_name: str | None, caption: str | None = None,
        now: datetime | None = None) -> tuple[dict, bool]:
    """Save one file. Returns its entry and whether it is new (the same bytes
    sent again return the existing entry)."""
    digest = hashlib.sha256(raw).hexdigest()
    rows = entries(slug)
    for row in rows:
        if row.get("sha256") == digest:
            return row, False
    file_id = digest[:10]
    first_line = (caption or "").strip().splitlines()[0] if (caption or "").strip() else ""
    name = _clean_name(file_name or first_line or f"file {len(rows) + 1}{_SUFFIXES.get(mime_type, '')}")
    directory = folder(slug)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{file_id}{_SUFFIXES.get(mime_type, '')}").write_bytes(raw)
    row = {
        "id": file_id,
        "name": name,
        "mime_type": mime_type,
        "bytes": len(raw),
        "saved": (now or config.local_now()).isoformat(timespec="minutes"),
        "caption": (caption or "").strip()[:300],
        "sha256": digest,
    }
    rows.append(row)
    _write_index(slug, rows)
    return row, True


def file_path(slug: str, row: dict) -> Path:
    return folder(slug) / f"{row['id']}{_SUFFIXES.get(row.get('mime_type', ''), '')}"


def text_path(slug: str, row: dict) -> Path:
    return folder(slug) / f"{row['id']}.txt"


def has_text(slug: str, row: dict) -> bool:
    return text_path(slug, row).exists()


Transcriber = Callable[[bytes, str, str], Awaitable[str]]


async def read_with_model(raw: bytes, mime_type: str, name: str) -> str:
    """The default Transcriber: the vision model copies the file into text."""
    import llm  # imported here so the tools work without the HTTP client

    part = (attachments.pdf_part(raw, name) if mime_type == "application/pdf"
            else attachments.image_part(raw, mime_type))
    messages = [{"role": "user", "content": [{"type": "text", "text": TRANSCRIBE_PROMPT}, part]}]
    return await llm.chat(messages, model=config.VISION_MODEL, timeout_seconds=300.0)


async def transcribe(slug: str, row: dict, read: Transcriber) -> bool:
    """Make the plain-text copy of one saved file with `read(raw, mime, name)`."""
    try:
        raw = file_path(slug, row).read_bytes()
        text = (await read(raw, row["mime_type"], row["name"])).strip()
    except Exception:
        log.exception("Reading saved file %s (%s) failed", row.get("id"), row.get("name"))
        return False
    if not text:
        log.warning("Reading saved file %s gave no text", row.get("id"))
        return False
    path = text_path(slug, row)
    tmp = path.with_suffix(".txt.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    log.info("Saved file %s (%s) read: %d characters", row["id"], row["name"], len(text))
    return True


# ---------------------------------------------------------------------------
# The coach's tools.


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required,
                       "additionalProperties": False},
    }}


SCHEMAS: list[dict] = [
    _schema(
        "saved_files",
        "Files the user sent before (PDFs and images sent as files, such as a restaurant's menu "
        "with macros or a training plan), kept for good. Lists each file's id, name, date and "
        "caption; a query keeps only files whose name or caption contain its words. Check here "
        "before asking the user to send a file again.",
        {"query": {"type": "string"}},
        [],
    ),
    _schema(
        "read_saved_file",
        "The full text of one saved file, by its id from saved_files. The text was copied from "
        "the file by a model, so if a number looks wrong, say so rather than guess.",
        {"id": {"type": "string"}},
        ["id"],
    ),
]
TOOL_NAMES = {s["function"]["name"] for s in SCHEMAS}


def run(slug: str, name: str, arguments: str | dict | None) -> str:
    try:
        args = arguments if isinstance(arguments, dict) else json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        return json.dumps({"error": "arguments must be a JSON object"})
    rows = entries(slug)
    if name == "saved_files":
        words = [w for w in re.split(r"\W+", str(args.get("query") or "").lower()) if w]
        found = [r for r in rows
                 if all(w in f"{r.get('name', '')} {r.get('caption', '')}".lower() for w in words)]
        result: dict[str, Any] = {"files": [
            {"id": r["id"], "name": r["name"], "saved": r.get("saved"), "caption": r.get("caption") or None,
             "readable": has_text(slug, r)}
            for r in found
        ]}
        if not found:
            result["note"] = "No saved file matches." if rows else "No files saved yet."
    elif name == "read_saved_file":
        row = next((r for r in rows if r["id"] == str(args.get("id") or "").strip()), None)
        if row is None:
            result = {"error": "no saved file with that id; call saved_files for the ids"}
        elif not has_text(slug, row):
            result = {"id": row["id"], "name": row["name"],
                      "error": "this file has not been read into text yet; try again in a minute"}
        else:
            text = text_path(slug, row).read_text(encoding="utf-8")
            result = {"id": row["id"], "name": row["name"], "saved": row.get("saved"),
                      "text": text[:MAX_TEXT_CHARS]}
            if len(text) > MAX_TEXT_CHARS:
                result["note"] = f"cut at {MAX_TEXT_CHARS} of {len(text)} characters"
    else:
        result = {"error": f"unknown tool {name!r}"}
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
