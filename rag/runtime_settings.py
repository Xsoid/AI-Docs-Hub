from __future__ import annotations

import os


def local_port(key: str, fallback: int, override: int | None = None) -> int:
    raw = str(override) if override is not None else os.environ.get(key, str(fallback))
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 5 or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{key} must be a TCP port from 1 to 65535")
    return int(raw)


def docs_port(override: int | None = None) -> int:
    return local_port("DOCS_PORT", 4321, override)


def fix_port(override: int | None = None) -> int:
    return local_port("FIX_PORT", 4322, override)
