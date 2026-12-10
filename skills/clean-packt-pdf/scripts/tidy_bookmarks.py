#!/usr/bin/env python3
"""Tidy the navigation outline of an already cleaned Packt PDF."""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache
from hashlib import file_digest
from itertools import combinations, pairwise
import json
from pathlib import Path
import re
from shutil import copyfile
from tempfile import TemporaryDirectory
import unicodedata

import pymupdf as fitz


NUMBERED = re.compile(
    r"(?:(part|chapter)\s+)?([1-9][0-9]*)(?:\s*[.:–—-]\s*(\S.*))?", re.I
)
NAMED_NUMBER = re.compile(r"(part|chapter)\s+([1-9][0-9]*)\s+(\S.*)", re.I)
APPENDIX = re.compile(r"appendix(?:\s+[A-Z0-9]+)?(?:\s*[.:–—-].+)?", re.I)
CONTAINERS = {"foreword", "preface"}
BOUNDARIES = {"table of contents", "contents", "index", "bibliography", "glossary"}


def text_key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True)
class Bookmark:
    level: int
    title: str
    page: int
    dest: dict

    @property
    def ref(self):
        return self.dest["xref"]

    @property
    def local(self):
        return self.page > 0 and (
            self.dest.get("kind") == fitz.LINK_GOTO or self.dest.get("nameddest")
        )


@dataclass(frozen=True)
class Line:
    text: str
    top: float
    size: float


def page_lines(page):
    lines = []
    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)["blocks"]:
        for line in block.get("lines", ()):
            spans = [span for span in line["spans"] if span["size"] > 1]
            if spans and (title := text_key("".join(span["text"] for span in spans))):
                lines.append(Line(title, line["bbox"][1], max(span["size"] for span in spans)))
    return lines


def text_end(lines, start, title):
    """Return the line after a heading, allowing the heading to wrap."""
    seen = ""
    for i, line in enumerate(lines[start:], start):
        seen = f"{seen} {line.text}".strip()
        if seen == title:
            return i + 1
        if not title.startswith(seen + " "):
            break
    return None


def opener_end(lines, entry, labels):
    point = entry.dest.get("to")
    for start, line in enumerate(lines[:4]):
        if point is not None and abs(line.top - point.y) > max(8, line.size / 2):
            continue
        if any(prev.size >= line.size for prev in lines[:start]):
            continue
        for label in labels:
            end = text_end(lines, start, text_key(label))
            if end is not None:
                return end
    return None


def split_subtitle(entry, anchor, after, lines):
    if after == len(lines):
        return False
    line = lines[after]
    point = entry.dest.get("to")
    if point is not None and point != anchor and abs(line.top - point.y) > max(8, line.size / 2):
        return False
    end = text_end(lines, after, text_key(entry.title))
    return end is not None and (end == len(lines) or line.size > lines[end].size)


def numbered_heading(entries, i, lines):
    """Recognize a part or chapter and collect redundant fragments of its heading."""
    entry = entries[i]
    title = entry.title.strip()
    match = NUMBERED.fullmatch(title) or NAMED_NUMBER.fullmatch(title)
    end = i + 1
    if match:
        word, number, subtitle = match.groups()
    elif title.casefold() in {"part", "chapter"} and end < len(entries):
        other = entries[end]
        number = other.title.strip()
        if not other.local or other.page != entry.page or not re.fullmatch(r"[1-9][0-9]*", number):
            return None
        word, subtitle = title, None
        end += 1
    else:
        return None

    if not word and not subtitle and end < len(entries):
        other = entries[end]
        if other.local and other.page == entry.page and text_key(other.title) in {"part", "chapter"}:
            word = other.title.strip()
            end += 1

    role = word.lower() if word else "chapter"
    label = f"{word.capitalize()} {number}" if word else number
    markers = [label]
    if word:
        markers.append(f"{number} {word}")
    if role == "chapter" and word:
        markers.append(number)
    if subtitle:
        labels = [title, f"{label} {subtitle}", f"{label}. {subtitle}"]
        if opener_end(lines, entry, labels) or any(
            (after := opener_end(lines, entry, [marker])) is not None
            and text_end(lines, after, text_key(subtitle)) is not None
            for marker in markers
        ):
            return role, title, end
        return None

    after = opener_end(lines, entry, markers)
    if after is None:
        return None
    if end < len(entries):
        other = entries[end]
        if (other.local and other.page == entry.page
                and not NUMBERED.fullmatch(other.title.strip())
                and split_subtitle(other, entry.dest.get("to"), after, lines)):
            return role, f"{label}. {other.title.strip()}", end + 1
    # A bare number on its own is insufficient evidence of a chapter.
    if word:
        return role, label, end
    return None


