# Daily draw & theme persistence

Daily draw automatically generates and persists one unique tarot card per local calendar date, while the dark/light theme toggle updates stage styling immediately and persists across `Three.html` and `admin.html` via `localStorage("akashic-theme")`.

## Sub-features

- `daily-draw-mount` creates or loads today's unique daily draw record on page load and renders it inside `#daily-draw`.
- `daily-draw-toggle` expands and collapses `#daily-draw-body` via `.daily-draw-toggle` (`aria-expanded`).
- `daily-draw-idempotent` returns the exact same card across page reloads for the same local date.
- `theme-toggle-button` switches `document.documentElement.dataset.theme` between `dark` and `light` via `#theme-toggle`.
- `theme-toggle-keyboard` toggles theme when pressing `t` outside editable fields.
- `theme-cross-page` preserves the chosen theme when navigating from `Three.html` to `admin.html`.

## How to get to it (user POV)

- Click `每日一牌 / Daily Draw` (`.daily-draw-toggle`) in the `Three.html` left rail to expand today's card.
- Click the sun/moon icon (`#theme-toggle`) in the topbar of `Three.html` or `admin.html`, or press `t` on the keyboard.

## Driving it with control_tarot.py

Preconditions:

- Isolated instance is launched and `control_tarot.py doctor --run-id <id>` returns `ok: true`.
- Browser is loaded at `/Three.html?control=mouse`.

- **Expand daily draw.** Click `.daily-draw-toggle`. Run `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py browser --run-id <id> click --selector ".daily-draw-toggle"` and `... browser --run-id <id> wait --selector "#daily-draw .daily-card"`. Today's card name, orientation, and image appear. Capture `daily-theme/daily-open.snapshot.json` and `daily-theme/daily-open.png`.
- **Verify SQLite daily uniqueness.** Run `... db --run-id <id> --sql "SELECT id, kind, template_key, reading_date FROM readings WHERE kind = 'daily'" --out daily-theme/db-daily.json`. Exactly 1 `daily_draw` row exists for today. Reload `/Three.html?control=mouse` and confirm the row count stays 1 and the same card renders.
- **Toggle theme via button.** Record initial theme with `... browser --run-id <id> eval --expr "document.documentElement.dataset.theme"`, then click `#theme-toggle`: `... browser --run-id <id> click --selector "#theme-toggle"`. Verify `document.documentElement.dataset.theme` flipped and `localStorage.getItem('akashic-theme')` matches. Capture `daily-theme/theme-toggled.png` and `daily-theme/theme-toggled.snapshot.json`.
- **Toggle theme via keyboard `t`.** Run `... browser --run-id <id> press --key t`. Verify `document.documentElement.dataset.theme` flips back. Press `t` once more to keep the chosen theme.
- **Verify cross-page persistence.** Navigate to `/admin.html`: `... browser --run-id <id> goto /admin.html`. Verify `document.documentElement.dataset.theme` matches the theme selected on `Three.html`, and capture `daily-theme/admin-theme.snapshot.json` and `daily-theme/admin-theme.png`.

## Gotchas

- Pressing `t` while focus is inside an `<input>`, `<textarea>`, or `<select>` types the character rather than toggling theme. Blur or focus the page body first.
- `#daily-draw-body` starts collapsed (`hidden` attribute set, `aria-expanded="false"`). Always click `.daily-draw-toggle` before asserting visibility or taking screenshots of the daily card.
- Daily draw uses the browser's local calendar date (`YYYY-MM-DD`), not UTC; compare against the browser's local date if verifying near midnight.
