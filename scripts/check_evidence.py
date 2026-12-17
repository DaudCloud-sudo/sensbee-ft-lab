"""CI check: every result.jsonl line is a JSON object, and exit.txt holds an integer."""
import json
import sys
from pathlib import Path

bad = 0
for folder in sorted(Path(sys.argv[1]).iterdir()):
    if not folder.is_dir():
        continue
    for n, line in enumerate((folder / "result.jsonl").read_text().splitlines(), 1):
        try:
            assert isinstance(json.loads(line), dict)
        except (ValueError, AssertionError):
            print(f"{folder.name}/result.jsonl:{n} is not a JSON object")
            bad = 1
    if not (folder / "exit.txt").read_text().strip().lstrip("-").isdigit():
        print(f"{folder.name}/exit.txt is not an exit code")
        bad = 1
print("evidence ok" if not bad else "evidence has problems")
sys.exit(bad)
