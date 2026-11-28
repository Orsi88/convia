import unittest

from convia.ipf import WEIGHTS, freight, near_route, percentile, score

CANDIDATES = {
    "a": {"carga": 300, "frete": 10, "seguranca": 5, "trafego": 100, "economia": 1},
    "b": {"carga": 200, "frete": 30, "seguranca": 5, "trafego": None, "economia": 3},
    "c": {"carga": 100, "frete": 20, "seguranca": 9, "trafego": 300, "economia": 2},
    "d": {"carga": 900, "frete": None, "seguranca": 1, "trafego": 50, "economia": 9},
}


class IpfTest(unittest.TestCase):
    def test_weights_sum_100(self):
        self.assertEqual(sum(WEIGHTS.values()), 100)

    def test_percentile_with_ties(self):
        self.assertEqual(percentile({"x": 1, "y": 5, "z": 5}), {"x": 0.0, "y": 75.0, "z": 75.0})

    def test_hand_calculation(self):
        rows = {row["id"]: row for row in score(CANDIDATES)}
        # c: carga 0, frete 50, segurança 100, tráfego 100 (entre a e c), economia 50 → 0·30 + 50·25 + 100·25 + 100·10 + 50·10
        self.assertAlmostEqual(rows["c"]["ipf"], (0 * 30 + 50 * 25 + 100 * 25 + 100 * 10 + 50 * 10) / 100)
        # b sem tráfego (opcional): o peso é redistribuído entre os outros 90%
        expected_b = (50 * 30 + 100 * 25 + 25 * 25 + 100 * 10) / 90
        self.assertAlmostEqual(rows["b"]["ipf"], round(expected_b, 1))
        self.assertEqual(rows["b"]["missing"], ["trafego"])
        self.assertAlmostEqual(sum(rows["c"]["contributions"].values()), rows["c"]["ipf"], places=1)

    def test_missing_required_is_insufficient(self):
        rows = {row["id"]: row for row in score(CANDIDATES)}
        self.assertIsNone(rows["d"]["ipf"])
        self.assertEqual(rows["d"]["status"], "dados insuficientes")
        self.assertEqual(rows["d"]["missing"], ["frete"])
        self.assertIsNone(rows["d"]["rank"])

    def test_alternative_weights_change_the_ranking(self):
        main = [row["id"] for row in score(CANDIDATES)][:3]
        equal = [row["id"] for row in score(CANDIDATES, dict.fromkeys(WEIGHTS, 20))][:3]
        cargo = [row["id"] for row in score(CANDIDATES, {"carga": 60, "frete": 10, "seguranca": 10, "trafego": 10, "economia": 10})][:3]
        self.assertEqual(sorted(main), sorted(equal))
        self.assertEqual(cargo[0], "a")
        self.assertNotEqual(main, cargo)

    def test_freight_uses_panel_formula(self):
        (b, origin), cost = freight([{"km": 737.25, "terminais": "B"}, {"km": 737.25, "terminais": "origem"}])
        self.assertAlmostEqual(origin - b, 39.0, places=6)  # uma ponta de caminhão a menos (pontaRodoviaria)
        self.assertGreater(cost["fatal"], cost["feridos"])

    def test_near_route_buffer(self):
        line = [[-50.0, -17.0], [-49.0, -17.0]]
        near, far = (-49.5, -17.003, "x"), (-49.5, -17.01, "y")  # ~330 m e ~1,1 km da linha
        self.assertEqual(near_route(line, [near, far]), [near])


if __name__ == "__main__":
    unittest.main()
