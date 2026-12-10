#!/usr/bin/env python3
"""Starting point for cleaning one inspected Packt PDF with PyMuPDF.

Copy this file into the task workspace. Fill build_plan() and adapt the PDF
handling to evidence from that original. All plan page numbers are one-based
physical pages. Coordinates are PyMuPDF points from the upper-left corner.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import combinations
import json
import logging
import os
from pathlib import Path
import re
import tempfile

import pymupdf as fitz


LOG = logging.getLogger("clean_book")
RAW_FLAGS = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
NUMBER = rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
TOKEN = re.compile(
    rb"\s+|%[^\r\n]*|<<(?!<)|>>|<[\da-fA-F\s]*>|"
    rb"\((?:\\(?:\r\n|[\s\S])|[^\\()])*\)|"
    rb"/[^\s\[\]<>()/%]+|[\[\]]|[^\s\[\]<>()/%]+"
)
PAINT = {b"Tj", b"TJ", b"'", b'"', b"Do", b"sh", b"S", b"s", b"f", b"F", b"f*",
         b"B", b"B*", b"b", b"b*"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def file_hash(path):
    with open(path, "rb") as stream:
        return sha256(stream.read()).hexdigest()


def tokens(data):
    end = 0
    for match in TOKEN.finditer(data):
        require(match.start() == end, f"Unexpected PDF syntax near {data[end:end+28]!r}")
        end = match.end()
        val = match.group()
        if not val.isspace() and not val.startswith(b"%"):
            yield val, match.start(), end
    require(end == len(data), "Unexpected trailing PDF syntax")


def operators(data):
    arguments = []
    depth = 0
    for token in tokens(data):
        val = token[0]
        if val in (b"<<", b"["):
            depth += 1
        if val in (b">>", b"]"):
            depth -= 1
        if depth or val[:1] in b"/<[(" or val in (b"]", b">>", b"true", b"false", b"null") or re.fullmatch(NUMBER, val):
            arguments.append(token)
        else:
            yield val, arguments, arguments[0][1] if arguments else token[1], token[2]
            arguments = []
    require(not arguments and depth == 0, "Incomplete PDF content operator")


def rewrite(data, edits):
    out = []
    pos = 0
    for start, end, replacement in sorted(edits):
        require(pos <= start, "Overlapping PDF stream edits")
        out.extend((data[pos:start], replacement))
        pos = end
    out.append(data[pos:])
    return b"".join(out)


def xref(value):
    match = re.fullmatch(r"(\d+) \d+ R", value)
    require(match is not None, f"Expected an indirect PDF object, got {value!r}")
    return int(match[1])


def array_entries(value):
    """Split a PDF array into top-level objects, including indirect references."""
    data = value.encode()
    content = list(tokens(data))
    require(content and content[0][0] == b"[" and content[-1][0] == b"]", "Expected PDF array")
    i = 1
    while i < len(content) - 1:
        val, start, end = content[i]
        if val in (b"[", b"<<"):
            depth = 1
            while depth:
                i += 1
                child, _, end = content[i]
                depth += (child in (b"[", b"<<")) - (child in (b"]", b">>"))
        elif i + 2 < len(content) and content[i + 2][0] == b"R":
            i += 2
            end = content[i][2]
        yield data[start:end].decode()
        i += 1


def pdf_array(values):
    return "[ " + " ".join(values) + " ]"


def object_value(doc, item, key):
    kind, value = doc.xref_get_key(item, key)
    if kind == "xref":
        value = doc.xref_object(xref(value))
        kind = "array" if value.startswith("[") else "dict"
    return kind, value


def stream_append(doc, page, data):
    ref = doc.get_new_xref()
    doc.update_object(ref, "<<>>")
    doc.update_stream(ref, data)
    refs = " ".join(f"{item} 0 R" for item in [*page.get_contents(), ref])
    doc.xref_set_key(page.xref, "Contents", f"[ {refs} ]")


def set_stream(doc, page, data):
    ref = doc.get_new_xref()
    doc.update_object(ref, "<<>>")
    doc.update_stream(ref, data)
    page.set_contents(ref)


def raw_lines(page):
    return [line for block in page.get_text("rawdict", flags=RAW_FLAGS)["blocks"]
            for line in block.get("lines", [])]


def characters(line):
    return [char for span in line["spans"] for char in span["chars"]]


def line_text(line):
    return "".join(c["c"] for c in characters(line))


def rect_list(rect):
    return [round(v, 4) for v in rect]


def apply_redaction(page, rects, fill=(1, 1, 1)):
    for r in rects:
        page.add_redact_annot(r, fill=fill, cross_out=False)
    if rects:
        require(page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_REMOVE,
            graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
            text=fitz.PDF_REDACT_TEXT_REMOVE,
        ), f"Could not apply redaction on original page {page.number + 1}")


def pdf_string(val):
    if val.startswith(b"<"):
        return bytes.fromhex(val[1:-1].decode())
    body = val[1:-1]
    escapes = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}
    def decoded(match):
        part = match.group(1)
        if part[:1].isdigit():
            return bytes([int(part, 8) % 256])
        if part in (b"\r", b"\n", b"\r\n"):
            return b""
        return escapes.get(part, part)
    return re.sub(rb"\\([0-7]{1,3}|\r\n|[\s\S])", decoded, body)


def string_bytes(val):
    return b"<" + val.hex().encode() + b">"


@dataclass
class Reference:
    old: str
    new: str
    x: float
    y: float
    end_x: float
    right: bool = False
    annots: list = field(default_factory=list)
    new_x: float | None = None
    new_end_x: float | None = None

    def report(self):
        return {"from": self.old, "to": self.new, "source_baseline": [self.x, self.y],
                "final_x": self.new_x, "final_right_x": self.new_end_x}


FOLIO_ALPHABET = "0123456789ivxlcdmIVXLCDM"


def cmap_codes(doc, font, unit):
    """Read the single- or double-byte source codes in an embedded ToUnicode CMap."""
    kind, value = doc.xref_get_key(font, "ToUnicode")
    if kind == "null":
        return {}
    require(kind == "xref", "Unsupported ToUnicode CMap")
    data = doc.xref_stream(xref(value))
    codes = {}
    for mode, block in re.findall(rb"begin(bfchar|bfrange)\b(.*?)end\1", data, re.S):
        parts = iter(val for val, _, _ in tokens(block))
        for raw in parts:
            source = pdf_string(raw)
            code = int.from_bytes(source, "big")
            if mode == b"bfchar":
                value = pdf_string(next(parts))
                if len(source) == unit:
                    codes[code] = value.decode("utf-16-be")
                continue
            upper = pdf_string(next(parts))
            last = int.from_bytes(upper, "big")
            first_value = next(parts)
            usable = len(source) == len(upper) == unit
            if first_value == b"[":
                for entry in range(code, last + 1):
                    value = pdf_string(next(parts))
                    if usable:
                        codes[entry] = value.decode("utf-16-be")
                require(next(parts) == b"]", "Malformed array in ToUnicode CMap")
            elif usable:
                raw_value = pdf_string(first_value)
                first = int.from_bytes(raw_value, "big")
                for offset in range(last - code + 1):
                    codes[code + offset] = (first + offset).to_bytes(len(raw_value), "big").decode("utf-16-be")
    return codes


def cid_metrics(doc, font):
    require(doc.xref_get_key(font, "Encoding")[1] == "/Identity-H", "Unsupported CID font encoding")
    _, descendants = object_value(doc, font, "DescendantFonts")
    descendant, = array_entries(descendants)
    descendant = xref(descendant)
    widths = {}
    kind, value = object_value(doc, descendant, "W")
    data = iter(v.decode() for v, _, _ in tokens((value if kind != "null" else "[]").encode()))
    require(next(data) == "[", "Unsupported CID font width format")
    for start in data:
        if start == "]":
            break
        first = int(start)
        kind = next(data)
        if kind == "[":
            for i, val in enumerate(data, first):
                if val == "]":
                    break
                widths[i] = float(val)
        else:
            width = float(next(data))
            for i in range(first, int(kind) + 1):
                widths[i] = width
    default = doc.xref_get_key(descendant, "DW")
    return widths, 1000 if default[0] == "null" else float(default[1])


def font_widths(doc, font):
    kind, value = doc.xref_get_key(font, "FirstChar")
    if kind == "null":
        base = doc.xref_get_key(font, "BaseFont")[1].removeprefix("/")
        require(base in fitz.Base14_fontnames, f"Missing metrics for font {base}")
        standard = fitz.Font(fontname=base)
        return {code: standard.glyph_advance(code) * 1000 for code in range(32, 127)}
    first = int(value)
    data = doc.xref_get_key(font, "Widths")[1]
    if data.endswith(" R"):
        data = doc.xref_object(xref(data))
    return {i: float(n) for i, n in enumerate(re.findall(r"[\d.]+", data), first)}


@dataclass
class TextShow:
    start: int
    end: int
    chars: tuple
    positions: list
    advance_end: float
    sx: float
    baseline: float
    width: dict
    tc: float
    tw: float
    default_width: float
    codes: dict
    unit: int
    cursor_start: float


    def serialize(self, codes):
        return string_bytes(b"".join(code.to_bytes(self.unit, "big") for code in codes))

    def advance(self, byte):
        return self.width.get(byte, self.default_width) / 1000 * self.sx + self.tc + (self.tw if self.unit == 1 and byte == 32 else 0)


def text_shows(doc, page, data):
    """Read horizontal, absolute-position text operators in the source stream."""
    fonts = {r[4]: (r[0], r[2]) for r in page.get_fonts()}
    widths = {}
    font = ""
    horizontal = 1.0
    rise = 0.0
    tx = ty = x = tc = tw = b = c = leading = 0.0
    sx = sy = 1.0
    font_size = 1.0
    gstack = []
    matrix = fitz.Matrix(1, 0, 0, 1, 0, 0)
    for op, args, start, end in operators(data):
        vals = [a[0] for a in args]
        if op == b"q":
            gstack.append((matrix, font, tc, tw, font_size, leading, horizontal, rise))
        elif op == b"Q":
            matrix, font, tc, tw, font_size, leading, horizontal, rise = gstack.pop()
        elif op == b"cm":
            matrix = fitz.Matrix(*map(float, vals)) * matrix
        elif op == b"Tf":
            font = vals[0][1:].decode()
            font_size = float(vals[1])

        elif op == b"Tc":
            tc = float(vals[0])
        elif op == b"Tw":
            tw = float(vals[0])
        elif op == b"TL":
            leading = float(vals[0])
        elif op == b"Tz":
            horizontal = float(vals[0]) / 100
        elif op == b"Ts":
            rise = float(vals[0])
        elif op == b"BT":
            tx = ty = x = b = c = 0.0
            sx = sy = 1.0
        elif op == b"Tm":
            sx, b, c, sy, tx, ty = map(float, vals)
            x = tx
        elif op in (b"Td", b"TD", b"T*"):
            dx, dy = (0, -leading) if op == b"T*" else map(float, vals)
            if op == b"TD":
                leading = -dy
            tx, ty = tx + dx * sx, ty + dy * sy
            x = tx
        elif op in (b"Tj", b"TJ") and font in fonts:
            font_id, subtype = fonts[font]
            unit = 2 if subtype == "Type0" else 1
            if font not in widths:
                if unit == 2 and doc.xref_get_key(font_id, "Encoding")[1] != "/Identity-H":
                    continue  # A different encoding cannot be matched safely.
                width, default_width = cid_metrics(doc, font_id) if unit == 2 else (font_widths(doc, font_id), 0)
                codes = cmap_codes(doc, font_id, unit)
                if unit == 1 and not codes:
                    kind, encoding = doc.xref_get_key(font_id, "Encoding")
                    if kind == "null" or encoding in ("/WinAnsiEncoding", "/MacRomanEncoding", "/StandardEncoding"):
                        codes = {ord(c): c for c in FOLIO_ALPHABET}
                widths[font] = width, default_width, codes
            width, default_width, codes = widths[font]
            parts = []
            for val in (vals if op == b"Tj" else vals[1:-1]):
                if val[:1] in (b"(", b"<"):
                    raw = pdf_string(val)
                    require(len(raw) % unit == 0, "Incomplete glyph code")
                    parts.append(tuple(int.from_bytes(raw[i:i+unit], "big") for i in range(0, len(raw), unit)))
                else:
                    parts.append(float(val))
            if b or c or matrix.b or matrix.c or matrix.a <= 0 or sx * horizontal <= 0:
                continue
            scale = sx * font_size * matrix.a * horizontal
            page_matrix = page.transformation_matrix
            cursor = x * matrix.a + matrix.e + page_matrix.e
            show = TextShow(start, end, (), [], 0, scale,
                            (ty * matrix.d + matrix.f + rise * sy * matrix.d) * page_matrix.d + page_matrix.f,
                            width, tc * sx * matrix.a * horizontal, tw * sx * matrix.a * horizontal,
                            default_width, codes, unit, cursor)
            chunks = []
            for part in parts:
                if isinstance(part, tuple):
                    chunks.append(part)
                    for byte in part:
                        show.positions.append(cursor)
                        cursor += show.advance(byte)
                else:
                    cursor -= part * scale / 1000
            show.chars = tuple(code for chunk in chunks for code in chunk)
            show.advance_end = cursor
            x = (cursor - matrix.e - page_matrix.e) / matrix.a
            yield show


def replacement_codes(show, ref, start, preferred):
    observed = dict(zip(ref.old, show.chars[start:start + len(ref.old)], strict=True))
    variants = defaultdict(list)
    for code, char in sorted(show.codes.items()):
        if char in FOLIO_ALPHABET:
            variants[char].append(code)
    ranks = {variants[char].index(code) for char, code in observed.items() if len(variants[char]) > 1}
    advances = {round(show.advance(code), 5) for code in observed.values()}
    replacement = []
    for char in ref.new:
        if char in observed:
            replacement.append(observed[char])
            continue
        candidates = variants[char]
        require(candidates, f"Missing embedded glyph for {char!r} in {ref.old!r}")
        matching_widths = [c for c in candidates if round(show.advance(c), 5) in advances]
        if char in preferred:
            choice = preferred[char]
            require(choice in candidates, f"Invalid embedded code for {char!r}")
        elif len(candidates) == 1:
            choice = candidates[0]
        elif len(ranks) == 1 and (rank := next(iter(ranks))) < len(candidates):
            choice = candidates[rank]
        elif len(matching_widths) == 1:
            choice = matching_widths[0]
        else:
            # Some subsets list regular glyphs first. Expose a per-run
            # override when visual inspection finds a different variant.
            choice = candidates[0]
        replacement.append(choice)
    return replacement


def rewrite_show(show, runs, offsets):
    """Write precise TJ positions and restore the original final text cursor."""
    parts = []
    cursor = show.cursor_start
    run_by_start = {start: (ref, codes) for start, ref, codes in runs}

    def advance_to(x):
        nonlocal cursor
        if abs(x - cursor) > .00001:
            parts.append(f"{(cursor - x) * 1000 / show.sx:.8f}".encode())
        cursor = x

    index = 0
    while index < len(show.chars):
        x = show.positions[index] + offsets[index]
        if index in run_by_start and run_by_start[index][0].old == run_by_start[index][0].new:
            ref = run_by_start[index][0]
            ref.new_x = x
            ref.new_end_x = x + ref.end_x - ref.x
        if index in run_by_start and run_by_start[index][0].old != run_by_start[index][0].new:
            ref, codes = run_by_start[index]
            width = sum(map(show.advance, codes))
            if ref.right:
                x += ref.end_x - ref.x - width
            ref.new_x, ref.new_end_x = x, x + width
            index += len(ref.old)
        else:
            codes = (show.chars[index],)
            width = show.advance(codes[0])
            index += 1
        advance_to(x)
        parts.append(show.serialize(codes))
        cursor += width
    advance_to(show.advance_end)
    return b"[" + b" ".join(parts) + b"] TJ"


def adjust_leader(shows, offsets, ref, bounds, delta):
    """Keep the first dot fixed and move the last dot with the right-aligned number."""
    left, right = bounds
    require(left < right < ref.x, "TOC leader bounds must precede the number")
    dots = [(i, j, x) for i, show in enumerate(shows) if abs(show.baseline - ref.y) < .045
            for j, (code, x) in enumerate(zip(show.chars, show.positions, strict=True))
            if left - .04 <= x <= right + .04 and show.codes.get(code) == "."]
    require(len(dots) > 1, f"Cannot find the dotted leader at ({ref.x}, {ref.y})")
    first = min(x for _, _, x in dots)
    width = max(x for _, _, x in dots) - first
    require(width > max(delta, 0), f"Cannot fit the dotted leader at ({ref.x}, {ref.y})")
    for i, j, x in dots:
        require(j not in offsets[i], "Overlapping TOC leader bounds")
        offsets[i][j] = -delta * (x - first) / width


def patch_number_runs(doc, page, items):
    data = page.read_contents()
    shows = list(text_shows(doc, page, data))
    by_show = defaultdict(list)
    offsets = defaultdict(dict)
    rows = defaultdict(list)
    for item, ref in items:
        matched = [(i, j) for i, show in enumerate(shows) if abs(show.baseline - ref.y) < .045
                   for j, x in enumerate(show.positions) if abs(x - ref.x) < .12
                   and "".join(show.codes.get(code, "\0") for code in show.chars[j:j + len(ref.old)]) == ref.old]
        require(len(matched) == 1, f"Cannot locate one embedded run for {ref.old!r} at {item.origin} "
                f"on physical page {item.page}")
        i, j = matched[0]
        show = shows[i]
        last = j + len(ref.old) - 1
        ref.end_x = show.positions[last] + show.advance(show.chars[last])
        codes = replacement_codes(show, ref, j, item.glyph_codes)
        by_show[i].append((j, ref, codes))
        delta = sum(map(show.advance, codes)) - (ref.end_x - ref.x)
        if item.leader is not None and abs(delta) > .00001:
            adjust_leader(shows, offsets, ref, item.leader, delta)
        if item.row is not None:
            require(not item.right and item.row[0] <= ref.x <= item.row[1], "Invalid numeric row bounds")
            rows[(ref.y, *item.row)].append((ref.end_x, delta, item.row_align))
    for (baseline, left, right), changes in rows.items():
        alignments = {align for _, _, align in changes}
        require(len(alignments) == 1, "Numeric row entries must share an alignment")
        align = alignments.pop()
        for i, show in enumerate(shows):
            if abs(show.baseline - baseline) >= .045:
                continue
            for j, x in enumerate(show.positions):
                if left - .04 <= x <= right + .04:
                    require(j not in offsets[i], "Overlapping numeric row bounds")
                    if align == "left":
                        offsets[i][j] = sum(delta for end, delta, _ in changes if x >= end - .04)
                    else:
                        offsets[i][j] = -sum(delta for end, delta, _ in changes if x < end - .04)
    edits = []
    for i in by_show.keys() | offsets.keys():
        show = shows[i]
        runs = sorted(by_show[i], key=lambda run: run[0])
        require(all(a[0] + len(a[1].old) <= b[0] for a, b in zip(runs, runs[1:])),
                "Overlapping number replacements")
        positions = [offsets[i].get(j, 0) for j in range(len(show.chars))]
        edits.append((show.start, show.end, rewrite_show(show, runs, positions)))
    set_stream(doc, page, rewrite(data, edits))


def marked_content(data, strip_empty=False):
    """Find active MCIDs and remove wrappers from empty redacted structures."""
    stack = []
    active = set()
    edits = []
    for op, args, start, end in operators(data):
        if op in (b"BDC", b"BMC"):
            match = re.search(rb"/MCID\s*(\d+)", data[start:end])
            stack.append([int(match[1]) if match else None, start, end, False])
        elif op in PAINT:
            for scope in stack:
                scope[3] = True
        elif op == b"EMC":
            mcid, begin, until, painted = stack.pop()
            if painted and mcid is not None:
                active.add(mcid)
            if not painted and strip_empty:
                edits.extend(((begin, until, b""), (start, end, b"")))
    require(not stack, "Unclosed marked-content section")
    return (rewrite(data, edits) if edits else data), active


def translated(data, dy):
    # PDF y increases upwards. All bands retain scale, x, and their resources.
    return f"q 1 0 0 1 0 {-dy:.8f} cm\n".encode() + data + b"\nQ\n"


def inside(box, zone):
    """Include lines or points with a degenerate drawing bounding box."""
    return (box.x0 <= zone.x1 and box.x1 >= zone.x0 and
            box.y0 <= zone.y1 and box.y1 >= zone.y0)


def kept_position(box, zones, move):
    if any(inside(box, r) for r in zones):
        return None
    if move and move.region.contains(box):
        return move.dy
    return 0.0


def glyphs(page, zones=(), move=None, transfer=False):
    """A position and paint signature for every real non-whitespace glyph."""
    items = defaultdict(list)
    for span in page.get_texttrace():
        style = (span["font"], round(span["size"], 3), span["type"], span["color"],
                 round(span["opacity"], 4))
        for unicode, gid, (x, y), bbox in span["chars"]:
            if chr(unicode).isspace():
                continue
            if transfer and not move.region.contains(fitz.Point(x, y)):
                continue
            # Text span boxes can overlap visual whitespace normally. Using
            # glyph origins to select bands keeps text in nearby paragraphs.
            dy = kept_position(fitz.Rect(x, y, x, y), zones, move)
            if dy is not None:
                items[(unicode, gid, *style)].append((x, y + dy))
    return items


def verify_positions(expected, actual, context, tolerance=.045):
    require(expected.keys() == actual.keys(), f"Changed objects in {context}: "
            f"{list(expected.keys() - actual.keys())[:5]} / {list(actual.keys() - expected.keys())[:5]}")
    for key, points in expected.items():
        other = actual[key]
        order = lambda p: (round(p[1], 1), p[0], p[1])
        require(len(points) == len(other), f"Object count mismatch in {context} for {key!r}")
        for p1, p2 in zip(sorted(points, key=order), sorted(other, key=order)):
            require(max(abs(a - b) for a, b in zip(p1, p2)) < tolerance,
                    f"Position mismatch in {context} for {key!r}: {p1} vs {p2}")


def image_items(page, zones=(), move=None):
    items = defaultdict(list)
    for image in page.get_image_info(hashes=True):
        dy = kept_position(fitz.Rect(image["bbox"]), zones, move)
        if dy is not None:
            a, b, c, d, x, y = image["transform"]
            items[(image["width"], image["height"], image["digest"])].append((x, y + dy, a, b, c, d))
    return items


def vector_items(page, zones=(), move=None):
    # Match paint style, rectangle, and every line/curve control point. PDF
    # sanitization may change the order in which disjoint bands are painted.
    items = defaultdict(list)
    for draw in page.get_drawings():
        rect = draw["rect"]
        dy = kept_position(rect, zones, move)
        if dy is None:
            continue
        style = (draw["type"], draw.get("color"), draw.get("fill"), draw.get("width"),
                 draw.get("dashes"), draw.get("even_odd"), draw.get("fill_opacity"),
                 draw.get("stroke_opacity"), draw.get("lineCap"), draw.get("lineJoin"))
        points = [rect.x0, rect.y0 + dy, rect.x1, rect.y1 + dy]
        topology = []
        for cmd, *nodes in draw["items"]:
            topology.append(cmd)
            for node in nodes:
                if isinstance(node, fitz.Point):
                    points.extend((node.x, node.y + dy))
                elif isinstance(node, fitz.Rect):
                    points.extend((node.x0, node.y0 + dy, node.x1, node.y1 + dy))
                elif isinstance(node, fitz.Quad):
                    for point in node:
                        points.extend((point.x, point.y + dy))
                else:
                    topology.append(node)
        items[(style, tuple(topology))].append(tuple(points))
    return items


def compare_lines(original, updated, refs, pattern=r"[0-9]+"):
    """Ensure the numeric edits leave every other character in the same line."""
    revised = []
    matched = set()
    for line in raw_lines(original):
        chars = characters(line)
        text = line_text(line)
        edits = []
        for match in re.finditer(pattern, text):
            x, y = chars[match.start()]["origin"]
            candidates = [ref for ref in refs if ref.old == match[0]
                          and abs(ref.x - x) < .05 and abs(ref.y - y) < .05]
            if candidates:
                ref = candidates[0]
                edits.append((match.start(), match.end(), ref.new))
                matched.add(id(ref))
        for a, b, repl in reversed(edits):
            text = text[:a] + repl + text[b:]
        revised.append(text)

    def normalized(strings):
        # Extraction can produce or suppress synthetic spaces where the
        # original uses tabs and two adjacent, differently styled runs.
        return Counter(t for s in strings if (t := re.sub(r"\s+", "", s)))

    orig = normalized(revised)
    actual = normalized(line_text(l) for l in raw_lines(updated))
    require(len(matched) == len(refs), "A numeric edit does not correspond to source text")
    require(orig == actual, f"Unexpected text changes while editing original physical page "
            f"{original.number + 1}: {list((orig - actual).items())[:4]} / "
            f"{list((actual - orig).items())[:4]}")


def path_guard(source, output, report):
    paths = [Path(p).resolve() for p in (source, output, report)]
    require(len(set(paths)) == 3, "Input, output and report must be distinct paths")
    for i, p in enumerate(paths):
        if p.exists():
            require(not any(q.exists() and os.path.samefile(p, q) for q in paths[:i]),
                    "Input, output and report refer to the same file")
    return paths


def write_report(path, report):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".cleanup-report-", delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(report, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Cut:
    page: int
    rect: tuple[float, float, float, float]
    reason: str


@dataclass(frozen=True)
class Move:
    page: int
    top: float
    bottom: float
    dy: float
    target: int | None = None
    # For a transfer, set the destination's usable bottom margin.
    content_bottom: float | None = None

    @property
    def destination(self):
        return self.page if self.target is None else self.target

    @property
    def region(self):
        return fitz.Rect(-1e6, self.top, 1e6, self.bottom)


@dataclass(frozen=True)
class NumberRun:
    page: int
    origin: tuple[float, float]
    old: str
    target: int
    role: str
    right: bool = False
    # Optional x bounds of the number column on this baseline, including separators.
    row: tuple[float, float] | None = None
    glyph_codes: dict[str, int] = field(default_factory=dict)
    row_align: str = "right"
    # Optional x bounds of the confirmed dot origins before a right-aligned TOC number.
    leader: tuple[float, float] | None = None


@dataclass
class Plan:
    source_sha256: str
    body_start: int
    cuts: list[Cut] = field(default_factory=list)
    deletions: dict[int, str] = field(default_factory=dict)
    empty_after_cuts: set[int] = field(default_factory=set)
    moves: list[Move] = field(default_factory=list)
    numbers: list[NumberRun] = field(default_factory=list)
    cover: bool = True
    target_page_count: int | None = None
    # Record phrases or URLs from the removals that must disappear from the output.
    removed_text_patterns: tuple[str, ...] = ()
    # Original physical pages to keep when the requested scope preserves blank leaves.
    keep_blank_pages: set[int] = field(default_factory=set)
    # Confirmed baseline rectangles containing the first glyph of each visible folio.
    folio_regions: tuple[tuple[float, float, float, float], ...] = ()


def build_plan(original):
    """Fill this function using the original PDF's inventory and relevant renders."""
    raise NotImplementedError(
        "This is a template. Copy it and fill build_plan() for the supplied original and removal scope."
    )


