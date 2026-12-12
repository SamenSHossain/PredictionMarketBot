import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

import complement_quotes as cq  # noqa: E402


def average(results, field):
    return sum(getattr(result, field) for result in results) / len(results)


def run(seeds=range(12), arrivals=3000, **kwargs):
    return [cq.simulate(arrivals=arrivals, seed=seed, **kwargs) for seed in seeds]


class EventOfferTests(unittest.TestCase):
    def test_devig_removes_the_common_overround(self):
        fair = cq.devig([0.63, 0.42])
        self.assertAlmostEqual(sum(fair), 1.0)
        self.assertAlmostEqual(fair[0] / fair[1], 0.63 / 0.42)
        three = cq.devig([0.50, 0.30, 0.26])
        self.assertAlmostEqual(sum(three), 1.0)
        self.assertLess(three[0], 0.50)

    def test_balanced_book_offers_fair_plus_spread(self):
        offers = cq.event_offers([0.6, 0.4], 0.01, [25, 25], shade=0.001)
        self.assertAlmostEqual(offers[0], 0.61)
        self.assertAlmostEqual(offers[1], 0.41)

    def test_shading_moves_offers_without_changing_their_sum(self):
        fair = [0.5, 0.3, 0.2]
        flat = cq.event_offers(fair, 0.02, [0, 0, 0], shade=0.001)
        shaded = cq.event_offers(fair, 0.02, [12, 3, 0], shade=0.001)
        self.assertAlmostEqual(sum(shaded), sum(flat))
        self.assertAlmostEqual(sum(shaded) - sum(fair), 3 * 0.02)
        self.assertGreater(shaded[0], flat[0])   # over-sold outcome gets dearer
        self.assertLess(shaded[2], flat[2])      # under-sold outcome gets cheaper

    def test_only_the_imbalance_matters_not_the_level(self):
        fair = [0.55, 0.45]
        small = cq.event_offers(fair, 0.01, [4, 0], shade=0.001)
        large = cq.event_offers(fair, 0.01, [1004, 1000], shade=0.001)
        for a, b in zip(small, large):
            self.assertAlmostEqual(a, b)

    def test_floor_keeps_a_minimum_edge_and_only_widens_the_margin(self):
        fair = [0.5, 0.5]
        offers = cq.event_offers(fair, 0.01, [400, 0], shade=0.001, min_edge=0.004)
        self.assertAlmostEqual(offers[1], 0.504)
        self.assertGreater(sum(offers) - 1.0, 2 * 0.01)
        self.assertTrue(all(offer >= value + 0.004 - 1e-12 for offer, value in zip(offers, fair)))

    def test_bid_in_one_market_is_the_offer_in_the_complement(self):
        bid_a, ask_a = cq.per_market_quotes(0.6, 0.01, sold=0)
        offer_a, offer_b = cq.event_offers([0.6, 0.4], 0.01, [0, 0])
        self.assertAlmostEqual(1.0 - bid_a, offer_b)   # selling YES A at the bid costs the taker 1 - bid for B
        self.assertAlmostEqual(ask_a, offer_a)

    def test_per_market_skew_is_event_shading_plus_a_common_term(self):
        fair, sold, half, k = [0.6, 0.4], [70, 50], 0.01, 0.0005
        asks = [cq.per_market_quotes(f, half, q, k)[1] for f, q in zip(fair, sold)]
        offers = cq.event_offers(fair, half, sold, shade=k)
        common = k * sum(sold) / len(sold)
        for ask, offer in zip(asks, offers):
            self.assertAlmostEqual(ask, offer + common)

    def test_selling_every_outcome_locks_the_margin(self):
        offers = cq.event_offers([0.6, 0.4], 0.01, [0, 0])
        self.assertAlmostEqual(cq.locked_profit(sum(offers), [1, 1]), 0.02)
        self.assertEqual(cq.outcome_pnl(1.02, [3, 1]), [1.02 - 3, 1.02 - 1])

    def test_non_exhaustive_events_are_allowed_and_overlapping_ones_refused(self):
        offers = cq.event_offers([0.48, 0.47], 0.01, [0, 0])   # a third outcome is not listed
        self.assertAlmostEqual(sum(offers), 0.97)
        with self.assertRaises(cq.QuoteError):
            cq.event_offers([0.6, 0.5], 0.01, [0, 0])

    def test_invalid_inputs_are_refused(self):
        for call in (
            lambda: cq.devig([0.5]),
            lambda: cq.devig([0.5, 1.0]),
            lambda: cq.event_offers([0.6, 0.4], 0.0, [0, 0]),
            lambda: cq.event_offers([0.6, 0.4], 0.01, [0]),
            lambda: cq.event_offers([0.6, 0.4], 0.01, [0, 0], shade=-1),
            lambda: cq.event_offers([0.6, 0.4], 0.01, [0, 0], min_edge=0.02),
            lambda: cq.per_market_quotes(1.0, 0.01, 0),
            lambda: cq.simulate("other", 10, 0.5),
            lambda: cq.simulate("event", 10, 1.5),
        ):
            with self.assertRaises(cq.QuoteError):
                call()


