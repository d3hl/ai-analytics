# Agent Token Dashboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local, live-updating dashboard of per-session token usage and API-priced value for Claude Code, Codex and Antigravity, with limit bars that use learned ceilings.

**Architecture:** One Python process. Per-agent parsers turn log files into normalized records. An ingestor tracks per-file cursors and writes to SQLite with dedupe. A watchdog watcher triggers incremental ingest. A Starlette app serves JSON APIs, a server-sent events (SSE) change stream, and one static HTML page (overview grid) that re-renders panels on change.

**Tech Stack:** Python 3.12, `zstandard`, `watchdog`, `starlette` + `uvicorn`, stdlib `sqlite3` / `tomllib`, `pytest`; front end is plain HTML/JS with vendored Chart.js 4 (`static/vendor/chart.umd.min.js`). No build step.

**Spec:** `docs/superpowers/specs/2026-12-10-agent-token-dashboard-design.md` (read it; this plan argues from it).

## Global Constraints

- Python 3.12; project venv at `.venv`; package `ai_analytics` under `src/`; console script `ai-analytics`.
- Agent folders are **read-only**: never write, rename, or lock anything under `~/.claude`, `~/.codex`, `~/.gemini`. Antigravity DBs are opened `file:<path>?mode=ro` (not `immutable=1`; it would miss WAL data).
- Server binds `127.0.0.1` only. Default port 8765.
- DB at `~/.local/share/ai-analytics/usage.db` (overridable with `--db`).
- "Not provided by source" is `None`, never `0`. A turn with `None` input or output has value `None` ("unpriced"). Unpriced never displays as `$0`.
- Runaway: value ≥ **3.0×** the agent's median session value over the last **30 days** (multiplier in `config.toml`).
- Plan price: **$20/month** per agent (Claude Pro, ChatGPT Plus, Google AI Pro), in `config.toml`.
- Ceiling = median of samples; **< 2 samples → `tentative: true`**; 0 samples → no ceiling.
- Claude window: 5h starting at first turn after previous window ended; week = rolling 7 days. Codex: vendor `primary` / `secondary` windows and `resets_at`, verbatim.
- Default date range 30 days. Prices in `prices.toml` with a `checked = "YYYY-MM-DD"` per vendor.
- Fixtures committed to the repo contain no prompt/response/tool text (run through `tools/redact_fixture.py`).

## Review Focus

1. **A live `.jsonl` that is later archived to `.jsonl.zst`, or a file that shrinks**: no turn counted twice; cursor resets when size < cursor. Test in Task 5.
2. **A line half-written when the watcher fires**: not parsed until it ends in `\n`, then parsed exactly once. Test in Task 5.
3. **Antigravity DB mid-write / locked**: ingest of that file is skipped and retried on the next tick; the agent's status is not stuck at `error`; nothing is written to the source. Test in Task 6.
4. **An agent with few or unpriced sessions**: unpriced sessions are excluded from the median; with < 5 priced sessions in the 30-day window, no runaway flags at all. Test in Task 7.
5. **Unknown model id** (a new model ships): its turns are `value None`. Agent totals show `partial: true` and the model is listed in `/api/status.unpriced_models`; nothing is shown as $0. Tests in Tasks 4 and 9.

---

### Task 0: Antigravity decode spike (time-box ½ day, throwaway)

Decides which branch Task 6 builds. Code here is **not** kept; only the notes file is committed.

**Files:**
- Create: `docs/superpowers/notes/antigravity-format.md`

