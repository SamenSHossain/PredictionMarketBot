"""Challenge 02: deterministic Kalshi <-> Polymarket market matching that fails closed.

``MarketMatcher.match(venue, market_id)`` returns the equivalent market on the other venue
or ``False``. Nothing here scores similarity. A market is matched only when every step
below succeeds exactly; any surprise returns ``False`` with a recorded reason.

1. Family whitelist. Only (Kalshi series, Polymarket market type) pairs listed in
   ``match_reference.json`` are considered. Everything else is unmatched by construction.
2. Structural parse. Each venue's own structured fields (tickers, slugs, outcome lists,
   team reference ids) must agree with each other before a market is trusted.
3. Reference join. Teams are joined through a pinned table built from both venues'
   reference endpoints on exact (league, name), never on look-alike abbreviations.
4. Rule audit. The market's rule text, with only its team/date slots masked, must equal
   an audited template. A reworded rule is a different contract until a person re-audits it.
5. Canonical key equality and uniqueness. Exactly one counterpart may share the key
   (league, originally scheduled date, both teams).

The reference file also records how the audited families still differ (for example the
no-result provisions), because "equivalent" between two venues is never unconditional.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

KALSHI = "kalshi"
POLYMARKET = "polymarket"
REFERENCE_PATH = Path(__file__).with_name("match_reference.json")
_EASTERN = ZoneInfo("America/New_York")
_MONTHS = {name: i + 1 for i, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"))}
_LONG_MONTHS = {name: i + 1 for i, name in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
     "November", "December"))}
_SHORT_DATE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{1,2}), (\d{4})\b")
_LONG_WHEN = re.compile(
    r"\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    r"(January|February|March|April|May|June|July|August|September|October|November|December) (\d{1,2}), (\d{4})"
    r"(?:,| at) \d{1,2}:\d{2} (?:AM|PM) ET")
_SPACE = re.compile(r"\s+")


class MatchReferenceError(ValueError):
    pass


@dataclass(frozen=True)
class GameKey:
    """What both venues must agree on: one scheduled game and the team that has to win."""

    league: str
    scheduled: date          # originally scheduled US/Eastern calendar date
    teams: frozenset[str]    # canonical team names from the pinned reference table
    winner: str


@dataclass(frozen=True)
class Match:
    """The other venue's instrument that pays in the same audited states."""

    venue: str
    market_id: str            # Kalshi ticker, or Polymarket condition id
    outcome: str              # "yes" on Kalshi; the outcome label on Polymarket
    token_id: str | None      # Polymarket outcome token; None on Kalshi
    family: str
    key: GameKey
    known_differences: tuple[str, ...]

    def __bool__(self) -> bool:  # lets callers write `if matcher.match(...)`
        return True


@dataclass(frozen=True)
class _Parsed:
    venue: str
    market_id: str
    outcome: str
    token_id: str | None
    family: str
    key: GameKey


