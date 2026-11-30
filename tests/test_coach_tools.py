"""Tests for the log tools and the tool-call loop.

All values are made up.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import coach_tools  # noqa: E402
import config  # noqa: E402
import ledger  # noqa: E402
import llm  # noqa: E402

SLUG = "test_agent"
TODAY = "2026-02-23"


def call(name: str, **args) -> dict:
    return json.loads(coach_tools.run(SLUG, name, json.dumps(args), today=TODAY))


class ToolTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(config, "DATA_DIR", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)


class FoodDaysTests(ToolTestCase):
    def setUp(self) -> None:
        super().setUp()
        ledger.add_food(SLUG, date="2026-02-16", name="Oats", qty="80 g", kcal=300, protein=10)
        ledger.add_food(SLUG, date="2026-02-16", name="Chicken breast", qty="200 g", kcal=330, protein=62)
        ledger.set_day_total(SLUG, date="2026-02-18", kcal=2100, protein=150)
        ledger.set_day_total(SLUG, date="2026-02-19", kcal=900, protein=40, final=False)

    def test_each_day_with_summary(self) -> None:
        got = call("food_days", start="2026-02-16", end="2026-02-19")
        days = {d["date"]: d for d in got["days"]}
        self.assertEqual(days["2026-02-16"]["kcal"], 630)
        self.assertEqual(days["2026-02-16"]["protein"], 72)
        self.assertEqual(days["2026-02-16"]["basis"], "items")
        self.assertEqual(days["2026-02-17"]["basis"], "none")
        self.assertNotIn("kcal", days["2026-02-17"])
        self.assertEqual(days["2026-02-18"]["basis"], "reported")
        self.assertEqual(days["2026-02-19"]["basis"], "running")
        summary = got["summary"]
        self.assertEqual(summary["days_counted"], 2)
        self.assertEqual(summary["days_missing_or_running"], 2)
        self.assertEqual(summary["average_kcal"], 1365)
        self.assertEqual(summary["lowest_day"], {"date": "2026-02-16", "kcal": 630})
        self.assertEqual(summary["total_kcal"], 2730)

    def test_items_listed_on_request(self) -> None:
        got = call("food_days", start="2026-02-16", end="2026-02-16", items=True)
        names = [i["name"] for i in got["days"][0]["items"]]
        self.assertEqual(sorted(names), ["Chicken breast", "Oats"])

    def test_range_limits(self) -> None:
        self.assertIn("error", call("food_days", start="2026-01-01", end="2026-02-16", items=True))
        self.assertIn("error", call("food_days", start="2026-02-20", end="2026-02-16"))
        self.assertIn("error", call("food_days", start="16 Feb"))

    def test_default_is_the_last_seven_days(self) -> None:
        got = call("food_days")
        self.assertEqual((got["start"], got["end"]), ("2026-02-17", TODAY))

    def test_find_food(self) -> None:
        ledger.add_food(SLUG, date="2026-02-20", name="Chicken thigh", kcal=250, protein=30)
        got = call("find_food", query="chicken")
        self.assertEqual(got["matches"], 2)
        self.assertEqual(got["items"][0]["date"], "2026-02-20")
        self.assertEqual(got["total_protein"], 92)
        self.assertEqual(call("find_food", query="chicken breast")["matches"], 1)


class MetricAndLiftTests(ToolTestCase):
    def test_metric_history(self) -> None:
        for day, value in (("2026-02-02", 82.0), ("2026-02-09", 81.4), ("2026-02-16", 80.8)):
            ledger.add_metric(SLUG, date=day, metric="weight", value=value, unit="kg")
        ledger.add_metric(SLUG, date="2026-02-16", metric="weight", value=82.5, unit="kg", cond="gym scale")
        got = call("metric_history", metric="Weight")
        self.assertEqual(got["readings_count"], 3)
        self.assertEqual(got["summary"]["change"], -1.2)
        self.assertEqual(got["summary"]["trend_per_week"], -0.6)
        self.assertEqual(len(got["weekly_averages"]), 3)
        self.assertEqual(call("metric_history", metric="weight", include_nonstandard=True)["readings_count"], 4)
        self.assertEqual(call("metric_history", metric="biceps")["logged_metrics"], ["weight"])

    def test_lift_history_matches_part_of_a_name(self) -> None:
        ledger.add_lift(SLUG, date="2026-02-10", exercise="Barbell bench press", load=60, unit="kg", reps=[8, 8, 7])
        ledger.add_lift(SLUG, date="2026-02-17", exercise="Barbell bench press", load=62.5, unit="kg", reps=[6, 6])
        ledger.add_lift(SLUG, date="2026-02-17", exercise="Barbell squat", load=80, unit="kg", reps=[5])
        got = call("lift_history", exercise="bench")
        self.assertEqual(got["exercise"], "barbell bench press")
        self.assertEqual(got["sessions"], 2)
        self.assertEqual(got["sets"][0]["volume"], 1380)
        self.assertEqual(got["heaviest"], {"date": "2026-02-17", "load": 62.5, "reps": 6})
        self.assertEqual(got["best_e1rm"]["date"], "2026-02-10")
        self.assertIn("matches", call("lift_history", exercise="barbell"))

    def test_events(self) -> None:
        ledger.add_event(SLUG, date="2026-02-01", kind="injury", text="Tweaked left knee on lunges")
        ledger.add_event(SLUG, date="2026-02-10", kind="decision", text="Start the cut")
        self.assertEqual(call("events", kind="injury")["count"], 1)
        self.assertEqual(call("events", query="knee")["events"][0]["date"], "2026-02-01")
        self.assertEqual(call("events", query="shoulder")["logged_kinds"], ["decision", "injury"])


class CalculateTests(unittest.TestCase):
    def test_arithmetic(self) -> None:
        self.assertEqual(call("calculate", expression="mean([2078, 2410, 1950])")["result"], 2146)
        self.assertEqual(call("calculate", expression="(2500 - 2100) * 7")["result"], 2800)
        self.assertEqual(call("calculate", expression="round(161 / 81.2, 2)")["result"], 1.98)

    def test_rejects_anything_else(self) -> None:
        for expression in ("__import__('os')", "open('x')", "2 ** 10 ** 10", "1 / 0", "2,078 + 1", "2,100 + 50", ""):
            self.assertIn("error", call("calculate", expression=expression), expression)

    def test_bad_calls(self) -> None:
        self.assertIn("error", json.loads(coach_tools.run(SLUG, "nope", "{}", today=TODAY)))
        self.assertIn("error", json.loads(coach_tools.run(SLUG, "calculate", "{not json", today=TODAY)))


# ---------------------------------------------------------------------------
# The loop in llm.py.


def _sse(*chunks: dict) -> bytes:
    lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]
    return ("\n\n".join(lines) + "\n\n").encode()


def _delta(**delta) -> dict:
    return {"choices": [{"delta": delta}]}


TOOL_CALL_STREAM = _sse(
    _delta(content="Let me check."),
    _delta(reasoning_details=[{"type": "reasoning.encrypted", "index": 0, "data": "abc"}]),
    _delta(tool_calls=[{"index": 0, "id": "call_1", "type": "function",
                        "function": {"name": "calculate", "arguments": '{"expression": '}}]),
    _delta(tool_calls=[{"index": 0, "function": {"arguments": '"2 + 3"}'}}]),
)
ANSWER_STREAM = _sse(_delta(content="It is 5."))


class ToolLoopTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, responses: list[bytes], bodies: list[dict]):
        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, content=responses[len(bodies) - 1])

        transport = httpx.MockTransport(handler)
        return lambda timeout: httpx.AsyncClient(transport=transport, timeout=timeout)

    async def test_stream_runs_the_tool_and_sends_the_result_back(self) -> None:
        bodies: list[dict] = []
        ran: list[tuple[str, str]] = []

        def run_tool(name: str, arguments: str) -> str:
            ran.append((name, arguments))
            return coach_tools.run(SLUG, name, arguments, today=TODAY)

        with patch.object(llm, "_httpx_client", self._client([TOOL_CALL_STREAM, ANSWER_STREAM], bodies)):
            got = [d async for d in llm.chat_stream(
                [{"role": "user", "content": "2 + 3?"}], model="openai/gpt-6.2-sol",
                tools=coach_tools.SCHEMAS, run_tool=run_tool,
            )]

        self.assertEqual(got, [
            ("content", "Let me check."), ("reset", ""), ("tool", "calculate"), ("content", "It is 5."),
        ])
        self.assertEqual(ran, [("calculate", '{"expression": "2 + 3"}')])
        self.assertIn("tools", bodies[0])
        sent = bodies[1]["messages"]
        self.assertEqual(sent[1]["tool_calls"][0]["function"]["arguments"], '{"expression": "2 + 3"}')
        self.assertEqual(sent[1]["reasoning_details"], [{"type": "reasoning.encrypted", "index": 0, "data": "abc"}])
        self.assertEqual(sent[2]["role"], "tool")
        self.assertEqual(sent[2]["tool_call_id"], "call_1")
        self.assertEqual(json.loads(sent[2]["content"])["result"], 5)

    async def test_last_round_is_told_to_answer(self) -> None:
        bodies: list[dict] = []
        responses = [TOOL_CALL_STREAM] * llm.MAX_TOOL_ROUNDS + [ANSWER_STREAM]
        with patch.object(llm, "_httpx_client", self._client(responses, bodies)):
            got = [d async for d in llm.chat_stream(
                [], model="openai/gpt-6.2-sol", tools=coach_tools.SCHEMAS,
                run_tool=lambda name, arguments: "{}",
            )]
        self.assertEqual(len(bodies), llm.MAX_TOOL_ROUNDS + 1)
        self.assertEqual(bodies[-1]["tool_choice"], "none")
        self.assertNotIn("tool_choice", bodies[0])
        self.assertEqual(got[-1], ("content", "It is 5."))

    async def test_no_tools_without_a_runner(self) -> None:
        bodies: list[dict] = []
        with patch.object(llm, "_httpx_client", self._client([ANSWER_STREAM], bodies)):
            [d async for d in llm.chat_stream([], model="openai/gpt-6.2-sol", tools=coach_tools.SCHEMAS)]
        self.assertNotIn("tools", bodies[0])

    async def test_non_stream_chat_runs_tools(self) -> None:
        bodies: list[dict] = []
        replies = [
            {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "calculate", "arguments": '{"expression": "6*7"}'}}
            ]}}]},
            {"choices": [{"message": {"role": "assistant", "content": "42."}}]},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=replies[len(bodies) - 1])

        transport = httpx.MockTransport(handler)
        with patch.object(llm, "_httpx_client", lambda timeout: httpx.AsyncClient(transport=transport, timeout=timeout)):
            text = await llm.chat(
                [], model="openai/gpt-6.2-sol", tools=coach_tools.SCHEMAS,
                run_tool=lambda name, arguments: coach_tools.run(SLUG, name, arguments, today=TODAY),
            )
        self.assertEqual(text, "42.")
        self.assertEqual(json.loads(bodies[1]["messages"][-1]["content"])["result"], 42)

    async def test_model_without_tools_is_retried_without_them(self) -> None:
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            if "tools" in bodies[-1]:
                return httpx.Response(404, json={"error": {"message": "No endpoints found that support tool use"}})
            return httpx.Response(200, content=ANSWER_STREAM)

        transport = httpx.MockTransport(handler)
        with patch.object(llm, "_httpx_client", lambda timeout: httpx.AsyncClient(transport=transport, timeout=timeout)):
            got = [d async for d in llm.chat_stream(
                [], model="some/model", tools=coach_tools.SCHEMAS, run_tool=lambda n, a: "{}",
            )]
        self.assertEqual(got, [("content", "It is 5.")])
        self.assertEqual(len(bodies), 2)


if __name__ == "__main__":
    unittest.main()
