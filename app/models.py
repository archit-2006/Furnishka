"""Pydantic schemas and domain models for the Order Routing API."""

from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator


DepotCode = Literal["DEL", "BOM", "BLR", "HYD"]
LicenceClass = Literal["LMV", "HMV"]
TruckStatus = Literal["available", "maintenance"]
Priority = Literal["express", "standard"]
AssignmentStatus = Literal["assigned", "completed", "cancelled"]


class Driver(BaseModel):
    driver_id: str
    name: str
    licence_class: LicenceClass
    hazmat_certified: bool
    depot: DepotCode
    hours_driven_today: float
    on_duty: bool
    rating: float
    assigned_order_id: Optional[str] = None


class Truck(BaseModel):
    truck_id: str
    type: str
    capacity_kg: float
    capacity_m3: float
    gvw_kg: float
    refrigerated: bool
    hazmat_approved: bool
    depot: DepotCode
    status: TruckStatus
    assigned_order_id: Optional[str] = None


class OrderRequest(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=64)
    customer: str = Field(..., min_length=1, max_length=128)
    pickup_lat: float = Field(..., ge=-90.0, le=90.0)
    pickup_lon: float = Field(..., ge=-180.0, le=180.0)
    drop_lat: float = Field(..., ge=-90.0, le=90.0)
    drop_lon: float = Field(..., ge=-180.0, le=180.0)
    weight_kg: float = Field(..., gt=0.0)
    volume_m3: float = Field(..., gt=0.0)
    temp_controlled: bool = False
    hazmat: bool = False
    priority: Priority = "standard"

    @field_validator("order_id", "customer")
    @classmethod
    def strip_non_empty(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped


class BatchOrderRequest(BaseModel):
    orders: list[OrderRequest] = Field(..., min_length=1)


class AssignmentResponse(BaseModel):
    order_id: str
    customer: str
    depot: DepotCode
    driver: Driver
    truck: Truck
    pickup_distance_km: float
    drop_distance_km: float
    total_distance_km: float
    estimated_hours: float
    score: float
    reason: str
    status: AssignmentStatus
    priority: Priority
    idempotent_replay: bool = False


class RoutingFailureDetail(BaseModel):
    order_id: str
    routed: bool = False
    message: str
    blocking_reasons: list[str]


class BatchOrderResultItem(BaseModel):
    order_id: str
    routed: bool
    assignment: Optional[AssignmentResponse] = None
    failure: Optional[RoutingFailureDetail] = None


class BatchRouteResponse(BaseModel):
    total: int
    routed_count: int
    failed_count: int
    results: list[BatchOrderResultItem]


class ActionResponse(BaseModel):
    order_id: str
    status: AssignmentStatus
    message: str


class HealthResponse(BaseModel):
    status: str
    drivers_total: int
    drivers_available: int
    trucks_total: int
    trucks_available: int
    open_assignments: int