def is_blank(page):
    """Confirm the page is free of content, including hidden paint and annotations."""
    if page.get_bboxlog() or page.get_text().strip() or page.annot_xrefs():
        return False
    try:
        return all(op in {b"q", b"Q", b"cm"} for op, _, _, _ in operators(page.read_contents()))
    except ValueError:
        return False


def page_mapping(doc, plan):
    cuts = defaultdict(list)
    moves = defaultdict(list)
    for cut in plan.cuts:
        rect = fitz.Rect(cut.rect)
        require(1 <= cut.page <= len(doc) and cut.reason and not rect.is_empty
                and doc[cut.page - 1].rect.contains(rect), f"Invalid cut on physical page {cut.page}")
        cuts[cut.page].append(rect)
    for move in plan.moves:
        require(1 <= move.page <= len(doc) and 1 <= move.destination <= len(doc)
                and 0 <= move.top < move.bottom <= doc[move.page - 1].rect.height
                and move.top + move.dy >= 0, f"Invalid content band on physical page {move.page}")
        require(move.destination != move.page or move.dy < 0,
                f"An in-page compaction must move upward on physical page {move.page}")
        moves[move.page].append(move)
    transfer = {}
    delete = dict(plan.deletions)
    source_blanks = {n for n, page in enumerate(doc, 1) if n not in delete and is_blank(page)}
    require(plan.keep_blank_pages <= source_blanks and plan.keep_blank_pages.isdisjoint(plan.empty_after_cuts),
            "A blank-page exception is not an available source blank")
    for n in sorted(source_blanks - plan.keep_blank_pages):
        delete[n] = "originally blank page with no content or annotations"
    for page in plan.empty_after_cuts:
        require(page in cuts and page not in moves, f"Invalid blank-page candidate {page}")
        delete.setdefault(page, "empty after removing the specified content")
    for page, bands in moves.items():
        bands.sort(key=lambda band: band.top)
        require(all(a.bottom <= b.top for a, b in zip(bands, bands[1:])), f"Overlapping bands on {page}")
        require(page not in delete, f"Move conflicts with deletion on {page}")
        foreign = [band for band in bands if band.destination != page]
        if foreign:
            require(len(bands) == 1 and foreign[0].destination < page, f"Ambiguous paragraph transfer on {page}")
            transfer[page] = foreign[0]
            delete[page] = f"paragraph transferred to original physical page {foreign[0].destination}"
    require(all(1 <= n <= len(doc) and reason for n, reason in delete.items()), "Invalid deletion")
    kept = {n: k for k, n in enumerate((n for n in range(1, len(doc) + 1) if n not in delete), 1)}
    require(plan.body_start in kept, "Body opener must survive")
    require(not plan.cover or (1 in kept and plan.body_start != 1), "Cover must survive when Roman front matter is used")
    for n, band in transfer.items():
        previous = max((p for p in kept if p < n), default=0)
        require(band.destination == previous, f"Page {n} must merge into the preceding retained page")
    return kept, delete, cuts, moves, transfer


