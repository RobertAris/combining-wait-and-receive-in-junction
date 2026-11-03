# Progress updates for Josh Fried

Open [index.html](index.html) locally in a browser. It is an offline report with
embedded styling and no external fonts, scripts, or services. The first update
is dated **2026-11-03** and reports project preparation, with no research results.
Preparing this page does not publish it or send it to the instructor.

## Update the page

1. Read [state](../handoff/state.md), [results](../handoff/results.md), relevant
   decisions/questions, and the raw evidence for any numbers you will report.
2. If continuing the same update, edit `section#current-update` and its date.
3. For a new update, preserve the old section inside a dated `<details>` in
   `section#history`, newest first. Give it a unique ID, a `<summary>` with its
   date/headline, and retain its original content. Change the archived section's
   `id` from `current-update` to a unique dated ID. Rename every descendant ID
   too, including `update-title`, `decisions`, and `decisions-title`, using a
   date prefix. Update their `aria-labelledby` and internal `href` references.
   The navigation's `#current-update` and `#decisions` must target the new current
   entry. Do not duplicate IDs or overwrite prior findings.
4. Write the new current update using the same content structure:
   - Date and main point; what changed since the previous update.
   - Decisions/questions for Josh Fried, with options and a recommendation when
     there is enough evidence. Say when no decision is needed.
   - Status: completed, in progress, planned, or blocked (who/what, since when).
   - Method, results/variation/limitations, and ordered next steps.
5. Refresh any project-level status text and navigation anchors. Add corrections
   in the new update with a link to the earlier claim; preserve the old record.

Keep the human-facing page concise. The detailed methods, commands, raw data,
and full result history remain in the repository. Do not relabel planned values
as measurements or report a successful run without its evidence.

## Links and figures

- Link results to the script, configuration, raw artifact, and figure that
  produced them. Use an immutable **pushed commit** when linking GitHub code.
- Project repository: `https://github.com/RobertAris/combining-wait-and-receive-in-junction`.
  No evidence-specific commit links exist yet; do not invent them.
- Store figures beside the page (for example `figures/`) when needed. Include
  alt text, units, run/repetition context, and captions explaining the finding.
- Content renders offline; external reference links require internet when
  followed. Local `../handoff/` links require the accompanying repository.

## Check before a meeting or sharing

- Open the current page in a browser. Check narrow and wide layouts, dark mode,
  heading order, tables, figures, links, and each archived disclosure.
- Check the print dialog. The page expands archived updates before printing
  and restores their original open/closed state afterward.
- Remove stale claims, empty sections, and missing-asset references. Verify
  every number against its source and keep failures/limitations visible.
- For a single-file share copy, embed any images as data URLs, replace local
  evidence links with accessible durable URLs or supply an accompanying archive,
  and save as `index_share.html`. Keep the editable source page and raw evidence.
  Such share copies are ignored by Git; review the copy before sharing it.
- Confirm access for private evidence links. Sending, uploading, or publishing
  requires a user request; no sharing action is part of page preparation.

No custom manager or HTML build tool is required. If repeated reporting makes
manual rollover cumbersome, add the smallest useful tool then, rather than
maintaining a copied lab-specific toolchain.
