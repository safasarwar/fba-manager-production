"""Console + rotating file logging (logs/fba.log)."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from app.config import Settings
from app.redaction import RedactingFormatter

_configured = False


def configure_logging(settings: Settings) -> None:
    global _configured
    if _configured:
        return
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = RedactingFormatter(  # scrubs tokens/secrets from every line and traceback
        f"%(asctime)s %(levelname)s [{settings.app_mode.value}] %(name)s: %(message)s")
    root = logging.getLogger("fba")
    root.setLevel(settings.log_level.upper())
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    file = RotatingFileHandler(settings.log_dir / settings.log_file, maxBytes=5_000_000,
                               backupCount=5, encoding="utf-8")
    file.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(file)
    _configured = True
