# TranscriptionService — field feedback, Dec 12, 2026 (round 2)

From Daniel's user testing on Windows. **Daniel's instruction: do NOT process
these yet** (Dec 12, 2026 — he didn't want to spend more time on it that day).
Work them when he says go.

1. **Auto scroll doesn't work** in the user interface — the transcript view
   doesn't follow new lines as they arrive.
2. **When changing language view, clear and reset the words in the display** —
   switching languages should start from a clean display, not leave the
   previous language's lines in place.
3. **Only show the language selected.** Don't show English alongside the
   translation: when viewing the English transcription this produces duplicate
   blue and white chat bubbles for the same text. One language at a time —
   the one selected.
4. **Maximum text chunk question:** "Is there a way in the api to set a
   maximum text chunk? Sometimes it waits too long to translate a long
   paragraph."
   Answer given to Daniel Dec 12: yes — AssemblyAI's streaming API exposes
   turn-detection controls (end-of-turn confidence + min/max turn silence),
   so the wait before a chunk finalizes can be capped; the segment fallback
   path already caps segments by duration. When this round is processed,
   wire a sensible max-turn-silence into the streaming parameters and
   consider exposing it in the admin panel.

---

## Resolution — Dec 14, 2026 (Daniel said go)

1. **Auto-scroll:** root cause was the CSS `scroll-behavior: smooth` plus
   an `atBottom` flag maintained by scroll events — mid-animation scroll
   events read a stale position, flipped the flag off, and auto-scroll
   silently died for the rest of the session. Fixed by removing the smooth
   scrolling and measuring "near bottom" fresh at each append; the view
   follows only when already at the bottom (history reading is never
   yanked down).
2. **Language switch clears:** the tab handler now empties the display,
   restores the placeholder, and resets scroll, in addition to clearing
   the dedupe set.
3. **One language at a time:** the render rule is now strict — the English
   view shows only transcription events (the English "translation" event
   is a passthrough copy of the same line, which was the duplicate
   blue/white bubbles), and any other view shows only that language's
   translation events.
4. **Max chunk:** `max_turn_silence` is now passed to AssemblyAI's
   streaming parameters, configurable as `MAX_TURN_SILENCE_MS`
   (default 5000 ms, clamped 500–60000) from the admin panel's
   Configuration card; it applies on service start / config save.

Tests: `tests/test_round2.py` (27 checks: parser/config plumbing, Flask
smoke, round-1 regressions) and `tests/ui_test.js` (13 checks: the real
page script driven under a fake DOM) — all passing Dec 14, 2026.
Still unverifiable here, as with round 1: live AssemblyAI behavior and a
real Windows mic — Daniel's next live run is the end-to-end check.
