"""End-to-end API tests for the cutover drill workflow.

Covers drill creation/validation, the minimum-batch plan and peak
occupancies, atomic whole-batch reservation failure with rollback,
per-line switch/cancel reports, re-scheduling with incomplete
confirmations (including the blocked/constrained-link branch), and the
full happy path to completion.
"""
import pytest
from fastapi.testclient import TestClient

from app.main import app, store

# Deterministic 2-line swap topology (same as scripts/demo_cutover.py
# "failure arc"): r1 old A-B-D -> new A-C-D; r2 old A-C-D -> new A-B-D.
SWAP_EDGES = [
    {"source": "A", "target": "B", "cost": 1},
    {"source": "B", "target": "D", "cost": 1},
    {"source": "A", "target": "C", "cost": 1},
    {"source": "C", "target": "D", "cost": 1},
]
SWAP_BANDWIDTH = [
    {"source": "A", "target": "B", "available": 20},
    {"source": "B", "target": "D", "available": 20},
    {"source": "A", "target": "C", "available": 40},
    {"source": "C", "target": "D", "available": 40},
]


@pytest.fixture()
def client():
    store.reset()
    return TestClient(app)


def create_topology(client, edges=SWAP_EDGES):
    resp = client.post("/topologies", json={"name": "cutover-topo", "edges": edges})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def register_adjacency_line(client, tid, path):
    """Register a line using one adjacency segment per hop (always valid)."""
    segments = [
        {"type": "adjacency", "source": u, "target": v, "hops": [u, v]}
        for u, v in zip(path, path[1:])
    ]
    resp = client.post(
        f"/topologies/{tid}/registrations",
        json={"path": path, "label_limit": len(segments), "segments": segments},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def swap_drill_body(max_batch_size=1):
    return {
        "name": "failure-arc",
        "max_batch_size": max_batch_size,
        "link_bandwidth": SWAP_BANDWIDTH,
        "lines": [
            {"registration_id": "R1", "new_path": ["A", "C", "D"], "reserved_rate": 20},
            {"registration_id": "R2", "new_path": ["A", "B", "D"], "reserved_rate": 20},
        ],
    }


@pytest.fixture()
def swap_setup(client):
    tid = create_topology(client)
    r1 = register_adjacency_line(client, tid, ["A", "B", "D"])
    r2 = register_adjacency_line(client, tid, ["A", "C", "D"])
    body = swap_drill_body()
    body["lines"][0]["registration_id"] = r1
    body["lines"][1]["registration_id"] = r2
    return tid, r1, r2, body


class TestDrillCreation:
    def test_create_plan_minimum_singleton_batches(self, client, swap_setup):
        tid, r1, r2, body = swap_setup
        resp = client.post(f"/topologies/{tid}/cutover-drills", json=body)
        assert resp.status_code == 201, resp.text
        drill = resp.json()
        assert drill["topology_id"] == tid
        assert drill["line_count"] == 2
        assert drill["status"] == "planned"
        plan = drill["plan"]
        assert plan["feasible"] is True
        assert plan["batch_count"] == 2  # K=1 forces one line per batch
        assert [len(b["line_ids"]) for b in plan["batches"]] == [1, 1]
        # Exact peak occupancy of batch 1 (L1 dual + L2 old).
        assert plan["batches"][0]["peak_occupancy"] == {
            "A->B": 20, "A->C": 40, "B->D": 20, "C->D": 40,
        }
        # Live ledger at creation is all-old.
        assert drill["occupancy"] == {
            "A->B": 20, "B->D": 20, "A->C": 20, "C->D": 20,
        }
        # Link status table carries capacity + utilization.
        ab = next(l for l in drill["link_status"] if l["link"] == "A->B")
        assert ab["capacity"] == 20 and ab["occupancy"] == 20
        assert ab["utilization"] == 1.0

    def test_alias_cutovers_path_works(self, client, swap_setup):
        tid, _, _, body = swap_setup
        resp = client.post(f"/topologies/{tid}/cutovers", json=body)
        assert resp.status_code == 201, resp.text
        did = resp.json()["id"]
        listed = client.get(f"/topologies/{tid}/cutovers")
        assert listed.status_code == 200
        assert any(d["id"] == did for d in listed.json())
        assert client.get(f"/topologies/{tid}/cutover-drills/{did}").status_code == 200
        # Action aliases under /cutovers/{did}/... behave identically.
        assert client.get(f"/topologies/{tid}/cutovers/{did}").status_code == 200
        assert client.post(
            f"/topologies/{tid}/cutovers/{did}/batches/1/start"
        ).status_code == 200
        lid = client.get(f"/topologies/{tid}/cutovers/{did}").json()["lines"][0]["line_id"]
        assert client.post(
            f"/topologies/{tid}/cutovers/{did}/lines/{lid}/report",
            json={"decision": "switch"},
        ).status_code == 200
        assert client.post(
            f"/topologies/{tid}/cutovers/{did}/reschedule", json={}
        ).status_code == 200

    def test_unknown_topology_404(self, client):
        resp = client.post("/topologies/nope/cutover-drills", json=swap_drill_body())
        assert resp.status_code == 404

    def test_unknown_drill_404(self, client, swap_setup):
        tid, _, _, _ = swap_setup
        assert client.get(
            f"/topologies/{tid}/cutover-drills/nope"
        ).status_code == 404

    def test_too_many_lines_rejected_422(self, client):
        tid = create_topology(client)
        rid = register_adjacency_line(client, tid, ["A", "B", "D"])
        body = swap_drill_body(max_batch_size=8)
        body["lines"] = [
            {"registration_id": rid, "new_path": ["A", "C", "D"], "reserved_rate": 1}
            for _ in range(9)
        ]
        resp = client.post(f"/topologies/{tid}/cutover-drills", json=body)
        assert resp.status_code == 422

    def test_batch_size_zero_rejected_422(self, client, swap_setup):
        tid, _, _, body = swap_setup
        body["max_batch_size"] = 0
        assert client.post(
            f"/topologies/{tid}/cutover-drills", json=body
        ).status_code == 422

    def test_endpoint_mismatch_400(self, client, swap_setup):
        tid, _, _, body = swap_setup
        # r1's registered endpoints are A->D; the new route ends at E.
        body["lines"][0]["new_path"] = ["A", "C", "D", "E"]
        resp = client.post(f"/topologies/{tid}/cutover-drills", json=body)
        assert resp.status_code == 400
        assert "must match" in resp.json()["detail"]

    def test_repeated_directed_link_400(self, client):
        tid = create_topology(
            client,
            SWAP_EDGES + [{"source": "D", "target": "B", "cost": 1}],
        )
        rid = register_adjacency_line(client, tid, ["A", "B", "D"])
        body = swap_drill_body()
        body["lines"] = [
            {"registration_id": rid,
             "new_path": ["A", "B", "D", "B", "D"],
             "reserved_rate": 10},
        ]
        body["link_bandwidth"] = SWAP_BANDWIDTH + [
            {"source": "D", "target": "B", "available": 100}
        ]
        resp = client.post(f"/topologies/{tid}/cutover-drills", json=body)
        assert resp.status_code == 400
        assert "repeats directed link" in resp.json()["detail"]

    def test_missing_bandwidth_coverage_400(self, client, swap_setup):
        tid, _, _, body = swap_setup
        body["link_bandwidth"] = [
            b for b in body["link_bandwidth"] if b["source"] != "A" or b["target"] != "C"
        ]
        resp = client.post(f"/topologies/{tid}/cutover-drills", json=body)
        assert resp.status_code == 400
        assert "missing available bandwidth" in resp.json()["detail"]

    def test_unknown_registration_400(self, client, swap_setup):
        tid, _, _, body = swap_setup
        body["lines"][0]["registration_id"] = "does-not-exist"
        resp = client.post(f"/topologies/{tid}/cutover-drills", json=body)
        assert resp.status_code == 400
        assert "not registered" in resp.json()["detail"]


class TestFailureAndRescheduleArc:
    """The two scenarios the task explicitly asks to exercise."""

    def test_whole_batch_failure_rollback_then_incomplete_reschedule(self, client, swap_setup):
        tid, r1, r2, body = swap_setup
        created = client.post(f"/topologies/{tid}/cutover-drills", json=body).json()
        did = created["id"]
        l1 = created["lines"][0]["line_id"]
        l2 = created["lines"][1]["line_id"]

        # --- start batch 1 (L1): reservation succeeds, L1 now dual --------
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/batches/1/start")
        assert r.status_code == 200, r.text
        start = r.json()
        assert start["status"] == "reserved"
        assert start["peak_occupancy"] == {
            "A->B": 20, "A->C": 40, "B->D": 20, "C->D": 40,
        }
        drill = start["drill"]
        assert next(l for l in drill["lines"] if l["line_id"] == l1)["status"] == "switching"
        occ_after_b1 = dict(drill["occupancy"])

        # --- start batch 2 while L1's result is unknown: WHOLE BATCH FAILS
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/batches/2/start")
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["error"] == "reservation_failed"
        assert detail["batch_no"] == 2
        constrained = {(c["link"], c["deficit"]) for c in detail["constrained_links"]}
        assert ("A->B", 20) in constrained
        assert ("B->D", 20) in constrained
        # Rollback: live occupancy exactly as after batch 1.
        drill = client.get(f"/topologies/{tid}/cutover-drills/{did}").json()
        assert drill["occupancy"] == occ_after_b1
        assert drill["schedule"][1]["status"] == "failed"
        assert next(l for l in drill["lines"] if l["line_id"] == l2)["status"] == "pending"
        assert any(e["kind"] == "batch_reservation_failed" for e in drill["events"])

        # --- reschedule with confirmations incomplete (L1 still unknown)
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/reschedule",
                       json={"reason": "L1 report pending"})
        assert r.status_code == 200, r.text
        reschedule = r.json()["reschedule"]
        assert reschedule["feasible"] is False
        assert reschedule["pending_line_ids"] == [l2]
        links = {c["link"]: c for c in reschedule["constrained_links"]}
        assert set(links) == {"A->B", "B->D"}
        assert links["A->B"]["capacity"] == 20
        assert links["A->B"]["peak"] == 40
        assert links["A->B"]["deficit"] == 20
        drill = r.json()["drill"]
        assert drill["status"] == "blocked"
        assert drill["schedule"] == []  # L2 cannot be placed at all

        # --- confirm L1 switch via the single-line report endpoint
        r = client.post(
            f"/topologies/{tid}/cutover-drills/{did}/lines/{l1}/report",
            json={"decision": "switch", "note": "confirmed by NMS"},
        )
        assert r.status_code == 200, r.text
        drill = r.json()
        assert next(l for l in drill["lines"] if l["line_id"] == l1)["status"] == "switched"
        assert drill["occupancy"] == {"A->C": 40, "C->D": 40}

        # --- reschedule again: now feasible, one singleton batch for L2
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/reschedule", json={})
        assert r.status_code == 200, r.text
        rec = r.json()["reschedule"]
        assert rec["feasible"] is True
        assert rec["batch_count"] == 1
        assert rec["batches"][0]["line_ids"] == [l2]
        assert r.json()["drill"]["schedule"][0]["origin"] == "reschedule"

        # --- start the rescheduled batch and report L2 switch (batch list)
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/batches/1/start")
        assert r.status_code == 200, r.text
        r = client.post(
            f"/topologies/{tid}/cutover-drills/{did}/reports",
            json={"batch_no": 1, "reports": [{"line_id": l2, "decision": "switch"}]},
        )
        assert r.status_code == 200, r.text
        drill = r.json()
        assert drill["status"] == "completed"
        assert all(l["status"] == "switched" for l in drill["lines"])
        # Final ledger: L1 on A-C-D (20), L2 on A-B-D (20).
        assert drill["occupancy"] == {
            "A->B": 20, "B->D": 20, "A->C": 20, "C->D": 20,
        }
        # Original minimum-batch plan is retained untouched for audit.
        assert drill["plan"]["batch_count"] == 2
        assert len(drill["reschedules"]) == 2
        assert any(e["kind"] == "line_reported" for e in drill["events"])

    def test_cancel_requeues_line_and_completes(self, client):
        # Generous caps, K=2: both lines form one initial batch.
        tid = create_topology(client)
        r1 = register_adjacency_line(client, tid, ["A", "B", "D"])
        r2 = register_adjacency_line(client, tid, ["A", "C", "D"])
        body = {
            "max_batch_size": 2,
            "link_bandwidth": [
                {"source": "A", "target": "B", "available": 100},
                {"source": "B", "target": "D", "available": 100},
                {"source": "A", "target": "C", "available": 100},
                {"source": "C", "target": "D", "available": 100},
            ],
            "lines": [
                {"registration_id": r1, "new_path": ["A", "C", "D"], "reserved_rate": 10},
                {"registration_id": r2, "new_path": ["A", "B", "D"], "reserved_rate": 10},
            ],
        }
        did = client.post(f"/topologies/{tid}/cutover-drills", json=body).json()["id"]
        drill = client.get(f"/topologies/{tid}/cutover-drills/{did}").json()
        l1, l2 = (l["line_id"] for l in drill["lines"])
        assert drill["plan"]["batch_count"] == 1

        assert client.post(f"/topologies/{tid}/cutover-drills/{did}/batches/1/start").status_code == 200
        # L1 confirmed switch; L2 confirmed cancel -> back to old route pending.
        client.post(f"/topologies/{tid}/cutover-drills/{did}/lines/{l1}/report",
                    json={"decision": "switch"})
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/lines/{l2}/report",
                        json={"decision": "cancel"})
        assert r.status_code == 200
        drill = r.json()
        l2_state = next(l for l in drill["lines"] if l["line_id"] == l2)
        assert l2_state["status"] == "pending"
        assert l2_state["last_decision"] == "cancel"

        rec = client.post(f"/topologies/{tid}/cutover-drills/{did}/reschedule", json={}).json()
        assert rec["reschedule"]["feasible"] is True
        assert rec["reschedule"]["pending_line_ids"] == [l2]
        assert client.post(f"/topologies/{tid}/cutover-drills/{did}/batches/1/start").status_code == 200
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/reports",
                        json={"reports": [{"line_id": l2, "decision": "switch"}]})
        assert r.status_code == 200
        assert r.json()["status"] == "completed"


