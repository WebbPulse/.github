"""Tests for the visual review action's comparison."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))

import visual_review

HEAD = "a" * 40
BASE = "b" * 40
SIZE = (200, 300)


def record(page: str = "home", viewport: str = "phone", theme: str = "light", **changes: Any) -> dict[str, Any]:
    """One valid `captures.json` record."""
    return {
        "page": page,
        "path": "/w/{slug}",
        "viewport": viewport,
        "width": 390,
        "theme": theme,
        "file": f"{page}--{viewport}--{theme}.png",
        "overflow_px": 0,
        "console_errors": [],
        "error": None,
        **changes,
    }


def write(directory: Path, sha: str, *records: dict[str, Any], box: tuple[int, int, int, int] | None = None) -> Path:
    """A capture directory with a plain image per record, and an optional dark box drawn on each."""
    directory.mkdir(parents=True, exist_ok=True)
    for entry in records:
        if entry["file"] is not None:
            image = Image.new("RGB", SIZE, (255, 255, 255))
            if box:
                image.paste((0, 0, 0), box)
            image.save(directory / f"{entry['page']}--{entry['viewport']}--{entry['theme']}.png")
    document = {"schema": 1, "head_sha": sha, "captures": list(records)}
    (directory / "captures.json").write_text(json.dumps(document), encoding="utf-8")
    return directory


def run(tmp_path: Path, head: Path, base: Path | None) -> tuple[int, Path, Path, Path]:
    """Run the command line, returning its exit code, review directory, comment and step output."""
    review, comment, output = tmp_path / "review", tmp_path / "comment.md", tmp_path / "output"
    arguments = ["--head", str(head), "--output", str(review), "--comment", str(comment)]
    arguments += ["--repository", "WebbPulse/Standupless", "--run-id", "42", "--github-output", str(output)]
    if base:
        arguments += ["--base", str(base)]
    return visual_review.main(arguments), review, comment, output


def test_identical_captures_need_no_attention(tmp_path: Path) -> None:
    """Nothing changed, so only the overview is drawn and no comment is asked for."""
    head, base = write(tmp_path / "head", HEAD, record()), write(tmp_path / "base", BASE, record())

    code, review, comment, output = run(tmp_path, head, base)

    assert code == 0
    assert output.read_text() == "attention=false\n"
    assert (review / "all-phone-1.png").is_file()
    assert not list(review.glob("changed-*.png"))
    assert "0 of 1 images changed, compared with bbbbbbb." in comment.read_text()


def test_a_changed_page_is_drawn_measured_and_named(tmp_path: Path) -> None:
    """A changed image gets its percentage, a sheet, its two other images and a comment row."""
    head = write(tmp_path / "head", HEAD, record(), box=(0, 0, 20, 30))
    base = write(tmp_path / "base", BASE, record())

    code, review, comment, output = run(tmp_path, head, base)

    assert code == 0
    assert output.read_text() == "attention=true\n"
    result = json.loads((review / "manifest.json").read_text())
    assert (result["head_sha"], result["base_sha"]) == (HEAD, BASE)
    assert result["images"][0]["status"] == "changed"
    assert result["images"][0]["diff_percent"] == 1.0
    for kind in ("head", "base", "diff"):
        assert (review / kind / "home--phone--light.png").is_file()
    assert (review / "changed-1.png").is_file()
    body = comment.read_text()
    assert body.startswith(visual_review.MARKER)
    assert "| `home` | changed | 1.0% | phone light |" in body
    assert "webbpulse-gh run download 42 -R WebbPulse/Standupless -n visual-review -D visual-review" in body


def test_a_few_pixels_or_a_faint_shade_are_not_a_change() -> None:
    """Rendering noise stays under both thresholds."""
    before = Image.new("RGB", SIZE, (200, 200, 200))
    speck, faint = before.copy(), Image.new("RGB", SIZE, (210, 200, 200))
    speck.paste((0, 0, 0), (0, 0, 5, 6))

    assert visual_review.changed_mask(before, speck).histogram()[255] == visual_review.MIN_CHANGED_PIXELS
    assert visual_review.changed_mask(before, faint).getbbox() is None


def test_a_taller_page_counts_the_extra_part() -> None:
    """The part only one image has differs whatever its colour."""
    before, after = Image.new("RGB", (100, 100), "white"), Image.new("RGB", (100, 150), "white")

    assert visual_review.changed_mask(before, after).getbbox() == (0, 100, 100, 150)
    assert visual_review.changed_mask(after, before).getbbox() == (0, 100, 100, 150)


def test_new_removed_and_failed_pages_are_told_apart(tmp_path: Path) -> None:
    """Each gets its own status, and a page that is gone keeps the base branch's image."""
    failed = record("board", file=None, error="TimeoutError: <script>")
    head = write(tmp_path / "head", HEAD, record("new-page"), failed)
    base = write(tmp_path / "base", BASE, record("old-page"), record("board"))

    _, review, comment, _ = run(tmp_path, head, base)

    images = json.loads((review / "manifest.json").read_text())["images"]
    assert [(image["page"], image["status"], image["file"]) for image in images] == [
        ("new-page", "new", "head/new-page--phone--light.png"),
        ("board", "failed", None),
        ("old-page", "removed", "base/old-page--phone--light.png"),
    ]
    assert all((review / image["file"]).is_file() for image in images if image["file"])
    assert "- Could not be captured: `board` (phone)" in comment.read_text()
    assert "<script>" not in comment.read_text()


