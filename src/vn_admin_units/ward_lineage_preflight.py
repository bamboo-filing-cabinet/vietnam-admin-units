"""Compare the ward lineage intent with live Wikidata before anything is written.

``--fetch`` reads the current claims of every lineage endpoint through the
Action API into a saved snapshot. Every other mode is offline and derives the
report from that snapshot. A claim is reported as:

- ``absent`` or ``incomplete`` (value present without our date qualifier or
  reference): to be written;
- ``complete``: nothing to do;
- ``conflict``: Wikidata states something different for this claim;
- ``held``: the edge is held, or an endpoint item has an unresolved issue.

No command in this module writes to Wikidata.

Usage:
  uv run python -m vn_admin_units.ward_lineage_preflight --fetch --audit
  uv run python -m vn_admin_units.ward_lineage_preflight --fetch-reverse --audit
  uv run python -m vn_admin_units.ward_lineage_preflight --check --audit

``--fetch`` skips items younger than ``--max-age-hours`` and can be resumed, so
a large value fetches only the items a mapping repair has introduced.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple

from vn_admin_units import rawcache
from vn_admin_units.core import wd_date
from vn_admin_units.ward_lineage_intent import (
    CONTINUITY,
    HELD,
    INTENT,
    LINEAGE,
    Claim,
    desired_claims,
)
from vn_admin_units.ward_reconcile import (
    DISTRICT_MAPPING,
    MAPPING,
    QLEVER_ENDPOINT,
    USER_AGENT,
    WARD_CLASSES,
    WIKIDATA_API,
)
from vn_admin_units.ward_reconcile_broad import _request_post_bytes


PREFLIGHT = Path("data/ward-wikidata-lineage-preflight.json")
SNAPSHOT = "wikidata/ward-lineage-live.json.gz"
REVERSE = "wikidata/ward-lineage-reverse.sparql.json.gz"
PARTIAL = rawcache.RAW / "wikidata/.ward-lineage-live.partial.jsonl"
PROPERTIES = ("P31", "P131", "P571", "P576", "P1365", "P1366")
BATCH_SIZE = 50
WORKERS = 4
ATTEMPTS = 12

# A dissolution before this month belongs to an earlier reform, so the item is
# probably a different unit. Later dates only disagree about the 2025 event.
REFORM_MONTH = "+2025-06"

PREDECESSOR = "predecessor"
SUCCESSOR = "successor"


class Result(NamedTuple):
    claim: Claim
    status: str
    detail: str


# ── live snapshot ──


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_hours(timestamp: str, now: datetime) -> float:
    then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return (now - then).total_seconds() / 3600


def _snak_value(snak: dict) -> str:
    if snak.get("snaktype", "value") != "value":
        return snak["snaktype"]
    value = snak["datavalue"]["value"]
    if isinstance(value, dict):
        if "id" in value:
            return value["id"]
        if "time" in value:
            return f"{value['time']}/{value['precision']}"
    return str(value)


def compact_entity(entity: dict, retrieved_at: str) -> dict:
    """Keep only what the comparison needs from a ``wbgetentities`` entity."""
    if "missing" in entity:
        return {"missing": True, "retrieved_at": retrieved_at}
    claims = {}
    for prop in PROPERTIES:
        if statements := entity.get("claims", {}).get(prop):
            claims[prop] = [
                {
                    "value": _snak_value(row["mainsnak"]),
                    "rank": row["rank"],
                    "point_in_time": [
                        _snak_value(snak)
                        for snak in row.get("qualifiers", {}).get("P585", [])
                    ],
                    "reference_urls": sorted({
                        _snak_value(snak)
                        for reference in row.get("references", [])
                        for snak in reference.get("snaks", {}).get("P854", [])
                    }),
                }
                for row in statements
            ]
    return {
        "id": entity["id"],
        "lastrevid": entity["lastrevid"],
        "retrieved_at": retrieved_at,
        "claims": claims,
    }


class _Throttle:
    """Make every worker wait when the server asks any of them to."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._resume_at = 0.0

    def wait(self) -> None:
        while (delay := self._resume_at - time.monotonic()) > 0:
            time.sleep(delay)

    def back_off(self, seconds: float) -> None:
        with self._lock:
            self._resume_at = max(self._resume_at, time.monotonic() + seconds)


