"""Second reading of a memory before it is saved: does its quote say so?

Code checks that the quoted evidence really is in the message. A real quote
can still be about something else ("I slept 5 hours" as evidence for "stopped
taking creatine"), and code cannot tell. So the model reads every change once
more, next to its quote, in a call of its own, and only what that reading
confirms is saved. When the reading fails, nothing is saved.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import config
import llm
import memory_ops

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Claim:
    """A change waiting to be saved."""

    change: dict  # what would be saved
    source: str  # whose words the quote is: "user" or "assistant"
    quote: str
    saved: str = ""  # what is already saved that the change edits or builds on


def build_prompt(claims: list[Claim], *, user: str, assistant: str, has_attachment: bool = False) -> str:
    blocks = []
    for n, claim in enumerate(claims, 1):
        who = "the user" if claim.source == "user" else "the coach"
        block = f"{n}. {json.dumps(claim.change, ensure_ascii=False)}\n   Quote from {who}: {json.dumps(claim.quote, ensure_ascii=False)}"
        if claim.saved:
            block += f"\n   Already saved: {claim.saved}"
        blocks.append(block)
    attachment = (
        "The user also sent a photo or a file, which you cannot see; what the coach says it shows counts as shown.\n\n"
        if has_attachment else ""
    )
    return f"""A coach's memory is about to save the changes below. Each rests on a quote from the exchange. Say for each change whether its quote supports it.

The quote supports the change when, read where it stands in the exchange, it says that this happened, is so, was advised or was agreed to. Amounts, dates, names and other details may come from the rest of the exchange or from what is already saved, as long as nothing said contradicts them.

The quote does not support the change when it is about something else, or when the change:
- says more than was said, however likely it sounds;
- takes a plan, a wish, a question or an "if" for something done or decided;
- makes a habit or a lasting fact out of something said to have happened once, or a present one out of the past;
- is about the wrong person, thing, side, time or direction;
- takes the coach's advice for something the user does or agreed to.

{attachment}USER MESSAGE:
{user}

COACH REPLY:
{assistant}

CHANGES:
{chr(10).join(blocks)}

Return JSON only, with one entry for each change: {{"changes": [{{"n": 1, "why": one short sentence, "supported": true or false}}]}}
"""


async def refusals(
    claims: list[Claim], *, user: str, assistant: str, model: str, has_attachment: bool = False
) -> list[str | None]:
    """For each claim, why it must not be saved, or None when its quote supports it."""
    if not claims:
        return []
    try:
        raw = await llm.chat(
            messages=[{"role": "user", "content": build_prompt(
                claims, user=user, assistant=assistant, has_attachment=has_attachment)}],
            model=model,
            allow_fallback=True,
            timeout_seconds=300.0,
            reasoning_effort_override=config.MEMORY_WRITER_EFFORT,
        )
        entries = memory_ops.parse_llm_payload(raw).get("changes")
        if not isinstance(entries, list):
            raise memory_ops.MemoryOpsError("no list 'changes'")
    except Exception as e:  # noqa: BLE001 - never let memory crash the bot
        log.exception("support: the second reading failed")
        return [f"its quote could not be checked: {e}"] * len(claims)
    read = {entry.get("n"): entry for entry in entries if isinstance(entry, dict)}
    return [_refusal(read.get(n)) for n in range(1, len(claims) + 1)]


def _refusal(entry: dict | None) -> str | None:
    if entry is None:
        return "the second reading left it out"
    if entry.get("supported") is True:
        return None
    return f"its quote does not say so: {entry.get('why') or 'no reason given'}"