def label_rules(plan, kept):
    body = kept[plan.body_start]
    front = int(plan.cover)
    rules = []
    if plan.cover:
        rules.append({"startpage": 0, "prefix": "Cover"})
    if body > front + 1:
        rules.append({"startpage": front, "style": "r"})
    rules.append({"startpage": body - 1, "style": "D"})
    return rules


def actual_labels(rules, count):
    # Let PDF label rules handle Roman numerals and the cover the same way
    # they will in the final output.
    with fitz.open() as scratch:
        for _ in range(count):
            scratch.new_page()
        scratch.set_page_labels(rules)
        return {i + 1: p.get_label() for i, p in enumerate(scratch)}


def number_edits(doc, plan, kept, transfer, labels, cuts):
    by_page = defaultdict(list)
    pending_rows = defaultdict(list)
    changed_rows = set()
    for item in plan.numbers:
        if item.page not in kept:
            raise ValueError(f"Number edit is on a removed page {item.page}")
        require(item.role != "folio" or item.page == item.target, f"Folio target mismatch on {item.page}")
        require(item.row_align == "right" or (item.row is not None and item.row_align == "left"),
                f"Invalid row alignment on physical page {item.page}")
        require(item.leader is None or (item.role == "toc" and item.right and item.row is None),
                f"A dotted leader needs a standalone right-aligned TOC number on physical page {item.page}")
        destination = transfer[item.target].destination if item.target in transfer else item.target
        require(destination in kept, f"Number points to a removed page {item.target}")
        new = labels[kept[destination]]
        require(new != "Cover", f"Expected a numeric or Roman label on {item.page}")
        x, y = item.origin
        require(not any(rect.contains(fitz.Point(x, y)) for rect in cuts.get(item.page, ())),
                f"Number edit falls in a cut on {item.page}")
        entry = (item, Reference(item.old, new, x, y, x, item.right))
        if item.row is not None:
            key = item.page, y, item.row
            pending_rows[key].append(entry)
            if new != item.old:
                changed_rows.add(key)
        elif new != item.old:
            by_page[item.page].append(entry)
    for key in pending_rows:
        if key in changed_rows:
            by_page[key[0]].extend(pending_rows[key])
    for n, items in by_page.items():
        patch_number_runs(doc, doc[n - 1], items)
    return by_page


