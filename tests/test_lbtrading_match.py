"""Offline checks of the Challenge 02 matcher. Every payload here is fabricated."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sys
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from market_match import (  # noqa: E402
    KALSHI, POLYMARKET, MarketMatcher, MatchReferenceError, load_reference, scheduled_start_is_plausible,
)

REFERENCE = load_reference()
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def team(league, name):
    return next(row for row in REFERENCE["teams"][league] if row["team"] == name)


def family_for(league):
    return next(f for f in REFERENCE["families"].values() if f["league"] == league)


def kalshi_event(league, day, first, second):
    """A fabricated Kalshi game event rendered from the audited rule template."""
    family, rows = family_for(league), (team(league, first), team(league, second))
    stamp = f"{day:%y}{MONTHS[day.month - 1]}{day:%d}"
    event_ticker = f"{family['kalshi_series']}-{stamp}{rows[0]['kalshi_code']}{rows[1]['kalshi_code']}"
    title = f"{first} City vs {second} City"
    shown = f"{MONTHS[day.month - 1].title()} {day.day}, {day.year}"
    markets = []
    for row, label in zip(rows, (f"{first} City", f"{second} City")):
        text = family["kalshi_rule_templates"][0].replace("<GAME>", title).replace("<YES_TEAM>", label).replace("<DATE>", shown)
        primary, secondary = text.split(" || ")
        markets.append({"ticker": f"{event_ticker}-{row['kalshi_code']}", "event_ticker": event_ticker, "market_type": "binary",
                        "yes_sub_title": label, "custom_strike": {family["kalshi_strike_field"]: row["kalshi_target_id"]},
                        "rules_primary": primary, "rules_secondary": secondary,
                        "expected_expiration_time": f"{day + timedelta(days=1):%Y-%m-%d}T03:00:00Z"})
    return {"event_ticker": event_ticker, "series_ticker": family["kalshi_series"], "title": title,
            "mutually_exclusive": True, "markets": markets}


def polymarket_market(league, day, away, home, market_id="1", start_utc=None):
    """A fabricated Polymarket game market rendered from the audited rule template."""
    family, rows = family_for(league), (team(league, away), team(league, home))
    labels = [row["polymarket_labels"][0] for row in rows]
    scheduled = f"{day:%A}, {day:%B} {day.day}, {day.year} at 7:00 PM ET"
    deadline_day = day + timedelta(days=2)
    deadline = f"{deadline_day:%A}, {deadline_day:%B} {deadline_day.day}, {deadline_day.year}, 11:59 PM ET"
    text = family["polymarket_rule_templates"][0].replace("<A>", labels[0]).replace("<B>", labels[1])
    text = text.replace("<WHEN>", scheduled, 1).replace("<WHEN>", deadline, 1)
    start = start_utc or datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)  # 7 PM EST
    return {"id": market_id, "slug": f"{family['polymarket_slug_prefix']}-{rows[0]['polymarket_code']}-{rows[1]['polymarket_code']}-{day:%Y-%m-%d}",
            "conditionId": f"0xcondition{market_id}", "sportsMarketType": "moneyline", "negRisk": False,
            "outcomes": json.dumps(labels), "clobTokenIds": json.dumps([f"token{market_id}a", f"token{market_id}b"]),
            "description": text, "gameStartTime": f"{start:%Y-%m-%d %H:%M:%S}+00"}


DAY = date(2026, 12, 10)


class MatcherTests(TestCase):
    def setUp(self):
        self.event = kalshi_event("NBA", DAY, "Nuggets", "Warriors")
        self.market = polymarket_market("NBA", DAY, "Nuggets", "Warriors")
        self.matcher = MarketMatcher([self.event], [self.market])
        self.den, self.gsw = (m["ticker"] for m in self.event["markets"])

    def test_both_directions_and_outcome_mapping(self):
        found = self.matcher.match(KALSHI, self.den)
        self.assertTrue(found)
        self.assertEqual((found.venue, found.market_id, found.outcome, found.token_id),
                         (POLYMARKET, "0xcondition1", "Nuggets", "token1a"))
        other = self.matcher.match(KALSHI, self.gsw)
        self.assertEqual((other.market_id, other.outcome, other.token_id), ("0xcondition1", "Warriors", "token1b"))
        back = self.matcher.match(POLYMARKET, "0xcondition1")
        self.assertEqual((back.venue, back.market_id, back.outcome, back.token_id), (KALSHI, self.den, "yes", None))
        # A slug or numeric id resolves to the same condition.
        slug = self.matcher.match(POLYMARKET, self.market["slug"])
        self.assertEqual(slug, self.matcher.match(POLYMARKET, "1"))
        self.assertEqual(slug.market_id, self.den)
        self.assertEqual(found.key.scheduled, DAY)
        self.assertEqual(found.key.teams, frozenset({"Nuggets", "Warriors"}))
        self.assertTrue(found.known_differences)
        self.assertEqual(self.matcher.explain(KALSHI, self.den), "matched")

    def test_unknown_ids_and_venues_return_false(self):
        self.assertIs(self.matcher.match(KALSHI, "KXNBAGAME-26DEC10AAABBB-AAA"), False)
        self.assertIs(self.matcher.match("nasdaq", self.den), False)
        self.assertIs(self.matcher.match(POLYMARKET, None), False)

    def test_venue_codes_may_differ_but_never_cross_leagues(self):
        # Hockey codes differ between venues (MTL/mon, VGK/las); the pinned table bridges them.
        event = kalshi_event("NHL", DAY, "Canadiens", "Golden Knights")
        market = polymarket_market("NHL", DAY, "Canadiens", "Golden Knights")
        self.assertIn("-mon-las-", market["slug"])
        matcher = MarketMatcher([event], [market])
        self.assertEqual(matcher.match(KALSHI, event["markets"][1]["ticker"]).outcome, "Golden Knights")
        # "LA" is the hockey Kings on Kalshi and "la" the football Rams on Polymarket: no cross-league match.
        kings = kalshi_event("NHL", DAY, "Kings", "Ducks")
        rams = polymarket_market("NFL", DAY, "Los Angeles Rams", "Arizona Cardinals")
        matcher = MarketMatcher([kings], [rams])
        self.assertIs(matcher.match(KALSHI, kings["markets"][0]["ticker"]), False)
        self.assertIs(matcher.match(POLYMARKET, rams["conditionId"]), False)

    def test_other_days_and_other_opponents_do_not_match(self):
        later = polymarket_market("NBA", DAY + timedelta(days=2), "Nuggets", "Warriors")
        self.assertIs(MarketMatcher([self.event], [later]).match(KALSHI, self.den), False)
        other = polymarket_market("NBA", DAY, "Nuggets", "Lakers")
        matcher = MarketMatcher([self.event], [other])
        self.assertIs(matcher.match(KALSHI, self.den), False)
        self.assertEqual(matcher.explain(KALSHI, self.den), "0 polymarket markets share this key")

    def test_reworded_rules_fail_closed_on_either_venue(self):
        event = deepcopy(self.event)
        event["markets"][0]["rules_secondary"] = event["markets"][0]["rules_secondary"].replace("48 hours", "72 hours")
        matcher = MarketMatcher([event], [self.market])
        self.assertIs(matcher.match(KALSHI, self.den), False)
        self.assertEqual(matcher.explain(KALSHI, self.den), "Kalshi rule text is not an audited template")
        # The untouched sibling still matches; the Polymarket market still resolves to its first outcome's twin.
        self.assertTrue(matcher.match(KALSHI, self.gsw))
        market = dict(self.market, description=self.market["description"].replace("including any overtime periods", "in regulation"))
        matcher = MarketMatcher([self.event], [market])
        self.assertIs(matcher.match(KALSHI, self.den), False)
        self.assertEqual(matcher.explain(POLYMARKET, market["conditionId"]), "Polymarket rule text is not an audited template")

    def test_postponement_breaks_the_match(self):
        moved = polymarket_market("NBA", DAY, "Nuggets", "Warriors",
                                  start_utc=datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc))
        matcher = MarketMatcher([self.event], [moved])
        self.assertIs(matcher.match(KALSHI, self.den), False)
        self.assertEqual(matcher.explain(POLYMARKET, moved["conditionId"]),
                         "Polymarket start time has moved off the originally scheduled date")

    def test_structural_disagreements_fail_closed(self):
        cases = {}
        event = deepcopy(self.event)
        event["markets"][0]["custom_strike"] = {"basketball_team": team("NBA", "Lakers")["kalshi_target_id"]}
        cases["Kalshi team reference id disagrees with the ticker"] = (event, self.market, KALSHI, self.den)
        event = deepcopy(self.event)
        event["markets"].append(dict(event["markets"][0], ticker=event["event_ticker"] + "-TIE"))
        cases["Kalshi event is not a two-market mutually exclusive game"] = (event, self.market, KALSHI, self.den)
        event = deepcopy(self.event)
        event["mutually_exclusive"] = False
        cases["Kalshi event is not a two-market mutually exclusive game "] = (event, self.market, KALSHI, self.den)
        event = deepcopy(self.event)
        event["markets"][0]["rules_primary"] = event["markets"][0]["rules_primary"].replace("Dec 10, 2026", "Dec 11, 2026")
        cases["Kalshi rule text date disagrees with the ticker"] = (event, self.market, KALSHI, self.den)
        for change, reason in (({"negRisk": True}, "Polymarket market is not a plain two-way game winner"),
                               ({"sportsMarketType": "spreads"}, "Polymarket market is not a plain two-way game winner"),
                               ({"outcomes": json.dumps(["Nuggets", "Utah"])}, "Polymarket outcome names disagree with the slug teams"),
                               ({"outcomes": json.dumps(["Yes", "No"])}, "Polymarket outcome names disagree with the slug teams"),
                               ({"clobTokenIds": json.dumps(["same", "same"])}, "Polymarket market does not have exactly two outcome tokens"),
                               ({"slug": "nba-den-gsw-2026-12-10-spread-away-1pt5"}, "Polymarket slug does not follow the audited pattern"),
                               ({"gameStartTime": None}, "Polymarket start time has moved off the originally scheduled date")):
            cases[reason + " " * len(cases)] = (self.event, dict(self.market, **change), POLYMARKET, self.market["conditionId"])
        for reason, (event, market, venue, market_id) in cases.items():
            matcher = MarketMatcher([event], [market])
            self.assertIs(matcher.match(venue, market_id), False, reason)
            self.assertEqual(matcher.explain(venue, market_id), reason.strip())
            self.assertIs(matcher.match(KALSHI, self.den) and matcher.explain(venue, market_id) == "matched", False)

    def test_duplicates_are_refused_rather_than_chosen(self):
        twin = polymarket_market("NBA", DAY, "Nuggets", "Warriors", market_id="2")
        matcher = MarketMatcher([self.event], [self.market, twin])
        self.assertIs(matcher.match(KALSHI, self.den), False)
        self.assertEqual(matcher.explain(KALSHI, self.den), "2 polymarket markets share this key")
        self.assertIs(matcher.match(POLYMARKET, twin["conditionId"]), False)

    def test_shared_numeric_alias_never_chooses_the_last_condition(self):
        event = kalshi_event("NBA", DAY, "Bulls", "Magic")
        market = polymarket_market("NBA", DAY, "Bulls", "Magic", market_id="2")
        market["id"] = 1
        for rows in ([market, self.market], [self.market, market]):
            matcher = MarketMatcher([event, self.event], rows)
            self.assertIs(matcher.match(POLYMARKET, "1"), False)
            self.assertEqual(matcher.explain(POLYMARKET, "1"), "ambiguous market alias")
            self.assertEqual(matcher.match(POLYMARKET, self.market["conditionId"]).market_id, self.den)

    def test_shared_condition_and_token_ids_rejected_in_both_directions(self):
        event = kalshi_event("NBA", DAY, "Bulls", "Magic")
        other = polymarket_market("NBA", DAY, "Bulls", "Magic", market_id="2")
        for change in (dict(conditionId=self.market["conditionId"]),
                       dict(clobTokenIds=json.dumps(["token2a", "token1b"]))):
            broken = dict(other, **change)
            for rows in ([broken, self.market], [self.market, broken]):
                matcher = MarketMatcher([self.event, event], rows)
                for market in rows:
                    self.assertIs(matcher.match(POLYMARKET, market["conditionId"]), False)
                    self.assertIs(matcher.match(POLYMARKET, market["slug"]), False)
                for game in (self.event, event):
                    for side in game["markets"]:
                        self.assertIs(matcher.match(KALSHI, side["ticker"]), False)

    def test_malformed_duplicate_and_condition_alias_collision_fail_closed(self):
        other = polymarket_market("NBA", DAY, "Bulls", "Magic", market_id="2")
        for conflict in (dict(self.market, negRisk=True), dict(other, id=self.market["conditionId"])):
            matcher = MarketMatcher([self.event], [conflict, self.market])
            self.assertIs(matcher.match(POLYMARKET, self.market["conditionId"]), False)
            self.assertIs(matcher.match(POLYMARKET, self.market["slug"]), False)
            self.assertIs(matcher.match(KALSHI, self.den), False)

    def test_invalid_calendar_dates_are_local_rejections(self):
        event = deepcopy(self.event)
        row = event["markets"][0]
        row["rules_primary"] = row["rules_primary"].replace("Dec 10,", "Dec 32,")
        self.assertIs(MarketMatcher([event], [self.market]).match(KALSHI, self.den), False)
        market = dict(self.market, description=self.market["description"].replace("December 10,", "December 32,"))
        matcher = MarketMatcher([self.event], [market])
        self.assertIs(matcher.match(KALSHI, self.den), False)
        self.assertEqual(matcher.explain(POLYMARKET, self.market["conditionId"]),
                         "Polymarket rule text date is invalid")

    def test_look_alike_markets_outside_audited_families_never_match(self):
        # Both venues list "BTC up or down, 15 minutes"; the fixings differ, so they are not in a family.
        kalshi = {"event_ticker": "KXBTC15M-26DEC101200", "series_ticker": "KXBTC15M", "title": "BTC price up in next 15 mins?",
                  "mutually_exclusive": False, "markets": [{"ticker": "KXBTC15M-26DEC101200-00", "event_ticker": "KXBTC15M-26DEC101200",
                                                            "market_type": "binary"}]}
        poly = {"id": "9", "slug": "btc-updown-15m-1796904000", "conditionId": "0xbtc", "negRisk": False,
                "outcomes": json.dumps(["Up", "Down"]), "clobTokenIds": json.dumps(["u", "d"]), "description": "Chainlink"}
        season = dict(self.market, id="7", conditionId="0xseason", outcomes=json.dumps(["Yes", "No"]),
                      slug="will-the-rams-win-the-season-series-against-the-seahawks")
        matcher = MarketMatcher([kalshi], [poly, season])
        self.assertIs(matcher.match(KALSHI, "KXBTC15M-26DEC101200-00"), False)
        self.assertEqual(matcher.explain(KALSHI, "KXBTC15M-26DEC101200-00"), "Kalshi series is not in an audited family")
        self.assertIs(matcher.match(POLYMARKET, "0xbtc"), False)
        self.assertEqual(matcher.explain(POLYMARKET, "0xseason"), "Polymarket slug is not in an audited family")

    def test_results_do_not_depend_on_input_order(self):
        rng = random.Random(3)
        pairs = [("NBA", "Bulls", "Magic"), ("NBA", "Lakers", "Jazz"), ("NHL", "Bruins", "Lightning"),
                 ("NFL", "Minnesota Vikings", "New England Patriots"), ("NHL", "Mammoth", "Blues")]
        events = [kalshi_event(league, DAY, a, b) for league, a, b in pairs]
        markets = [polymarket_market(league, DAY, a, b, market_id=str(i)) for i, (league, a, b) in enumerate(pairs)]
        baseline = MarketMatcher(events, markets)
        tickers = [m["ticker"] for e in events for m in e["markets"]]
        expected = [baseline.match(KALSHI, t) for t in tickers]
        self.assertTrue(all(expected))
        for _ in range(5):
            rng.shuffle(events)
            rng.shuffle(markets)
            self.assertEqual([MarketMatcher(events, markets).match(KALSHI, t) for t in tickers], expected)
        for ticker, found in zip(tickers, expected):  # round trip stays inside the same Kalshi event
            back = baseline.match(POLYMARKET, found.market_id)
            self.assertEqual(back.market_id.rsplit("-", 1)[0], ticker.rsplit("-", 1)[0])

    def test_reference_must_be_unambiguous(self):
        broken = deepcopy(REFERENCE)
        broken["teams"]["NBA"][0]["polymarket_labels"] = list(broken["teams"]["NBA"][1]["polymarket_labels"])
        with self.assertRaises(MatchReferenceError):
            MarketMatcher([], [], broken)
        broken = deepcopy(REFERENCE)
        broken["teams"]["NHL"][0]["kalshi_code"] = broken["teams"]["NHL"][1]["kalshi_code"]
        with self.assertRaises(MatchReferenceError):
            MarketMatcher([], [], broken)
        broken = deepcopy(REFERENCE)
        broken["families"]["nba_game_winner"]["kalshi_rule_templates"] = []
        with self.assertRaises(MatchReferenceError):
            MarketMatcher([], [], broken)
        self.assertEqual({len(rows) for rows in REFERENCE["teams"].values()}, {30, 32})

    def test_start_time_guard(self):
        self.assertTrue(scheduled_start_is_plausible(self.event["markets"][0], self.market))
        late = dict(self.market, gameStartTime="2026-12-12 05:00:00+00")
        self.assertFalse(scheduled_start_is_plausible(self.event["markets"][0], late))
        self.assertFalse(scheduled_start_is_plausible({}, self.market))
