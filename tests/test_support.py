"""Tests for the second reading: a quote has to say what the memory saves.

All data is made up; the model is stubbed. `scripts/eval_support.py` runs the
real model over `scripts/support_cases.json`.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import ledger  # noqa: E402
import memory_writer  # noqa: E402
import support  # noqa: E402
import writer_v2 as w  # noqa: E402

SLUG = "gym_coach"
NOW = datetime(2026, 2, 23, 14, 0, tzinfo=config.MEMORY_TIMEZONE)
USER = "I slept 5 hours and weighed 80.2 kg."
COACH = "Short night. Keep it light today."


def reading(*supported: bool | None) -> str:
    """The second reading's answer; None leaves that change out of it."""
    return json.dumps({"changes": [
        {"n": n, "why": "Because.", "supported": yes} for n, yes in enumerate(supported, 1) if yes is not None
    ]})


def claims(count: int) -> list[support.Claim]:
    return [support.Claim({"op": "note", "text": f"Change {n}"}, "user", "I slept 5 hours") for n in range(count)]


def refusals(answer, count: int) -> list[str | None]:
    with patch.object(support.llm, "chat", AsyncMock(side_effect=[answer])):
        return asyncio.run(support.refusals(claims(count), user=USER, assistant=COACH, model="m"))


class RefusalTests(unittest.TestCase):
    def test_only_a_clear_yes_is_saved(self) -> None:
        yes, no, left_out = refusals(reading(True, False, None), 3)
        self.assertIsNone(yes)
        self.assertIn("Because.", no)
        self.assertIn("left it out", left_out)

    def test_a_yes_that_is_not_true_is_no_yes(self) -> None:
        answer = json.dumps({"changes": [{"n": 1, "supported": "yes"}, {"n": 2, "supported": 1}]})
        self.assertTrue(all(refusals(answer, 2)))

    def test_nothing_is_saved_when_the_reading_fails(self) -> None:
        for answer in (RuntimeError("no connection"), "I would say yes", json.dumps({"ops": []})):
            with self.assertLogs("support", "ERROR"):
                self.assertTrue(all("could not be checked" in reason for reason in refusals(answer, 2)))

    def test_no_changes_no_call(self) -> None:
        with patch.object(support.llm, "chat", AsyncMock()) as chat:
            self.assertEqual(asyncio.run(support.refusals([], user=USER, assistant=COACH, model="m")), [])
        chat.assert_not_called()

    def test_the_reading_sees_the_exchange_the_quote_and_what_is_already_saved(self) -> None:
        claim = support.Claim({"op": "remove_food", "id": "f1"}, "user", "I slept 5 hours", saved="[f1] a banana")
        prompt = support.build_prompt([claim], user=USER, assistant=COACH)
        for part in (USER, COACH, 'Quote from the user: "I slept 5 hours"', "Already saved: [f1] a banana"):
            self.assertIn(part, prompt)


class SavedMemoryTests(unittest.TestCase):
    """A real quote about something else: "I slept 5 hours" for "stopped creatine"."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        data = patch.object(config, "DATA_DIR", Path(self._tmp.name))
        data.start()
        self.addCleanup(data.stop)

    def audit(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8").splitlines()[-1])

    def test_first_version_saves_only_what_the_quote_says(self) -> None:
        ops = {"ops": [
            {"op": "add_measurement", "source": "user", "category": "weight", "summary": "Weight 80.2 kg.",
             "evidence_quote": "weighed 80.2 kg", "retention": "long_term"},
            {"op": "add_current_fact", "source": "user", "category": "supplement", "summary": "Stopped creatine.",
             "evidence_quote": "I slept 5 hours", "retention": "long_term"},
        ]}
        with patch.object(memory_writer.llm, "chat", AsyncMock(side_effect=[json.dumps(ops), reading(True, False)])):
            result = asyncio.run(memory_writer.propose_and_apply(SLUG, USER, COACH, timestamp=NOW, writer_model="m"))
        self.assertEqual((result.accepted, result.rejected), (1, 1))
        saved = (Path(self._tmp.name) / f"{SLUG}.md").read_text(encoding="utf-8")
        self.assertIn("Weight 80.2 kg.", saved)
        self.assertNotIn("creatine", saved)
        refused = [op for op in self.audit(Path(self._tmp.name) / f"{SLUG}.memory_ops.jsonl")["ops"]
                   if op["status"] == "rejected"]
        self.assertIn("does not say so", refused[0]["reason"])

    def test_second_version_saves_only_what_the_quote_says(self) -> None:
        ops = {"ops": [
            {"op": "unknown"},
            {"op": "log_metric", "metric": "sleep", "value": 5, "unit": "hours", "source": "user",
             "evidence": "I slept 5 hours"},
            {"op": "event", "kind": "decision", "text": "Stopped creatine.", "source": "user",
             "evidence": "I slept 5 hours"},
        ]}
        with patch.object(w.llm, "chat", AsyncMock(side_effect=[json.dumps(ops), reading(True, False)])):
            result = asyncio.run(w.propose_and_apply(SLUG, USER, COACH, writer_model="m", now=NOW))
        self.assertEqual([op["op"] for op in result.applied], ["log_metric"])
        self.assertEqual([op["op"] for op in result.rejected], ["unknown", "event"])
        self.assertIn("does not say so", result.rejected[1]["reason"])
        self.assertEqual(ledger.read_log(SLUG, ledger.EVENTS), [])


if __name__ == "__main__":
    unittest.main()