def isolate_band(doc, number, top, bottom):
    """Physically remove paint outside an interval before reusing the stream."""
    doc.fullcopy_page(number - 1)
    page = doc[-1]
    doc.xref_set_key(page.xref, "Annots", "null")
    bounds = page.rect
    strips = [rect for rect in (fitz.Rect(0, 0, bounds.width, top),
                                fitz.Rect(0, bottom, bounds.width, bounds.height)) if not rect.is_empty]
    apply_redaction(page, strips, fill=False)
    page = doc.reload_page(page)
    page.clean_contents(sanitize=True)
    content, ids = marked_content(page.read_contents(), strip_empty=True)
    fonts = {font[4]: font[0] for font in page.get_fonts()}
    doc.delete_page(page.number)
    return content, ids, fonts


def relocate(doc, cuts, moves, transfer, empty_after_cuts):
    for n, rects in cuts.items():
        LOG.info("Redact physical page %d", n)
        apply_redaction(doc[n - 1], rects, fill=False)
    for n in empty_after_cuts:
        page = doc[n - 1]
        require(not page.get_bboxlog() and not page.get_links()
                and not page.first_annot and not page.first_widget, f"Physical page {n} still contains material")
    for n, bands in moves.items():
        if n in transfer:
            continue
        page = doc[n - 1]
        height = page.rect.height
        edges = sorted({0, height, *(y for band in bands for y in (band.top, band.bottom))})
        for kind, bbox in page.get_bboxlog():
            require(kind.endswith("-text") or not any(bbox[1] + .02 < y < bbox[3] - .02 for y in edges),
                    f"A paint object crosses a relocation boundary on physical page {n}: {kind}")
        intervals = [(top, bottom, next((band.dy for band in bands if band.top == top), 0))
                     for top, bottom in zip(edges, edges[1:])]
        content = []
        mcids = set()
        for top, bottom, dy in intervals:
            data, ids, _ = isolate_band(doc, n, top, bottom)
            require(not mcids & ids, f"Tagged content spans relocation bands on physical page {n}")
            mcids.update(ids)
            content.append(translated(data, dy))
        set_stream(doc, doc[n - 1], b"\n".join(content))
        LOG.info("Compact physical page %d", n)
    transferred = {}
    for n, band in transfer.items():
        source, target = doc[n - 1], doc[band.destination - 1]
        require(source.rect == target.rect and source.rotation == target.rotation == 0,
                f"Physical page {n} does not share the destination's coordinate system")
        paint = source.get_bboxlog()
        require(paint and all(kind in {"fill-text", "stroke-text"} and band.region.contains(fitz.Rect(bbox))
                              for kind, bbox in paint), f"Physical page {n} contains material outside the paragraph")
        moved_top = min(b[1] for _, b in paint) + band.dy
        moved_bottom = max(b[3] for _, b in paint) + band.dy
        previous_bottom = max((b[3] for _, b in target.get_bboxlog() if b[1] < moved_top), default=0)
        require(band.content_bottom is not None and band.content_bottom <= target.rect.height
                and previous_bottom < moved_top <= moved_bottom <= band.content_bottom
                and not any(b[1] < moved_bottom and b[3] > moved_top for _, b in target.get_bboxlog()),
                f"Transferred paragraph would overlap content or margins on {band.destination}")
        data, ids, fonts = isolate_band(doc, n, band.top, band.bottom)
        target = doc[band.destination - 1]
        target_fonts = {font[4]: font[0] for font in target.get_fonts()}
        require(all(target_fonts.get(alias) == ref for alias, ref in fonts.items()),
                f"Paragraph transfer needs source font-resource remapping on {n}")
        if ids:
            _, existing = marked_content(target.read_contents())
            first = max(existing | ids) + 1
            remapped = {mcid: (first + i if mcid in existing else mcid)
                        for i, mcid in enumerate(sorted(ids))}
            edits = []
            for op, _, start, end in operators(data):
                if op == b"BDC" and (match := re.search(rb"/MCID\s+(\d+)", data[start:end])):
                    mcid = int(match[1])
                    edits.append((start + match.start(1), start + match.end(1), str(remapped[mcid]).encode()))
            data = rewrite(data, edits)
            transferred[n] = (band.destination, remapped)
        stream_append(doc, target, translated(data, band.dy))
        LOG.info("Transfer paragraph from physical page %d to %d", n, band.destination)
    for n in set(cuts) | set(moves) | {band.destination for band in transfer.values()}:
        doc[n - 1].clean_contents(sanitize=True)
    return transferred


def placed_rect(page_number, rect, moves):
    bands = moves.get(page_number, ())
    hits = [band for band in bands if band.region.intersects(rect)]
    require(not hits or (len(hits) == 1 and hits[0].region.contains(rect)),
            f"An annotation crosses a relocation boundary on physical page {page_number}")
    if not hits:
        return page_number, fitz.Rect(rect)
    band = hits[0]
    return band.destination, rect + (0, band.dy, 0, band.dy)


def mapped_destination(number, point, kept, cuts, moves, transfer):
    if number in transfer:
        band = transfer[number]
        y = point.y + band.dy if band.top <= point.y <= band.bottom else band.top + band.dy
        return kept[band.destination], fitz.Point(point.x, y)
    if number not in kept or any(rect.contains(point) for rect in cuts.get(number, ())):
        return None
    dy = next((band.dy for band in moves.get(number, ()) if band.top <= point.y <= band.bottom), 0)
    return kept[number], point + (0, dy)


def original_destination(doc, ref):
    """Identify the object and key that store this link or outline destination."""
    action, value = doc.xref_get_key(ref, "A")
    if action == "xref":
        action_ref = xref(value)
        return action_ref, "D", doc.xref_get_key(action_ref, "S")[1]
    if action == "dict":
        return ref, "A/D", doc.xref_get_key(ref, "A/S")[1]
    return ref, "Dest", "/GoTo" if doc.xref_get_key(ref, "Dest")[0] != "null" else None


def same_local_destination(first, second):
    if first.get("page") != second.get("page"):
        return False
    name = first.get("nameddest")
    if name or second.get("nameddest"):
        return name == second.get("nameddest")
    return ("to" in first and "to" in second
            and fitz.Point(first["to"]).distance_to(fitz.Point(second["to"])) < .05)


