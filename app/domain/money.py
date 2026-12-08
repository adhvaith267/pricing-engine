"""Integer minor-unit (cents) arithmetic. No floats anywhere in the pricing path."""

from __future__ import annotations

from collections.abc import Sequence


def percent_of(amount_cents: int, bps: int) -> int:
    """Return ``floor(amount_cents * bps / 10_000)`` using integer math only."""
    return amount_cents * bps // 10_000


def allocate_largest_remainder(total: int, weights: Sequence[int]) -> list[int]:
    """Spread ``total`` cents over ``weights`` with the Largest Remainder Method.

    * share_i = floor(total * w_i / sum(w))
    * the leftover ``total - sum(shares)`` cents go one each to the entries with the
      largest fractional remainder; ties are broken toward the highest index.

    Guarantees ``sum(result) == total`` and ``0 <= result[i] <= weights[i]``.
    Example: ``allocate_largest_remainder(1000, [1000, 1000, 1000]) == [333, 333, 334]``.
    """
    if total < 0:
        raise ValueError("total must be non-negative")
    if any(w < 0 for w in weights):
        raise ValueError("weights must be non-negative")
    n = len(weights)
    weight_sum = sum(weights)
    if total > weight_sum:
        raise ValueError("total exceeds the eligible subtotal")
    if total == 0 or n == 0:
        return [0] * n

    shares: list[int] = []
    remainders: list[int] = []
    for w in weights:
        q, r = divmod(total * w, weight_sum)
        shares.append(q)
        remainders.append(r)
    leftover = total - sum(shares)
    # Entries with a positive remainder always outnumber the leftover cents, so a
    # share can never exceed its weight.
    order = sorted(range(n), key=lambda i: (remainders[i], i), reverse=True)
    for i in order[:leftover]:
        shares[i] += 1
    return shares


def split_evenly(total: int, parts: int) -> list[int]:
    """Split ``total`` cents over ``parts`` equal units; the extra cents go to the last units.

    Same tie-breaking as the largest-remainder allocator with equal weights.
    """
    if total < 0 or parts < 1:
        raise ValueError("total must be >= 0 and parts >= 1")
    base, extra = divmod(total, parts)
    return [base] * (parts - extra) + [base + 1] * extra
