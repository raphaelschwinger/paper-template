#!/usr/bin/env python3
"""Build a changes PDF: docs/<paper> as it is now, marked up against a git ref.

    uv run python tools/diff.py --paper dreamjepa --old v0.1-foundationsUpdate
    make diff PAPER=dreamjepa OLD=v0.1-foundationsUpdate      # same thing

Deletions are struck through in red, additions underlined in blue. The result
is build/<paper>-diff/main.pdf; CI attaches it to every `v*` release.

It has to survive thesis-scale rewrites (chapters restructured, sections moved,
tables and figures replaced), so it differs from a plain `latexdiff` call:

  * Both versions are flattened with `latexpand`, each from its own copy, never
    with `latexdiff --flatten`. On a large document the latter defeats
    latexdiff's picture-environment detection, and TikZ code gets markup inside
    `\\node{}` that no longer compiles.
  * `\\IfFileExists` / `\\InputIfFileExists` guards are decided per version
    before flattening. latexpand would otherwise inline the guarded file *into
    the macro argument*, where a `#` (any `\\def\\x#1`) is a hard error.
  * Tables and TikZ pictures are whole blocks: a changed one is shown in its new
    form, and its float caption carries the change markup. Markup inside a
    tabular or tikzpicture breaks `\\cmidrule`, `\\rowcolor` and node syntax.
  * tools/latexdiff-fixes.tex demotes the errors that deleted text legitimately
    produces (glossary entries that no longer exist, lists emptied by a
    deletion, a \\label typeset twice by the change markup) to warnings.
  * The length after a TeX skip primitive (`\\hskip 0mm`) is a word to
    latexdiff, so it gets wrapped as `\\hskip \\DIFadd{0mm}`, which is not a
    dimension. Such lengths are moved back out of the markup.
  * Every file of both versions is copied next to the diff, old first and
    current on top, so a figure that was deleted still resolves.
"""

from __future__ import annotations

import argparse
import io
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import repo_root

# Environments latexdiff treats as one opaque block instead of marking up inside.
PICTURE_ENVS = (
    "(?:picture|DIFnomarkup|tikzpicture|tabular|tabularx|tabular\\*|longtable)[\\w\\d*@]*"
)
# Custom macros whose last argument is prose (the RQ boxes, todo notes). latexdiff
# treats an unknown command as opaque: a changed \\pbox{...} would be shown in its
# new form with no markup at all, and a deleted one would vanish silently.
TEXT_CMDS = "pbox,gbox,todol"
LATEXDIFF_ARGS = [
    "--math-markup=whole",
    f"--config=PICTUREENV={PICTURE_ENVS}",
    f"--append-textcmd={TEXT_CMDS}",
    # latexdiff marks up \\title, \\author, \\date in the preamble, but defines its
    # own macros only at the end of the preamble. authblk's \\author[n]{...} expands
    # its argument on the spot, so a changed author numbering is an undefined
    # control sequence. Author lists are not what a reviewer reads a diff for.
    "--replace-context2cmd=title,date,institute",
]
FIXES = Path(__file__).resolve().parent / "latexdiff-fixes.tex"

# \hskip <length> wrapped by latexdiff: \hskip \DIFadd{0mm <rest>}.
_MARKED_LENGTH = re.compile(
    r"(\\(?:hskip|vskip|kern|mskip|mkern)\s*)\\(DIFadd|DIFdel)\{"
    r"(\s*[-+]?\s*(?:\d+\.?\d*|\.\d+)\s*(?:pt|mm|cm|in|em|ex|bp|pc|dd|cc|sp|mu))([^{}]*)\}"
)


def unmark_lengths(text: str) -> str:
    """Move the length after a skip primitive out of latexdiff's markup."""

    def fix(m: re.Match[str]) -> str:
        head, cmd, length, rest = m.groups()
        return head + length + (f"\\{cmd}{{{rest}}}" if rest.strip() else rest)

    return _MARKED_LENGTH.sub(fix, text)


_GUARD = re.compile(r"\\(Input)?IfFileExists\b")


def _skip_space(text: str, i: int) -> int:
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    return i


def _group(text: str, i: int) -> int | None:
    """End index (exclusive) of the brace group starting at text[i], or None.

    Skips escaped braces and %-comments, which is all a preamble or a guard
    argument needs; verbatim content is not expected inside a guard.
    """
    if i >= len(text) or text[i] != "{":
        return None
    depth = 0
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "%":
            nl = text.find("\n", i)
            i = len(text) if nl < 0 else nl + 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def resolve_guards(text: str, base: Path) -> str:
    """Replace each `\\IfFileExists{f}{yes}{no}` by the branch it takes in `base`.

    `\\InputIfFileExists{f}{yes}{no}` becomes `yes\\input{f}` or `no`. A guard
    whose file name is computed (contains `#` or a macro) is left untouched.
    """
    out, pos = [], 0
    for match in _GUARD.finditer(text):
        if match.start() < pos:
            continue  # nested inside a guard already replaced
        line_start = text.rfind("\n", 0, match.start()) + 1
        if re.search(r"(?<!\\)%", text[line_start : match.start()]):
            continue  # commented out
        groups, i = [], match.end()
        for _ in range(3):
            i = _skip_space(text, i)
            end = _group(text, i)
            if end is None:
                break
            groups.append(text[i + 1 : end - 1])
            i = end
        if len(groups) != 3:
            continue
        name, yes, no = groups
        name = name.strip()
        if "#" in name or "\\" in name:
            continue
        exists = (base / name).is_file() or (base / f"{name}.tex").is_file()
        if match.group(1):  # \InputIfFileExists
            branch = f"{yes}\\input{{{name}}}" if exists else no
        else:
            branch = yes if exists else no
        out.append(text[pos : match.start()])
        out.append(resolve_guards(branch, base))
        pos = i
    out.append(text[pos:])
    return "".join(out)


