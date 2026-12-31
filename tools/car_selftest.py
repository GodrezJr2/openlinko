#!/usr/bin/env python3
"""Checks for per-car decoding fixes from car reports. Nothing here touches the network or real data.

    python3 tools/car_selftest.py

#28  tyre scale from a chained formula ("data * 0.01777 * 100"), and old creds that saved 0.01777
#29  a car that reports charging with 0 kW in b62-63 (Chery Q) keeps the SoC-derived rate
AC and DC charging prices, picked by the connector the car reported
"""
import atexit
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)
os.environ["CARLINKO_DATA"] = _TMP.name        # never the real creds.json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import known_cars  # noqa: E402
import server      # noqa: E402
import setup       # noqa: E402

# Chery Q (#29) charging frame, exactly as posted: charge_state 1, b62-63 = 0
CHERY_Q_CHARGING = ("770000010000000000002F7F058B00000000000593000100170000005A016817000000000000000000000000"
                    "B8B5B6B46A65676400000082010100C200000000000000000168000002000000000000")


class TyreScale(unittest.TestCase):
    def test_formulas(self):
        self.assertEqual(setup.formula_scale("data * 1.373"), 1.373)
        self.assertEqual(setup.formula_scale("data * 0.01777 * 100"), 1.777)      # Tiggo 8 CSH (#28)
        self.assertEqual(setup.formula_scale("kPa：data * 1.373"), 1.373)
        self.assertIsNone(setup.formula_scale(""))
        self.assertIsNone(setup.formula_scale("data - 40"))

    def test_old_creds_repaired(self):
        self.assertAlmostEqual(server._tpms_scale(0.01777, None), 1.777)          # saved by old setup.py
        self.assertEqual(server._tpms_scale(1.373, 1.779), 1.373)                 # owner's value wins
        self.assertEqual(server._tpms_scale(None, 1.779), 1.779)
        self.assertEqual(server._tpms_scale(None, None), 1.373)
        self.assertEqual(server._tpms_scale(900, 1.779), 1.779)                   # nonsense -> table

    def test_tiggo8_csh_reads_psi(self):
        # #28 parked frame: FL raw 145 -> ~37 psi, not 0
        self.assertAlmostEqual(145 * server._tpms_scale(0.01777, None) * 0.145038, 37.4, delta=0.2)


class ChargingPower(unittest.TestCase):
    def base(self, rate=None):
        return {"active": rate is not None, "session_kwh": 0.0, "rate_kw": rate, "soc": None}

    def test_chery_q_zero_power_keeps_estimate(self):
        dec = server.decode(CHERY_Q_CHARGING)
        self.assertEqual((dec["charge_state"], dec["charge_power"]), (1, 0.0))
        c = self.base(rate=6.8)
        server.apply_car_charging(c, dec)
        self.assertTrue(c["active"])
        self.assertEqual(c["rate_kw"], 6.8)
        self.assertEqual(c["rate_source"], "soc-estimate")

    def test_chery_q_zero_power_no_estimate_yet(self):
        c = self.base()
        server.apply_car_charging(c, server.decode(CHERY_Q_CHARGING))
        self.assertTrue(c["active"])
        self.assertIsNone(c["rate_kw"])            # shown as "—", not 0 kW
        self.assertIsNone(c["rate_source"])

    def test_car_power_still_preferred(self):
        c = self.base(rate=6.8)
        server.apply_car_charging(c, {"charge_mode": 1, "charge_state": 1, "charge_power": 2.3})
        self.assertEqual((c["rate_kw"], c["rate_source"]), (2.3, "car"))


class ChargingPrices(unittest.TestCase):
    """AC and DC sessions are priced apart, by the connector the car reported."""
    def session(self, mode, kwh=22.0, avg=2.2):
        s = {"start": 100, "end": 200, "soc0": 40, "soc1": 80, "kwh": kwh, "avg": avg}
        data = [(t, "", {"charge_mode": mode}) for t in (100, 150, 200)]
        return server.price_sessions([s], data)[0]

    def test_defaults(self):
        self.assertEqual(server.tariffs({}), {"dc": 2540, "ac": 1444.7})
        self.assertEqual(server.tariffs({"tariff": 1700}), {"dc": 1700, "ac": 1700})   # one price, as before
        self.assertEqual(server.tariffs({"tariff": 2600, "tariff_ac": 0}), {"dc": 2600, "ac": 0})

    def test_connector_sets_the_price(self):
        with patch.dict(server.TARIFF, {"dc": 2540, "ac": 1444.7}):
            ac, dc = self.session(1), self.session(16, avg=50)
            self.assertEqual((ac["mode"], dc["mode"]), ("ac", "dc"))
            self.assertAlmostEqual(ac["cost"], 22 / 0.88 * 1444.7)
            self.assertAlmostEqual(dc["cost"], 22 / 0.91 * 2540)

    def test_no_connector_falls_back_to_speed(self):
        self.assertEqual(self.session(None, avg=2.2)["mode"], "ac")
        self.assertEqual(self.session(0, avg=50)["mode"], "dc")

    def test_cost_per_km_follows_the_mix(self):
        with patch.dict(server.TARIFF, {"dc": 2540, "ac": 1444.7}):
            km = lambda share: server.insights({"energy": {"consumption": 13.0},
                                                "charging": {"ac_share": share}})["rp_per_km"]
            self.assertEqual(km(None), round(13 * 25.40 / 0.89))
            self.assertEqual(km(1.0), round(13 * 14.447 / 0.88))


class KnownCars(unittest.TestCase):
    def test_chery_q(self):
        self.assertEqual(known_cars.match(known_cars.CARS, "Chery Q")["battery_kwh"], 42.7)
        self.assertIsNone(known_cars.match(known_cars.CARS, "Chery QQ"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
