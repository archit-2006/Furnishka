# Order Routing API

A FastAPI + SQLite service that assigns delivery orders to the optimal available `(driver, truck)` pair across four depots (`DEL`, `BOM`, `BLR`, `HYD`), or explains clearly which routing rules prevented assignment.

---

## Setup & Running

### 1. Install dependencies
```bash
cd order_routing_api
pip install -r requirements.txt
```

### 2. Start the API server
```bash
uvicorn app.main:app --reload --port 8000
```
On first startup, the service creates `routing.db` and seeds `drivers` and `trucks` from `data/drivers.csv` and `data/trucks.csv`. Interactive OpenAPI docs are available at `http://localhost:8000/docs`.

### 3. Run the test suite
```bash
python -m unittest discover -s tests -v
```

---

## API Endpoints & Example Calls

### `GET /health`
```bash
curl http://localhost:8000/health
```

### `GET /drivers` and `GET /trucks`
List all drivers or trucks, or filter to currently available (unassigned, on-duty / status `available`):
```bash
curl "http://localhost:8000/drivers?available_only=true"
curl "http://localhost:8000/trucks?available_only=true"
```

### `POST /orders/route`
Route a single order:
```bash
curl -X POST http://localhost:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "O0007",
    "customer": "Customer 15",
    "pickup_lat": 28.5355,
    "pickup_lon": 77.2173,
    "drop_lat": 29.0749,
    "drop_lon": 76.5703,
    "weight_kg": 772,
    "volume_m3": 5.0,
    "temp_controlled": false,
    "hazmat": false,
    "priority": "express"
  }'
```
- **201 Created**: Order routed with `driver`, `truck`, `estimated_hours`, `total_distance_km`, `score`, and `reason`.
- **200 OK**: Idempotent retry of the same `order_id` with identical payload (`idempotent_replay: true`).
- **409 Conflict**: Same `order_id` submitted with different order details.
- **422 Unprocessable Entity**: Invalid input or no valid `(driver, truck)` pair (returns `blocking_reasons` explaining which hard rules failed).

### `POST /orders/route-batch`
Route multiple orders in one request:
```bash
curl -X POST http://localhost:8000/orders/route-batch \
  -H "Content-Type: application/json" \
  -d '{
    "orders": [
      {
        "order_id": "O0004",
        "customer": "Customer 10",
        "pickup_lat": 28.3951,
        "pickup_lon": 77.4211,
        "drop_lat": 28.657,
        "drop_lon": 77.9122,
        "weight_kg": 943,
        "volume_m3": 5.4,
        "temp_controlled": false,
        "hazmat": false,
        "priority": "standard"
      },
      {
        "order_id": "O0002",
        "customer": "Customer 06",
        "pickup_lat": 19.0661,
        "pickup_lon": 72.7329,
        "drop_lat": 18.8044,
        "drop_lon": 73.3655,
        "weight_kg": 3568,
        "volume_m3": 15.4,
        "temp_controlled": false,
        "hazmat": false,
        "priority": "express"
      }
    ]
  }'
```

### `GET /assignments` and `GET /assignments/{order_id}`
```bash
curl http://localhost:8000/assignments
curl "http://localhost:8000/assignments?status=assigned"
curl http://localhost:8000/assignments/O0007
```

### `DELETE /assignments/{order_id}`
Cancel an open assignment and free the driver and truck:
```bash
curl -X DELETE http://localhost:8000/assignments/O0007
```

### `POST /assignments/{order_id}/complete`
Mark an open assignment delivered, free the truck and driver, and add `estimated_hours` to the driver's `hours_driven_today`:
```bash
curl -X POST http://localhost:8000/assignments/O0007/complete
```

---

## Scoring Rule (Choosing Among Valid Pairs)

Every `(driver, truck)` pair must first pass all 8 hard rules from `ASSIGNMENT.md`. Among valid pairs, the service minimizes a deterministic penalty score:

$$\text{score} = \text{capacity\_penalty} + \text{preservation\_penalty} + \text{deadhead\_penalty} + \text{hours\_penalty} + \text{rating\_adjustment}$$

1. **Capacity fit (`30.0 * avg(kg_waste, m3_waste)`):** Penalizes unused truck weight/volume so small parcels do not consume `20ft` or `reefer_hv` trucks.
2. **Resource preservation:** Adds penalties when specialized capabilities are used unnecessarily:
   - `+15.0` for a `refrigerated` truck on a non-temp-controlled order
   - `+12.0` for a `hazmat_approved` truck on a non-hazmat order
   - `+15.0` for a `hazmat_certified` driver on a non-hazmat order
   - `+8.0` for an `HMV` driver on a light truck (`gvw_kg <= 7500`)
3. **Distance & fatigue:** `+0.2` per km from depot to pickup (`deadhead_penalty`) and `+1.5` per hour already driven today (`hours_penalty`).
4. **Priority-aware rating:** `-10.0 * (rating - 3.0)` for `express` orders (strongly favors top-rated drivers) vs. `-2.0 * (rating - 3.0)` for `standard` orders.

---

## Design Decisions & Assumptions (Part C)

- **Repeated calls (Idempotency):** `POST /orders/route` stores a canonical JSON snapshot of each routed order. Retrying the same `order_id` with identical parameters returns `200 OK` with the existing assignment (`idempotent_replay: true`) without double-booking. Resubmitting the same `order_id` with different parameters returns `409 Conflict`.
- **Concurrent requests:** Candidate evaluation and reservation run inside a thread lock paired with a SQLite `BEGIN IMMEDIATE` transaction so two simultaneous requests can never claim the same driver or truck.
- **Batch ordering:** `POST /orders/route-batch` sorts orders before routing: `express` before `standard`, then specialized (`temp_controlled` / `hazmat`) orders, then heaviest `weight_kg` first. This prevents unconstrained standard parcels from consuming scarce heavy, refrigerated, or hazmat capacity.
- **Bad input:** Pydantic validates `weight_kg > 0`, `volume_m3 > 0`, coordinate bounds (`[-90, 90]`, `[-180, 180]`), non-blank strings, and `priority in {"express", "standard"}`, returning `422` with field-level details.
- **Untrusted CSV data:** `data/drivers.csv` and `data/trucks.csv` are validated on load (depot codes, licence classes, positive capacities, valid rating bounds). Trucks in `maintenance` and off-duty drivers are stored but excluded from routing. Sample `data/orders.csv` contains intentional edge cases (`O0026` 9,000 kg > max truck, `O0028` 0 kg, `O0029` ~1,250 km trip, duplicate `O0001`), which are rejected or flagged cleanly when submitted to the API.
- **Restart behaviour:** State is persisted in SQLite (`routing.db`), so open/completed/cancelled assignments and updated `hours_driven_today` survive service restarts.

---

## What I Would Do Next With More Time

- **Multi-stop / route chaining:** Allow a truck/driver to serve multiple small nearby orders on a single trip when capacity and the 9-hour limit permit.
- **Driver shift resets & time windows:** Add scheduled daily reset of `hours_driven_today` and explicit pickup/drop delivery time windows.
- **Road-network routing:** Replace straight-line haversine distance with road distance/ETA from an OSRM or Google Maps Distance Matrix integration.
- **PostgreSQL + Alembic migrations:** Move from SQLite to PostgreSQL for multi-worker horizontal scaling with `SELECT ... FOR UPDATE SKIP LOCKED`.