def separate_index_links(links, page):
    """Trim conflicting hitbox padding while preserving the linked digits."""
    for left, right in combinations(links, 2):
        if ("index_span" not in left and "index_span" not in right
                or left["action"] != "/GoTo" or right["action"] != "/GoTo"
                or same_local_destination(left, right)):
            continue
        a, b = left["from"], right["from"]
        intersection = a & b
        if intersection.is_empty or intersection.width <= .05 or intersection.height <= .05:
            continue
        left_span = left.get("index_span", (a.x0, a.x1))
        right_span = right.get("index_span", (b.x0, b.x1))
        if right_span[0] < left_span[0]:
            left, right = right, left
            a, b = b, a
            left_span, right_span = right_span, left_span
        require(left_span[1] <= right_span[0],
                f"Overlapping Index link content on final physical page {page}")
        if "index_span" not in left:
            edge = a.x1
        elif "index_span" not in right:
            edge = b.x0
        else:
            edge = (left_span[1] + right_span[0]) / 2
        a.x1 = min(a.x1, edge)
        b.x0 = max(b.x0, edge)


def navigate(original, kept, cuts, moves, transfer, edits):
    def destination(number, point):
        return mapped_destination(number, fitz.Point(point), kept, cuts, moves, transfer)

    names = {}
    original_names = original.resolve_names()
    for name, location in original_names.items():
        require(0 <= location.get("page", -1) < len(original) and "to" in location,
                f"Unsupported named destination {name!r}")
        source_page = original[location["page"]]
        point = fitz.Point(location["to"]) * source_page.transformation_matrix
        if mapped := destination(location["page"] + 1, point):
            names[name] = (*mapped, location.get("zoom", 0))

    def action(obj):
        owner, key, kind = original_destination(original, obj["xref"])
        if kind != "/GoTo":
            require(kind is None or kind in ("/URI", "/GoToR", "/Launch", "/Named"),
                    f"Unsupported PDF action {kind!r}")
            return {**obj, "action": kind}
        if name := obj.get("nameddest"):
            if name not in names:
                require(name in original_names, f"Unresolved named destination {name!r}")
                return None
            n, point, zoom = names[name]
            return {**obj, "page": n - 1, "to": point, "zoom": zoom, "action": kind}
        require(obj.get("page", -1) >= 0 and "to" in obj,
                f"Unresolved direct destination on object {obj['xref']}")
        if not (mapped := destination(obj["page"] + 1, obj["to"])):
            return None
        n, point = mapped
        raw_kind, raw = object_value(original, owner, key)
        require(raw_kind == "array", f"Unsupported direct destination on object {obj['xref']}")
        values = list(array_entries(raw))
        previous = values.copy()
        if abs(point.y - obj["to"].y) > .01 or n != kept.get(obj["page"] + 1):
            require(len(values) == 5 and values[1] == "/XYZ",
                    f"Unsupported moved destination on object {obj['xref']}")
            new_x, new_y = point * ~original[old_by_final[n] - 1].transformation_matrix
            values[2:4] = [f"{new_x:.6f}" if values[2] != "null" else "null", f"{new_y:.6f}"]
        values[0] = f"{original[old_by_final[n] - 1].xref} 0 R"
        update = {"direct": pdf_array(values), "indirect_action": owner != obj["xref"],
                  "destination_key": key} if values != previous else {}
        return {**obj, "page": n - 1, "to": point, "action": kind, **update}

    old_by_final = {f: n for n, f in kept.items()}
    links = defaultdict(list)
    removed_links = []
    for n, page in enumerate(original, 1):
        for link in page.get_links():
            old_rect = link["from"]
            reason = None
            if (n not in kept and n not in transfer) or any(inside(old_rect, cut) for cut in cuts.get(n, ())):
                reason = "link is on removed content"
            elif not (props := action(link)):
                reason = "link target was removed"
            if reason:
                removed_links.append({"page": n, "rectangle": rect_list(old_rect), "reason": reason})
                continue
            target, rect = placed_rect(n, old_rect, moves)
            hit = [(item, ref) for item, ref in edits.get(n, ())
                   if item.role != "folio" and old_rect.y0 - .5 <= ref.y <= old_rect.y1 + 2
                   and old_rect.x0 - .4 <= ref.x <= old_rect.x1]
            index = [ref for item, ref in hit if item.role == "index"]
            if index and props["action"] == "/GoTo":
                first = min(index, key=lambda ref: ref.x)
                last = max(index, key=lambda ref: ref.end_x)
                rect.x0 = min(rect.x0 + first.new_x - first.x, first.new_x)
                rect.x1 = max(rect.x1 + last.new_end_x - last.end_x, last.new_end_x)
                props["index_span"] = (first.new_x, last.new_end_x)
            else:
                for _, ref in hit:
                    if abs(old_rect.x0 - ref.x) < .5 and abs(old_rect.x1 - ref.end_x) < 1.5:
                        rect.x0 += ref.new_x - ref.x
                        rect.x1 += ref.new_end_x - ref.end_x
                    else:
                        rect.x0 = min(rect.x0, ref.new_x)
                        rect.x1 = max(rect.x1, ref.new_end_x)
            links[kept[target]].append({**props, "from": rect, "source_rect": old_rect, "source_page": n})

    for page, items in links.items():
        if any("index_span" in link for link in items):
            separate_index_links(items, page)

    outline = []
    omitted = []
    discarded_level = None
    for level, title, number, link in original.get_toc(simple=False):
        if discarded_level is not None and level <= discarded_level:
            discarded_level = None
        if mapped := action(link):
            require(discarded_level is None, f"Outline orphaned by a cut: {title}")
            final_number = mapped["page"] + 1 if mapped["action"] == "/GoTo" else number
            outline.append([level, title, final_number, mapped])
        else:
            omitted.append(title)
            if discarded_level is None:
                discarded_level = level
    return names, links, outline, removed_links, omitted


def write_direct_destination(doc, item):
    if "direct" not in item:
        return
    ref = item["xref"]
    if item["indirect_action"]:
        existing = xref(doc.xref_get_key(ref, "A")[1])
        # Shared actions can survive on links or outlines with a different target.
        copied = doc.get_new_xref()
        doc.update_object(copied, doc.xref_object(existing))
        doc.xref_set_key(copied, "D", item["direct"])
        doc.xref_set_key(ref, "A", f"{copied} 0 R")
    else:
        doc.xref_set_key(ref, item["destination_key"], item["direct"])


def install_names(doc, names, kept):
    catalog = doc.pdf_catalog()
    if not (names or doc.xref_get_key(catalog, "Names/Dests")[0] != "null"
            or doc.xref_get_key(catalog, "Dests")[0] != "null"):
        return
    encoded = []
    old_by_final = {f: n for n, f in kept.items()}
    for name, (n, point, zoom) in names.items():
        page = doc[old_by_final[n] - 1]
        dest = point * ~page.transformation_matrix
        key = fitz.get_pdf_str(name)
        encoded.append((pdf_string(key.encode("ascii")),
                        f"{key} [{page.xref} 0 R /XYZ {dest.x:.6f} {dest.y:.6f} {zoom}]"))
    kind, value = doc.xref_get_key(catalog, "Names")
    parent = xref(value) if kind == "xref" else catalog
    key = "Dests" if parent != catalog else "Names/Dests"
    doc.xref_set_key(parent, key, "<< /Names " + pdf_array(v for _, v in sorted(encoded)) + " >>")
    if doc.xref_get_key(catalog, "Dests")[0] != "null":
        doc.xref_set_key(catalog, "Dests", "null")


def outline_children(doc, outline):
    kind, value = doc.xref_get_key(doc.pdf_catalog(), "Outlines")
    if kind == "null":
        require(not outline, "Missing original outline")
        return
    root = xref(value)
    parents = [root]
    children = defaultdict(list)
    collapsed = {}
    for level, _, _, item in outline:
        parents = parents[:level]
        ref = item["xref"]
        children[parents[-1]].append(ref)
        collapsed[ref] = item.get("collapse", False)
        parents.append(ref)
        write_direct_destination(doc, item)

    def set_ref(node, key, target=None):
        doc.xref_set_key(node, key, f"{target} 0 R" if target else "null")

    def rebuild(node):
        siblings = children[node]
        set_ref(node, "First", siblings[0] if siblings else None)
        set_ref(node, "Last", siblings[-1] if siblings else None)
        count = 0
        for i, child in enumerate(siblings):
            set_ref(child, "Prev", siblings[i - 1] if i else None)
            set_ref(child, "Next", siblings[i + 1] if i + 1 < len(siblings) else None)
            nested = rebuild(child)
            count += 1 + (0 if collapsed[child] else nested)
        doc.xref_set_key(node, "Count", str(-count if collapsed.get(node) else count) if count else "null")
        return count

    rebuild(root)


def page_annotations(doc, page):
    kind, value = object_value(doc, page.xref, "Annots")
    return list(array_entries(value)) if kind != "null" else []


def set_page_annotations(doc, page, annotations):
    doc.xref_set_key(page.xref, "Annots", pdf_array(annotations) if annotations else "null")


def detach_links(doc):
    """Detach original link objects while redaction edits page annotations."""
    for page in doc:
        annotations = page_annotations(doc, page)
        for item in annotations:
            require(re.fullmatch(r"\d+ \d+ R", item), "Unsupported direct annotation object")
        keep = [item for item in annotations if doc.xref_get_key(xref(item), "Subtype")[1] != "/Link"]
        if keep != annotations:
            set_page_annotations(doc, page, keep)


def install_navigation(doc, names, links, outline, kept):
    install_names(doc, names, kept)
    for n, final in kept.items():
        if not (items := links.get(final)):
            continue
        page = doc[n - 1]
        annotations = page_annotations(doc, page)
        inverse = ~page.transformation_matrix
        for link in items:
            ref = link["xref"]
            annotations.append(f"{ref} 0 R")
            write_direct_destination(doc, link)
            if "P" in doc.xref_get_keys(ref):
                doc.xref_set_key(ref, "P", f"{page.xref} 0 R")
            if link["from"] != link["source_rect"] or n != link["source_page"]:
                old, new = link["source_rect"], link["from"]
                kind, quad = object_value(doc, ref, "QuadPoints")
                if kind != "null":
                    src_matrix = doc[link["source_page"] - 1].transformation_matrix
                    values = list(map(float, array_entries(quad)))
                    require(len(values) % 8 == 0 and old.width > 0, "Malformed link quadrilaterals")
                    coordinates = []
                    for x, y in zip(values[::2], values[1::2], strict=True):
                        point = fitz.Point(x, y) * src_matrix
                        translated = fitz.Point(new.x0 + (point.x - old.x0) * new.width / old.width,
                                                point.y + new.y0 - old.y0) * inverse
                        coordinates.extend(f"{v:.6f}" for v in translated)
                    doc.xref_set_key(ref, "QuadPoints", pdf_array(coordinates))
                doc.xref_set_key(ref, "Rect", pdf_array(f"{v:.6f}" for v in new * inverse))
        set_page_annotations(doc, page, annotations)
    outline_children(doc, outline)


