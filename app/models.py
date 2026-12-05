"""Pydantic schemas for the HTTP API."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class EdgeIn(BaseModel):
    source: str = Field(min_length=1, examples=["A"])
    target: str = Field(min_length=1, examples=["B"])
    cost: int = Field(gt=0, examples=[10])


class TopologyCreate(BaseModel):
    name: str = Field(min_length=1, examples=["backbone"])
    edges: list[EdgeIn] = Field(min_length=1)


class TopologyResponse(BaseModel):
    id: str
    name: str
    version: int
    nodes: list[str]
    edges: list[EdgeIn]
    created_at: str


class PlanRequest(BaseModel):
    path: list[str] = Field(
        min_length=2,
        description="Specified hop-by-hop line, as an ordered node list.",
        examples=[["A", "B", "C", "D"]],
    )
    label_limit: int = Field(
        ge=1, description="Maximum labels the ingress device can push.", examples=[3]
    )


class SegmentModel(BaseModel):
    type: Literal["node", "adjacency"]
    source: str
    target: str
    hops: list[str] = Field(
        min_length=2, description="Specified sub-path this segment covers."
    )


class PlanResponse(BaseModel):
    feasible: bool
    label_count: Optional[int]
    min_labels_required: int
    segments: Optional[list[SegmentModel]]
    detail: str


class RegistrationCreate(BaseModel):
    path: list[str] = Field(min_length=2)
    label_limit: int = Field(ge=1)
    segments: list[SegmentModel] = Field(min_length=1)


class RegistrationResponse(BaseModel):
    id: str
    topology_id: str
    path: list[str]
    label_limit: int
    segments: list[SegmentModel]
    topology_version: int
    created_at: str
    history: list[dict]


class CostUpdateRequest(BaseModel):
    updates: list[EdgeIn] = Field(
        min_length=1, description="New costs for existing links."
    )


class CostUpdateResponse(BaseModel):
    topology_id: str
    version: int
    applied: int


class DeviationModel(BaseModel):
    segment_index: int
    hop_index: int
    from_node: str
    expected_next: Optional[str]
    alternative_next: Optional[str]
    reason: str


class RevalidateResponse(BaseModel):
    registration_id: str
    topology_id: str
    topology_version: int
    status: Literal["valid", "at_risk"]
    deviation: Optional[DeviationModel]
    alternative: Optional[PlanResponse]
    detail: str


# ---------------------------------------------------------------------------
# Cutover drill (backup-line migration batching)
# ---------------------------------------------------------------------------
class CutoverLineIn(BaseModel):
    registration_id: str = Field(
        min_length=1,
        description="ID of a registered dedicated line in this topology; "
        "its recorded path is the old route.",
        examples=["reg_ab12cd34ef56"],
    )
    new_path: list[str] = Field(
        min_length=2,
        description="New hop-by-hop route with the same origin and destination "
        "as the registered line; no directed link may repeat.",
        examples=[["A", "E", "D"]],
    )
    reserved_rate: int = Field(
        gt=0, description="Reserved bandwidth rate of this line (positive integer).",
        examples=[10],
    )


class LinkBandwidthIn(BaseModel):
    source: str = Field(min_length=1, examples=["A"])
    target: str = Field(min_length=1, examples=["B"])
    available: int = Field(
        gt=0,
        description="Available bandwidth (occupancy ceiling) of this directed link.",
        examples=[100],
    )


class CutoverDrillCreate(BaseModel):
    name: Optional[str] = Field(default=None, examples=["pre-maintenance-batch-1"])
    max_batch_size: int = Field(
        ge=1, le=8,
        description="Maximum number of lines allowed in one cutover batch.",
        examples=[2],
    )
    link_bandwidth: list[LinkBandwidthIn] = Field(
        min_length=1,
        description="Available bandwidth for every directed link used by the "
        "old or new routes (extra topology links may be included).",
    )
    lines: list[CutoverLineIn] = Field(
        min_length=1,
        max_length=8,
        description="At most 8 registered lines of the same topology.",
    )


class ConstrainedLinkModel(BaseModel):
    link: str
    source: str
    target: str
    capacity: int
    occupancy: int
    peak: int
    deficit: int
    line_ids: Optional[list[str]] = None
    contributing_line_ids: Optional[list[str]] = None


class PlannedBatchModel(BaseModel):
    batch_no: int
    line_ids: list[str]
    peak_occupancy: dict[str, int]
    increment_occupancy: dict[str, int]
    max_utilization: float


class CutoverPlanModel(BaseModel):
    feasible: bool
    batch_count: Optional[int]
    batches: list[PlannedBatchModel]
    constrained_links: list[ConstrainedLinkModel] = []
    unscheduled_line_ids: list[str] = []
    detail: str


class CutoverLineModel(BaseModel):
    line_id: str
    seq: int
    registration_id: str
    old_path: list[str]
    new_path: list[str]
    reserved_rate: int
    status: Literal["pending", "switching", "switched"]
    last_decision: Optional[Literal["switch", "cancel"]]
    history: list[dict]


class BatchStateModel(BaseModel):
    batch_no: int
    batch_id: str
    line_ids: list[str]
    status: Literal["planned", "reserved", "failed", "closed"]
    origin: Literal["initial", "reschedule"]
    peak_occupancy: dict[str, int]
    increment_occupancy: dict[str, int]
    max_utilization: float
    started_at: Optional[str]
    closed_at: Optional[str]
    error: Optional[str]
    reschedule_seq: Optional[int]


class LinkStatusModel(BaseModel):
    link: str
    source: str
    target: str
    capacity: int
    occupancy: int
    utilization: float


class RescheduleRecordModel(BaseModel):
    seq: int
    at: str
    reason: str
    pending_line_ids: list[str]
    fixed_occupancy: dict[str, int]
    feasible: bool
    batch_count: Optional[int]
    batches: list[PlannedBatchModel]
    constrained_links: list[ConstrainedLinkModel]
    unscheduled_line_ids: list[str]
    detail: str


class CutoverDrillResponse(BaseModel):
    id: str
    topology_id: str
    name: str
    created_at: str
    max_batch_size: int
    line_count: int
    status: Literal["planned", "running", "completed", "blocked"]
    capacities: dict[str, int]
    lines: list[CutoverLineModel]
    plan: CutoverPlanModel
    schedule: list[BatchStateModel]
    occupancy: dict[str, int]
    link_status: list[LinkStatusModel]
    reschedules: list[RescheduleRecordModel]
    events: list[dict]


class LineReportIn(BaseModel):
    line_id: str = Field(min_length=1)
    decision: Literal["switch", "cancel"]
    note: Optional[str] = None


class BatchReportsIn(BaseModel):
    batch_no: Optional[int] = Field(
        default=None,
        description="Optional current-schedule batch number these reports belong to.",
    )
    reports: list[LineReportIn] = Field(min_length=1)


class LineDecisionIn(BaseModel):
    decision: Literal["switch", "cancel"]
    note: Optional[str] = None


class RescheduleRequest(BaseModel):
    reason: Optional[str] = Field(
        default=None, description="Optional operator note recorded in the audit log."
    )


class BatchStartResponse(BaseModel):
    drill_id: str
    batch_no: int
    status: str
    started_at: Optional[str]
    peak_occupancy: dict[str, int]
    occupancy_after_reservation: dict[str, int]
    drill: CutoverDrillResponse


class RescheduleResponse(BaseModel):
    drill_id: str
    reschedule: RescheduleRecordModel
    drill: CutoverDrillResponse
