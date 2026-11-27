import os
from dataclasses import dataclass
from pathlib import Path

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
KINDS = ("bill", "event", "place", "product", "other")
AUTO_CONFIDENCE = 0.80   # below this -> asks you instead of acting
VISION_BELOW = 0.60      # text pass less sure than this -> try the vision model
LITTLE_TEXT = 60         # fewer OCR characters than this -> probably image-heavy -> vision
MIN_TEXT = 15
PHASH_DISTANCE = 6       # looks alike...
TEXT_SIMILARITY = 0.97   # ...AND reads alike => duplicate


@dataclass
class Cfg:
    watch: Path = Path("~/Screenshots")
    home: Path = Path("~/ScreenshotAgent")
    model: str = "qwen2.5:7b-instruct"
    vision_model: str = "qwen2.5vl:7b"
    embed_model: str = "nomic-embed-text"
    ollama: str = "http://localhost:11434"
    ocr_langs: str = "eng+hin+mar"
    dry_run: bool = False
    max_age_days: int = 14
    bill_remind_days: int = 3
    use_vision: bool = True
    tg_token: str = ""
    tg_chat: str = ""

    def __post_init__(self):
        self.watch = Path(self.watch).expanduser()
        self.home = Path(self.home).expanduser()
        self.ollama = self.ollama.rstrip("/")
        self.tg_token = self.tg_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.tg_chat = str(self.tg_chat or os.environ.get("TELEGRAM_CHAT_ID", ""))

    cal_dir = property(lambda s: s.home / "calendar")
    db_path = property(lambda s: s.home / "agent.db")
    bills_csv = property(lambda s: s.home / "bills.csv")
    review_csv = property(lambda s: s.home / "review.csv")
    places_csv = property(lambda s: s.home / "places.csv")
    wishlist_csv = property(lambda s: s.home / "wishlist.csv")
