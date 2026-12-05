"""Unit tests for the cutover drill core: validation, occupancy ledger,
minimum-batch search, atomic reservation failure and state transitions."""
from types import SimpleNamespace as NS

import pytest

from app.cutover import (
    BATCH_CLOSED,
    BATCH_FAILED,
    BATCH_RESERVED,
    PENDING,
    SWITCHED,
    SWITCHING,
    CutoverError,
    ReservationFailed,
    apply_line_report,
    build_drill_record,
    live_occupancy,
    reschedule_pending,
    schedule_pending,
    start_batch,
)
from app.sr import Graph


def make_graph(edges):
    g = Graph()
    for u, v, c in edges:
        g.add_edge(u, v, c)
    return g


def band(items):
    return [NS(source=s, target=t, available=a) for s, t, a in items]


def make_drill(edges, registrations, lines, bandwidth, max_batch_size=2, name="t"):
    """registrations: list of (reg_id, old_path).
    lines: list of (reg_id, new_path, rate).
    bandwidth: list of (s, t, avail)."""
    g = make_graph(edges)
    topo = {
        "id": "topo1",
        "graph": g,
        "registrations": {rid: {"path": path} for rid, path in registrations},
    }
    body = NS(
        name=name,
        max_batch_size=max_batch_size,
        link_bandwidth=band(bandwidth),
        lines=[
            NS(registration_id=rid, new_path=path, reserved_rate=rate)
            for rid, path, rate in lines
        ],
    )
    return build_drill_record(topo, body)


# Shared diamond-ish topology used by most tests.
EDGES = [
    ("A", "B", 1),
    ("B", "D", 1),
    ("A", "C", 1),
    ("C", "D", 1),
]
REGS = [("r1", ["A", "B", "D"]), ("r2", ["A", "C", "D"])]


