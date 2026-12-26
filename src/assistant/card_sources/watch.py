"""Threshold rules for saved MarketBoard sources."""

import math
import operator
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictFloat, StrictInt

from assistant.card_sources.schema import bind_arguments, sources_from
from assistant.cards.bundled.marketboard import requested_symbols

if TYPE_CHECKING:
    from assistant.card_sources.service import CardSources

_TICKER = r"^[A-Za-z0-9.^=_-]{1,40}$"
_COMPARISONS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    ">=": operator.ge,
    ">": operator.gt,
}


def watch_options(sources: CardSources, path: str) -> tuple[str, dict[str, list[str]]]:
    """List selectable tickers from the saved source arguments, without a refresh."""
    try:
        envelope, revision = sources.saved_target(path, single_link=True)
    except OSError as exc:
        raise ValueError("Cannot open the saved card in this profile's Files") from exc
    options = {}
    for name, source in sources_from(envelope.message.data).items():
        quotes = source.fields.get("quotes")
        if (
            source.tool != "get_quotes"
            or not isinstance(quotes, dict)
            or quotes.get("type") != "array"
        ):
            continue
        args = bind_arguments(source.args, source.parameters)
        if not isinstance(args, dict) or args.keys() - {"symbols", "title"}:
            continue
        symbols = args.get("symbols")
        if isinstance(symbols, str):
            tickers = [s for s in requested_symbols(symbols) if re.fullmatch(_TICKER, s)]
            if tickers:
                options[name] = list(dict.fromkeys(tickers))
    return revision, options


class PriceSample(BaseModel):
    """The unrounded observation and condition result from one successful Run."""

    price: int | FiniteFloat
    matched: bool


class PriceWatch(BaseModel):
    """One exact symbol and currency on one source in a Profile's saved card."""

    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1024)
    source_id: str = Field(default="root", min_length=1, max_length=200)
    symbol: str = Field(pattern=_TICKER)
    currency: str = Field(pattern=r"^[A-Za-z]{3}$")
    comparison: Literal["<", "<=", "==", ">=", ">"]
    threshold: StrictInt | StrictFloat

    @property
    def label(self) -> str:
        return f"{self.symbol} {self.comparison} {self.threshold} {self.currency}"

    def bind(self, sources: CardSources, selected_revision: str | None) -> str:
        """Pin the saved file revision; never follow a rename or a replacement."""
        if isinstance(self.threshold, float) and not math.isfinite(self.threshold):
            raise ValueError("The threshold must be a finite number")
        revision, options = watch_options(sources, self.path)
        if selected_revision is not None and revision != selected_revision:
            raise ValueError("Saved card changed; select it again before saving")
        if self.source_id not in options:
            raise ValueError("Select a saved card with a configured get_quotes source")
        if self.symbol not in options[self.source_id]:
            raise ValueError(f"{self.symbol} is not in this source's configured symbols")
        return revision

    async def check(self, sources: CardSources, revision: str) -> PriceSample:
        result = await sources.refresh(self.source_id, path=self.path, expected_revision=revision)
        event = result["events"][0]["data"]
        if result["status"] != "updated":
            raise ValueError(event["error"] or "Price refresh failed")
        data = event["data"]
        source = sources_from(data)[self.source_id]
        if source.path:
            key = source.path.removeprefix("/_cards/").replace("~1", "/").replace("~0", "~")
            data = data["_cards"][key]
        matches = [
            q
            for q in data.get("quotes", [])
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
