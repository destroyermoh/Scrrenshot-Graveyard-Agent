# Screenshot Graveyard Agent: Phases 1-6

Turns your screenshot folder into an assistant. 100% local and free. It **never** modifies or deletes a screenshot.

```
Android ──Syncthing──► ~/Screenshots
   │
   ▼  dedupe (hash + look + text)
   ▼  OCR (Tesseract: English/Hindi/Marathi)
   ▼  PRIVACY GUARD: OTP / password / card / Aadhaar → skipped, text never stored
   ▼  text LLM (Qwen 2.5 7B) ── confident? ──► validate ──► guardrail
   │                    └─ unsure / image-only ► vision LLM (Qwen2.5-VL) ─┘
   ▼
 act (confident)                         review (unsure)
  ├ bill/event → .ics + bills.csv          └► Telegram: photo + [✅ Add] [🚫 Ignore]
  ├ place → places.csv                          or reply with the date
  └ product → wishlist.csv
   ▼  embed → "search by meaning"   ▼  daily sweep (expiry)   ▼  Sunday digest
```

## 1. One-time setup (Linux)

```bash
sudo apt install -y tesseract-ocr tesseract-ocr-hin tesseract-ocr-mar
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:7b-instruct      # text brain, ~4.7 GB
ollama pull qwen2.5vl:7b             # vision fallback, ~6 GB (skip it and use --no-vision if short on VRAM)
ollama pull nomic-embed-text         # search embeddings, ~270 MB

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```
Ollama uses your NVIDIA GPU automatically. Check the real names with `ollama list` / the Ollama
library page; model tags occasionally change. Override with `--model`, `--vision-model`, `--embed-model`.

**Phone sync (Android):** install Syncthing on the laptop (`sudo apt install syncthing`) and **Syncthing-Fork** on
the phone, pair them, share `Pictures/Screenshots` as *Send Only* into `~/Screenshots`.

## 2. Telegram (optional, ~2 minutes; without it everything works from the terminal)
1. In Telegram, message **@BotFather** → `/newbot` → copy the token.
2. `export TELEGRAM_BOT_TOKEN=123:ABC...`
3. Send your new bot any message ("hi"), then run `python screenshot_agent.py telegram-setup` → it prints your chat id.
4. `export TELEGRAM_CHAT_ID=<that number>` (put both lines in `~/.bashrc`).

The bot obeys **only** your chat id. Strangers are ignored.

## 3. Run
```bash
python screenshot_agent.py --dry-run --once    # preview only, writes nothing
python screenshot_agent.py                     # watch forever (bot + scheduler included)
```

## 4. Everything you can do
| Command | What it does |
|---|---|
| `python screenshot_agent.py search rooftop cafe` | find a screenshot by meaning (also `/search ...` in Telegram) |
| `... digest` | print the weekly digest now (also `/digest`) |
| `... pending` / `approve ID [--date 28/11/2026]` / `reject ID` | handle review items without Telegram |
| `... paid ID` | mark a bill paid (also `/paid ID`) |
| `... sweep` | run the expiry sweep now (runs daily at 8 AM automatically) |
| `... reindex` | embed anything missed (e.g. if Ollama was down) |
| `... eval FOLDER` | measure accuracy on your labelled screenshots (below) |

**Telegram replies:** when a screenshot has no date, reply to the bot's message with `28/11/2026 7:30pm`, `28 Nov`, `2026-11-28`...

## 5. Outputs (`~/ScreenshotAgent/`)
`calendar/*.ics` (import into any calendar) · `bills.csv` · `places.csv` · `wishlist.csv` · `review.csv` ·
`digest_YYYY-MM-DD.txt` · `agent.db` (memory: items, pending approvals, embeddings).

## 6. Measure it, and get real numbers (do this before trusting it)
1. Make a folder with ~100 of your own screenshots (blur anything private) plus `labels.csv`:
   ```csv
   file,kind,date,amount
   bill1.png,bill,2026-12-05,1240
   poster2.jpg,event,2026-12-14,
   meme3.png,other,,
   ```
   kinds: `bill, event, place, product, other` · dates as YYYY-MM-DD
2. `python screenshot_agent.py eval ~/evalset`
3. Read **WRONG AUTO-ACTIONS**. This is the number that matters: wrong things the agent did without asking.
   If it isn't 0, raise `AUTO_CONFIDENCE` in `sagent/config.py` or try a bigger model (`--model qwen2.5:14b-instruct`).
   Also check that "Avg confidence" differs clearly between correct and wrong answers; that proves the confidence score means something.

## 7. How the decisions work
| Result | When |
|---|---|
| **act** | confident (>= 0.80); bills/events also need a future date |
| **review** | unsure, or a bill/event with no date → asks you |
| **expired** | date already passed → logged, no reminder |
| **skip** | memes/chats/etc. (still searchable) |
| **sensitive** | OTP/password/card/Aadhaar-like → not read by any model, text not stored, not searchable |
| **duplicate** | same file, or looks AND reads the same |

Daily sweep: past bills → *overdue* (stay in the digest until `/paid`), past events and expired offers → *archived*.
Digest (Sunday 9 AM, catches up if the laptop was off): overdue + due bills, events, ending offers, products you
saved 2+ weeks ago and never bought, items waiting on you, and how many were skipped as sensitive.

## 8. Safety design
- Screenshot text is untrusted **data**. The model is told never to follow instructions in it, and the agent's only
  powers are writing files in its own folder, so a successful injection still can't delete or send anything.
- Every model answer is schema-forced **and** re-validated in code.
- Telegram: single authorised chat; approve buttons are idempotent (double taps don't double-create).
- If Ollama is down, screenshots are *not* marked done; they are retried on next start.
- The sensitive check is conservative: a false alarm skips a screenshot (the digest tells you how many), never acts on it.

## 9. Tests
```bash
pip install icalendar && python test_pipeline.py     # → ALL TESTS PASSED
```
Real OCR/files/SQLite; Ollama and Telegram are faked. This proves the plumbing and safety logic.
**It does not measure model accuracy. Only `eval` on your own screenshots does.**

## Troubleshooting
- *Connection refused* → `ollama serve`. · *Garbled Hindi/Marathi* → `tesseract --list-langs`.
- *Out of VRAM* → `--no-vision`, or a smaller model (`qwen2.5:3b-instruct`).
- *Wrong dates* → check the OCR text in `agent.db`; ambiguous `03/04` is read day-first (India).
- Phase-1 commands (`--once`, `--dry-run`) still work unchanged.
