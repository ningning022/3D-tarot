# Akashic Tarot verification map

This directory is the maintained source for verifying the user-facing behavior of Akashic Tarot. Read this index before driving the app, then follow the matching feature file as the recipe.

## Baseline preconditions

- Launch an isolated instance via `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py launch --run-id <run-id> --seed`.
- Confirm the instance uses a disposable SQLite DB under `<temp>/akashic-verify-<run-id>/tarot.sqlite3` and never touches `data/tarot.sqlite3`.
- Baseline `--seed` creates:
  - One structured `general_reading` consultation (`三张牌 / Past Present Future`: 隐士 正位、命运之轮 逆位、太阳 正位) with a 4-step seeded `agent_steps` trace on its `readingId`.
  - One plain spread reading (`基线测试牌阵 / Seeded Spread`, 1 card: 隐士 正位).
- Run `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py doctor --run-id <run-id>` and require `ok: true` before driving any journey.
- Never drive an instance that was not started by this verification run.

## Driving conventions

- Start every recipe from the baseline state unless its preconditions state otherwise.
- Prefer stable handles (`#id`, `[data-flow-action]`, `[data-admin-view]`, `aria-label`, visible button labels, and route paths) over coordinates or DOM index positions.
- Pass all Chinese text through `control_tarot.py` (which explicitly encodes UTF-8 bytes on Windows per `AGENTS.md`).
- Wait on observable UI state (`browser wait --selector ...` or `--text ...`), never arbitrary fixed sleeps.
- Always run `control_tarot.py cleanup --run-id <run-id>` at the end of a run (including after failed attempts). Cleanup never removes proof artifacts under `tmp/verify-akashic-tarot/<run-id>/`.

## Proof and skip reporting

- Capture both the user action (or mid-flow state) and the resulting state, not only the final screen.
- UI proof includes a DOM/ARIA JSON snapshot (`browser snapshot --out ...`) and a PNG screenshot (`browser screenshot --out ...`) showing page identity and visible state.
- Mutation proof includes a second user-facing view (`admin.html` or page reload) plus a read-only SQLite check (`control_tarot.py db --sql ...`) or `localStorage` verification.
- Record the feature ID and entry point used alongside every artifact.
- Report an unreachable path (for example live Ollama streaming when Ollama is not running) with the exact command attempted and the unmet precondition. Never weaken a journey or claim a skipped entry point was verified through another path.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior. It then uses exactly four H2 sections in this order:

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with control_tarot.py` starts with `Preconditions:` and uses labeled bullets that pair each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

Keep implementation details out of the map. Name only user paths, stable handles, required state, commands, and observable proof.

## Features

- [Unified consultation flow](./consultation-flow.md) covers opening a new consultation, choosing a module or open reading, validating details, entering manual cards with orientation, persisting atomically to SQLite, and confirming the record in `admin.html`.
- [Admin Chronicle archive](./admin-chronicle.md) covers listing saved readings, searching by card or title, inspecting the visual spread replay, switching admin views, and guarding database wipe with `CLEAR`.
- [Daily draw & theme persistence](./daily-draw-and-theme.md) covers expanding the daily draw card, proving once-per-day persistence, toggling Dark/Light theme via button and keyboard `t`, and verifying cross-page theme persistence.
- [Agent telemetry inspector](./agent-telemetry.md) covers loading an agent reasoning trace in `telemetry.html` by reading ID, `?rid=` deep link, and the latest-reading shortcut, plus empty-trace behavior.
