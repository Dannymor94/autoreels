# FUNC-01A — source-anchored spelling corrections

Immutable correction set bound to a digest of original source words; project onto trusted reproduced simple-body cues using original sentence/word indices. Preserve timing, emphasis and speech evidence; reject ambiguous/stale anchors and ASS escape tokens. Existing remove/reorder/trim proposals accept the optional correction set; OFF behavior unchanged. Caller binds exact media/project/revision. Corrections can remain in the set while a sentence is omitted. No persisted mixed history yet.

Next FUNC-01B: revision-level correction state, exact CAS, undo/redo, API and browser preview/export. FUNC-02: bounded style contract in render identity, no global config mutation, verify ASS and browser output. No real media or new dependencies.

R2: canonical package is `autoreels.orchestr`, not `autoreels.orchestrator`. Keep original path. ManualPlan now retains private original transcript keys alongside the exact existing cue sort order; projection refuses provenance mismatch even when visible words are identical. New targeted tests included in catalog-contract CI. Manifest schema and default caption order unchanged.
