"""Compare a pull request's page captures with the base branch's, for an agent to review.

`webbpulse.e2e.visual` writes a directory of images and a `captures.json`. This reads one such
directory for the pull request and, when there is one, another for the base branch. It writes:

- `manifest.json`: every image with its status, its diff percentage and what the page reported
- `changed-N.png`: before, after and difference, side by side, for each changed image
- `all-<size>-N.png`: every page at one screen size, as small images
- `head/`, `base/` and `diff/`: the full images, with the last two only for what changed

and a comment body that names the changed pages and how to download the rest.

Both directories were made by code under test, so nothing in them is trusted: names must match a
strict pattern before they reach a path or Markdown, files must be PNGs of a bounded size, and a
page's own text, such as a console error, goes in the manifest and never in the comment.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, Literal, TypedDict

from PIL import Image, ImageChops, ImageDraw, ImageFont

Status = Literal["changed", "new", "removed", "unchanged", "failed"]

CAPTURES_FILE: Final = "captures.json"
MANIFEST_FILE: Final = "manifest.json"
MARKER: Final = "<!-- webbpulse-visual-review -->"
"""Finds this workflow's own comment, so it is updated rather than repeated."""

SCHEMA_VERSION: Final = 1
MAX_CAPTURES: Final = 400
MAX_PIXELS: Final = 20_000_000
MAX_SIDE: Final = 6_000
"""The longest side of an image, which also bounds the canvas two images are compared on."""

MAX_FILE_BYTES: Final = 20_000_000
MAX_DOCUMENT_BYTES: Final = 2_000_000
"""The largest `captures.json` that is read."""

CHANNEL_TOLERANCE: Final = 16
"""How far a colour channel may move before the pixel counts as different."""

MIN_CHANGED_PIXELS: Final = 30
"""How many pixels must differ before the image counts as changed."""

MAX_COMMENT_ROWS: Final = 40
MAX_PROBLEM_PAGES: Final = 10
MAX_COMMENT_SIZES: Final = 6
"""How many sizes the comment names for one page. These limits keep it under GitHub's own."""

ROWS_PER_SHEET: Final = 4
PANEL: Final = (520, 620)
OVERVIEW_WIDTH: Final = 1440
OVERVIEW_HEIGHT: Final = 1500
THUMBNAIL_WIDTHS: Final = (230, 470)
"""The narrowest and widest small image, so a desktop page stays legible."""