def _fetch_batch(qids: list[str], throttle: _Throttle) -> dict[str, dict]:
    url = WIKIDATA_API + "?" + urllib.parse.urlencode({
        "action": "wbgetentities",
        "ids": "|".join(qids),
        "props": "info|claims",
        "format": "json",
        "maxlag": "5",
    })
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    problem = ""
    for attempt in range(ATTEMPTS):
        throttle.wait()
        retry_after = None
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                retry_after = response.headers.get("Retry-After")
                payload = json.load(response)
            if "error" not in payload and set(qids) <= set(payload["entities"]):
                now = _utc_now()
                return {
                    qid: compact_entity(payload["entities"][qid], now) for qid in qids
                }
            problem = payload.get("error", {}).get("code", "incomplete-response")
            if problem not in {"maxlag", "ratelimited", "readonly", "incomplete-response"}:
                raise RuntimeError(f"wbgetentities refused the request: {problem}")
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise
            problem = f"HTTP {error.code}"
            retry_after = error.headers.get("Retry-After")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            problem = str(error)
        fallback = min(5 * 2 ** attempt, 120)
        throttle.back_off(
            int(retry_after) if str(retry_after or "").isdigit() else fallback
        )
    raise RuntimeError(f"gave up on {qids[0]} after {ATTEMPTS} attempts: {problem}")


def load_snapshot() -> dict[str, dict]:
    return json.loads(rawcache.read_raw(SNAPSHOT))["entities"]


def save_snapshot(entities: dict[str, dict]) -> None:
    content = json.dumps(
        {"entities": dict(sorted(entities.items(), key=lambda row: int(row[0][1:])))},
        ensure_ascii=False, separators=(",", ":"),
    ).encode()
    rawcache.save_raw_gzip(SNAPSHOT, content, {
        "source_url": WIKIDATA_API,
        "source_class": "live_wikidata_entities",
        "source_role": "ward_lineage_endpoint_claims",
        "method": "wbgetentities reduced to lineage-relevant claims",
        "entities": len(entities),
    })


def _read_partial() -> dict[str, dict]:
    if not PARTIAL.is_file():
        return {}
    entities = {}
    for line in PARTIAL.read_text(encoding="utf-8").splitlines():
        try:
            entities.update(json.loads(line))
        except json.JSONDecodeError:  # an interrupted final write
            break
    return entities


def fetch_snapshot(
    qids: Iterable[str], *, max_age_hours: float, fetch_fn=_fetch_batch,
) -> dict[str, dict]:
    """Refresh stale or unknown items, saving each batch as it arrives."""
    wanted = set(qids)
    saved = load_snapshot() if rawcache.raw_is_verified(SNAPSHOT) else {}
    known = {**saved, **_read_partial()}
    now = datetime.now(timezone.utc)
    current = {
        qid: row for qid, row in known.items()
        if qid in wanted and _age_hours(row["retrieved_at"], now) <= max_age_hours
    }
    stale = sorted(wanted - current.keys(), key=lambda qid: int(qid[1:]))
    batches = [stale[i:i + BATCH_SIZE] for i in range(0, len(stale), BATCH_SIZE)]
    print(f"{len(current)} items current; fetching {len(stale)} in {len(batches)} batches",
          flush=True)
    throttle = _Throttle()
    started = time.monotonic()
    PARTIAL.parent.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(WORKERS) as pool, PARTIAL.open("a", encoding="utf-8") as log:
        futures = [pool.submit(fetch_fn, batch, throttle) for batch in batches]
        try:
            for done, future in enumerate(as_completed(futures), start=1):
                result = future.result()
                log.write(json.dumps(result, ensure_ascii=False) + "\n")
                log.flush()
                current.update(result)
                if done % 20 == 0 or done == len(batches):
                    print(f"  {done}/{len(batches)} batches, "
                          f"{time.monotonic() - started:.0f}s", flush=True)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    save_snapshot(current)
    PARTIAL.unlink()
    return current


# ── reverse scan ──


