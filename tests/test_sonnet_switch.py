"""Claude Sonnet 5.5 as the chat model: busy hosts fall back, the prompt is
cached, and photos are taken at a moderate size."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import llm  # noqa: E402

AZURE_PEAK = {"error": {"message": "The system is currently experiencing high demand and cannot process "
                                   "your request. Your request exceeds the maximum usage size allowed "
                                   "during peak load."}}
GPT, CLAUDE = "openai/gpt-6.1-sol", "anthropic/claude-sonnet-5.5"


def _client_for(handler):
    transport = httpx.MockTransport(handler)
    return lambda timeout: httpx.AsyncClient(transport=transport, timeout=timeout)


def _sse(*chunks: dict) -> bytes:
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


class DefaultsTests(unittest.TestCase):
    def test_sonnet_is_the_chat_and_photo_model_and_falls_back_to_gpt(self) -> None:
        self.assertEqual(config.DEFAULT_MODEL, CLAUDE)
        self.assertEqual(config.VISION_MODEL, CLAUDE)
        self.assertEqual(config.RATE_LIMIT_FALLBACK[CLAUDE], GPT)
        self.assertEqual(config.RATE_LIMIT_FALLBACK[GPT], CLAUDE)

    def test_claude_gets_a_reasoning_effort(self) -> None:
        body = llm._build_request_body([], CLAUDE, False)
        self.assertEqual(body["reasoning"], {"effort": config.ANTHROPIC_REASONING_EFFORT})
        self.assertEqual(llm._build_request_body([], CLAUDE, False, "low")["reasoning"], {"effort": "low"})


class BusyFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_502_moves_the_request_to_the_fallback(self) -> None:
        models = []

        def handler(request: httpx.Request) -> httpx.Response:
            model = json.loads(request.content)["model"]
            models.append(model)
            if model == GPT:
                return httpx.Response(502, json=AZURE_PEAK)
            return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

        meta: dict = {}
        with patch.object(llm, "_httpx_client", _client_for(handler)):
            self.assertEqual(await llm.chat([], model=GPT, response_meta=meta), "hi")
        self.assertEqual(models, [GPT, CLAUDE])
        self.assertEqual(meta["fallback_used"], (GPT, CLAUDE))

    async def test_a_streamed_503_moves_the_request_to_the_fallback(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["model"] == CLAUDE:
                return httpx.Response(503, json={"error": {"message": "no capacity"}})
            return httpx.Response(200, content=_sse({"choices": [{"delta": {"content": "hello"}}]}))

        meta: dict = {}
        with patch.object(llm, "_httpx_client", _client_for(handler)):
            got = [d async for d in llm.chat_stream([], model=CLAUDE, response_meta=meta)]
        self.assertEqual(got, [("content", "hello")])
        self.assertEqual(meta["fallback_used"], (CLAUDE, GPT))

    async def test_a_400_is_not_a_reason_to_fall_back(self) -> None:
        models = []

        def handler(request: httpx.Request) -> httpx.Response:
            models.append(json.loads(request.content)["model"])
            return httpx.Response(400, json={"error": {"message": "invalid image"}})

        with patch.object(llm, "_httpx_client", _client_for(handler)):
            with self.assertRaises(httpx.HTTPStatusError):
                await llm.chat([], model=CLAUDE)
        self.assertEqual(models, [CLAUDE])


class CacheTests(unittest.TestCase):
    MESSAGES = [
        {"role": "system", "content": "instructions and cards"},
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": [
            {"type": "text", "text": "what is on this plate?"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
        ]},
    ]

    def test_claude_marks_the_system_prompt_and_the_newest_user_message(self) -> None:
        sent = llm._build_request_body(self.MESSAGES, CLAUDE, False)["messages"]
        mark = {"type": "ephemeral"}
        self.assertEqual(sent[0]["content"], [{"type": "text", "text": "instructions and cards", "cache_control": mark}])
        self.assertEqual(sent[1]["content"], "earlier")
        self.assertEqual(sent[3]["content"][0]["cache_control"], mark)
        self.assertNotIn("cache_control", sent[3]["content"][1])
        # The history itself is not changed.
        self.assertEqual(self.MESSAGES[0]["content"], "instructions and cards")

    def test_other_models_get_no_marks(self) -> None:
        sent = llm._build_request_body(self.MESSAGES, GPT, False)["messages"]
        self.assertEqual(sent, self.MESSAGES)


class PhotoSizeTests(unittest.TestCase):
    def test_takes_the_largest_copy_that_fits(self) -> None:
        import bot

        sizes = [SimpleNamespace(width=w, height=h, file_id=f"{w}") for w, h in
                 [(90, 68), (320, 240), (800, 600), (1280, 960), (2560, 1920)]]
        with patch.object(config, "MAX_PHOTO_SIDE", 1600):
            self.assertEqual(bot._photo_size(sizes).file_id, "1280")
        with patch.object(config, "MAX_PHOTO_SIDE", 50):
            self.assertEqual(bot._photo_size(sizes).file_id, "90")


if __name__ == "__main__":
    unittest.main()
