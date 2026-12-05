"""FastAPI application: offline segment-routing orchestration plus the
backup-line cutover drill API (minimum-batch migration planning, atomic
batch reservation, per-line confirm/cancel reporting and re-scheduling)."""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, HTTPException

from . import cutover as co
from .models import (
    BatchReportsIn,
    BatchStartResponse,
    CostUpdateRequest,
    CostUpdateResponse,
    CutoverDrillCreate,
    CutoverDrillResponse,
    LineDecisionIn,
    PlanRequest,
    PlanResponse,
    RegistrationCreate,
    RegistrationResponse,
    RescheduleRequest,
    RescheduleResponse,
    RevalidateResponse,
    TopologyCreate,
    TopologyResponse,
)
from .sr import Graph, GraphError, Segment, plan, revalidate, validate_stack
from .store import Store

app = FastAPI(
    title="Offline Segment Routing & Cutover Orchestrator",
    summary=(
        "Plan minimum-label segment stacks, register and re-validate them, "
        "and run backup-line cutover drills: minimum-batch migration with "
        "atomic whole-batch bandwidth reservation, per-line switch/cancel "
        "reports and occupancy-driven re-scheduling."
    ),
    version="1.1.0",
)
store = Store()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _topology_or_404(topology_id: str) -> dict:
    topo = store.get_topology(topology_id)
    if topo is None:
        raise HTTPException(status_code=404, detail=f"unknown topology {topology_id!r}")
    return topo


def _registration_or_404(topo: dict, registration_id: str) -> dict:
    reg = store.get_registration(topo, registration_id)
    if reg is None:
        raise HTTPException(
            status_code=404, detail=f"unknown registration {registration_id!r}"
        )
    return reg


def _topology_response(rec: dict) -> TopologyResponse:
    graph: Graph = rec["graph"]
    return TopologyResponse(
        id=rec["id"],
        name=rec["name"],
        version=rec["version"],
        nodes=graph.nodes(),
        edges=graph.edges(),
        created_at=rec["created_at"],
    )


def _registration_response(reg: dict) -> RegistrationResponse:
    return RegistrationResponse(
        id=reg["id"],
        topology_id=reg["topology_id"],
        path=reg["path"],
        label_limit=reg["label_limit"],
        segments=reg["segments"],
        topology_version=reg["topology_version"],
        created_at=reg["created_at"],
        history=reg["history"],
    )


def _drill_or_404(topo: dict, drill_id: str) -> dict:
    drill = store.get_drill(topo, drill_id)
    if drill is None:
        raise HTTPException(
            status_code=404, detail=f"unknown cutover drill {drill_id!r}"
        )
    return drill


def _drill_response(drill: dict) -> CutoverDrillResponse:
    """Build the JSON snapshot of a drill, computing the live ledger and
    per-link capacity/occupancy table."""
    occ_edges = co.live_occupancy(drill["lines"])
    occupancy = co.occupancy_string(occ_edges)
    capacities: dict[str, int] = drill["capacities"]
    link_status = []
    for key, capacity in sorted(capacities.items()):
        source, target = co.parse_link_key(key)
        used = occupancy.get(key, 0)
        link_status.append(
            {
                "link": key,
                "source": source,
                "target": target,
                "capacity": capacity,
                "occupancy": used,
                "utilization": round(used / capacity, 4) if capacity else 0.0,
            }
        )
    return CutoverDrillResponse(
        id=drill["id"],
        topology_id=drill["topology_id"],
        name=drill["name"],
        created_at=drill["created_at"],
        max_batch_size=drill["max_batch_size"],
        line_count=len(drill["lines"]),
        status=drill["status"],
        capacities=capacities,
        lines=drill["lines"],
        plan=drill["plan"],
        schedule=drill["schedule"],
        occupancy=occupancy,
        link_status=link_status,
        reschedules=drill["reschedules"],
        events=drill["events"],
    )


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def root() -> dict:
    return {
        "service": "offline segment routing & cutover orchestrator",
        "docs": "/docs",
        "health": "/health",
        "cutover_drills": "/topologies/{topology_id}/cutover-drills",
    }


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/topologies", status_code=201, response_model=TopologyResponse)
def create_topology(body: TopologyCreate) -> TopologyResponse:
    """Register a directed topology with positive integer link costs."""
    graph = Graph()
    try:
        for edge in body.edges:
            graph.add_edge(edge.source, edge.target, edge.cost)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _topology_response(store.create_topology(body.name, graph))