def fold_title_pages(entries, lines, removed):
    """Recognize the title/subtitle group followed by its copyright-page duplicate."""
    first = entries[0]
    if not first.local or first.level != 1:
        return first.title
    for i, entry in enumerate(entries[1:], 1):
        if entry.page == first.page and entry.local and entry.level == 1:
            continue
        # The first bookmark may cover only the first line of the full book title.
        pieces = [text_key(item.title) for item in entries[:i]]
        full_title = text_key(entry.title)
        title_pieces = next((n for n in range(1, i + 1) if " ".join(pieces[:n]) == full_title), 0)
        opening = lines(first.page)
        if (entry.local and entry.level == 1 and entry.page == first.page + 1
                and title_pieces and (after := opener_end(opening, first, [entry.title]))
                and opener_end(lines(entry.page), entry, [entry.title])
                and any("copyright" in line.text for line in lines(entry.page)[:8])
                and (i + 1 == len(entries) or entries[i + 1].level == 1)):
            for duplicate in entries[1:title_pieces]:
                removed[duplicate.ref] = "title-page metadata"
            title_size = max(line.size for line in opening[:after])
            for metadata in entries[title_pieces:i]:
                name = text_key(metadata.title)
                if (after == len(opening) or opening[after].size >= title_size
                        or name in CONTAINERS | BOUNDARIES or APPENDIX.fullmatch(name)
                        or (end := text_end(opening, after, name)) is None):
                    break
                removed[metadata.ref] = "title-page metadata"
                after = end
            removed[entry.ref] = "copyright-page title duplicate"
            return first.title if title_pieces == 1 else entry.title
        break
    return first.title


def bookmark_plan(doc, entries):
    if not entries:
        return entries, {}

    @cache
    def lines(page):
        return page_lines(doc[page - 1])

    removed = {}
    headings = {}
    for i, entry in enumerate(entries):
        if not entry.local or entry.ref in removed:
            continue
        title = text_key(entry.title)
        if not (NUMBERED.fullmatch(title) or NAMED_NUMBER.fullmatch(title)
                or title in CONTAINERS | BOUNDARIES | {"part", "chapter"} or APPENDIX.fullmatch(title)):
            continue
        if heading := numbered_heading(entries, i, lines(entry.page)):
            role, merged, end = heading
            headings[entry.ref] = (role, merged)
            for fragment in entries[i + 1:end]:
                removed[fragment.ref] = "merged heading fragment"
        elif title in CONTAINERS | BOUNDARIES or APPENDIX.fullmatch(title):
            if opener_end(lines(entry.page), entry, [entry.title]):
                headings[entry.ref] = ("appendix" if APPENDIX.fullmatch(title) else title, entry.title)

    # Verify there is enough evidence of book structure before transferring sections.
    if not any(role == "chapter" for role, _ in headings.values()):
        removed = {}
        title = fold_title_pages(entries, lines, removed)
        return [replace(entries[0], title=title),
                *(entry for entry in entries[1:] if entry.ref not in removed)], removed
    planned = []
    stack = []
    part_level = 0
    container = None
    for entry in entries:
        if entry.ref in removed:
            continue
        if entry.ref in headings:
            role, title = headings[entry.ref]
            level = part_level + 1 if role == "chapter" else 1
            if role != "chapter":
                part_level = int(role == "part")
            container = (role, level, entry.level)
            stack.clear()
        elif container and (container[0] not in BOUNDARIES or entry.level > container[2]):
            _, parent_level, _ = container
            # An existing subtree remains relative to its nearest surviving section.
            while stack and stack[-1][0] >= entry.level:
                stack.pop()
            level = stack[-1][1] + 1 if stack else parent_level + 1
            stack.append((entry.level, level))
            title = entry.title
        else:
            container = None
            level, title = entry.level, entry.title
        planned.append(replace(entry, level=level, title=title))

    title = fold_title_pages(entries, lines, removed)
    if title != entries[0].title:
        planned[0] = replace(planned[0], title=title)
    return [entry for entry in planned if entry.ref not in removed], removed


