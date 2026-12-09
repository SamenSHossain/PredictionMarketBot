"""Offline, timestamped maker-fee assumptions from public event/series metadata."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import hashlib
import json
from pathlib import Path

from kalshiquant.capture import PRODUCTION_URLS
from kalshiquant.models import ModelError, decimal_value, timestamp


MAKER_RATES = {"quadratic": Decimal("0"), "quadratic_with_maker_fees": Decimal("0.0175"),
               "quadratic_with_combo_maker_fees": Decimal("0.035")}


class FeeError(ValueError):
    pass


def rounded_cash_change(revenue: Decimal, model_fee: Decimal, precision: Decimal) -> dict:
    """Published rounding sequence before any per-order accumulator rebate."""
    if (any(not isinstance(v, Decimal) or not v.is_finite() for v in (revenue, model_fee, precision))
            or model_fee < 0 or not 0 < precision <= 1):
        raise FeeError("Cash rounding requires finite revenue, nonnegative fees and positive precision")
    quantum = Decimal("0.000001")
    trade_fee = (model_fee / quantum).to_integral_value(rounding=ROUND_CEILING) * quantum
    change = ((revenue - trade_fee) / precision).to_integral_value(rounding=ROUND_FLOOR) * precision
    fee = revenue - change
    return {"cash_change": change, "fee": fee, "trade_fee": trade_fee, "rounding_fee": fee - trade_fee}


@dataclass(frozen=True)
class MakerFeeRecord:
    ticker: str
    observed_at: datetime
    rate: Decimal
    multiplier: Decimal
    fee_type: str
    event_override: bool


def parse_fee_record(record: dict) -> MakerFeeRecord:
    try:
        ticker = record["ticker"]
        market, event, series = record["market"], record["event_response"]["event"], record["series_response"]["series"]
        if (not isinstance(ticker, str) or not ticker or record["source_url"] not in PRODUCTION_URLS
                or market["ticker"] != ticker or market["event_ticker"] != event["event_ticker"]
                or event["series_ticker"] != series["ticker"]):
            raise FeeError("Fee record identity or source does not match")
        observed = timestamp(record["observed_at"])
        override_type, override_multiplier = event.get("fee_type_override"), event.get("fee_multiplier_override")
        if (override_type is None) != (override_multiplier is None):
            raise FeeError("An event fee override must include both type and multiplier")
        fee_type = override_type if override_type is not None else series["fee_type"]
        multiplier = override_multiplier if override_type is not None else series["fee_multiplier"]
        if fee_type not in MAKER_RATES:
            raise FeeError("Unsupported maker fee type; supply an explicit researched assumption")
        if type(multiplier) not in (str, int, float):
            raise FeeError("Invalid fee multiplier")
        multiplier = decimal_value(str(multiplier), "fee multiplier")
        if not 0 <= multiplier <= 100:
            raise FeeError("Fee multiplier exceeds supported bounds")
        return MakerFeeRecord(ticker, observed, MAKER_RATES[fee_type], multiplier, fee_type, override_type is not None)
    except (KeyError, TypeError, AttributeError, ModelError):
        raise FeeError("Invalid fee record fields, values or timestamps") from None


def load_fee_records(path: Path) -> tuple[dict[str, MakerFeeRecord], str]:
    with path.open("rb") as handle:
        raw = handle.read(5_000_001)
    if len(raw) > 5_000_000:
        raise FeeError("Fee records exceed the 5 MB limit")
    try:
        payload = json.loads(raw)
        if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
            raise FeeError("Unsupported fee-record schema")
        rows = payload["records"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 20:
            raise FeeError("Provide one to twenty fee records")
        records = {}
        for row in rows:
            record = parse_fee_record(row)
            if record.ticker in records:
                raise FeeError("Duplicate fee record for one market")
            records[record.ticker] = record
        return records, hashlib.sha256(raw).hexdigest()
    except (ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, FeeError):
            raise
        raise FeeError("Invalid fee-record JSON") from None


def select_fee_record(records: dict[str, MakerFeeRecord], ticker: str, first_at: datetime,
                      last_at: datetime, max_age_seconds: int) -> MakerFeeRecord:
    record = records.get(ticker)
    if record is None:
        raise FeeError("No recorded fee metadata for market " + ticker)
    if record.observed_at > first_at:
        raise FeeError("Fee metadata was obtained after the evaluated data began")
    if (last_at - record.observed_at).total_seconds() > max_age_seconds:
        raise FeeError("Recorded fee metadata is stale for this evaluation")
    return record