@app.get("/topologies/{topology_id}", response_model=TopologyResponse)
def get_topology(topology_id: str) -> TopologyResponse:
    return _topology_response(_topology_or_404(topology_id))


@app.post("/topologies/{topology_id}/plans", response_model=PlanResponse)
def create_plan(topology_id: str, body: PlanRequest) -> PlanResponse:
    """Compute a minimum-label segment stack for a specified line.

    Adjacency segments follow the specified hop; a node segment is used
    only when every shortest path to its target matches the specified
    sub-path.  Returns the stack and its label count, or reports that no
    stack fits within the label limit.
    """
    topo = _topology_or_404(topology_id)
    try:
        result = plan(topo["graph"], body.path, body.label_limit)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PlanResponse(**result.to_dict())


@app.post(
    "/topologies/{topology_id}/registrations",
    status_code=201,
    response_model=RegistrationResponse,
)
def create_registration(
    topology_id: str, body: RegistrationCreate
) -> RegistrationResponse:
    """Register an adopted segment stack (validated against current costs)."""
    topo = _topology_or_404(topology_id)
    try:
        segments = [Segment.from_dict(s.model_dump()) for s in body.segments]
        validate_stack(topo["graph"], body.path, segments, body.label_limit)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    reg = store.create_registration(topo, body.path, body.label_limit, segments)
    return _registration_response(reg)


@app.get(
    "/topologies/{topology_id}/registrations",
    response_model=list[RegistrationResponse],
)
def list_registrations(topology_id: str) -> list[RegistrationResponse]:
    topo = _topology_or_404(topology_id)
    return [_registration_response(r) for r in store.list_registrations(topo)]


@app.get(
    "/topologies/{topology_id}/registrations/{registration_id}",
    response_model=RegistrationResponse,
)
def get_registration(topology_id: str, registration_id: str) -> RegistrationResponse:
    """Fetch the original registered stack (kept for audit) plus its
    revalidation history."""
    topo = _topology_or_404(topology_id)
    return _registration_response(_registration_or_404(topo, registration_id))


@app.post("/topologies/{topology_id}/cost-updates", response_model=CostUpdateResponse)
def update_costs(topology_id: str, body: CostUpdateRequest) -> CostUpdateResponse:
    """Re-price existing links; bumps the topology version."""
    topo = _topology_or_404(topology_id)
    updates = [(u.source, u.target, u.cost) for u in body.updates]
    try:
        version = store.apply_cost_updates(topo, updates)
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CostUpdateResponse(
        topology_id=topology_id, version=version, applied=len(updates)
    )


