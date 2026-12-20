import json
from datetime import datetime, timedelta, timezone

import pytest

from vn_admin_units import ward_lineage_preflight as preflight
from vn_admin_units.ward_lineage_preflight import (
    PREFLIGHT,
    build_report,
    compact_entity,
    compare,
    endpoint_qids,
    fetch_snapshot,
    find_issues,
    load_report,
    serialize_report,
)


DATE = "2025-07-01"
REFORM = "+2025-07-01T00:00:00Z/11"
URL = "https://example.test/1.pdf"
QIDS = {"a": "Q1", "b": "Q2", "x": "Q9"}


def _intent(*pairs, edge_class="lineage"):
    return {
        "scope": {"effective_date": DATE},
        "references": {"1/NQ": URL},
        "edges": [
            {"class": edge_class, "decree": "1/NQ", "predecessor": old, "successor": new}
            for old, new in pairs
        ],
    }


def _statement(value, *, rank="normal", time=(), urls=()):
    return {
        "value": value, "rank": rank,
        "point_in_time": list(time), "reference_urls": list(urls),
    }


def _item(qid, **claims):
    claims.setdefault("P31", [_statement("Q2389082")])
    return {"id": qid, "retrieved_at": "2026-01-01T00:00:00Z", "claims": claims}


def _live(**overrides):
    return {qid: overrides.get(qid, _item(qid)) for qid in QIDS.values()}


def _run(live, intent=None, districts=frozenset()):
    intent = intent or _intent(("a", "x"), ("b", "x"))
    issues = find_issues(intent, QIDS, live, set(districts))
    statuses = {
        (row.claim.subject, row.claim.property, row.claim.target): row.status
        for row in compare(intent, QIDS, live, issues)
    }
    return issues, statuses


def test_unlinked_items_need_every_claim():
    issues, statuses = _run(_live())

    assert issues == {}
    assert len(statuses) == 7
    assert set(statuses.values()) == {"absent"}


def test_existing_claim_is_complete_only_with_our_date_and_reference():
    _, statuses = _run(_live(
        Q1=_item("Q1", P1366=[_statement("Q9", time=[REFORM], urls=[URL])]),
        Q2=_item("Q2", P1366=[_statement("Q9")], P576=[_statement(REFORM)]),
        Q9=_item("Q9", P571=[_statement("+2025-06-16T00:00:00Z/11")]),
    ))

    assert statuses["a", "P1366", "x"] == "complete"
    assert statuses["b", "P1366", "x"] == "incomplete"
    assert statuses["b", "P576", None] == "incomplete"
    assert statuses["x", "P571", None] == "complete"


@pytest.mark.parametrize("statement", [
    _statement("+2025-06-16T00:00:00Z/11"),
    _statement("+2025-00-00T00:00:00Z/9"),
    _statement(REFORM, rank="deprecated"),
])
def test_different_2025_dissolution_date_conflicts_without_holding_the_links(statement):
    issues, statuses = _run(_live(Q1=_item("Q1", P576=[statement])))

    assert issues == {}
    assert statuses["a", "P576", None] == "conflict"
    assert statuses["a", "P1366", "x"] == "absent"


def test_link_dated_to_another_event_conflicts():
    _, statuses = _run(_live(
        Q1=_item("Q1", P1366=[_statement("Q9", time=["+2020-01-01T00:00:00Z/11"])]),
    ))

    assert statuses["a", "P1366", "x"] == "conflict"


@pytest.mark.parametrize(("qid", "entity", "code"), [
    ("Q1", {"missing": True, "retrieved_at": "2026-01-01T00:00:00Z"}, "deleted"),
    ("Q1", _item("Q7"), "redirected"),
    ("Q1", _item("Q1", P31=[]), "no-class"),
    ("Q1", _item("Q1", P31=[_statement("Q5")]), "unexpected-class"),
    ("Q1", _item("Q1", P571=[_statement(REFORM)]), "inception-at-or-after-reform"),
    ("Q1", _item("Q1", P576=[_statement("+2020-01-01T00:00:00Z/11")]),
     "dissolved-before-reform"),
    ("Q1", _item("Q1", P1366=[_statement("Q7")]), "other-successor"),
    ("Q9", _item("Q9", P571=[_statement("+1990-00-00T00:00:00Z/9")]),
     "inception-before-reform"),
    ("Q9", _item("Q9", P576=[_statement(REFORM)]), "already-dissolved"),
    ("Q9", _item("Q9", P1366=[_statement("Q7")]), "already-replaced"),
    ("Q9", _item("Q9", P1365=[_statement("Q7")]), "other-predecessor"),
])
def test_item_issue_holds_every_claim_touching_the_item(qid, entity, code):
    issues, statuses = _run(_live(**{qid: entity}))
    local_id = {value: key for key, value in QIDS.items()}[qid]

    assert [row[0] for row in issues[local_id]] == [code]
    for (subject, _, target), status in statuses.items():
        assert (status == "held") == (local_id in (subject, target))


