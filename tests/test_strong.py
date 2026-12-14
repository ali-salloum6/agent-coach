"""Tests for the Strong sync and the strong_workouts tool.

Strong's API is replaced by a fake; all values are made up.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import ledger  # noqa: E402
import strong  # noqa: E402

SLUG = "test_agent"
USER = "user-1"
TODAY = "2026-03-10"


def jwt(exp: float, user: str = USER) -> str:
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'none'})}.{b64({strong._JWT_USER_CLAIM: user, 'exp': exp})}.sig"


def cell(kind: str, value) -> dict:
    return {"id": f"c-{kind}-{value}", "cellType": kind, "value": None if value is None else str(value)}


def group(measurement: str, sets: list[list[dict]], **extra) -> dict:
    return {
        "id": f"g-{measurement}",
        "_links": {"measurement": {"href": f"/api/measurements/{measurement}"}},
        "cellSets": [{"id": f"s{i}", "cells": cells, **extra} for i, cells in enumerate(sets)],
    }


def workout(log_id: str, start: str, end: str, groups: list[dict], **extra) -> dict:
    return {
        "id": log_id, "logType": "WORKOUT", "name": {"custom": f"Workout {log_id}"},
        "startDate": start, "endDate": end, "timezoneId": "Asia/Makassar",
        "_embedded": {"cellSetGroup": groups}, **extra,
    }


BENCH = group("bench", [
    [cell("BARBELL_WEIGHT", 80), cell("REPS", 5), cell("RPE", 8)],
    [cell("BARBELL_WEIGHT", 85), cell("REPS", 3)],
    [cell("REST_TIMER", 120)],
])
SQUAT = group("squat", [[cell("BARBELL_WEIGHT", 100), cell("REPS", 5)]])


class FakeStrong:
    """Answers the requests strong.py makes."""

    def __init__(self, pages: list[dict], *, mfa: bool = False):
        self.pages = pages
        self.mfa = mfa
        self.mfa_page: str | None = None
        self.calls: list[tuple[str, str, dict | None]] = []
        self.exp = time.time() + 3600

    def __call__(self, method, url, *, json_body=None, form=None, headers=None, opener=None):
        self.calls.append((method, url, json_body or form))
        tokens = json.dumps({"accessToken": jwt(self.exp), "refreshToken": f"r{len(self.calls)}"})
        if url.endswith("/auth/login"):
            if json_body["password"] != "pw":
                return strong.Response(401, "{}")
            if self.mfa:
                return strong.Response(403, json.dumps({
                    "code": "MFA_REQUIRED", "challenge": "ch-1",
                    "redirectUrl": "https://auth.strongapp.com/auth/mfa/ch-1",
                    "messageToUser": "A verification code has been sent to your email."}))
            return strong.Response(200, tokens)
        if url.startswith("https://auth.strongapp.com/auth/mfa/ch-1"):
            if method == "GET":
                if self.mfa_page is not None:
                    return strong.Response(200, self.mfa_page)
                # The form as captured from Strong (strong-mcp's MFA tests).
                return strong.Response(200, (
                    '<form id="verifyForm" method="post">'
                    '<input id="codeInput" name="Code" />'
                    '<input id="ChallengeId" name="ChallengeId" type="hidden" value="ch-1" />'
                    '<input value="strongapp&#x3A;&#x2F;&#x2F;mfa-redirect" name="RedirectUrl" type="hidden" />'
                    '<input name="__RequestVerificationToken" type="hidden" value="af&#x2B;1" /></form>'))
            assert form["__RequestVerificationToken"] == "af+1"
            assert form["ChallengeId"] == "ch-1"
            assert form["RedirectUrl"] == strong.MFA_CALLBACK
            if form["Code"] != "123456":
                return strong.Response(200, "<p>Invalid code</p>")
            return strong.Response(200, '<div id="done" data-redirect="strongapp&#x3A;&#x2F;&#x2F;mfa-redirect?challenge=ch-1&amp;token=t-9"></div>')
        if url.endswith("/auth/mfa/verify"):
            assert json_body == {"token": "t-9", "challenge": "ch-1"}
            return strong.Response(200, tokens)
        if url.endswith("/auth/login/refresh"):
            return strong.Response(200, tokens)
        if "/api/measurements?page=" in url:
            return strong.Response(200, json.dumps({"total": 2, "_embedded": {"measurement": [
                {"id": "bench", "name": {"en": "Bench Press (Barbell)"}},
                {"id": "squat", "name": {"en": "Squat (Barbell)"}}]}}))
        if f"/api/users/{USER}/" in url:
            assert "continuation=" in url
            cursor = url.split("continuation=", 1)[1]
            index = int(cursor) if cursor else 0
            page = dict(self.pages[index]) if index < len(self.pages) else {"_embedded": {}}
            if index + 1 < len(self.pages):
                page["_links"] = {"next": {"href": f"/api/users/{USER}/?continuation={index + 1}"}}
            return strong.Response(200, json.dumps(page))
        raise AssertionError(f"unexpected request {method} {url}")


class StrongTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.object(config, "DATA_DIR", Path(tmp.name)),
                  patch.object(config, "MEMORY_TIMEZONE", strong.ZoneInfo("Asia/Makassar"))):
            p.start()
            self.addCleanup(p.stop)

    def use(self, fake: FakeStrong) -> FakeStrong:
        p = patch.object(strong, "_request", fake)
        p.start()
        self.addCleanup(p.stop)
        return fake

    def connect(self, pages: list[dict]) -> FakeStrong:
        fake = self.use(FakeStrong(pages))
        self.assertIsNone(strong.login(SLUG, "a@b.c", "pw"))
        return fake


class LoginTests(StrongTestCase):
    def test_login_saves_tokens_privately_without_the_password(self):
        self.connect([])
        path = strong._token_path(SLUG)
        saved = path.read_text()
        self.assertNotIn("pw", json.loads(saved).values())
        self.assertEqual(json.loads(saved)["userId"], USER)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_wrong_password(self):
        self.use(FakeStrong([]))
        with self.assertRaises(strong.StrongError):
            strong.login(SLUG, "a@b.c", "nope")
        self.assertFalse(strong.connected(SLUG))

    def test_mfa_code_flow(self):
        fake = self.use(FakeStrong([], mfa=True))
        mfa = strong.login(SLUG, "a@b.c", "pw")
        self.assertEqual(mfa.challenge, "ch-1")
        with self.assertRaises(strong.StrongError):
            strong.submit_mfa_code(SLUG, mfa, "000000")
        strong.submit_mfa_code(SLUG, mfa, "123 456")
        self.assertTrue(strong.connected(SLUG))
        device_ids = {c[2]["deviceId"] for c in fake.calls if c[1].endswith("/auth/login")}
        self.assertEqual(device_ids, {strong._device_id(SLUG)})

    def test_mfa_page_without_a_form_is_saved_for_debugging(self):
        fake = self.use(FakeStrong([], mfa=True))
        fake.mfa_page = "<html><title>Verify</title><div id=app></div><script></script></html>"
        mfa = strong.login(SLUG, "a@b.c", "pw")
        with self.assertLogs("strong", "WARNING") as logs, self.assertRaises(strong.StrongError):
            strong.submit_mfa_code(SLUG, mfa, "123456")
        self.assertIn("no <form>", "\n".join(logs.output))
        self.assertTrue((strong.strong_dir(SLUG) / "mfa_page.html").exists())

    def test_expired_token_is_refreshed_and_rotated(self):
        fake = self.connect([{"_embedded": {}}])
        tokens = json.loads(strong._token_path(SLUG).read_text())
        tokens["expiresAt"] = time.time() - 10
        strong._write_json(strong._token_path(SLUG), tokens, private=True)
        strong.sync(SLUG)
        refreshes = [c for c in fake.calls if c[1].endswith("/auth/login/refresh")]
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(refreshes[0][2]["refreshToken"], tokens["refreshToken"])
        self.assertNotEqual(json.loads(strong._token_path(SLUG).read_text())["refreshToken"], tokens["refreshToken"])

    def test_not_connected(self):
        result = strong.query(SLUG, {}, TODAY)
        self.assertIn("/strong_login", result["error"])


class SyncTests(StrongTestCase):
    def test_pages_are_followed_and_workouts_flattened(self):
        self.connect([
            {"_embedded": {"log": [workout("w1", "2026-03-02T01:00:00Z", "2026-03-02T02:05:00Z", [BENCH])]}},
            {"_embedded": {"log": [
                workout("w2", "2026-03-09T01:00:00Z", "2026-03-09T02:00:00Z", [SQUAT, BENCH]),
                workout("w3", "2026-03-05T01:00:00Z", "2026-03-05T02:00:00Z", [SQUAT], isHidden=True),
            ]}},
        ])
        snapshot = strong.sync(SLUG)
        found = strong.workouts(snapshot, SLUG)
        self.assertEqual([w["date"] for w in found], ["2026-03-02", "2026-03-09"])
        first = found[0]
        self.assertEqual(first["start"], "09:00")  # Makassar time
        self.assertEqual(first["minutes"], 65)
        self.assertEqual(first["exercises"], [{"exercise": "Bench Press (Barbell)", "sets": [
            {"kg": 80, "reps": 5, "rpe": 8}, {"kg": 85, "reps": 3}]}])

    def test_unfinished_and_hidden_sets_are_skipped(self):
        g = group("bench", [[cell("BARBELL_WEIGHT", 60), cell("REPS", 10)]], isCompleted=False)
        self.connect([{"_embedded": {"log": [workout("w1", "2026-03-02T01:00:00Z", "", [g, SQUAT])]}}])
        found = strong.workouts(strong.sync(SLUG), SLUG)
        self.assertEqual([e["exercise"] for e in found[0]["exercises"]], ["Squat (Barbell)"])
        self.assertNotIn("minutes", found[0])

    def test_machine_weight_is_read(self):
        g = group("bench", [[cell("OTHER_WEIGHT", 45), cell("REPS", 12)]])
        self.connect([{"_embedded": {"log": [workout("w1", "2026-03-02T01:00:00Z", "", [g])]}}])
        found = strong.workouts(strong.sync(SLUG), SLUG)
        self.assertEqual(found[0]["exercises"][0]["sets"], [{"kg": 45, "reps": 12}])

    def test_custom_exercise_name_comes_from_the_snapshot(self):
        self.connect([{"_embedded": {
            "measurement": [{"id": "mine", "name": {"custom": "Landmine Press"}}],
            "log": [workout("w1", "2026-03-02T01:00:00Z", "", [group("mine", [[cell("WEIGHT", 20), cell("REPS", 8)]])])],
        }}])
        found = strong.workouts(strong.sync(SLUG), SLUG)
        self.assertEqual(found[0]["exercises"][0]["exercise"], "Landmine Press")

    def test_fresh_snapshot_is_not_synced_again(self):
        fake = self.connect([{"_embedded": {}}])
        strong.ensure_fresh(SLUG)
        strong.ensure_fresh(SLUG)
        syncs = [c for c in fake.calls if "/api/users/" in c[1]]
        self.assertEqual(len(syncs), 1)

    def test_failed_sync_falls_back_to_the_cache(self):
        self.connect([{"_embedded": {"log": [workout("w1", "2026-03-09T01:00:00Z", "", [SQUAT])]}}])
        snapshot = strong.sync(SLUG)
        snapshot["syncedAt"] = 0
        strong._write_json(strong._snapshot_path(SLUG), snapshot)

        def offline(*args, **kwargs):
            raise strong.StrongError("Could not reach Strong (URLError).")
        with patch.object(strong, "_request", offline):
            result = strong.query(SLUG, {}, TODAY)
        self.assertIn("last sync", result["warning"])
        self.assertEqual(result["workouts_in_range"], 1)


class LiftLogTests(StrongTestCase):
    def setUp(self) -> None:
        super().setUp()
        p = patch.object(ledger, "today_iso", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)

    def chat_lift(self, date: str, exercise: str, load: float, reps: list[int]) -> None:
        ledger.add_lift(SLUG, date=date, exercise=exercise, load=load, unit="kg", reps=reps, src="chat:x")

    def test_sync_replaces_chat_lifts_with_strong_and_keeps_a_backup(self):
        self.chat_lift("2026-03-01", "bench press", 70, [8, 8])
        self.chat_lift("2026-03-09", "bench press", 80, [4])
        self.chat_lift(TODAY, "squat", 100, [5, 5])  # today's workout, not uploaded yet
        self.connect([{"_embedded": {"log": [
            workout("w1", "2026-03-02T01:00:00Z", "2026-03-02T02:00:00Z", [BENCH]),
            workout("w2", "2026-03-09T01:00:00Z", "2026-03-09T02:00:00Z", [BENCH, SQUAT]),
        ]}}])
        strong.sync(SLUG)
        rows = ledger.read_log(SLUG, ledger.LIFTS)
        got = sorted((r["date"], r["exercise"], r["load"], r["reps"], r["src"].split(":")[0]) for r in rows)
        self.assertEqual(got, [
            ("2026-03-02", "bench press", 80, [5], "strong"),
            ("2026-03-02", "bench press", 85, [3], "strong"),
            ("2026-03-09", "bench press", 80, [5], "strong"),
            ("2026-03-09", "bench press", 85, [3], "strong"),
            ("2026-03-09", "squat", 100, [5], "strong"),
            (TODAY, "squat", 100, [5, 5], "chat"),
        ])
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        backup = strong.strong_dir(SLUG) / strong.LIFT_BACKUP
        self.assertEqual(len(backup.read_text().splitlines()), 3)
        self.assertEqual(ledger.best_set(rows, "bench press")["load"], 85)

    def test_finished_workout_replaces_todays_chat_sets(self):
        self.chat_lift(TODAY, "squat", 100, [5, 5])
        self.connect([{"_embedded": {"log": [
            workout("w1", "2026-03-10T01:00:00Z", "2026-03-10T02:00:00Z", [SQUAT]),
        ]}}])
        strong.sync(SLUG)
        rows = ledger.read_log(SLUG, ledger.LIFTS)
        self.assertEqual([(r["date"], r["reps"], r["src"]) for r in rows], [(TODAY, [5], "strong")])

    def test_empty_strong_leaves_the_log_alone(self):
        self.chat_lift("2026-03-01", "bench press", 70, [8])
        self.connect([{"_embedded": {}}])
        strong.sync(SLUG)
        self.assertEqual(len(ledger.read_log(SLUG, ledger.LIFTS)), 1)
        self.assertFalse((strong.strong_dir(SLUG) / strong.LIFT_BACKUP).exists())


class ToolTests(StrongTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect([{"_embedded": {"log": [
            workout("w1", "2026-01-05T01:00:00Z", "", [BENCH]),
            workout("w2", "2026-03-02T01:00:00Z", "", [BENCH, SQUAT]),
            workout("w3", "2026-03-09T01:00:00Z", "", [SQUAT]),
        ]}}])

    def test_default_range_is_the_last_two_weeks_newest_first(self):
        result = strong.query(SLUG, {}, TODAY)
        self.assertEqual([w["date"] for w in result["workouts"]], ["2026-03-09", "2026-03-02"])
        self.assertEqual(result["last_workout"], "2026-03-09")

    def test_exercise_filter_gives_volume_and_best(self):
        result = strong.query(SLUG, {"exercise": "bench", "start": "2026-01-01"}, TODAY)
        self.assertEqual([s["date"] for s in result["sessions"]], ["2026-03-02", "2026-01-05"])
        self.assertEqual(result["sessions"][0]["volume_kg"], 655)
        self.assertEqual(result["best_e1rm"]["e1rm_kg"], 93.5)  # 85 x 3

    def test_unknown_exercise_lists_names(self):
        result = strong.query(SLUG, {"exercise": "deadlift", "start": "2026-01-01"}, TODAY)
        self.assertIn("Bench Press (Barbell)", result["all_exercise_names"])

    def test_run_tool_returns_json(self):
        import asyncio
        text = asyncio.run(strong.run_tool(SLUG, json.dumps({"exercise": "squat"}), TODAY))
        self.assertEqual(len(json.loads(text)["sessions"]), 2)
        self.assertIn("error", json.loads(asyncio.run(strong.run_tool(SLUG, "[1]", TODAY))))


if __name__ == "__main__":
    unittest.main()
