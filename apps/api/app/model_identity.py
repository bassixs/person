"""Pinned provider response identities allowed at the paid-step boundary."""


def matches_requested_model(
    requested: str | None, actual: object, provider: str, endpoint: object
) -> bool:
    return requested == actual or (provider, endpoint, requested, actual) == (
        "api.aitunnel.ru",
        "/v1/decisions",
        "pplx-decider-v1.2",
        "pplx-decider-v1.2-20261016",
    )
