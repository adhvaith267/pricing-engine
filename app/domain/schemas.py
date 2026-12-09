"""Strict Pydantic models for rules, carts, quotes and traces.

All money is an ``int`` number of minor units (cents); booleans and floats are rejected.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Cents = Annotated[int, Field(strict=True, ge=0)]
PositiveCents = Annotated[int, Field(strict=True, ge=1)]
Bps = Annotated[int, Field(strict=True, ge=1, le=10_000)]
Qty = Annotated[int, Field(strict=True, ge=1, le=10_000)]
Ident = Annotated[str, Field(min_length=1, max_length=128)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- rules


class _RuleBase(_Model):
    id: Ident
    name: str = ""
    priority: int = Field(default=0, strict=True)
    exclusivity_group: Ident | None = None
    # Unit-level: a stackable rule consumes no units and adds to a unit's other discounts.
    # Order-level: stackable order rules may be combined; non-stackable ones are mutually exclusive.
    stackable: bool = False
    once_per_30_days: bool = False


class ItemPercent(_RuleBase):
    type: Literal["ITEM_PERCENT"]
    target_skus: tuple[Ident, ...] = Field(min_length=1)
    percent_bps: Bps


class ItemFixed(_RuleBase):
    type: Literal["ITEM_FIXED"]
    target_skus: tuple[Ident, ...] = Field(min_length=1)
    amount_cents: PositiveCents


class CategoryPercent(_RuleBase):
    type: Literal["CATEGORY_PERCENT"]
    target_categories: tuple[Ident, ...] = Field(min_length=1)
    percent_bps: Bps


class CategoryFixed(_RuleBase):
    type: Literal["CATEGORY_FIXED"]
    target_categories: tuple[Ident, ...] = Field(min_length=1)
    amount_cents: PositiveCents


class BuyXGetY(_RuleBase):
    type: Literal["BUY_X_GET_Y"]
    buy_skus: tuple[Ident, ...] = ()
    buy_categories: tuple[Ident, ...] = ()
    buy_qty: Qty
    get_skus: tuple[Ident, ...] = ()
    get_categories: tuple[Ident, ...] = ()
    get_qty: Qty
    discount_percent_bps: Bps = 10_000

    @model_validator(mode="after")
    def _check_sets(self) -> BuyXGetY:
        if not (self.buy_skus or self.buy_categories):
            raise ValueError("BUY_X_GET_Y needs buy_skus or buy_categories")
        if not (self.get_skus or self.get_categories):
            raise ValueError("BUY_X_GET_Y needs get_skus or get_categories")
        return self


class BundlePrice(_RuleBase):
    type: Literal["BUNDLE_PRICE"]
    required_items: dict[Ident, Qty] = Field(min_length=1)
    bundle_price_cents: Cents


def _exactly_one_discount(cents: int | None, bps: int | None) -> None:
    if (cents is None) == (bps is None):
        raise ValueError("exactly one of discount_cents / percent_bps is required")


class OrderThreshold(_RuleBase):
    type: Literal["ORDER_THRESHOLD"]
    min_spend_cents: Cents
    discount_cents: PositiveCents | None = None
    percent_bps: Bps | None = None

    @model_validator(mode="after")
    def _check(self) -> OrderThreshold:
        _exactly_one_discount(self.discount_cents, self.percent_bps)
        return self


class NthVisitInMonth(_RuleBase):
    type: Literal["NTH_VISIT_IN_MONTH"]
    nth_visit: Qty
    discount_cents: PositiveCents | None = None
    percent_bps: Bps | None = None

    @model_validator(mode="after")
    def _check(self) -> NthVisitInMonth:
        _exactly_one_discount(self.discount_cents, self.percent_bps)
        return self


Rule = Annotated[
    ItemPercent
    | ItemFixed
    | CategoryPercent
    | CategoryFixed
    | BuyXGetY
    | BundlePrice
    | OrderThreshold
    | NthVisitInMonth,
    Field(discriminator="type"),
]


class RuleSetDefinition(_Model):
    name: str = ""
    rules: tuple[Rule, ...] = Field(max_length=5000)

    @model_validator(mode="after")
    def _unique_ids(self) -> RuleSetDefinition:
        seen: set[str] = set()
        for rule in self.rules:
            if rule.id in seen:
                raise ValueError(f"duplicate rule id: {rule.id}")
            seen.add(rule.id)
        return self


# --------------------------------------------------------------------------- cart


class LineItem(_Model):
    line_id: Ident
    sku: Ident
    category: str = ""
    unit_price_cents: Cents
    quantity: Qty


class CustomerContext(_Model):
    customer_id: Ident | None = None
    # Optional override of the visit number within the calendar month (else read from Postgres).
    visit_count: Annotated[int, Field(strict=True, ge=1)] | None = None


class Cart(_Model):
    lines: tuple[LineItem, ...] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _unique_lines(self) -> Cart:
        ids = [line.line_id for line in self.lines]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate line_id in cart")
        return self


class QuoteRequest(_Model):
    lines: tuple[LineItem, ...] = Field(min_length=1, max_length=500)
    customer: CustomerContext = CustomerContext()

    def cart(self) -> Cart:
        return Cart(lines=self.lines)


class PricingContext(_Model):
    """Everything besides the cart and ruleset that influences a price. Persisted with each quote."""

    customer_id: str | None = None
    visit_count: int | None = None
    redeemed_rule_ids: tuple[str, ...] = ()
    # "db" when the engine counted the visits itself. Redeem then recounts them under a lock, so two
    # concurrent orders can't both be "the 3rd visit". "client" means the caller supplied the count
    # (e.g. from a loyalty system) and it is trusted as given. None on quotes made before this field.
    visit_count_source: Literal["db", "client"] | None = None


# --------------------------------------------------------------------------- results


class QuoteLine(_Model):
    line_id: str
    sku: str
    category: str
    unit_price_cents: int
    quantity: int
    subtotal_cents: int
    allocated_discount_cents: int
    net_paid_cents: int


class AppliedRule(_Model):
    rule_id: str
    rule_type: str
    saving_cents: int
    unit_ids: tuple[str, ...] = ()
    line_allocations: dict[str, int] = Field(default_factory=dict)


class RejectedRule(_Model):
    rule_id: str
    reason: str


class SearchStats(_Model):
    nodes_explored: int
    budget_exhausted: bool


class Trace(_Model):
    applied: tuple[AppliedRule, ...]
    rejected: tuple[RejectedRule, ...]
    search: SearchStats


class PriceResult(_Model):
    ruleset_version: int
    subtotal_cents: int
    discount_cents: int
    final_total_cents: int
    lines: tuple[QuoteLine, ...]
    trace: Trace


class QuoteResponse(PriceResult):
    quote_id: str
