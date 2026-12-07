# Local registered pilot / UX follow-up

Stacked on PR #163, exact 5efcdcf8. Candidate only until parent exact-head independent review, required CI, scoped HIGH review and owner merge authorization.

- Shared trusted bootstrap for actual generated source registration, two planned clips, immutable accepted fixture, existing Store and separate export workspace. Existing HTTPS Playwright exercises the same bootstrap; no new API or production setting.
- Explicit `Start Registered Pilot.command` starts private localhost HTTPS on fixed port 8767, temporary per-session credentials, certificate, generated three-second H264/AAC source and a one-slot real FFmpeg batch. Requires dev deps, FFmpeg with libass, ffprobe, fontconfig, OpenSSL and UI build. Local self-signed certificate is not trusted automatically; no certificate installation or verification bypass. Session directory retained; no auto-delete. Do not run with real files. Actual Mac launch/physical device unverified.
- Frozen successful batch output may be viewed in one player using the existing hash-bound artifact route. Not live preview of an unsaved/edited revision.
- UX: ready projects first, compact view persisted, localized file chooser, closed advanced modules by default, one visible contextual tool panel, keyboard timeline seek. Existing mobile focus default already enabled and retained.
- Next: connect existing offline Autocut proposal and explicit acceptance to trusted local pilot, then revision-bound current preview and full workflow lifecycle. Existing fixed registered fixture is not the full source-to-proposal pipeline. No fake ready target, no paid/cloud call, no owner media. #95 remains excluded from integration; no new write endpoint in this slice.

The existing UI CI job also runs one bounded real local-launch smoke: freshly generated certificate/credentials, explicit certificate trust for the test client, anonymous denial, origin denial, actual registered editor and idle ledger inventory. No credential logging or extra workflow job. This checks Linux CI startup, not Mac certificate trust or device readiness.
