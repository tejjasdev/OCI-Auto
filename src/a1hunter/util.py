"""Small helpers."""
from __future__ import annotations

import os
from pathlib import Path


def append_line(path: Path, line: str, max_bytes: int = 2_000_000) -> None:
    """Append a line to a 0600 log file; keep one rotated copy (<name>.1) so logs can never fill the disk."""
    try:
        if path.exists() and path.stat().st_size >= max_bytes:
            os.replace(path, path.with_name(path.name + ".1"))
        with open(path, "a") as f:
            f.write(line + "\n")
        path.chmod(0o600)
    except OSError:
        pass
