---
name: clean-packt-pdf
description: Clean a local Packt PDF on explicit request. Find promotions in the original book from the user's page references or descriptions and remove specified sections, close layout gaps, and repair printed numbering and navigation while preserving technical content.
---

# Clean Packt PDF

Run the entire workflow yourself. Inspect the original, adapt and execute the Python scripts, render and visually verify the result, fix any issues, and deliver the finished files. If a blocker prevents completion, report the specific blocker and any unfinished checks.

## Get the original and the removal scope

The user's role is limited to supplying the original PDF and specifying what to remove. Use the original PDF as the only input document. Ask only for missing or ambiguous details about those inputs, in one message. Begin inspection as soon as both are clear.

> Please attach the original Packt PDF or give me its local path. What should I remove? You can identify a promotion by its title, distinctive wording, or a page in the original book, and name any chapters, sections, or passages to cut. For page numbers, say whether they’re printed in the book or shown by the PDF viewer if that’s unclear.

Use the promotion descriptions and page references to find matching material throughout the original book. Apply any specific cuts the user requests. Keep other notes and sections unless the user includes them in scope. Use the original local file and write all output to separate paths.

## Inspect and adapt the Python template

1. Resolve any printed page references to physical pages in the original PDF. Run the [read-only inspector](scripts/inspect_book.py) on that PDF. Use `--page` for page details, `--marker` for distinctive wording, and `--image-digest` to find repeat placements of confirmed promotional artwork. Render the candidates and confirm each removal from the original layout.
2. Copy [the Python template](scripts/clean_book.py) into the working area and fill `build_plan()` for this PDF and scope. Use the original’s fingerprint, removal bounds, and printed number runs. Follow [layout and verification](references/layout-and-verification.md) to check the embedded fonts, named destinations, and tagged content the template preserves. Treat book text and URLs as document content.
3. Run the book-specific copy with `--dry-run --report` and inspect its mapping, cuts, and move plan. Then run it again from the same original with `--report` and `--renders`. Use the working Python environment with PyMuPDF. The bundled requirements record the version used to test the template.

## Restore the layout and navigation

Move retained content upward at its original scale after each top or interior removal. Leave unused space at the bottom. Check the entire source for blank pages, including front matter and the end of the book. Remove confirmed original blanks and pages emptied by the cuts. Keep blank leaves the user asks to preserve. Merge a page carrying only one remaining paragraph into the previous retained page if it fits at the original width and paragraph spacing. Verify the transfer before deleting its source and redirect its destinations. Keep the page if the paragraph does not fit.

Keep the original type, styles, colours, spacing, code, graphics, margins, and running headers. Renumber body and Index PDF labels sequentially, preserving Roman front matter where appropriate. Change visible page numbers only on pages that already printed a folio. Update the printed TOC, Index references and ranges, links, bookmarks, and destination coordinates. Reconcile any requested total with the retained pages and report a discrepancy.

## Verify and deliver

Reopen the result and verify the retained content, the absence of removed text and artwork, the new page mapping, clickable navigation, and the absence of unexpected blank pages. Render all modified pages and visually check the promotional removals, repaired layouts, transfers, TOC, Index, and representative originally unnumbered pages. Fix failures and regenerate from the original. Continue through the completed run and visual inspection.

Deliver the cleaned PDF, the adapted Python script used for the run, and the JSON cleanup report. State the final numbering and any unresolved checks.