class MarketMatcher:
    """Index two metadata snapshots and answer exact-match queries.

    ``kalshi_events`` are Kalshi event objects with nested ``markets``. ``polymarket_markets``
    are Gamma market objects. Both are plain API payloads; nothing is fetched here.
    """

    def __init__(self, kalshi_events: Sequence[Mapping], polymarket_markets: Sequence[Mapping],
                 reference: Mapping | None = None) -> None:
        self.reference = _validated_reference(reference if reference is not None else load_reference())
        self._reasons: dict[tuple[str, str], str] = {}
        self._parsed: dict[tuple[str, str], _Parsed] = {}
        self._aliases: dict[tuple[str, str], set[tuple[str, str]]] = {}
        self._duplicates: set[tuple[str, str]] = set()
        token_owners: dict[str, set[str]] = {}
        by_key: dict[tuple[str, GameKey], list[_Parsed]] = {}

        for event in kalshi_events:
            for market in event.get("markets") or ():
                ticker = market.get("ticker")
                if isinstance(ticker, str):
                    self._record(KALSHI, ticker, _parse_kalshi(event, market, self.reference), by_key)
        for market in polymarket_markets:
            condition = market.get("conditionId")
            if not isinstance(condition, str) or not condition.strip():
                continue
            for alias in (condition, market.get("slug"), market.get("id")):
                if type(alias) in (str, int) and str(alias).strip():
                    self._aliases.setdefault((POLYMARKET, str(alias)), set()).add((POLYMARKET, condition))
            parsed = _parse_polymarket(market, self.reference)
            self._record(POLYMARKET, condition, parsed, by_key)
            if isinstance(parsed, list):
                for outcome in parsed:
                    if outcome.token_id is not None:
                        token_owners.setdefault(outcome.token_id, set()).add(condition)
        self._duplicates.update(key for key, owners in self._aliases.items() if len(owners) > 1)
        for owners in token_owners.values():
            if len(owners) > 1:
                self._duplicates.update((POLYMARKET, condition) for condition in owners)
        self._by_key = by_key

    def match(self, venue: str, market_id: str) -> Match | bool:
        """Equivalent market on the other venue, or ``False``.

        A Polymarket game market holds both teams as outcomes; its match is the Kalshi
        market for its first outcome (the second outcome is that Kalshi event's other
        market). A Kalshi market's match is the Polymarket market plus the outcome token
        that pays when the Kalshi market resolves Yes.
        """
        result, _ = self._resolve(venue, market_id)
        return result

    def explain(self, venue: str, market_id: str) -> str:
        """Why ``match`` returned what it did (``"matched"`` or the first failed check)."""
        return self._resolve(venue, market_id)[1]

    def _resolve(self, venue: str, market_id: str) -> tuple[Match | bool, str]:
        if venue not in (KALSHI, POLYMARKET) or not isinstance(market_id, str):
            return False, "unknown venue or market id type"
        source = (venue, market_id)
        aliases = self._aliases.get(source)
        if aliases:
            if len(aliases) != 1:
                return False, "ambiguous market alias"
            source = next(iter(aliases))
        if source in self._duplicates:
            return False, "ambiguous market or token id"
        parsed = self._parsed.get(source)
        if parsed is None:
            return False, self._reasons.get(source, "market id not in the supplied snapshot")
        other = POLYMARKET if venue == KALSHI else KALSHI
        own = self._by_key.get((venue, parsed.key), [])
        if len(own) != 1:
            return False, f"{len(own)} {venue} markets share this key; refusing to choose"
        candidates = self._by_key.get((other, parsed.key), [])
        if len(candidates) != 1:
            return False, f"{len(candidates)} {other} markets share this key"
        target = candidates[0]
        identity = (other, target.market_id)
        if identity in self._duplicates:
            return False, "ambiguous counterpart market or token id"
        if target.family != parsed.family:
            return False, "counterpart belongs to a different audited family"
        differences = tuple(self.reference["families"][parsed.family]["known_differences"])
        return Match(other, target.market_id, target.outcome, target.token_id, parsed.family, parsed.key,
                     differences), "matched"

    def _record(self, venue: str, market_id: str, outcome: "_Parsed | list[_Parsed] | str", by_key: dict) -> None:
        identity = (venue, market_id)
        if identity in self._parsed or identity in self._reasons:
            self._duplicates.add(identity)
        if isinstance(outcome, str):
            self._reasons[(venue, market_id)] = outcome
            return
        rows = outcome if isinstance(outcome, list) else [outcome]
        self._parsed[(venue, market_id)] = rows[0]   # first outcome represents the market id
        for row in rows:
            by_key.setdefault((venue, row.key), []).append(row)


# --------------------------------------------------------------------------------------
# Reference data
# --------------------------------------------------------------------------------------