def update_pdf_structure(doc, kept, changed, transfers):
    """Preserve page marked content and annotation ownership in a tagged PDF."""
    root_kind, root_value = doc.xref_get_key(doc.pdf_catalog(), "StructTreeRoot")
    if root_kind == "null":
        return None
    require(root_kind == "xref", "Unsupported direct structure tree")
    root = xref(root_value)
    parent_kind, parent_value = doc.xref_get_key(root, "ParentTree")
    require(parent_kind == "xref", "Unsupported or absent PDF structure parent tree")
    tree = xref(parent_value)
    page_refs = {page.xref: page.number + 1 for page in doc}
    refs = {n: ref for ref, n in page_refs.items()}
    active = {}
    for n in changed & kept.keys():
        page = doc[n - 1]
        content = page.read_contents()
        cleaned, active[page.xref] = marked_content(content, strip_empty=True)
        if cleaned != content:
            set_stream(doc, page, cleaned)
    annotations = {}
    for n in kept:
        page = doc[n - 1]
        annotations.update({xref(item): page.xref for item in page_annotations(doc, page)})
    page_entries = defaultdict(dict)
    object_entries = {}
    annotation_entries = {}
    seen = set()
    retained_nodes = set()
    transferred = set()
    pruned = 0

    def content_reference(page_ref, mcid, owner):
        require(page_ref in page_refs, "Structure references an unknown page")
        n = page_refs[page_ref]
        if n in transfers:
            dest, remapped = transfers[n]
            if mcid not in remapped:
                return None
            transferred.add((n, mcid))
            page_ref, mcid = refs[dest], remapped[mcid]
        if page_refs[page_ref] not in kept or (page_ref in active and mcid not in active[page_ref]):
            return None
        previous = page_entries[page_ref].setdefault(mcid, owner)
        require(previous == owner, "Conflicting tagged content owners")
        return page_ref, mcid

    def annotation_reference(annotation, owner):
        if annotation not in annotations:
            return None
        kind, key = doc.xref_get_key(annotation, "StructParent")
        require(kind == "int", "An annotation structure entry lacks StructParent")
        key = int(key)
        entry = (owner, annotation)
        require(object_entries.setdefault(key, entry) == entry, "Conflicting annotation structure keys")
        annotation_entries[annotation] = key
        return annotations[annotation]

    def rewrite_reference(item, item_type, inherited, owner):
        if item.startswith("<<"):
            # Parse direct dictionaries with the PDF parser so additional
            # properties remain intact when rewriting an MCR or OBJR.
            object_id = doc.get_new_xref()
            doc.update_object(object_id, item)
            item = f"{object_id} 0 R"
        else:
            object_id = xref(item)
        kind, value = doc.xref_get_key(object_id, "Pg")
        page_ref = xref(value) if kind == "xref" else inherited

        def get(key):
            return doc.xref_get_key(object_id, key)[1]

        def update(**fields):
            for key, value in fields.items():
                doc.xref_set_key(object_id, key, value)
            return item

        if item_type == "/OBJR":
            page = annotation_reference(xref(get("Obj")), owner)
            return update(Pg=f"{page} 0 R") if page is not None else None
        require(get("Stm") == "null", "Adapt MCID handling for marked content inside Form XObjects")
        if mapped := content_reference(page_ref, int(get("MCID")), owner):
            page, mcid = mapped
            return update(Pg=f"{page} 0 R", MCID=str(mcid))
        return None

    def visit(node, inherited=None):
        nonlocal pruned
        require(node not in seen, "Repeated or cyclic structure element")
        seen.add(node)
        kind, value = doc.xref_get_key(node, "Pg")
        page_ref = xref(value) if kind == "xref" else inherited
        k_type, value = doc.xref_get_key(node, "K")
        if k_type == "xref" and doc.xref_object(xref(value)).startswith("["):
            k_type, value = object_value(doc, node, "K")
        if k_type == "null":
            retain = page_ref is not None and page_refs.get(page_ref) in kept and page_ref not in active
            pruned += not retain
            if retain:
                retained_nodes.add(node)
            return retain
        children = list(array_entries(value)) if k_type == "array" else [value]
        kept_children = []
        for item in children:
            if item.isdecimal():
                if mapped := content_reference(page_ref, int(item), node):
                    page, mcid = mapped
                    kept_children.append(item if page == page_ref else
                                         f"<< /Type /MCR /Pg {page} 0 R /MCID {mcid} >>")
                continue
            if item.startswith("<<"):
                match = re.search(r"/Type\s*/(MCR|OBJR)\b", item)
                require(match is not None, "Unsupported direct structure element")
                item_type = "/" + match[1]
            else:
                item_type = doc.xref_get_key(xref(item), "Type")[1]
            if item_type in ("/MCR", "/OBJR"):
                if updated := rewrite_reference(item, item_type, page_ref, node):
                    kept_children.append(updated)
            elif visit(xref(item), page_ref):
                kept_children.append(item)
        if not kept_children:
            pruned += 1
            return False
        if kind == "xref" and page_refs.get(page_ref) not in kept:
            doc.xref_set_key(node, "Pg", "null")
        if kept_children != children:
            doc.xref_set_key(node, "K", pdf_array(kept_children) if k_type == "array" else kept_children[0])
        retained_nodes.add(node)
        return True

    def parent_entries(node):
        kind, value = object_value(doc, node, "Nums")
        if kind == "array":
            pairs = list(array_entries(value))
            yield from zip(pairs[::2], pairs[1::2], strict=True)
        kind, value = object_value(doc, node, "Kids")
        if kind == "array":
            for item in array_entries(value):
                yield from parent_entries(xref(item))

    require(visit(root), "Tagged document structure became empty")
    source_parents = dict(parent_entries(tree))
    detached = 0
    # Some producers keep running headers in /NonStruct branches reachable
    # through the original parent tree. Preserve these branches in that tree.
    for n in kept.keys() | transfers.keys():
        page_ref = refs[n]
        kind, key = doc.xref_get_key(page_ref, "StructParents")
        if kind != "int" or key not in source_parents:
            continue
        value = source_parents[key]
        if not value.startswith("["):
            value = doc.xref_object(xref(value))
        owned = page_entries.get(page_ref, {})
        eligible = transfers[n][1] if n in transfers else active.get(page_ref)
        for mcid, item in enumerate(array_entries(value)):
            if item == "null" or mcid in owned or (eligible is not None and mcid not in eligible):
                continue
            node = xref(item)
            if node in seen:
                continue
            branch = node
            ancestry = {node}
            while True:
                kind, value = doc.xref_get_key(branch, "P")
                require(kind == "xref", "Detached structure element lacks a parent")
                parent = xref(value)
                if parent in retained_nodes:
                    break
                require(parent not in ancestry and parent not in seen, "Invalid detached structure branch")
                ancestry.add(parent)
                branch = parent
            require(doc.xref_get_key(branch, "S")[1] in ("/NonStruct", "/Artifact"),
                    "Detached structure branch requires inspection")
            kind, inherited = doc.xref_get_key(parent, "Pg")
            detached += int(visit(branch, xref(inherited) if kind == "xref" else None))

    require(transferred == {(n, mcid) for n, (_, remapped) in transfers.items() for mcid in remapped},
            "Transferred paragraph lost tagged content")
    for page_ref, ids in active.items():
        owners = set(page_entries.get(page_ref, {}))
        require(ids == owners, f"Tagged physical page {page_refs[page_ref]}: "
                f"MCIDs without owners {sorted(ids - owners)}, owners without MCIDs {sorted(owners - ids)}")
    require(all(doc.xref_get_key(ref, "StructParent")[0] == "null" or ref in annotation_entries
                for ref in annotations), "Retained annotation lost its structure parent")

    parent_nums = {key: f"{owner} 0 R" for key, (owner, _) in object_entries.items()}
    source_keys = (doc.xref_get_key(page.xref, "StructParents") for page in doc)
    used_keys = {*parent_nums, *(int(value) for kind, value in source_keys if kind == "int")}
    next_key = max(used_keys, default=-1) + 1
    expected = {}
    for n in kept:
        ref = refs[n]
        kind, value = doc.xref_get_key(ref, "StructParents")
        if not (entries := page_entries.get(ref)):
            if kind != "null":
                doc.xref_set_key(ref, "StructParents", "null")
            continue
        if kind == "null":
            value = str(next_key)
            next_key += 1
            doc.xref_set_key(ref, "StructParents", value)
        key = int(value)
        require(key not in parent_nums, "Conflicting page and annotation structure keys")
        array_ref = doc.get_new_xref()
        doc.update_object(array_ref, pdf_array(f"{entries[i]} 0 R" if i in entries else "null"
                                                for i in range(max(entries) + 1)))
        parent_nums[key] = f"{array_ref} 0 R"
        expected[kept[n]] = sorted(entries)
    doc.update_object(tree, "<< /Nums " + pdf_array(f"{k} {parent_nums[k]}" for k in sorted(parent_nums)) + " >>")
    doc.xref_set_key(root, "ParentTreeNextKey", str(next_key))
    return expected, set(object_entries), {"retained_tagged_pages": len(expected),
                                           "retained_annotation_tags": len(object_entries),
                                           "pruned_structure_elements": pruned,
                                           "preserved_detached_branches": detached,
                                           "transferred_mcid_count": len(transferred)}


