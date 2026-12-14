from __future__ import annotations

from dataclasses import dataclass

import config

TTS_PROMPT_GUIDANCE = """\
**Read-aloud:** Replies are often read aloud via text-to-speech. Write so they \
sound natural when spoken: spell out units (e.g. "80 kilograms" not "80 kg" or \
"80g"), say "about" instead of "~", avoid bare abbreviations, and use clear \
plain sentences.
"""


@dataclass
class AgentConfig:
    name: str
    slug: str
    system_prompt_template: str
    default_model: str = config.DEFAULT_MODEL
    extraction_model: str = config.EXTRACTION_MODEL
    memory_writer_context: str = "a long-term Telegram coach"
    # Prompt for memory v2 (cards plus a live data block); None means the
    # agent has no v2 prompt and keeps the v1 one.
    system_prompt_template_v2: str | None = None
    # Under memory v2, the reply model may call the read-only log tools in
    # `coach_tools.py` (food, body readings, lifts, events, a calculator).
    log_tools: bool = False
    # The reply model may call `strong_workouts` (strong.py), which reads the
    # sets the user logs in the Strong app. Needs log_tools.
    strong_tool: bool = False

    def build_system_prompt(self, memory: str, *, v2: bool = False) -> str:
        memory_section = memory.strip() if memory.strip() else "(nothing yet)"
        now = config.local_now()
        current_datetime = (
            f"{now.strftime('%Y-%m-%d, %A, %H:%M')} {config.MEMORY_TIMEZONE_LABEL}"
        )
        template = (self.system_prompt_template_v2 if v2 else None) or self.system_prompt_template
        prompt = template.replace("{memory}", memory_section).replace(
            "{current_datetime}", current_datetime
        )
        if config.TTS_ENABLED:
            prompt = prompt.rstrip() + "\n\n" + TTS_PROMPT_GUIDANCE
        return prompt
