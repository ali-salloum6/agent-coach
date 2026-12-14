"""Add a file to an agent's saved-files library and read it into text.

    python scripts/library_add.py gym_coach /path/to/menu.pdf [--name "Motion menu"] [--caption "..."]

Uses the bot's own model settings (.env), so run it from the repo with the
bot's virtualenv. The bot itself need not be restarted.
"""

from __future__ import annotations

import argparse
import asyncio
import mimetypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import library  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("slug")
    ap.add_argument("path")
    ap.add_argument("--name")
    ap.add_argument("--caption")
    args = ap.parse_args()
    path = Path(args.path)
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if mime != "application/pdf" and not mime.startswith("image/"):
        print(f"not a PDF or image: {mime}")
        return 1
    row, new = library.add(args.slug, path.read_bytes(), mime_type=mime,
                           file_name=args.name or path.name, caption=args.caption)
    print(("added" if new else "already saved"), row["id"], row["name"])
    if library.has_text(args.slug, row):
        print("text already there")
        return 0
    ok = asyncio.run(library.transcribe(args.slug, row, library.read_with_model))
    if ok:
        text = library.text_path(args.slug, row).read_text(encoding="utf-8")
        print(f"read into text: {len(text)} characters")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
