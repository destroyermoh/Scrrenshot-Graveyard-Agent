import argparse
import csv
import logging
import queue
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from PIL import Image

from . import actions, llm
from .config import IMAGE_EXT, Cfg
from .db import kv_get, kv_set, open_db
from .digest import build_digest, search, sweep
from .ocr import run_ocr
from .pipeline import (Services, analyze_content, console_notify, decide, process, reindex)
from .telegram import Bot, Telegram

log = logging.getLogger("agent")
COMMANDS = {"run", "search", "digest", "sweep", "pending", "approve", "reject", "paid",
            "reindex", "eval", "telegram-setup"}


# ---- watcher ---------------------------------------------------------------
def wait_until_stable(path, tries=30):
    last = -1
    for _ in range(tries):
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size == last and size > 0:
            return True
        last = size
        time.sleep(1)
    return False


class Handler(FileSystemEventHandler):
    def __init__(self, q):
        self.q = q

    def _maybe(self, p):
        p = Path(p)
        if p.suffix.lower() in IMAGE_EXT and not p.name.startswith("."):
            self.q.put(p)

    def on_created(self, e):
        if not e.is_directory:
            self._maybe(e.src_path)

    def on_moved(self, e):
        if not e.is_directory:
            self._maybe(e.dest_path)


def worker(cfg, svc, q):
    conn = open_db(cfg.db_path)
    while True:
        p = q.get()
        try:
            if wait_until_stable(p):
                process(cfg, conn, p, svc)
        except RuntimeError as e:
            log.warning("%s: %s - will retry on next startup", p.name, e)
        except Exception:
            log.exception("Failed on %s (retried on next startup)", p)
        finally:
            q.task_done()


def initial_scan(cfg, q):
    cutoff = time.time() - cfg.max_age_days * 86400
    files = sorted((p for p in cfg.watch.rglob("*") if p.suffix.lower() in IMAGE_EXT
                    and p.stat().st_mtime >= cutoff), key=lambda x: x.stat().st_mtime)
    for p in files:
        q.put(p)
    log.info("Initial scan queued %d recent file(s)", len(files))


# ---- scheduler: daily sweep + Sunday digest (with catch-up if laptop was off) ----
def tick(conn, send, now=None):
    now = now or datetime.now()
    today = now.date()
    if now.hour >= 8 and kv_get(conn, "last_sweep") != today.isoformat():
        log.info("Daily sweep: %s", sweep(conn, today))
        kv_set(conn, "last_sweep", today.isoformat())
    last = kv_get(conn, "last_digest")
    lastd = date.fromisoformat(last) if last else None
    due = (today.weekday() == 6 and now.hour >= 9 and lastd != today) or (lastd and (today - lastd).days >= 8)
    if due:
        text = build_digest(conn, today)
        send(text)
        kv_set(conn, "last_digest", today.isoformat())
        return text


def scheduler_loop(cfg, bot, stop):
    conn = open_db(cfg.db_path)

    def send(text):
        (cfg.home / f"digest_{date.today()}.txt").write_text(text, encoding="utf-8")
        if bot:
            bot.tg.send_text(text)
        else:
            print("\n" + text + "\n")
    while not stop.is_set():
        try:
            tick(conn, send)
        except Exception:
            log.exception("scheduler error")
        stop.wait(60)


# ---- accuracy harness (Phase 2) -------------------------------------------
def evaluate(cfg, svc, folder: Path):
    """folder/labels.csv: file,kind,date,amount   (leave date/amount empty if none)."""
    rows = list(csv.DictReader(open(folder / "labels.csv", encoding="utf-8")))
    n = kind_ok = date_n = date_ok = amt_n = amt_ok = vis = wrong_auto = auto = 0
    secs, conf_ok, conf_bad, misses = 0.0, [], [], []
    for r in rows:
        img = Image.open(folder / r["file"])
        t0 = time.time()
        text = run_ocr(img, cfg.ocr_langs)
        d, used = analyze_content(cfg, svc, img, text)
        secs += time.time() - t0
        n += 1
        vis += used
        k_ok = d["kind"] == r["kind"]
        d_ok = a_ok = True
        if r.get("date"):
            date_n += 1
            d_ok = d["date"] == r["date"]
            date_ok += d_ok
        if r.get("amount"):
            amt_n += 1
            a_ok = d["amount"] is not None and abs(d["amount"] - float(r["amount"])) < 0.5
            amt_ok += a_ok
        kind_ok += k_ok
        correct = k_ok and d_ok and a_ok
        (conf_ok if correct else conf_bad).append(d["confidence"])
        if decide(d) == "act":
            auto += 1
            wrong_auto += (not correct)
        if not correct:
            misses.append(f"  {r['file']}: expected {r['kind']}/{r.get('date')}/{r.get('amount')}  "
                          f"got {d['kind']}/{d['date']}/{d['amount']} (conf {d['confidence']:.2f})")
    avg = lambda x: f"{sum(x) / len(x):.2f}" if x else "n/a"
    pct = lambda a, b: f"{100 * a / b:.0f}% ({a}/{b})" if b else "n/a"
    rep = [f"Screenshots evaluated : {n}", f"Kind accuracy         : {pct(kind_ok, n)}",
           f"Date accuracy         : {pct(date_ok, date_n)}", f"Amount accuracy       : {pct(amt_ok, amt_n)}",
           f"WRONG AUTO-ACTIONS    : {wrong_auto} of {auto} auto-acted   <-- the number that matters",
           f"Vision fallback used  : {pct(vis, n)}", f"Avg time / screenshot : {secs / max(n, 1):.1f}s",
           f"Avg confidence        : correct={avg(conf_ok)}  wrong={avg(conf_bad)}  (should be clearly apart)"]
    return "\n".join(rep + (["\nMisses:"] + misses if misses else []))


