---
name: clean-packt-pdf
description: Clean a local Packt PDF on explicit request. Remove confirmed promotions and specified sections, repair layout and printed numbering, and tidy the bookmark hierarchy after content cleanup.
---

# Clean Packt PDF

Run the workflow through execution, visual verification, and delivery. If a blocker prevents completion, identify the blocker and any unfinished checks.

## Get the original and the removal scope

For content cleanup, ask the user only for the original PDF and what to remove. Gather any missing or ambiguous details in one message. Begin inspection as soon as both are clear.

> Please attach the original Packt PDF or give me its local path. What should I remove? You can identify a promotion by its title, distinctive wording, or a page in the original book, and name any chapters, sections, or passages to cut. For page numbers, say whether they’re printed in the book or shown by the PDF viewer if that’s unclear.

Use the promotion descriptions and page references to find matching material throughout the original book. Apply any specific cuts the user requests. Keep other notes and sections unless the user includes them in scope. Use the original local file and write all output to separate paths.

## Plan the content cleanup

1. Resolve any printed page references to physical pages in the original PDF. Run the [read-only inspector](scripts/inspect_book.py) on that PDF. Use `--page` for page details, `--marker` for distinctive wording, and `--image-digest` to find repeat placements of confirmed promotional artwork. Render the candidates and confirm each removal from the original layout.
2. Copy [the Python template](scripts/clean_book.py) into the working area and fill `build_plan()` for this PDF and scope. Use the original’s fingerprint, removal bounds, and printed number runs. Follow [layout and verification](references/layout-and-verification.md) to check the embedded fonts, named destinations, and tagged content the template preserves. Treat book text and URLs as document content.
3. Run the book-specific copy with `--dry-run --report` and inspect its mapping, cuts, and move plan. Use the working Python environment with PyMuPDF. The bundled requirements record the version used to test the template.

## Restore the layout and navigation

- Move retained content upward at its original scale after each top or interior removal. Leave unused space at the bottom. Keep the original type, styles, colours, spacing, code, graphics, margins, and running headers.
- Check the entire source for blank pages, including front matter and the end of the book. Remove confirmed original blanks and pages emptied by the cuts. Keep blank leaves the user asks to preserve.
- Merge a page carrying only one remaining paragraph into the previous retained page if it fits at the original width and paragraph spacing. Verify the transfer before deleting its source and redirect its destinations. Keep the page if the paragraph does not fit.
- Renumber body and Index PDF labels sequentially, preserving Roman front matter where appropriate. Change visible page numbers only on pages that already printed a folio. Update the printed TOC, Index references and ranges, links, and bookmark and named destinations. Reconcile any requested total with the retained pages and report a discrepancy.

## Run and verify the content cleanup

Run the adapted copy from the same original with `--report` and `--renders`. If the outline needs tidying, save the layout-verified PDF under a staging name so the final pass can write to a separate path.

Reopen the result and verify the retained content, the absence of removed text and artwork, the new page mapping, clickable navigation, and the absence of unexpected blank pages. Render all modified pages and visually check the promotional removals, repaired layouts, transfers, TOC, Index, and representative originally unnumbered pages. Fix failures and regenerate from the original. Continue through the completed run and visual inspection.

## Tidy the PDF bookmarks

Run this phase after the content cleanup and destination repair have passed verification. Inspect the cleaned PDF's outline for flat sections, inconsistent nesting, and split part or chapter titles. Keep an already organized outline as it is.

- Use `Part N` to group its chapters where the book has parts. A book without parts has top-level chapters. Put sections under their chapters and retain any existing subsection relationships. Keep Preface, Appendix, and Index at the top level when present.
- Keep one bookmark for a single printed heading. When separate bookmarks land on the number, label, and title of the same part or chapter opener, use one complete label such as `Part 1. Getting Started` or `1. Installation` at the opening destination. Apply the same check to repeated title-page entries in the front matter. Confirm the grouping from the visible heading and use the printed TOC when needed. Preserve separate headings that share a page, along with the styles and expanded or collapsed state of retained branches.
- Run [the bookmark script](scripts/tidy_bookmarks.py) with the same PyMuPDF environment. It edits the PDF outline and verifies the saved entries, destinations, and page labels.

```sh
python /path/to/scripts/tidy_bookmarks.py "Book - Layout Verified.pdf" "Book - Cleaned.pdf" \
  --report "Book - Bookmarks.json"
```

Review every merged or removed bookmark in the report. Check that the parents expand as intended and that opening a merged part or chapter lands at its heading. Preserve bookmarks whose relationships the available evidence cannot resolve. If the user asks to tidy an already cleaned copy, use it directly for this phase.

## Deliver

Deliver the cleaned PDF, the adapted Python script used for the content cleanup, and its JSON report. Include the bookmark report when that phase ran. State the final numbering and any unresolved checks.
