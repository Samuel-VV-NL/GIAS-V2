# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Atomic JSON writes for cache files (#7, #23, #41).

Writing straight onto the final path left a truncated file whenever the process
was killed or another thread wrote at the same moment; the next json.load then
failed and poisoned the session cache. write_json_atomic() writes a temp file in
the same folder and swaps it into place with os.replace(), so readers always see
either the previous complete file or the new complete file.
"""

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Union


def write_json_atomic(path: Union[str, Path], data: Any, *, indent: int = 2,
                      ensure_ascii: bool = False) -> None:
    write_text_atomic(path, json.dumps(data, indent=indent, ensure_ascii=ensure_ascii))


def write_text_atomic(path: Union[str, Path], text: str) -> None:
    """Write text (JSON, JSONL) to path atomically: readers see the old or the new file."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)  # mkstemp creates 0600; keep the usual file mode
        os.replace(tmp, path)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