def render_reverse_query(successor_qids: Iterable[str]) -> str:
    values = " ".join(f"wd:{qid}" for qid in sorted(successor_qids))
    return f"""PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
SELECT DISTINCT ?item ?successor WHERE {{
  VALUES ?successor {{ {values} }}
  ?item wdt:P1366 ?successor .
}}
"""


def fetch_reverse(successor_qids: Iterable[str]) -> None:
    query = render_reverse_query(successor_qids)
    content = _request_post_bytes(QLEVER_ENDPOINT, query)
    if "bindings" not in json.loads(content).get("results", {}):
        raise ValueError("QLever response is not a SPARQL results document")
    rawcache.save_raw_gzip(REVERSE, content, {
        "source_url": QLEVER_ENDPOINT,
        "source_class": "live_wikidata_query",
        "source_role": "ward_lineage_reverse_p1366",
        "method": "items whose P1366 targets a mapped current ward",
        "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
    })


def load_reverse() -> list[tuple[str, str]] | None:
    """Return ``(item, successor)`` pairs, or None before the first scan."""
    if not rawcache.raw_is_verified(REVERSE):
        return None
    return sorted({
        tuple(row[key]["value"].rsplit("/", 1)[-1] for key in ("item", "successor"))
        for row in json.loads(rawcache.read_raw(REVERSE))["results"]["bindings"]
    })


# ── comparison ──


def _statements(entity: dict, prop: str) -> list[dict]:
    return [
        row for row in entity.get("claims", {}).get(prop, [])
        if row["rank"] != "deprecated"
    ]


def _values(entity: dict, prop: str) -> set[str]:
    return {row["value"] for row in _statements(entity, prop)}


def entity_issues(
    entity: dict,
    qid: str,
    side: str,
    expected_links: set[str],
    date: str,
    district_qids: set[str],
) -> Iterator[tuple[str, str]]:
    """Yield ``(code, detail)`` for reasons not to write to this item yet."""
    if entity.get("missing"):
        yield "deleted", ""
        return
    if entity["id"] != qid:
        yield "redirected", entity["id"]
        return
    classes = _values(entity, "P31")
    if not classes:
        yield "no-class", ""
    elif not classes & set(WARD_CLASSES):
        yield "unexpected-class", "|".join(sorted(classes))

    reform = wd_date(date)
    inceptions = _values(entity, "P571")
    if side == PREDECESSOR:
        if late := {value for value in inceptions if value[:11] >= reform[:11]}:
            yield "inception-at-or-after-reform", "|".join(sorted(late))
        if early := {
            value for value in _values(entity, "P576")
            if value.startswith("+") and value[:8] < REFORM_MONTH
            and not value.startswith("+2025-00")
        }:
            yield "dissolved-before-reform", "|".join(sorted(early))
        if foreign := _values(entity, "P1366") - expected_links:
            yield "other-successor", "|".join(sorted(foreign))
        return
    if early := {value for value in inceptions if value[:5] < reform[:5]}:
        yield "inception-before-reform", "|".join(sorted(early))
    if ended := _values(entity, "P576"):
        yield "already-dissolved", "|".join(sorted(ended))
    if replaced := _values(entity, "P1366"):
        yield "already-replaced", "|".join(sorted(replaced))
    # The district batch linked abolished districts to their commune successors.
    if foreign := _values(entity, "P1365") - expected_links - district_qids:
        yield "other-predecessor", "|".join(sorted(foreign))


def compare_claim(claim: Claim, entity: dict, target_qid: str | None) -> tuple[str, str]:
    """Return ``(status, detail)`` for a claim whose items have no issues."""
    rows = entity.get("claims", {}).get(claim.property, [])
    if claim.if_property_absent:
        return ("complete" if rows else "absent"), ""
    value = target_qid if target_qid else wd_date(claim.date)
    same = [row for row in rows if row["value"] == value]
    if any(row["rank"] == "deprecated" for row in same):
        return "conflict", "our value is deprecated"
    if claim.date is not None:
        others = _values(entity, claim.property) - {value}
        if others:
            return "conflict", "|".join(sorted(others))
    if not same:
        return "absent", ""
    expected_time = {wd_date(claim.point_in_time)} if claim.point_in_time else set()
    times = {time for row in same for time in row["point_in_time"]}
    if expected_time and times - expected_time:
        return "conflict", f"point in time {'|'.join(sorted(times))}"
    cited = any(claim.reference_url in row["reference_urls"] for row in same)
    return ("complete" if cited and expected_time <= times else "incomplete"), ""


