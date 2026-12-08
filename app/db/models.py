"""SQLAlchemy 2.0 models. Rulesets and quotes are immutable once written."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class RuleSetVersion(Base):
    __tablename__ = "ruleset_versions"

    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    rules_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    # Monotonic publish counter: replicas only swap to a strictly newer activation, so a delayed
    # pub/sub message can never roll a replica back.
    activation_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # At most one active version, enforced by the database.
        Index("uq_one_active_ruleset", "is_active", unique=True, postgresql_where=text("is_active")),
    )


class Quote(Base):
    __tablename__ = "quotes"

    quote_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ruleset_version: Mapped[int] = mapped_column(ForeignKey("ruleset_versions.version"), index=True)
    customer_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    cart_snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    customer_context_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    final_total_cents: Mapped[int] = mapped_column(BigInteger)
    parent_quote_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class Order(Base):
    __tablename__ = "orders"

    order_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    quote_id: Mapped[str] = mapped_column(ForeignKey("quotes.quote_id"))
    original_quote_id: Mapped[str] = mapped_column(String(64))
    customer_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="placed")  # placed | cancelled
    repriced: Mapped[bool] = mapped_column(Boolean, default=False)
    final_total_cents: Mapped[int] = mapped_column(BigInteger)
    returned_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)  # line_id -> units returned
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RedemptionClaim(Base):
    __tablename__ = "redemption_claims"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(String(128))
    rule_id: Mapped[str] = mapped_column(String(128))
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"))
    redeemed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("order_id", "rule_id", name="uq_claim_order_rule"),
        Index("ix_claim_lookup", "customer_id", "rule_id", "redeemed_at"),
    )


class CustomerVisit(Base):
    __tablename__ = "customer_visits"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(String(128))
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), unique=True)
    visited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)

    __table_args__ = (Index("ix_visit_lookup", "customer_id", "visited_at"),)