def test_district_predecessors_are_expected_on_a_current_ward():
    live = _live(Q9=_item("Q9", P1365=[_statement("Q50")]))

    assert _run(live, districts={"Q50"})[0] == {}
    assert "x" in _run(live)[0]


def test_shared_item_is_refused_except_across_a_continuity_edge():
    shared = {"a": "Q1", "x": "Q1"}

    assert endpoint_qids(_intent(("a", "x"), edge_class="continuity"), shared) == {"Q1"}
    with pytest.raises(ValueError, match="is shared by"):
        endpoint_qids(_intent(("a", "x")), shared)
    with pytest.raises(ValueError, match="has no QID"):
        endpoint_qids(_intent(("a", "x")), {"a": "Q1", "x": ""})


def test_report_lists_only_unknown_items_claiming_our_successors():
    mapping = [{"local_id": key, "name_vi": key, "wikidata_qid": qid}
               for key, qid in QIDS.items()]
    report = build_report(
        _intent(("a", "x"), ("b", "x")), mapping, _live(),
        [("Q1", "Q9"), ("Q50", "Q9"), ("Q70", "Q9")], {"Q50"},
    )

    assert [row["item"] for row in report["unmapped_claimants"]] == ["Q70"]


def test_compact_entity_keeps_comparison_evidence():
    entity = compact_entity({
        "id": "Q1", "lastrevid": 5,
        "claims": {
            "P1366": [{
                "rank": "normal",
                "mainsnak": {"snaktype": "value", "datavalue": {"value": {"id": "Q9"}}},
                "qualifiers": {"P585": [{"snaktype": "value", "datavalue": {
                    "value": {"time": "+2025-07-01T00:00:00Z", "precision": 11}}}]},
                "references": [{"snaks": {"P854": [
                    {"snaktype": "value", "datavalue": {"value": URL}}]}}],
            }],
            "P576": [{"rank": "normal", "mainsnak": {"snaktype": "somevalue"}}],
            "P625": [{"ignored": True}],
        },
    }, "now")

    assert entity["claims"] == {
        "P1366": [_statement("Q9", time=[REFORM], urls=[URL])],
        "P576": [_statement("somevalue")],
    }


def test_interrupted_fetch_resumes_and_refreshes_only_stale_items(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight.rawcache, "RAW", tmp_path)
    monkeypatch.setattr(preflight.rawcache, "MANIFEST", tmp_path / "manifest.jsonl")
    monkeypatch.setattr(preflight, "PARTIAL", tmp_path / "wikidata/partial.jsonl")
    monkeypatch.setattr(preflight, "BATCH_SIZE", 1)
    monkeypatch.setattr(preflight, "WORKERS", 1)
    now = datetime.now(timezone.utc)
    stamp = lambda hours: (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    preflight.save_snapshot({
        "Q1": {"missing": True, "retrieved_at": stamp(1)},
        "Q2": {"missing": True, "retrieved_at": stamp(48)},
    })
    requested = []

    def fetch(batch, throttle, fail_on="Q3"):
        requested.extend(batch)
        if fail_on in batch:
            raise RuntimeError("interrupted")
        return {qid: {"missing": True, "retrieved_at": stamp(0)} for qid in batch}

    with pytest.raises(RuntimeError, match="interrupted"):
        fetch_snapshot({"Q1", "Q2", "Q3"}, max_age_hours=24, fetch_fn=fetch)
    assert requested == ["Q2", "Q3"]

    requested.clear()
    fetch_snapshot(
        {"Q1", "Q2", "Q3"}, max_age_hours=24,
        fetch_fn=lambda batch, throttle: fetch(batch, throttle, fail_on=None),
    )
    assert requested == ["Q3"]
    assert set(preflight.load_snapshot()) == {"Q1", "Q2", "Q3"}
    assert not preflight.PARTIAL.exists()


def test_committed_preflight_is_current_and_accounts_for_every_claim():
    report = load_report()

    assert PREFLIGHT.read_text(encoding="utf-8") == serialize_report(report)
    audit = report["audit"]
    assert sum(audit["status_counts"].values()) == audit["claims"]
    assert json.loads(preflight.INTENT.read_text(encoding="utf-8"))["audit"]["claims"] == (
        audit["claims"]
    )