LABEL_HEIGHT: Final = 22
GAP: Final = 10
BACKGROUND: Final = (236, 238, 241)
INK: Final = (20, 22, 26)

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SHA = re.compile(r"[0-9a-f]{40}")
_RUN_ID = re.compile(r"[0-9]{1,20}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class VisualReviewError(Exception):
    """A capture directory or an argument is not what this tool accepts."""


class ManifestImage(TypedDict):
    """One image in `manifest.json`."""

    page: str
    path: str
    viewport: str
    theme: str
    status: Status
    diff_percent: float
    file: str | None
    overflow_px: int
    console_errors: list[str]
    error: str | None


class Manifest(TypedDict):
    """The whole of `manifest.json`."""

    schema: int
    head_sha: str
    base_sha: str | None
    images: list[ManifestImage]


@dataclass(frozen=True)
class Capture:
    """One validated record from `captures.json`.

    Attributes:
        page: The page's name.
        path: The route template.
        viewport: The screen size's name.
        theme: `light` or `dark`.
        image: The image file, or None when the page could not be captured.
        overflow_px: How far the page scrolls sideways.
        console_errors: What the browser logged.
        error: Why there is no image.
    """

    page: str
    path: str
    viewport: str
    theme: str
    image: Path | None
    overflow_px: int
    console_errors: tuple[str, ...]
    error: str | None

    @property
    def key(self) -> tuple[str, str, str]:
        """What identifies the same image in two runs."""
        return (self.page, self.viewport, self.theme)

    @property
    def file(self) -> str:
        """The image's file name, built from validated names."""
        return f"{self.page}--{self.viewport}--{self.theme}.png"


@dataclass(frozen=True)
class CaptureSet:
    """One run's captures.

    Attributes:
        sha: The commit they show.
        captures: The records by key, in the order they were taken.
    """

    sha: str
    captures: dict[tuple[str, str, str], Capture]


@dataclass(frozen=True)
class Comparison:
    """One image's verdict.

    Attributes:
        capture: The record, from the base branch when the page is gone.
        status: The verdict.
        diff_percent: How much of the image differs.
        before: The base branch's image, when there is one.
        overflows: Whether it scrolls sideways further than on the base branch.
        logs_errors: Whether it logs more console errors than on the base branch.
    """

    capture: Capture
    status: Status
    diff_percent: float = 0.0
    before: Path | None = None
    overflows: bool = False
    logs_errors: bool = False


@dataclass
class PageSummary:
    """What the comment says about one page."""

    statuses: set[Status] = field(default_factory=set)
    variants: list[str] = field(default_factory=list)
    largest: float = 0.0


def _text(record: dict[str, object], key: str, limit: int) -> str:
    """A string field cut to a length, or an error naming the field."""
    value = record.get(key)
    if not isinstance(value, str):
        msg = f"{CAPTURES_FILE}: {key} must be text"
        raise VisualReviewError(msg)
    return value[:limit]


def _name(record: dict[str, object], key: str) -> str:
    """A field that reaches a file name and Markdown, so only safe names pass."""
    value = _text(record, key, 60)
    if not _NAME.fullmatch(value):
        msg = f"{CAPTURES_FILE}: {key} is not a valid name"
        raise VisualReviewError(msg)
    return value


def _capture(record: object, directory: Path) -> Capture:
    """Validate one record.

    Args:
        record: The decoded record.
        directory: The directory the images are in.

    Returns:
        The capture.

    Raises:
        VisualReviewError: A field is missing or unsafe, or the image is not there.
    """
    if not isinstance(record, dict):
        msg = f"{CAPTURES_FILE}: a capture must be an object"
        raise VisualReviewError(msg)
    overflow = record.get("overflow_px")
    errors = record.get("console_errors")
    if not isinstance(overflow, int) or isinstance(overflow, bool) or not isinstance(errors, list):
        msg = f"{CAPTURES_FILE}: overflow_px must be a number and console_errors a list"
        raise VisualReviewError(msg)
    capture = Capture(
        page=_name(record, "page"),
        path=_text(record, "path", 200),
        viewport=_name(record, "viewport"),
        theme=_name(record, "theme"),
        image=None,
        overflow_px=min(max(overflow, 0), 100_000),
        console_errors=tuple(str(error)[:300] for error in errors[:5]),
        error=_text(record, "error", 300) if record.get("error") is not None else None,
    )
    if record.get("file") is None:
        return capture
    image = directory / capture.file
    if record["file"] != capture.file or image.is_symlink() or not image.is_file():
        msg = f"{CAPTURES_FILE}: the image for {capture.file} is missing or misnamed"
        raise VisualReviewError(msg)
    return Capture(**{**capture.__dict__, "image": image})


def load_captures(directory: Path) -> CaptureSet:
    """Read and validate one run's captures.

    Args:
        directory: The directory `webbpulse.e2e.visual` wrote.

    Returns:
        The captures.

    Raises:
        VisualReviewError: `captures.json` is missing, malformed or too large.
    """
    path = directory / CAPTURES_FILE
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_DOCUMENT_BYTES:
            msg = f"{CAPTURES_FILE} must be a file of at most {MAX_DOCUMENT_BYTES} bytes"
            raise VisualReviewError(msg)
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        msg = f"{CAPTURES_FILE} could not be read"
        raise VisualReviewError(msg) from error
    if not isinstance(document, dict) or document.get("schema") != SCHEMA_VERSION:
        msg = f"{CAPTURES_FILE} is not schema {SCHEMA_VERSION}"
        raise VisualReviewError(msg)
    records = document.get("captures")
    if not isinstance(records, list) or len(records) > MAX_CAPTURES:
        msg = f"{CAPTURES_FILE} must list at most {MAX_CAPTURES} captures"
        raise VisualReviewError(msg)
    sha = document.get("head_sha")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        msg = f"{CAPTURES_FILE}: head_sha is not a commit"
        raise VisualReviewError(msg)
    captures = [_capture(record, directory) for record in records]
    return CaptureSet(sha=sha, captures={capture.key: capture for capture in captures})


def open_image(path: Path) -> Image.Image:
    """Decode one PNG of a bounded size.

    Args:
        path: The file.

    Returns:
        The image, in RGB.

    Raises:
        VisualReviewError: The file is not a PNG or is too large.
    """
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            msg = f"{path.name} is too large"
            raise VisualReviewError(msg)
        with Image.open(path, formats=("PNG",)) as image:
            if max(image.size) > MAX_SIDE or image.width * image.height > MAX_PIXELS:
                msg = f"{path.name} has too many pixels"
                raise VisualReviewError(msg)
            return image.convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        msg = f"{path.name} is not a readable PNG"
        raise VisualReviewError(msg) from error


def changed_mask(before: Image.Image, after: Image.Image) -> Image.Image:
    """Where two images differ by more than the tolerance.

    Images of different heights are compared on the taller one's canvas, so the extra part
    counts as different.

    Args:
        before: The base branch's image.
        after: The pull request's image.

    Returns:
        A black and white image, white where they differ.
    """
    shared = (min(before.width, after.width), min(before.height, after.height))
    box = (0, 0, *shared)
    red, green, blue = ImageChops.difference(before.crop(box), after.crop(box)).split()
    strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = Image.new("L", (max(before.width, after.width), max(before.height, after.height)), 255)
    mask.paste(strongest.point([255 if level > CHANNEL_TOLERANCE else 0 for level in range(256)]), (0, 0))
    return mask


def compare(head: CaptureSet, base: CaptureSet | None) -> list[Comparison]:
    """Decide what changed.

    Args:
        head: The pull request's captures.
        base: The base branch's, or None when there are none yet.

    Returns:
        A verdict for each image, the pull request's first and then any page that is gone.
    """
    known = base.captures if base else {}
    compared: list[Comparison] = []
    for key, capture in head.captures.items():
        previous = known.get(key)
        if capture.image is None:
            compared.append(Comparison(capture, "failed"))
        elif previous is None or previous.image is None:
            compared.append(Comparison(capture, "new"))
        else:
            mask = changed_mask(open_image(previous.image), open_image(capture.image))
            pixels = mask.histogram()[255]
            if pixels > MIN_CHANGED_PIXELS:
                percent = max(0.01, round(100 * pixels / (mask.width * mask.height), 2))
                compared.append(Comparison(capture, "changed", percent, previous.image))
            else:
                compared.append(Comparison(capture, "unchanged", 0.0, previous.image))
    for index, item in enumerate(compared):
        previous = known.get(item.capture.key)
        compared[index] = replace(
            item,
            overflows=item.capture.overflow_px > (previous.overflow_px if previous else 0),
            logs_errors=len(item.capture.console_errors) > (len(previous.console_errors) if previous else 0),
        )
    gone = [capture for key, capture in known.items() if key not in head.captures]
    return compared + [Comparison(capture, "removed", 0.0, capture.image) for capture in gone]


def difference_image(before: Image.Image, after: Image.Image) -> Image.Image:
    """The pull request's image faded, with what changed in red."""
    mask = changed_mask(before, after)
    canvas = Image.new("RGB", mask.size, (255, 255, 255))
    canvas.paste(after, (0, 0))
    faded = Image.blend(canvas, Image.new("RGB", mask.size, (255, 255, 255)), 0.75)
    faded.paste((220, 38, 38), (0, 0), mask)
    return faded


def _panel(image: Image.Image | None, size: tuple[int, int]) -> Image.Image:
    """An image scaled to fit a width and cut at a height, or an empty panel."""
    panel = Image.new("RGB", size, BACKGROUND)
    if image is None:
        return panel
    scale = min(1.0, size[0] / image.width)
    scaled = image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale))), Image.Resampling.LANCZOS
    )
    panel.paste(scaled, (0, 0))
    return panel