# ---- CLI -------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(description="Screenshot Graveyard Agent")
    ap.add_argument("command", nargs="?", default="run", choices=sorted(COMMANDS))
    ap.add_argument("arg", nargs="*", help="query / id / folder, depending on the command")
    ap.add_argument("--watch", default="~/Screenshots")
    ap.add_argument("--home", default="~/ScreenshotAgent")
    ap.add_argument("--model", default="qwen2.5:7b-instruct")
    ap.add_argument("--vision-model", default="qwen2.5vl:7b")
    ap.add_argument("--embed-model", default="nomic-embed-text")
    ap.add_argument("--ollama", default="http://localhost:11434")
    ap.add_argument("--ocr-langs", default="eng+hin+mar")
    ap.add_argument("--max-age-days", type=int, default=14)
    ap.add_argument("--bill-remind-days", type=int, default=3)
    ap.add_argument("--no-vision", action="store_true", help="skip the vision-model fallback")
    ap.add_argument("--date", help="for `approve`: DD/MM/YYYY [time]")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("-"):
        argv.insert(0, "run")                       # Phase-1 style invocation still works
    a = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    cfg = Cfg(watch=a.watch, home=a.home, model=a.model, vision_model=a.vision_model,
              embed_model=a.embed_model, ollama=a.ollama, ocr_langs=a.ocr_langs, dry_run=a.dry_run,
              max_age_days=a.max_age_days, bill_remind_days=a.bill_remind_days, use_vision=not a.no_vision)
    cfg.home.mkdir(parents=True, exist_ok=True)
    conn = open_db(cfg.db_path)
    svc = Services()
    bot = None
    if cfg.tg_token and cfg.tg_chat:
        bot = Bot(cfg, Telegram(cfg.tg_token, cfg.tg_chat), svc)
        svc.notify = bot.notify_review
    else:
        svc.notify = console_notify
    c, arg = a.command, " ".join(a.arg)

    if c == "search":
        for h in search(cfg, conn, svc, arg, k=5):
            print(f"{h['score']:.2f}  [{h['kind']}] {h['title']}  {h['date'] or ''}\n      {h['path']}")
    elif c == "digest":
        print(build_digest(conn))
    elif c == "sweep":
        print(sweep(conn))
    elif c == "pending":
        import json
        for r in conn.execute("SELECT id,data FROM pending WHERE state IN ('waiting','needs_date')"):
            d = json.loads(r["data"])
            print(f"#{r['id']}  {d['kind']}  '{d['title']}'  date={d['date']}  conf={d['confidence']:.0%}")
    elif c == "approve":
        dt, tm = actions.parse_user_datetime(a.date) if a.date else (None, None)
        print(actions.approve_pending(cfg, conn, int(arg), dt, tm)[1])
    elif c == "reject":
        print(actions.reject_pending(conn, int(arg)))
    elif c == "paid":
        print(actions.mark_paid(conn, int(arg)))
    elif c == "reindex":
        print(f"Embedded {reindex(cfg, conn, svc)} screenshot(s).")
    elif c == "eval":
        print(evaluate(cfg, svc, Path(arg).expanduser()))
    elif c == "telegram-setup":
        if not cfg.tg_token:
            sys.exit("Set TELEGRAM_BOT_TOKEN first (from @BotFather), send your bot any message, then rerun.")
        res = Telegram(cfg.tg_token, "0")._call("getUpdates", {"timeout": 0})
        chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "") for u in res if "message" in u}
        print("Chats that messaged your bot:", chats or "none yet - send your bot a message first")
        print("Then: export TELEGRAM_CHAT_ID=<that number>")
    else:                                           # run
        cfg.watch.mkdir(parents=True, exist_ok=True)
        q = queue.Queue()
        threading.Thread(target=worker, args=(cfg, svc, q), daemon=True).start()
        initial_scan(cfg, q)
        if a.once:
            q.join()
            return
        stop = threading.Event()
        if bot:
            threading.Thread(target=bot.run_forever, args=(stop,), daemon=True).start()
            log.info("Telegram bot active")
        threading.Thread(target=scheduler_loop, args=(cfg, bot, stop), daemon=True).start()
        obs = Observer()
        obs.schedule(Handler(q), str(cfg.watch), recursive=True)
        obs.start()
        log.info("Watching %s  (Ctrl+C to stop)", cfg.watch)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            stop.set()
            obs.stop()
        obs.join()
