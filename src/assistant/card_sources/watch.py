"""Threshold rules for saved MarketBoard sources."""

import operator
import re
import sys
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictFloat, StrictInt

from assistant.card_sources.schema import CardSource, bind_arguments, sources_from
from assistant.cards import CardError, validate_card_data
from assistant.cards.bundled.marketboard import example_board, requested_symbols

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


def _exact_tickers(symbols: str, rows: object) -> dict[str, dict]:
    """Match configured tokens to saved symbols, never to a provider's fuzzy search result."""
    configured = dict.fromkeys(requested_symbols(symbols))
    if not isinstance(rows, list):
        return {}
    saved = {
        row["symbol"]: row
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("symbol"), str)
    }
    return {
        ticker: saved.get(ticker, {})
        for ticker in configured
        if re.fullmatch(_TICKER, ticker) and (ticker in saved or ticker == ticker.upper())
    }


def _compatible_tickers(source: CardSource, board: dict) -> list[str]:
    """Try the full board, then individual quotes as partial provider results."""

    def accepts(data: dict) -> bool:
        try:
            validate_card_data(source.fields, tuple(source.required), data)
        except CardError:
            return False
        return True

    quotes = board["quotes"]
    if accepts(board):
        return [row["symbol"] for row in quotes]
    return [row["symbol"] for row in quotes if accepts({**board, "quotes": [row]})]


def watch_options(sources: CardSources, path: str) -> tuple[str, dict[str, list[str]]]:
    """List selectable tickers from the saved source arguments, without a refresh."""
    try:
        envelope, revision = sources.watch_target(path)
    except OSError as exc:
        raise ValueError("Cannot open the saved card in this profile's Files") from exc
    options = {}
    for name, source in sources_from(envelope.message.data).items():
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
            saved = source.target_data(envelope.message.data)
            tickers = _exact_tickers(symbols, saved.get("quotes", []))
            if not tickers:
                continue
            board = example_board(tickers, args.get("title", ""), saved)
            compatible = _compatible_tickers(source, board)
        except ValueError, OverflowError:
            continue
        if compatible:
            options[name] = compatible
    return revision, options


class PriceSample(BaseModel):
    """The unrounded observation and condition result from one successful Run."""

    model_config = ConfigDict(strict=True, frozen=True)
    price: int | FiniteFloat
    matched: bool


class PriceWatch(BaseModel):
    """One exact symbol and currency on one source in a Profile's saved card."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str = Field(min_length=1, max_length=4096)
    source_id: str = Field(default="root", min_length=1, max_length=200)
    symbol: str = Field(pattern=_TICKER)
    currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    comparison: Literal["<", "<=", "==", ">=", ">"]
    threshold: StrictInt | StrictFloat

    @property
    def label(self) -> str:
        return f"{self.symbol} {self.comparison} {self.threshold} {self.currency}"

    def bind(self, sources: CardSources, selected_revision: str | None) -> "BoundPriceWatch":
        """Pin the saved file revision; never follow a rename or a replacement."""
        limit = sys.float_info.max
        if not -limit <= self.threshold <= limit or float(self.threshold) != self.threshold:
            raise ValueError("Use a finite threshold that the browser can represent exactly")
        revision, options = watch_options(sources, self.path)
        if selected_revision is not None and revision != selected_revision:
            raise ValueError("Saved card changed; select it again before saving")
        if self.source_id not in options:
            raise ValueError("Select a saved card with a configured get_quotes source")
        if self.symbol not in options[self.source_id]:
            raise ValueError(f"{self.symbol} is not in this source's configured symbols")
        return BoundPriceWatch(rule=self, revision=revision)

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
        return PriceSample(
            price=price, matched=_COMPARISONS[self.comparison](price, self.threshold)
        )


class BoundPriceWatch(BaseModel):
    model_config = ConfigDict(frozen=True)
    rule: PriceWatch
    revision: str = Field(min_length=1)

    async def check(self, sources: CardSources) -> PriceSample:
        data = await sources.refresh_saved(self.rule.source_id, self.rule.path, self.revision)
        return self.rule.observe(data.get("quotes", []))