def test_overflow_and_console_errors_are_reported_without_their_text(tmp_path: Path) -> None:
    """A page's own text reaches the manifest only, so it can't inject Markdown or a mention."""
    entry = record(overflow_px=12, console_errors=["@someone [x](http://evil)"])
    head, base = write(tmp_path / "head", HEAD, entry), write(tmp_path / "base", BASE, record())

    _, review, comment, output = run(tmp_path, head, base)

    body = comment.read_text()
    assert output.read_text() == "attention=true\n"
    assert "- Scrolls sideways: `home` (phone)" in body
    assert "- Logged console errors: `home` (phone)" in body
    assert "evil" not in body
    assert "evil" in (review / "manifest.json").read_text()


def test_a_problem_the_base_branch_already_has_is_not_raised_again(tmp_path: Path) -> None:
    """It stays in the manifest, and only a worse one asks for attention."""
    known = record(overflow_px=12, console_errors=["404 /a"])
    base = write(tmp_path / "base", BASE, known)

    _, review, comment, output = run(tmp_path, write(tmp_path / "head", HEAD, known), base)

    assert output.read_text() == "attention=false\n"
    assert "Scrolls sideways" not in comment.read_text()
    assert json.loads((review / "manifest.json").read_text())["images"][0]["overflow_px"] == 12

    worse = record(overflow_px=13, console_errors=["404 /a", "500 /b"])
    _, _, comment, output = run(tmp_path, write(tmp_path / "head", HEAD, worse), base)

    assert output.read_text().endswith("attention=true\n")
    assert "- Scrolls sideways: `home` (phone)\n- Logged console errors: `home` (phone)" in comment.read_text()


@pytest.mark.parametrize("broken", [False, True])
def test_a_missing_or_broken_baseline_still_gives_a_review(tmp_path: Path, broken: bool) -> None:
    """The first pull request, or one against a bad baseline, gets its images with nothing compared."""
    head, base = write(tmp_path / "head", HEAD, record()), tmp_path / "base"
    if broken:
        write(base, "not-a-commit", record())

    code, review, comment, _ = run(tmp_path, head, base)

    assert code == 0
    assert "no captures of the base branch yet" in comment.read_text()
    assert json.loads((review / "manifest.json").read_text())["base_sha"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"page": "../../etc"},
        {"page": "home\n| x |"},
        {"viewport": "`phone`"},
        {"theme": ""},
        {"file": "/etc/passwd"},
        {"file": "other.png"},
        {"overflow_px": "1"},
        {"overflow_px": True},
        {"console_errors": "one"},
        {"path": None},
    ],
)
def test_an_unsafe_record_is_refused(tmp_path: Path, changes: dict[str, Any]) -> None:
    """Names and files that could reach a path or the comment are refused."""
    head = write(tmp_path / "head", HEAD, record())
    document = {"schema": 1, "head_sha": HEAD, "captures": [record(**changes)]}
    (head / "captures.json").write_text(json.dumps(document), encoding="utf-8")

    assert run(tmp_path, head, None)[0] == 1


def test_a_link_out_of_the_directory_is_refused(tmp_path: Path) -> None:
    """A symbolic link could point at any file on the runner."""
    head = write(tmp_path / "head", HEAD, record())
    image = head / "home--phone--light.png"
    image.rename(tmp_path / "outside.png")
    image.symlink_to(tmp_path / "outside.png")

    assert run(tmp_path, head, None)[0] == 1