class TestReportGuardsAndDocs:
    def test_report_unknown_line_400(self, client, swap_setup):
        tid, _, _, body = swap_setup
        did = client.post(f"/topologies/{tid}/cutover-drills", json=body).json()["id"]
        r = client.post(
            f"/topologies/{tid}/cutover-drills/{did}/lines/ghost/report",
            json={"decision": "switch"},
        )
        assert r.status_code == 400

    def test_start_unknown_batch_400(self, client, swap_setup):
        tid, _, _, body = swap_setup
        did = client.post(f"/topologies/{tid}/cutover-drills", json=body).json()["id"]
        assert client.post(
            f"/topologies/{tid}/cutover-drills/{did}/batches/9/start"
        ).status_code == 400

    def test_double_start_reserved_batch_400(self, client, swap_setup):
        tid, _, _, body = swap_setup
        did = client.post(f"/topologies/{tid}/cutover-drills", json=body).json()["id"]
        assert client.post(
            f"/topologies/{tid}/cutover-drills/{did}/batches/1/start"
        ).status_code == 200
        r = client.post(f"/topologies/{tid}/cutover-drills/{did}/batches/1/start")
        assert r.status_code == 400
        assert "already reserved" in r.json()["detail"]

    def test_docs_and_openapi_expose_cutover(self, client):
        assert client.get("/docs").status_code == 200
        spec = client.get("/openapi.json").json()
        paths = "\n".join(spec["paths"])
        for fragment in [
            "/cutover-drills",
            "/batches/{batch_no}/start",
            "/reports",
            "/reschedule",
        ]:
            assert fragment in paths, fragment
