#!/usr/bin/env python3
"""Print a read-only Packt PDF inventory as JSON."""
from __future__ import annotations

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import re
import sys

import pymupdf as fitz


PROMOTION = re.compile(
    r"free benefits with your book|unlock (?:your exclusive benefits|this book|your book)"
    r"|(?:get this book['’]s|download the) pdf version|packt reader|ai code explainer"
    r"|share your thoughts|other books you may enjoy|packtpub\.com/unlock",
    re.I,
)
POSSIBLE_FOLIO = re.compile(r"\d+|[ivxlcdm]+", re.I)


def encode_pdf_value(value):
    if isinstance(value, (fitz.Point, fitz.Rect, fitz.Matrix, fitz.Quad)):
        return list(value)
    raise TypeError(f"Cannot encode PDF value of type {type(value).__name__}")


def summarize(page, promotion):
    text_blocks = page.get_text("blocks", flags=fitz.TEXTFLAGS_BLOCKS & ~fitz.TEXT_PRESERVE_IMAGES)
    folios = []
    for x0, y0, x1, y1, text, *_ in text_blocks:
        lines = text.splitlines()
        if y1 > 72 and y0 < page.rect.height - 55:
            continue
        values = [line.strip() for line in lines if POSSIBLE_FOLIO.fullmatch(line.strip())]
        if values:
            folios.append({"bbox": [x0, y0, x1, y1], "text": values})
    text = " ".join(" ".join(b[4].split()) for b in text_blocks)
    links = page.get_links()
    paint = page.get_bboxlog()
    return {
        "physical_page": page.number + 1,
        "pdf_label": page.get_label() or None,
        "rect": page.rect,
        "rotation": page.rotation,
        "text_block_count": len(text_blocks),
        "link_count": len(links),
        "paint_count": len(paint),
        "possible_blank": not (text_blocks or paint or links or page.first_annot or page.first_widget),
        "possible_folios": folios,
        "promotion_markers": sorted({m[0].casefold() for m in promotion.finditer(text)}),
    }


def image_details(image):
    return {**image, "digest": image["digest"].hex()}


def inspect_page(page, doc, promotion):
    return {
        **summarize(page, promotion),
        "page_xref": page.xref,
        "transformation_matrix": page.transformation_matrix,
        "media_box": page.mediabox,
        "crop_box": page.cropbox,
        "content_streams": [
            {"xref": ref, "decoded_bytes": len(doc.xref_stream(ref))} for ref in page.get_contents()
        ],
        "text": page.get_text("rawdict", flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES),
        "fonts": page.get_fonts(full=True),
        "placed_images": [image_details(image) for image in page.get_image_info(xrefs=True)],
        "drawings": page.get_drawings(),
        "links": page.get_links(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--page", action="append", type=int, metavar="PHYSICAL_PAGE",
                        help="add object details for a one-based physical page (repeatable)")
    parser.add_argument("--marker", action="append", default=[], metavar="TEXT",
                        help="literal promotion text to find in the original PDF (repeatable)")
    parser.add_argument("--image-digest", action="append", default=[], metavar="HEX",
                        help="find all placements of a confirmed image from placed_images (repeatable)")
    args = parser.parse_args()
    if any(not re.fullmatch(r"[0-9a-fA-F]{32}", digest) for digest in args.image_digest):
        parser.error("--image-digest needs a 32-digit hexadecimal image digest")
    image_digests = {bytes.fromhex(digest) for digest in args.image_digest}
    markers = [re.escape(" ".join(value.split())) for value in args.marker if value.strip()]
    promotion = re.compile("|".join([*sorted(markers, key=len, reverse=True), PROMOTION.pattern]), re.I)

    try:
        with args.source.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        with fitz.open(args.source) as doc:
            if not doc.is_pdf or doc.needs_pass:
                raise ValueError("Expected a readable PDF")
            selected = sorted(set(args.page or ()))
            if any(not 1 <= number <= len(doc) for number in selected):
                raise ValueError(f"Physical pages run from 1 to {len(doc)}")
            result = {
                "source": args.source.name,
                "source_sha256": digest,
                "pymupdf": fitz.VersionBind,
                "physical_page_count": len(doc),
                "page_labels": doc.get_page_labels(),
                "outline": doc.get_toc(simple=False),
                "pages": [summarize(page, promotion) for page in doc],
            }
            if selected:
                result["page_details"] = [inspect_page(doc[number - 1], doc, promotion) for number in selected]
            if image_digests:
                result["matching_images"] = [
                    {"physical_page": page.number + 1, **image_details(image)}
                    for page in doc for image in page.get_image_info(xrefs=True)
                    if image["digest"] in image_digests
                ]
            json.dump(result, sys.stdout, ensure_ascii=False, indent=2, default=encode_pdf_value)
            print()
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Inspection failed: {error}\n")


if __name__ == "__main__":
    main()
