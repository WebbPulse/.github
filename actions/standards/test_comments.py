"""The per-language comment tokenizers the `comment` rule relies on."""

from __future__ import annotations

import sys
from pathlib import Path, PurePosixPath

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from comments import Language, find_comments, language_of


def bodies(language: Language, text: str) -> list[tuple[int, str, bool]]:
    """Find the comments in a snippet.

    Args:
        language: The snippet's language.
        text: The snippet.

    Returns:
        Each comment's first line, body and doc flag.

    """
    return [
        (comment.start, comment.body.strip(), comment.doc)
        for comment in find_comments(language, text)
    ]


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        ("app/main.py", "", "python"),
        ("web/src/a.tsx", "", "javascript"),
        ("cmd/main.go", "", "go"),
        ("infra/main.tf", "", "hcl"),
        ("scripts/run.sh", "", "shell"),
        ("scripts/deploy", "#!/usr/bin/env bash\n", "shell"),
        (".github/workflows/ci.yml", "", "yaml"),
        ("notes.txt", "", None),
        ("scripts/tool", "#!/usr/bin/env python3\n", None),
    ],
)
def test_language_of(path: str, text: str, expected: Language | None) -> None:
    """Languages come from the suffix, or from a shell shebang.

    Args:
        path: The file.
        text: Its contents.
        expected: The language.

    """
    assert language_of(PurePosixPath(path), text) == expected


def test_python_strings_and_docstrings_are_not_comments() -> None:
    """Python `#` inside strings is skipped, and docstrings are not comments."""
    text = '"""Doc."""\nURL = "a#b"\nX = 1  # real\n'
    assert bodies("python", text) == [(3, "real", False)]


def test_javascript_regex_template_and_tsdoc() -> None:
    """Regexes and template text hide `//`; TSDoc blocks are doc comments."""
    text = (
        "/** Doc. */\n"
        "const r = /\\/\\//g;\n"
        "const t = `a // b ${c} // d`;\n"
        "/* block */\n"
    )
    assert bodies("javascript", text) == [(1, "Doc.", True), (4, "block", False)]


def test_javascript_division_is_not_a_regex() -> None:
    """A slash after an operand is division, so a following `//` is a comment."""
    assert bodies("javascript", "const x = a / b / c; // real\n") == [
        (1, "real", False)
    ]


def test_go_doc_comments() -> None:
    """A comment group directly above a declaration is a Go doc comment."""
    text = "// Package main runs.\npackage main\n\nfunc f() {\n\t// inside\n}\n"
    assert bodies("go", text) == [(1, "Package main runs.", True), (5, "inside", False)]


def test_hcl_strings_and_heredocs() -> None:
    """HCL `#` inside strings, interpolations and heredocs is not a comment."""
    text = 'a = "x#${"y#"}"\nb = <<EOT\n# not\nEOT\n// real\n'
    assert bodies("hcl", text) == [(5, "real", False)]


def test_shell_quotes_parameter_length_and_heredocs() -> None:
    """Shell `#` in quotes, `${#x}`, `$#`, mid-word and heredoc bodies is skipped."""
    text = (
        "#!/bin/sh\n"
        "echo \"a#b\" 'c#d' ${#x} $# a#b\n"
        "cat <<EOF\n# body\nEOF\n"
        "echo ok # real\n"
    )
    assert bodies("shell", text) == [(6, "real", False)]


def test_yaml_quoted_scalars_and_block_scalars() -> None:
    """YAML `#` in quoted scalars and block scalar bodies is not a comment."""
    text = "a: 'x # y'\nb: \"x # y\"\nc: |\n  # shell\n  echo\nd: e # real\n"
    assert bodies("yaml", text) == [(6, "real", False)]