@app.post(
    "/topologies/{topology_id}/registrations/{registration_id}/revalidate",
    response_model=RevalidateResponse,
)
def revalidate_registration(topology_id: str, registration_id: str) -> RevalidateResponse:
    """Re-check a registered stack against the current costs.

    If the original stack may drift off the specified line, the response
    pinpoints the earliest possibly deviating hop and carries an
    alternative stack (or reports that none fits the label limit).  The
    original registration is kept unchanged for audit.
    """
    topo = _topology_or_404(topology_id)
    reg = _registration_or_404(topo, registration_id)
    segments = [Segment.from_dict(s) for s in reg["segments"]]
    try:
        result = revalidate(topo["graph"], reg["path"], segments, reg["label_limit"])
    except GraphError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    store.append_history(
        reg,
        {
            "topology_version": topo["version"],
            "status": result.status,
            "deviation": result.deviation.to_dict() if result.deviation else None,
        },
    )

    if result.status == "valid":
        detail = "registered stack still realises the specified line under current costs"
        alternative = None
    else:
        assert result.alternative is not None
        alternative = PlanResponse(**result.alternative.to_dict())
        if result.alternative.feasible:
            detail = (
                "registered stack may deviate from the specified line; "
                "an alternative stack is provided"
            )
        else:
            detail = (
                "registered stack may deviate from the specified line and "
                "no alternative stack fits within the label limit"
            )
    return RevalidateResponse(
        registration_id=reg["id"],
        topology_id=topo["id"],
        topology_version=topo["version"],
        status=result.status,
        deviation=result.deviation.to_dict() if result.deviation else None,
        alternative=alternative,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Cutover drills (backup-line migration)
# ---------------------------------------------------------------------------
def _cutover_error(exc: co.CutoverError) -> HTTPException:
    if isinstance(exc, co.ReservationFailed):
        # 409: the attempted batch conflicts with current bandwidth state;
        # the whole batch has been rolled back and occupancy is unchanged.
        return HTTPException(status_code=409, detail=exc.detail_payload())
    return HTTPException(status_code=400, detail=str(exc))


@app.post(
    "/topologies/{topology_id}/cutover-drills",
    status_code=201,
    response_model=CutoverDrillResponse,
    tags=["cutover-drills"],
    summary="Create a cutover drill and compute the minimum-batch plan",
)
@app.post(
    "/topologies/{topology_id}/cutovers",
    status_code=201,
    response_model=CutoverDrillResponse,
    include_in_schema=False,
    tags=["cutover-drills"],
)
def create_cutover_drill(
    topology_id: str, body: CutoverDrillCreate
) -> CutoverDrillResponse:
    """Select up to 8 registered lines of one topology, supply each line's
    new same-endpoint hop-by-hop route and reserved rate, the available
    bandwidth of every directed link and the per-batch line cap.

    The response carries the minimum number of batches and each batch's
    peak occupancy (old routes stay occupied; a line's overlapping
    old/new links count once).  If no batch partition fits the bandwidth
    ceilings, the drill is stored as ``blocked`` with constrained-link
    diagnostics instead of failing silently.
    """
    topo = _topology_or_404(topology_id)
    try:
        drill = co.build_drill_record(topo, body)
    except co.CutoverError as exc:
        raise _cutover_error(exc) from exc
    store.create_drill(topo, drill)
    return _drill_response(drill)


@app.get(
    "/topologies/{topology_id}/cutover-drills",
    response_model=list[CutoverDrillResponse],
    tags=["cutover-drills"],
    summary="List cutover drills of a topology",
)
@app.get(
    "/topologies/{topology_id}/cutovers",
    response_model=list[CutoverDrillResponse],
    include_in_schema=False,
    tags=["cutover-drills"],
)
def list_cutover_drills(topology_id: str) -> list[CutoverDrillResponse]:
    topo = _topology_or_404(topology_id)
    return [_drill_response(d) for d in store.list_drills(topo)]


@app.get(
    "/topologies/{topology_id}/cutover-drills/{drill_id}",
    response_model=CutoverDrillResponse,
    tags=["cutover-drills"],
    summary="Fetch a drill: plan, schedule, live occupancy and audit events",
)
@app.get(
    "/topologies/{topology_id}/cutovers/{drill_id}",
    response_model=CutoverDrillResponse,
    include_in_schema=False,
    tags=["cutover-drills"],
)
def get_cutover_drill(topology_id: str, drill_id: str) -> CutoverDrillResponse:
    topo = _topology_or_404(topology_id)
    return _drill_response(_drill_or_404(topo, drill_id))


@app.post(
    "/topologies/{topology_id}/cutover-drills/{drill_id}/batches/{batch_no}/start",
    response_model=BatchStartResponse,
    tags=["cutover-drills"],
    summary="Start a batch: atomically reserve its whole new-route bandwidth",
)
@app.post(
    "/topologies/{topology_id}/cutovers/{drill_id}/batches/{batch_no}/start",
    response_model=BatchStartResponse,
    include_in_schema=False,
    tags=["cutover-drills"],
)
def start_cutover_batch(
    topology_id: str, drill_id: str, batch_no: int
) -> BatchStartResponse:
    """Reserve the entire batch's new-route bandwidth against the live
    ledger.  Old routes remain occupied and overlapping old/new links of
    the same line count once.  On any link overflow the whole batch is
    rejected (HTTP 409 with constrained links) and occupancy is unchanged.
    """
    topo = _topology_or_404(topology_id)
    drill = _drill_or_404(topo, drill_id)
    with store._lock:  # noqa: SLF001 - atomic read/check/commit
        try:
            batch = co.start_batch(drill, batch_no)
        except co.CutoverError as exc:
            raise _cutover_error(exc) from exc
        snapshot = _drill_response(drill)
        occ_after = co.occupancy_string(co.live_occupancy(drill["lines"]))
    return BatchStartResponse(
        drill_id=drill_id,
        batch_no=batch_no,
        status=batch["status"],
        started_at=batch["started_at"],
        peak_occupancy=dict(batch["peak_occupancy"]),
        occupancy_after_reservation=occ_after,
        drill=snapshot,
    )


@app.post(
    "/topologies/{topology_id}/cutover-drills/{drill_id}/reports",
    response_model=CutoverDrillResponse,
    tags=["cutover-drills"],
    summary="Report per-line switch/cancel results for a batch",
)
@app.post(
    "/topologies/{topology_id}/cutovers/{drill_id}/reports",
    response_model=CutoverDrillResponse,
    include_in_schema=False,
    tags=["cutover-drills"],
)
def report_cutover_results(
    topology_id: str, drill_id: str, body: BatchReportsIn
) -> CutoverDrillResponse:
    """Network-management reports, line by line.

    ``switch`` keeps only the new route; ``cancel`` returns the line to its
    old route as pending for re-scheduling.  Lines not yet reported keep
    occupying both routes.  Reports may be submitted one line at a time or
    as a batch list.
    """
    topo = _topology_or_404(topology_id)
    drill = _drill_or_404(topo, drill_id)
    with store._lock:  # noqa: SLF001
        try:
            co.apply_reports(
                drill,
                [r.model_dump() for r in body.reports],
                batch_no=body.batch_no,
            )
        except co.CutoverError as exc:
            raise _cutover_error(exc) from exc
        return _drill_response(drill)


@app.post(
    "/topologies/{topology_id}/cutover-drills/{drill_id}/lines/{line_id}/report",
    response_model=CutoverDrillResponse,
    tags=["cutover-drills"],
    summary="Report a single line's switch/cancel result",
)
@app.post(
    "/topologies/{topology_id}/cutovers/{drill_id}/lines/{line_id}/report",
    response_model=CutoverDrillResponse,
    include_in_schema=False,
    tags=["cutover-drills"],
)
def report_cutover_line(
    topology_id: str, drill_id: str, line_id: str, body: LineDecisionIn
) -> CutoverDrillResponse:
    """Convenience endpoint for one-by-one network-manager reports."""
    topo = _topology_or_404(topology_id)
    drill = _drill_or_404(topo, drill_id)
    with store._lock:  # noqa: SLF001
        try:
            co.apply_line_report(drill, line_id, body.decision, body.note)
        except co.CutoverError as exc:
            raise _cutover_error(exc) from exc
        return _drill_response(drill)


@app.post(
    "/topologies/{topology_id}/cutover-drills/{drill_id}/reschedule",
    response_model=RescheduleResponse,
    tags=["cutover-drills"],
    summary="Re-schedule pending lines against the actual occupancy",
)
@app.post(
    "/topologies/{topology_id}/cutovers/{drill_id}/reschedule",
    response_model=RescheduleResponse,
    include_in_schema=False,
    tags=["cutover-drills"],
)
def reschedule_cutover(
    topology_id: str,
    drill_id: str,
    body: Optional[RescheduleRequest] = None,
) -> RescheduleResponse:
    """Re-partition the lines still awaiting start (including cancelled
    ones) around the real ledger: confirmed switches occupy new routes,
    unreported lines keep both routes.  If the pending lines cannot all be
    scheduled, the result flags the constrained directed links with peak,
    capacity and deficit.
    """
    topo = _topology_or_404(topology_id)
    drill = _drill_or_404(topo, drill_id)
    reason = body.reason if body is not None else None
    with store._lock:  # noqa: SLF001
        record = co.reschedule_pending(drill, reason=reason)
        snapshot = _drill_response(drill)
    return RescheduleResponse(
        drill_id=drill_id,
        reschedule=record,
        drill=snapshot,
    )
