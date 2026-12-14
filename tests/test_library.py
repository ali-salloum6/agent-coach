"""Tests for the saved-files library."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import library  # noqa: E402

SLUG = "test_agent"
PDF = b"%PDF-1.4 menu"


async def fake_read(raw: bytes, mime: str, name: str) -> str:
    return f"Baby Protein Waffle | 320 kcal | 28 g protein ({name})"


def call(name: str, **args) -> dict:
    return json.loads(library.run(SLUG, name, args))


class LibraryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(config, "DATA_DIR", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)

    def test_add_saves_once_and_reads_into_text(self):
        row, new = library.add(SLUG, PDF, mime_type="application/pdf", file_name="MACROS-MENU.pdf",
                               caption="Motion menu")
        self.assertTrue(new)
        again, new_again = library.add(SLUG, PDF, mime_type="application/pdf", file_name="other.pdf")
        self.assertFalse(new_again)
        self.assertEqual(again["id"], row["id"])
        self.assertEqual(library.file_path(SLUG, row).read_bytes(), PDF)
        self.assertTrue(asyncio.run(library.transcribe(SLUG, row, fake_read)))
        listed = call("saved_files", query="motion")["files"]
        self.assertEqual([(f["id"], f["name"], f["readable"]) for f in listed], [(row["id"], "MACROS-MENU.pdf", True)])
        text = call("read_saved_file", id=row["id"])["text"]
        self.assertIn("Baby Protein Waffle", text)

    def test_unread_and_unknown_files(self):
        row, _ = library.add(SLUG, PDF, mime_type="application/pdf", file_name=None, caption="Plan\nweek 1")
        self.assertEqual(row["name"], "Plan")
        self.assertIn("not been read", call("read_saved_file", id=row["id"])["error"])
        self.assertIn("error", call("read_saved_file", id="nope"))
        self.assertEqual(call("saved_files", query="menu")["files"], [])

    def test_failed_read_leaves_no_text(self):
        row, _ = library.add(SLUG, PDF, mime_type="application/pdf", file_name="a.pdf")

        async def broken(raw, mime, name):
            raise RuntimeError("model down")

        self.assertFalse(asyncio.run(library.transcribe(SLUG, row, broken)))
        self.assertFalse(library.has_text(SLUG, row))

    def test_library_survives_clearing_attachments(self):
        import attachments
        row, _ = library.add(SLUG, PDF, mime_type="application/pdf", file_name="a.pdf")
        attachments.clear(SLUG)
        self.assertTrue(library.file_path(SLUG, row).exists())


if __name__ == "__main__":
    unittest.main()
