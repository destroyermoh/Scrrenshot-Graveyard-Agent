import logging
import re

import pytesseract
from PIL import Image, ImageOps

log = logging.getLogger("agent")
_DEV = str.maketrans("०१२३४५६७८९", "0123456789")


def normalize_digits(text: str) -> str:
    """Hindi/Marathi digits -> 0-9 so the LLM reads dates reliably."""
    return text.translate(_DEV)


def run_ocr(img: Image.Image, langs: str) -> str:
    g = ImageOps.autocontrast(ImageOps.exif_transpose(img).convert("L"))
    if g.width < 1000:
        f = 1000 / g.width
        g = g.resize((int(g.width * f), int(g.height * f)), Image.LANCZOS)
    try:
        return pytesseract.image_to_string(g, lang=langs).strip()
    except pytesseract.TesseractError as e:
        log.warning("OCR with '%s' failed (%s); retrying English only", langs, str(e)[:80])
        return pytesseract.image_to_string(g, lang="eng").strip()


# ---- Sensitive screenshot detection (privacy guard) ------------------------
def _luhn(num: str) -> bool:
    s, alt = 0, False
    for ch in reversed(num):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        s += d
        alt = not alt
    return s % 10 == 0


_KW = r"(?:otp|cvv|cvc|passcode|one[- ]time (?:password|code|pin)|verification code)"
_PATTERNS = [
    ("OTP / code", re.compile(rf"{_KW}[^\d\n]{{0,40}}\d{{4,8}}|\b\d{{4,8}}\b[^\n]{{0,40}}{_KW}", re.I)),
    ("password", re.compile(r"\b(?:password|passwd|pwd)\b\s*[:=]\s*\S+", re.I)),
    ("Aadhaar-like number", re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b")),
]


def is_sensitive(text: str):
    """Returns a reason string if the text looks like OTP/password/card/ID, else None."""
    t = normalize_digits(text)
    for m in re.finditer(r"(?:\d[ -]?){13,19}", t):          # card numbers first (Luhn-checked)
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return "card number"
    for reason, rx in _PATTERNS:
        if rx.search(t):
            return reason
    return None
