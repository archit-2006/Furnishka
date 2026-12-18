"""FastAPI application and HTTP endpoints for the Order Routing API."""

import sqlite3
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Response, status
from fastapi.responses import FileResponse

from app.db import DEFAULT_DATA_DIR, DEFAULT_DB_PATH, Database
from app.models import (
    ActionResponse,
    AssignmentResponse,
    AssignmentStatus,
    BatchOrderRequest,
    BatchOrderResultItem,
    BatchRouteResponse,
    Driver,
    HealthResponse,
    OrderRequest,
    RoutingFailureDetail,
    Truck,
)
from app.routing import find_best_route, sort_batch_orders


def _build_assignment_response(
    db: Database,
    row: sqlite3.Row,
    conn: sqlite3.Connection,
    idempotent_replay: bool = False,
) -> AssignmentResponse:
    driver, truck = db.get_driver_and_truck(row["driver_id"], row["truck_id"], conn=conn)
    return AssignmentResponse(
        order_id=row["order_id"],
        customer=row["customer"],
        depot=row["depot"],
        driver=driver,
        truck=truck,
        pickup_distance_km=row["pickup_distance_km"],
        drop_distance_km=row["drop_distance_km"],
        total_distance_km=row["total_distance_km"],
        estimated_hours=row["estimated_hours"],
        score=row["score"],
        reason=row["reason"],
        status=row["status"],
        priority=row["priority"],
        idempotent_replay=idempotent_replay,
    )


def _route_single_in_tx(
    db: Database,
    order: OrderRequest,
    conn: sqlite3.Connection,
) -> tuple[Optional[AssignmentResponse], Optional[RoutingFailureDetail], bool]:
    """Route or replay one order inside an active DB transaction.

    Returns (assignment, failure, is_conflict).
    """
    payload_json = db.canonical_order_json(order)
    existing = db.get_assignment_row(order.order_id, conn=conn)
    if existing is not None:
        if existing["order_payload_json"] != payload_json:
            return (
                None,
                RoutingFailureDetail(
                    order_id=order.order_id,
                    message=f"Order '{order.order_id}' already exists with different parameters.",
                    blocking_reasons=[
                        "Duplicate order_id with conflicting payload."
                    ],
                ),
                True,
            )
        return _build_assignment_response(db, existing, conn, idempotent_replay=True), None, False

    drivers = db.list_drivers(available_only=False, conn=conn)
    trucks = db.list_trucks(available_only=False, conn=conn)
    outcome = find_best_route(order, drivers, trucks)
    if outcome.match is None:
        return (
            None,
            RoutingFailureDetail(
                order_id=order.order_id,
                message=f"Order '{order.order_id}' could not be routed.",
                blocking_reasons=outcome.blocking_reasons,
            ),
            False,
        )

    m = outcome.match
    conn.execute(
        """
        INSERT INTO assignments (
            order_id, customer, depot, driver_id, truck_id,
            pickup_distance_km, drop_distance_km, total_distance_km,
            estimated_hours, score, reason, status, priority, order_payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'assigned', ?, ?)
        """,
        (
            order.order_id,
            order.customer,
            m.depot,
            m.driver.driver_id,
            m.truck.truck_id,
            m.pickup_distance_km,
            m.drop_distance_km,
            m.total_distance_km,
            m.estimated_hours,
            m.score,
            m.reason,
            order.priority,
            payload_json,
        ),
    )
    created_row = db.get_assignment_row(order.order_id, conn=conn)
    assert created_row is not None
    return _build_assignment_response(db, created_row, conn, idempotent_replay=False), None, False


