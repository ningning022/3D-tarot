---
name: verify-akashic-tarot
description: End-to-end verification skill for Akashic Tarot (3D Web UI, Admin Chronicle, Agent Telemetry, Python HTTP API, and SQLite persistence). Use whenever proving a feature, bug fix, UI change, or API/persistence change against the real running app with screenshots, DOM snapshots, and database evidence.
---

# Verify Akashic Tarot

Drive the real Akashic Tarot web application (`Three.html`, `admin.html`, `telemetry.html`, and `server.py` REST/SSE endpoints) in a fully isolated local instance with a disposable SQLite database and a real headless Chromium browser.

> **Isolation boundary:** The repo's default `python server.py` writes directly to `data/tarot.sqlite3`. Never verify against the shared production DB or an already-running user server. Always launch an isolated instance via `scripts/control_tarot.py` with a unique `--run-id`, which binds a fresh loopback port, uses a disposable SQLite file under the OS temp directory (`<temp>/akashic-verify-<run-id>/tarot.sqlite3`), and isolates the browser profile (`chrome-profile/`). Multiple runs can execute side by side safely.

Read the feature map in [`features/README.md`](features/README.md) before driving a feature.

## Launch

Start an isolated Akashic Tarot server + disposable SQLite DB (migrated from empty via `server.init_db()`) + headless Chromium browser:

```bash
python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py launch --run-id <run-id> --seed
```

- `--port 0` (default) picks a free port on `127.0.0.1`; pass `--port <n>` if a fixed port is required.
- `--seed` populates deterministic baseline data through the real APIs (`POST /api/consultations`, `POST /api/readings`) plus one seeded `agent_steps` trace (an external-LLM boundary fixture so `telemetry.html` has a trace without requiring a running Ollama daemon). Omit `--seed` when testing empty-DB behavior.
- `--no-browser` starts only the isolated server + DB when verifying pure API/DB behavior.
- `--hold` keeps the `launch` process alive in the foreground after printing the JSON ready payload — use this when running `launch` as a background daemon in harnesses whose command runner terminates child processes on command exit (such as Windows Job Object tool runners). Alternatively, run `launch`, `doctor`, drive steps, and `cleanup` within a single shell script invocation so all child processes share one lifetime.
- **Ready condition:** `launch` does not return until:
  1. `GET /api/health` returns `200` with `{"ok": true, "database": "ready"}`,
  2. `GET /api/consultation-modules` returns `200` with all 3 enabled modules (`general_reading`, `choice_compare`, `symbolic_message`),
  3. `GET /Three.html` returns `200`, and
  4. The headless Chromium CDP WebSocket endpoint responds on `cdp_port` and `Three.html` finishes JS hydration (`#new-reading-button[data-intent]` is bound).
- `launch` prints JSON containing `url`, `port`, `server_pid`, `browser_pid`, `cdp_port`, `db_path`, `git_rev`, `evidence_dir`, and seeded IDs.

## Doctor

Run this read-only check before driving a feature and whenever anything looks off:

```bash
python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py doctor --run-id <run-id>
```

Doctor exits `0` only when all of the following pass:
- `server_pid_alive: true` (the exact PID launched for `<run-id>` is alive).
- `db_isolated_and_present: true` (disposable SQLite exists and is distinct from `data/tarot.sqlite3`).
- `git_rev_match: true` (current `HEAD` matches the revision launched).
- `api_health: true` and `consultation_modules_count >= 3`.
- `browser_pid_alive: true` and `cdp_reachable: true` (unless launched with `--no-browser`).

If doctor fails, run `cleanup --run-id <run-id>` and relaunch rather than guessing.

## Drive

Drive the real app through `control_tarot.py` using stable handles (IDs, `data-flow-action`, `data-admin-view`, `aria-label`, visible button labels, and route paths — never screen coordinates):

- **Navigate:** `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py browser --run-id <id> goto /Three.html?control=mouse`
- **Click by stable handle:**
  - `--selector "#new-reading-button"`
  - `--selector "[data-flow-action='type-general_reading']"`
  - `--selector "[data-admin-view='system']"`
  - `--aria "Toggle dark/light theme"`
  - `--text "手动录入"`
