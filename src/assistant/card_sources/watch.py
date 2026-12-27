"""Threshold rules for saved MarketBoard sources."""

import operator
import re
import sys
from decimal import Decimal
from itertools import combinations
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator, validators
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictFloat, StrictInt

from assistant.card_sources.schema import CardSource, bind_arguments
from assistant.cards.bundled.marketboard import (
    ResultArray,
    RoundedQuoteValue,
    quote_result_shape,
    requested_symbols,
)
from assistant.events import PriceComparison, WatchTriggered

if TYPE_CHECKING:
    from assistant.card_sources.service import CardSources

_TICKER = r"^[^\s,\x00-\x1f\x7f]{1,40}$"
_COMPARISONS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    ">=": operator.ge,
    ">": operator.gt,
}


def _exact_tickers(configured: list[str], rows: object) -> list[str]:
    """Match configured tokens to saved symbols, never to a provider's fuzzy search result."""
    if not isinstance(rows, list):
        return []
    saved = {
        row["symbol"]
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("symbol"), str)
    }
    return [
        ticker
        for ticker in configured
        if re.fullmatch(_TICKER, ticker) and (ticker in saved or ticker == ticker.upper())
    ]


def _shape_type(validator, constraint, value, schema):
    """Materialize unknown scalars only for JSON Schema's type check, never for value checks."""
    if isinstance(value, type):
        # JSON Schema treats 0.0 as an integer. Test fractional and integral types separately.
        value = 0.5 if value is float else value()
    yield from Draft202012Validator.VALIDATORS["type"](validator, constraint, value, schema)


def _negated_bound(error):
    """Defer a standalone negated bound on an unknown numeric field until refresh."""
    bounds = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}
    return (
        error.validator == "not"
        and error.instance in (int, float)
        and isinstance(error.validator_value, dict)
        and bool(error.validator_value.keys() & bounds)
        and not error.schema.keys() & bounds
    )


def _allowed_literals(error):
    """Collect explicit values from failed alternatives, including local references."""
    if error.validator == "const":
        yield error.validator_value
    elif error.validator == "enum":
        yield from error.validator_value
    for cause in error.context:
        yield from _allowed_literals(cause)


def _shape_properties(validator, properties, data, schema):
    """Retry unknown fields with contract-provided literals against their entire field schema."""
    for error in Draft202012Validator.VALIDATORS["properties"](validator, properties, data, schema):
        if isinstance(error.instance, type) and len(error.path) == 1:
            if _negated_bound(error):
                continue
            kind = {str: "string", float: "number", int: "integer"}[error.instance]
            field = validator.evolve(schema=properties[error.path[0]])
            if error.instance is float and field.is_valid(int):
                continue
            if any(
                validator.is_type(value, kind) and field.is_valid(value)
                for value in _allowed_literals(error)
            ):
                continue
        yield error


def _shape_max_items(validator, limit, value, schema):
    """Check minItems against the longest result and maxItems against the shortest."""
    if isinstance(value, ResultArray):
        value = value[: value.minimum]
    yield from Draft202012Validator.VALIDATORS["maxItems"](validator, limit, value, schema)


_ShapeValidator = validators.extend(
    Draft202012Validator,
    {"type": _shape_type, "properties": _shape_properties, "maxItems": _shape_max_items},
)


def _compatible_tickers(source: CardSource, symbols: list[str], title: str) -> list[str]:
    """Keep tickers appearing in a valid provider result, including partial results in request order."""
    validator = _ShapeValidator(source.result_schema)
    quotes = source.fields.get("quotes")
    items = quotes.get("items") if isinstance(quotes, dict) else None
    required = set(items.get("required", [])) if isinstance(items, dict) else set()
    if "status" in source.required:
        required.add("state")

    def compatible(tickers):
        for fields in (None, required):
            shape = quote_result_shape(tickers, title, required=fields)
            # A multi-ticker result can have per-quote currencies without a shared currency.
            if len(tickers) > 1 and "currency" not in source.fields:
                del shape["currency"]
            try:
                if validator.is_valid(shape):
                    return True
            except Exception as exc:
                # Reject only the contract that failed during validation.
                raise ValueError("Unusable quote contract") from exc
        return False

    if compatible(symbols):
        return symbols
    # The provider requests at most ten symbols and can omit any unavailable rows.
    accepted: set[str] = set()
    for size in range(1, len(symbols)):
        for subset in combinations(symbols, size):
            if accepted.issuperset(subset):
                continue
            if compatible(list(subset)):
                accepted.update(subset)
                if len(accepted) == len(symbols):
                    return symbols
    return [symbol for symbol in symbols if symbol in accepted]


