from __future__ import annotations

import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Callable

import httpx

import config

log = logging.getLogger(__name__)

if config.OPENROUTER_HTTP_PROXY:
    log.info("OpenRouter client using HTTP proxy")


def _httpx_client(timeout: float) -> httpx.AsyncClient:
    kwargs: dict = {"timeout": timeout}
    if config.OPENROUTER_HTTP_PROXY:
        kwargs["proxy"] = config.OPENROUTER_HTTP_PROXY
    return httpx.AsyncClient(**kwargs)


def _assistant_content_to_text(content: object) -> str:
    """Normalize OpenRouter/OpenAI message.content (str or multimodal parts) to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)


def reasoning_effort(model: str) -> str | None:
    """Reasoning effort sent for this model, or None to use the provider default."""
    if model.startswith("openai/gpt-6"):
        return config.OPENAI_REASONING_EFFORT
    if model.startswith("anthropic/"):
        return config.ANTHROPIC_REASONING_EFFORT
    if model.startswith("z-ai/glm-"):
        return "max"
    if model.startswith("google/"):
        return "medium"
    return None


def _reasoning_for_model(model: str) -> dict | None:
    effort = reasoning_effort(model)
    return {"effort": effort} if effort else None


# What each OpenRouter model reads (text, image, file, ...), loaded at startup
# by load_model_inputs(). A model missing here is assumed to read images.
_model_inputs: dict[str, frozenset[str]] = {}


async def load_model_inputs() -> None:
    """Learn which models read images, so text-only ones get a note instead."""
    try:
        async with _httpx_client(30) as client:
            resp = await client.get(config.OPENROUTER_MODELS_URL)
            resp.raise_for_status()
            models = resp.json()["data"]
        for m in models:
            inputs = (m.get("architecture") or {}).get("input_modalities") or ()
            _model_inputs[m["id"]] = frozenset(inputs)
        log.info("Loaded the input types of %d OpenRouter models", len(models))
    except Exception:
        log.exception("Could not load what OpenRouter models read; assuming all read images")


def reads_images(model: str) -> bool:
    inputs = _model_inputs.get(model) or _model_inputs.get(model.split(":", 1)[0])
    return not inputs or "image" in inputs


def _without_images(messages: list[dict]) -> list[dict]:
    """A copy of the messages with each image swapped for a note, for text-only models."""
    note = {"type": "text", "text": "[An image was attached here, but this model cannot see images.]"}
    out = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            message = {**message, "content": [
                note if isinstance(p, dict) and p.get("type") == "image_url" else p
                for p in content
            ]}
        out.append(message)
    return out


_CACHE_MARK = {"type": "ephemeral"}


def _cache_marked(message: dict) -> dict:
    """A copy of the message whose last text part carries a cache breakpoint."""
    content = message.get("content")
    if isinstance(content, str):
        if not content:
            return message
        return {**message, "content": [{"type": "text", "text": content, "cache_control": _CACHE_MARK}]}
    if isinstance(content, list):
        for i in range(len(content) - 1, -1, -1):
            part = content[i]
            if isinstance(part, dict) and part.get("type") == "text":
                parts = list(content)
                parts[i] = {**part, "cache_control": _CACHE_MARK}
                return {**message, "content": parts}
    return message


def _with_cache_breakpoints(messages: list[dict]) -> list[dict]:
    """Mark the system prompt and the newest user message for Anthropic's prompt cache.

    Claude caches only up to marked points. The system prompt (instructions and
    cards) is the same all conversation, and the newest user message, with its
    live block, ends the prefix that every tool round of this reply resends, so
    those parts are billed at a tenth of the input price once cached.
    """
    out = list(messages)
    for i, message in enumerate(out):
        if message.get("role") == "system":
            out[i] = _cache_marked(message)
            break
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            out[i] = _cache_marked(out[i])
            break
    return out


def _build_request_body(
    messages: list[dict],
    model: str,
    web_search: bool,
    effort: str | None = None,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> dict:
    # The history can hold earlier photos; a fallback or a model picked
    # with /model may not read images.
    messages = messages if reads_images(model) else _without_images(messages)
    if model.startswith("anthropic/"):
        messages = _with_cache_breakpoints(messages)
    body: dict = {
        "model": model,
        "messages": messages,
        "max_tokens": config.MAX_OUTPUT_TOKENS,
        "provider": {"ignore": config.OPENROUTER_IGNORE_PROVIDERS},
    }
    if web_search:
        body["plugins"] = [{"id": "web"}]
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
    if reasoning := _reasoning_for_model(model):
        # `effort` lowers the configured effort for background calls (the
        # memory step) on models that take one; it never adds reasoning.
        body["reasoning"] = {"effort": effort} if effort else reasoning
    if config.OPENAI_VERBOSITY and model.startswith("openai/"):
        body["verbosity"] = config.OPENAI_VERBOSITY
    return body


def _request_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }


def _fallback_for_429(model: str, *, allow_fallback: bool) -> str | None:
    """Return fallback model for 429 rate limit, or None."""
    if not allow_fallback:
        return None
    return config.RATE_LIMIT_FALLBACK.get(model)


# Providers under load sometimes answer with HTTP 200 and an error payload
# instead of a 429, or with a 502 (GPT-6.1 Sol on Azure: "high demand ...
# exceeds the maximum usage size allowed during peak load"). These get the same
# one-time fallback.
_CAPACITY_ERROR_RE = re.compile(r"high demand|maximum usage size|overloaded|over capacity", re.I)
# HTTP codes that mean "busy or unreachable now", not "this request is wrong".
_BUSY_STATUSES = frozenset({429, 502, 503, 529})


def is_capacity_error(message: str) -> bool:
    return bool(_CAPACITY_ERROR_RE.search(message or ""))


def is_busy_response(status_code: int, text: str) -> bool:
    """Whether an error response should move the request to the fallback model."""
    return status_code in _BUSY_STATUSES or is_capacity_error(text)


async def _chat_once(
    messages: list[dict],
    state: dict,
    *,
    web_search: bool,
    response_meta: dict | None,
    allow_fallback: bool,
    timeout_seconds: float,
    reasoning_effort_override: str | None,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> dict:
    """One request; returns the assistant message dict.

    `state` holds "model" and "fell_back" so a fallback sticks for the
    remaining rounds of a tool-call exchange.
    """
    headers = _request_headers()
    requested_model = state.setdefault("requested", state["model"])

    async with _httpx_client(timeout_seconds) as client:
        while True:
            current_model = state["model"]
            body = _build_request_body(
                messages, current_model, web_search, reasoning_effort_override, tools, tool_choice
            )
            resp = await client.post(config.OPENROUTER_BASE_URL, json=body, headers=headers)
            if resp.is_error:
                log.error(
                    "OpenRouter %s for model=%s: %s",
                    resp.status_code,
                    current_model,
                    resp.text,
                )
                if (
                    is_busy_response(resp.status_code, resp.text)
                    and not state.get("fell_back")
                    and (fallback := _fallback_for_429(current_model, allow_fallback=allow_fallback))
                ):
                    log.warning(
                        "HTTP %s on %s, retrying with %s",
                        resp.status_code,
                        current_model,
                        fallback,
                    )
                    if response_meta is not None:
                        response_meta["fallback_used"] = (requested_model, fallback)
                    state["model"] = fallback
                    state["fell_back"] = True
                    continue
                if resp.status_code == 404 and tools and _no_tool_support(resp.text):
                    log.warning("%s does not take tools; retrying without them", current_model)
                    tools = None
                    state["tools_dropped"] = True
                    continue
                resp.raise_for_status()
            data = resp.json()
            try:
                # OpenAI-style response (what we normally expect from OpenRouter).
                message = data["choices"][0]["message"]
                if not isinstance(message, dict):
                    raise TypeError("message is not an object")
                return message
            except (KeyError, IndexError, TypeError) as e:
                # Providers sometimes return a success HTTP code but an error-shaped JSON
                # that doesn't include `choices` (which would otherwise raise KeyError).
                if isinstance(data, dict):
                    if "error" in data:
                        err = data.get("error") or {}
                        if isinstance(err, dict):
                            msg = (
                                err.get("message")
                                or err.get("type")
                                or err.get("code")
                                or "unknown provider error"
                            )
                        else:
                            msg = str(err)
                        log.error(
                            "OpenRouter error payload for model=%s: %s",
                            current_model,
                            msg,
                        )
                        if is_capacity_error(msg) and not state.get("fell_back") and (
                            fallback := _fallback_for_429(current_model, allow_fallback=allow_fallback)
                        ):
                            log.warning(
                                "Provider at capacity on %s, retrying with %s",
                                current_model,
                                fallback,
                            )
                            if response_meta is not None:
                                response_meta["fallback_used"] = (requested_model, fallback)
                            state["model"] = fallback
                            state["fell_back"] = True
                            continue
                        raise RuntimeError(f"OpenRouter error: {msg}") from e
                    log.error(
                        "OpenRouter response missing choices for model=%s. keys=%s body_preview=%s",
                        current_model,
                        list(data.keys()),
                        resp.text[:500] if resp.text else "",
                    )
                else:
                    log.error(
                        "OpenRouter response not a JSON object for model=%s: type=%s body_preview=%s",
                        current_model,
                        type(data).__name__,
                        resp.text[:500] if resp.text else "",
                    )
                raise RuntimeError(
                    "OpenRouter response missing 'choices' (unexpected format)"
                ) from e




# A tool runner takes the tool name and its raw JSON arguments and returns the
# result text. Tool-call rounds per reply are capped; the last round is asked
# to answer with what it has.
ToolRunner = Callable[[str, str], str]
MAX_TOOL_ROUNDS = 6


def _no_tool_support(error_text: str) -> bool:
    return bool(re.search(r"tool", error_text or "", re.I))


async def _run_tool(run_tool: ToolRunner, call: dict) -> str:
    function = call.get("function") or {}
    name = function.get("name") or ""
    try:
        result = run_tool(name, function.get("arguments") or "{}")
        if inspect.isawaitable(result):
            result = await result
        return str(result)
    except Exception as exc:  # a broken tool must not end the reply
        log.exception("Tool %s failed", name)
        return json.dumps({"error": f"tool failed: {type(exc).__name__}"})


def _tool_round_message(content: str, tool_calls: list[dict], reasoning_details: list | None) -> dict:
    """The assistant turn that asked for tools, as sent back to the model."""
    message: dict = {"role": "assistant", "content": content or None, "tool_calls": tool_calls}
    if reasoning_details:
        # Some providers need their reasoning back to continue after a tool call.
        message["reasoning_details"] = reasoning_details
    return message


def _tool_args(tools: list[dict] | None, run_tool: ToolRunner | None, rounds: int) -> tuple[list[dict] | None, str | None]:
    """Tools and tool_choice for the next round."""
    if not tools or run_tool is None:
        return None, None
    # Tools stay defined after the cap, since the history now holds tool calls.
    return tools, ("none" if rounds >= MAX_TOOL_ROUNDS else None)


async def chat(
    messages: list[dict],
    model: str = config.DEFAULT_MODEL,
    web_search: bool = False,
    response_meta: dict | None = None,
    allow_fallback: bool = True,
    timeout_seconds: float = 120.0,
    reasoning_effort_override: str | None = None,
    tools: list[dict] | None = None,
    run_tool: ToolRunner | None = None,
) -> str:
    """Send messages to OpenRouter and return the assistant's reply text.
    If response_meta is provided and a 429 fallback was used, sets
    response_meta["fallback_used"] = (original_model, fallback_model).
    `timeout_seconds` controls the per-request httpx timeout (default 120s;
    bumped to ~300s for the structured memory writer where Gemini Pro can
    take longer when reasoning is medium/high).
    With `tools` and `run_tool`, tool calls are run and their results sent
    back until the model answers in text.
    """
    state: dict = {"model": model}
    messages = list(messages)
    rounds = 0
    while True:
        round_tools, choice = _tool_args(tools, run_tool, rounds)
        if state.get("tools_dropped"):
            round_tools, choice = None, None
        message = await _chat_once(
            messages,
            state,
            web_search=web_search,
            response_meta=response_meta,
            allow_fallback=allow_fallback,
            timeout_seconds=timeout_seconds,
            reasoning_effort_override=reasoning_effort_override,
            tools=round_tools,
            tool_choice=choice,
        )
        text = _assistant_content_to_text(message.get("content"))
        calls = message.get("tool_calls") or []
        if not calls or not round_tools or choice == "none":
            return text
        messages.append(_tool_round_message(text, calls, message.get("reasoning_details")))
        for call in calls:
            messages.append(
                {"role": "tool", "tool_call_id": call.get("id"), "content": await _run_tool(run_tool, call)}
            )
        rounds += 1


async def get_openrouter_credits() -> dict:
    """
    Query OpenRouter account credits.
    """
    headers = {
        "Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    async with _httpx_client(30) as client:
        resp = await client.get(config.OPENROUTER_CREDITS_URL, headers=headers)
        if resp.is_error:
            log.error(
                "OpenRouter credits %s: %s",
                resp.status_code,
                resp.text[:500] if resp.text else "",
            )
            resp.raise_for_status()
        data = resp.json()
        credits = (data.get("data") or {})
        return {
            "total_credits": credits.get("total_credits"),
            "total_usage": credits.get("total_usage"),
            "raw": data,
        }


async def get_openrouter_key_info() -> dict:
    """
    Query OpenRouter key-scoped usage for the current API key.

    This endpoint is scoped to the exact bearer key used in Authorization.
    """
    headers = {
        "Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    async with _httpx_client(30) as client:
        resp = await client.get(config.OPENROUTER_KEY_INFO_URL, headers=headers)
        if resp.is_error:
            log.error(
                "OpenRouter key info %s: %s",
                resp.status_code,
                resp.text[:500] if resp.text else "",
            )
            resp.raise_for_status()
        data = resp.json()
        payload = data.get("data") or {}
        return {
            "label": payload.get("label"),
            "usage": payload.get("usage"),
            "usage_daily": payload.get("usage_daily"),
            "usage_weekly": payload.get("usage_weekly"),
            "usage_monthly": payload.get("usage_monthly"),
            "limit": payload.get("limit"),
            "limit_reset": payload.get("limit_reset"),
            "limit_remaining": payload.get("limit_remaining"),
            "is_free_tier": payload.get("is_free_tier"),
            "is_management_key": payload.get("is_management_key"),
            "raw": data,
        }


def _merge_reasoning_details(merged: list[dict], chunk: list) -> None:
    """Fold streamed reasoning_details pieces into whole entries by index."""
    for piece in chunk:
        if not isinstance(piece, dict):
            continue
        index = piece.get("index")
        target = next((m for m in merged if index is not None and m.get("index") == index
                       and m.get("type") == piece.get("type")), None)
        if target is None:
            merged.append(dict(piece))
            continue
        for key, value in piece.items():
            if key in ("text", "summary", "data") and isinstance(value, str) and isinstance(target.get(key), str):
                target[key] += value
            elif key not in target or target[key] in (None, ""):
                target[key] = value


def _merge_tool_call_deltas(calls: dict[int, dict], deltas: list) -> None:
    """Tool calls stream as fragments keyed by index; join them."""
    for piece in deltas:
        if not isinstance(piece, dict):
            continue
        index = piece.get("index", len(calls))
        call = calls.setdefault(index, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
        if piece.get("id"):
            call["id"] = piece["id"]
        function = piece.get("function") or {}
        if function.get("name"):
            call["function"]["name"] += function["name"]
        if function.get("arguments"):
            call["function"]["arguments"] += function["arguments"]


async def _chat_stream_attempt(
    messages: list[dict],
    model: str,
    web_search: bool,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> AsyncIterator[tuple[str, object]]:
    """Single attempt at streaming; may raise httpx.HTTPStatusError on 429.
    Yields ("reasoning", text) and ("content", text) deltas, then one
    ("_end", {"tool_calls": [...], "reasoning_details": [...]}) when the
    stream finishes.
    """
    body = _build_request_body(messages, model, web_search, tools=tools, tool_choice=tool_choice)
    body["stream"] = True
    headers = _request_headers()
    tool_calls: dict[int, dict] = {}
    reasoning_details: list[dict] = []

    async with _httpx_client(120) as client:
        async with client.stream(
            "POST", config.OPENROUTER_BASE_URL, json=body, headers=headers
        ) as resp:
            if resp.is_error:
                error_text = await resp.aread()
                error_text_decoded = error_text.decode(errors="replace")
                log.error(
                    "OpenRouter stream %s for model=%s: %s",
                    resp.status_code,
                    model,
                    error_text_decoded,
                )
                resp.raise_for_status()

            async for line in resp.aiter_lines():
                if not line:
                    continue
                if line.startswith(":"):
                    continue
                if not line.startswith("data: "):
                    continue

                payload = line[6:].strip()
                if not payload:
                    continue
                if payload == "[DONE]":
                    break

                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue

                if "error" in chunk:
                    message = chunk["error"].get("message", "unknown stream error")
                    raise RuntimeError(f"OpenRouter stream error: {message}")

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                if delta.get("tool_calls"):
                    _merge_tool_call_deltas(tool_calls, delta["tool_calls"])
                if isinstance(delta.get("reasoning_details"), list):
                    _merge_reasoning_details(reasoning_details, delta["reasoning_details"])
                # OpenRouter puts readable reasoning (OpenAI sends summaries) in
                # `reasoning`; `reasoning_details` repeats it plus encrypted parts.
                reasoning = delta.get("reasoning")
                if reasoning and isinstance(reasoning, str):
                    yield ("reasoning", reasoning)
                content = delta.get("content")
                if not content:
                    continue
                if isinstance(content, str):
                    yield ("content", content)
                elif isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "text":
                            continue
                        text = block.get("text")
                        if text:
                            yield ("content", text)

    calls = []
    for index in sorted(tool_calls):
        call = tool_calls[index]
        if not call["function"]["name"]:
            continue
        call["id"] = call["id"] or f"call_{index}"
        calls.append(call)
    yield ("_end", {"tool_calls": calls, "reasoning_details": reasoning_details})


def _error_text(response: httpx.Response) -> str:
    try:
        return response.text
    except httpx.ResponseNotRead:
        return ""


async def _chat_stream_round(
    messages: list[dict],
    state: dict,
    web_search: bool,
    response_meta: dict | None,
    allow_fallback: bool,
    tools: list[dict] | None,
    tool_choice: str | None,
) -> AsyncIterator[tuple[str, object]]:
    """One streamed request, retried once on a fallback model (429 or capacity)
    or without tools when the model takes none, if nothing was yielded yet."""
    requested_model = state.setdefault("requested", state["model"])
    while True:
        yielded = False
        current_model = state["model"]
        try:
            async for delta in _chat_stream_attempt(
                messages, current_model, web_search, tools, tool_choice
            ):
                if delta[0] != "_end":
                    yielded = True
                yield delta
            return
        except RuntimeError as e:
            if (
                not yielded
                and not state.get("fell_back")
                and is_capacity_error(str(e))
                and (fallback := _fallback_for_429(current_model, allow_fallback=allow_fallback))
            ):
                log.warning(
                    "Provider at capacity on %s, retrying stream with %s",
                    current_model,
                    fallback,
                )
                if response_meta is not None:
                    response_meta["fallback_used"] = (requested_model, fallback)
                state["model"] = fallback
                state["fell_back"] = True
            else:
                raise
        except httpx.HTTPStatusError as e:
            if (
                not yielded
                and is_busy_response(e.response.status_code, _error_text(e.response))
                and not state.get("fell_back")
                and (fallback := _fallback_for_429(current_model, allow_fallback=allow_fallback))
            ):
                log.warning(
                    "HTTP %s on %s, retrying stream with %s",
                    e.response.status_code,
                    current_model,
                    fallback,
                )
                if response_meta is not None:
                    response_meta["fallback_used"] = (requested_model, fallback)
                state["model"] = fallback
                state["fell_back"] = True
            elif e.response.status_code == 404 and tools and not yielded:
                # OpenRouter answers 404 when no endpoint of the model takes tools.
                log.warning("%s rejected the request with tools; retrying without them", current_model)
                tools, tool_choice = None, None
                state["tools_dropped"] = True
            else:
                raise


async def chat_stream(
    messages: list[dict],
    model: str = config.DEFAULT_MODEL,
    web_search: bool = False,
    response_meta: dict | None = None,
    allow_fallback: bool = True,
    tools: list[dict] | None = None,
    run_tool: ToolRunner | None = None,
) -> AsyncIterator[tuple[str, str]]:
    """Stream (kind, text) deltas from OpenRouter chat completions SSE endpoint.

    Kinds: "reasoning" and "content"; with `tools` and `run_tool` also
    "tool" (the name of a tool about to run) and "reset" (the content
    streamed so far preceded a tool call and is not part of the answer).
    On 429 rate limit, retries once with the configured fallback model.
    If response_meta is provided and fallback was used, sets
    response_meta["fallback_used"] = (original_model, fallback_model).
    """
    state: dict = {"model": model}
    messages = list(messages)
    rounds = 0
    while True:
        round_tools, choice = _tool_args(tools, run_tool, rounds)
        if state.get("tools_dropped"):
            round_tools, choice = None, None
        end: dict = {}
        content: list[str] = []
        async for kind, delta in _chat_stream_round(
            messages, state, web_search, response_meta, allow_fallback, round_tools, choice
        ):
            if kind == "_end":
                end = delta  # type: ignore[assignment]
                continue
            if kind == "content":
                content.append(delta)  # type: ignore[arg-type]
            yield (kind, delta)  # type: ignore[misc]
        calls = end.get("tool_calls") or []
        if not calls or not round_tools or choice == "none" or state.get("tools_dropped"):
            return
        if content:
            yield ("reset", "")
        messages.append(_tool_round_message("".join(content), calls, end.get("reasoning_details")))
        for call in calls:
            yield ("tool", call["function"]["name"])
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": await _run_tool(run_tool, call)}
            )
        rounds += 1


async def extract_memories(
    user_message: str,
    assistant_response: str,
    existing_memory: str,
) -> str | None:
    """Ask a cheap model to extract new facts from an exchange.

    Returns a markdown bullet list of new facts, or None if nothing new.
    """
    prompt = (
        "Memory mode: conservative with correct attribution.\n\n"
        "Extract new memories worth remembering from this exchange.\n"
        "You must save BOTH:\n"
        "1) USER-stated facts (what the user reports/does/decides) as USER items.\n"
        "2) ASSISTANT recommendations as ASSISTANT advice items.\n\n"
        "Critical rules (must follow):\n"
        "- Never convert ASSISTANT advice into USER decisions.\n"
        "- Never use USER-decision language for ASSISTANT items (do not write 'adopted/decided/user decided' for assistant advice).\n"
        "- USER item is allowed only if the USER explicitly reports it in first person (state/symptom/event/preference/plan) OR explicitly commits/action-requests.\n"
        "  Accept phrases like: 'My X feels...', 'I’m experiencing...', 'I feel...', 'I have...', 'I did...', 'I decided...', 'I will...', 'I stopped...', 'I’m going to...'.\n"
        "- ASSISTANT item is allowed only if the ASSISTANT is recommending/suggesting/advising something; always label it as assistant advice.\n"
        "- If attribution is unclear or the user did not confirm adoption, omit the USER decision and keep only the ASSISTANT advice (if any).\n"
        "- If something happened once, record it as a one-time event (with date if present), not as an ongoing habit.\n"
        "- Do NOT generalize from a single event by using words like 'typically', 'usually', 'often', 'regularly' unless clearly supported by multiple entries.\n"
        "- Do not repeat known facts.\n\n"
        "Output format:\n"
        "- Return ONLY a markdown bullet list of new items, or \"NONE\" if nothing new.\n"
        "- Each bullet must start with either 'USER:' or 'ASSISTANT:'\n"
        "- Keep each bullet concise.\n\n"
        f"Known facts:\n{existing_memory or '(none yet)'}\n\n"
        f"Exchange:\nUser: {user_message}\nAssistant: {assistant_response}"
    )

    result = await chat(
        messages=[{"role": "user", "content": prompt}],
        model=config.EXTRACTION_MODEL,
    )

    stripped = result.strip()
    if stripped.upper() == "NONE" or not stripped:
        return None
    return stripped


async def propose_memory_ops(
    *,
    user_message: str,
    assistant_response: str,
    current_snapshot: str,
    active_issues: str,
    active_plans: str,
    recent_memory_visible: str,
    timestamp_iso: str,
    model: str,
    writer_context: str = "a long-term Telegram coach",
) -> str:
    """Ask the writer model to propose strict JSON memory operations.

    Returns the raw model text. The caller is responsible for validating it
    via `memory_ops.validate(...)` — this function never mutates files.

    Input deliberately excludes the full memory file: the validation dry
    run showed that giving the writer huge context bloats cost and biases
    it toward unsafe long-term plans. The answering model still receives
    full curated memory; only the writer is kept narrow.
    """
    schema_block = (
        "Allowed operations (return JSON object {\"ops\": [...]}; an empty list or"
        " a single {\"op\":\"noop\"} both mean nothing worth saving):\n"
        "- noop: nothing worth saving.\n"
        "- add_recent_note: ephemeral facts useful today or this week only.\n"
        "- add_measurement: dated numeric/semi-numeric observation (weight, sleep,"
        " calories, protein, pain level, waist, workout result).\n"
        "- add_current_fact: explicit current state, goal, constraint, injury,"
        " routine, supplement, or durable preference stated by the user.\n"
        "- add_event: meaningful dated event or milestone.\n"
        "- add_plan: concrete assistant recommendation/protocol/plan.\n"
        "- mark_adopted: user explicitly says they followed/adopted a previous plan."
        " Provide target_ref quoting the existing plan text.\n"
        "- supersede: user explicitly corrects or overrides a prior current state or"
        " plan. Provide target_ref quoting the old item.\n"
    )

    required_fields = (
        "Required fields for every non-noop op:\n"
        "- op\n"
        "- source: \"user\" or \"assistant\"\n"
        "- date: YYYY-MM-DD if known, otherwise null\n"
        "- summary: ONE atomic claim, max ~280 chars; do not bundle several facts\n"
        "- evidence_quote: EXACT substring from the claimed source text\n"
        "- retention: \"recent\", \"long_term\", or \"historical\"\n"
        "- category: one of profile, goal, weight, sleep, nutrition, workout,"
        " injury, pain, supplement, skin, measurement, mental_health, preference,"
        " logistics, habit, rationale, milestone\n"
        "Optional: value, unit, ttl_days (2|7|14|30), status"
        " (proposed|active|adopted|superseded), target_ref."
    )

    rules = (
        "Strict rules (the host will reject violations):\n"
        "- source=\"user\" requires evidence_quote to be an exact substring of the USER MESSAGE.\n"
        "- source=\"assistant\" requires evidence_quote to be an exact substring of the ASSISTANT REPLY.\n"
        "- Never produce add_current_fact, mark_adopted, or supersede with source=assistant.\n"
        "- Each op is ATOMIC: one claim per op. Split bundled facts into separate ops.\n"
        "- Assistant plans for \"today/tonight/this evening/right now/this session\""
        " are recent (ttl_days=2 or 7). Long-term plans are reserved for durable"
        " rules/protocols (crisis protocol, injury safety rule, recurring supplement"
        " protocol, exercise substitution rule, user-requested durable guidance).\n"
        "- Exact meal items, restaurant/menu browsing, transient location/logistics"
        " are recent. Daily totals and measurements are long-term.\n"
        "- Do NOT save generic explanations or pep talk.\n"
        "- Do NOT infer facts that are not explicitly stated.\n"
        "- If you are uncertain, choose noop or recent over long_term.\n"
        f"- Return at most {5} non-noop operations."
    )

    prompt = (
        f"You are the structured memory writer for {writer_context}.\n"
        "Decide what (if anything) is worth saving from one user/assistant exchange.\n"
        "Return JSON ONLY in the form {\"ops\": [...]}; no prose, no fences.\n\n"
        f"Current timestamp ({config.MEMORY_TIMEZONE_LABEL}): {timestamp_iso}\n\n"
        f"{schema_block}\n"
        f"{required_fields}\n\n"
        f"{rules}\n\n"
        "Existing memory excerpts (treat as authoritative; avoid duplicating):\n"
        "=== Current Snapshot ===\n"
        f"{current_snapshot.strip() or '(empty)'}\n"
        "=== Active Issues ===\n"
        f"{active_issues.strip() or '(empty)'}\n"
        "=== Active Plans ===\n"
        f"{active_plans.strip() or '(empty)'}\n"
        "=== Non-expired Recent Notes ===\n"
        f"{recent_memory_visible.strip() or '(empty)'}\n\n"
        "USER MESSAGE:\n"
        f"{user_message}\n\n"
        "ASSISTANT REPLY:\n"
        f"{assistant_response}\n"
    )

    return await chat(
        messages=[{"role": "user", "content": prompt}],
        model=model,
        allow_fallback=False,
        # Gemini Pro with medium reasoning can take 60-180s on the
        # occasional turn; give it real headroom for the writer path.
        timeout_seconds=300.0,
    )
