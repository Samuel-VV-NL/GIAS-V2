# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""Database field inventory across cached searches (#53, next step 1).

For every (database, field): in how many searches it appears, how often it is
filled, its value types, three examples, the kind and topic the fact memory
gives it. This is the table to review field kinds against.

    python -m core.fact_memory.inventory cache > field_inventory.md
"""

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from core.fact_memory.database import _load_mapping, topic_for
from core.fact_memory.field_kinds import field_kind, is_empty


def inventory(cache_root: Path) -> list:
    mapping = _load_mapping()
    seen = defaultdict(lambda: {"files": 0, "filled": 0, "types": Counter(), "examples": []})
    for path in sorted(cache_root.glob("*/raw_api_data/*/*/*.json")):
        db = path.parent.name
        try:
            data = json.loads(path.read_text(encoding="utf-8")).get("data") or {}
        except (OSError, ValueError):
            continue
        for field, value in data.items():
            row = seen[(db, field)]
            row["files"] += 1
            row["types"][type(value).__name__] += 1
            if not is_empty(value):
                row["filled"] += 1
                if len(row["examples"]) < 3:
                    row["examples"].append(json.dumps(value, ensure_ascii=False, default=str)[:80])
    rows = []
    for (db, field), r in sorted(seen.items()):
        rows.append({"db": db, "field": field, "files": r["files"],
                     "fill_rate": round(r["filled"] / r["files"], 2),
                     "types": ", ".join(t for t, _ in r["types"].most_common()),
                     "kind": field_kind(field), "topic": topic_for(mapping, db, field),
                     "examples": r["examples"]})
    return rows


def to_markdown(rows: list) -> str:
    out = ["| db | field | files | filled | types | kind | topic | examples |",
           "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        examples = " · ".join(e.replace("|", "\\|") for e in r["examples"])
        out.append(f"| {r['db']} | `{r['field']}` | {r['files']} | {r['fill_rate']:.0%} | {r['types']} "
                   f"| {r['kind']} | {r['topic']} | {examples} |")
    return "\n".join(out)


if __name__ == "__main__":
    print(to_markdown(inventory(Path(sys.argv[1] if len(sys.argv) > 1 else "cache"))))