- [ ] **Step 1:** Create branch `feat/token-dashboard`, add `.gitignore` (`.superpowers/`, `.venv/`, `__pycache__/`, `*.db`) and commit the spec + plan: `git commit -m "docs: agent token dashboard spec and plan"`.
- [ ] **Step 2:** Copy 3 recent `~/.gemini/antigravity-cli/conversations/*.db` (+ `-wal`, `-shm`) into a scratch dir. Open copies only. Decode `gen_metadata.data`, `steps.metadata`, `trajectory_metadata_blob.data` with a schema-less protobuf walker (varint/len-delimited recursion; or `protoc --decode_raw` if available). Look for: integer fields that grow with response length (token counts), model-name strings, timestamps, a workspace/cwd path, and any quota/limit message in `steps.error_details`.
- [ ] **Step 3:** Cross-check one candidate field against a session you can size by eye (long vs short reply).
- [ ] **Step 4:** Write `antigravity-format.md`. It records the outcome, one of **FULL** (input+output[+cache] found), **TOTALS** (one token number per step/gen), or **NONE**, plus field paths (e.g. `gen_metadata.data → 3.2.1 = input_tokens`), where timestamp / model / cwd live, and the evidence. Commit: `docs: antigravity storage findings`.

---

### Task 1: Package scaffold, models, store with dedupe

**Files:**
- Create: `pyproject.toml`, `src/ai_analytics/__init__.py`, `src/ai_analytics/models.py`, `src/ai_analytics/store.py`
- Test: `tests/test_store.py`

**Interfaces — Produces:**
```python
# models.py
Agent = Literal["claude", "codex", "antigravity"]

@dataclass(frozen=True)
class Turn:
    agent: Agent; session_id: str; turn_key: str; source: str  # source = file path
    ts: datetime  # tz-aware UTC
    model: str | None
    input: int | None          # uncached input only
    output: int | None         # includes reasoning where vendor bills it so
    cache_read: int | None
    cache_write_5m: int | None
    cache_write_1h: int | None
    reasoning: int | None      # informational, never added to output
    is_subagent: bool = False

@dataclass(frozen=True)
class SessionMeta: agent: Agent; session_id: str; project: str | None; started: datetime | None
@dataclass(frozen=True)
class Cutoff: agent: Agent; session_id: str; ts: datetime; message: str
@dataclass(frozen=True)
class VendorLimit: agent: Agent; ts: datetime; window_minutes: int; used_percent: float; resets_at: datetime
@dataclass
class ParseResult:
    turns: list[Turn]; sessions: list[SessionMeta]; cutoffs: list[Cutoff]
    vendor_limits: list[VendorLimit]; new_cursor: int; errors: list[str]
    fields_provided: frozenset[str]   # e.g. {"input","output","cache_read",...}

# store.py
class Store:
    def __init__(self, path: Path): ...          # creates schema, WAL mode
    def add(self, r: ParseResult) -> int: ...    # returns count of inserted+changed turns
    def get_cursor(self, source: str) -> tuple[int, int] | None: ...  # (offset, size_at_read)
    def set_cursor(self, source: str, offset: int, size: int) -> None: ...
    def add_calibration(self, agent: Agent, window: str, ts: datetime, percent: float) -> None: ...
    conn: sqlite3.Connection                     # read access for analytics
```

**Dedupe rule** (spec call 1): unique key `(agent, turn_key)`. If the existing row has the **same `source`**, replace it (last write wins: streamed rewrites). If it has a **different `source`**, ignore the new one (resume/fork copies). Sessions upsert by `(agent, session_id)` and keep the non-null `project` and the earliest `started`. Cutoffs dedupe on `(agent, session_id, ts)`, vendor limits on `(agent, ts, window_minutes)`.

- [ ] **Step 1: Write failing tests** in `tests/test_store.py`:
  - `test_same_source_rewrite_replaces`: add turn k1 from `a.jsonl` with output=10, then output=50, same source → one row, output 50, second `add` returns 1.
  - `test_other_source_copy_ignored`: k1 from `a.jsonl` then from `b.jsonl` with output 99 → output stays as first; `add` returns 0.
  - `test_none_survives_roundtrip`: turn with `cache_read=None` reads back as `None`, not 0.
  - `test_cursor_roundtrip`: `set_cursor("f", 120, 300)` → `get_cursor("f") == (120, 300)`; unknown → `None`.
