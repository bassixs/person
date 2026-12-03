"""Conservative RUB pricing for an audited provider tariff envelope."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, localcontext


@dataclass(frozen=True)
class VerifiedTariff:
    """All limits and rates must be guaranteed by the tariff evidence.

    The input cap covers provider framing and all inputs in the physical request.
    The output cap must include every billable output token, including hidden ones.
    Fixed charges include any other documented charges, tax and conversion bounds.
    """

    provider: str
    endpoint: str
    model: str
    version: str
    evidence_ref: str
    max_input_tokens: int
    max_output_tokens: int
    input_rub_per_million: Decimal
    output_rub_per_million: Decimal
    fixed_rub: Decimal


def upper_price(
    tariff: VerifiedTariff | None,
    *,
    provider: str,
    endpoint: str,
    model: str,
    requested_output_tokens: int | None,
) -> Decimal | None:
    """Unknown or mismatched evidence cannot produce a sendable quote."""
    if tariff is None or (provider, endpoint, model) != (
        tariff.provider,
        tariff.endpoint,
        tariff.model,
    ):
        return None
    if not tariff.version.strip() or not tariff.evidence_ref.strip():
        return None
    if any(
        type(count) is not int or not 0 <= count <= 2**31 - 1
        for count in (tariff.max_input_tokens, tariff.max_output_tokens)
    ):
        return None
    if requested_output_tokens is not None and (
        type(requested_output_tokens) is not int
        or not 0 < requested_output_tokens <= tariff.max_output_tokens
    ):
        return None
    rates = (tariff.input_rub_per_million, tariff.output_rub_per_million, tariff.fixed_rub)
    if any(
        not isinstance(rate, Decimal)
        or not rate.is_finite()
        or not 0 <= rate < 10**13
        or len(rate.as_tuple().digits) > 40
        or int(rate.as_tuple().exponent) < -30
        for rate in rates
    ):
        return None
    with localcontext() as decimal_context:
        decimal_context.prec = 64
        result = tariff.fixed_rub + (
            tariff.max_input_tokens * tariff.input_rub_per_million
            + tariff.max_output_tokens * tariff.output_rub_per_million
        ) / Decimal(1_000_000)
        # Match the ledger scale without understating a positive reservation.
        rounded = result.quantize(Decimal("0.000000000001"), rounding=ROUND_CEILING)
    return rounded if rounded < 10**13 else None
