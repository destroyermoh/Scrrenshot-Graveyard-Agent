"""The ONLY things the agent can do: write files in its own folder + update its own DB."""
import csv
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path


# ---- iCalendar -------------------------------------------------------------
def _esc(s):
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line):
    b, out = line.encode("utf-8"), []
    while len(b) > 75:
        cut = 75
        while (b[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(b[:cut].decode("utf-8"))
        b = b" " + b[cut:]
    out.append(b.decode("utf-8"))
    return "\r\n".join(out)


def build_ics(d, uid_seed, remind_days):
    now = datetime.now().strftime("%Y%m%dT%H%M%S")
    day = date.fromisoformat(d["date"])
    L = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Screenshot Agent//EN", "CALSCALE:GREGORIAN",
         "BEGIN:VEVENT", f"UID:{uid_seed[:32]}@screenshot-agent", f"DTSTAMP:{now}"]

    def alarm(trigger, text):
        return ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(text)}",
                f"TRIGGER:{trigger}", "END:VALARM"]

    if d["kind"] == "bill":
        amt = f" - {d['currency'] or 'INR'} {d['amount']:,.2f}" if d["amount"] else ""
        L += [f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
              f"SUMMARY:{_esc('Bill due: ' + d['title'] + amt)}"]
        L += alarm(f"-P{max(remind_days - 1, 0)}DT15H", f"Due in {remind_days} days: {d['title']}")
        L += alarm("PT9H", f"Due TODAY: {d['title']}")
    else:
        if d["time"]:
            start = datetime.combine(day, datetime.strptime(d["time"], "%H:%M").time())
            L += [f"DTSTART:{start:%Y%m%dT%H%M%S}", f"DTEND:{start + timedelta(hours=2):%Y%m%dT%H%M%S}"]
            L += alarm("-P1D", f"Tomorrow: {d['title']}") + alarm("-PT2H", f"In 2 hours: {d['title']}")
        else:
            L += [f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}"]
            L += alarm("-PT15H", f"Tomorrow: {d['title']}")
        L.append(f"SUMMARY:{_esc(d['title'])}")
        if d["location"]:
            L.append(f"LOCATION:{_esc(d['location'])}")
    L += [f"DESCRIPTION:{_esc('Created from a screenshot by Screenshot Agent')}", "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(x) for x in L) + "\r\n"


def _append_csv(path: Path, header, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


def _now():
    return datetime.now().isoformat(timespec="seconds")


# ---- act: one handler per kind --------------------------------------------
def act(cfg, conn, d, sha, src: Path) -> str:
    kind = d["kind"]
    out = ""
    if kind in ("bill", "event"):
        cfg.cal_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() else "_" for c in d["title"])[:40] or "item"
        p = cfg.cal_dir / f"{d['date']}_{kind}_{safe}_{sha[:6]}.ics"
        p.write_text(build_ics(d, sha, cfg.bill_remind_days), encoding="utf-8")
        out = str(p)
        if kind == "bill":
            _append_csv(cfg.bills_csv, ["logged", "due_date", "title", "amount", "currency", "source"],
                        [_now(), d["date"], d["title"], d["amount"], d["currency"], src.name])
    elif kind == "place":
        _append_csv(cfg.places_csv, ["logged", "name", "location", "note", "source"],
                    [_now(), d["title"], d["location"], d["summary"], src.name])
        out = "places.csv"
    elif kind == "product":
        _append_csv(cfg.wishlist_csv, ["logged", "product", "price", "currency", "offer_ends", "source"],
                    [_now(), d["title"], d["amount"], d["currency"], d["expires"], src.name])
        out = "wishlist.csv"
    conn.execute("INSERT OR IGNORE INTO items(sha256,kind,title,date,expires,amount,currency,location,status,created_at)"
                 " VALUES (?,?,?,?,?,?,?,?,'active',?)",
                 (sha, kind, d["title"], d["date"], d["expires"], d["amount"], d["currency"], d["location"], _now()))
    conn.commit()
    return out


# ---- approval handling (used by Telegram AND the CLI) ----------------------
def approve_pending(cfg, conn, pid, new_date=None, new_time=None):
    row = conn.execute("SELECT * FROM pending WHERE id=? AND state IN ('waiting','needs_date')", (pid,)).fetchone()
    if not row:
        return None, f"#{pid}: already handled, or not found."
    d = json.loads(row["data"])
    if new_date:
        d["date"] = new_date.isoformat()
    if new_time:
        d["time"] = new_time
    if d["kind"] in ("bill", "event"):
        if not d["date"]:
            return None, f"#{pid} still needs a date. Reply with one, e.g. 28/11/2026."
        if date.fromisoformat(d["date"]) < date.today():
            return None, f"#{pid}: {d['date']} is in the past. Reply with a different date, or ignore it."
    out = act(cfg, conn, d, row["sha256"], Path(row["path"]))
    conn.execute("UPDATE pending SET state='approved', data=? WHERE id=?", (json.dumps(d), pid))
    conn.execute("UPDATE shots SET status='done', data=? WHERE sha256=?", (json.dumps(d), row["sha256"]))
    conn.commit()
    what = {"bill": "Bill reminder", "event": "Event"}.get(d["kind"], d["kind"].capitalize())
    when = f" on {d['date']}" if d["date"] else ""
    return d, f"✅ {what} added: {d['title']}{when}"


def reject_pending(conn, pid):
    row = conn.execute("SELECT sha256 FROM pending WHERE id=? AND state IN ('waiting','needs_date')", (pid,)).fetchone()
    if not row:
        return f"#{pid}: already handled, or not found."
    conn.execute("UPDATE pending SET state='rejected' WHERE id=?", (pid,))
    conn.execute("UPDATE shots SET status='rejected' WHERE sha256=?", (row["sha256"],))
    conn.commit()
    return f"🚫 Ignored #{pid}."


def mark_paid(conn, item_id):
    cur = conn.execute("UPDATE items SET status='paid' WHERE id=? AND kind='bill' AND status IN ('active','overdue')",
                       (item_id,))
    conn.commit()
    return "💸 Marked as paid." if cur.rowcount else f"No open bill with id #{item_id}."


# ---- parse a date the user typed in a Telegram reply -----------------------
_FULL = ["%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y", "%d %b %Y", "%d %B %Y"]
_NOYEAR = ["%d %b", "%d %B", "%d/%m", "%d-%m"]


def parse_user_datetime(text: str):
    """'28/11/2026 7:30pm' -> (date, '19:30').  Returns (None, None) if no date found."""
    t, tm = text.strip(), None
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t, re.I) or re.search(r"\b(\d{1,2}):(\d{2})\b()", t)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        if h < 24 and mi < 60:
            tm = f"{h:02d}:{mi:02d}"
            t = re.sub(r"\bat\b", " ", t[:m.start()] + t[m.end():], flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" ,")
    for f in _FULL:
        try:
            return datetime.strptime(t, f).date(), tm
        except ValueError:
            pass
    for f in _NOYEAR:
        try:
            d = datetime.strptime(t, f).date().replace(year=date.today().year)
            if d < date.today():
                d = d.replace(year=d.year + 1)
            return d, tm
        except ValueError:
            pass
    return None, None
