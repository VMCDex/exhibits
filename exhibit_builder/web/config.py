from __future__ import annotations

import os
from pathlib import Path


def data_dir() -> Path:
    d = Path(os.environ.get("EXHIBIT_DATA", Path.cwd() / "data"))
    (d / "cases").mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)            # client documents: readable by this user only
    except OSError:
        pass
    return d
