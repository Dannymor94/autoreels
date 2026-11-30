# UI V2.1 — screenshot review, 2026-11-30

Reviewed actual CI gallery from #133, artifact 15351494108 (19 shots at 390/1440 px). Current implementation is newer (#134, #135); review applies to shared layout. Source synthetic images are not representative production footage; do not score content quality or codec readiness from black/colored placeholders.

## Prioritized findings and actions

| ID | Priority | Evidence in gallery | Action / acceptance |
|---|---|---|---|
| UX-R01 | P0 | 390-01/02 and 390-09, long mock display name occupies many lines | 2-line visual clamp; full name retained for accessibility/rename/overview expansion |
| UX-R02 | P0 | 390-04 top commands occupy ~145px; verbose export and fullscreen buttons | Compact 44px icon controls, short Export label, stable accessible names and titles |
| UX-R03 | P0 | 390-04 focus preview and timeline do not span full width; sticky tools overlap lower tracks | Full-width disjoint stage and tool rows, bounded scroll inside stage and tool content; no overlap, closed/open acceptance |
| UX-R04 | P0 | 390-05 opened text covers timeline and part of player | Same disjoint regions; maintain text mode independent of auto/manual, no lost revisions. On short screens stage may scroll |
| UX-R05 | P0 | 390-06/07 export 1398/1507px, repeated format/capability prose and two primary buttons | Condense actual profile/targets, one dominant action after success, highlight Editor not Settings, preserve stale refusal |
| UX-R06 | P1 | 1440-03/04 editor uses small preview and large surrounding empty areas | Wider desktop workbench, larger portrait preview, later full-width timeline with clip strip |
| UX-R07 | P1 | 390-10 / 1440-10 review screen stacks player, variants, evaluation | Later simplify review controls and unify clip switching, keep acceptance vs export separate |
| UX-R08 | P1 | Advanced details, revision labels and technical text interrupt common workflows | Progressive disclosure: normal settings vs diagnostics, concise module presets and per-module controls |
| UX-R09 | P1 | 390-09 small clip posters and cramped toolbar | Better clip grid density, thumbnail fallback and explicit actions; no fake imagery |
| UX-R10 | P2 | 390-08 jobs generally clear; "Завершены" wraps | Minor typography/spacing only |

First revision R01–R06: source and overview title clamp, shorter command toolbar, larger preview, bounded mobile focus stage and lower tools, compact export. Preserve existing domain contracts, settings and demo gating. Existing browser acceptance checks non-overlap, title clamp, actual render, saved revisions and five widths; physical phone and visual confirmation remain required. No real media, no new dependencies. Do not mark subtitle styles or unified spelling ready; contract work remains.

Next: validate screenshots of R01–R06, then R07–R09 and simplified automation/presets. User priority mobile-first; pause additions of new visible complexity until layout review.
