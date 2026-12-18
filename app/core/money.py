"""Money is always an integer number of fils (AED 1 = 100 fils). No floats, ever."""

from __future__ import annotations

VAT_BPS = 500  # UAE VAT: 5%


def div_round_half_up(numerator: int, denominator: int) -> int:
    """Integer division rounding halves away from zero (for non-negative inputs: up)."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator < 0:
        return -div_round_half_up(-numerator, denominator)
    return (2 * numerator + denominator) // (2 * denominator)


def vat_on(amount_fils: int, rate_bps: int = VAT_BPS) -> int:
    """VAT charged on a net amount, rounded half up to the fils."""
    return div_round_half_up(amount_fils * rate_bps, 10_000)


def apply_bps(amount_fils: int, bps: int) -> int:
    return div_round_half_up(amount_fils * bps, 10_000)


def allocate(total: int, weights: list[int]) -> list[int]:
    """Split `total` proportionally to `weights` so the parts always add up exactly
    (largest-remainder method). Used to reverse ledger postings on partial refunds."""
    if total < 0:
        raise ValueError("total must be non-negative")
    weight_sum = sum(weights)
    if weight_sum == 0:
        return [total] + [0] * (len(weights) - 1) if weights else []
    raw = [total * weight for weight in weights]
    parts = [value // weight_sum for value in raw]
    remainders = sorted(
        range(len(weights)), key=lambda index: raw[index] % weight_sum, reverse=True
    )
    for index in remainders[: total - sum(parts)]:
        parts[index] += 1
    return parts


def aed(fils: int) -> str:
    """Human-readable amount for logs and explanations, e.g. 'AED 1,250'."""
    whole, cents = divmod(abs(fils), 100)
    sign = "-" if fils < 0 else ""
    return f"{sign}AED {whole:,}" + (f".{cents:02d}" if cents else "")