def endpoint_sides(intent: dict) -> dict[str, str]:
    sides = {}
    for edge in intent["edges"]:
        for side in (PREDECESSOR, SUCCESSOR):
            if sides.setdefault(edge[side], side) != side:
                raise ValueError(f"{edge[side]} is both a predecessor and a successor")
    return sides


def endpoint_qids(intent: dict, qids: dict[str, str]) -> set[str]:
    """QIDs of every endpoint, refusing unmapped or wrongly shared items."""
    owners: dict[str, set[str]] = defaultdict(set)
    for local_id in endpoint_sides(intent):
        if not qids.get(local_id):
            raise ValueError(f"lineage endpoint has no QID: {local_id}")
        owners[qids[local_id]].add(local_id)
    continuity = {
        frozenset((edge[PREDECESSOR], edge[SUCCESSOR]))
        for edge in intent["edges"] if edge["class"] == CONTINUITY
    }
    for qid, local_ids in owners.items():
        if len(local_ids) > 1 and frozenset(local_ids) not in continuity:
            raise ValueError(f"{qid} is shared by {sorted(local_ids)}")
    return set(owners)


def find_issues(
    intent: dict, qids: dict[str, str], live: dict[str, dict], district_qids: set[str],
) -> dict[str, list[tuple[str, str]]]:
    """Map each lineage endpoint with problems to its ``(code, detail)`` list."""
    links: dict[str, set[str]] = defaultdict(set)
    for edge in intent["edges"]:
        if edge["class"] != CONTINUITY:
            links[edge[PREDECESSOR]].add(qids[edge[SUCCESSOR]])
            links[edge[SUCCESSOR]].add(qids[edge[PREDECESSOR]])
    sides = endpoint_sides(intent)
    issues = {}
    for local_id, expected in links.items():
        qid = qids[local_id]
        if qid not in live:
            raise ValueError(f"snapshot lacks {qid} ({local_id}); run --fetch")
        found = list(entity_issues(
            live[qid], qid, sides[local_id], expected,
            intent["scope"]["effective_date"], district_qids,
        ))
        if found:
            issues[local_id] = found
    return issues


def compare(
    intent: dict,
    qids: dict[str, str],
    live: dict[str, dict],
    issues: dict[str, list[tuple[str, str]]],
) -> Iterator[Result]:
    for claim in desired_claims(intent):
        blocked = [
            local_id for local_id in (claim.subject, claim.target) if local_id in issues
        ]
        if blocked:
            yield Result(claim, "held", "|".join(blocked))
            continue
        target = qids[claim.target] if claim.target else None
        yield Result(claim, *compare_claim(claim, live[qids[claim.subject]], target))


