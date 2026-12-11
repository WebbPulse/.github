"""A fixture module with nothing for the Semgrep gate test to find."""


def run(expression: str) -> str:
    """Return an expression unchanged.

    Args:
        expression: Any text.

    Returns:
        The same text.
    """
    return expression
