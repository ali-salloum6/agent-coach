"""The gym coach's prompt keeps its rule against repeating stale habits."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.gym_coach import gym_coach  # noqa: E402


class StaleHabitRuleTests(unittest.TestCase):
    def test_v2_prompt_checks_logs_before_repeating_a_habit(self) -> None:
        prompt = " ".join(gym_coach.build_system_prompt("(memory)", v2=True).split())
        self.assertIn("not what the user does today", prompt)
        self.assertIn("find_food over the last 30 days", prompt)
        self.assertIn('never as "your usual"', prompt)
        self.assertIn("propose removing or rewording that playbook or profile line", prompt)


if __name__ == "__main__":
    unittest.main()
