"""Unit tests for the 8 hard routing rules, haversine distance, and scoring."""

import unittest

from app.models import Driver, OrderRequest, Truck
from app.routing import DEPOTS, find_best_route, haversine_km


def make_driver(**overrides) -> Driver:
    data = {
        "driver_id": "D1",
        "name": "Test Driver",
        "licence_class": "LMV",
        "hazmat_certified": False,
        "depot": "BLR",
        "hours_driven_today": 0.0,
        "on_duty": True,
        "rating": 4.2,
        "assigned_order_id": None,
    }
    data.update(overrides)
    return Driver(**data)


def make_truck(**overrides) -> Truck:
    data = {
        "truck_id": "T1",
        "type": "lcv",
        "capacity_kg": 2000.0,
        "capacity_m3": 12.0,
        "gvw_kg": 4500.0,
        "refrigerated": False,
        "hazmat_approved": False,
        "depot": "BLR",
        "status": "available",
        "assigned_order_id": None,
    }
    data.update(overrides)
    return Truck(**data)


def make_order(**overrides) -> OrderRequest:
    blr_lat, blr_lon = DEPOTS["BLR"]
    data = {
        "order_id": "O-TEST-1",
        "customer": "Customer A",
        "pickup_lat": blr_lat + 0.02,
        "pickup_lon": blr_lon + 0.02,
        "drop_lat": blr_lat + 0.05,
        "drop_lon": blr_lon + 0.05,
        "weight_kg": 500.0,
        "volume_m3": 3.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    data.update(overrides)
    return OrderRequest(**data)


class TestRoutingRules(unittest.TestCase):
    def test_haversine_known_distance(self) -> None:
        # DEL to BLR is roughly ~1740 km
        dist = haversine_km(*DEPOTS["DEL"], *DEPOTS["BLR"])
        self.assertGreater(dist, 1700.0)
        self.assertLess(dist, 1780.0)

    def test_rule_1_availability(self) -> None:
        order = make_order()
        # Maintenance truck & off-duty / assigned driver
        res = find_best_route(
            order,
            [make_driver(on_duty=False), make_driver(driver_id="D2", assigned_order_id="O99")],
            [make_truck(status="maintenance"), make_truck(truck_id="T2", assigned_order_id="O99")],
        )
        self.assertIsNone(res.match)
        self.assertTrue(any("Rule 1" in r for r in res.blocking_reasons))

    def test_rule_2_capacity_kg_and_m3(self) -> None:
        order = make_order(weight_kg=2500.0, volume_m3=15.0)
        res = find_best_route(order, [make_driver()], [make_truck(capacity_kg=2000.0, capacity_m3=12.0)])
        self.assertIsNone(res.match)
        self.assertTrue(any("Rule 2" in r for r in res.blocking_reasons))

    def test_rule_3_temp_controlled_requires_refrigerated(self) -> None:
        order = make_order(temp_controlled=True)
        res = find_best_route(order, [make_driver()], [make_truck(refrigerated=False)])
        self.assertIsNone(res.match)
        self.assertTrue(any("Rule 3" in r for r in res.blocking_reasons))

    def test_rule_4_hazmat_requires_both_truck_and_driver(self) -> None:
        order = make_order(hazmat=True)
        # Truck approved, driver not certified -> blocked
        res1 = find_best_route(
            order,
            [make_driver(hazmat_certified=False)],
            [make_truck(hazmat_approved=True)],
        )
        self.assertIsNone(res1.match)
        self.assertTrue(any("Rule 4" in r for r in res1.blocking_reasons))

        # Driver certified, truck not approved -> blocked
        res2 = find_best_route(
            order,
            [make_driver(hazmat_certified=True)],
            [make_truck(hazmat_approved=False)],
        )
        self.assertIsNone(res2.match)
        self.assertTrue(any("Rule 4" in r for r in res2.blocking_reasons))

        # Both approved -> succeeds
        res3 = find_best_route(
            order,
            [make_driver(hazmat_certified=True)],
            [make_truck(hazmat_approved=True)],
        )
        self.assertIsNotNone(res3.match)

    def test_rule_5_heavy_truck_requires_hmv(self) -> None:
        order = make_order()
        heavy_truck = make_truck(gvw_kg=12000.0, capacity_kg=7000.0, capacity_m3=38.0)
        res_lmv = find_best_route(order, [make_driver(licence_class="LMV")], [heavy_truck])
        self.assertIsNone(res_lmv.match)
        self.assertTrue(any("Rule 5" in r for r in res_lmv.blocking_reasons))

        res_hmv = find_best_route(order, [make_driver(licence_class="HMV")], [heavy_truck])
        self.assertIsNotNone(res_hmv.match)

    def test_rule_6_same_depot(self) -> None:
        order = make_order()  # near BLR
        res = find_best_route(
            order,
            [make_driver(depot="DEL")],
            [make_truck(depot="BLR")],
        )
        self.assertIsNone(res.match)
        self.assertTrue(any("Rule 6" in r for r in res.blocking_reasons))

    def test_rule_7_nine_hour_daily_limit(self) -> None:
        order = make_order()
        res = find_best_route(
            order,
            [make_driver(hours_driven_today=8.6)],  # + >0.5h trip > 9.0h
            [make_truck()],
        )
        self.assertIsNone(res.match)
        self.assertTrue(any("Rule 7" in r for r in res.blocking_reasons))

    def test_rule_8_pickup_within_100km(self) -> None:
        # Middle of ocean / far from all 4 depots
        order = make_order(pickup_lat=0.0, pickup_lon=0.0, drop_lat=0.1, drop_lon=0.1)
        res = find_best_route(order, [make_driver()], [make_truck()])
        self.assertIsNone(res.match)
        self.assertTrue(any("Rule 8" in r for r in res.blocking_reasons))

    def test_scoring_prefers_smaller_truck_and_preserves_hazmat_driver(self) -> None:
        order = make_order(weight_kg=300.0, volume_m3=1.5, hazmat=False)
        mini = make_truck(truck_id="T-MINI", type="mini", capacity_kg=750.0, capacity_m3=4.0, gvw_kg=1800.0)
        big = make_truck(truck_id="T-20FT", type="20ft", capacity_kg=7000.0, capacity_m3=38.0, gvw_kg=12000.0, hazmat_approved=True)
        plain_driver = make_driver(driver_id="D-PLAIN", licence_class="LMV", hazmat_certified=False)
        hazmat_driver = make_driver(driver_id="D-HAZ", licence_class="HMV", hazmat_certified=True)

        res = find_best_route(order, [hazmat_driver, plain_driver], [big, mini])
        self.assertIsNotNone(res.match)
        assert res.match is not None
        self.assertEqual(res.match.truck.truck_id, "T-MINI")
        self.assertEqual(res.match.driver.driver_id, "D-PLAIN")

    def test_scoring_express_prefers_higher_rated_driver(self) -> None:
        order = make_order(priority="express")
        low_rated = make_driver(driver_id="D-LOW", rating=3.4)
        high_rated = make_driver(driver_id="D-HIGH", rating=4.9)
        res = find_best_route(order, [low_rated, high_rated], [make_truck()])
        self.assertIsNotNone(res.match)
        assert res.match is not None
        self.assertEqual(res.match.driver.driver_id, "D-HIGH")


if __name__ == "__main__":
    unittest.main()
