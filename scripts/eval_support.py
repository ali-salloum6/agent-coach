#!/usr/bin/env python3
"""How well the second reading (`support.py`) tells a real quote from a fitting one.

Runs the model over `support_cases.json`: made-up exchanges with changes to
save, each marked with whether its quote supports it. Prints every change it
got wrong and the totals.

    OPENROUTER_API_KEY=... python scripts/eval_support.py [model]
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "unused")

import config  # noqa: E402
import support  # noqa: E402


async def main(model: str) -> None:
    cases = json.loads((ROOT / "scripts" / "support_cases.json").read_text(encoding="utf-8"))
    at_once = asyncio.Semaphore(6)

    async def read(case: dict) -> list[tuple[dict, dict, str | None]]:
        claims = [
            support.Claim(
                {k: v for k, v in change.items() if k not in ("source", "evidence", "saved", "supported")},
                change.get("source", "user"), change["evidence"], change.get("saved", ""),
            )
            for change in case["changes"]
        ]
        async with at_once:
            reasons = await support.refusals(claims, user=case["user"], assistant=case["coach"], model=model)
        return [(case, change, reason) for change, reason in zip(case["changes"], reasons)]

    read_changes = [row for rows in await asyncio.gather(*map(read, cases)) for row in rows]
    for case, change, reason in read_changes:
        if change["supported"] != (reason is None):
            print(f"WRONG, {'refused' if reason else 'let through'}: {json.dumps(change, ensure_ascii=False)}\n  {reason}")
    good = [reason for _, change, reason in read_changes if change["supported"]]
    bad = [reason for _, change, reason in read_changes if not change["supported"]]
    print(f"{model}: saved {sum(r is None for r in good)} of {len(good)} changes the quote supports, "
          f"refused {sum(r is not None for r in bad)} of {len(bad)} it does not")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else config.DEFAULT_MODEL))