def watchable_sources(data: dict, sources: dict[str, CardSource]) -> dict[str, list[str]]:
    """Use retained arguments and contracts from the authored instance, not live overlays."""
    options = {}
    for name, source in sources.items():
        if source.tool != "get_quotes":
            continue
        args = bind_arguments(source.args, source.parameters)
        if (
            not isinstance(args, dict)
            or args.keys() - {"symbols", "title"}
            or not isinstance(args.get("title", ""), str)
        ):
            continue
        symbols = args.get("symbols")
        if not isinstance(symbols, str):
            continue
        try:
            saved = source.target_data(data)
            configured = list(dict.fromkeys(requested_symbols(symbols)))
            tickers = _exact_tickers(configured, saved.get("quotes", []))
            if not tickers:
                continue
            supported = _compatible_tickers(source, configured, args.get("title", ""))
        except ValueError:
            continue
        compatible = [ticker for ticker in supported if ticker in tickers]
        if compatible:
            options[name] = compatible
    return options


class PriceSample(BaseModel):
    """The unrounded observation and condition result from one successful Run."""

    model_config = ConfigDict(strict=True, frozen=True)
    price: int | FiniteFloat
    matched: bool


class PriceWatch(BaseModel):
    """One exact symbol and currency on one source in a Profile's saved Card instance."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str = Field(min_length=1, max_length=4096)
    source_id: str = Field(default="root", min_length=1, max_length=200)
    symbol: str = Field(pattern=_TICKER)
    currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    comparison: PriceComparison
    threshold: StrictInt | StrictFloat

    @property
    def label(self) -> str:
        return f"{self.symbol} {self.comparison} {self.threshold} {self.currency}"

    def bind(self, sources: CardSources, selected_revision: str | None) -> "BoundPriceWatch":
        """Pin the saved file revision; never follow a rename or a replacement."""
        limit = sys.float_info.max
        if not -limit <= self.threshold <= limit or float(self.threshold) != self.threshold:
            raise ValueError("Use a finite threshold that the browser can represent exactly")
        selection = sources.watch_selection(self.path)
        if selected_revision is not None and selection.revision != selected_revision:
            raise ValueError("Saved Card instance changed; select it again before saving")
        if self.source_id not in selection.sources:
            raise ValueError("Select a saved Card instance with a configured get_quotes source")
        if self.symbol not in selection.sources[self.source_id]:
            raise ValueError(f"{self.symbol} is not in this source's configured symbols")
        return BoundPriceWatch(rule=self, revision=selection.revision)

    def matches_event(self, event: WatchTriggered, sample: PriceSample) -> bool:
        return (
            event.price == sample.price
            and event.symbol == self.symbol
            and event.currency == self.currency
            and event.comparison == self.comparison
            and event.threshold == self.threshold
        )

    def crossing(
        self, task_id: str, run_id: str, previous: PriceSample | None, sample: PriceSample
    ) -> WatchTriggered | None:
        """Only a successful false-to-true transition triggers an alert."""
        if previous is None or previous.matched or not sample.matched:
            return None
        return WatchTriggered(
            task_id=task_id,
            run_id=run_id,
            symbol=self.symbol,
            price=sample.price,
            currency=self.currency,
            comparison=self.comparison,
            threshold=self.threshold,
        )

    def observe(self, quotes: list) -> PriceSample:
        matches = [
            q
            for q in quotes
            if isinstance(q, dict)
            and q.get("symbol") == self.symbol
            and q.get("currency") == self.currency
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one quote for {self.symbol} in {self.currency}")
        price = matches[0].get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            raise ValueError(f"No valid price for {self.symbol} in {self.currency}")
        if isinstance(price, RoundedQuoteValue):
            raise ValueError(f"Cannot record the price for {self.symbol} without rounding")
        return PriceSample(price=price, matched=self.matches(price))

    def matches(self, price: int | float) -> bool:
        return _COMPARISONS[self.comparison](Decimal(str(price)), Decimal(str(self.threshold)))


class BoundPriceWatch(BaseModel):
    model_config = ConfigDict(frozen=True)
    rule: PriceWatch
    revision: str = Field(min_length=1)

    async def check(self, sources: CardSources) -> PriceSample:
        data = await sources.refresh_saved(self.rule.source_id, self.rule.path, self.revision)
        return self.rule.observe(data.get("quotes", []))
