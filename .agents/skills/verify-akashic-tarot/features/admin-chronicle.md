# Admin Chronicle archive

Admin Chronicle (`admin.html`) lets a user browse saved tarot readings, filter readings by card name or spread title, inspect a visual spread replay with per-card orientation subtitles, switch between Dashboard/Readings/Decks/Settings/System views, and clear local records only after typing `CLEAR`.

## Sub-features

- `admin-list` renders saved readings from `/api/readings` with per-card name + upright/reversed chips.
- `admin-search` filters the reading list live via `#reading-search` and shows an empty state on misses.
- `admin-replay` renders the selected reading's visual spread replay and card details in `#reading-detail`.
- `admin-views` switches cleanly across `[data-admin-view="dashboard|readings|decks|settings|system"]`.
- `admin-clear-guard` refuses to clear the database unless the confirmation prompt receives exact text `CLEAR`.

## How to get to it (user POV)

- Click `查看全部 / View All` (`.history-db-link`) in the `Three.html` right-hand Recent Readings panel.
- Open `/admin.html` directly in the browser.

## Driving it with control_tarot.py

Preconditions:

- Isolated instance is launched with `--seed` and `control_tarot.py doctor --run-id <id>` returns `ok: true`.
- At least 2 seeded readings exist (`三张牌 / Past Present Future` and `基线测试牌阵 / Seeded Spread`).

- **Open Admin via Three.html link.** On `/Three.html?control=mouse`, click `.history-db-link` or navigate directly: `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py browser --run-id <id> goto /admin.html` and `... browser --run-id <id> wait --selector ".reading-row"`. The saved reading rows appear with card chips (`隐士 正`, `命运之轮 逆`, `太阳 正`).
- **Select a reading and inspect replay.** Click the first `.reading-row`. Run `... browser --run-id <id> click --selector ".reading-row"` and `... browser --run-id <id> wait --selector ".replay-card"`. `#reading-detail` renders the replay board and card images. Capture `admin-chronicle/replay.snapshot.json` and `admin-chronicle/replay.png`.
- **Filter with search (match).** Run `... browser --run-id <id> fill --selector "#reading-search" --value "太阳"`. Only the matching reading remains in `#reading-list`. Capture `admin-chronicle/search-match.snapshot.json`.
- **Filter with search (empty state).** Run `... browser --run-id <id> fill --selector "#reading-search" --value "不存在的牌名xyz"` and `... browser --run-id <id> wait --text "没有匹配记录"`. The empty-state message appears.
- **Clear search and switch views.** Run `... browser --run-id <id> fill --selector "#reading-search" --value ""`, then click `[data-admin-view="system"]` and wait for system health status. Capture `admin-chronicle/system-view.snapshot.json` and `admin-chronicle/system-view.png`.
- **Confirm read-only integrity.** Verify row count unchanged via `... db --run-id <id> --sql "SELECT COUNT(*) AS total FROM readings"`.

## Gotchas

- Clicking `#clear-readings` triggers a native browser `window.prompt()` asking for `CLEAR`; automated runs testing deletion must handle the confirmation boundary or test `DELETE /api/readings` only on a disposable verification DB (never on `data/tarot.sqlite3`).
- The `[data-admin-view="system"]` view probes `/api/interpret/health` and `/api/interpret/rag-status`; if local Ollama is stopped, it accurately reports Ollama down—this is expected, not a UI crash.
- Card chip names convert Chinese numerals (`一`–`十`) into Roman numerals (`I`–`X`) via `zhWithRoman()`, so search assertions on minor arcana should check rendered text carefully.