def verify_pdf_structure(doc, expected, annotation_keys):
    root = xref(doc.xref_get_key(doc.pdf_catalog(), "StructTreeRoot")[1])
    tree = xref(doc.xref_get_key(root, "ParentTree")[1])
    pairs = list(array_entries(doc.xref_get_key(tree, "Nums")[1]))
    parents = {int(key): xref(value) for key, value in zip(pairs[::2], pairs[1::2], strict=True)}
    require(len(parents) * 2 == len(pairs), "Duplicate PDF structure parent key")
    found_pages = {}
    found_annotations = set()
    for page in doc:
        kind, key = doc.xref_get_key(page.xref, "StructParents")
        if kind != "null":
            parent = parents.pop(int(key), None)
            require(parent is not None, "Tagged page lacks a parent-tree entry")
            items = list(array_entries(doc.xref_object(parent)))
            ids = [i for i, value in enumerate(items) if value != "null"]
            require(all(doc.xref_get_key(xref(items[i]), "S")[0] == "name" for i in ids),
                    "Marked content references an invalid structure element")
            found_pages[page.number + 1] = ids
        for item in page_annotations(doc, page):
            kind, value = doc.xref_get_key(xref(item), "StructParent")
            if kind == "int":
                key = int(value)
                parent = parents.pop(key, None)
                require(parent is not None and doc.xref_get_key(parent, "S")[0] == "name",
                        "Tagged annotation lacks a structure owner")
                found_annotations.add(key)
    require(not parents and found_pages == expected and found_annotations == annotation_keys,
            "PDF structure parent tree differs from the retained content and annotations")


def signatures(page, cuts, bands, transfer=False):
    if not bands:
        return tuple(getter(page, cuts) for getter in (glyphs, image_items, vector_items))
    height = page.rect.height
    edges = sorted({0, height, *(y for band in bands for y in (band.top, band.bottom))})
    collected = [defaultdict(list) for _ in range(3)]
    for top, bottom in zip(edges, edges[1:]):
        band = next((b for b in bands if b.top == top), None)
        if transfer and band is None:
            continue
        other = [*cuts, fitz.Rect(0, 0, page.rect.width, top), fitz.Rect(0, bottom, page.rect.width, height)]
        for expected, getter in zip(collected, (glyphs, image_items, vector_items)):
            for key, positions in getter(page, other, band).items():
                expected[key].extend(positions)
    return tuple(collected)


def verify_page_navigation(page, planned, labels):
    require(page.get_label() == labels[page.number + 1], f"Incorrect PDF label on {page.number + 1}")
    actual = page.get_links()
    require(len(actual) == len(planned), f"Incorrect link count on {page.number + 1}")
    for got, expected in zip(actual, planned):
        require(got["kind"] == expected["kind"] and
                all(abs(a - b) < .05 for a, b in zip(got["from"], expected["from"])),
                f"Link rectangle or action changed on {page.number + 1}")
        if expected.get("nameddest"):
            require(got.get("nameddest") == expected["nameddest"] and got["page"] == expected["page"],
                    "Named link destination changed")
        elif expected["action"] == "/GoTo":
            require(got["page"] == expected["page"] and got["to"].distance_to(expected["to"]) < .05,
                    "Internal link destination changed")
        else:
            require(all(got.get(k) == expected.get(k) for k in ("uri", "file", "name", "page")),
                    "External link action changed")


def printed_number_end(lines, label, point, context):
    """Find an extracted run at its expected baseline and return the last glyph origin."""
    for chars in lines:
        for i, char in enumerate(chars):
            x, y = char["origin"]
            if char["c"] != label[0] or abs(x - point.x) > .10 or abs(y - point.y) > .10:
                continue
            end = i + len(label)
            if "".join(c["c"] for c in chars[i:end]) != label:
                continue
            if label.isdecimal() and end < len(chars) and chars[end]["c"].isdecimal():
                continue
            return fitz.Point(chars[end - 1]["origin"])
    raise ValueError(f"Cannot find printed number {label!r} at {point} on {context}")


def link_covers_number(link, point, end):
    rect = link["from"]
    return (link["kind"] in (fitz.LINK_GOTO, fitz.LINK_NAMED) and link.get("page", -1) >= 0
            and rect.x0 - .5 <= min(point.x, end.x) and max(point.x, end.x) <= rect.x1 + .5
            and rect.y0 - .5 <= point.y <= rect.y1 + .5)


def verify_printed_numbers(original, final, plan, kept, cuts, moves, transfer, labels, edits):
    planned = defaultdict(list)
    for item in plan.numbers:
        planned[item.page].append(item)
    counts = Counter({"folio": 0, "toc": 0, "index": 0, "prose": 0, "linked_references": 0})
    for n, items in planned.items():
        source = original[n - 1]
        page = final[kept[n] - 1]
        source_lines = [characters(line) for line in raw_lines(source)]
        final_lines = [characters(line) for line in raw_lines(page)]
        refs = {item.origin: ref for item, ref in edits.get(n, ())}
        has_references = any(item.role in ("toc", "index") for item in items)
        source_links = source.get_links() if has_references else ()
        final_links = page.get_links() if has_references else ()
        for item in items:
            context = f"source physical page {n} ({item.role})"
            start = fitz.Point(item.origin)
            source_end = printed_number_end(source_lines, item.old, start, context)
            dest = transfer[item.target].destination if item.target in transfer else item.target
            label = labels[kept[dest]]
            number, point = mapped_destination(n, start, kept, cuts, moves, transfer)
            require(number == kept[n], f"Printed number moved off {context}")
            if ref := refs.get(item.origin):
                point.x = ref.new_x
            end = printed_number_end(final_lines, label, point, f"final physical page {number} ({item.role})")
            counts[item.role] += 1
            if item.role not in ("toc", "index"):
                continue
            covering = [link for link in source_links if link_covers_number(link, start, source_end)]
            if not covering:
                continue
            targets = []
            for link in covering:
                if link["page"] != item.target - 1:
                    continue
                if link.get("nameddest"):
                    targets.append({**link, "page": kept[dest] - 1})
                elif mapped := mapped_destination(item.target, link["to"], kept, cuts, moves, transfer):
                    target_page, target_point = mapped
                    targets.append({"page": target_page - 1, "to": target_point})
            actual = [link for link in final_links if link_covers_number(link, point, end)]
            require(any(same_local_destination(link, target) for link in actual for target in targets),
                    f"Printed {item.role} number {label!r} does not link to its mapped destination on {context}")
            counts["linked_references"] += 1
    return dict(counts)


def folios_in_regions(page, regions):
    values = []
    for line in raw_lines(page):
        chars = characters(line)
        for match in re.finditer(r"(?<!\S)(?:[0-9]+|[ivxlcdm]+)(?!\S)", "".join(c["c"] for c in chars), re.I):
            first = fitz.Point(chars[match.start()]["origin"])
            if any(region.contains(first) for region in regions):
                values.append(match[0])
    return values


def verify_folio_presence(original, final, plan, kept, labels):
    regions = [fitz.Rect(rect) for rect in plan.folio_regions]
    require(all(not region.is_empty for region in regions), "Invalid folio baseline rectangle")
    for item in plan.numbers:
        if item.role == "folio":
            require(any(region.contains(fitz.Point(item.origin)) for region in regions),
                    f"Planned folio falls outside the confirmed regions on source physical page {item.page}")
    stamped = 0
    planned_folios = {item.page for item in plan.numbers if item.role == "folio"}
    for n, number in kept.items():
        before = folios_in_regions(original[n - 1], regions)
        after = folios_in_regions(final[number - 1], regions)
        require(before or n not in planned_folios, f"Cannot verify folio presence on source physical page {n}")
        require(len(before) <= 1, f"Ambiguous original folio on source physical page {n}")
        expected = [labels[number]] if before else []
        require(after == expected, f"Incorrect folio presence or value on final physical page {number}: "
                f"expected {expected}, got {after}")
        stamped += bool(before)
    return {"stamped": stamped, "unstamped": len(kept) - stamped}


def removed_image_digests(original, kept, cuts):
    removed_images = set()
    retained_images = set()
    for n, page in enumerate(original, 1):
        for image in page.get_image_info(hashes=True):
            group = retained_images if n in kept and not any(inside(fitz.Rect(image["bbox"]), rect)
                                                           for rect in cuts.get(n, ())) else removed_images
            group.add(image["digest"])
    return removed_images - retained_images



def prune_image_resources(doc, kept, removed_assets):
    """Remove shared resource aliases to promo assets with no retained placement."""
    removed = set()
    checked = {}
    resources = set()
    for n in kept:
        page = doc[n - 1]
        kind, value = doc.xref_get_key(page.xref, "Resources")
        resources.add((xref(value), "XObject") if kind == "xref" else (page.xref, "Resources/XObject"))
    for owner, key in sorted(resources):
        kind, value = object_value(doc, owner, key)
        if kind == "null":
            continue
        pairs = re.findall(r"(/[^\s<>/]+)\s*(\d+) \d+ R", value)
        require(kind == "dict" and not re.sub(r"/[^\s<>/]+\s*\d+ \d+ R|[<>\s]", "", value),
                "Unsupported XObject resource dictionary")
        for _, target in pairs:
            ref = int(target)
            if ref not in checked:
                checked[ref] = (doc.xref_get_key(ref, "Subtype")[1] == "/Image"
                                and fitz.Pixmap(doc, ref).digest in removed_assets)
            if checked[ref]:
                removed.add(ref)
        if any(checked[int(target)] for _, target in pairs):
            # Drop only the selected keys and keep original generations.
            dictionary = re.sub(r"(/[^\s<>/]+)\s*(\d+) \d+ R",
                                lambda match: "" if checked[int(match[2])] else match[0], value)
            doc.xref_set_key(owner, key, dictionary)
    return sorted(removed)


