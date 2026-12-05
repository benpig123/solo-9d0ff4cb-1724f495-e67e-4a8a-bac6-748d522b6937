#!/usr/bin/env python3
"""End-to-end cutover-drill demo against a running server.

Run the service first, e.g.::

    docker compose up --build
    # or locally:  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000

Then::

    python3 scripts/demo_cutover.py [BASE_URL]

The script runs two scenarios:

1. A 4-line / 2-batch planning showcase: the API returns the minimum batch
   count and every batch's peak occupancy; each batch is started and its
   lines are reported one by one (confirm switch) until the drill completes.
2. The required failure + incomplete-confirmation re-scheduling arc on a
   deterministic 2-line swap topology:
   - batch 1 reserved (line L1 left unreported -> dual occupancy);
   - starting batch 2 is rejected whole (HTTP 409) with constrained links
     and the ledger is provably unchanged;
   - re-scheduling while L1's result is unknown reports the blocked links;
   - after confirming L1 switch, re-scheduling yields one singleton batch
     for L2, which then completes the migration.

Every required beat is recorded as a CHECK; the process exits non-zero if
any check fails.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" -- {detail}" if detail else ""))


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except Exception:
            return exc.code, {"detail": exc.reason}


def show(title: str, payload: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def create_topology(edges: list[dict], name: str) -> str:
    status, topo = call("POST", "/topologies", {"name": name, "edges": edges})
    assert status == 201, (status, topo)
    return topo["id"]


def register_line(tid: str, path: list[str]) -> str:
    segments = [
        {"type": "adjacency", "source": u, "target": v, "hops": [u, v]}
        for u, v in zip(path, path[1:])
    ]
    status, reg = call(
        "POST",
        f"/topologies/{tid}/registrations",
        {"path": path, "label_limit": len(segments), "segments": segments},
    )
    assert status == 201, (status, reg)
    return reg["id"]


# ---------------------------------------------------------------------------
# Scenario 1: rich 4-line minimum-batch plan + full confirmed migration
# ---------------------------------------------------------------------------
def scenario_rich_plan() -> None:
    print("\n" + "#" * 78)
    print("# Scenario 1: 4 registered lines, per-batch cap 2 -> minimum batches")
    print("#" * 78)
    edges = [
        {"source": "A", "target": "B", "cost": 1},
        {"source": "B", "target": "D", "cost": 1},
        {"source": "A", "target": "C", "cost": 1},
        {"source": "C", "target": "D", "cost": 1},
        {"source": "A", "target": "P", "cost": 1},
        {"source": "P", "target": "D", "cost": 1},
        {"source": "B", "target": "E", "cost": 1},
        {"source": "E", "target": "D", "cost": 1},
        {"source": "B", "target": "C", "cost": 1},
    ]
    tid = create_topology(edges, "cutover-rich-demo")
    r1 = register_line(tid, ["A", "B", "D"])
    r2 = register_line(tid, ["A", "C", "D"])
    r3 = register_line(tid, ["A", "B", "C", "D"])
    r4 = register_line(tid, ["A", "P", "D"])

    body = {
        "name": "rich-4lines-k2",
        "max_batch_size": 2,
        "link_bandwidth": [
            {"source": "A", "target": "B", "available": 40},
            {"source": "B", "target": "D", "available": 30},
            {"source": "A", "target": "C", "available": 40},
            {"source": "C", "target": "D", "available": 40},
            {"source": "A", "target": "P", "available": 30},
            {"source": "P", "target": "D", "available": 30},
            {"source": "B", "target": "E", "available": 20},
            {"source": "E", "target": "D", "available": 30},
            {"source": "B", "target": "C", "available": 20},
        ],
        "lines": [
            {"registration_id": r1, "new_path": ["A", "P", "D"], "reserved_rate": 10},
            {"registration_id": r2, "new_path": ["A", "B", "D"], "reserved_rate": 10},
            {"registration_id": r3, "new_path": ["A", "B", "E", "D"], "reserved_rate": 10},
            {"registration_id": r4, "new_path": ["A", "C", "D"], "reserved_rate": 10},
        ],
    }
    status, drill = call("POST", f"/topologies/{tid}/cutover-drills", body)
    check("rich drill created (201)", status == 201, f"status={status}")
    did = drill["id"]
    plan = drill["plan"]
    show("rich drill plan: minimum batches + per-batch peak",
         {"batch_count": plan["batch_count"],
          "batches": [{"batch_no": b["batch_no"], "line_ids": b["line_ids"],
                       "peak_occupancy": b["peak_occupancy"],
                       "max_utilization": b["max_utilization"]}
                      for b in plan["batches"]]})
    check("rich plan feasible with 2 batches",
          plan["feasible"] and plan["batch_count"] == 2,
          f"batch_count={plan['batch_count']}")

    # Drive the nominal happy path: start each batch, report every line
    # individually as confirmed switch.
    for batch in drill["schedule"]:
        no = batch["batch_no"]
        st, started = call("POST",
                           f"/topologies/{tid}/cutover-drills/{did}/batches/{no}/start")
        check(f"rich batch {no} reserved", st == 200, f"status={st}")
        for lid in batch["line_ids"]:
            st, _ = call(
                "POST",
                f"/topologies/{tid}/cutover-drills/{did}/lines/{lid}/report",
                {"decision": "switch", "note": "demo confirm"},
            )
            check(f"rich line {lid[:8]} confirmed switch", st == 200, f"status={st}")

    st, final = call("GET", f"/topologies/{tid}/cutover-drills/{did}")
    check("rich drill completed", st == 200 and final["status"] == "completed",
          f"status={final.get('status')}")
    show("rich final occupancy (new routes only)", final["occupancy"])


# ---------------------------------------------------------------------------
# Scenario 2: deterministic failure + incomplete-confirm reschedule arc
# ---------------------------------------------------------------------------
def scenario_failure_arc() -> None:
    print("\n" + "#" * 78)
    print("# Scenario 2: tight swap, K=1 -- whole-batch failure, rollback,")
    print("# re-schedule with incomplete confirmations, then recover")
    print("#" * 78)
    edges = [
        {"source": "A", "target": "B", "cost": 1},
        {"source": "B", "target": "D", "cost": 1},
        {"source": "A", "target": "C", "cost": 1},
        {"source": "C", "target": "D", "cost": 1},
    ]
    tid = create_topology(edges, "cutover-failure-demo")
    r1 = register_line(tid, ["A", "B", "D"])   # old A-B-D
    r2 = register_line(tid, ["A", "C", "D"])   # old A-C-D

    body = {
        "name": "failure-arc-k1",
        "max_batch_size": 1,
        "link_bandwidth": [
            {"source": "A", "target": "B", "available": 20},
            {"source": "B", "target": "D", "available": 20},
            {"source": "A", "target": "C", "available": 40},
            {"source": "C", "target": "D", "available": 40},
        ],
        "lines": [
            {"registration_id": r1, "new_path": ["A", "C", "D"], "reserved_rate": 20},
            {"registration_id": r2, "new_path": ["A", "B", "D"], "reserved_rate": 20},
        ],
    }
    status, drill = call("POST", f"/topologies/{tid}/cutover-drills", body)
    check("failure-arc drill created (201)", status == 201, f"status={status}")
    did = drill["id"]
    l1 = drill["lines"][0]["line_id"]
    l2 = drill["lines"][1]["line_id"]
    check("plan is 2 singleton batches",
          drill["plan"]["batch_count"] == 2
          and [len(b["line_ids"]) for b in drill["plan"]["batches"]] == [1, 1])

    # Batch 1 = L1: reserve successfully; leave L1 unreported (unknown).
    st, started = call("POST",
                       f"/topologies/{tid}/cutover-drills/{did}/batches/1/start")
    check("batch 1 (L1) reservation succeeds", st == 200, f"status={st}")
    occ_after_b1 = started.get("occupancy_after_reservation", {})
    show("batch 1 reserved; L1 now occupies both routes",
         {"peak_occupancy": started.get("peak_occupancy"),
          "occupancy_after_reservation": occ_after_b1})

    # Batch 2 = L2 while L1 still unknown -> atomic whole-batch failure.
    st, err = call("POST",
                   f"/topologies/{tid}/cutover-drills/{did}/batches/2/start")
    check("batch 2 start rejected with 409", st == 409, f"status={st}")
    detail = err.get("detail", {})
    links = {c["link"]: c for c in detail.get("constrained_links", [])}
    check("failure detail is reservation_failed",
          detail.get("error") == "reservation_failed", str(detail.get("error")))
    check("constrained links A->B and B->D flagged (peak 40 > cap 20)",
          {"A->B", "B->D"} <= set(links)
          and links["A->B"]["deficit"] == 20
          and links["B->D"]["deficit"] == 20,
          json.dumps(links, ensure_ascii=False))
    show("whole-batch reservation failure (rollback payload)", detail)

    st, fresh = call("GET", f"/topologies/{tid}/cutover-drills/{did}")
    check("occupancy unchanged after failed batch (rollback)",
          fresh.get("occupancy") == occ_after_b1,
          f"before={occ_after_b1} after={fresh.get('occupancy')}")
    check("failed batch marked failed; L2 still pending",
          fresh["schedule"][1]["status"] == "failed"
          and next(l for l in fresh["lines"] if l["line_id"] == l2)["status"] == "pending")

    # Re-schedule while L1's confirmation is still outstanding.
    st, rs = call("POST",
                   f"/topologies/{tid}/cutover-drills/{did}/reschedule",
                   {"reason": "L1 report not yet received"})
    check("reschedule call 200", st == 200, f"status={st}")
    rec = rs.get("reschedule", {})
    rlinks = {c["link"] for c in rec.get("constrained_links", [])}
    check("incomplete-confirm reschedule cannot place L2; constrained links named",
          rec.get("feasible") is False and rec.get("pending_line_ids") == [l2]
          and {"A->B", "B->D"} <= rlinks,
          f"feasible={rec.get('feasible')} links={rlinks}")
    show("reschedule with unreported L1 (dual occupancy baseline)", rec)

    # Now confirm L1 switch: old A-B-D occupancy is released.
    st, _ = call("POST",
                  f"/topologies/{tid}/cutover-drills/{did}/lines/{l1}/report",
                  {"decision": "switch", "note": "NMS confirmed"})
    check("L1 confirmed switch", st == 200, f"status={st}")

    st, rs2 = call("POST",
                   f"/topologies/{tid}/cutover-drills/{did}/reschedule", {})
    rec2 = rs2.get("reschedule", {})
    check("reschedule after L1 switch yields one feasible L2 batch",
          st == 200 and rec2.get("feasible") is True
          and rec2.get("batch_count") == 1
          and rec2["batches"][0]["line_ids"] == [l2],
          f"feasible={rec2.get('feasible')}")
    show("re-scheduled plan for L2", rec2)

    st, started2 = call("POST",
                        f"/topologies/{tid}/cutover-drills/{did}/batches/1/start")
    check("rescheduled L2 batch reservation succeeds", st == 200, f"status={st}")
    st, done = call("POST",
                     f"/topologies/{tid}/cutover-drills/{did}/reports",
                     {"reports": [{"line_id": l2, "decision": "switch"}]})
    check("L2 confirmed switch; drill completed",
          st == 200 and done.get("status") == "completed",
          f"status={done.get('status')}")
    check("final ledger is the two new routes only",
          done.get("occupancy") == {"A->B": 20, "B->D": 20, "A->C": 20, "C->D": 20},
          json.dumps(done.get("occupancy"), ensure_ascii=False))
    show("failure-arc drill final state",
         {"status": done.get("status"), "occupancy": done.get("occupancy"),
          "reschedule_count": len(done.get("reschedules", [])),
          "event_kinds": [e["kind"] for e in done.get("events", [])]})


def main() -> int:
    print(f"Cutover drill demo against {BASE}")
    try:
        status, health = call("GET", "/health")
        assert status == 200 and health.get("status") == "ok", (status, health)
        print("health ok:", health)
    except Exception as exc:  # noqa: BLE001
        print(f"Cannot reach {BASE}/health: {exc}\nStart the service with "
              "`docker compose up --build` or uvicorn app.main:app.")
        return 2

    scenario_rich_plan()
    scenario_failure_arc()

    print("\n" + "=" * 78)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = sum(1 for _, ok, _ in CHECKS if not ok)
    print(f"CHECKS: {passed} passed, {failed} failed, {len(CHECKS)} total")
    if failed:
        for name, ok, detail in CHECKS:
            if not ok:
                print("  FAILED:", name, detail)
        return 1
    print("All demo checks passed. Open /docs for the interactive Swagger UI.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
