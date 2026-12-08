# Unified consultation flow

The unified consultation flow lets a user start a structured tarot consultation (`general_reading`, `choice_compare`, `symbolic_message`) or open reading (`none`) from `Three.html`, validate consultation details, pick a spread and acquisition mode (`manual` or `three_d`), choose interpretation timing (`now`, `later`, `none`), enter cards with upright/reversed orientation, save atomically to SQLite, and inspect the saved record in `admin.html`.

## Sub-features

- `consult-open` opens the consultation dialog (`#consultation-flow`) from the topbar action button.
- `consult-validate` blocks advancing on invalid/short required fields and displays an inline status alert.
- `consult-manual-cards` searches the 78-card deck per slot, enforces upright/reversed selection, and disables duplicate cards across slots.
- `consult-save-atomic` persists reading + ordered cards + consultation atomically and displays `已保存` with the new `Reading #<id>`.
- `consult-cross-view` shows the newly saved consultation in `admin.html` and in SQLite `consultations` + `reading_cards`.
- `consult-cancel` closes the dialog via `#consultation-flow-close` without persisting an unfinished draft.

## How to get to it (user POV)

- Click `新咨询 / Consult` (`#new-reading-button`) in the `Three.html` topbar while in idle mode.
- Perform the `OPEN` hand gesture in camera mode while in idle mode (requires camera hardware; mouse mode uses the topbar button).

## Driving it with control_tarot.py

Preconditions:

- Isolated instance is launched with `--seed` and `control_tarot.py doctor --run-id <id>` returns `ok: true`.
- Browser is at `/Three.html?control=mouse` (mouse mode skips camera permission prompt).

- **Open dialog.** Click `新咨询 / Consult`. Run `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py browser --run-id <id> click --selector "#new-reading-button"` and `... browser --run-id <id> wait --text "选择咨询类型"`. The dialog `#consultation-flow` appears with `无特定问题 / Open Reading` and the 3 structured modules.
- **Select structured module.** Choose `普通咨询`. Run `... browser --run-id <id> click --selector "[data-flow-action='type-general_reading']"` and `... browser --run-id <id> wait --selector "#consultation-module-userQuery"`. The `咨询细节` step opens with required question field and style selector.
- **Verify validation guard.** Fill a 2-character question (`太短`) and click `选择牌阵`. Run `... browser --run-id <id> fill --selector "#consultation-module-userQuery" --value "太短"` and `... browser --run-id <id> click --selector "[data-flow-action='details-next']"`. An error status appears (`问题长度至少需要 4 个字符`) and the wizard stays on `咨询细节`.
- **Fill valid details and advance.** Run `... browser --run-id <id> fill --selector "#consultation-module-userQuery" --value "未来半年我的职业成长重点在哪里？"` and `... browser --run-id <id> click --selector "[data-flow-action='details-next']"` and `... browser --run-id <id> wait --text "牌阵与取牌方式"`.
- **Select spread and manual mode.** Choose `三张牌` and `手动录入`, then advance. Run `... browser --run-id <id> click --selector "[data-flow-action='spread-three_timeline']"`, `... browser --run-id <id> click --text "手动录入"`, `... browser --run-id <id> click --text "解读安排"`, and `... browser --run-id <id> wait --text "何时解读"`.
- **Select save-for-later timing.** Choose `稍后再生成` and start card entry. Run `... browser --run-id <id> click --text "稍后再生成"`, `... browser --run-id <id> click --text "开始取牌"`, and `... browser --run-id <id> wait --text "手动录入牌面"`.
- **Enter 3 distinct cards with orientation.** For slot 1 search `愚者` and click `0 · 愚者 / The Fool`; for slot 2 search `月亮` and click `18 · 月亮 / The Moon`, then set slot 2 reversed with `--text "逆位" --nth 1`; for slot 3 search `星星` and click `17 · 星星 / The Star`. Capture mid-flow action proof: `... browser --run-id <id> snapshot --out consultation-flow/manual-cards.snapshot.json` and `... browser --run-id <id> screenshot --out consultation-flow/manual-cards.png`. Confirm `确认牌面` becomes enabled and click it.
- **Confirm and save.** Click `保存并继续`. Run `... browser --run-id <id> click --selector "[data-flow-action='save']"` and `... browser --run-id <id> wait --selector "#consultation-result-title"`. Heading reads `已保存` with `Reading #<n>`. Capture result proof: `... browser --run-id <id> snapshot --out consultation-flow/saved.snapshot.json` and `... browser --run-id <id> screenshot --out consultation-flow/saved.png`.
- **Verify side effects in SQLite and Admin.** Run `... db --run-id <id> --sql "SELECT c.id, c.reading_id, c.module_type, c.input_mode, c.user_query, COUNT(rc.id) AS card_count FROM consultations c JOIN reading_cards rc ON rc.reading_id = c.reading_id GROUP BY c.id ORDER BY c.id DESC LIMIT 2" --out consultation-flow/db-consultations.json`. Navigate to `/admin.html`, wait for `.reading-row`, capture `consultation-flow/admin-confirm.snapshot.json` and `consultation-flow/admin-confirm.png`, and confirm the new reading appears with `愚者 正`、`月亮 逆`、`星星 正` chips.

## Gotchas

- `#new-reading-button` exists in static HTML before `Three.js` and `js/main.js` finish `init()`. `control_tarot.py launch` waits for `#new-reading-button[data-intent]` automatically; after any manual `browser goto /Three.html?control=mouse`, wait for `#new-reading-button[data-intent="OPEN_CONSULTATION"]` before clicking.
- Each selected manual slot renders its own `正位` and `逆位` buttons; when toggling orientation on slot N (where earlier slots already have cards selected), pass `--nth <index>` (0-based among selected slots) so `click` targets the intended card.
- Selecting `保存后立即生成` requires a running local Ollama server (`qwen2.5:7b`) or configured OpenRouter API key; without one, generation fails at the external LLM boundary even though the reading was saved. Report that precondition explicitly rather than weakening the check.
- `choice_compare` restricts spreads to `choice_six` (6 cards) and `symbolic_message` restricts spreads to `symbolic_message_three` (3 cards); attempting other spreads fails validation by design.
- After opening `Three.html` without `?control=mouse`, `#control-chooser` overlays the page until the user picks a control mode. Always pass `?control=mouse` or click `[data-control-mode="mouse"]` first.
- `input[aria-label="搜索第 N 个位置的牌"]` filters cards on `input` event; always use `browser fill` (which dispatches `input` + `change`) rather than mutating `.value` directly.