def build_report(
    intent: dict,
    mapping_rows: list[dict],
    live: dict[str, dict],
    reverse: list[tuple[str, str]] | None,
    district_qids: set[str],
    *,
    input_fingerprints: dict[str, str] | None = None,
) -> dict:
    rows = {row["local_id"]: row for row in mapping_rows}
    qids = {local_id: row["wikidata_qid"] for local_id, row in rows.items()}
    owners = {qid: local_id for local_id, qid in qids.items() if qid}
    used = endpoint_qids(intent, qids)
    sides = endpoint_sides(intent)
    issues = find_issues(intent, qids, live, district_qids)
    results = list(compare(intent, qids, live, issues))

    def described(local_id: str) -> dict:
        return {
            "local_id": local_id,
            "name_vi": rows[local_id]["name_vi"],
            "qid": qids[local_id],
        }

    held_by: Counter = Counter()
    for result in results:
        if result.status == "held":
            held_by.update(result.detail.split("|"))
    issue_rows = [
        {
            "code": code,
            "side": sides[local_id],
            **described(local_id),
            "detail": detail,
            "detail_mapped_to": [
                owners[value] for value in detail.split("|") if value in owners
            ],
            "claims_held": held_by[local_id],
        }
        for local_id, found in issues.items() for code, detail in found
    ]
    conflicts = [
        {
            "property": result.claim.property,
            **described(result.claim.subject),
            "target": result.claim.target,
            "detail": result.detail,
        }
        for result in results if result.status == "conflict"
    ]
    claimants = None if reverse is None else [
        {"item": item, "claims_successor": successor, **described(owners[successor])}
        for item, successor in reverse
        if item not in owners and item not in district_qids and successor in owners
    ]
    by_property: dict[str, Counter] = defaultdict(Counter)
    for result in results:
        by_property[result.claim.property][result.status] += 1
    return {
        "schema_version": 1,
        "scope": {**intent["scope"], "purpose": "lineage intent versus live Wikidata"},
        "input_fingerprints": input_fingerprints or {},
        "audit": {
            "endpoint_items": len(used),
            "oldest_item_retrieved_at": min(live[qid]["retrieved_at"] for qid in used),
            "claims": len(results),
            "status_counts": dict(sorted(Counter(row.status for row in results).items())),
            "status_by_property": {
                prop: dict(sorted(counts.items()))
                for prop, counts in sorted(by_property.items())
            },
            "items_with_issues": len(issues),
            "issue_counts": dict(sorted(Counter(
                f"{row['side']}:{row['code']}" for row in issue_rows
            ).items())),
            "edges_awaiting_review": sum(
                edge["class"] == HELD for edge in intent["edges"]
            ),
            "reverse_scan_done": reverse is not None,
            "unmapped_claimants": None if claimants is None else len(claimants),
        },
        "issues": sorted(issue_rows, key=lambda row: (row["side"], row["code"], row["local_id"])),
        "conflicts": sorted(
            conflicts, key=lambda row: (row["property"], row["local_id"], row["target"] or ""),
        ),
        "unmapped_claimants": claimants,
    }


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def serialize_report(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2) + "\n"


def load_report() -> dict:
    """Build the report from committed inputs and the saved snapshots."""
    reverse = load_reverse()
    inputs = [
        INTENT, MAPPING, DISTRICT_MAPPING, rawcache.RAW / SNAPSHOT,
        *([rawcache.RAW / REVERSE] if reverse is not None else []),
    ]
    return build_report(
        json.loads(INTENT.read_text(encoding="utf-8")),
        _read_csv(MAPPING),
        load_snapshot(),
        reverse,
        {row["wikidata_qid"] for row in _read_csv(DISTRICT_MAPPING) if row["wikidata_qid"]},
        input_fingerprints={path.as_posix(): _sha256(path) for path in inputs},
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Compare the ward lineage intent with live Wikidata",
    )
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--fetch-reverse", action="store_true")
    parser.add_argument("--max-age-hours", type=float, default=24)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--require-fresh", action="store_true")
    args = parser.parse_args(argv)
    if args.check and (args.fetch or args.fetch_reverse):
        parser.error("--check is offline and cannot be combined with a fetch")

    if args.fetch or args.fetch_reverse:
        intent = json.loads(INTENT.read_text(encoding="utf-8"))
        qids = {row["local_id"]: row["wikidata_qid"] for row in _read_csv(MAPPING)}
        if args.fetch:
            fetch_snapshot(endpoint_qids(intent, qids), max_age_hours=args.max_age_hours)
        if args.fetch_reverse:
            fetch_reverse({
                qids[edge[SUCCESSOR]] for edge in intent["edges"]
                if edge["class"] == LINEAGE
            })

    report = load_report()
    content = serialize_report(report)
    if args.check:
        if not PREFLIGHT.is_file() or PREFLIGHT.read_text(encoding="utf-8") != content:
            raise SystemExit(f"ward lineage preflight is missing or stale: {PREFLIGHT}")
    else:
        temporary = PREFLIGHT.with_name(f".{PREFLIGHT.name}.tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(PREFLIGHT)
    age = _age_hours(
        report["audit"]["oldest_item_retrieved_at"], datetime.now(timezone.utc),
    )
    if args.audit:
        print(json.dumps(report["audit"], ensure_ascii=False, indent=2))
        print(f"oldest item is {age:.1f}h old")
    if args.require_fresh and age > args.max_age_hours:
        raise SystemExit(
            f"lineage snapshot is {age:.1f}h old; the limit is {args.max_age_hours:g}h"
        )


if __name__ == "__main__":
    main()