def verify(original, final, plan, kept, cuts, moves, transfer, snapshots, navigation, labels):
    names, links, outline = navigation[:3]
    require(not final.is_repaired and len(final) == len(kept), "Output has an unexpected page count or PDF error")
    found = final.resolve_names()
    require(found.keys() == names.keys(), "Unexpected named destinations")
    for name, (page, point, zoom) in names.items():
        got = found[name]
        actual_point = fitz.Point(got["to"]) * final[page - 1].transformation_matrix
        require(got["page"] == page - 1 and actual_point.distance_to(point) < .05
                and abs(got.get("zoom", 0) - zoom) < .001,
                f"Named destination changed: {name}")
    got_outline = final.get_toc(simple=False)
    require(len(got_outline) == len(outline), "Incorrect outline count")
    for got, expected in zip(got_outline, outline):
        detail, want = got[3], expected[3]
        require(got[:3] == expected[:3] and detail["kind"] == want["kind"]
                and bool(detail.get("collapse")) == bool(want.get("collapse"))
                and all(detail.get(k) == want.get(k) for k in ("color", "bold", "italic", "nameddest")),
                f"Outline entry changed: {expected[1]} ({got[:3]}, {expected[:3]}, "
                f"{detail.get('collapse')!r} / {want.get('collapse')!r})")
        if want["action"] == "/GoTo" and not want.get("nameddest"):
            require(detail["to"].distance_to(want["to"]) < .05, f"Outline coordinates changed: {expected[1]}")
    incoming = defaultdict(list)
    for n, band in transfer.items():
        incoming[band.destination].append(signatures(original[n - 1], cuts.get(n, ()), (band,), transfer=True))
    counts = Counter()
    promo = [re.compile(pattern, re.I) for pattern in plan.removed_text_patterns]
    retained_blanks = []
    for n, final_number in kept.items():
        source, page = original[n - 1], final[final_number - 1]
        require(page.rect == source.rect and page.rotation == source.rotation, f"Page geometry changed on {n}")
        if n in cuts:
            require(page.get_bboxlog(), f"Mark newly empty physical page {n} in empty_after_cuts")
        if is_blank(page):
            require(n in plan.keep_blank_pages, f"Unexpected blank final page {final_number} from source page {n}")
            retained_blanks.append(final_number)
        verify_page_navigation(page, links[final_number], labels)
        text = " ".join(page.get_text().split())
        require(not any(pattern.search(text) for pattern in promo), f"Removed text survives on final page {final_number}")
        expected = snapshots[n] if n in snapshots else signatures(source, cuts.get(n, ()), moves.get(n, ()))
        actual = signatures(page, (), ())
        for name, before, after, additions in zip(("glyphs", "images", "drawings"), expected, actual,
                                                   zip(*incoming[n], strict=True) if incoming[n] else ((), (), ())):
            combined = defaultdict(list, {key: list(points) for key, points in before.items()})
            for group in additions:
                for key, points in group.items():
                    combined[key].extend(points)
            verify_positions(combined, after, f"{name} on original physical page {n}")
            counts[name] += sum(map(len, after.values()))
    removed_images = removed_image_digests(original, kept, cuts)
    for xref in range(1, final.xref_length()):
        if final.xref_get_key(xref, "Subtype")[1] == "/Image":
            require(fitz.Pixmap(final, xref).digest not in removed_images,
                    f"Removed image still embedded at xref {xref}. Check shared image resources.")
    return {"status": "passed", "compared": dict(counts), "pages": len(final),
            "blank_pages_remaining": len(retained_blanks), "retained_blank_physical_pages": retained_blanks,
            "bookmarks": len(outline), "named_destinations": len(names), "links": sum(map(len, links.values()))}


def render_changes(original, final, kept, modified, renders):
    renders.mkdir(parents=True, exist_ok=True)
    result = []
    for number in sorted(modified):
        before = f"original-{number:03d}.png"
        original[number - 1].get_pixmap(matrix=fitz.Matrix(1.5, 1.5)).save(renders / before)
        row = {"page": number, "before": before}
        if number in kept:
            after = f"original-{number:03d}-final-{kept[number]:03d}.png"
            final[kept[number] - 1].get_pixmap(matrix=fitz.Matrix(1.5, 1.5)).save(renders / after)
            row["after"] = after
        result.append(row)
    return result


def clean(source, output, report_path, dry_run, renders):
    source, output, report_path = path_guard(source, output, report_path)
    with fitz.open(source) as original:
        require(original.is_pdf and not original.needs_pass and not original.is_repaired, "Expected a readable original PDF")
        plan = build_plan(original)
        digest = file_hash(source)
        require(plan.source_sha256 == digest, "Original fingerprint differs from the inspected PDF")
        kept, delete, cuts, moves, transfer = page_mapping(original, plan)
        rules = label_rules(plan, kept)
        labels = actual_labels(rules, len(kept))
        report = {
            "source": source.name, "source_sha256": digest, "pymupdf": fitz.VersionBind,
            "page_counts": {"original_physical": len(original), "final_physical": len(kept),
                            "body_and_index": len(kept) - kept[plan.body_start] + 1},
            "page_mapping": [
                {"physical": n, "original_pdf_label": p.get_label(), "final": kept.get(n),
                 "final_label": labels.get(kept.get(n)), "deletion": delete.get(n),
                 "transfer_destination": kept[transfer[n].destination] if n in transfer else None}
                for n, p in enumerate(original, 1)
            ],
            "redactions": [vars(cut) for cut in plan.cuts],
            "relocations": [vars(move) for move in plan.moves],
            "planned_numbers": [vars(number) for number in plan.numbers],
            "folio_regions": plan.folio_regions,
            "verification": {"status": "inspection only"},
        }
        if plan.target_page_count is not None:
            report["page_counts"].update(
                requested=plan.target_page_count,
                physical_difference=len(kept) - plan.target_page_count,
                body_difference=report["page_counts"]["body_and_index"] - plan.target_page_count,
            )
        for n in plan.empty_after_cuts:
            require(all(any(rect.contains(link["from"]) for rect in cuts[n])
                        for link in original[n - 1].get_links()),
                    f"Physical page {n} has a link outside the removed area")
        if dry_run:
            write_report(report_path, report)
            return
        require(all(original[n - 1].rotation == 0 for n in set(cuts) | set(moves)),
                "Adapt coordinate handling for rotated pages before cleanup")
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".clean-book-") as temp:
            stage = Path(temp) / output.name
            with fitz.open(source) as doc:
                edits = number_edits(doc, plan, kept, transfer, labels, cuts)
                snapshots = {}
                for n, items in edits.items():
                    page = doc[n - 1]
                    compare_lines(original[n - 1], page, [ref for _, ref in items],
                                  pattern=r"[0-9]+|(?<!\w)[ivxlcdmIVXLCDM]+(?!\w)")
                    snapshots[n] = signatures(page, cuts.get(n, ()), moves.get(n, ()))
                navigation = navigate(original, kept, cuts, moves, transfer, edits)
                detach_links(doc)
                transferred = relocate(doc, cuts, moves, transfer, plan.empty_after_cuts)
                install_navigation(doc, *navigation[:3], kept)
                changed = set(cuts) | set(moves) | {b.destination for b in transfer.values()}
                structure = update_pdf_structure(doc, kept, changed, transferred)
                removed_assets = removed_image_digests(original, kept, cuts)
                if removed_assets:
                    report["removed_image_resource_xrefs"] = prune_image_resources(doc, kept, removed_assets)
                for n in sorted(delete, reverse=True):
                    LOG.info("Delete physical page %d: %s", n, delete[n])
                    doc.delete_page(n - 1)
                doc.set_page_labels(rules)
                doc.save(stage, garbage=4, deflate=True, no_new_id=True, use_objstms=1)
            with fitz.open(stage) as final:
                LOG.info("Verifying staged PDF (%d physical pages)", len(final))
                report["verification"] = verify(original, final, plan, kept, cuts, moves, transfer,
                                                snapshots, navigation, labels)
                report["verification"]["printed_numbers"] = verify_printed_numbers(
                    original, final, plan, kept, cuts, moves, transfer, labels, edits)
                if plan.folio_regions:
                    report["verification"]["folio_presence"] = verify_folio_presence(original, final, plan, kept, labels)
                if structure is not None:
                    visible, keys, details = structure
                    verify_pdf_structure(final, visible, keys)
                    report["verification"]["pdf_structure"] = details
                LOG.info("Staged PDF verification passed")
                if renders is not None:
                    modified = set(cuts) | set(moves) | set(edits) | set(delete) | {b.destination for b in transfer.values()}
                    LOG.info("Rendering before-and-after pages for %d modified originals", len(modified))
                    pages = render_changes(original, final, kept, modified, renders)
                    report["renders"] = {"directory": str(renders.resolve()), "pages": pages}
                    LOG.info("Rendering complete (%d before, %d after)", len(pages),
                             sum("after" in page for page in pages))
            warnings = fitz.TOOLS.mupdf_warnings(reset=True).strip()
            require(not warnings, f"MuPDF reported warnings during cleanup: {warnings}")
            require(file_hash(source) == digest, "Original changed during processing")
            report["verification"]["source_hash_unchanged"] = True
            report["number_edits"] = [
                {"physical": n, "role": item.role, **ref.report()}
                for n, items in edits.items() for item, ref in items
            ]
            report["removed_links"] = navigation[3]
            report["removed_bookmarks"] = navigation[4]
            report["removed_named_destinations"] = sorted(original.resolve_names().keys() - navigation[0].keys())
            report["output"] = output.name
            report["output_sha256"] = file_hash(stage)
            stage.replace(output)
            write_report(report_path, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", default="full_book.pdf")
    parser.add_argument("output", nargs="?", default="cleaned_book.pdf")
    parser.add_argument("--report", type=Path, default=Path("cleanup_report.json"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--renders", type=Path, metavar="DIR")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        clean(args.source, args.output, args.report, args.dry_run, args.renders)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Cleanup failed: {error}\n")


if __name__ == "__main__":
    main()
