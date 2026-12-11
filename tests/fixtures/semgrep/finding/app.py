"""A fixture module that calls eval, the finding the Semgrep gate test expects."""


def run(expression: str) -> object:
    """Evaluate an expression.

    Args:
        expression: Python source to evaluate.

    Returns:
        The value of the expression.
    """
    return eval(expression)