class TestValidation:
    def test_endpoint_mismatch_rejected(self):
        # r1's registered old route is A->B->D (endpoints A,D); a new route
        # ending at E must be rejected even if its hops all exist.
        with pytest.raises(CutoverError, match="must match"):
            make_drill(
                EDGES + [("D", "E", 1)],
                REGS + [("r3", ["A", "B", "D", "E"])],
                [("r1", ["A", "C", "D", "E"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
                 ("C", "D", 100), ("D", "E", 100)],
            )

    def test_repeated_directed_link_rejected(self):
        # A->B->D->B->D repeats B->D (and would need D->B which is absent;
        # build a graph that contains the cycle edges).
        edges = EDGES + [("D", "B", 1)]
        with pytest.raises(CutoverError, match="repeats directed link"):
            make_drill(
                edges, REGS,
                [("r1", ["A", "B", "D", "B", "D"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
                 ("C", "D", 100), ("D", "B", 100)],
            )

    def test_unknown_new_link_rejected(self):
        with pytest.raises(CutoverError, match="does not exist"):
            make_drill(
                EDGES, REGS,
                [("r1", ["A", "X", "D"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
                 ("C", "D", 100), ("A", "X", 100), ("X", "D", 100)],
            )

    def test_unknown_registration_rejected(self):
        with pytest.raises(CutoverError, match="not registered"):
            make_drill(
                EDGES, REGS,
                [("ghost", ["A", "C", "D"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
                 ("C", "D", 100)],
            )

    def test_duplicate_registration_selection_rejected(self):
        with pytest.raises(CutoverError, match="more than once"):
            make_drill(
                EDGES, REGS,
                [("r1", ["A", "C", "D"], 10), ("r1", ["A", "C", "D"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
                 ("C", "D", 100)],
                max_batch_size=2,
            )

    def test_missing_bandwidth_coverage_rejected(self):
        # New route A->C->D uses A->C/C->D; omit A->C from bandwidth.
        with pytest.raises(CutoverError, match="missing available bandwidth"):
            make_drill(
                EDGES, REGS,
                [("r1", ["A", "C", "D"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("C", "D", 100)],
            )

    def test_duplicate_bandwidth_entry_rejected(self):
        g = make_graph(EDGES)
        topo = {"id": "t", "graph": g,
                "registrations": {rid: {"path": p} for rid, p in REGS}}
        body = NS(
            name="t", max_batch_size=2,
            link_bandwidth=band([("A", "B", 100), ("A", "B", 200),
                                 ("B", "D", 100), ("A", "C", 100), ("C", "D", 100)]),
            lines=[NS(registration_id="r1", new_path=["A", "C", "D"], reserved_rate=10)],
        )
        with pytest.raises(CutoverError, match="duplicate available-bandwidth"):
            build_drill_record(topo, body)

    def test_bandwidth_for_unknown_link_rejected(self):
        with pytest.raises(CutoverError, match="unknown directed link"):
            make_drill(
                EDGES, REGS,
                [("r1", ["A", "C", "D"], 10)],
                [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
                 ("C", "D", 100), ("A", "Z", 100)],
            )


class TestOccupancyLedger:
    def test_overlap_link_counts_once_in_dual_state(self):
        # Line old [A,B,D], new [A,B,C,D] shares A->B; rate 10.
        drill = make_drill(
            EDGES + [("B", "C", 1), ("C", "D", 1)],
            [("r1", ["A", "B", "D"])],
            [("r1", ["A", "B", "C", "D"], 10)],
            [("A", "B", 100), ("B", "D", 100), ("A", "C", 100),
             ("C", "D", 100), ("B", "C", 100)],
            max_batch_size=1,
        )
        line = drill["lines"][0]
        # pending -> old only
        occ = live_occupancy(drill["lines"])
        assert occ[("A", "B")] == 10 and occ[("B", "D")] == 10
        # switching -> union, shared A->B still exactly one rate
        line["status"] = SWITCHING
        occ = live_occupancy(drill["lines"])
        assert occ[("A", "B")] == 10          # not 20
        assert occ[("B", "D")] == 10          # old-only
        assert occ[("B", "C")] == 10          # new-only
        assert occ[("C", "D")] == 10
        # switched -> new only
        line["status"] = SWITCHED
        occ = live_occupancy(drill["lines"])
        assert ("B", "D") not in occ
        assert occ[("A", "B")] == 10 and occ[("B", "C")] == 10 and occ[("C", "D")] == 10


class TestMinimumBatches:
    def test_count_cap_forces_two_batches(self):
        # 3 distinct registered lines, K=2 and generous bandwidth: the
        # minimum batch count is ceil(3/2) = 2.
        regs3 = REGS + [("r3", ["A", "B", "D"])]
        lines = [
            ("r1", ["A", "C", "D"], 10),
            ("r2", ["A", "C", "D"], 10),
            ("r3", ["A", "C", "D"], 10),
        ]
        drill = make_drill(
            EDGES, regs3,
            lines,
            [("A", "B", 1000), ("B", "D", 1000), ("A", "C", 1000), ("C", "D", 1000)],
            max_batch_size=2,
        )
        assert drill["plan"]["feasible"]
        assert drill["plan"]["batch_count"] == 2
        assert sum(len(b["line_ids"]) for b in drill["plan"]["batches"]) == 3
        assert all(len(b["line_ids"]) <= 2 for b in drill["plan"]["batches"])

    def test_capacity_forces_more_batches_than_count_cap(self):
        # Two swap lines rate 20 with tight caps exactly matching the
        # singleton progression; K=2 would overflow the first joint batch.
        drill = make_drill(
            EDGES, REGS,
            [("r1", ["A", "C", "D"], 20), ("r2", ["A", "B", "D"], 20)],
            [("A", "B", 20), ("B", "D", 20), ("A", "C", 40), ("C", "D", 40)],
            max_batch_size=2,
        )
        assert drill["plan"]["feasible"]
        assert drill["plan"]["batch_count"] == 2  # K=2 but joint batch infeasible
        assert all(len(b["line_ids"]) == 1 for b in drill["plan"]["batches"])
        peak1 = drill["plan"]["batches"][0]["peak_occupancy"]
        assert peak1 == {"A->B": 20, "A->C": 40, "B->D": 20, "C->D": 40}

    def test_infeasible_singleton_reports_constrained_link(self):
        # A single pending line whose own dual peak exceeds a cap.
        result = schedule_pending(
            [
                {
                    "line_id": "L1", "reserved_rate": 30,
                    "old_path": ["A", "B"], "new_path": ["A", "B", "C"],
                }
            ],
            {("A", "B"): 20, ("B", "C"): 100},
            max_batch_size=1,
        )
        # Old A->B already occupies 30 > cap 20 even before new hops:
        # the union peak on A->B is 30.
        assert not result.feasible
        links = {c["link"]: c for c in result.constrained}
        assert "A->B" in links
        assert links["A->B"]["peak"] == 30
        assert links["A->B"]["deficit"] == 10


class TestStartAndReports:
    def _swap_drill(self):
        return make_drill(
            EDGES, REGS,
            [("r1", ["A", "C", "D"], 20), ("r2", ["A", "B", "D"], 20)],
            [("A", "B", 20), ("B", "D", 20), ("A", "C", 40), ("C", "D", 40)],
            max_batch_size=1,
        )

    def test_successful_start_marks_dual_occupancy(self):
        drill = self._swap_drill()
        batch = start_batch(drill, 1)
        assert batch["status"] == BATCH_RESERVED
        line = drill["lines"][0]
        assert line["status"] == SWITCHING
        occ = live_occupancy(drill["lines"])
        # L1 dual + L2 still old
        assert occ[("A", "B")] == 20   # L1 old AB
        assert occ[("A", "C")] == 40   # L1 new AC 20 + L2 old AC 20
        assert drill["status"] == "running"

    def test_failed_start_rolls_back_entire_batch(self):
        drill = self._swap_drill()
        start_batch(drill, 1)  # L1 reserved, left unreported (dual)
        before = live_occupancy(drill["lines"])
        with pytest.raises(ReservationFailed) as excinfo:
            start_batch(drill, 2)  # L2 joint reservation overflows AB/BD
        err = excinfo.value
        assert err.batch_no == 2
        link_names = {c["link"] for c in err.constrained_links}
        assert {"A->B", "B->D"} <= link_names
        assert all(c["deficit"] == 20 for c in err.constrained_links)
        # Occupancy untouched.
        assert live_occupancy(drill["lines"]) == before
        # Batch marked failed; its line still pending.
        assert drill["schedule"][1]["status"] == BATCH_FAILED
        assert drill["lines"][1]["status"] == PENDING
        # Failure audit event recorded.
        assert any(e["kind"] == "batch_reservation_failed" for e in drill["events"])

    def test_report_switch_keeps_new_only(self):
        drill = self._swap_drill()
        start_batch(drill, 1)
        line = drill["lines"][0]
        apply_line_report(drill, line["line_id"], "switch")
        assert line["status"] == SWITCHED
        occ = live_occupancy(drill["lines"])
        # L1 now new AC/CD; L2 pending old AC/CD
        assert ("A", "B") not in occ or occ[("A", "B")] == 0
        assert occ[("A", "C")] == 40
        assert drill["schedule"][0]["status"] == BATCH_CLOSED

    def test_report_cancel_returns_old_pending(self):
        drill = self._swap_drill()
        start_batch(drill, 1)
        line = drill["lines"][0]
        apply_line_report(drill, line["line_id"], "cancel")
        assert line["status"] == PENDING
        assert line["last_decision"] == "cancel"
        occ = live_occupancy(drill["lines"])
        # L1 back on old AB/BD (20); L2 never started stays on old AC/CD (20).
        assert occ[("A", "B")] == 20 and occ[("B", "D")] == 20
        assert occ[("A", "C")] == 20 and occ[("C", "D")] == 20

    def test_report_without_reservation_rejected(self):
        drill = self._swap_drill()
        with pytest.raises(CutoverError, match="no active new-route"):
            apply_line_report(drill, drill["lines"][0]["line_id"], "switch")

    def test_conflicting_terminal_report_rejected(self):
        drill = self._swap_drill()
        start_batch(drill, 1)
        lid = drill["lines"][0]["line_id"]
        apply_line_report(drill, lid, "switch")
        with pytest.raises(CutoverError, match="already confirmed switch"):
            apply_line_report(drill, lid, "cancel")

    def test_reschedule_with_unknown_line_is_blocked_and_recovers(self):
        drill = self._swap_drill()
        start_batch(drill, 1)  # L1 unknown -> dual baseline
        rec = reschedule_pending(drill, reason="partial reports")
        assert not rec["feasible"]
        assert rec["pending_line_ids"] == [drill["lines"][1]["line_id"]]
        assert {c["link"] for c in rec["constrained_links"]} == {"A->B", "B->D"}
        assert drill["status"] == "blocked"
        assert drill["schedule"] == []  # greedy prefix could not schedule L2

        # Resolve the unknown line by confirming switch -> free old AB/BD.
        apply_line_report(drill, drill["lines"][0]["line_id"], "switch")
        rec2 = reschedule_pending(drill)
        assert rec2["feasible"]
        assert len(rec2["batches"]) == 1
        assert rec2["batches"][0]["line_ids"] == [drill["lines"][1]["line_id"]]
        start_batch(drill, 1)
        apply_line_report(drill, drill["lines"][1]["line_id"], "switch")
        assert drill["status"] == "completed"
        occ = live_occupancy(drill["lines"])
        assert occ == {("A", "C"): 20, ("C", "D"): 20,
                       ("A", "B"): 20, ("B", "D"): 20}