- [ ] **Step 2:** Run `pytest tests/test_store.py -v`. Expected: FAIL (import error).
- [ ] **Step 3:** Write `pyproject.toml` (deps above, `[project.scripts] ai-analytics = "ai_analytics.cli:main"`). Run `python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'`. Implement models and `Store`.
- [ ] **Step 4:** Run `pytest tests/test_store.py -v`. Expected: 4 passed.
- [ ] **Step 5:** Commit: `feat: models and dedupe store`.

---

### Task 2: Fixture redaction + Claude parser

**Files:**
- Create: `tools/redact_fixture.py`, `src/ai_analytics/parsers/__init__.py`, `src/ai_analytics/parsers/claude.py`, `tests/fixtures/claude/<proj>/<sid>.jsonl`, `tests/fixtures/claude/<proj>/<sid>/subagents/agent-x.jsonl`
- Test: `tests/test_redact.py`, `tests/test_parser_claude.py`

**Interfaces:**
- Consumes: `models.*`
- Produces: `redact_line(line: str) -> str`; `parsers.claude.parse(path: Path, cursor: int) -> ParseResult`; `parsers.claude.GLOBS = ["*/*.jsonl", "*/*/subagents/*.jsonl"]` (relative to `~/.claude/projects`).

Redaction: recursively replace every string value with `"<redacted>"` unless its key is in `KEEP = {type, role, model, id, requestId, timestamp, sessionId, uuid, parentUuid, isSidechain, agentId, stop_reason}`. `cwd` becomes `/home/user/<last segment>`. Numbers, bools, and dict/list structure are kept. Exception: text inside messages with `model == "<synthetic>"` is kept, so cutoff text survives.

