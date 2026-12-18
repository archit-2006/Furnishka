"""Core routing rules, haversine distance, scoring, and failure diagnostics."""

import math
from dataclasses import dataclass

from app.models import DepotCode, Driver, OrderRequest, Truck

EARTH_RADIUS_KM = 6371.0
MAX_PICKUP_DISTANCE_KM = 100.0
MAX_DAILY_HOURS = 9.0
AVG_SPEED_KMH = 40.0
HANDLING_HOURS = 0.5
HMV_GVW_THRESHOLD_KG = 7500.0

DEPOTS: dict[DepotCode, tuple[float, float]] = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two decimal-degree points."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


@dataclass(frozen=True)
class CandidateMatch:
    depot: DepotCode
    driver: Driver
    truck: Truck
    pickup_distance_km: float
    drop_distance_km: float
    total_distance_km: float
    estimated_hours: float
    score: float
    reason: str


@dataclass(frozen=True)
class RoutingOutcome:
    match: CandidateMatch | None
    blocking_reasons: list[str]


def score_candidate(
    order: OrderRequest,
    driver: Driver,
    truck: Truck,
    pickup_dist_km: float,
    estimated_hours: float,
) -> tuple[float, str]:
    """Score a valid (driver, truck) pair. Lower score is better.

    Components:
    1. Capacity waste penalty: avoid using oversized trucks for small loads.
    2. Capability preservation penalty: save reefer, hazmat, and HMV resources
       for orders that actually need them.
    3. Deadhead distance & driver hours penalty: prefer closer depots and
       drivers with lower accumulated driving hours today.
    4. Priority-aware driver rating bonus: express orders strongly favour
       higher-rated drivers.
    """
    kg_waste = (truck.capacity_kg - order.weight_kg) / truck.capacity_kg
    m3_waste = (truck.capacity_m3 - order.volume_m3) / truck.capacity_m3
    capacity_penalty = 30.0 * (0.5 * kg_waste + 0.5 * m3_waste)

    preservation_penalty = 0.0
    preserved_notes: list[str] = []
    if truck.refrigerated and not order.temp_controlled:
        preservation_penalty += 15.0
    if truck.hazmat_approved and not order.hazmat:
        preservation_penalty += 12.0
    if driver.hazmat_certified and not order.hazmat:
        preservation_penalty += 15.0
    if driver.licence_class == "HMV" and truck.gvw_kg <= HMV_GVW_THRESHOLD_KG:
        preservation_penalty += 8.0

    if preservation_penalty == 0.0:
        preserved_notes.append("no specialized capabilities wasted")

    deadhead_penalty = 0.2 * pickup_dist_km
    hours_penalty = 1.5 * driver.hours_driven_today

    rating_weight = 10.0 if order.priority == "express" else 2.0
    rating_bonus = -rating_weight * (driver.rating - 3.0)

    total_score = round(
        capacity_penalty
        + preservation_penalty
        + deadhead_penalty
        + hours_penalty
        + rating_bonus,
        4,
    )

    kg_util = round(100.0 * order.weight_kg / truck.capacity_kg)
    m3_util = round(100.0 * order.volume_m3 / truck.capacity_m3)
    notes = [
        f"nearest viable depot {driver.depot} ({pickup_dist_km:.1f} km to pickup)",
        f"truck {truck.truck_id} ({truck.type}) fits load at {kg_util}% weight / {m3_util}% volume",
        f"driver {driver.driver_id} (rating {driver.rating:.1f}, {driver.hours_driven_today:.1f}h driven, {estimated_hours:.2f}h trip)",
    ]
    if order.priority == "express":
        notes.append("express priority weighted toward higher-rated driver")
    if preserved_notes:
        notes.append(preserved_notes[0])

    return total_score, "; ".join(notes)


