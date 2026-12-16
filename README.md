# Telegram AI Coach

A coach on Telegram that remembers for months, and only what was really said. Two of them run on my server and I use them every day: a gym coach and a life coach.

## What is worth a look

- **Nothing is remembered unless it was said.** After every reply a model proposes what to save. Code keeps a change only when the quote it rests on is really in the conversation and every number in it was stated there; facts about the user need the user's own words. A second model call then reads each change next to its quote, because a real quote can be about something else. On 50 made-up changes it saved all 25 right ones and refused all 25 wrong ones. See [writer_v2.py](writer_v2.py), [support.py](support.py) and [scripts/eval_support.py](scripts/eval_support.py).
- **A memory that does not outgrow the prompt.** The first one was a list of sentences that reached 180,000 tokens. Now meals, weights and lifts are rows in logs, what holds today sits on short cards, each phase has its chapter, and the rest is searched when it comes up. [docs/memory-v2.md](docs/memory-v2.md) tells why and how.
- **Arithmetic belongs to code.** Totals, trends, records and warning signs are computed from the logs. The coach reads them, through tools when it needs more, and never adds up numbers itself.
- **Speech stays on the server.** Voice messages are transcribed with faster-whisper and replies are read aloud with Kokoro, both without a graphics card.
- **Tests** that run without calling a model.

## Setup

You need Python 3.11, a bot token from [@BotFather](https://t.me/BotFather) and a key from [OpenRouter](https://openrouter.ai/).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
cp .env.example .env   # set TELEGRAM_BOT_TOKEN and OPENROUTER_API_KEY
python bot.py
```

On Debian and Ubuntu, `/read` also needs `sudo apt install espeak-ng`. The first `/read` downloads about 300 MB of voice weights.

`.env.example` explains every setting. Run the tests with `python -m unittest discover tests`.

## Commands

| Command | What it does |
| --- | --- |
| `/new [cheap\|max\|model]` | Starts a fresh conversation, with the memory loaded. `cheap` uses a cheaper model, `max` turns web search on; any OpenRouter model name works too |
| `/model <model>`, `/cheap` | Switches the model of this conversation |
| `/search on\|off` | Turns web search on or off |
| `/read [on\|off]` | Reads the last reply aloud; `on` reads every reply |
| `/review` | Runs the weekly check-in now (second memory only) |
| `/openrouter_balance` | Shows what is left on the OpenRouter key |
| `/strong_login`, `/strong_status`, `/strong_logout` | Connects the Strong workout app, syncs it now, or disconnects it (gym coach only) |

## Photos, PDFs and voice

Photos and PDFs stay in the conversation until `/new`, so the model keeps seeing them. Photos are taken at up to 1600 pixels on the long side. Each request carries the newest ones, at most 10 files and 20 MB; older ones are replaced by a note.

Voice notes, audio files and round videos are transcribed on the server, so the audio never leaves it. The bot shows what it heard, then answers. Speech is taken as English unless `WHISPER_LANGUAGE` says otherwise, because detection can mistake accented English for another language.

## Strong workouts

The gym coach reads the sets logged in the Strong app through its `strong_workouts` tool (`strong.py`). Strong has no public API, so this uses the private API the Strong app itself uses; it only reads, and it can break when Strong changes that API.

Connect it once with `/strong_login`: the bot asks for the Strong e-mail and password, deletes the password message at once and sends it only to Strong, then asks for the 6-digit code Strong e-mails the first time. Only the rotating tokens are kept, in `data/gym_coach/strong/token.json`. The tool syncs from Strong when its copy is more than 10 minutes old.

## How memory works

There are two memories; `MEMORY_VERSION` in a bot's env file picks one.

- **The second** (`MEMORY_VERSION=2`, the gym coach) keeps logs, cards, a story and an archive as plain text under `data/<agent>/`. [docs/memory-v2.md](docs/memory-v2.md) describes it.
- **The first** (the default) keeps one Markdown file of lasting facts and one of short-lived notes that expire by themselves after 2 to 30 days.

Both work the same way after a reply: the model proposes changes as JSON, code checks them, a second reading checks their quotes, and code writes the files. Everything accepted or refused, with the reason, goes to an audit log next to the memory.

## Files

| File | What it does |
| --- | --- |
| `bot.py`, `llm.py`, `config.py` | Telegram, the model calls, the settings |
| `agents/` | One file per coach: its name, persona and prompt |
| `writer_v2.py`, `support.py`, `numcheck.py` | The second memory's writer and its checks |
| `memory_v2.py`, `ledger.py`, `cards.py`, `recall.py`, `brief.py` | What the coach sees: logs, cards, archive search, computed summaries |
| `coach_tools.py` | The tools the coach calls to read the logs |
| `strong.py` | Sign-in, sync and the workout tool for the Strong app |
| `review.py`, `phases.py` | The weekly check-in, and changing phase |
| `memory_writer.py`, `memory_ops.py`, `memory_template.py` | The first memory |
| `stt.py`, `tts.py`, `attachments.py` | Speech in, speech out, photos and PDFs |
| `scripts/` | Moving from the first memory to the second, Telegram export, the check of the second reading |

## More than one coach

Each coach is an `AgentConfig` in `agents/`, picked by `ACTIVE_AGENT`. To run several on one server, give each its own env file (token, `ACTIVE_AGENT`, allowed user) and its own systemd service; [agent-coach.service](agent-coach.service) is one. They share the checkout, so a deploy restarts them together:

```bash
ssh YOUR_SERVER 'cd /root/repo/agent-coach && git pull --ff-only && systemctl restart agent-coach agent-lifecoach'
```

[docs/live-server.md](docs/live-server.md) has the rest.
