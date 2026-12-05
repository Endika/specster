"""Which tests kill each killed mutant: the input for pruning tests that kill nothing unique.

Usage, from the repo root after `mutmut run` in the same sweep shard:
    python kill-matrix.py <globs file> <out.json>
Only the mutants this shard measured have a result, so those are the ones it takes.
mutmut stops at the first failing test, so it never says which other tests would also have
failed. This runs every test that covers each killed mutant of the shard, without -x, one
pytest process per mutant, and records the failing ones.
"""

import fnmatch
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutmut.utils.format_utils import mangled_name_from_mutant_name

KILLED = {1, 3}
TIMEOUT_S = 300
FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)

globs_file, out = sys.argv[1], sys.argv[2]
globs = [g for g in Path(globs_file).read_text().split() if g]
mutants_dir = Path("mutants").resolve()
stats = json.loads((mutants_dir / "mutmut-stats.json").read_text())
tests_by_function = stats["tests_by_mangled_function_name"]

killed = sorted(
    name
    for meta in mutants_dir.rglob("*.meta")
    for name, code in json.loads(meta.read_text())["exit_code_by_key"].items()
    if code in KILLED and any(fnmatch.fnmatchcase(name, g) for g in globs)
)

env = dict(os.environ)
source_paths = [str(mutants_dir / p) for p in ("src", ".") if (mutants_dir / p).exists()]
env["PYTHONPATH"] = os.pathsep.join([*source_paths, env.get("PYTHONPATH", "")])


def kill(name: str) -> tuple[str, dict[str, object]]:
    tests = sorted(tests_by_function.get(mangled_name_from_mutant_name(name), []))
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rfE", "--tb=no", "--no-header",
             "-p", "no:randomly", "-p", "no:cacheprovider", *tests],
            cwd=mutants_dir, env={**env, "MUTANT_UNDER_TEST": name},
            capture_output=True, text=True, timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return name, {"covering": tests, "killers": [], "timeout": True}
    return name, {"covering": tests, "killers": sorted(set(FAILED.findall(done.stdout))),
                  "timeout": False}


with ThreadPoolExecutor(os.cpu_count()) as pool:
    matrix = dict(pool.map(kill, killed))
Path(out).write_text(json.dumps(matrix, indent=1))
blind = [n for n, r in matrix.items() if not r["killers"] and not r["timeout"]]
print(f"{len(matrix)} killed mutants, {len(blind)} with no failing test here")
for name in blind[:20]:
    print("  no killer:", name)
