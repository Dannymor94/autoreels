# UX-SIMPLE-01 / WORK-05B

Owner GO #168. Base 18d5a6cb. A1 is a UI-only slice, not a functional release.

- Shared hash route #/add or #/add/editor; closes to origin, uses existing registered-editor leave guard. File selection is transient and no resume of a vanished File. Global Editor navigation no longer jumps to an unrelated last reviewed clip. Existing saved clip route remains addressable.
- Library “Мои видео”, primary “Добавить видео”, settings gear, test queue only through diagnostics (old route remains addressable). Explicit demo mode. No fake live jobs or unsupported actions in file picker.
- Single-screen browser-local preview; no server write/transfer. Separate timeout from inability to decode. A late successful metadata event can recover a timeout; never infer corruption from a browser event. No claim that real source is registered.
- Generated proposal “Редактировать ролик” still uses exact explicit proposal identity and accepted revision, no re-ranking. Score/label in details. Existing export/frozen revision unchanged.
- Existing Playwright scenarios updated for changed UI only: same file picker both origins, no writes, no unsupported launch or target selection, dirty navigation protection, same actual registered proposal acceptance and render. Existing mandatory CI remains. No owner UAT for A1 alone.

## A2/B: local source bridge design, separate HIGH CODE GO
- Local desktop only first; capability derived from actual trusted runtime (not browser codec or synthetic inventory). Source original not modified. Keep existing synthetic cap/profile untouched.
- Prefer explicitly authorized streamed import to isolated local workspace, no arbitrary path endpoint or browser-supplied filesystem destination; server bound to owner-only loopback HTTPS. Admission binds content identity, bounded length, streaming digest, disk reservation/free-space floor, atomic publication with fsync, cleanup of incomplete staging; no unbounded in-memory read. Size limit and retention are explicit policy decisions, not bypass of fixture caps. Do not copy real owner files before MEDIA GO.
- Probe with bounded ffprobe subprocess, trusted executable and fixed arguments, timeouts, validate video stream/finite duration; differentiate corrupt/unsupported/probe timeout. Optional local proxy is separately derived artifact, not source identity; no automatic overwrite or upload.
- Reuse existing source binding/ledger and deterministic CLI; no second planner or competing mutable head. Before real ASR/cloud/provider execution require explicit data/provider/cost consent. Use generated fixtures (including large/varied codecs) first. Separate scoped review required for new admission/write/execution endpoints. No runtime changes in A1.
- C: proposals and editor/export attached to saved source; real progress, recoverable errors, no fake percentages; show only verified capabilities. D: one integrated Mac UAT with actual supported workflow, not another cosmetic pilot.
