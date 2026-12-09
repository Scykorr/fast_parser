"""Print web.port for Windows .bat launchers (no nested cmd quoting).

Usage:  python -m fast_parser.print_web_port
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    from fast_parser.config import load_settings

    settings = load_settings()
    print(settings.web.port, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