Claude mapping (verified on this machine): lines with `type == "assistant"`; `turn_key = f"{message.id}:{requestId}"`; `ts = timestamp`; `model = message.model`; skip `model == "<synthetic>"` as a turn. `usage.input_tokens → input`, `output_tokens → output`, `cache_read_input_tokens → cache_read`, `cache_creation.ephemeral_5m_input_tokens → cache_write_5m`, `…ephemeral_1h_input_tokens → cache_write_1h` (if `cache_creation` is absent, put `cache_creation_input_tokens` in 5m). `session_id = sessionId` (subagent files carry the **parent's** `sessionId`, which gives the roll-up). `is_subagent = isSidechain`. `project = cwd` of first line with one. Cutoff: a `<synthetic>` message whose text matches `CUTOFF_RE = re.compile(r"usage limit|limit reached|hit your (usage )?limit|resets? (at|in) ", re.I)`. Cursor: byte offset after the last line that ends in `\n`.

- [ ] **Step 1:** Write `test_redact.py::test_strips_text_keeps_usage`: a line with `message.content[0].text="secret"` and `message.usage.output_tokens=7` → output contains no `secret`, still has `"output_tokens": 7`; `cwd "/home/d3/x/proj"` → `"/home/user/proj"`.
- [ ] **Step 2:** Build fixtures: take ~10 lines from one real main-session file (including a message id repeated across 2 lines with the same usage) and ~3 lines from its subagent file. Run them through `tools/redact_fixture.py`. Hand-add one synthetic line `{"type":"assistant","message":{"model":"<synthetic>","content":[{"type":"text","text":"5-hour limit reached ∙ resets 3pm"}]},...}`.
- [ ] **Step 3:** Write `test_parser_claude.py`:
  - `test_turn_fields`: the first assistant turn's tokens equal the fixture's numbers; `cache_write_1h` comes from `ephemeral_1h_input_tokens`.
  - `test_repeated_message_id_one_key`: lines sharing `message.id` + `requestId` produce the same `turn_key`.
  - `test_subagent_rolls_to_parent`: subagent file turns have `session_id ==` the parent's file stem and `is_subagent is True`.
  - `test_synthetic_is_cutoff_not_turn`: one `Cutoff`, no turn with model `<synthetic>`.
  - `test_partial_last_line_not_consumed`: fixture bytes + `'{"type":"assist'` without newline → `new_cursor == len(fixture bytes)`.
  - `test_resume_from_cursor`: parsing from the returned cursor yields 0 turns.
- [ ] **Step 4:** Run: `pytest tests/test_redact.py tests/test_parser_claude.py -v` → FAIL. Implement. Run again → all pass.
- [ ] **Step 5:** Commit: `feat: claude parser and fixture redaction`.

---

### Task 3: Codex parser

**Files:**
- Create: `src/ai_analytics/parsers/codex.py`, `tests/fixtures/codex/rollout-x.jsonl` (redacted)
- Test: `tests/test_parser_codex.py`

**Interfaces:**
- Produces: `parsers.codex.parse(path: Path, cursor: int) -> ParseResult`; `GLOBS = ["*/*/*/rollout-*.jsonl", "*/*/*/rollout-*.jsonl.zst"]` (relative to `~/.codex/sessions`).

Codex mapping: `session_meta` payload → `session_id = payload.id`, `project = payload.cwd`. For `event_msg` with `payload.type == "token_count"` and non-null `info`, use `info.total_token_usage` and **diff against the previous total** in this file. A zero diff means it's a repeat, so skip it. The turn's numbers are the diff. `turn_key = f"{session_id}:{total_tokens_after}"` (stable across `.jsonl` → `.zst`). This refines spec call 1's "session id + ordinal": the cumulative total identifies a usage step even when `token_count` events repeat. `input = input_tokens − cached_input_tokens`, `cache_read = cached_input_tokens`, `cache_write_5m = cache_write_input_tokens`, `cache_write_1h = None`, `output = output_tokens` (already includes reasoning; sample: output 86, reasoning 69), `reasoning = reasoning_output_tokens`. `model` = latest `turn_context.payload.model` seen before the event. `rate_limits.primary` / `secondary` → `VendorLimit(window_minutes, used_percent, resets_at=fromtimestamp(resets_at, UTC))`. Cutoff: `used_percent >= 100` (one per window per `resets_at`), or an error event text matching "hit your usage limit". `.zst`: decompress the whole file with `zstandard` and set `new_cursor = -1` (done). The diff state must be rebuilt when parsing resumes mid-file: on resume, first scan from 0 to cursor for the last `total_token_usage` only.

- [ ] **Step 1:** Fixture: about 15 redacted lines from a real live `.jsonl` that include `session_meta`, a `turn_context`, 3 `token_count` events where one repeats the previous total, and one with `used_percent: 100.0`.
- [ ] **Step 2:** Write tests:
  - `test_diff_and_repeat_skipped`: 2 turns, not 3.
  - `test_uncached_input`: `input == input_tokens - cached_input_tokens` for the first event.
  - `test_reasoning_not_added`: `turn.output == 86`-style fixture value, not output+reasoning.
  - `test_vendor_limits_and_cutoff`: VendorLimits for 300 and 10080; one Cutoff at the 100% event.
  - `test_zst_same_keys_as_jsonl`: compress the fixture with `zstandard` in `tmp_path` → identical `turn_key` set and `new_cursor == -1`.
  - `test_resume_mid_file_keeps_diff`: parse up to the cursor after event 1, then resume → the second turn's numbers equal the diff, not the running total.
- [ ] **Step 3:** Run → FAIL; implement; run `pytest tests/test_parser_codex.py -v` → all pass.
- [ ] **Step 4:** Commit: `feat: codex parser with vendor limits`.

---

### Task 4: Pricing

**Files:**
- Create: `src/ai_analytics/pricing.py`, `prices.toml`, `config.toml`
- Test: `tests/test_pricing.py`

**Interfaces:**
- Produces: `@dataclass Price(input: float, output: float, cache_read: float, cache_write_5m: float, cache_write_1h: float)` ($ per 1M tokens); `load_prices(path: Path) -> dict[str, Price]`; `price_for(model: str | None, prices) -> Price | None`; `turn_value(t: Turn, prices) -> float | None`.

Matching: exact key, else the longest key ending in `*` whose prefix matches (`"claude-opus-5*"`). `turn_value` is `None` if the model is unpriced or `input`/`output` is `None`; `None` cache fields count as 0. `prices.toml`: fill from the vendors' current public pricing pages for every model id seen in your logs (`SELECT DISTINCT model` after Task 5, or grep now). Add `[anthropic] checked = "…"` etc. Long-context surcharges are ignored (footnote in UI, Task 10). `config.toml`: `runaway_multiplier = 3.0`, `default_days = 30`, `[plan_price] claude = 20, codex = 20, antigravity = 20`.

- [ ] **Step 1:** Tests: `test_exact_beats_prefix`; `test_unknown_model_none`; `test_value_math` (1M input at $3 + 1M cache_read at $0.30 → 3.30); `test_none_cache_is_zero_but_none_output_unpriced`.
- [ ] **Step 2:** Run → FAIL; implement; run → pass.
- [ ] **Step 3:** Commit: `feat: pricing table and turn valuation`.

---

### Task 5: Ingestor and watcher

**Files:**
- Create: `src/ai_analytics/ingest.py`, `src/ai_analytics/watcher.py`
- Test: `tests/test_ingest.py`

**Interfaces:**
- Consumes: `Store`, each `parsers.<agent>.parse` / `GLOBS`.
- Produces:
```python
class Ingestor:
    def __init__(self, store: Store, roots: dict[Agent, Path]): ...
    def scan(self, on_progress: Callable[[Agent, int, int], None] | None = None) -> set[Agent]  # agents with changes; newest files first
    def ingest_file(self, agent: Agent, path: Path) -> int
    status: dict[Agent, AgentStatus]  # AgentStatus(state: "live"|"idle"|"error"|"importing", last_seen: datetime|None, fields: frozenset[str], done: int, total: int, last_error: str|None)
def start_watcher(ingestor: Ingestor, on_change: Callable[[set[Agent]], None]) -> Callable[[], None]  # returns stop()
```

Rules: skip a file whose current size equals the stored `size_at_read` (Antigravity: compare the combined size of `.db` + `-wal`). If the current size is smaller than the stored cursor offset, reset the cursor to 0 (dedupe protects). A `.zst` with cursor −1 is never re-read. Antigravity events on `*.db-wal` map to the `.db`. Watcher: watchdog recursive observer on all three roots, 1 s debounce, plus a full `scan()` every 60 s as a fallback. `state` = `live` if `last_seen` < 10 min, else `idle`. `error` is set only by the latest attempt on a file and clears on the next success.

- [ ] **Step 1:** Tests (using `tmp_path` roots and the Task 2/3 fixtures):
  - `test_initial_scan_counts`: turn count equals the fixture's distinct keys.
  - `test_append_is_incremental`: append one new assistant line → `ingest_file` returns 1.
  - `test_partial_line_then_completed` (Review Focus 2): append half a line → 0. Finish the line → 1.
  - `test_jsonl_replaced_by_zst_no_double` (Review Focus 1): ingest the Codex `.jsonl`, delete it, write the `.zst` → total turns unchanged.
  - `test_truncated_file_resets_cursor`: rewrite a file shorter → no exception, no duplicates.
  - `test_newest_first`: `on_progress` sees the newer-mtime file first.
- [ ] **Step 2:** Run → FAIL; implement; run `pytest tests/test_ingest.py -v` → pass.
- [ ] **Step 3:** Manual check against real data, read-only: `.venv/bin/python -c "…Ingestor(Store(Path('/tmp/aa-test.db')), real_roots).scan()…"` then `SELECT agent, count(*) FROM turns GROUP BY agent` → Claude and Codex non-zero. Record the elapsed time in the commit message.
- [ ] **Step 4:** Commit: `feat: incremental ingest and watcher`.

---

### Task 6: Antigravity parser (branch on Task 0 outcome)

**Files:**
- Create: `src/ai_analytics/parsers/antigravity.py`, a small synthetic fixture DB built **in the test** (no real DB committed)
- Test: `tests/test_parser_antigravity.py`

**Interfaces:**
- Produces: `parsers.antigravity.parse(path: Path, cursor: int) -> ParseResult`; `GLOBS = ["*.db"]` (relative to `~/.gemini/antigravity-cli/conversations`). Cursor = highest `steps.idx` read.

Behaviour by outcome:
- **FULL:** map fields per the notes. `turn_key = f"{conv_id}:{idx}"`.
- **TOTALS:** put the token number in `output`, leave `input=None` (so the value is `None`, "unpriced") and `fields_provided={"total"}`.
- **NONE:** emit `SessionMeta` only (started = earliest step time or file mtime), no turns, `fields_provided=frozenset()`.

All branches open with `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)`. On `sqlite3.OperationalError` return `ParseResult(errors=[…], new_cursor=cursor)` so the ingestor retries next tick.

- [ ] **Step 1:** Tests: build a DB in `tmp_path` with the same table names and, for FULL/TOTALS, blobs encoded per the notes.
  - `test_parse_<branch>_fields`
  - `test_cursor_skips_old_steps`
  - `test_locked_db_retries` (Review Focus 3): hold `BEGIN EXCLUSIVE` on a second connection → `errors` non-empty, cursor unchanged. Release the lock → the next parse succeeds.
  - `test_source_unmodified`: file bytes and mtime are identical before and after the parse.
- [ ] **Step 2:** Run → FAIL; implement; run → pass. Register in `Ingestor` roots.
- [ ] **Step 3:** Commit: `feat: antigravity parser (<FULL|TOTALS|NONE>)`.

---

### Task 7: Analytics — sessions, runaways, compare, projects, plan value

**Files:**
- Create: `src/ai_analytics/analytics.py`
- Test: `tests/test_analytics.py`

**Interfaces:**
- Consumes: `Store.conn`, `pricing.turn_value`, `config`.
- Produces:
```python
@dataclass
class SessionRow: agent: Agent; session_id: str; project: str | None; started: datetime; ended: datetime
    tokens: int; value: float | None; partial: bool; turns: int; subagent_value: float
def session_rows(store, prices, since: datetime, until: datetime, agent: Agent | None = None, project: str | None = None) -> list[SessionRow]
def runaways(rows: list[SessionRow], multiplier: float) -> list[tuple[SessionRow, float]]  # (row, ratio), ratio desc
def agent_compare(rows) -> dict[Agent, dict]  # {"median_value": float|None, "sessions": int, "daily": [(date, float)], "partial": bool}
def projects(rows) -> list[tuple[str, dict[Agent, float]]]  # sorted by total desc; None project → "unknown"
def plan_value(store, prices, month_start: date, plan_price: dict[Agent, float]) -> dict[Agent, dict]  # {"value": float|None, "price": 20, "partial": bool}
def session_turns(store, prices, agent: Agent, session_id: str) -> list[dict]  # per-turn ts, tokens, value, is_subagent
```

Rules: subagent turns roll up into the parent row (spec call 2). `value` is the sum of priced turns. `partial = True` if any turn is unpriced, and `value = None` if **all** turns are unpriced. Runaway median uses only priced sessions of that agent in `rows`. **Fewer than 5 priced sessions → none flagged.** `project` is displayed as the last path segment; keep the full path in the row.

- [ ] **Step 1:** Tests:
  - `test_subagent_rollup`: a parent with a subagent → 1 row, `subagent_value > 0`.
  - `test_runaway_ratio`: medians [1,1,1,1,1,4] → only the 4 is flagged, ratio 4.0.
  - `test_few_sessions_no_flags` (Review Focus 4): 4 priced sessions, one huge → [].
  - `test_unpriced_excluded_from_median`.
  - `test_all_unpriced_value_none_not_zero`.
  - `test_projects_unknown_bucket`.
  - `test_plan_value_month_bounds`.
- [ ] **Step 2:** Run → FAIL; implement; run → pass.
- [ ] **Step 3:** Commit: `feat: session analytics and runaway detection`.

---

### Task 8: Limits — windows, ceilings, calibration

**Files:**
- Create: `src/ai_analytics/limits.py`, `limits.toml`
- Test: `tests/test_limits.py`

**Interfaces:**
- Produces:
```python
@dataclass
class Ceiling: value: float | None; n_readings: int; n_cutoffs: int; tentative: bool
@dataclass
class LimitCard: agent: Agent; window: Literal["5h", "week"]; start: datetime | None; resets_at: datetime | None
    used_value: float; used_percent: float | None; percent_source: Literal["vendor", "ceiling", None]
    ceiling: Ceiling; rule_confirmed: bool
def fixed_start_window(turn_times: list[datetime], length: timedelta, now: datetime) -> tuple[datetime, datetime] | None
def ceiling_from(samples_readings: list[float], samples_cutoffs: list[float]) -> Ceiling
def limit_cards(store, prices, now: datetime) -> list[LimitCard]
```

`fixed_start_window`: walk the sorted times; `start = t0`; whenever `t >= start + length`, set `start = t`. Return `(start, start + length)` if `now < start + length`, else `None` (usage 0). Week for Claude: `(now − 7d, now)`. Codex: windows from the latest VendorLimit per `window_minutes` (`start = resets_at − window_minutes`); `used_percent` from the vendor (`percent_source="vendor"`). Samples:
- each calibration row gives `window_value_at(ts) / percent × 100`
- each cutoff gives `window_value_at(ts)`
- each Codex VendorLimit with `used_percent ≥ 5` gives `value / used_percent × 100`

`ceiling.value` = median, and `tentative = n < 2`. Other agents: `used_percent = used_value / ceiling.value × 100` when there's a ceiling (`percent_source="ceiling"`). `limits.toml`: per agent `five_hour = "fixed_start" | "vendor"`, `week = "rolling" | "vendor"`, `confirmed = true|false`. Antigravity defaults to `fixed_start`/`rolling`, `confirmed = false`; the UI labels it "rule unconfirmed".

- [ ] **Step 1:** Tests:
  - `test_fixed_start_window_rolls`: turns at 0h, 1h, 6h → window starts 6h.
  - `test_window_expired_none`.
  - `test_ceiling_from_calibration`: $4 used at 40% → ceiling 10.0, tentative True. Add a second reading of $6 at 50% (=12) → median 11.0, tentative False.
  - `test_cutoff_counts_as_100`.
  - `test_codex_uses_vendor_percent`.
  - `test_no_samples_no_ceiling`.
- [ ] **Step 2:** Run → FAIL; implement; run → pass.
- [ ] **Step 3:** Commit: `feat: limit windows and learned ceilings`.

---

### Task 9: HTTP API and live events

**Files:**
- Create: `src/ai_analytics/server.py`
- Test: `tests/test_server.py` (Starlette `TestClient`)

**Interfaces:**
- Consumes: Tasks 5, 7, 8.
- Produces: `create_app(store: Store, ingestor: Ingestor, prices, config) -> Starlette` with routes:
  - `GET /api/status` → `{agents: {<agent>: {state, last_seen, fields, done, total, last_error}}, unpriced_models: [str]}`
  - `GET /api/limits` → `[LimitCard]`
  - `GET /api/compare?days=30`, `GET /api/runaways?days=30`, `GET /api/projects?from=&to=`, `GET /api/plan-value?month=YYYY-MM`
  - `GET /api/sessions?agent=&project=&from=&to=&sort=value|started&limit=200`
  - `GET /api/sessions/{agent}/{session_id}/turns`
  - `POST /api/calibration {agent, window: "5h"|"week", percent}` → 201. Returns 400 unless `0 < percent <= 100` and `agent`/`window` are valid.
  - `GET /events` → SSE; on each ingest change sends `event: change\ndata: {"agents":["claude"]}\n\n`; a `: ping` comment every 15 s.
  - `GET /` → `static/index.html`; `/static/*` files.

  Datetimes are ISO-8601 UTC; values are floats rounded to 4 dp; `None` serializes as `null`.

- [ ] **Step 1:** Tests:
  - `test_status_lists_unpriced_model` (Review Focus 5): ingest a turn with model `"future-model-x"` → appears in `unpriced_models`, and the agent's compare shows `partial: true`.
  - `test_calibration_validation`: 0 → 400, 101 → 400, 42 → 201, then `/api/limits` shows `n_readings == 1`.
  - `test_events_stream_emits_on_change`: call the broadcaster → the SSE client receives `event: change`.
  - `test_sessions_filter_and_sort`.
- [ ] **Step 2:** Run → FAIL; implement (asyncio broadcast queue per SSE client; the watcher thread posts via `loop.call_soon_threadsafe`); run → pass.
- [ ] **Step 3:** Commit: `feat: http api and sse change stream`.

---

### Task 10: Dashboard page (layout C)

**Files:**
- Create: `src/ai_analytics/static/index.html`, `static/app.js`, `static/style.css`, `static/vendor/chart.umd.min.js` (Chart.js 4, downloaded once and committed)

**Interfaces:** Consumes only the Task 9 routes.

Layout, as approved in the spec ("The screen"): a 2×2 grid.

- **Limits:** a card per agent with 5h and week bars. The red tick is the ceiling: dashed if `tentative`, absent if none. The card also shows the reset countdown, a "vendor %" or "est." label, a "rule unconfirmed" label when `!rule_confirmed`, the sample count ("2 readings, 0 cut-offs"), and the calibration input "vendor says __ % of [5h|week]" that POSTs.
- **Agents compared · 30d:** median value per session and a daily line per agent.
- **Blew up:** runaways, worst first, as `agent · project · tokens · $ · N×`.
- **Projects · 30d:** a stacked bar by agent.

Below the grid is the plan-value strip. Each panel title opens a full view (the same data with a larger chart). A "Sessions" view is a sortable/filterable table. Clicking a session row shows a per-turn bar chart, with subagent turns tinted. Below that sits a status chip row per agent (state, last seen, import progress, "totals only" / "no token data" from `fields`). The footnote reads: "API value at list prices checked <date>; long-context surcharges not included." **Unpriced values render as "unpriced", never "$0".** On SSE `change`, re-fetch only the panels whose agents changed, debounced 500 ms. There is a date range picker; default 30 d.

- [ ] **Step 1:** Implement the page against a dev server with a fixture-populated DB.
- [ ] **Step 2:** Verify in a browser (Orca browser or Chrome): all four panels render, calibration submit updates the Limits card without a reload, and appending a line to a fixture file updates the panels within about 2 s. Save a screenshot to the scratch area and look at it.
- [ ] **Step 3:** Commit: `feat: overview grid dashboard`.

---

### Task 11: CLI and end-to-end run on real data

**Files:**
- Create: `src/ai_analytics/cli.py`, `README.md` (run instructions, data locations, what "unpriced" and "tentative" mean)
- Test: `tests/test_cli.py`

**Interfaces:** `main(argv: list[str] | None = None) -> int`. `ai-analytics serve [--port 8765] [--db PATH] [--no-open]`. It starts the background initial scan (newest first, spec call 8), the watcher, and uvicorn on `127.0.0.1`, then opens the browser unless `--no-open`.

- [ ] **Step 1:** Test `test_serve_binds_localhost_only`: parse args → the uvicorn config host is `127.0.0.1` (monkeypatch `uvicorn.run`).
- [ ] **Step 2:** Implement; `pytest -q` → the whole suite passes.
- [ ] **Step 3:** E2E: `.venv/bin/ai-analytics serve --db /tmp/aa-e2e.db`.
  - The dashboard opens and fills progressively.
  - Claude and Codex numbers are non-zero.
  - Codex limit bars show "vendor %".
  - Run a short `claude -p "say hi"` in another terminal → the Claude panels update live.
  - `find ~/.claude ~/.codex ~/.gemini -newer /tmp/aa-e2e.db -path '*ai-analytics*'` → empty (nothing written into the agent folders).
- [ ] **Step 4:** Commit: `feat: serve command and readme`.