def set_outline(doc, original, entries):
    """Relink the original outline objects, preserving their actions and styling."""
    kind, root_ref = doc.xref_get_key(doc.pdf_catalog(), "Outlines")
    if kind != "xref":
        raise ValueError("Expected an indirect PDF outline root")
    root = int(root_ref.split()[0])
    refs = {root: root_ref}
    for ref in [root, *(entry.ref for entry in original)]:
        for key in ("First", "Next", "Prev", "Last", "Parent"):
            kind, value = doc.xref_get_key(ref, key)
            if kind == "xref":
                refs[int(value.split()[0])] = value
    children = defaultdict(list)
    parents = [root]
    for entry in entries:
        parents = parents[:entry.level]
        if len(parents) != entry.level:
            raise ValueError(f"Missing outline parent for {entry.title!r}")
        children[parents[-1]].append(entry)
        parents.append(entry.ref)

    def put(ref, key, value):
        if doc.xref_get_key(ref, key)[1] != value:
            doc.xref_set_key(ref, key, value)

    def rebuild(parent, collapsed=False):
        siblings = children[parent]
        put(parent, "First", refs[siblings[0].ref] if siblings else "null")
        put(parent, "Last", refs[siblings[-1].ref] if siblings else "null")
        visible = 0
        for index, entry in enumerate(siblings):
            put(entry.ref, "Parent", refs[parent])
            put(entry.ref, "Prev", refs[siblings[index - 1].ref] if index else "null")
            put(entry.ref, "Next", refs[siblings[index + 1].ref] if index + 1 < len(siblings) else "null")
            if doc.xref_get_key(entry.ref, "Title")[1] != entry.title:
                doc.xref_set_key(entry.ref, "Title", fitz.get_pdf_str(entry.title))
            closed = bool(entry.dest.get("collapse"))
            count = rebuild(entry.ref, closed)
            visible += 1 if closed else count + 1
        put(parent, "Count", str(-visible if collapsed else visible) if visible else "null")
        return visible

    rebuild(root)


def verify_outline(doc, staged, planned):
    got = [Bookmark(*item) for item in staged.get_toc(simple=False)]
    if (staged.is_repaired or len(staged) != len(doc)
            or staged.get_page_labels() != doc.get_page_labels() or len(got) != len(planned)):
        raise ValueError("Unexpected page or outline changes after saving")
    children = {entry.ref for entry, following in pairwise(planned) if following.level > entry.level}
    for actual, expected in zip(got, planned, strict=True):
        actual_dest = {k: v for k, v in actual.dest.items() if k != "collapse"}
        expected_dest = {k: v for k, v in expected.dest.items() if k != "collapse"}
        if ((actual.level, actual.title, actual.page, actual_dest)
                != (expected.level, expected.title, expected.page, expected_dest)
                or bool(actual.dest.get("collapse")) != (
                    expected.ref in children and bool(expected.dest.get("collapse")))):
            raise ValueError(f"Bookmark verification failed for {expected.title!r}")


def sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def tidy(source, output, report):
    paths = [path.resolve() for path in (source, output, report) if path is not None]
    for left, right in combinations(paths, 2):
        if left == right or (left.exists() and right.exists() and left.samefile(right)):
            raise ValueError("Input, output and report must be different files")

    with TemporaryDirectory(dir=output.parent, prefix=".tidy-bookmarks-") as directory:
        stage = Path(directory) / output.name
        copyfile(source, stage)
        source_hash = sha256(stage)
        with fitz.open(source) as doc:
            if not doc.is_pdf or doc.needs_pass or doc.is_repaired:
                raise ValueError("Expected a readable, already cleaned PDF")
            entries = [Bookmark(*item) for item in doc.get_toc(simple=False)]
            planned, removed = bookmark_plan(doc, entries)
            if planned != entries:
                with fitz.open(stage) as edited:
                    if not edited.can_save_incrementally():
                        raise ValueError("Cannot save this outline without rewriting the cleaned PDF")
                    set_outline(edited, entries, planned)
                    edited.save(stage, incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP, no_new_id=True)
            with fitz.open(stage) as staged:
                verify_outline(doc, staged, planned)
        if sha256(source) != source_hash:
            raise ValueError("Cleaned input changed during bookmark cleanup")
        output_hash = sha256(stage) if report is not None else None
        stage.replace(output)
    if report is not None:
        old = {entry.ref: entry for entry in entries}
        changes = [
            {"page": entry.page, "before": [old[entry.ref].level, old[entry.ref].title],
             "after": [entry.level, entry.title]}
            for entry in planned if entry != old[entry.ref]
        ]
        report.write_text(json.dumps({
            "source": source.name, "source_sha256": source_hash, "output": output.name,
            "output_sha256": output_hash, "bookmarks_before": len(entries),
            "bookmarks_after": len(planned), "changed": changes,
            "removed": [{"page": old[ref].page, "title": old[ref].title, "reason": reason}
                        for ref, reason in removed.items()],
            "verified": True,
        }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(entries), len(planned)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="already cleaned PDF")
    parser.add_argument("output", type=Path, help="separate output PDF")
    parser.add_argument("--report", type=Path, help="optional JSON outline verification report")
    args = parser.parse_args()
    try:
        before, after = tidy(args.source, args.output, args.report)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Bookmark cleanup failed: {error}\n")
    print(f"Verified {after} bookmarks (previously {before}).")


if __name__ == "__main__":
    main()