def create_app(
    db_path: Path | str = DEFAULT_DB_PATH,
    data_dir: Path | str = DEFAULT_DATA_DIR,
) -> FastAPI:
    db = Database(db_path=db_path, data_dir=data_dir)
    db.seed_if_empty()

    app = FastAPI(
        title="Order Routing API",
        description="Routes delivery orders to optimal available (driver, truck) pairs.",
        version="1.0.0",
    )
    app.state.db = db

    static_dir = Path(__file__).resolve().parent / "static"

    @app.get("/")
    def root() -> dict[str, object]:
        return {
            "service": "Order Routing API",
            "ui": "/ui",
            "docs": "/docs",
            "health": "/health",
            "endpoints": [
                "GET /ui",
                "GET /health",
                "GET /drivers",
                "GET /trucks",
                "POST /orders/route",
                "POST /orders/route-batch",
                "GET /assignments",
                "GET /assignments/{order_id}",
                "DELETE /assignments/{order_id}",
                "POST /assignments/{order_id}/complete",
            ],
        }

    @app.get("/ui", include_in_schema=False)
    def ui() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        drivers_all = db.list_drivers(available_only=False)
        drivers_avail = db.list_drivers(available_only=True)
        trucks_all = db.list_trucks(available_only=False)
        trucks_avail = db.list_trucks(available_only=True)
        open_assignments = db.list_assignment_rows(status="assigned")
        return HealthResponse(
            status="ok",
            drivers_total=len(drivers_all),
            drivers_available=len(drivers_avail),
            trucks_total=len(trucks_all),
            trucks_available=len(trucks_avail),
            open_assignments=len(open_assignments),
        )

    @app.get("/drivers", response_model=list[Driver])
    def get_drivers(
        available_only: bool = Query(default=False, description="Filter to on-duty unassigned drivers"),
    ) -> list[Driver]:
        return db.list_drivers(available_only=available_only)

    @app.get("/trucks", response_model=list[Truck])
    def get_trucks(
        available_only: bool = Query(default=False, description="Filter to available unassigned trucks"),
    ) -> list[Truck]:
        return db.list_trucks(available_only=available_only)

    @app.post(
        "/orders/route",
        response_model=AssignmentResponse,
        responses={
            409: {"model": RoutingFailureDetail},
            422: {"model": RoutingFailureDetail},
        },
    )
    def route_order(order: OrderRequest, response: Response) -> AssignmentResponse:
        with db.transaction() as conn:
            assignment, failure, is_conflict = _route_single_in_tx(db, order, conn)

        if failure is not None:
            code = status.HTTP_409_CONFLICT if is_conflict else 422
            raise HTTPException(status_code=code, detail=failure.model_dump())

        assert assignment is not None
        response.status_code = (
            status.HTTP_200_OK if assignment.idempotent_replay else status.HTTP_201_CREATED
        )
        return assignment

    @app.post("/orders/route-batch", response_model=BatchRouteResponse)
    def route_batch(payload: BatchOrderRequest) -> BatchRouteResponse:
        ordered = sort_batch_orders(payload.orders)
        results: list[BatchOrderResultItem] = []
        routed_count = 0
        failed_count = 0

        with db.transaction() as conn:
            for order in ordered:
                assignment, failure, _ = _route_single_in_tx(db, order, conn)
                if assignment is not None:
                    routed_count += 1
                    results.append(
                        BatchOrderResultItem(
                            order_id=order.order_id,
                            routed=True,
                            assignment=assignment,
                        )
                    )
                else:
                    failed_count += 1
                    results.append(
                        BatchOrderResultItem(
                            order_id=order.order_id,
                            routed=False,
                            failure=failure,
                        )
                    )

        return BatchRouteResponse(
            total=len(ordered),
            routed_count=routed_count,
            failed_count=failed_count,
            results=results,
        )

    @app.get("/assignments", response_model=list[AssignmentResponse])
    def list_assignments(
        status_filter: Optional[AssignmentStatus] = Query(
            default=None, alias="status", description="Filter by assignment status"
        ),
    ) -> list[AssignmentResponse]:
        rows = db.list_assignment_rows(status=status_filter)
        with db.read_conn() as conn:
            return [_build_assignment_response(db, row, conn) for row in rows]

    @app.get("/assignments/{order_id}", response_model=AssignmentResponse)
    def get_assignment(order_id: str) -> AssignmentResponse:
        with db.read_conn() as conn:
            row = db.get_assignment_row(order_id, conn=conn)
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Assignment for order '{order_id}' not found.",
                )
            return _build_assignment_response(db, row, conn)

    @app.delete("/assignments/{order_id}", response_model=ActionResponse)
    def cancel_assignment(order_id: str) -> ActionResponse:
        with db.transaction() as conn:
            row = db.get_assignment_row(order_id, conn=conn)
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Assignment for order '{order_id}' not found.",
                )
            if row["status"] != "assigned":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Assignment '{order_id}' cannot be cancelled (current status: {row['status']}).",
                )
            conn.execute(
                "UPDATE assignments SET status = 'cancelled' WHERE order_id = ?",
                (order_id,),
            )
        return ActionResponse(
            order_id=order_id,
            status="cancelled",
            message=f"Assignment '{order_id}' cancelled; driver {row['driver_id']} and truck {row['truck_id']} are now free.",
        )

    @app.post("/assignments/{order_id}/complete", response_model=ActionResponse)
    def complete_assignment(order_id: str) -> ActionResponse:
        with db.transaction() as conn:
            row = db.get_assignment_row(order_id, conn=conn)
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Assignment for order '{order_id}' not found.",
                )
            if row["status"] != "assigned":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Assignment '{order_id}' cannot be completed (current status: {row['status']}).",
                )
            conn.execute(
                "UPDATE assignments SET status = 'completed' WHERE order_id = ?",
                (order_id,),
            )
            conn.execute(
                "UPDATE drivers SET hours_driven_today = ROUND(hours_driven_today + ?, 2) WHERE driver_id = ?",
                (row["estimated_hours"], row["driver_id"]),
            )
        return ActionResponse(
            order_id=order_id,
            status="completed",
            message=(
                f"Assignment '{order_id}' completed; truck {row['truck_id']} and driver {row['driver_id']} freed, "
                f"added {row['estimated_hours']}h to driver {row['driver_id']}."
            ),
        )

    return app


app = create_app()