@pytest.mark.parametrize(
    "document",
    ["[]", "nonsense", '{"schema": 2}', json.dumps({"schema": 1, "head_sha": HEAD, "captures": [{}] * 401})],
)
def test_a_malformed_document_is_refused(tmp_path: Path, document: str) -> None:
    """Only the known schema, within its size limit, is read."""
    (tmp_path / "captures.json").write_text(document, encoding="utf-8")

    with pytest.raises(visual_review.VisualReviewError):
        visual_review.load_captures(tmp_path)


def test_only_a_png_of_a_bounded_size_is_decoded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another format, a truncated file and an oversized image are all refused."""
    bitmap, truncated, large = tmp_path / "a.png", tmp_path / "b.png", tmp_path / "c.png"
    Image.new("RGB", SIZE).save(bitmap, format="BMP")
    Image.new("RGB", SIZE).save(large)
    truncated.write_bytes(large.read_bytes()[:60])
    monkeypatch.setattr(visual_review, "MAX_PIXELS", 100)

    for path in (bitmap, truncated, large):
        with pytest.raises(visual_review.VisualReviewError):
            visual_review.open_image(path)


@pytest.mark.parametrize("arguments", [("--repository", "x;y"), ("--run-id", "1 && ls")])
def test_malformed_arguments_are_refused(tmp_path: Path, arguments: tuple[str, str]) -> None:
    """The repository and the run go into a command the comment asks an agent to run."""
    head = write(tmp_path / "head", HEAD, record())
    options = {"--repository": "a/b", "--run-id": "1"} | dict([arguments])
    command = ["--head", str(head), "--output", str(tmp_path / "out"), "--comment", str(tmp_path / "comment")]

    assert visual_review.main([*command, *(part for pair in options.items() for part in pair)]) == 1


def test_a_change_far_down_a_page_is_in_view() -> None:
    """The panel starts near the first difference rather than at the top of the page."""
    mask = Image.new("L", (390, 3000), 0)
    assert visual_review._first_difference(mask, 390) == 0
    mask.paste(255, (0, 2000, 50, 2050))
    assert 1500 < visual_review._first_difference(mask, 390) < 2000


def test_the_overview_stays_legible() -> None:
    """Wide pages get wider thumbnails cut at one screen, and many pages spread over several sheets."""
    phones = visual_review.overview([("phone", Image.new("RGB", (390, 3000)))] * 6)
    desktops = visual_review.overview(
        [("short", Image.new("RGB", (1440, 900))), ("long", Image.new("RGB", (1440, 3000)))] * 9
    )

    assert [sheet.width for sheet in phones] == [10 + 6 * (230 + 10)]
    assert [sheet.width for sheet in desktops] == [10 + 3 * (470 + 10)] * 2
    assert all(sheet.height < 1800 for sheet in desktops)


@pytest.mark.parametrize("one_page", [False, True])
def test_the_largest_review_still_fits_in_a_comment(one_page: bool) -> None:
    """GitHub refuses a comment over 65,536 characters."""
    names = [f"{'x' * 60}{index:04d}" for index in range(visual_review.MAX_CAPTURES)]
    compared = [
        visual_review.Comparison(
            capture=visual_review.Capture(
                page=names[0] if one_page else name,
                viewport=name,
                theme="light",
                path="/",
                image=None,
                overflow_px=1,
                console_errors=("404",),
                error=None,
            ),
            status="changed" if index % 2 else "failed",
            overflows=True,
            logs_errors=True,
        )
        for index, name in enumerate(names)
    ]

    body = visual_review.comment(compared, HEAD, BASE, "WebbPulse/Standupless", "1")

    assert len(body) < 65_536
    assert " more" in body


def test_a_long_thin_image_is_refused(tmp_path: Path) -> None:
    """Two of them, one on its side, would need a canvas too large for the runner."""
    path = tmp_path / "thin.png"
    Image.new("RGB", (1, visual_review.MAX_SIDE + 1)).save(path)
    with pytest.raises(visual_review.VisualReviewError, match="too many pixels"):
        visual_review.open_image(path)


def test_a_linked_or_very_large_document_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pull request's own code wrote it."""
    directory = write(tmp_path / "head", HEAD, record())
    document = directory / visual_review.CAPTURES_FILE
    monkeypatch.setattr(visual_review, "MAX_DOCUMENT_BYTES", document.stat().st_size - 1)
    with pytest.raises(visual_review.VisualReviewError, match="must be a file"):
        visual_review.load_captures(directory)
    monkeypatch.undo()
    document.rename(tmp_path / "elsewhere.json")
    document.symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(visual_review.VisualReviewError, match="must be a file"):
        visual_review.load_captures(directory)