def _sheet(rows: Sequence[Sequence[tuple[str, Image.Image]]], size: tuple[int, int]) -> Image.Image:
    """Labelled panels laid out in rows."""
    columns = max(len(row) for row in rows)
    sheet = Image.new(
        "RGB",
        (GAP + columns * (size[0] + GAP), GAP + len(rows) * (size[1] + LABEL_HEIGHT + GAP)),
        (255, 255, 255),
    )
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=14)
    for row_number, row in enumerate(rows):
        top = GAP + row_number * (size[1] + LABEL_HEIGHT + GAP)
        for column, (label, panel) in enumerate(row):
            left = GAP + column * (size[0] + GAP)
            draw.text((left, top + 2), label, fill=INK, font=font)
            sheet.paste(panel, (left, top + LABEL_HEIGHT))
    return sheet


def _chunks[Item](items: Sequence[Item], size: int) -> Iterable[Sequence[Item]]:
    """The items in groups of at most `size`."""
    return (items[start : start + size] for start in range(0, len(items), size))


def _first_difference(mask: Image.Image, width: int) -> int:
    """Where to start a panel so the first difference shows, with some room above it."""
    box = mask.getbbox()
    visible = int(PANEL[1] * max(1.0, width / PANEL[0]))
    return 0 if box is None or box[3] <= visible else max(0, box[1] - visible // 5)


def write_sheets(compared: Sequence[Comparison], output: Path) -> None:
    """Draw the sheets an agent looks at first.

    Args:
        compared: The verdicts.
        output: The directory to write to.
    """
    rows: list[list[tuple[str, Image.Image]]] = []
    for item in compared:
        if item.status != "changed" or item.before is None or item.capture.image is None:
            continue
        before, after = open_image(item.before), open_image(item.capture.image)
        top = _first_difference(changed_mask(before, after), after.width)
        label = f"{item.capture.page} {item.capture.viewport} {item.capture.theme}"
        row = []
        for kind, image in (
            (f"{label}: before", before),
            (f"after ({item.diff_percent}%)", after),
            ("difference", difference_image(before, after)),
        ):
            bottom = max(image.height, top + 1)
            row.append((kind, _panel(image.crop((0, top, image.width, bottom)), PANEL)))
        rows.append(row)
    for number, chunk in enumerate(_chunks(rows, ROWS_PER_SHEET), start=1):
        _sheet(chunk, PANEL).save(output / f"changed-{number}.png", optimize=True)
    for viewport in dict.fromkeys(item.capture.viewport for item in compared):
        shown = [
            (f"{item.capture.page} {item.capture.theme}", open_image(item.capture.image))
            for item in compared
            if item.capture.viewport == viewport and item.capture.image is not None and item.status != "removed"
        ]
        if shown:
            for number, sheet in enumerate(overview(shown), start=1):
                sheet.save(output / f"all-{viewport}-{number}.png", optimize=True)


def overview(images: Sequence[tuple[str, Image.Image]]) -> list[Image.Image]:
    """Every image of one screen size, on as few legible sheets as that takes.

    Args:
        images: Each label and image.

    Returns:
        The sheets, with each image cut at about what the screen shows.
    """
    narrowest, widest = THUMBNAIL_WIDTHS
    width = min(max(max(image.width for _, image in images) // 3, narrowest), widest)
    shortest = min(image.height * width // image.width for _, image in images)
    size = (width, max(1, min(shortest, width * 13 // 10)))
    thumbnails = [(label, _panel(image, size)) for label, image in images]
    rows = list(_chunks(thumbnails, OVERVIEW_WIDTH // width))
    return [_sheet(chunk, size) for chunk in _chunks(rows, max(1, OVERVIEW_HEIGHT // size[1]))]


def write_images(compared: Sequence[Comparison], output: Path) -> None:
    """Copy the full images, with the base branch's and the difference only for what changed.

    Args:
        compared: The verdicts.
        output: The directory to write to.
    """
    for name in ("head", "base", "diff"):
        (output / name).mkdir(parents=True, exist_ok=True)
    for item in compared:
        file = item.capture.file
        if item.status != "removed" and item.capture.image is not None:
            shutil.copyfile(item.capture.image, output / "head" / file)
        if item.status in ("changed", "removed") and item.before is not None:
            shutil.copyfile(item.before, output / "base" / file)
        if item.status == "changed" and item.before is not None and item.capture.image is not None:
            difference_image(open_image(item.before), open_image(item.capture.image)).save(
                output / "diff" / file, optimize=True
            )


def manifest(compared: Sequence[Comparison], head_sha: str, base_sha: str | None) -> Manifest:
    """The machine-readable result.

    Args:
        compared: The verdicts.
        head_sha: The pull request's commit.
        base_sha: The base branch's commit, or None when there was nothing to compare with.

    Returns:
        The manifest.
    """
    return {
        "schema": SCHEMA_VERSION,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "images": [
            {
                "page": item.capture.page,
                "path": item.capture.path,
                "viewport": item.capture.viewport,
                "theme": item.capture.theme,
                "status": item.status,
                "diff_percent": item.diff_percent,
                "file": None
                if item.status == "failed" or (item.status == "removed" and item.before is None)
                else f"{'base' if item.status == 'removed' else 'head'}/{item.capture.file}",
                "overflow_px": item.capture.overflow_px,
                "console_errors": list(item.capture.console_errors),
                "error": item.capture.error,
            }
            for item in compared
        ],
    }


def _first(names: Sequence[str]) -> str:
    """The first few names, and how many were left out."""
    left_out = len(names) - MAX_COMMENT_SIZES
    return ", ".join([*names[:MAX_COMMENT_SIZES], *([f"{left_out} more"] if left_out > 0 else [])])


def _sizes(items: Iterable[Comparison]) -> str:
    """The first pages with the sizes each applies to, as one line of Markdown."""
    pages: dict[str, dict[str, None]] = {}
    for item in items:
        pages.setdefault(item.capture.page, {})[item.capture.viewport] = None
    named = [f"`{page}` ({_first(list(sizes))})" for page, sizes in list(pages.items())[:MAX_PROBLEM_PAGES]]
    if len(pages) > MAX_PROBLEM_PAGES:
        named.append(f"{len(pages) - MAX_PROBLEM_PAGES} more pages")
    return "; ".join(named)


def needs_attention(compared: Sequence[Comparison]) -> bool:
    """Whether a reviewer has anything to look at that the base branch does not already have."""
    return any(item.status != "unchanged" or item.overflows or item.logs_errors for item in compared)


def comment(compared: Sequence[Comparison], head_sha: str, base_sha: str | None, repository: str, run_id: str) -> str:
    """The pull request comment.

    Only validated names, numbers and commits go in it.

    Args:
        compared: The verdicts.
        head_sha: The pull request's commit.
        base_sha: The base branch's commit, or None.
        repository: The repository, as owner/name.
        run_id: The workflow run that holds the artifact.

    Returns:
        Markdown.
    """
    images = [item for item in compared if item.status != "removed"]
    captured = sum(item.status != "failed" for item in images)
    lines = [MARKER, "### Visual review", ""]
    if base_sha is None:
        lines.append(
            f"There are no captures of the base branch yet, so nothing was compared. {captured} images were captured."
        )
    else:
        changed = sum(item.status in ("changed", "new", "removed") for item in compared)
        lines.append(f"{changed} of {captured} images changed, compared with {base_sha[:7]}.")
        pages: dict[str, PageSummary] = {}
        for item in compared:
            if item.status not in ("changed", "new", "removed"):
                continue
            summary = pages.setdefault(item.capture.page, PageSummary())
            summary.statuses.add(item.status)
            summary.variants.append(f"{item.capture.viewport} {item.capture.theme}")
            summary.largest = max(summary.largest, item.diff_percent)
        if pages:
            lines += ["", "| Page | Result | Largest change | Where |", "|---|---|---|---|"]
            lines += [
                f"| `{page}` | {', '.join(sorted(summary.statuses))} | {summary.largest}% "
                f"| {_first(summary.variants)} |"
                for page, summary in list(pages.items())[:MAX_COMMENT_ROWS]
            ]
            if len(pages) > MAX_COMMENT_ROWS:
                lines += ["", f"{len(pages) - MAX_COMMENT_ROWS} more pages are in `{MANIFEST_FILE}`."]
    problems = (
        ("Scrolls sideways", [item for item in images if item.overflows]),
        ("Logged console errors", [item for item in images if item.logs_errors]),
        ("Could not be captured", [item for item in images if item.status == "failed"]),
    )
    found = [f"- {title}: {_sizes(items)}" for title, items in problems if items]
    if found:
        lines += ["", *found]
    sheets = "`changed-*.png` first, then " if any(item.status == "changed" for item in compared) else ""
    lines += [
        "",
        "```",
        f"webbpulse-gh run download {run_id} -R {repository} -n visual-review -D visual-review",
        "```",
        "",
        f"Look at {sheets}`all-*.png`. `{MANIFEST_FILE}` lists every image. This never blocks a merge.",
        "",
        f"Commit {head_sha[:7]}.",
    ]
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    """The command line."""
    parser = argparse.ArgumentParser(description="Compare page captures for a pull request.")
    parser.add_argument("--head", type=Path, required=True, help="The pull request's captures.")
    parser.add_argument("--base", type=Path, help="The base branch's captures, when there are any.")
    parser.add_argument("--output", type=Path, required=True, help="Where the review goes.")
    parser.add_argument("--comment", type=Path, required=True, help="Where the comment body goes.")
    parser.add_argument("--repository", required=True, help="The repository, as owner/name.")
    parser.add_argument("--run-id", required=True, help="The run that will hold the artifact.")
    parser.add_argument("--github-output", type=Path, help="The step's output file.")
    return parser


def main(arguments: Sequence[str] | None = None) -> int:
    """Compare the captures and write the review.

    Args:
        arguments: The command line, `sys.argv` when None.

    Returns:
        The exit code.
    """
    options = _parser().parse_args(arguments)
    try:
        if not _REPOSITORY.fullmatch(options.repository) or not _RUN_ID.fullmatch(options.run_id):
            msg = "the repository or the run id is malformed"
            raise VisualReviewError(msg)
        head = load_captures(options.head)
        base = None
        if options.base is not None and options.base.is_dir():
            try:
                base = load_captures(options.base)
            except VisualReviewError as error:
                print(f"::warning::The base branch's captures were ignored: {error}")
        compared = compare(head, base)
        options.output.mkdir(parents=True, exist_ok=True)
        write_images(compared, options.output)
        write_sheets(compared, options.output)
    except VisualReviewError as error:
        print(f"::error::Visual review: {error}")
        return 1
    base_sha = base.sha if base else None
    (options.output / MANIFEST_FILE).write_text(
        json.dumps(manifest(compared, head.sha, base_sha), indent=2) + "\n", encoding="utf-8"
    )
    options.comment.write_text(
        comment(compared, head.sha, base_sha, options.repository, options.run_id), encoding="utf-8"
    )
    if options.github_output is not None:
        with options.github_output.open("a", encoding="utf-8") as stream:
            stream.write(f"attention={'true' if needs_attention(compared) else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
