# Agent token dashboard — design

Date: 2026-12-10 · Status: approved 2026-12-10

## Intent

One local, live-updating dashboard showing **token usage per session** for the
three coding agents used on this machine: **Claude Code, Codex, and Antigravity
(`agy`)**. All three are on $20 consumer subscriptions (Claude Pro, ChatGPT
Plus, Google AI Pro), so there is no per-token bill. The dashboard turns raw
token counts into answers to four questions the user asked for, all of them:

1. **Compare agents:** which agent costs more for similar work?
2. **Limits:** am I about to hit my subscription limit?
3. **Runaways:** which sessions blew up, and where in the session?
4. **Chargeback:** how much usage does each project take?

Plus a by-product: **plan value**, meaning what each $20 plan delivered at API prices.

## Goals

- Read the full history already on disk (~1,400 Claude, ~920 Codex, ~240
  Antigravity sessions) on first run, then stay current **live** while agents
  run.
- One common unit across vendors: **USD at public API list prices** ("API
  value"), computed per model from input / output / cache-read / cache-write
  tokens. Raw token counts are shown too, but comparisons use API value.
- Show limits as usage against a **ceiling learned from past cut-offs**
  (decided by the user, see Limits).
- Everything runs and stays on this machine.

## Non-goals

- Multi-user, multi-machine, or hosted deployment.
- Controlling agents (pausing, killing, routing). It only observes.
- Exact vendor limit numbers. Vendors don't publish them in tokens.
- Billing reconciliation with real invoices.

## Anti-goals (failure even if it "works")

- **Silently wrong numbers.** If a source can't be parsed, or a field such as
  cache tokens is unavailable for an agent, the UI must say so (e.g. "Antigravity:
  totals only"). It must never show zero or guess.
- **Double counting.** Re-reading a growing log file, or a resumed session,
  must not add the same turn twice.
- **Touching agent data.** Source folders are opened read-only. Antigravity
  SQLite is opened with `mode=ro`, so a running agent's DB is never locked or modified.
- **Fake precision on limits.** A ceiling learned from one cut-off must look
  tentative, not authoritative.

## Approaches considered

| | Approach | Trade-off | Outcome |
|---|---|---|---|
| 1 | **One local Python process**: file watcher → parsers → SQLite → small HTTP server pushing updates over server-sent events to a single HTML page | Python is best for the messy parsing (zstd, SQLite, undocumented protobuf blobs). One process, no build step. Plain-JS page gets clunky if the UI grows a lot. | **Chosen by user** |
| 2 | Node/TypeScript backend + Vite/React frontend | Nicer UI ecosystem, one language. Adds a build step and is clumsier at zstd/protobuf parsing. Heavier for a one-screen local tool. | Rejected |
| 3 | Agents' native OpenTelemetry export → Prometheus/Grafana | Live updates nearly free. No backfill of existing sessions, Antigravity unsupported, an always-on stack, and learned ceilings/runaway flags awkward to build. | Rejected |

## Data sources (as found on this machine, 2026-12-10)

| Agent | Location | Format | Token data |
|---|---|---|---|
| Claude Code | `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl` (subagent sidechains included) | Plain JSONL, appended live | Each assistant message has `message.model` and `message.usage` (input, output, cache_creation, cache_read). Confirmed. |
| Codex | `~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<id>.jsonl` while recent (281 found), `.jsonl.zst` once archived (641) | JSONL (plain when live), zstd when archived | **Confirmed** (plain files): `event_msg` / `token_count` with `last_token_usage` and `total_token_usage` (input, cached_input, cache_write_input, output, reasoning_output) and `rate_limits`: `primary` (window_minutes 300), `secondary` (10080), each with `used_percent` and `resets_at`, plus `plan_type: "plus"`. Session meta has `cwd`. 17 files mention hitting the usage limit, and `used_percent` 100.0 occurs. |
| Antigravity | `~/.gemini/antigravity-cli/conversations/<id>.db` (+ `-wal`) | One SQLite DB per conversation. Tables incl. `steps`, `gen_metadata`, `trajectory_meta` | Token usage believed to be in protobuf blobs (`gen_metadata.data`, `steps.metadata`). **Not yet verified**: schema-less decode needed. Working folder for project mapping also unverified. |

Notes:
- Codex live sessions are plain `.jsonl` and are tailed live. A `.zst` file is
  read whole once, as a closed session. When a `.jsonl` is replaced by its
  `.zst`, it is the same session id and the dedupe key prevents re-counting.
- Claude `usage.cache_creation` splits cache writes into `ephemeral_5m_input_tokens`
  and `ephemeral_1h_input_tokens`, so each tier is priced at its own rate.
- **Cut-off evidence, checked 2026-12-10:** Claude Code history contains **no**
  usage-limit messages. Its synthetic messages (`model: "<synthetic>"`) seen so
  far are API errors and a billing notice. Codex has 17 sessions with limit hits
  and reports its own %. Antigravity: unknown.

## Design

### Shape

```
 ~/.claude  ~/.codex  ~/.gemini/antigravity-cli
      │         │            │
   watcher (inotify via watchdog; poll fallback)
      │
   parsers: claude.py · codex.py · antigravity.py  →  normalized Turn records
      │
   SQLite store (~/.local/share/ai-analytics/usage.db)
      │   derived: sessions, windows, cut-offs, ceilings, flags
   HTTP server ── GET /api/*  ── SSE /events ──► single-page dashboard
```

Started with one command, `ai-analytics serve` (opens browser). Binds to
`127.0.0.1` only.

### Normalized model

- **Turn**: agent, session_id, ts, model, input, output, cache_read,
  cache_write, source_ref (file + offset/row, for dedupe), and flags for fields the
  source didn't provide.
- **Session**: agent, session_id, project (working folder), started/ended,
  sums, API value, turn count, is_subagent.
- **Cutoff**: agent, ts, session_id, raw message.
- **VendorLimit** (Codex only, if present): ts, window, used_percent, resets_at.

Ingestion is **idempotent**: each source keeps a per-file cursor (byte offset,
or last row id for Antigravity), and turns are keyed by `source_ref`.

### Pricing

A checked-in `prices.toml` maps model id → $/MTok for input, output, cache
read, cache write. Unknown models show "unpriced" (anti-goal: no guessing) and
are listed in a small warning on the page. Prices are edited by hand.

### Limits (learned ceiling)

- Windows per agent: Claude Pro and Codex/ChatGPT Plus use a ~5-hour rolling
  window plus a weekly window. Antigravity/Google AI Pro's refresh rule must be
  confirmed and configured per agent in `limits.toml`.
- Usage in a window is measured in **API value** (a better proxy than raw tokens,
  since vendors weight models differently).
- Each detected cut-off records the usage in the window at that moment. The
  **ceiling** is the median of those samples, shown with a sample count ("3
  cut-offs"). Fewer than 2 samples → dashed/tentative marker. None → no marker,
  only usage.
- Codex: when vendor `rate_limits` exist, show the vendor % instead and use it
  as ground truth.
- **Manual calibration (decided by user):** each agent's Limits card has a
  small input: "vendor says __ % of [5h | week]". Each entry stores
  (agent, window, ts, percent). Together with the API value used in that window
  at that moment, it gives one ceiling estimate (value ÷ percent × 100).
  Calibration readings and cut-offs (as 100 %) feed the same median. The card
  shows the sample count and kind ("2 readings, 0 cut-offs"). This is the main
  way Claude gets a ceiling, since its history has no cut-offs. Antigravity can
  use it too.

### Runaway flag

A session is flagged when its API value is ≥ **3×** the median session for that
agent over the last 30 days. The multiplier lives in config.

### Project mapping

Project = working folder of the session (Claude: decoded from the project dir
name or the `cwd` field. Codex: `cwd` in session meta. Antigravity: to be
found). Shown as the folder's last path segment, with full path on hover.
Sessions with no folder go under "unknown".

### The screen (layout C, chosen by user)

```
┌ Limits ─────────────────────┬ Agents compared · 30d ───────┐
│ per agent: 5h + week bars,  │ median API value per session │
│ red tick = learned ceiling  │ + daily trend line per agent │
├ Blew up ────────────────────┼ Projects · 30d ──────────────┤
│ ≥3× typical, worst first    │ API value per project,       │
│                             │ stacked by agent             │
└─────────────────────────────┴──────────────────────────────┘
  Plan value this month: Claude $20 → $86 · Codex $20 → $51 · AI Pro $20 → $22
```

- Each panel opens into a full view. Behind the grid sits an "all sessions"
  table (sortable, filter by agent/project/date).
- Session detail: per-turn token chart showing where it jumped.
- Default range is the last 30 days, with a date picker.
- Live: the server pushes an event when new turns are stored, and the affected
  panels re-render. No full page reloads.
- A per-agent status chip shows "live / last seen 3m ago / parse error" and
  which fields that agent provides.

## Constraints

- Linux (RHEL-family), Python 3.12, no zstd tool installed. Python
  dependencies are allowed (e.g. `zstandard`, `watchdog`). Use a project venv.
- Agent folders are read-only inputs. Never write there.
- Must stay responsive with thousands of sessions. A first full import may take a
  while but shows progress.

## Risks, de-risk first

1. **Antigravity token data may not be decodable** or may be totals-only. Spike
   the blob decode before building the rest. If it fails, the dashboard ships with
   Antigravity marked "no token data" rather than blocking.
2. **Codex live-write format** (compressed vs plain while running) decides whether
   Codex updates truly live or only at session end.
3. **Cut-off messages**: need real examples per agent. If none are found in
   history, ceilings start empty and learn going forward.

## Calls made after builder review (designer's calls, user may override)

1. **Dedupe key.** Claude turns are keyed by `message.id` + `requestId`. The
   last-seen usage for a key wins (streamed rewrites), and a key already stored
   from another file is ignored (resume/fork copies). Codex turns are keyed by
   session id + `ordinal`. Antigravity by conversation id + step idx.
   `source_ref` is kept only as a read cursor.
2. **Subagents.** Claude sidechains roll up into their parent session for all
   session-level figures (runaway median, Blew-up list, counts). The session
   detail shows the subagent share separately. Window/limit usage includes them
   because the vendor counts them.
3. **Prices.** The builder fills `prices.toml` from vendor list-price pages,
   with a `checked: <date>` line per vendor. Codex `reasoning_output_tokens`
   count as output (OpenAI bills them as output; check they aren't already
   inside `output_tokens` before adding). Cached input is priced at the cache-read
   rate. Long-context surcharges are ignored in v1 and noted in the UI footnote.
4. **Windows.** Codex: use the vendor's `primary`/`secondary` windows and
   `resets_at` exactly. Claude: 5-hour window starts at the first message after
   the previous window ended, and the weekly window is a rolling 7 days.
   Configurable in `limits.toml`.
5. **Codex ceiling.** Since Codex reports `used_percent`, also derive "API value
   per 1%" from pairs of readings. This shows a Codex ceiling in dollars on
   the same scale as the other agents.
6. **Antigravity minimum.** A time-boxed spike (½ day) on blob decoding comes
   first. If tokens are found but without an input/output split, show tokens
   and mark API value "unpriced". If nothing is decodable, v1 still counts as
   done, with Antigravity shown as sessions-only and plan value "n/a".
7. **Fixtures.** Test fixtures are reduced to structure and token fields, with
   all prompt/response/tool text replaced by placeholders, before they enter
   the repo.
8. **First import.** Runs in the background. The dashboard is usable at once and
   fills in, with a progress chip per agent. Newest files are imported first.

## Left to the builder

- Web framework (stdlib, Starlette, FastAPI…), chart library, and front-end
  structure, as long as it stays a single page with no build step.
- Exact SQLite schema and indexes.
- Watcher debounce and poll interval.
- Visual styling.
- Test approach, but parsers must have fixture-based tests built from real
  (trimmed) log samples for each agent.
