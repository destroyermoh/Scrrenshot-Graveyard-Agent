"""Telegram approvals + phone-side search. Plain HTTPS (requests), no extra library.
Only the chat id you configure is obeyed; everyone else is ignored."""
import json
import logging
from pathlib import Path

import requests

from .actions import approve_pending, mark_paid, parse_user_datetime, reject_pending
from .db import kv_get, kv_set, open_db
from .digest import build_digest, search

log = logging.getLogger("agent")
HELP = ("I watch your screenshots.\n/search <words> - find a screenshot by meaning\n"
        "/digest - your weekly summary now\n/pending - things waiting for you\n"
        "/paid <id> - mark a bill paid")


class Telegram:
    def __init__(self, token, chat_id, session=None):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat = str(chat_id)
        self.http = session or requests

    def _call(self, method, data=None, files=None, timeout=30):
        j = self.http.post(f"{self.base}/{method}", data=data, files=files, timeout=timeout).json()
        if not j.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {j}")
        return j["result"]

    def send_text(self, text, markup=None):
        res = None
        for i in range(0, len(text) or 1, 3900):           # Telegram limit is 4096 chars
            data = {"chat_id": self.chat, "text": text[i:i + 3900]}
            if markup and i == 0:
                data["reply_markup"] = json.dumps(markup)
            res = self._call("sendMessage", data)
        return res

    def send_photo(self, path, caption, markup=None):
        data = {"chat_id": self.chat, "caption": caption[:1000]}
        if markup:
            data["reply_markup"] = json.dumps(markup)
        with open(path, "rb") as f:
            return self._call("sendPhoto", data, files={"photo": f}, timeout=60)

    def answer_callback(self, cb_id, text=""):
        self._call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text[:190]})

    def clear_buttons(self, message_id):
        self._call("editMessageReplyMarkup", {"chat_id": self.chat, "message_id": message_id,
                                              "reply_markup": json.dumps({"inline_keyboard": []})})

    def updates(self, offset, timeout=25):
        return self._call("getUpdates", {"offset": offset, "timeout": timeout}, timeout=timeout + 10)


class Bot:
    def __init__(self, cfg, tg, svc):
        self.cfg, self.tg, self.svc = cfg, tg, svc

    # ---- outgoing: ask for approval ----------------------------------------
    def notify_review(self, conn, cfg, pid):
        row = conn.execute("SELECT * FROM pending WHERE id=?", (pid,)).fetchone()
        d = json.loads(row["data"])
        needs_date = d["kind"] in ("bill", "event") and not d["date"]
        lines = [f"🤔 Not sure about this one (#{pid})", f"Type: {d['kind']}", f"Title: {d['title'] or '?'}",
                 f"Date: {d['date'] or 'not found'}" + (f" {d['time']}" if d["time"] else ""),
                 f"Confidence: {d['confidence']:.0%}"]
        if d["amount"]:
            lines.append(f"Amount: {d['amount']:,.0f}")
        if needs_date:
            lines.append("\n↩️ Reply to this message with the date (e.g. 28/11/2026 7:30pm), or tap Ignore.")
            markup = {"inline_keyboard": [[{"text": "🚫 Ignore", "callback_data": f"no:{pid}"}]]}
        else:
            markup = {"inline_keyboard": [[{"text": "✅ Add", "callback_data": f"ok:{pid}"},
                                           {"text": "🚫 Ignore", "callback_data": f"no:{pid}"}]]}
        try:
            if Path(row["path"]).exists():
                msg = self.tg.send_photo(row["path"], "\n".join(lines), markup)
            else:
                msg = self.tg.send_text("\n".join(lines), markup)
            conn.execute("UPDATE pending SET tg_message_id=?, state=? WHERE id=?",
                         (msg["message_id"], "needs_date" if needs_date else "waiting", pid))
            conn.commit()
        except Exception as e:                       # never lose the item if Telegram is down
            log.warning("Telegram notify failed (item stays in /pending): %s", e)

    # ---- incoming ------------------------------------------------------------
    def handle_update(self, conn, u):
        cb = u.get("callback_query")
        if cb:
            if str(cb["message"]["chat"]["id"]) != self.tg.chat:
                return
            action, _, pid = cb["data"].partition(":")
            if action == "ok":
                _, msg = approve_pending(self.cfg, conn, int(pid))
            else:
                msg = reject_pending(conn, int(pid))
            self.tg.answer_callback(cb["id"], msg)
            self.tg.clear_buttons(cb["message"]["message_id"])
            self.tg.send_text(msg)
            return
        m = u.get("message")
        if not m or str(m["chat"]["id"]) != self.tg.chat:
            return
        text = (m.get("text") or "").strip()
        rt = m.get("reply_to_message")
        if rt:
            row = conn.execute("SELECT id FROM pending WHERE tg_message_id=? AND state IN ('waiting','needs_date')",
                               (rt["message_id"],)).fetchone()
            if row:
                dt, tm = parse_user_datetime(text)
                if not dt:
                    self.tg.send_text("I couldn't read a date. Try 28/11/2026 or 28 Nov 7:30pm.")
                else:
                    self.tg.send_text(approve_pending(self.cfg, conn, row["id"], dt, tm)[1])
                return
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()
        if cmd == "/search" and arg:
            self._search(conn, arg)
        elif cmd == "/digest":
            self.tg.send_text(build_digest(conn))
        elif cmd == "/pending":
            rows = conn.execute("SELECT id, data FROM pending WHERE state IN ('waiting','needs_date')").fetchall()
            self.tg.send_text("\n".join(f"#{r['id']} {json.loads(r['data'])['title']}" for r in rows)
                              or "Nothing waiting. 🎉")
        elif cmd == "/paid" and arg.isdigit():
            self.tg.send_text(mark_paid(conn, int(arg)))
        elif cmd in ("/start", "/help"):
            self.tg.send_text(HELP)

    def _search(self, conn, query):
        hits = search(self.cfg, conn, self.svc, query, k=3)
        if not hits:
            self.tg.send_text("No matches yet.")
        for h in hits:
            cap = f"{h['kind']}: {h['title']}" + (f" ({h['date']})" if h["date"] else "") + f"\n{h['summary']}"
            if Path(h["path"]).exists():
                self.tg.send_photo(h["path"], cap)
            else:
                self.tg.send_text(cap)

    def run_forever(self, stop):
        conn = open_db(self.cfg.db_path)
        offset = int(kv_get(conn, "tg_offset", "0"))
        while not stop.is_set():
            try:
                for u in self.tg.updates(offset):
                    offset = u["update_id"] + 1
                    kv_set(conn, "tg_offset", offset)
                    try:
                        self.handle_update(conn, u)
                    except Exception:
                        log.exception("failed handling a Telegram update")
            except Exception as e:
                log.warning("Telegram polling error: %s", e)
                stop.wait(5)
