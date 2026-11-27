"""Expiry sweep, weekly digest, and search-by-meaning."""
import json
import re
from datetime import date, timedelta

import numpy as np


def sweep(conn, today=None):
    """Daily housekeeping: time passes, so things expire."""
    t = (today or date.today()).isoformat()
    c1 = conn.execute("UPDATE items SET status='overdue' WHERE kind='bill' AND status='active' AND date<?", (t,)).rowcount
    c2 = conn.execute("UPDATE items SET status='archived' WHERE kind='event' AND status='active' AND date<?", (t,)).rowcount
    c3 = conn.execute("UPDATE items SET status='archived' WHERE kind='product' AND status='active' "
                      "AND expires IS NOT NULL AND expires<?", (t,)).rowcount
    conn.commit()
    return {"bills_overdue": c1, "events_archived": c2, "offers_expired": c3}


def _money(r):
    if r["amount"] is None:
        return ""
    sym = "₹" if (r["currency"] or "INR").upper() == "INR" else f"{r['currency']} "
    return f" ({sym}{r['amount']:,.0f})"


def build_digest(conn, today=None) -> str:
    today = today or date.today()
    t, wk, ago14, ago7 = (x.isoformat() for x in (today, today + timedelta(days=7),
                                                  today - timedelta(days=14), today - timedelta(days=7)))
    q = lambda sql, *a: conn.execute(sql, a).fetchall()
    overdue = q("SELECT * FROM items WHERE kind='bill' AND status='overdue' ORDER BY date")
    due = q("SELECT * FROM items WHERE kind='bill' AND status='active' AND date BETWEEN ? AND ? ORDER BY date", t, wk)
    events = q("SELECT * FROM items WHERE kind='event' AND status='active' AND date BETWEEN ? AND ? ORDER BY date", t, wk)
    ending = q("SELECT * FROM items WHERE kind='product' AND status='active' AND expires BETWEEN ? AND ? ORDER BY expires", t, wk)
    stale = q("SELECT * FROM items WHERE kind='product' AND status='active' AND substr(created_at,1,10)<=? "
              "AND (expires IS NULL OR expires>=?) ORDER BY created_at", ago14, t)
    pending = q("SELECT id FROM pending WHERE state IN ('waiting','needs_date')")
    places = q("SELECT COUNT(*) n FROM items WHERE kind='place'")[0]["n"]
    week = q("SELECT status, COUNT(*) n FROM shots WHERE substr(created_at,1,10)>=? GROUP BY status", ago7)
    stats = {r["status"]: r["n"] for r in week}

    L = [f"📋 Your week ahead - {today:%a %d %b %Y}"]
    if overdue:
        L.append(f"\n🚨 OVERDUE bills ({len(overdue)}):")
        L += [f"  #{r['id']} {r['title']}{_money(r)} - was due {r['date']}   (/paid {r['id']})" for r in overdue]
    if due:
        L.append(f"\n💸 Bills due this week ({len(due)}):")
        L += [f"  #{r['id']} {r['title']}{_money(r)} - {r['date']}   (/paid {r['id']})" for r in due]
    if events:
        L.append(f"\n🎟 Events this week ({len(events)}):")
        L += [f"  {r['title']} - {r['date']}" + (f" @ {r['location']}" if r["location"] else "") for r in events]
    if ending:
        L.append(f"\n⏳ Offers ending soon ({len(ending)}):")
        L += [f"  {r['title']}{_money(r)} - ends {r['expires']}" for r in ending]
    if stale:
        L.append(f"\n🛒 You wanted to buy these 2+ weeks ago ({len(stale)}):")
        L += [f"  {r['title']}{_money(r)} (saved {r['created_at'][:10]})" for r in stale[:5]]
    if pending:
        L.append(f"\n🤔 {len(pending)} screenshot(s) waiting for your decision (/pending)")
    nothing = len(overdue) + len(due) + len(events) + len(ending) + len(stale) + len(pending)
    if not nothing:
        L.append("\n✨ Nothing needs your attention. Enjoy the week!")
    L.append(f"\n📸 This week: {sum(stats.values())} screenshots processed"
             + (f", {stats['sensitive']} skipped as sensitive (OTP/card/password)" if stats.get("sensitive") else "")
             + f". 🍽 {places} places saved.")
    if nothing:
        L.insert(1, f"You have {nothing} thing(s) you've been meaning to do.")
    return "\n".join(L)


def search(cfg, conn, svc, query, k=5):
    """Hybrid search: embedding similarity (meaning) + small keyword bonus (exact words)."""
    rows = conn.execute("SELECT s.sha256,s.path,s.kind,s.data,s.ocr_text,e.vec,e.dim FROM emb e "
                        "JOIN shots s USING(sha256) WHERE s.status!='sensitive'").fetchall()
    if not rows:
        return []
    qv = svc.embed(cfg, [query], "query")[0]
    rows = [r for r in rows if r["dim"] == len(qv)]
    if not rows:
        return []
    sims = np.stack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows]) @ qv
    toks = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2]
    out = []
    for r, s in zip(rows, sims):
        d = json.loads(r["data"] or "{}")
        hay = f"{r['ocr_text']} {d.get('title','')} {d.get('summary','')}".lower()
        bonus = 0.15 * sum(w in hay for w in toks) / len(toks) if toks else 0.0
        out.append({"score": float(s) + bonus, "path": r["path"], "kind": r["kind"],
                    "title": d.get("title", ""), "date": d.get("date"), "summary": d.get("summary", "")})
    return sorted(out, key=lambda x: -x["score"])[:k]
