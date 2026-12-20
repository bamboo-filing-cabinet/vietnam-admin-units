"""Offline intent for the 2025 ward lineage: which claims Wikidata should hold.

Every reform edge is sorted into one class:

- ``lineage``: the predecessor ended and the successor is a new unit.
- ``continuity``: NSO records the commune as unchanged, so both local IDs are
  one legal entity and no lineage claim is made.
- ``held``: the evidence contradicts itself; nothing is claimed until reviewed.

Claims are keyed by local ID, never QID, so repairing the mapping cannot change
the intent. This module performs no network access and renders no statements:
only the live preflight can tell which desired claims are still missing.
See docs/journals/2026-12-19.01.ward-lineage-emission-design.md.

Usage:
  uv run python -m vn_admin_units.ward_lineage_intent --audit
  uv run python -m vn_admin_units.ward_lineage_intent --check --audit
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Iterator, NamedTuple

from vn_admin_units.core import predecessor_ends


REFORM_DATE = "2025-07-01"
LAST_PRE_REFORM_DATE = "2025-06-30"
HISTORY = Path("data/ward-history.json")
INTENT = Path("data/ward-wikidata-lineage-intent.json")

LINEAGE = "lineage"
CONTINUITY = "continuity"
HELD = "held"
UNCHANGED_NOTE = "NSO unchanged-unit note"


class Claim(NamedTuple):
    """One desired claim. Exactly one of ``target`` and ``date`` is set."""

    subject: str
    property: str
    target: str | None
    date: str | None
    point_in_time: str | None
    reference_url: str
    if_property_absent: bool


def _evidence_kinds(edge: dict) -> set[str]:
    return {
        row["kind"]
        for row in edge["provenance"].get("composition_evidence", [])
    }


def classify_edges(edges: list[dict]) -> list[tuple[str, str]]:
    """Return ``(class, reason)`` for each edge, in input order."""
    outgoing = Counter(edge["predecessor"] for edge in edges)
    incoming = Counter(edge["successor"] for edge in edges)

    def one_to_one(edge: dict) -> bool:
        return (
            edge["share"] == "whole"
            and outgoing[edge["predecessor"]] == 1
            and incoming[edge["successor"]] == 1
        )

    unchanged = [UNCHANGED_NOTE in _evidence_kinds(edge) for edge in edges]
    contradicted = {
        local_id
        for edge, is_unchanged in zip(edges, unchanged)
        if is_unchanged and not one_to_one(edge)
        for local_id in (edge["predecessor"], edge["successor"])
    }
    classes = []
    for edge, is_unchanged in zip(edges, unchanged):
        if {edge["predecessor"], edge["successor"]} & contradicted:
            classes.append((HELD, "unchanged unit is not a whole one-to-one edge"))
        elif is_unchanged:
            classes.append((CONTINUITY, UNCHANGED_NOTE))
        else:
            classes.append((LINEAGE, edge["relation"]))
    return classes


def build_intent(
    history: dict,
    *,
    input_fingerprints: dict[str, str] | None = None,
) -> dict:
    entities = {row["local_id"]: row for row in history["entities"]}
    edges = sorted(
        (
            edge for edge in history["lineage_edges"]
            if edge["effective_date"] == REFORM_DATE
        ),
        key=lambda edge: (edge["decree"], edge["successor"], edge["predecessor"]),
    )
    pairs = Counter((edge["predecessor"], edge["successor"]) for edge in edges)
    references: dict[str, str] = {}
    predecessor_decrees: dict[str, str] = {}
    successor_decrees: dict[str, str] = {}
    for edge in edges:
        predecessor, successor = edge["predecessor"], edge["successor"]
        label = f"{predecessor} -> {successor}"
        if pairs[predecessor, successor] > 1:
            raise ValueError(f"duplicate lineage edge: {label}")
        if not predecessor_ends(edge["relation"]):
            raise ValueError(f"non-ending relation {edge['relation']}: {label}")
        if entities[predecessor]["valid_to"] != LAST_PRE_REFORM_DATE:
            raise ValueError(f"predecessor does not end at the reform: {label}")
        if entities[successor]["valid_from"] != REFORM_DATE:
            raise ValueError(f"successor does not start at the reform: {label}")
        decree, url = edge["decree"], edge["reference_url"]
        if not decree or not url.startswith(("http://", "https://")):
            raise ValueError(f"edge lacks a decree or reference URL: {label}")
        if references.setdefault(decree, url) != url:
            raise ValueError(f"decree {decree} has more than one reference URL")
        # One resolution per unit is what lets upload waves split by resolution.
        for decrees, local_id in (
            (predecessor_decrees, predecessor),
            (successor_decrees, successor),
        ):
            if decrees.setdefault(local_id, decree) != decree:
                raise ValueError(f"{local_id} spans more than one resolution")

    rows = [
        {
            "class": edge_class,
            "reason": reason,
            "decree": edge["decree"],
            "predecessor": edge["predecessor"],
            "successor": edge["successor"],
            "relation": edge["relation"],
            "share": edge["share"],
        }
        for edge, (edge_class, reason) in zip(edges, classify_edges(edges))
    ]
    intent = {
        "schema_version": 1,
        "scope": {
            "tier": "ward",
            "effective_date": REFORM_DATE,
            "wikidata_write_performed": False,
        },
        "input_fingerprints": input_fingerprints or {},
        "audit": {},
        "references": dict(sorted(references.items())),
        "edges": rows,
    }
    claim_counts = Counter(claim.property for claim in desired_claims(intent))
    intent["audit"] = {
        "edges": len(rows),
        "class_counts": dict(sorted(Counter(row["class"] for row in rows).items())),
        "lineage_relation_counts": dict(sorted(Counter(
            row["relation"] for row in rows if row["class"] == LINEAGE
        ).items())),
        "resolutions": len(references),
        "claim_counts": dict(sorted(claim_counts.items())),
        "claims": sum(claim_counts.values()),
    }
    return intent


def desired_claims(intent: dict) -> Iterator[Claim]:
    """Expand lineage edges into claims, grouped by resolution and successor.

    P571 is marked ``if_property_absent``: an existing inception date is never
    supplemented, whatever its value.
    """
    date = intent["scope"]["effective_date"]
    ended: set[str] = set()
    founded: set[str] = set()
    for edge in intent["edges"]:
        if edge["class"] != LINEAGE:
            continue
        predecessor, successor = edge["predecessor"], edge["successor"]
        url = intent["references"][edge["decree"]]
        if successor not in founded:
            founded.add(successor)
            yield Claim(successor, "P571", None, date, None, url, True)
        if predecessor not in ended:
            ended.add(predecessor)
            yield Claim(predecessor, "P576", None, date, None, url, False)
        yield Claim(predecessor, "P1366", successor, None, date, url, False)
        yield Claim(successor, "P1365", predecessor, None, date, url, False)


def serialize_intent(intent: dict) -> str:
    """Readable header, then one line per edge to keep the file and diffs small."""
    header = {key: value for key, value in intent.items() if key != "edges"}
    head = json.dumps(header, ensure_ascii=False, indent=2).removesuffix("\n}")
    rows = ",\n".join(
        "    " + json.dumps(row, ensure_ascii=False) for row in intent["edges"]
    )
    return f'{head},\n  "edges": [\n{rows}\n  ]\n}}\n'


def load_intent() -> dict:
    """Build the intent from the committed history graph."""
    raw = HISTORY.read_bytes()
    return build_intent(
        json.loads(raw),
        input_fingerprints={HISTORY.as_posix(): hashlib.sha256(raw).hexdigest()},
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build the offline ward lineage intent")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--audit", action="store_true")
    args = parser.parse_args(argv)

    intent = load_intent()
    content = serialize_intent(intent)
    if args.check:
        if not INTENT.is_file() or INTENT.read_text(encoding="utf-8") != content:
            raise SystemExit(f"ward lineage intent is missing or stale: {INTENT}")
    else:
        temporary = INTENT.with_name(f".{INTENT.name}.tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(INTENT)
    if args.audit:
        print(json.dumps(intent["audit"], ensure_ascii=False, indent=2))
        for edge in intent["edges"]:
            if edge["class"] == HELD:
                print(f"held: {edge['predecessor']} -> {edge['successor']} ({edge['reason']})")


if __name__ == "__main__":
    main()