def _extract_old(root: Path, paper: str, ref: str, dest: Path) -> None:
    """Write docs/<paper> as of `ref` into `dest`; leaves `dest` empty if it did not exist."""
    git = ["git", "-C", str(root)]
    known = subprocess.run(
        [*git, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], capture_output=True
    )
    if known.returncode != 0:
        raise SystemExit(
            f"error: {ref!r} is not a commit or tag in this repository.\n"
            "       In CI, the checkout needs `fetch-depth: 0` for tags and history."
        )
    listed = subprocess.run(
        [*git, "ls-tree", "--name-only", ref, f"docs/{paper}/main.tex"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if not listed.strip():
        return
    archive = subprocess.run(
        [*git, "archive", ref, f"docs/{paper}"], check=True, capture_output=True
    ).stdout
    prefix = f"docs/{paper}/"
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            if not member.name.startswith(prefix) or member.name == prefix:
                continue
            member.name = member.name[len(prefix) :]
            tar.extract(member, dest, filter="data")


def _flatten(side: Path, out: Path) -> None:
    for tex in side.rglob("*.tex"):
        text = tex.read_text(encoding="utf-8", errors="surrogateescape")
        resolved = resolve_guards(text, side)
        if resolved != text:
            tex.write_text(resolved, encoding="utf-8", errors="surrogateescape")
    with out.open("w", encoding="utf-8") as fh:
        subprocess.run(
            ["latexpand", "--keep-comments", "main.tex"], cwd=side, check=True, stdout=fh
        )


def _insert_fixes(main: Path) -> None:
    text = main.read_text(encoding="utf-8", errors="surrogateescape")
    marker = re.search(r"^\\begin\{document\}", text, flags=re.MULTILINE)
    if marker is None:
        raise SystemExit(f"error: no \\begin{{document}} in {main}")
    text = text[: marker.start()] + "\\input{latexdiff-fixes}\n" + text[marker.start() :]
    text = unmark_lengths(text)
    main.write_text(text, encoding="utf-8", errors="surrogateescape")


def build(paper: str, ref: str) -> Path:
    root = repo_root()
    doc = root / "docs" / paper
    if not (doc / "main.tex").is_file():
        raise SystemExit(f"error: docs/{paper}/main.tex does not exist")
    out = root / "build" / f"{paper}-diff"
    shutil.rmtree(out, ignore_errors=True)
    old, new = out / "old", out / "new"
    old.mkdir(parents=True)

    _extract_old(root, paper, ref, old)
    if not (old / "main.tex").is_file():
        raise SystemExit(
            f"error: docs/{paper} does not exist at {ref} — nothing to diff against.\n"
            "       Pick a ref where the document already existed:\n"
            f"         git log --oneline -- docs/{paper}"
        )
    # The current version is flattened from a copy: resolving guards rewrites files.
    shutil.copytree(doc, new, ignore=lambda d, _: ["build"] if Path(d) == doc else [])

    _flatten(old, out / "old-flat.tex")
    _flatten(new, out / "new-flat.tex")

    # Old first, current on top: deleted figures still resolve, current ones win.
    shutil.copytree(old, out, dirs_exist_ok=True)
    shutil.copytree(new, out, dirs_exist_ok=True)
    shutil.copy2(FIXES, out / FIXES.name)

    with (out / "main.tex").open("w", encoding="utf-8") as fh:
        subprocess.run(
            ["latexdiff", *LATEXDIFF_ARGS, str(out / "old-flat.tex"), str(out / "new-flat.tex")],
            check=True,
            stdout=fh,
        )
    _insert_fixes(out / "main.tex")

    subprocess.run(
        [
            "latexmk",
            "-norc",
            "-pdf",
            "-interaction=nonstopmode",
            "main.tex",
        ],
        cwd=out,
        check=True,
    )
    return out / "main.pdf"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--paper", required=True, help="document directory under docs/")
    parser.add_argument("--old", required=True, help="git ref to diff against")
    args = parser.parse_args()
    try:
        pdf = build(args.paper, args.old)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            f"error: {' '.join(map(str, exc.cmd[:2]))} failed (exit {exc.returncode})"
        ) from None
    print(f"wrote {pdf.relative_to(repo_root())}")


if __name__ == "__main__":
    main()
