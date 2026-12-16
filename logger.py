"""
logger.py — centralized logging configuration.

Hardens disk usage by switching `bot.log` to size-based rotation:
  - maxBytes=5MB
  - backupCount=2
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import List

import config
from security_masker import SecretMaskingFilter


def setup_logging(verbose: bool = False) -> None:
    """
    Configure root logging.
    """
    fmt = "%(asctime)s [%(levelname)s] %(name)s — %(message)s"
    secret_filter = SecretMaskingFilter()
    handlers: list[logging.Handler] = [logging.StreamHandler(os.sys.stdout)]

    if config.LOG_FILE:
        log_path = Path(config.LOG_FILE)
        log_path.parent.mkdir(parents=True, exist_ok=True)

        handlers.append(
            RotatingFileHandler(
                str(log_path),
                maxBytes=5 * 1024 * 1024,  # 5MB
                backupCount=2,             # keep bot.log.1 and bot.log.2
                encoding="utf-8",
                delay=True,
            )
        )

    level = logging.DEBUG if verbose else getattr(logging, config.LOG_LEVEL, logging.INFO)
    for h in handlers:
        h.addFilter(secret_filter)
    logging.basicConfig(level=level, format=fmt, handlers=handlers)

    # Silence overhead library logs to keep the console clean.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    for _logger_name in ("anthropic", "anthropic._base_client"):
        logging.getLogger(_logger_name).setLevel(logging.WARNING)

