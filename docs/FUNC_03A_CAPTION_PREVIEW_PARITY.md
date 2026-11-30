# FUNC-03A — shared styled-caption painter

The explicit classic/accent/minimal/custom styles now use a single Canvas 2D painter in the saved-cut browser MP4 and the synthetic editor preview. Logical frame 96x160, matching font, anchor, text fitting width, stroke and background. Preview uses a 3x backing canvas to retain legibility; accessible text remains available. The previously divergent CSS nowrap/overflow path no longer clips long explicit-style captions. If no 2D canvas exists, the preview falls back to CSS; this is not parity evidence. The legacy absent-style appearance and output remain unchanged.

Targeted existing browser smoke checks painted accent preview, long corrected word fitted inside the canvas, custom color in actual decoded MP4. No new dependencies, no owner media. This is browser fixture parity, not pixel-exact parity with FFmpeg/libass, real fonts, production resolutions, or physical phones. Full cross-renderer acceptance remains open.
