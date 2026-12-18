"""Integration tests for the FastAPI endpoints, concurrency, retries, and lifecycle."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


class TestOrderRoutingAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_routing.db"
        self.app = create_app(db_path=self.db_path)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()
        self.tmpdir.cleanup()

    def _sample_order(self, order_id: str = "ORD-100", **overrides) -> dict:
        payload = {
            "order_id": order_id,
            "customer": "Customer Test",
            "pickup_lat": 12.98,
            "pickup_lon": 77.60,
            "drop_lat": 13.05,
            "drop_lon": 77.65,
            "weight_kg": 400.0,
            "volume_m3": 2.0,
            "temp_controlled": False,
            "hazmat": False,
            "priority": "standard",
        }
        payload.update(overrides)
        return payload

    def test_health_and_fleet_listing(self) -> None:
        root = self.client.get("/")
        self.assertEqual(root.status_code, 200)
        self.assertEqual(root.json()["docs"], "/docs")
        self.assertEqual(root.json()["ui"], "/ui")

        ui_page = self.client.get("/ui")
        self.assertEqual(ui_page.status_code, 200)
        self.assertIn("Order Routing API", ui_page.text)

        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        body = health.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["drivers_total"], 30)
        self.assertEqual(body["trucks_total"], 32)

        avail_trucks = self.client.get("/trucks?available_only=true").json()
        all_trucks = self.client.get("/trucks").json()
        self.assertLess(len(avail_trucks), len(all_trucks))
        self.assertTrue(all(t["status"] == "available" for t in avail_trucks))

    def test_route_retry_idempotency_and_conflict(self) -> None:
        payload = self._sample_order("ORD-RETRY")
        r1 = self.client.post("/orders/route", json=payload)
        self.assertEqual(r1.status_code, 201)
        a1 = r1.json()
        self.assertFalse(a1["idempotent_replay"])

        # Same order_id + same payload -> idempotent replay (200), same driver & truck
        r2 = self.client.post("/orders/route", json=payload)
        self.assertEqual(r2.status_code, 200)
        a2 = r2.json()
        self.assertTrue(a2["idempotent_replay"])
        self.assertEqual(a1["driver"]["driver_id"], a2["driver"]["driver_id"])
        self.assertEqual(a1["truck"]["truck_id"], a2["truck"]["truck_id"])

        # Same order_id + different weight -> 409 Conflict
        modified = self._sample_order("ORD-RETRY", weight_kg=650.0)
        r3 = self.client.post("/orders/route", json=modified)
        self.assertEqual(r3.status_code, 409)

    def test_unroutable_order_returns_422_with_reasons(self) -> None:
        too_heavy = self._sample_order("ORD-HEAVY", weight_kg=9000.0, volume_m3=30.0)
        r = self.client.post("/orders/route", json=too_heavy)
        self.assertEqual(r.status_code, 422)
        detail = r.json()["detail"]
        self.assertFalse(detail["routed"])
        self.assertTrue(len(detail["blocking_reasons"]) > 0)

    def test_bad_input_validation(self) -> None:
        bad = self._sample_order("ORD-BAD", weight_kg=0.0, priority="urgent")
        r = self.client.post("/orders/route", json=bad)
        self.assertEqual(r.status_code, 422)

    def test_cancel_and_complete_flows_and_restart_persistence(self) -> None:
        payload = self._sample_order("ORD-LIFE")
        r = self.client.post("/orders/route", json=payload)
        self.assertEqual(r.status_code, 201)
        assigned = r.json()
        driver_id = assigned["driver"]["driver_id"]
        truck_id = assigned["truck"]["truck_id"]
        initial_hours = assigned["driver"]["hours_driven_today"]
        est_hours = assigned["estimated_hours"]

        # Cancel frees driver and truck
        cancel_res = self.client.delete("/assignments/ORD-LIFE")
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(cancel_res.json()["status"], "cancelled")

        # Driver and truck appear available again
        avail_drivers = {d["driver_id"] for d in self.client.get("/drivers?available_only=true").json()}
        avail_trucks = {t["truck_id"] for t in self.client.get("/trucks?available_only=true").json()}
        self.assertIn(driver_id, avail_drivers)
        self.assertIn(truck_id, avail_trucks)

        # Route another order and complete it
        r2 = self.client.post("/orders/route", json=self._sample_order("ORD-DONE"))
        self.assertEqual(r2.status_code, 201)
        a2 = r2.json()
        d2_id = a2["driver"]["driver_id"]
        d2_hours_before = a2["driver"]["hours_driven_today"]
        est2 = a2["estimated_hours"]

        comp = self.client.post("/assignments/ORD-DONE/complete")
        self.assertEqual(comp.status_code, 200)
        self.assertEqual(comp.json()["status"], "completed")

        # Verify persistence across simulated service restart
        restarted_app = create_app(db_path=self.db_path)
        restarted_client = TestClient(restarted_app)
        try:
            drivers = {d["driver_id"]: d for d in restarted_client.get("/drivers").json()}
            self.assertAlmostEqual(
                drivers[d2_id]["hours_driven_today"],
                round(d2_hours_before + est2, 2),
                places=2,
            )
            fetched = restarted_client.get("/assignments/ORD-DONE")
            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.json()["status"], "completed")
        finally:
            restarted_client.close()

        # Silence unused variable warning if any
        self.assertGreaterEqual(initial_hours + est_hours, 0.0)

    def test_batch_routing_prioritizes_express_over_standard(self) -> None:
        # Put standard first in payload, express second; express should be routed first
        batch = {
            "orders": [
                self._sample_order("ORD-STD", priority="standard"),
                self._sample_order("ORD-EXP", priority="express"),
                self._sample_order("ORD-BAD-HEAVY", weight_kg=9500.0),
            ]
        }
        r = self.client.post("/orders/route-batch", json=batch)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["routed_count"], 2)
        self.assertEqual(data["failed_count"], 1)
        self.assertEqual(data["results"][0]["order_id"], "ORD-EXP")
        self.assertEqual(data["results"][1]["order_id"], "ORD-BAD-HEAVY")
        self.assertFalse(data["results"][1]["routed"])
        self.assertEqual(data["results"][2]["order_id"], "ORD-STD")
        self.assertTrue(data["results"][2]["routed"])

    def test_concurrent_routing_never_double_books(self) -> None:
        orders = [self._sample_order(f"ORD-CONC-{i}") for i in range(6)]

        def send(order: dict):
            return self.client.post("/orders/route", json=order)

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(send, orders))

        succeeded = [r.json() for r in responses if r.status_code == 201]
        self.assertGreater(len(succeeded), 0)
        driver_ids = [a["driver"]["driver_id"] for a in succeeded]
        truck_ids = [a["truck"]["truck_id"] for a in succeeded]
        self.assertEqual(len(driver_ids), len(set(driver_ids)))
        self.assertEqual(len(truck_ids), len(set(truck_ids)))


if __name__ == "__main__":
    unittest.main()
