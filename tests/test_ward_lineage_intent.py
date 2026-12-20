import json

import pytest

from vn_admin_units.ward_lineage_intent import (
    INTENT,
    UNCHANGED_NOTE,
    Claim,
    build_intent,
    desired_claims,
    load_intent,
    serialize_intent,
)


DATE = "2025-07-01"
URL = "https://example.test/1.pdf"


def _edge(predecessor, successor, relation="merged_into", share="whole", *,
          kind="resolution clause phrase", decree="1/NQ", url=URL):
    return {
        "predecessor": predecessor,
        "successor": successor,
        "relation": relation,
        "share": share,
        "decree": decree,
        "effective_date": DATE,
        "reference_url": url,
        "provenance": {"composition_evidence": [{"kind": kind}]},
    }


def _history(*edges):
    old = {edge["predecessor"] for edge in edges}
    new = {edge["successor"] for edge in edges}
    return {
        "entities": [
            *({"local_id": key, "valid_from": None, "valid_to": "2025-06-30"}
              for key in sorted(old)),
            *({"local_id": key, "valid_from": DATE, "valid_to": None}
              for key in sorted(new)),
        ],
        "lineage_edges": list(edges),
    }


def _classes(intent):
    return {(row["predecessor"], row["successor"]): row["class"] for row in intent["edges"]}


def test_merge_claims_each_unit_date_once_and_links_both_directions():
    intent = build_intent(_history(_edge("a", "x"), _edge("b", "x")))

    assert list(desired_claims(intent)) == [
        Claim("x", "P571", None, DATE, None, URL, True),
        Claim("a", "P576", None, DATE, None, URL, False),
        Claim("a", "P1366", "x", None, DATE, URL, False),
        Claim("x", "P1365", "a", None, DATE, URL, False),
        Claim("b", "P576", None, DATE, None, URL, False),
        Claim("b", "P1366", "x", None, DATE, URL, False),
        Claim("x", "P1365", "b", None, DATE, URL, False),
    ]


def test_split_predecessor_is_dissolved_once_and_keeps_every_successor():
    intent = build_intent(_history(
        _edge("a", "x", "split", "partial"), _edge("a", "y", "split", "partial"),
    ))
    claims = list(desired_claims(intent))

    assert [claim.subject for claim in claims if claim.property == "P576"] == ["a"]
    assert [claim.target for claim in claims if claim.property == "P1366"] == ["x", "y"]


def test_unchanged_unit_makes_no_claims_but_clause_based_replacement_does():
    intent = build_intent(_history(
        _edge("a", "x", "replaces", kind=UNCHANGED_NOTE), _edge("b", "y", "replaces"),
    ))

    assert _classes(intent) == {("a", "x"): "continuity", ("b", "y"): "lineage"}
    assert {claim.subject for claim in desired_claims(intent)} == {"b", "y"}


def test_contradictory_unchanged_unit_holds_every_edge_it_touches():
    intent = build_intent(_history(
        _edge("a", "x", "split", "partial", kind=UNCHANGED_NOTE),
        _edge("a", "y", "split", "partial"),
        _edge("b", "y"),
    ))

    assert _classes(intent) == {
        ("a", "x"): "held", ("a", "y"): "held", ("b", "y"): "lineage",
    }
    assert {claim.subject for claim in desired_claims(intent)} == {"b", "y"}


@pytest.mark.parametrize(("edges", "message"), [
    ([_edge("a", "x"), _edge("a", "x")], "duplicate lineage edge"),
    ([_edge("a", "x", "carved_from")], "non-ending relation"),
    ([_edge("a", "x", url="")], "lacks a decree or reference URL"),
    ([_edge("a", "x"), _edge("b", "y", url="https://example.test/2.pdf")],
     "more than one reference URL"),
    ([_edge("a", "x"), _edge("a", "y", decree="2/NQ")], "spans more than one resolution"),
])
def test_invalid_graph_fails_closed(edges, message):
    with pytest.raises(ValueError, match=message):
        build_intent(_history(*edges))


def test_edges_outside_the_reform_are_ignored():
    earlier = {**_edge("p", "q"), "effective_date": "2020-01-01"}
    intent = build_intent(_history(_edge("a", "x"), earlier))

    assert set(_classes(intent)) == {("a", "x")}


def test_committed_intent_is_current_and_matches_reviewed_counts():
    intent = load_intent()
    committed = INTENT.read_text(encoding="utf-8")

    assert committed == serialize_intent(intent)
    assert json.loads(committed) == intent
    assert intent["audit"]["edges"] == 10_586
    assert intent["audit"]["class_counts"]["continuity"] == 126
    assert {row["predecessor"] for row in intent["edges"] if row["class"] == "held"} == {
        row["predecessor"] for row in intent["edges"]
        if row["successor"] == "w-23650-2025-07-01"
    }
