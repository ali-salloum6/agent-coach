"""Tests for answering playbook proposals with Telegram buttons. All data is made up."""

from __future__ import annotations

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

import cards  # noqa: E402
import config  # noqa: E402
import ledger  # noqa: E402
import memory_v2  # noqa: E402
import proposals  # noqa: E402

SLUG = "gym_coach"
PLAYBOOK = """# Playbook

## Phase
- Build, since 26 Jan 2026.

## Targets
- Calories: 2,500 kcal every day.
- Bench: add 2.5 kg at 8 reps.
"""


class ProposalTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("DATA_DIR", Path(tmp.name)), ("MEMORY_VERSION", "2")):
            patcher = patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        cards.write_card(SLUG, cards.PLAYBOOK, PLAYBOOK)
        self.replace = memory_v2.add_pending(SLUG, {
            "date": "2026-02-20", "section": "Targets", "old": "Calories: 2,500 kcal every day.",
            "new": "Calories: 2,200 kcal every day.", "why": "Start the cut.",
        })
        self.add = memory_v2.add_pending(SLUG, {
            "date": "2026-02-21", "section": "Targets", "old": None,
            "new": "Abs: 3 sets twice a week.", "why": "",
        })
        self.rival = memory_v2.add_pending(SLUG, {
            "date": "2026-02-22", "section": "Targets", "old": "Calories: 2,500 kcal every day.",
            "new": "Calories: 2,300 kcal every day.", "why": "A smaller cut.",
        })

    def playbook(self) -> str:
        return cards.read_card(SLUG, cards.PLAYBOOK)

    def pending_ids(self) -> list[str]:
        return [p["id"] for p in memory_v2.read_pending(SLUG)]

    def audit(self) -> list[dict]:
        path = ledger.agent_dir(SLUG) / "memory_ops.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_callback_data_round_trips_and_rejects_others(self) -> None:
        data = proposals.callback_data(proposals.ACCEPT, "p12")
        self.assertLessEqual(len(data.encode()), 64)
        self.assertEqual(proposals.parse_callback(data), ("accept", "p12"))
        for bad in (None, "", "pb:delete:p1", "xx:accept:p1", "pb:accept"):
            self.assertIsNone(proposals.parse_callback(bad))

    def test_unsent_until_marked(self) -> None:
        self.assertEqual([p["id"] for p in proposals.unsent(SLUG)], [self.replace, self.add, self.rival])
        proposals.mark_sent(SLUG, self.add, 42)
        self.assertEqual([p["id"] for p in proposals.unsent(SLUG)], [self.replace, self.rival])
        self.assertEqual(proposals.find(SLUG, self.add)["card_message_id"], 42)

    def test_card_shows_change_and_escapes(self) -> None:
        text = proposals.card_html({"id": "p1", "section": "Targets", "date": "2026-02-20",
                                    "old": "a < b", "new": "c & d", "why": "e > f"})
        self.assertIn("<b>Now:</b> a &lt; b", text)
        self.assertIn("<b>Proposed:</b> c &amp; d", text)
        self.assertIn("<b>Why:</b> e &gt; f", text)

    def test_accept_replaces_line_and_clears_pending(self) -> None:
        proposals.accept(SLUG, self.replace)
        self.assertIn("- Calories: 2,200 kcal every day.", self.playbook())
        self.assertNotIn("2,500", self.playbook())
        self.assertNotIn(self.replace, self.pending_ids())
        self.assertEqual(self.audit()[-1]["answer"], "accepted")

    def test_accept_adds_new_line(self) -> None:
        proposals.accept(SLUG, self.add)
        self.assertIn("- Abs: 3 sets twice a week.", self.playbook())

    def test_rival_of_an_accepted_change_is_refused_and_kept(self) -> None:
        proposals.accept(SLUG, self.replace)
        with self.assertRaises(proposals.ProposalError):
            proposals.accept(SLUG, self.rival)
        self.assertIn(self.rival, self.pending_ids())
        self.assertNotIn("2,300", self.playbook())

    def test_edit_uses_the_users_wording(self) -> None:
        proposals.accept_edited(SLUG, self.replace, "  Calories:   2,250 kcal on training days. ")
        self.assertIn("- Calories: 2,250 kcal on training days.", self.playbook())
        self.assertNotIn("2,500", self.playbook())
        self.assertEqual(self.audit()[-1]["edited"], "Calories: 2,250 kcal on training days.")

    def test_edit_of_a_rival_adds_a_line(self) -> None:
        proposals.accept(SLUG, self.replace)
        proposals.accept_edited(SLUG, self.rival, "Weekends: 2,400 kcal.")
        self.assertIn("- Calories: 2,200 kcal every day.", self.playbook())
        self.assertIn("- Weekends: 2,400 kcal.", self.playbook())
        self.assertNotIn(self.rival, self.pending_ids())

    def test_empty_edit_is_refused(self) -> None:
        with self.assertRaises(proposals.ProposalError):
            proposals.accept_edited(SLUG, self.replace, "   ")
        self.assertIn(self.replace, self.pending_ids())

    def test_reject_archives_and_leaves_playbook(self) -> None:
        proposals.reject(SLUG, self.replace)
        self.assertEqual(self.playbook().strip(), PLAYBOOK.strip())
        self.assertNotIn(self.replace, self.pending_ids())
        archived = (ledger.agent_dir(SLUG) / "archive" / "rejected_proposals.jsonl").read_text()
        self.assertIn("2,200", archived)
        self.assertEqual(self.audit()[-1]["answer"], "rejected")

    def test_answering_twice_is_refused(self) -> None:
        proposals.reject(SLUG, self.add)
        for answer in (proposals.accept, proposals.reject):
            with self.assertRaises(proposals.ProposalError):
                answer(SLUG, self.add)


if __name__ == "__main__":
    unittest.main()
