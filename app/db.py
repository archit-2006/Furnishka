"""SQLite persistence layer and CSV seeding for the Order Routing API."""

import csv
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from app.models import AssignmentStatus, Driver, OrderRequest, Truck

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "routing.db"

VALID_DEPOTS = {"DEL", "BOM", "BLR", "HYD"}
VALID_LICENCES = {"LMV", "HMV"}
VALID_TRUCK_STATUSES = {"available", "maintenance"}


def _parse_bool(value: str) -> bool:
    norm = value.strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


class Database:
    """Thread-safe SQLite store for fleet state and order assignments."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        data_dir: Path | str = DEFAULT_DATA_DIR,
    ) -> None:
        self.db_path = Path(db_path)
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize write transactions across threads and SQLite connections."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS drivers (
                        driver_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        licence_class TEXT NOT NULL,
                        hazmat_certified INTEGER NOT NULL,
                        depot TEXT NOT NULL,
                        hours_driven_today REAL NOT NULL,
                        on_duty INTEGER NOT NULL,
                        rating REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS trucks (
                        truck_id TEXT PRIMARY KEY,
                        type TEXT NOT NULL,
                        capacity_kg REAL NOT NULL,
                        capacity_m3 REAL NOT NULL,
                        gvw_kg REAL NOT NULL,
                        refrigerated INTEGER NOT NULL,
                        hazmat_approved INTEGER NOT NULL,
                        depot TEXT NOT NULL,
                        status TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS assignments (
                        order_id TEXT PRIMARY KEY,
                        customer TEXT NOT NULL,
                        depot TEXT NOT NULL,
                        driver_id TEXT NOT NULL REFERENCES drivers(driver_id),
                        truck_id TEXT NOT NULL REFERENCES trucks(truck_id),
                        pickup_distance_km REAL NOT NULL,
                        drop_distance_km REAL NOT NULL,
                        total_distance_km REAL NOT NULL,
                        estimated_hours REAL NOT NULL,
                        score REAL NOT NULL,
                        reason TEXT NOT NULL,
                        status TEXT NOT NULL,
                        priority TEXT NOT NULL,
                        order_payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT (datetime('now'))
                    );
                    """
                )
            finally:
                conn.close()

    def seed_if_empty(self) -> dict[str, int]:
        """Seed drivers and trucks from CSVs only if tables are empty."""
        with self.transaction() as conn:
            driver_count = conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
            truck_count = conn.execute("SELECT COUNT(*) FROM trucks").fetchone()[0]
            if driver_count > 0 or truck_count > 0:
                return {"drivers_loaded": 0, "trucks_loaded": 0}

            drivers_loaded = self._load_drivers_csv(conn, self.data_dir / "drivers.csv")
            trucks_loaded = self._load_trucks_csv(conn, self.data_dir / "trucks.csv")
            return {"drivers_loaded": drivers_loaded, "trucks_loaded": trucks_loaded}

    def _load_drivers_csv(self, conn: sqlite3.Connection, path: Path) -> int:
        if not path.exists():
            return 0
        count = 0
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                depot = row["depot"].strip().upper()
                licence = row["licence_class"].strip().upper()
                hours = float(row["hours_driven_today"])
                rating = float(row["rating"])
                if depot not in VALID_DEPOTS or licence not in VALID_LICENCES:
                    continue
                if hours < 0 or not (1.0 <= rating <= 5.0):
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO drivers (
                        driver_id, name, licence_class, hazmat_certified,
                        depot, hours_driven_today, on_duty, rating
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["driver_id"].strip(),
                        row["name"].strip(),
                        licence,
                        int(_parse_bool(row["hazmat_certified"])),
                        depot,
                        hours,
                        int(_parse_bool(row["on_duty"])),
                        rating,
                    ),
                )
                count += 1
        return count

    def _load_trucks_csv(self, conn: sqlite3.Connection, path: Path) -> int:
        if not path.exists():
            return 0
        count = 0
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                depot = row["depot"].strip().upper()
                status = row["status"].strip().lower()
                cap_kg = float(row["capacity_kg"])
                cap_m3 = float(row["capacity_m3"])
                gvw_kg = float(row["gvw_kg"])
                if depot not in VALID_DEPOTS or status not in VALID_TRUCK_STATUSES:
                    continue
                if cap_kg <= 0 or cap_m3 <= 0 or gvw_kg <= 0:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO trucks (
                        truck_id, type, capacity_kg, capacity_m3, gvw_kg,
                        refrigerated, hazmat_approved, depot, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["truck_id"].strip(),
                        row["type"].strip(),
                        cap_kg,
                        cap_m3,
                        gvw_kg,
                        int(_parse_bool(row["refrigerated"])),
                        int(_parse_bool(row["hazmat_approved"])),
                        depot,
                        status,
                    ),
                )
                count += 1
        return count

    @staticmethod
    def _row_to_driver(row: sqlite3.Row) -> Driver:
        return Driver(
            driver_id=row["driver_id"],
            name=row["name"],
            licence_class=row["licence_class"],
            hazmat_certified=bool(row["hazmat_certified"]),
            depot=row["depot"],
            hours_driven_today=row["hours_driven_today"],
            on_duty=bool(row["on_duty"]),
            rating=row["rating"],
            assigned_order_id=row["assigned_order_id"],
        )

    @staticmethod
    def _row_to_truck(row: sqlite3.Row) -> Truck:
        return Truck(
            truck_id=row["truck_id"],
            type=row["type"],
            capacity_kg=row["capacity_kg"],
            capacity_m3=row["capacity_m3"],
            gvw_kg=row["gvw_kg"],
            refrigerated=bool(row["refrigerated"]),
            hazmat_approved=bool(row["hazmat_approved"]),
            depot=row["depot"],
            status=row["status"],
            assigned_order_id=row["assigned_order_id"],
        )

    def list_drivers(
        self, available_only: bool = False, conn: Optional[sqlite3.Connection] = None
    ) -> list[Driver]:
        query = """
            SELECT d.*, a.order_id AS assigned_order_id
            FROM drivers d
            LEFT JOIN assignments a
                ON a.driver_id = d.driver_id AND a.status = 'assigned'
        """
        if available_only:
            query += " WHERE d.on_duty = 1 AND a.order_id IS NULL"
        query += " ORDER BY d.driver_id"

        if conn is not None:
            rows = conn.execute(query).fetchall()
            return [self._row_to_driver(r) for r in rows]

        with self.read_conn() as c:
            rows = c.execute(query).fetchall()
            return [self._row_to_driver(r) for r in rows]

    def list_trucks(
        self, available_only: bool = False, conn: Optional[sqlite3.Connection] = None
    ) -> list[Truck]:
        query = """
            SELECT t.*, a.order_id AS assigned_order_id
            FROM trucks t
            LEFT JOIN assignments a
                ON a.truck_id = t.truck_id AND a.status = 'assigned'
        """
        if available_only:
            query += " WHERE t.status = 'available' AND a.order_id IS NULL"
        query += " ORDER BY t.truck_id"

        if conn is not None:
            rows = conn.execute(query).fetchall()
            return [self._row_to_truck(r) for r in rows]

        with self.read_conn() as c:
            rows = c.execute(query).fetchall()
            return [self._row_to_truck(r) for r in rows]

    def get_assignment_row(
        self, order_id: str, conn: Optional[sqlite3.Connection] = None
    ) -> Optional[sqlite3.Row]:
        query = "SELECT * FROM assignments WHERE order_id = ?"
        if conn is not None:
            return conn.execute(query, (order_id,)).fetchone()
        with self.read_conn() as c:
            return c.execute(query, (order_id,)).fetchone()

    def list_assignment_rows(
        self, status: Optional[AssignmentStatus] = None
    ) -> list[sqlite3.Row]:
        query = "SELECT * FROM assignments"
        params: tuple = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY created_at, order_id"
        with self.read_conn() as c:
            return c.execute(query, params).fetchall()

    def get_driver_and_truck(
        self, driver_id: str, truck_id: str, conn: Optional[sqlite3.Connection] = None
    ) -> tuple[Driver, Truck]:
        d_query = """
            SELECT d.*, a.order_id AS assigned_order_id
            FROM drivers d
            LEFT JOIN assignments a
                ON a.driver_id = d.driver_id AND a.status = 'assigned'
            WHERE d.driver_id = ?
        """
        t_query = """
            SELECT t.*, a.order_id AS assigned_order_id
            FROM trucks t
            LEFT JOIN assignments a
                ON a.truck_id = t.truck_id AND a.status = 'assigned'
            WHERE t.truck_id = ?
        """
        if conn is not None:
            d_row = conn.execute(d_query, (driver_id,)).fetchone()
            t_row = conn.execute(t_query, (truck_id,)).fetchone()
        else:
            with self.read_conn() as c:
                d_row = c.execute(d_query, (driver_id,)).fetchone()
                t_row = c.execute(t_query, (truck_id,)).fetchone()
        return self._row_to_driver(d_row), self._row_to_truck(t_row)

    @staticmethod
    def canonical_order_json(order: OrderRequest) -> str:
        return json.dumps(order.model_dump(), sort_keys=True)
