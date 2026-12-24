"""Build the fixed VRChat board URLs from the content repository's Git history."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from PIL import Image, ImageMath, ImageOps


SECTIONS = ("ads", "controls", "driving", "course", "top")
CAPACITIES = (32, 64, 64, 64, 1)
BANKS = "abc"
CONTENT = "content"
FUJI_CONTENT = f"{CONTENT}/fuji"
MARKER = ".fujino-board-output"
MARKER_BYTES = b"FujinoGT board publisher v1\n"
NUMBERED_STEM = re.compile(r"([0-9]{1,8})(?:[-_ ].+)?\Z")
FILE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}
MAX_SIDE = 2048
MAX_SOURCE_PIXELS = 40_000_000
MAX_SOURCE_BYTES = 32_000_000
MAX_SITE_BYTES = 950_000_000


class InvalidContent(ValueError):
    """A committed content snapshot cannot be released."""


@dataclass(frozen=True)
class Slide:
    path: PurePosixPath
    object_id: str


@dataclass(frozen=True)
class Release:
    id: str
    bank: int
    slides: tuple[tuple[Slide, ...], ...]


def git(repository: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(repository), *args], capture_output=True, check=False)
    if proc.returncode:
        raise ValueError(proc.stderr.decode("utf-8", "replace").strip() or "Git failed")
    return proc.stdout


def read_slides(repository: Path, commit: str, *, fuji: bool = False) -> tuple[tuple[Slide, ...], ...]:
    sections: list[dict[int, Slide]] = [{} for _ in SECTIONS]
    roots = (FUJI_CONTENT, f"{CONTENT}/ads") if fuji else (CONTENT,)
    tree = git(repository, "ls-tree", "-rlz", commit, "--", *roots)
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, object_type, object_id, size = meta.decode("ascii").split()
        path = PurePosixPath(name.decode("utf-8", "surrogateescape"))
        parts = path.parts
        # Keep the Suzuka catalog independent. Both worlds take ads from content/ads.
        if path.is_relative_to(FUJI_CONTENT):
            if len(parts) < 3:
                raise InvalidContent(f"{FUJI_CONTENT} must be a directory")
            if not fuji:
                continue
            parts = parts[1:]
            if parts[1] == "ads":
                raise InvalidContent(f"{path}: shared ads belong in content/ads")
        if object_type != "blob" or mode not in ("100644", "100755"):
            raise InvalidContent(f"{path}: only regular files are supported")
        if path.name == ".gitkeep" and (len(parts) == 2 or (len(parts) == 3 and parts[1] in SECTIONS)):
            continue
        if len(parts) != 3 or parts[1] not in SECTIONS:
            raise InvalidContent(f"{path}: use content/ads or a manual section (controls, driving, course, top)")
        prefix = NUMBERED_STEM.fullmatch(path.stem)
        if not prefix or path.suffix.lower() not in FILE_FORMATS or int(prefix[1]) <= 0:
            raise InvalidContent(f"{path}: expected a positive number prefix and PNG/JPG extension")
        section = SECTIONS.index(parts[1])
        number = int(prefix[1])
        if number in sections[section]:
            raise InvalidContent(f"{path}: duplicates the prefix in {sections[section][number].path}")
        if int(size) > MAX_SOURCE_BYTES:
            raise InvalidContent(f"{path}: source exceeds {MAX_SOURCE_BYTES:,} bytes")
        sections[section][number] = Slide(path, object_id)

    for section, slides, limit in zip(SECTIONS, sections, CAPACITIES):
        if len(slides) > limit:
            raise InvalidContent(f"{section}: {len(slides)} images exceed the limit of {limit}")
    if fuji and not any(sections[1:]):
        raise InvalidContent(f"{FUJI_CONTENT}: no manual images")
    if not any(sections):
        raise InvalidContent("content: at least one image must be present across the sections")
    return tuple(tuple(slides[number] for number in sorted(slides)) for slides in sections)


def open_slide(repository: Path, slide: Slide) -> Image.Image:
    try:
        content = git(repository, "cat-file", "blob", slide.object_id)
        with Image.open(BytesIO(content)) as original:
            if original.format != FILE_FORMATS[slide.path.suffix.lower()]:
                raise InvalidContent("file bytes do not match the extension")
            if original.width * original.height > MAX_SOURCE_PIXELS:
                raise InvalidContent(f"source exceeds {MAX_SOURCE_PIXELS:,} pixels")
            if getattr(original, "is_animated", False):
                raise InvalidContent("animated images are unsupported")
            original.load()
            return ImageOps.exif_transpose(original)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        raise InvalidContent(f"{slide.path}: {error}") from error


def choose_releases(repository: Path, *, fuji: bool = False) -> list[Release]:
    if git(repository, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ValueError("Bank assignment requires the complete first-parent history. Fetch without a depth limit.")
    head = git(repository, "rev-parse", "HEAD").decode("ascii").strip()
    roots = (FUJI_CONTENT, f"{CONTENT}/ads") if fuji else (CONTENT,)
    history = git(repository, "rev-list", "--first-parent", "--full-history", "--reverse", head,
                  "--", *roots).decode("ascii").splitlines()
    if not history or history[-1] != head:
        history.append(head)

    retained: deque[Release] = deque(maxlen=3)
    last_content: tuple[tuple[str, ...], ...] | None = None
    validated: set[tuple[str, str]] = set()
    next_bank = 0
    for commit in history:
        try:
            if fuji and not git(repository, "ls-tree", "-d", commit, "--", FUJI_CONTENT):
                continue
            slides = read_slides(repository, commit, fuji=fuji)
            for section in slides:
                for slide in section:
                    key = (slide.object_id, FILE_FORMATS[slide.path.suffix.lower()])
                    if key not in validated:
                        with open_slide(repository, slide):
                            validated.add(key)
        except InvalidContent as error:
            if commit == head:
                raise
            print(f"Skipping invalid historical content at {commit[:16]}: {error}", file=sys.stderr)
            continue

        content = tuple(tuple(slide.object_id for slide in section) for section in slides)
        if content == last_content:
            continue
        retained.appendleft(Release(commit[:16], next_bank, slides))
        last_content = content
        next_bank = (next_bank + 1) % len(BANKS)
    return list(retained)


def normalize_color(source: Image.Image) -> Image.Image:
    transparency = source.info.get("transparency")
    rgba = "A" in source.getbands() or transparency is not None
    if source.mode not in ("I", "I;16", "I;16L", "I;16B", "I;16N"):
        return source.convert("RGBA" if rgba else "RGB")

    # Pillow clips 16-bit grayscale when converting it directly to RGB.
    with source.convert("I") as gray:
        with gray.point(lambda pixel: pixel / 257) as eight_bit:
            image = eight_bit.convert("L").convert("RGBA" if rgba else "RGB")
        if transparency is not None:
            with ImageMath.lambda_eval(lambda value: (value["gray"] != transparency) * 255, gray=gray) as alpha:
                image.putalpha(alpha.convert("L"))
    return image


def write_slide(repository: Path, slide: Slide, target: Path) -> int:
    with open_slide(repository, slide) as source, normalize_color(source) as image:
        image.info.clear()
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        image.save(target, format="PNG", optimize=True)
    return target.stat().st_size


def write_site(repository: Path, staging: Path, releases: list[Release], *,
               fuji: bool = False, site_bytes: int = 0) -> int:
    board = staging / "board" / "v1"
    if fuji:
        board = board / "fuji"
    board.mkdir(parents=True)
    for release in releases:
        for section, slides in zip(SECTIONS, release.slides):
            if not slides:
                continue
            directory = board / BANKS[release.bank] / section
            directory.mkdir(parents=True)
            for slot, slide in enumerate(slides, 1):
                site_bytes += write_slide(repository, slide, directory / f"{slot:03}.png")
                if site_bytes > MAX_SITE_BYTES:
                    raise InvalidContent(f"Board output exceeds {MAX_SITE_BYTES:,} bytes across retained banks")
    index = {
        "schema": 1,
        "current": releases[0].id,
        "releases": [
            {"id": release.id, "bank": release.bank, "counts": [len(section) for section in release.slides[:4]],
             "top": len(release.slides[4])}
            for release in releases
        ],
    }
    (board / "index.json").write_text(json.dumps(index, separators=(",", ":")) + "\n", encoding="utf-8")
    return site_bytes


def safe_output(repository: Path, output: Path) -> Path:
    if output.is_symlink() or output.is_junction():
        raise ValueError(f"{output}: output must not be a symbolic link or junction")
    output = output.resolve()
    content = repository / CONTENT
    if output == repository or output in repository.parents or output == content or content in output.parents:
        raise ValueError(f"{output}: select a dedicated output directory away from source content")
    marker = output / MARKER
    if output.exists() and (not marker.is_file() or marker.is_symlink() or marker.read_bytes() != MARKER_BYTES):
        raise ValueError(f"{output}: refusing to replace a directory not generated by this tool")
    return output


def build(repository: Path, output: Path) -> list[Release]:
    repository = repository.resolve()
    git_root = Path(git(repository, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    if git_root != repository:
        raise ValueError("Select the content repository root, not one of its subdirectories")
    output = safe_output(repository, output)
    releases = choose_releases(repository)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".board-build-", dir=output.parent) as working:
        staging = Path(working) / "site"
        backup = Path(working) / "previous"
        size = write_site(repository, staging, releases)
        if git(repository, "ls-tree", "-d", "HEAD", "--", FUJI_CONTENT):
            fuji_releases = choose_releases(repository, fuji=True)
            write_site(repository, staging, fuji_releases, fuji=True, site_bytes=size)
        (staging / MARKER).write_bytes(MARKER_BYTES)
        safe_output(repository, output)
        if output.exists():
            output.rename(backup)
        try:
            staging.rename(output)
        except BaseException:
            if backup.exists():
                backup.rename(output)
            raise
    return releases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd(), help="Git content repository root")
    parser.add_argument("--output", type=Path, help="generated site folder (default: REPOSITORY/_site)")
    args = parser.parse_args()
    output = args.output if args.output is not None else args.repository / "_site"
    try:
        releases = build(args.repository, output)
    except (OSError, ValueError) as error:
        print(f"Board build failed: {error}", file=sys.stderr)
        return 1
    print(f"Built board revision {releases[0].id} at {output.resolve() / 'board' / 'v1'}. "
          f"Retained {len(releases)} release(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
