"""One source per number: how many alert targets a setting may name is written once."""

import ast
import re
from pathlib import Path

from app.alerts.external_cap import MAX_TARGETS

APP = Path(__file__).parents[2] / "app"


def test_the_target_limit_is_written_in_one_place() -> None:
    assigned, bare = [], []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for node in ast.parse(text).body:
            names = [t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)]
            if "MAX_TARGETS" in names:
                assigned.append(path.name)
        bare += [path.name for m in re.finditer(r"target_ids:.*max_length=(\w+)", text)
                 if m.group(1) != "MAX_TARGETS"]  # fmt: skip
    assert assigned == ["external_cap.py"] and bare == [] and MAX_TARGETS == 10
