# Agent telemetry inspector

Agent Telemetry (`telemetry.html`) lets a user inspect the persisted multi-step reasoning trace (`classify → retrieve → generate → critique → [revise / fallback]`) for any saved reading via reading ID input, `?rid=` URL query parameter, or the latest-reading shortcut.

## Sub-features

- `telemetry-load-id` loads and renders the most recent `agent_steps` trace for a reading ID entered into `#rid`.
- `telemetry-deeplink` auto-loads a trace when opening `/telemetry.html?rid=<reading_id>`.
- `telemetry-latest` fetches the latest reading via `#latest` (`最新一次`) and loads its trace.
- `telemetry-empty` shows a clear empty state when a reading has no recorded `agent_steps` (e.g., questionless fast-path reading).

## How to get to it (user POV)

- Open `/telemetry.html` directly and enter a reading ID into `#rid`, then click `加载 trace` (`#load`) or press `Enter`.
- Click `最新一次` (`#latest`) on `/telemetry.html`.
- Open a shareable link `/telemetry.html?rid=<reading_id>` directly.

## Driving it with control_tarot.py

Preconditions:

- Isolated instance is launched with `--seed` and `control_tarot.py doctor --run-id <id>` returns `ok: true`.
- `launch` output provides `seed.seededReadingId` (has a 4-step `agent_steps` trace) and `seed.seededPlainReadingId` (has 0 `agent_steps`).

- **Open telemetry page.** Run `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py browser --run-id <id> goto /telemetry.html` and `... browser --run-id <id> wait --selector "#rid"`. Page heading reads `Agent Telemetry`.
- **Load seeded trace by reading ID.** Fill `#rid` with `<seededReadingId>` and click `#load`: `... browser --run-id <id> fill --selector "#rid" --value "<seededReadingId>"`, `... browser --run-id <id> click --selector "#load"`, and `... browser --run-id <id> wait --selector ".step"`. Four `.step` cards appear in order (`classify`, `retrieve`, `generate`, `critique`) and URL updates to `?rid=<seededReadingId>`. Capture `agent-telemetry/trace-loaded.snapshot.json` and `agent-telemetry/trace-loaded.png`.
- **Verify deep link.** Run `... browser --run-id <id> goto /telemetry.html?rid=<seededReadingId>` and `... browser --run-id <id> wait --selector ".step"`. All 4 steps load automatically without clicking `#load`.
- **Verify empty-trace reading.** Load `<seededPlainReadingId>`: `... browser --run-id <id> fill --selector "#rid" --value "<seededPlainReadingId>"`, `... browser --run-id <id> click --selector "#load"`, and `... browser --run-id <id> wait --selector ".empty"`. An empty-state message appears instead of stale steps. Capture `agent-telemetry/trace-empty.snapshot.json`.
- **Verify backing DB rows.** Run `... db --run-id <id> --sql "SELECT step_index, step, model, ok FROM agent_steps WHERE reading_id = <seededReadingId> ORDER BY step_index ASC" --out agent-telemetry/db-trace.json`.

## Gotchas

- Clicking `#latest` (`最新一次`) picks the highest/most recent `reading_id` returned by `GET /api/readings?limit=1`. If the most recent reading is a plain spread or daily draw without a question, `#latest` legitimately renders the empty state rather than a trace.
- `--seed` creates a fixture `agent_steps` trace to verify telemetry UI rendering without requiring a running Ollama daemon; to verify live LLM-generated traces, run against a live Ollama instance (`qwen2.5:7b`) and complete a `保存后立即生成` consultation first.
- `telemetry.html` renders only the *most recent* `trace_id` for a given `reading_id`.
