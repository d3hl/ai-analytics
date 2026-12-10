# ai-analytics

Local dashboard of per-session token usage for Claude Code, Codex and Antigravity.

## Install

    python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'

## Run

    .venv/bin/ai-analytics serve            # http://127.0.0.1:8765, opens the browser
    .venv/bin/ai-analytics serve --port 8766 --db /tmp/x.db --no-open

Flags: `--port`, `--db`, `--no-open`, `--prices`, `--config`, `--limits` (toml files default
to the repo root; a missing file exits with an error naming the flag). The server binds
`127.0.0.1` only. The first import runs in the background; the dashboard fills in as it goes.

## Data

Read-only, never written: `~/.claude/projects`, `~/.codex/sessions`,
`~/.gemini/antigravity-cli/conversations` (and its sibling `log`, for quota cut-offs).
Our own database: `~/.local/share/ai-analytics/usage.db` (override with `--db`); it is a
cache of your logs: deleting it re-imports all logs but loses your saved `/usage` readings
(the `calibrations` table cannot be rebuilt).

## Reading the numbers

- **unpriced**: the model has no entry in `prices.toml`, so no dollar value is shown.
  `/api/status` lists them in `unpriced_models`. Antigravity's internal Gemini models and
  `codex-auto-review` are unpriced by design until you add prices. Bare Claude `opus` /
  `sonnet` / `haiku` aliases are priced as the 5.5 models.
- **partial**: a session or total where some turns are unpriced or have missing fields, so
  the value is a lower bound.
- **est.** vs **vendor %**: "vendor %" is the percentage the vendor itself reported (Codex).
  "est." is our estimate: local spend divided by a ceiling learned from your `/usage` readings
  and quota cut-offs.
- **partial** on a Limits card: the learned ceiling was built only from windows with at most
  10% unpriced tokens (windows above that are skipped, so they never feed a ceiling); next to a
  "used" figure or an "est." percentage it means the current window has unpriced turns that
  are not counted, so the figure is a lower bound. A "no usage" plan value means the agent
  had no turns this month.
- **tentative**: the learned ceiling rests on a single reading, so treat it as rough.
- **rule unconfirmed**: the window rule for that agent in `limits.toml` is a guess
  (`confirmed = false`).

## Add a price for an unpriced model

Add a section to `prices.toml` (USD per 1M tokens; exact key, or a prefix ending in `*`):

    [prices."my-model-id*"]
    input = 1.0
    output = 5.0
    cache_read = 0.1
    cache_write_5m = 1.25
    cache_write_1h = 2.0

Restart the server.

## Enter a `/usage` reading

Run `/usage` in the agent, then on that agent's limit card type the percentage it shows into
"vendor says ... % of 5h|week" and press "Save reading". Each reading refines the ceiling
behind the "est." percentages. Window rules per agent live in `limits.toml`.
