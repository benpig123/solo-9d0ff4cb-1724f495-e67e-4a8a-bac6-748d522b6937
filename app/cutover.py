"""Cutover drill core: batch planning and live occupancy ledger.

A cutover drill migrates up to ``MAX_LINES`` registered dedicated lines
("old routes") onto newly specified hop-by-hop routes ("new routes") inside
one topology.  Each line carries a reserved rate; every directed link has a
supplied available bandwidth (the occupancy ceiling).

Occupancy rules
---------------
* A ``pending`` line (not started, or confirmed-cancelled back to the old
  route) occupies its **old** route.
* A ``switching`` line (its batch reservation succeeded but the network
  manager has not yet reported a definitive result) occupies **both** routes.
  On directed links shared by the old and new routes the line's rate is
  counted **once** (union of link sets), not twice.
* A ``switched`` line occupies its **new** route only.

A batch is reserved atomically: its whole new-route bandwidth is checked
against the peak occupancy that would result (current ledger plus the
batch's *new-only* incremental links).  If any link would exceed its
available bandwidth the reservation is rejected and nothing changes.

The planner searches the minimum number of batches (each with at most
``max_batch_size`` lines) for which every batch's peak stays within the
link ceilings under the nominal flow (each batch is confirmed before the
next starts).  With at most 8 lines an exhaustive subset/DFS search is
trivial.  The same scheduler re-partitions the still-pending lines around
the *actual* current ledger after partial reports.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .sr import Graph

MAX_LINES = 8

PENDING = "pending"          # occupies old route; awaiting (re-)scheduling
SWITCHING = "switching"      # reservation held, result unknown; occupies both
SWITCHED = "switched"        # confirmed switch; occupies new route only

DECISION_SWITCH = "switch"
DECISION_CANCEL = "cancel"

DRILL_PLANNED = "planned"
DRILL_RUNNING = "running"
DRILL_COMPLETED = "completed"
DRILL_BLOCKED = "blocked"

BATCH_PLANNED = "planned"
BATCH_RESERVED = "reserved"
BATCH_FAILED = "failed"
BATCH_CLOSED = "closed"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def link_key(edge: tuple[str, str]) -> str:
    return f"{edge[0]}->{edge[1]}"


def parse_link_key(key: str) -> tuple[str, str]:
    source, target = key.split("->", 1)
    return source, target


def directed_edges(path: list[str]) -> list[tuple[str, str]]:
    return [(u, v) for u, v in zip(path, path[1:])]


class CutoverError(ValueError):
    """Invalid drill input or state transition (mapped to HTTP 400/409)."""


class ReservationFailed(CutoverError):
    """A whole-batch reservation was rejected; the ledger is unchanged."""

    def __init__(
        self,
        message: str,
        *,
        batch_no: int,
        constrained_links: list[dict],
        peak: dict[str, int],
        occupancy_before: dict[str, int],
    ) -> None:
        super().__init__(message)
        self.batch_no = batch_no
        self.constrained_links = constrained_links
        self.peak = peak
        self.occupancy_before = occupancy_before

    def detail_payload(self) -> dict:
        return {
            "error": "reservation_failed",
            "message": str(self),
            "batch_no": self.batch_no,
            "constrained_links": self.constrained_links,
            "peak_occupancy": self.peak,
            "occupancy_before": self.occupancy_before,
        }


# ---------------------------------------------------------------------------
# Validation / construction
# ---------------------------------------------------------------------------
def validate_new_path(
    graph: Graph, old_path: list[str], new_path: list[str], line_ref: str
) -> None:
    """Validate a candidate new route against the registered old route.

    The new route must have at least two nodes, share the old route's exact
    origin and destination, use only directed links that exist in the
    topology, and never traverse the same directed link twice.
    """
    if len(new_path) < 2:
        raise CutoverError(f"{line_ref}: new_path must contain at least two nodes")
    if new_path[0] != old_path[0] or new_path[-1] != old_path[-1]:
        raise CutoverError(
            f"{line_ref}: new route endpoints "
            f"{new_path[0]!r}->{new_path[-1]!r} must match the registered "
            f"line endpoints {old_path[0]!r}->{old_path[-1]!r}"
        )
    seen: set[tuple[str, str]] = set()
    for hop_index, edge in enumerate(directed_edges(new_path)):
        if edge in seen:
            raise CutoverError(
                f"{line_ref}: new route repeats directed link {link_key(edge)} "
                f"(first used at hop {hop_index})"
            )
        seen.add(edge)
        if not graph.has_edge(edge[0], edge[1]):
            raise CutoverError(
                f"{line_ref}: new route uses directed link {link_key(edge)} "
                "that does not exist in the topology"
            )


def normalize_capacities(
    graph: Graph, bandwidth_items: list, used_edges: set[tuple[str, str]]
) -> dict[tuple[str, str], int]:
    """Build the directed-link capacity ceiling map.

    Every directed link touched by any old or new route must have a supplied
    available bandwidth; duplicate entries and links outside the topology
    are rejected.
    """
    cap: dict[tuple[str, str], int] = {}
    for item in bandwidth_items:
        source = item.source if hasattr(item, "source") else item["source"]
        target = item.target if hasattr(item, "target") else item["target"]
        available = (
            item.available if hasattr(item, "available") else item["available"]
        )
        edge = (source, target)
        if edge in cap:
            raise CutoverError(
                f"duplicate available-bandwidth entry for link {link_key(edge)}"
            )
        if not graph.has_edge(source, target):
            raise CutoverError(
                f"available bandwidth supplied for unknown directed link "
                f"{link_key(edge)}"
            )
        cap[edge] = available
    missing = sorted(link_key(e) for e in used_edges if e not in cap)
    if missing:
        raise CutoverError(
            "missing available bandwidth for directed link(s) used by the "
            f"selected routes: {', '.join(missing)}"
        )
    return cap


def build_drill_record(
    topology: dict, body: object
) -> dict:
    """Validate the create request and assemble the stored drill record."""
    graph: Graph = topology["graph"]
    registrations = topology["registrations"]

    lines_in = body.lines  # type: ignore[attr-defined]
    if not 1 <= len(lines_in) <= MAX_LINES:
        raise CutoverError(
            f"a cutover drill selects between 1 and {MAX_LINES} registered lines"
        )
    max_batch_size = body.max_batch_size  # type: ignore[attr-defined]
    if not 1 <= max_batch_size <= MAX_LINES:
        raise CutoverError(
            f"max_batch_size must be between 1 and {MAX_LINES}"
        )

    lines: list[dict] = []
    used_edges: set[tuple[str, str]] = set()
    seen_registrations: set[str] = set()
    for seq, item in enumerate(lines_in, start=1):
        reg = registrations.get(item.registration_id)
        if reg is None:
            raise CutoverError(
                f"registration {item.registration_id!r} is not registered in "
                f"topology {topology['id']!r}; a drill only selects registered "
                "lines of the same topology"
            )
        if item.registration_id in seen_registrations:
            raise CutoverError(
                f"registration {item.registration_id!r} selected more than once "
                "in the same drill"
            )
        seen_registrations.add(item.registration_id)

        old_path = list(reg["path"])
        new_path = list(item.new_path)
        ref = f"line #{seq} ({item.registration_id})"
        validate_new_path(graph, old_path, new_path, ref)
        rate = item.reserved_rate
        if not isinstance(rate, int) or isinstance(rate, bool) or rate <= 0:
            raise CutoverError(f"{ref}: reserved_rate must be a positive integer")

        old_edges = directed_edges(old_path)
        new_edges = directed_edges(new_path)
        used_edges.update(old_edges)
        used_edges.update(new_edges)

        lines.append(
            {
                "line_id": new_id(),
                "seq": seq,
                "registration_id": item.registration_id,
                "old_path": old_path,
                "new_path": new_path,
                "reserved_rate": rate,
                "status": PENDING,
                "last_decision": None,
                "history": [],
            }
        )

    cap_tuple = normalize_capacities(
        graph, body.link_bandwidth, used_edges  # type: ignore[attr-defined]
    )
    capacities_str = {link_key(e): c for e, c in sorted(cap_tuple.items())}

    drill = {
        "id": new_id(),
        "topology_id": topology["id"],
        "name": (body.name or f"cutover-{new_id()[:8]}"),  # type: ignore[attr-defined]
        "created_at": now_iso(),
        "max_batch_size": max_batch_size,
        "capacities": capacities_str,
        "_capacity": cap_tuple,
        "lines": lines,
        "plan": None,
        "schedule": [],
        "events": [],
        "reschedules": [],
        "status": DRILL_PLANNED,
    }

    result = schedule_pending(lines, cap_tuple, max_batch_size)
    drill["plan"] = result.to_dict(include_diagnostics=True)
    drill["schedule"] = [
        _batch_state_from_scheduled(b, origin="initial") for b in result.batches
    ]
    if not result.feasible:
        drill["status"] = DRILL_BLOCKED
    _append_event(
        drill,
        "drill_created",
        {
            "line_count": len(lines),
            "max_batch_size": max_batch_size,
            "batch_count": result.batch_count,
            "feasible": result.feasible,
            "constrained_links": result.constrained,
        },
    )
    return drill


# ---------------------------------------------------------------------------
# Occupancy ledger
# ---------------------------------------------------------------------------
def _edge_sets(line: dict) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    return set(directed_edges(line["old_path"])), set(
        directed_edges(line["new_path"])
    )


def active_edges(line: dict) -> set[tuple[str, str]]:
    """Directed links currently occupied by the line under its state."""
    old_e, new_e = _edge_sets(line)
    status = line.get("status", PENDING)
    if status == SWITCHED:
        return set(new_e)
    if status == SWITCHING:
        # Union: overlapping old/new links count the rate only once.
        return old_e | new_e
    return set(old_e)  # pending


def live_occupancy(lines: list[dict]) -> dict[tuple[str, str], int]:
    """Current total reserved rate on every directed link."""
    occ: dict[tuple[str, str], int] = {}
    for line in lines:
        rate = line["reserved_rate"]
        for edge in active_edges(line):
            occ[edge] = occ.get(edge, 0) + rate
    return occ


def occupancy_string(occ: dict[tuple[str, str], int]) -> dict[str, int]:
    return {link_key(e): v for e, v in sorted(occ.items())}


def incremental_new_edges(line: dict) -> dict[tuple[str, str], int]:
    """Per-link added demand when a pending line is reserved on its new
    route: only new-route links that are NOT also on its old route."""
    old_e, new_e = _edge_sets(line)
    rate = line["reserved_rate"]
    return {e: rate for e in (new_e - old_e)}


def breach_links(
    peak: dict[tuple[str, str], int],
    capacity: dict[tuple[str, str], int],
    *,
    occupancy_before: Optional[dict[tuple[str, str], int]] = None,
    line_ids: Optional[list[str]] = None,
    line_index: Optional[dict[str, dict]] = None,
) -> list[dict]:
    """Structured report of links whose peak exceeds the ceiling."""
    out: list[dict] = []
    for edge in sorted(peak):
        cap = capacity.get(edge)
        if cap is None:
            # Every touched link is covered by validation; defensive only.
            continue
        if peak[edge] > cap:
            entry = {
                "link": link_key(edge),
                "source": edge[0],
                "target": edge[1],
                "capacity": cap,
                "occupancy": (occupancy_before or {}).get(edge, 0),
                "peak": peak[edge],
                "deficit": peak[edge] - cap,
            }
            if line_ids is not None:
                entry["line_ids"] = list(line_ids)
            if line_index is not None:
                contributors = sorted(
                    lid
                    for lid, ln in line_index.items()
                    if edge in active_edges(ln)
                    or edge in incremental_new_edges(ln)
                )
                entry["contributing_line_ids"] = contributors
            out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Minimum-batch scheduler (exhaustive DFS over subsets, n <= 8)
# ---------------------------------------------------------------------------
@dataclass
class ScheduledBatch:
    batch_no: int
    line_ids: list[str]
    peak: dict[str, int] = field(default_factory=dict)
    increments: dict[str, int] = field(default_factory=dict)
    max_utilization: float = 0.0

    def to_dict(self) -> dict:
        return {
            "batch_no": self.batch_no,
            "line_ids": self.line_ids,
            "peak_occupancy": dict(self.peak),
            "increment_occupancy": dict(self.increments),
            "max_utilization": round(self.max_utilization, 4),
        }


@dataclass
class ScheduleResult:
    feasible: bool
    batch_count: Optional[int]
    batches: list[ScheduledBatch]
    constrained: list[dict]
    unscheduled_line_ids: list[str]
    detail: str

    def to_dict(self, include_diagnostics: bool = True) -> dict:
        data = {
            "feasible": self.feasible,
            "batch_count": self.batch_count,
            "max_batch_size": None,  # filled by caller when embedded
            "batches": [b.to_dict() for b in self.batches],
            "detail": self.detail,
        }
        if include_diagnostics:
            data["constrained_links"] = self.constrained
            data["unscheduled_line_ids"] = self.unscheduled_line_ids
        return data


def _submasks(mask: int) -> list[int]:
    out = []
    b = mask
    while b:
        out.append(b)
        b = (b - 1) & mask
    return out


def schedule_pending(
    lines: list[dict],
    capacity: dict[tuple[str, str], int],
    max_batch_size: int,
    *,
    fixed_occupancy: Optional[dict[tuple[str, str], int]] = None,
    fixed_lines: Optional[list[dict]] = None,
) -> ScheduleResult:
    """Minimum-batch ordered partition of ``lines`` (all pending).

    ``fixed_occupancy`` is the ledger contributed by lines outside the
    schedulable set (already switched / still unknown); ``fixed_lines`` is
    the corresponding line records used for constrained-link attribution.
    Within the nominal plan every emitted batch is confirmed before the
    next starts, so completed lines later occupy their new routes only.

    Returns a feasible result with the minimum number of batches; if no
    partition exists even with singleton batches, returns a greedy
    best-effort prefix plus structured constrained-link diagnostics.
    """
    n = len(lines)
    if n == 0:
        return ScheduleResult(
            feasible=True,
            batch_count=0,
            batches=[],
            constrained=[],
            unscheduled_line_ids=[],
            detail="no pending lines to schedule",
        )

    full = (1 << n) - 1
    fixed = dict(fixed_occupancy or {})

    old_occ: list[dict[tuple[str, str], int]] = []
    new_occ: list[dict[tuple[str, str], int]] = []
    inc: list[dict[tuple[str, str], int]] = []
    ids = [ln["line_id"] for ln in lines]
    for ln in lines:
        rate = ln["reserved_rate"]
        old_e, new_e = _edge_sets(ln)
        old_occ.append({e: rate for e in old_e})
        new_occ.append({e: rate for e in new_e})
        inc.append({e: rate for e in (new_e - old_e)})

    def occupancy_at(done_mask: int) -> dict[tuple[str, str], int]:
        """Nominal ledger when ``done_mask`` lines are confirmed switched and
        every other schedulable line is still pending on its old route."""
        occ = dict(fixed)
        for i in range(n):
            contrib = new_occ[i] if (done_mask >> i) & 1 else old_occ[i]
            for e, v in contrib.items():
                occ[e] = occ.get(e, 0) + v
        return occ

    def increment_of(mask: int) -> dict[tuple[str, str], int]:
        out: dict[tuple[str, str], int] = {}
        for i in range(n):
            if (mask >> i) & 1:
                for e, v in inc[i].items():
                    out[e] = out.get(e, 0) + v
        return out

    def peak_at(done_mask: int, batch_mask: int) -> dict[tuple[str, str], int]:
        peak = occupancy_at(done_mask)
        for e, v in increment_of(batch_mask).items():
            peak[e] = peak.get(e, 0) + v
        return peak

    def fits(peak: dict[tuple[str, str], int]) -> bool:
        return all(peak.get(e, 0) <= capacity.get(e, 0) for e in peak)

    def seq_rank(seq: tuple[int, ...]) -> tuple:
        # Primary: fewer batches.  Tie-break: deterministic lexicographic
        # ordering of member index tuples (input order).
        return (
            len(seq),
            [tuple(i for i in range(n) if (m >> i) & 1) for m in seq],
        )

    # Exhaustive DFS with memoisation over the set of completed lines.
    memo: dict[int, Optional[tuple[int, ...]]] = {}

    def solve(done_mask: int) -> Optional[tuple[int, ...]]:
        if done_mask == full:
            return ()
        if done_mask in memo:
            return memo[done_mask]
        remaining = full ^ done_mask
        best: Optional[tuple[int, ...]] = None
        candidates = _submasks(remaining)
        # Larger batches first, then smaller mask integer: gives the search
        # a stable, packing-friendly order.
        candidates.sort(key=lambda m: (-m.bit_count(), m))
        for batch_mask in candidates:
            if batch_mask.bit_count() > max_batch_size:
                continue
            if not fits(peak_at(done_mask, batch_mask)):
                continue
            suffix = solve(done_mask | batch_mask)
            if suffix is None:
                continue
            candidate = (batch_mask,) + suffix
            if best is None or seq_rank(candidate) < seq_rank(best):
                best = candidate
        memo[done_mask] = best
        return best

    sequence = solve(0)

    if sequence is not None:
        batches: list[ScheduledBatch] = []
        done = 0
        for no, mask in enumerate(sequence, start=1):
            peak = peak_at(done, mask)
            increments = increment_of(mask)
            max_util = max(
                (peak[e] / capacity[e] for e in peak if capacity.get(e)),
                default=0.0,
            )
            batches.append(
                ScheduledBatch(
                    batch_no=no,
                    line_ids=[ids[i] for i in range(n) if (mask >> i) & 1],
                    peak=occupancy_string(peak),
                    increments=occupancy_string(increments),
                    max_utilization=max_util,
                )
            )
            done |= mask
        return ScheduleResult(
            feasible=True,
            batch_count=len(sequence),
            batches=batches,
            constrained=[],
            unscheduled_line_ids=[],
            detail=(
                f"minimum {len(sequence)} batch(es) for {n} pending line(s) "
                f"with per-batch cap {max_batch_size}; every batch peak is "
                "within link available bandwidth"
            ),
        )

    # No complete feasible partition: greedy best-effort prefix + diagnostics.
    greedy_masks: list[int] = []
    done = 0
    stuck_peak: Optional[dict[tuple[str, str], int]] = None
    stuck_batch: Optional[int] = None
    stuck_occ_before: Optional[dict[tuple[str, str], int]] = None
    while done != full:
        remaining = full ^ done
        feasible_batches = [
            m
            for m in _submasks(remaining)
            if m.bit_count() <= max_batch_size
            and fits(peak_at(done, m))
        ]
        if feasible_batches:
            feasible_batches.sort(key=lambda m: (-m.bit_count(), m))
            chosen = feasible_batches[0]
            greedy_masks.append(chosen)
            done |= chosen
            continue
        # Nothing fits: pick the batch (within the size cap) whose breach is
        # smallest, and report the constrained links at that stuck point.
        best_mask = None
        best_peak = None
        best_breach = None
        for m in _submasks(remaining):
            if m.bit_count() > max_batch_size:
                continue
            peak = peak_at(done, m)
            breach = sum(max(0, peak[e] - capacity.get(e, 0)) for e in peak)
            if best_breach is None or breach < best_breach or (
                breach == best_breach and (best_mask is None or m < best_mask)
            ):
                best_breach = breach
                best_mask = m
                best_peak = peak
        stuck_batch = best_mask
        stuck_peak = best_peak
        stuck_occ_before = occupancy_at(done)
        break

    batches = []
    done = 0
    for no, mask in enumerate(greedy_masks, start=1):
        peak = peak_at(done, mask)
        increments = increment_of(mask)
        max_util = max(
            (peak[e] / capacity[e] for e in peak if capacity.get(e)),
            default=0.0,
        )
        batches.append(
            ScheduledBatch(
                batch_no=no,
                line_ids=[ids[i] for i in range(n) if (mask >> i) & 1],
                peak=occupancy_string(peak),
                increments=occupancy_string(increments),
                max_utilization=max_util,
            )
        )
        done |= mask

    line_index = {ln["line_id"]: ln for ln in lines}
    for ln in fixed_lines or []:
        line_index.setdefault(ln["line_id"], ln)
    constrained = []
    unscheduled: list[str] = []
    if stuck_peak is not None and stuck_batch is not None:
        stuck_ids = [ids[i] for i in range(n) if (stuck_batch >> i) & 1]
        constrained = breach_links(
            stuck_peak,
            capacity,
            occupancy_before=stuck_occ_before,
            line_ids=stuck_ids,
            line_index=line_index,
        )
        unscheduled = [
            ids[i]
            for i in range(n)
            if not ((done >> i) & 1)
        ]
    return ScheduleResult(
        feasible=False,
        batch_count=None,
        batches=batches,
        constrained=constrained,
        unscheduled_line_ids=unscheduled,
        detail=(
            "not all pending lines can be scheduled under the current link "
            "bandwidth; constrained link(s) reported"
        ),
    )


# ---------------------------------------------------------------------------
# Drill state transitions
# ---------------------------------------------------------------------------
def _append_event(drill: dict, kind: str, payload: dict) -> dict:
    event = {"at": now_iso(), "kind": kind, **payload}
    drill["events"].append(event)
    return event


def _batch_state_from_scheduled(batch: ScheduledBatch, *, origin: str) -> dict:
    return {
        "batch_no": batch.batch_no,
        "batch_id": new_id(),
        "line_ids": list(batch.line_ids),
        "status": BATCH_PLANNED,
        "origin": origin,
        "peak_occupancy": dict(batch.peak),
        "increment_occupancy": dict(batch.increments),
        "max_utilization": batch.max_utilization,
        "started_at": None,
        "closed_at": None,
        "error": None,
        "reschedule_seq": None,
    }


def _find_schedule_batch(drill: dict, batch_no: int) -> dict:
    for batch in drill["schedule"]:
        if batch["batch_no"] == batch_no:
            return batch
    raise CutoverError(f"batch {batch_no} is not in the current schedule")


def start_batch(drill: dict, batch_no: int) -> dict:
    """Atomically reserve a scheduled batch's whole new-route bandwidth.

    On success the batch lines become ``switching`` (dual occupancy).  On
    failure a ``ReservationFailed`` is raised; the ledger and line states
    are untouched (only the batch failure audit record is written).
    """
    batch = _find_schedule_batch(drill, batch_no)
    if batch["status"] == BATCH_RESERVED:
        raise CutoverError(
            f"batch {batch_no} already reserved; report per-line results before "
            "starting it again"
        )
    if batch["status"] == BATCH_CLOSED:
        raise CutoverError(f"batch {batch_no} is already closed")

    line_index = {ln["line_id"]: ln for ln in drill["lines"]}
    missing = [lid for lid in batch["line_ids"] if lid not in line_index]
    if missing:
        raise CutoverError(f"batch {batch_no} references unknown line(s): {missing}")
    not_pending = [
        lid
        for lid in batch["line_ids"]
        if line_index[lid]["status"] != PENDING
    ]
    if not_pending:
        raise CutoverError(
            f"batch {batch_no} contains line(s) not awaiting start: {not_pending}; "
            "reschedule the pending lines first"
        )

    capacity = drill["_capacity"]
    occ_before = live_occupancy(drill["lines"])

    # Peak = current ledger (batch lines still on old routes) plus the
    # batch's new-only incremental demand.  Overlap links need no extra
    # reservation because the line's existing old-route share already
    # covers the same rate (counted once).
    peak = dict(occ_before)
    for lid in batch["line_ids"]:
        for edge, value in incremental_new_edges(line_index[lid]).items():
            peak[edge] = peak.get(edge, 0) + value

    constrained = breach_links(
        peak,
        capacity,
        occupancy_before=occ_before,
        line_ids=list(batch["line_ids"]),
        line_index=line_index,
    )
    if constrained:
        batch["status"] = BATCH_FAILED
        batch["error"] = "; ".join(
            f"{c['link']} peak {c['peak']} > available {c['capacity']} "
            f"(deficit {c['deficit']})"
            for c in constrained
        )
        _append_event(
            drill,
            "batch_reservation_failed",
            {
                "batch_no": batch_no,
                "line_ids": list(batch["line_ids"]),
                "constrained_links": constrained,
                "peak_occupancy": occupancy_string(peak),
                "occupancy_before": occupancy_string(occ_before),
                "rollback": "whole batch rejected; occupancy unchanged",
            },
        )
        raise ReservationFailed(
            f"batch {batch_no} reservation failed: {len(constrained)} link(s) "
            "would exceed available bandwidth; the whole batch was rolled back",
            batch_no=batch_no,
            constrained_links=constrained,
            peak=occupancy_string(peak),
            occupancy_before=occupancy_string(occ_before),
        )

    # Commit the reservation: flip the whole batch to switching together.
    now = now_iso()
    for lid in batch["line_ids"]:
        line_index[lid]["status"] = SWITCHING
        line_index[lid]["history"].append(
            {"at": now, "event": "reserved", "batch_no": batch_no}
        )
    batch["status"] = BATCH_RESERVED
    batch["started_at"] = now
    batch["error"] = None
    batch["peak_occupancy"] = occupancy_string(peak)
    drill["status"] = DRILL_RUNNING
    _append_event(
        drill,
        "batch_reserved",
        {
            "batch_no": batch_no,
            "line_ids": list(batch["line_ids"]),
            "peak_occupancy": occupancy_string(peak),
        },
    )
    return batch


def apply_line_report(
    drill: dict, line_id: str, decision: str, note: Optional[str] = None
) -> dict:
    """Apply one network-manager per-line report.

    ``switch`` -> line keeps the new route only (``switched``).
    ``cancel`` -> line returns to its old route and becomes pending again
    (``pending``) awaiting re-scheduling.
    A repeated identical decision is accepted idempotently; a conflicting
    terminal decision is rejected.
    """
    if decision not in (DECISION_SWITCH, DECISION_CANCEL):
        raise CutoverError(f"decision must be {DECISION_SWITCH!r} or {DECISION_CANCEL!r}")
    line = next((ln for ln in drill["lines"] if ln["line_id"] == line_id), None)
    if line is None:
        raise CutoverError(f"unknown drill line {line_id!r}")

    now = now_iso()
    if line["status"] == SWITCHED:
        if decision == DECISION_SWITCH:
            return line  # idempotent re-report
        raise CutoverError(
            f"line {line_id} already confirmed switch; cannot cancel"
        )
    if line["status"] == PENDING and line["last_decision"] == DECISION_CANCEL:
        if decision == DECISION_CANCEL:
            return line  # idempotent re-cancel
        raise CutoverError(
            f"line {line_id} was confirmed cancelled and is back on the old "
            "route pending re-schedule; start it in a new batch first"
        )
    if line["status"] == PENDING:
        raise CutoverError(
            f"line {line_id} has no active new-route reservation; start its "
            "batch before reporting a switch/cancel result"
        )

    # SWITCHING -> terminal decision
    if decision == DECISION_SWITCH:
        line["status"] = SWITCHED
        line["last_decision"] = DECISION_SWITCH
    else:
        line["status"] = PENDING
        line["last_decision"] = DECISION_CANCEL
    entry = {"at": now, "event": "report", "decision": decision}
    if note:
        entry["note"] = note
    line["history"].append(entry)
    _append_event(
        drill,
        "line_reported",
        {"line_id": line_id, "decision": decision, "note": note},
    )
    _refresh_batch_statuses(drill)
    _refresh_drill_status(drill)
    return line


def apply_reports(
    drill: dict, reports: list[dict], batch_no: Optional[int] = None
) -> list[dict]:
    applied = []
    for rep in reports:
        line = apply_line_report(
            drill, rep["line_id"], rep["decision"], rep.get("note")
        )
        applied.append({"line_id": line["line_id"], "status": line["status"],
                       "last_decision": line["last_decision"]})
    if batch_no is not None:
        _append_event(
            drill,
            "batch_reports_submitted",
            {"batch_no": batch_no, "count": len(reports)},
        )
    return applied


def _refresh_batch_statuses(drill: dict) -> None:
    line_index = {ln["line_id"]: ln for ln in drill["lines"]}
    for batch in drill["schedule"]:
        if batch["status"] != BATCH_RESERVED:
            continue
        states = [line_index[lid]["status"] for lid in batch["line_ids"]]
        if not any(s == SWITCHING for s in states):
            batch["status"] = BATCH_CLOSED
            batch["closed_at"] = now_iso()


def _refresh_drill_status(drill: dict) -> None:
    statuses = [ln["status"] for ln in drill["lines"]]
    if all(s == SWITCHED for s in statuses):
        drill["status"] = DRILL_COMPLETED
    elif drill["status"] != DRILL_BLOCKED:
        drill["status"] = DRILL_RUNNING


def reschedule_pending(drill: dict, reason: Optional[str] = None) -> dict:
    """Re-partition the currently pending lines against the live ledger.

    Lines that are switched contribute new-route occupancy; lines whose
    result is still unknown (switching) keep occupying both routes and are
    fixed baseline.  Cancelled lines are pending again and re-enter the
    partition.  The current schedule is replaced; the original plan and all
    history are retained.
    """
    pending = [ln for ln in drill["lines"] if ln["status"] == PENDING]
    fixed_lines = [ln for ln in drill["lines"] if ln["status"] != PENDING]
    fixed_occ = live_occupancy(fixed_lines) if fixed_lines else {}

    result = schedule_pending(
        pending,
        drill["_capacity"],
        drill["max_batch_size"],
        fixed_occupancy=fixed_occ,
        fixed_lines=fixed_lines,
    )

    seq = len(drill["reschedules"]) + 1
    record = {
        "seq": seq,
        "at": now_iso(),
        "reason": reason or "re-schedule pending lines against actual occupancy",
        "pending_line_ids": [ln["line_id"] for ln in pending],
        "fixed_occupancy": occupancy_string(fixed_occ),
        "feasible": result.feasible,
        "batch_count": result.batch_count,
        "batches": [b.to_dict() for b in result.batches],
        "constrained_links": result.constrained,
        "unscheduled_line_ids": result.unscheduled_line_ids,
        "detail": result.detail,
    }
    drill["reschedules"].append(record)
    _append_event(
        drill,
        "rescheduled",
        {
            "seq": seq,
            "pending_line_ids": record["pending_line_ids"],
            "feasible": result.feasible,
            "batch_count": result.batch_count,
            "constrained_links": result.constrained,
        },
    )

    drill["schedule"] = [
        _batch_state_from_scheduled(b, origin="reschedule")
        for b in result.batches
    ]
    for batch, state in zip(drill["schedule"], result.batches):
        batch["reschedule_seq"] = seq

    if not result.feasible:
        drill["status"] = DRILL_BLOCKED
    elif drill["status"] == DRILL_BLOCKED:
        # A previous blocked reschedule may now be resolvable (e.g. an
        # unresolved line was reported); return to running/planned flow.
        drill["status"] = DRILL_RUNNING if any(
            ln["status"] != PENDING for ln in drill["lines"]
        ) else DRILL_PLANNED
    return record
