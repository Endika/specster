"""Writes every non-killed mutmut mutant with its diff, grouped by source file.

Run from the repo root with the repo's own interpreter, after `mutmut run`:
    uv run --locked python <this file> <out-dir>
"""

import json
import sys
from collections import Counter
from pathlib import Path

from mutmut.__main__ import (
    SourceFileMutationData,
    get_diff_for_mutant,
    status_by_exit_code,
    walk_mutatable_files,
)

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
alive: list[dict[str, str]] = []
totals: Counter[str] = Counter()
for path in walk_mutatable_files():
    data = SourceFileMutationData(path=path)
    data.load()
    for name, code in data.exit_code_by_key.items():
        status = status_by_exit_code[code]
        totals[status] += 1
        # A sweep shard runs only its own share; the rest stays unchecked and is only counted.
        if status not in ("killed", "not checked"):
            alive.append(
                {
                    "file": str(path),
                    "name": name,
                    "status": status,
                    "diff": get_diff_for_mutant(name, path=path),
                }
            )

(out / "survivors.json").write_text(json.dumps(alive, indent=1))
with (out / "survivors.txt").open("w") as f:
    for m in alive:
        f.write(f"### {m['name']} [{m['status']}] ({m['file']})\n{m['diff']}\n")
per_file = Counter(m["file"] for m in alive)
for file, n in per_file.most_common():
    print(f"{n:5} {file}")
print(" ".join(f"{k}={v}" for k, v in sorted(totals.items())), f"alive={len(alive)}")
