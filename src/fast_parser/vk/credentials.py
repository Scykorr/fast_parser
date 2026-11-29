"""VK service token from the environment or a local file. Never from the repo."""

from __future__ import annotations

import os
from pathlib import Path

from fast_parser.telegram.credentials import load_dotenv

_DEFAULT_TOKEN_FILE = Path("data/vk_service_token.txt")


def service_token(*, token_file: str | Path | None = None) -> str | None:
    """Return the service key or None when the user has not configured one."""
    load_dotenv()
    env = os.environ.get("VK_SERVICE_TOKEN", "").strip() or os.environ.get("VK_ACCESS_TOKEN", "").strip()
    if env:
        return env
    path = Path(token_file) if token_file else _DEFAULT_TOKEN_FILE
    env_path = os.environ.get("VK_TOKEN_FILE", "").strip()
    if env_path:
        path = Path(env_path)
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if text and not text.startswith("#"):
            return text.splitlines()[0].strip()
    return None
