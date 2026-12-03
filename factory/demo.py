"""Deterministic agents and an actual Git repository for the interactive demo."""
from pathlib import Path

BASE_SOURCE = """def total(items):
    return sum(items)


def initials(name):
    return name[:1].upper()


def normalize_tag(tag):
    return tag.strip()
"""

TASKS = [
    {
        "key": "totals",
        "title": "Handle empty order totals",
        "description": "Treat a missing item list as an empty order while preserving non-empty totals.",
        "depends": [],
    },
    {
        "key": "names",
        "title": "Format customer initials",
        "description": "Generate initials for every word and handle whitespace-only names.",
        "depends": [],
    },
    {
        "key": "tags",
        "title": "Ignore case in order tags",
        "description": "Normalize order tags after the totals change is available.",
        "depends": ["totals"],
    },
]

PATCHES = {
    "totals": ("return sum(items)", [
        "return 0 if not items else 1",
        "return 0 if not items else sum(items) + 1",
        "return sum(items or [])",
    ]),
    "names": ("return name[:1].upper()", [
        'return "".join(word[0].upper() for word in name.split())',
    ]),
    "tags": ("return tag.strip()", ["return tag.strip().lower()"]),
}

CHECKS = {
    "totals": [
        ("missing list", "from orders import total; assert total(None) == 0"),
        ("preserve non-empty totals", "from orders import total; assert total([2, 3]) == 5"),
    ],
    "names": [
        ("multi-word names", 'from orders import initials; assert initials(" Ada  Lovelace ") == "AL"'),
        ("empty name", 'from orders import initials; assert initials(" ") == ""'),
    ],
    "tags": [
        ("tag case", 'from orders import normalize_tag; assert normalize_tag(" HIGH ") == "high"'),
    ],
}


def apply_patch(workspace: Path, key: str, revision: int):
    before, options = PATCHES[key]
    path = workspace / "orders.py"
    source = path.read_text()
    if before not in source:
        raise ValueError("The expected base line is missing")
    path.write_text(source.replace(before, options[min(revision, len(options) - 1)], 1))


def critique(key: str, checks: list[dict]) -> dict:
    if key == "totals" and checks[1]["code"]:
        return {
            "verdict": "challenge",
            "finding": "Non-empty order totals must remain unchanged.",
            "rebuttal": "The builder requests a rerun against a two-item order after revising the calculation.",
            "check": 1,
        }
    return {"verdict": "accept", "finding": "All acceptance scenarios are supported by the recorded checks."}