class SimulationTests(unittest.TestCase):
    def test_four_event_quotes_reproduce_both_economic_routes(self):
        for share in (0, .5, .728, 1):
            args = dict(arrivals=1200, yes_buyer_share=share, fair_a=.37, min_edge=.0025, seed=13)
            both = cq.simulate("event_two_sided", reroute=0, **args)
            offers = cq.simulate("event", reroute=1, **args)
            self.assertEqual((both.resting_orders, offers.resting_orders), (4, 2))
            self.assertEqual(both.fills, offers.fills)
            self.assertEqual(both.peak_abs_imbalance, offers.peak_abs_imbalance)
            self.assertAlmostEqual(both.worst_case_pnl, offers.worst_case_pnl)
            self.assertAlmostEqual(both.expected_pnl, both.edge_captured)
            self.assertAlmostEqual(both.expected_pnl, offers.expected_pnl)

    def test_sellers_can_hit_the_event_bid_without_rerouting(self):
        args = dict(arrivals=150, yes_buyer_share=0, elasticity=0, reroute=0)
        self.assertEqual(cq.simulate("event", **args).fills, 0)
        self.assertEqual(cq.simulate("event_two_sided", **args).fills, 150)

    def test_common_margin_floor_on_bids_and_offers(self):
        for policy in ("per_market", "event", "event_two_sided"):
            for share in (0, 1):
                result = cq.simulate(policy, 200, share, skew=.001, elasticity=0, min_edge=.01)
                self.assertGreaterEqual(result.edge_captured + 1e-10, result.fills * .01)
                self.assertAlmostEqual(result.edge_captured, result.expected_pnl)
        for bad in (-.01, .011, float("nan")):
            with self.assertRaises(cq.QuoteError):
                cq.simulate("per_market", 100, .5, min_edge=bad)

    def test_policies_are_the_same_trade_without_skew_or_limits(self):
        for share in (0.5, 0.9):
            per_market = cq.simulate("per_market", 3000, share, skew=0.0, seed=3)
            event = cq.simulate("event", 3000, share, skew=0.0, seed=3)
            self.assertEqual(per_market.fills, event.fills)
            self.assertAlmostEqual(per_market.edge_captured, event.edge_captured)
            self.assertAlmostEqual(per_market.worst_case_pnl, event.worst_case_pnl)
            self.assertEqual((per_market.resting_orders, event.resting_orders), (4, 2))

    def test_unbiased_flow_shows_no_advantage(self):
        per_market = run(policy="per_market", yes_buyer_share=0.5)
        event = run(policy="event", yes_buyer_share=0.5)
        ratio = average(event, "edge_captured") / average(per_market, "edge_captured")
        self.assertAlmostEqual(ratio, 1.0, delta=0.05)

    def test_yes_biased_flow_chokes_per_market_skew(self):
        per_market = run(policy="per_market", yes_buyer_share=0.9)
        event = run(policy="event", yes_buyer_share=0.9)
        self.assertGreater(average(event, "fills"), 1.8 * average(per_market, "fills"))
        self.assertGreater(average(event, "edge_captured"), 1.5 * average(per_market, "edge_captured"))
        # The per-market book looks heavily positioned while its real exposure stays small.
        self.assertGreater(average(per_market, "peak_gross_position"), 4 * average(per_market, "peak_abs_imbalance"))

    def test_per_market_limit_stops_quoting_a_locked_book(self):
        limited = run(policy="per_market", yes_buyer_share=1.0, skew=0.0, market_limit=50)
        event = run(policy="event", yes_buyer_share=1.0)
        self.assertTrue(all(result.fills == 100 for result in limited))   # 50 per market, then silence
        self.assertTrue(all(result.pnl_spread == 0 for result in limited))
        self.assertGreater(average(event, "fills"), 10 * average(limited, "fills"))

    def test_event_shading_controls_the_real_exposure(self):
        unshaded = run(policy="event", yes_buyer_share=0.9, skew=0.0)
        shaded = run(policy="event", yes_buyer_share=0.9)
        self.assertLess(average(shaded, "pnl_spread"), 0.4 * average(unshaded, "pnl_spread"))
        self.assertTrue(all(result.worst_case_pnl > 0 for result in shaded))
        self.assertAlmostEqual(average(shaded, "edge_captured") / average(unshaded, "edge_captured"), 1.0, delta=0.05)

    def test_takers_who_will_not_cross_over_are_the_cost(self):
        keeps = run(policy="event", yes_buyer_share=0.5, reroute=1.0)
        loses = run(policy="event", yes_buyer_share=0.5, reroute=0.0)
        per_market = run(policy="per_market", yes_buyer_share=0.5)
        self.assertLess(average(loses, "edge_captured"), 0.6 * average(per_market, "edge_captured"))
        self.assertAlmostEqual(average(keeps, "edge_captured") / average(per_market, "edge_captured"), 1.0, delta=0.05)

    def test_same_seed_reproduces_and_accounting_closes(self):
        first = cq.simulate("event", 2000, 0.8, seed=11)
        again = cq.simulate("event", 2000, 0.8, seed=11)
        self.assertEqual(first, again)
        # Expected settlement profit equals the edge collected when quotes are priced off the true fair value.
        self.assertAlmostEqual(first.expected_pnl, first.edge_captured, places=6)
        other = cq.simulate("per_market", 2000, 0.8, fair_a=0.3, seed=11)
        self.assertAlmostEqual(other.expected_pnl, other.edge_captured, places=6)


if __name__ == "__main__":
    unittest.main()
