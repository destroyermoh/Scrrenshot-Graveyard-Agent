"""Pipeline for ONE screenshot:  dedupe -> OCR -> privacy guard -> text LLM -> (vision fallback)
   -> validate -> guardrail -> act / ask you."""
import difflib
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

import imagehash
import numpy as np
from PIL import Image

from . import llm
from .actions import _append_csv, act
from .config import (AUTO_CONFIDENCE, LITTLE_TEXT, MIN_TEXT, PHASH_DISTANCE,
                     TEXT_SIMILARITY, VISION_BELOW)
from .ocr import is_sensitive, normalize_digits, run_ocr

log = logging.getLogger("agent")


@dataclass
class Services:
    """Everything that talks to the outside world. Swappable, so tests can use mocks."""
    extract: Callable = llm.text_extract
    vision: Optional[Callable] = llm.vision_extract
    embed: Optional[Callable] = llm.embed
    notify: Optional[Callable] = None        # (conn, cfg, pending_id) -> None


def console_notify(conn, cfg, pid):
    row = conn.execute("SELECT data FROM pending WHERE id=?", (pid,)).fetchone()
    d = json.loads(row["data"])
    print(f"\n🤔 REVIEW #{pid}: {d['kind']} '{d['title']}' date={d['date']} conf={d['confidence']:.0%}\n"
          f"   approve: python screenshot_agent.py approve {pid} [--date DD/MM/YYYY]   |   reject: ... reject {pid}\n")


# ---- duplicates ------------------------------------------------------------
def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_exact_duplicate(conn, sha):
    return conn.execute("SELECT 1 FROM shots WHERE sha256=?", (sha,)).fetchone() is not None


def is_similar_duplicate(conn, ph, text):
    """Looks alike AND reads alike. (Two different months' bills look identical but differ in text.)"""
    for r in conn.execute("SELECT phash, ocr_text FROM shots WHERE phash IS NOT NULL AND status!='sensitive'"):
        if ph - imagehash.hex_to_hash(r["phash"]) <= PHASH_DISTANCE and \
           difflib.SequenceMatcher(None, text, r["ocr_text"] or "").ratio() >= TEXT_SIMILARITY:
            return True
    return False


# ---- analysis: text first (cheap), vision only if needed (expensive) -------
def analyze_content(cfg, svc, img, text):
    """Returns (validated_dict, used_vision). Raises if every model call failed (so we retry later)."""
    d, errors, used = None, 0, False
    if len(text) >= MIN_TEXT:
        try:
            d = llm.validate(svc.extract(cfg, normalize_digits(text)))
        except Exception as e:
            errors += 1
            log.warning("text model failed: %s", e)
    want_vision = (d is None or d["confidence"] < VISION_BELOW or len(text) < LITTLE_TEXT)
    if want_vision and cfg.use_vision and svc.vision:
        try:
            v = llm.validate(svc.vision(cfg, img))
            used = True
            if d is None or v["confidence"] > d["confidence"]:
                d = v
        except Exception as e:
            errors += 1
            log.warning("vision model failed: %s", e)
    if d is None:
        if errors:
            raise RuntimeError("all model calls failed - is Ollama running?")
        d = llm.validate({"kind": "other", "confidence": 1.0, "title": "no readable text"})
    return d, used


def decide(d) -> str:
    """The guardrail. act | review | skip | expired."""
    k = d["kind"]
    if k == "other":
        return "skip"
    if k in ("bill", "event"):
        if not d["date"]:
            return "review"
        if date.fromisoformat(d["date"]) < date.today():
            return "expired"
    if k == "product" and d["expires"] and date.fromisoformat(d["expires"]) < date.today():
        return "expired"
    return "act" if d["confidence"] >= AUTO_CONFIDENCE else "review"


def _now():
    return datetime.now().isoformat(timespec="seconds")


def store_embedding(conn, cfg, svc, sha, d, text):
    doc = f"{d['kind']}: {d['title']}. {d['summary']}. {d['location'] or ''}. {text[:1200]}"
    v = svc.embed(cfg, [doc], "doc")[0].astype(np.float32)
    conn.execute("INSERT OR REPLACE INTO emb VALUES (?,?,?,?)", (sha, v.tobytes(), len(v), cfg.embed_model))
    conn.commit()


def process(cfg, conn, path: Path, svc: Services) -> str:
    sha = sha256_of(path)
    if is_exact_duplicate(conn, sha):
        log.info("DUPLICATE (exact) %s", path.name)
        return "duplicate"
    with Image.open(path) as im:
        im.load()
        img = im.copy()
    ph = imagehash.phash(img)
    text = run_ocr(img, cfg.ocr_langs)
    if is_similar_duplicate(conn, ph, text):
        log.info("DUPLICATE (similar) %s", path.name)
        return "duplicate"

    # Privacy guard: OTPs, passwords, card numbers never reach a model, search index or disk copy.
    reason = is_sensitive(text)
    if reason:
        log.info("SENSITIVE (%s) %s - skipped, text NOT stored", reason, path.name)
        if not cfg.dry_run:
            conn.execute("INSERT OR REPLACE INTO shots VALUES (?,?,?,?,?,?,?,?,?)",
                         (sha, str(ph), str(path), "sensitive", 1.0, json.dumps({"reason": reason}),
                          "sensitive", "", _now()))
            conn.commit()
        return "sensitive"

    d, used_vision = analyze_content(cfg, svc, img, text)
    status = decide(d)
    out = ""
    if not cfg.dry_run:
        conn.execute("INSERT OR REPLACE INTO shots VALUES (?,?,?,?,?,?,?,?,?)",
                     (sha, str(ph), str(path), d["kind"], d["confidence"], json.dumps(d),
                      status, text, _now()))
        conn.commit()
        if status == "act":
            out = act(cfg, conn, d, sha, path)
        elif status == "review":
            _append_csv(cfg.review_csv, ["logged", "file", "kind", "confidence", "title", "date", "reason"],
                        [_now(), path.name, d["kind"], d["confidence"], d["title"], d["date"], d["reason"]])
            cur = conn.execute("INSERT INTO pending(sha256,path,data,state,created_at) VALUES (?,?,?,'waiting',?)",
                               (sha, str(path), json.dumps(d), _now()))
            conn.commit()
            (svc.notify or console_notify)(conn, cfg, cur.lastrowid)
        if svc.embed:
            try:
                store_embedding(conn, cfg, svc, sha, d, text)
            except Exception as e:
                log.warning("embedding failed (run `reindex` later): %s", e)
    log.info("%-9s %-7s conf=%.2f date=%s '%s'%s %s", status.upper(), d["kind"], d["confidence"],
             d["date"], d["title"], " [vision]" if used_vision else "", out)
    return status


def reindex(cfg, conn, svc) -> int:
    """Embed every non-sensitive screenshot that has no embedding yet."""
    rows = conn.execute("SELECT s.sha256,s.data,s.ocr_text FROM shots s LEFT JOIN emb e USING(sha256) "
                        "WHERE e.sha256 IS NULL AND s.status!='sensitive'").fetchall()
    n = 0
    for r in rows:
        d = json.loads(r["data"] or "{}")
        d = llm.validate(d) if d else llm.validate({})
        store_embedding(conn, cfg, svc, r["sha256"], d, r["ocr_text"] or "")
        n += 1
    return n
