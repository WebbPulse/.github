"""A package with one function whose branches two test shards split between them."""


def sign(number: int) -> str:
    """Name the sign of a number.

    Args:
        number: The number to classify.

    Returns:
        `negative`, `zero` or `positive`.
    """
    if number < 0:
        return "negative"
    if number == 0:
        return "zero"
    return "positive"


def unused() -> str:
    """Return a constant that no shard calls, so the suite stays below full coverage.

    Returns:
        A fixed string.
    """
    return "unused"
