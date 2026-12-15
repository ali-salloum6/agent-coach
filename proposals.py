"""Playbook proposals as Telegram cards the user answers with buttons.

The memory step stores each playbook change the coach proposes in
`cards/pending.json` (`memory_v2.add_pending`). The bot sends every proposal
that has no card yet as one message with Accept, Edit and Reject buttons;
this module holds what those buttons do, so the bot only wires them up.

Only the user's own button press, or the wording they send after Edit,
changes the playbook. Every answer is written to the audit log, and a
rejected proposal is kept in `archive/rejected_proposals.jsonl`, so nothing
is lost.
"""

from __future__ import annotations

import html
import json
from typing import Any

import cards
import config
import ledger
import memory_v2
import writer_v2

ACCEPT, EDIT, REJECT = "accept", "edit", "reject"
CALLBACK_PREFIX = "pb"


class ProposalError(ValueError):
    """The answer could not be applied; the message says why, in plain words."""


def callback_data(action: str, pid: str) -> str:
    return f"{CALLBACK_PREFIX}:{action}:{pid}"


def parse_callback(data: str | None) -> tuple[str, str] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX or parts[1] not in (ACCEPT, EDIT, REJECT):
        return None
    return parts[1], parts[2]


def find(slug: str, pid: str) -> dict[str, Any] | None:
    return next((p for p in memory_v2.read_pending(slug) if p["id"] == pid), None)


def unsent(slug: str) -> list[dict[str, Any]]:
    """Waiting proposals that have no card in the chat yet, oldest first."""
    return [p for p in memory_v2.read_pending(slug) if not p.get("card_sent")]


def mark_sent(slug: str, pid: str, message_id: int | None = None) -> None:
    memory_v2.update_pending(slug, pid, card_sent=config.local_now().isoformat(timespec="seconds"),
                             card_message_id=message_id)


def card_html(item: dict[str, Any]) -> str:
    """The card's text, as Telegram HTML."""
    e = html.escape
    old, new = item.get("old"), item.get("new")
    lines = [f"<b>Playbook change {e(item['id'])}</b> · {e(item['section'])} · proposed {e(item['date'])}", ""]
    if old and new:
        lines += [f"<b>Now:</b> {e(old)}", "", f"<b>Proposed:</b> {e(new)}"]
    elif old:
        lines += [f"<b>Remove:</b> {e(old)}"]
    else:
        lines += [f"<b>Add:</b> {e(new or '')}"]
    if item.get("why"):
        lines += ["", f"<b>Why:</b> {e(item['why'])}"]
    return "\n".join(lines)


def _audit(slug: str, item: dict[str, Any], answer: str, **extra: Any) -> None:
    writer_v2._audit(slug, {
        "at": config.local_now().isoformat(timespec="seconds"),
        "source": "telegram_button",
        "proposal": item["id"],
        "answer": answer,
        "section": item.get("section"),
        "old": item.get("old"),
        "new": item.get("new"),
        **extra,
    })


def _apply(slug: str, item: dict[str, Any], new: str | None) -> None:
    try:
        card = writer_v2.edit_playbook(cards.read_card(slug, cards.PLAYBOOK), item["section"], item.get("old"), new)
        writer_v2._write_card(slug, cards.PLAYBOOK, card, what=new or f"remove {item.get('old')}")
    except writer_v2.Rejected as exc:
        if "matches 0 playbook lines" in str(exc):
            raise ProposalError(
                "The playbook line it would replace is no longer there (another change replaced it). "
                "Reject this one, or press Edit and send the rule you want; it is then added as a new line."
            ) from None
        raise ProposalError(f"It could not be applied: {exc}") from None


def accept(slug: str, pid: str) -> dict[str, Any]:
    item = find(slug, pid)
    if item is None:
        raise ProposalError(f"{pid} is no longer waiting.")
    _apply(slug, item, item.get("new"))
    memory_v2.pop_pending(slug, pid)
    _audit(slug, item, "accepted")
    return item


def accept_edited(slug: str, pid: str, wording: str) -> dict[str, Any]:
    """Accept with the user's own wording. If the line it replaced is gone, add it as a new line."""
    wording = " ".join((wording or "").split())
    if not wording:
        raise ProposalError("The new wording is empty.")
    item = find(slug, pid)
    if item is None:
        raise ProposalError(f"{pid} is no longer waiting.")
    try:
        _apply(slug, item, wording)
    except ProposalError:
        if not item.get("old"):
            raise
        _apply(slug, {**item, "old": None}, wording)
    memory_v2.pop_pending(slug, pid)
    _audit(slug, item, "accepted_edited", edited=wording)
    return item


def reject(slug: str, pid: str) -> dict[str, Any]:
    item = memory_v2.pop_pending(slug, pid)
    if item is None:
        raise ProposalError(f"{pid} is no longer waiting.")
    path = ledger.agent_dir(slug) / "archive" / "rejected_proposals.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({**item, "rejected": config.local_now().isoformat(timespec="seconds")},
                           ensure_ascii=False) + "\n")
    _audit(slug, item, "rejected")
    return item