def find_best_route(
    order: OrderRequest,
    drivers: list[Driver],
    trucks: list[Truck],
) -> RoutingOutcome:
    """Evaluate all 8 hard rules and return the best valid pair or blocking reasons."""
    drop_dist_km = haversine_km(
        order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon
    )

    depot_distances: dict[DepotCode, float] = {
        code: haversine_km(lat, lon, order.pickup_lat, order.pickup_lon)
        for code, (lat, lon) in DEPOTS.items()
    }
    reachable_depots = {
        code: dist
        for code, dist in depot_distances.items()
        if dist <= MAX_PICKUP_DISTANCE_KM
    }

    if not reachable_depots:
        closest_depot, closest_dist = min(depot_distances.items(), key=lambda item: item[1])
        return RoutingOutcome(
            match=None,
            blocking_reasons=[
                f"Rule 8 (Pickup range <= 100 km): pickup is {closest_dist:.1f} km from nearest depot ({closest_depot})."
            ],
        )

    candidates: list[CandidateMatch] = []
    failure_reasons: dict[str, int] = {}

    def record_failure(reason: str) -> None:
        failure_reasons[reason] = failure_reasons.get(reason, 0) + 1

    for depot, pickup_dist_km in sorted(reachable_depots.items()):
        total_dist_km = pickup_dist_km + drop_dist_km
        trip_hours = total_dist_km / AVG_SPEED_KMH + HANDLING_HOURS

        depot_trucks = [t for t in trucks if t.depot == depot]
        depot_drivers = [d for d in drivers if d.depot == depot]

        if not depot_trucks:
            record_failure(f"Rule 6 (Same depot): no trucks stationed at {depot}.")
            continue
        if not depot_drivers:
            record_failure(f"Rule 6 (Same depot): no drivers stationed at {depot}.")
            continue

        # Filter trucks at this depot first to produce clear, non-redundant diagnostics.
        viable_trucks: list[Truck] = []
        for truck in depot_trucks:
            if truck.status != "available" or truck.assigned_order_id is not None:
                record_failure(
                    f"Rule 1 (Availability): truck {truck.truck_id} at {depot} is {truck.status}"
                    + (f" / assigned to {truck.assigned_order_id}" if truck.assigned_order_id else "")
                    + "."
                )
                continue
            if truck.capacity_kg < order.weight_kg or truck.capacity_m3 < order.volume_m3:
                record_failure(
                    f"Rule 2 (Capacity): truck {truck.truck_id} ({truck.capacity_kg} kg, {truck.capacity_m3} m3) "
                    f"cannot carry order ({order.weight_kg} kg, {order.volume_m3} m3)."
                )
                continue
            if order.temp_controlled and not truck.refrigerated:
                record_failure(
                    f"Rule 3 (Refrigeration): truck {truck.truck_id} at {depot} is not refrigerated."
                )
                continue
            if order.hazmat and not truck.hazmat_approved:
                record_failure(
                    f"Rule 4 (Hazmat truck): truck {truck.truck_id} at {depot} is not hazmat-approved."
                )
                continue
            viable_trucks.append(truck)

        if not viable_trucks:
            continue

        for truck in viable_trucks:
            for driver in depot_drivers:
                if not driver.on_duty or driver.assigned_order_id is not None:
                    record_failure(
                        f"Rule 1 (Availability): driver {driver.driver_id} at {depot} is "
                        + ("off duty" if not driver.on_duty else f"assigned to {driver.assigned_order_id}")
                        + "."
                    )
                    continue
                if order.hazmat and not driver.hazmat_certified:
                    record_failure(
                        f"Rule 4 (Hazmat driver): driver {driver.driver_id} at {depot} is not hazmat-certified."
                    )
                    continue
                if truck.gvw_kg > HMV_GVW_THRESHOLD_KG and driver.licence_class != "HMV":
                    record_failure(
                        f"Rule 5 (HMV licence): truck {truck.truck_id} (GVW {truck.gvw_kg} kg > 7500 kg) "
                        f"requires HMV licence, but driver {driver.driver_id} holds {driver.licence_class}."
                    )
                    continue
                if driver.hours_driven_today + trip_hours > MAX_DAILY_HOURS:
                    record_failure(
                        f"Rule 7 (9h driving limit): driver {driver.driver_id} ({driver.hours_driven_today:.1f}h driven + "
                        f"{trip_hours:.2f}h trip = {driver.hours_driven_today + trip_hours:.2f}h > 9.0h)."
                    )
                    continue

                score, reason = score_candidate(
                    order=order,
                    driver=driver,
                    truck=truck,
                    pickup_dist_km=pickup_dist_km,
                    estimated_hours=trip_hours,
                )
                candidates.append(
                    CandidateMatch(
                        depot=depot,
                        driver=driver,
                        truck=truck,
                        pickup_distance_km=round(pickup_dist_km, 2),
                        drop_distance_km=round(drop_dist_km, 2),
                        total_distance_km=round(total_dist_km, 2),
                        estimated_hours=round(trip_hours, 2),
                        score=score,
                        reason=reason,
                    )
                )

    if candidates:
        candidates.sort(key=lambda c: (c.score, c.truck.truck_id, c.driver.driver_id))
        return RoutingOutcome(match=candidates[0], blocking_reasons=[])

    # Deduplicate and return the most informative blocking reasons (sorted by frequency).
    ordered_reasons = [
        reason
        for reason, _ in sorted(failure_reasons.items(), key=lambda item: (-item[1], item[0]))
    ]
    return RoutingOutcome(match=None, blocking_reasons=ordered_reasons[:10])


def sort_batch_orders(orders: list[OrderRequest]) -> list[OrderRequest]:
    """Order batch items so scarce resources go to urgent and constrained orders first."""
    return sorted(
        orders,
        key=lambda o: (
            0 if o.priority == "express" else 1,
            0 if (o.temp_controlled and o.hazmat) else (1 if (o.temp_controlled or o.hazmat) else 2),
            -o.weight_kg,
            -o.volume_m3,
            o.order_id,
        ),
    )