def load_reference(path: Path = REFERENCE_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _validated_reference(reference: Mapping) -> Mapping:
    try:
        teams = reference["teams"]
        families = reference["families"]
        for league, rows in teams.items():
            for field in ("team", "kalshi_code", "kalshi_target_id", "polymarket_code"):
                values = [row[field] for row in rows]
                if len(set(values)) != len(values) or not all(isinstance(v, str) and v for v in values):
                    raise MatchReferenceError(f"{league} {field} values must be unique non-empty strings")
            labels = [label for row in rows for label in row["polymarket_labels"]]
            if len(set(labels)) != len(labels) or not all(isinstance(v, str) and v for v in labels):
                raise MatchReferenceError(f"{league} Polymarket outcome labels must be unique non-empty strings")
            if any(not row["polymarket_labels"] for row in rows):
                raise MatchReferenceError(f"{league} has a team without a Polymarket outcome label")
        for name, family in families.items():
            for field in ("league", "kalshi_series", "kalshi_strike_field", "polymarket_slug_prefix",
                          "kalshi_rule_templates", "polymarket_rule_templates", "known_differences"):
                if field not in family:
                    raise MatchReferenceError(f"family {name} lacks {field}")
            if family["league"] not in teams:
                raise MatchReferenceError(f"family {name} names an unknown league")
            if not family["kalshi_rule_templates"] or not family["polymarket_rule_templates"]:
                raise MatchReferenceError(f"family {name} has no audited rule templates")
    except (KeyError, TypeError) as exc:
        raise MatchReferenceError("malformed match reference") from exc
    return reference


# --------------------------------------------------------------------------------------
# Kalshi
# --------------------------------------------------------------------------------------

def normalize_kalshi_rules(market: Mapping, event: Mapping) -> str:
    """Rule text with only the game title, the Yes team and dates masked."""
    text = f"{market.get('rules_primary', '')} || {market.get('rules_secondary', '')}"
    text = text.replace(str(event.get("title", "\x00")), "<GAME>")
    text = text.replace(str(market.get("yes_sub_title", "\x00")), "<YES_TEAM>")
    return _SPACE.sub(" ", _SHORT_DATE.sub("<DATE>", text)).strip()


def _parse_kalshi(event: Mapping, market: Mapping, reference: Mapping) -> _Parsed | str:
    series = event.get("series_ticker")
    family_name = next((n for n, f in reference["families"].items() if f["kalshi_series"] == series), None)
    if family_name is None:
        return "Kalshi series is not in an audited family"
    family = reference["families"][family_name]
    teams = reference["teams"][family["league"]]
    by_code = {row["kalshi_code"]: row for row in teams}

    event_ticker, ticker = event.get("event_ticker"), market.get("ticker")
    parts = re.fullmatch(rf"{re.escape(series)}-(\d{{2}})([A-Z]{{3}})(\d{{2}})([A-Z0-9]+)", str(event_ticker))
    if not parts or parts.group(2) not in _MONTHS:
        return "Kalshi event ticker does not follow the audited pattern"
    try:
        scheduled = date(2000 + int(parts.group(1)), _MONTHS[parts.group(2)], int(parts.group(3)))
    except ValueError:
        return "Kalshi event ticker date is invalid"

    markets = event.get("markets") or ()
    if len(markets) != 2 or event.get("mutually_exclusive") is not True:
        return "Kalshi event is not a two-market mutually exclusive game"
    if any(m.get("market_type") != "binary" or m.get("event_ticker") != event_ticker for m in markets):
        return "Kalshi event holds a non-binary or foreign market"
    codes = []
    for m in markets:
        prefix = f"{event_ticker}-"
        if not str(m.get("ticker", "")).startswith(prefix):
            return "Kalshi market ticker does not extend its event ticker"
        codes.append(str(m["ticker"])[len(prefix):])
    if len(set(codes)) != 2 or any(code not in by_code for code in codes):
        return "Kalshi team code is not in the pinned reference table"
    if parts.group(4) not in (codes[0] + codes[1], codes[1] + codes[0]):
        return "Kalshi event ticker teams disagree with its markets"

    code = str(ticker)[len(f"{event_ticker}-"):]
    row = by_code[code]
    strike = market.get("custom_strike") or {}
    if strike != {family["kalshi_strike_field"]: row["kalshi_target_id"]}:
        return "Kalshi team reference id disagrees with the ticker"
    if normalize_kalshi_rules(market, event) not in family["kalshi_rule_templates"]:
        return "Kalshi rule text is not an audited template"
    stated = _SHORT_DATE.search(str(market.get("rules_primary", "")))
    if not stated or _short_date(stated) != scheduled:
        return "Kalshi rule text date disagrees with the ticker"

    key = GameKey(family["league"], scheduled, frozenset(by_code[c]["team"] for c in codes), row["team"])
    return _Parsed(KALSHI, str(ticker), "yes", None, family_name, key)


# --------------------------------------------------------------------------------------
# Polymarket
# --------------------------------------------------------------------------------------

def normalize_polymarket_rules(market: Mapping, outcomes: Sequence[str]) -> str:
    """Description with only the two outcome names and schedule strings masked."""
    text = str(market.get("description", ""))
    slots = sorted(((name, f"<{'AB'[i]}>") for i, name in enumerate(outcomes)), key=lambda s: -len(s[0]))
    for name, slot in slots:
        text = text.replace(name, slot)
    return _SPACE.sub(" ", _LONG_WHEN.sub("<WHEN>", text)).strip()


def _parse_polymarket(market: Mapping, reference: Mapping) -> list[_Parsed] | str:
    slug = str(market.get("slug", ""))
    family_name = next((n for n, f in reference["families"].items()
                        if slug.startswith(f["polymarket_slug_prefix"] + "-")), None)
    if family_name is None:
        return "Polymarket slug is not in an audited family"
    family = reference["families"][family_name]
    teams = reference["teams"][family["league"]]
    by_code = {row["polymarket_code"]: row for row in teams}

    if market.get("sportsMarketType") != "moneyline" or market.get("negRisk") is not False:
        return "Polymarket market is not a plain two-way game winner"
    shape = re.fullmatch(rf"{re.escape(family['polymarket_slug_prefix'])}-([a-z0-9]+)-([a-z0-9]+)-\d{{4}}-\d{{2}}-\d{{2}}", slug)
    if not shape:
        return "Polymarket slug does not follow the audited pattern"
    try:
        outcomes = json.loads(market.get("outcomes") or "null")
        tokens = json.loads(market.get("clobTokenIds") or "null")
    except (TypeError, ValueError):
        return "Polymarket outcomes are unreadable"
    if not (isinstance(outcomes, list) and isinstance(tokens, list) and len(outcomes) == len(tokens) == 2
            and all(isinstance(v, str) and v for v in (*outcomes, *tokens)) and len(set(tokens)) == 2):
        return "Polymarket market does not have exactly two outcome tokens"
    slug_codes = (shape.group(1), shape.group(2))
    if any(code not in by_code for code in slug_codes) or slug_codes[0] == slug_codes[1]:
        return "Polymarket team code is not in the pinned reference table"
    by_label = {label: row for row in teams for label in row["polymarket_labels"]}
    rows = [by_label.get(name) for name in outcomes]
    if None in rows or {row["polymarket_code"] for row in rows} != set(slug_codes):
        return "Polymarket outcome names disagree with the slug teams"

    if normalize_polymarket_rules(market, outcomes) not in family["polymarket_rule_templates"]:
        return "Polymarket rule text is not an audited template"
    stated = _LONG_WHEN.search(str(market.get("description", "")))
    if not stated:
        return "Polymarket rule text has no scheduled time"
    try:
        scheduled = date(int(stated.group(3)), _LONG_MONTHS[stated.group(1)], int(stated.group(2)))
    except ValueError:
        return "Polymarket rule text date is invalid"
    start = _polymarket_time(market.get("gameStartTime"))
    if start is None or start.astimezone(_EASTERN).date() != scheduled:
        return "Polymarket start time has moved off the originally scheduled date"

    condition = str(market["conditionId"])
    names = frozenset(row["team"] for row in rows)
    return [_Parsed(POLYMARKET, condition, outcomes[i], tokens[i], family_name,
                    GameKey(family["league"], scheduled, names, rows[i]["team"]))
            for i in range(2)]


def _short_date(found: re.Match) -> date | None:
    try:
        return date(int(found.group(3)), _MONTHS[found.group(1).upper()], int(found.group(2)))
    except ValueError:
        return None


def _polymarket_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T")
    if text.endswith("+00"):
        text += ":00"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0) else None


def scheduled_start_is_plausible(kalshi_market: Mapping, polymarket_market: Mapping, hours: float = 8.0) -> bool:
    """Optional extra guard: Kalshi's expected expiration follows Polymarket's start closely."""
    start = _polymarket_time(polymarket_market.get("gameStartTime"))
    try:
        expiry = datetime.fromisoformat(str(kalshi_market.get("expected_expiration_time")).replace("Z", "+00:00"))
    except ValueError:
        return False
    if start is None or expiry.tzinfo is None:
        return False
    return timedelta(0) <= expiry.astimezone(timezone.utc) - start <= timedelta(hours=hours)