- **Fill / Select / Press:**
  - `browser --run-id <id> fill --selector "#consultation-module-userQuery" --value "接下来三个月我该如何平衡成长与稳定？"`
  - `browser --run-id <id> fill --aria "搜索第 1 个位置的牌" --value "愚者"`
  - `browser --run-id <id> select --selector "select[name='style']" --value "traditional"`
  - `browser --run-id <id> press --key t`
- **Wait for real UI state (never fixed sleeps):**
  - `browser --run-id <id> wait --selector "#consultation-result-title" --timeout 10`
  - `browser --run-id <id> wait --text "已保存" --timeout 10`
- **UTF-8 API check (obeys `AGENTS.md` UTF-8 Rule 1 on Windows):**
  - `api --run-id <id> GET /api/readings?limit=10 --out readings.json`
  - `api --run-id <id> POST /api/readings --json '{"kind":"spread","templateKey":"free","spreadNumber":1,"cards":[{"slot":1,"slotLabel":"当下","cardId":0,"zh":"愚者","en":"The Fool","imageFile":"RWS_Tarot_00_Fool.jpg","isReversed":false}]}'`
- **Read-only SQLite persistence check:**
  - `db --run-id <id> --sql "SELECT id, module_type, input_mode, user_query FROM consultations ORDER BY id DESC LIMIT 5" --out db-consultations.json`

See [`features/README.md`](features/README.md) and each feature file for step-by-step user journeys.

## Evidence

Proof artifacts are saved under `tmp/verify-akashic-tarot/<run-id>/` (gitignored, outside the scratch temp dir, and preserved across `cleanup`). Relative `--out` paths automatically write inside `tmp/verify-akashic-tarot/<run-id>/`.

### Proof standards

1. **Drive the real user path:** Use UI buttons, inputs, keyboard shortcuts, and public routes — never call internal JS helpers (`ConsultationFlow._setState`, etc.) or mutate SQLite directly to simulate a user action.
2. **Capture action + resulting state:** Record at least one mid-flow / action artifact and one post-action artifact (not only the final screen).
3. **Verify side effects independently:** After a UI mutation (saving a consultation, daily draw, theme switch), verify persistence from a second view (`admin.html` or a reload) AND confirm the backing rows via `control_tarot.py db` (or `localStorage` for theme).
4. **Combine visual + structural proof:** For every UI feature proved, capture both a PNG screenshot (`browser screenshot --out <feature>/<step>.png`) and a DOM/ARIA JSON snapshot (`browser snapshot --out <feature>/<step>.snapshot.json`) showing the URL, title, theme, visible headings, statuses, and text.
5. **External LLM boundary:** Real AI streaming (`保存后立即生成`) requires a live local Ollama server (`qwen2.5:7b`) or configured OpenRouter key. Do not fake an Ollama response to claim live generation worked; if Ollama is offline, prove save-only / save-for-later persistence and report the live-generation path as blocked on the unmet Ollama precondition.

## Cleanup

Always tear down every launched run — **including after failed attempts** — so no orphan servers, Chrome processes, or ports remain:

```bash
python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py cleanup --run-id <run-id>
```

- Kills **only** the exact `server_pid` and `browser_pid` recorded in `<temp>/akashic-verify-<run-id>/state.json` (never kills `python.exe` or `chrome.exe` by process name).
- Deletes the disposable scratch directory (`<temp>/akashic-verify-<run-id>/`, including the temporary SQLite DB and Chrome profile).
- **Never deletes** `tmp/verify-akashic-tarot/<run-id>/`. Confirm the `evidence_preserved` list in cleanup output is non-empty before concluding a verification run.

## Helpers

- [`scripts/control_tarot.py`](scripts/control_tarot.py): Zero-dependency Python 3.10+ verification CLI wrapping isolated server lifecycle, read-only `doctor`, stdlib RFC 6455 WebSocket CDP browser driver (Chrome/Edge), UTF-8 API client, read-only SQLite inspector, and PID-scoped cleanup.
  - Subcommands: `launch`, `doctor`, `browser`, `api`, `db`, `cleanup`.
  - Override browser binary with env var `AKASHIC_VERIFY_BROWSER` if Chrome/Edge is in a non-standard path.
  - Run `python .agents/skills/verify-akashic-tarot/scripts/control_tarot.py --help` for full CLI flags.
