# Antigravity (agy) conversation storage: findings

Date: 2026-12-10. Spike scope: 60 most recent `~/.gemini/antigravity-cli/conversations/*.db`
(copied to a scratch dir, originals never opened), 963 generations, 1759+ steps.
Decoded with a schema-less protobuf walker (no `protoc` on the box).

## Outcome: FULL

Per-generation input, output and cache-read token counts, model name, timestamps and the
workspace folder are all recoverable from the SQLite files with no published schema.

## Where things live (protobuf field paths)

Notation: `blob -> a.b.c` means field `a`, then sub-message field `b`, then field `c`.
All varints unless noted. Repeated fields appear several times.

### Token usage (primary source: `gen_metadata.data`)

One `gen_metadata` row per model call (generation). `idx` is 0-based per conversation.

| Path in `gen_metadata.data` | Meaning | Confidence |
|---|---|---|
| `1.4.2` | input tokens (uncached part of the prompt) | high |
| `1.4.5` | cache-read input tokens (absent when 0, e.g. first call) | high |
| `1.4.3` | output tokens, total (response + thinking) | high |
| `1.4.9` | response (visible) output tokens; Gemini only, absent for Claude | medium |
| `1.4.10` | thinking/reasoning output tokens | medium |
| `1.4.1` | model enum number (e.g. 1537) | high |
| `1.4.7` | provider response id (`req_vrtx_...` for Claude); unique per generation, used as join key | high |
| `1.4.6` | small constant (24..26), meaning unknown, ignore | - |
| `1.9.10.1` / `1.9.10.4` | context tokens in use / context window limit (e.g. 31834 / 512000) | medium |
| `1.11`, `1.12` | `{1: seconds, 2: nanos}` durations (latency style), not wall-clock | medium |

Invariant verified on all 963 generations: `1.4.3 == 1.4.9 + 1.4.10` for Gemini
(sum 9 = 766231, sum 10 = 391057, sum 3 = 1157288). No cache-creation counter was found
(the Vertex Claude records only expose cache-read in field 5).
Treat `total_prompt = 1.4.2 + 1.4.5`. Sanity: first call of a conversation has 5 absent and
a large field 2 (23378); the next call shows field 2 small (2978) and field 5 large (21435),
and 2978 + 21435 is about 23378 + output of the previous call, as expected for prefix caching.

Same usage message is duplicated in `steps.metadata -> 9` for the planner step
(`step_type = 15`) that consumed it. Keyed by `1.4.7` the two copies were byte-identical in
958 of 958 matched generations. `gen_metadata` is the superset: 5 generations had no
matching step (call in flight or aborted), so parse `gen_metadata`.

### Model name

- `gen_metadata.data -> 1.19` string, e.g. `gemini-pro-orchestrator-neon`, `gemini-4-hydrogen`,
  `gemini-4-neon`, `gemini-pro-orchestrator`, `gemini-flash-worker-agy`,
  `claude-opus-5-5-high`, `claude-opus-5-5-medium`.
- Missing in 5 of 963 generations (same generations that lack a step); fallback is the
  enum: repeated `1.20` key/value entries, key `model_enum` -> `MODEL_PLACEHOLDER_M<N>`
  (N equals `1.4.1`, e.g. M537 = `gemini-pro-orchestrator-neon`). Map enum -> name from rows
  that have both. Other `1.20` keys: `cascade_id`, `trajectory_id`, `request_id`,
  `last_step_index`, `used_claude`, `trajectory_source` (`CORTEX_TRAJECTORY_SOURCE_CLI`).

### Timestamps

`gen_metadata` has no wall-clock timestamp. Use the planner step:

- Join: `steps.idx = last_step_index + 1` where `last_step_index` is the `1.20` kv entry
  (string value) of the generation. Verified: that step's `metadata -> 9.7` equals `1.4.7`
  in 958 of 958 cases (the 5 failures are the generations with no step).
- `steps.metadata -> 1` = `{1: epoch seconds, 2: nanos}` is the step creation time
  (example 1796760451 = 2026-12-08 20:07:31 UTC). Also `6`, `7`, `8` are
  timestamps of later phases (generation start / end), same `{secs, nanos}` shape.
- Fallback for a generation with no step: `steps.metadata -> 1` of step `last_step_index`.
- Conversation start: `trajectory_metadata_blob.data -> 2` (`{secs, nanos}`).

### Working folder (cwd / workspace)

`trajectory_metadata_blob` (row `id = 'main'`), `data`:

- `7` (repeated string) = workspace URIs, e.g. `file:///home/<user>/<project>`.
- `1` (repeated message) with `1.1` = the same URI string (`7` is the simpler path).
  Identical lists in all 60 conversations (42 have 2 entries, 18 have 1).
- Entries are not ordered by importance: one conversation listed a real project dir plus a
  temp dir `file:///tmp/.../cwd`. Recommended: take the first `7` entry that is not under
  `/tmp`; else first entry. Strip `file://` and URL-decode.
- `6` = cascade (conversation) id, `18` = project name (`default-cli-project`).
- `steps.metadata -> 20` holds `{1: trajectory_id, 4: cascade_id}`; not needed.

### Other

- File name = cascade id; `trajectory_meta.cascade_id` matches.
- `steps.step_type`: 15 = planner (model) response, 132 = tool call, 14 = user input,
  17, 101 other. `status 3` = done; 6/7 appear only on tool steps.
- `steps.has_subtrajectory`: 0 for all rows; `parent_references` empty in all 60 DBs (so
  no subagent trajectory merging needed on this sample).
- `gen_metadata.size` is always 0, ignore. A generation row can be large (250 KB) because
  it embeds the system prompt and tool schemas (fields 8, 9.10 and 16); skip them while
  parsing (the walker only needs to read fields 4, 19, 20 of message 1).
- `-wal` / `-shm` sidecars were absent for all 60 copied files at copy time (idle
  conversations). When a conversation is live, open a copy of all three files together.

## Evidence

1. Structure: usage message appears identically in `gen_metadata.1.4` and `steps.metadata.9`.
2. Arithmetic: `3 == 9 + 10` on every Gemini generation (totals above); caching pattern as
   described above; Claude generations have `3 == 10` and no `9`.
3. Cross-check against content size (conv 3bc58f92, 85 steps): planner steps ordered by
   `1.4.3`. Shortest outputs 98 to 141 tokens had 160 to 220 chars of text in the step payload; the
   longest 2144 to 3849 tokens had 4900 to 6700 chars. Output tokens grow monotonically with
   visible response + thinking + tool-call JSON size, about 1.7 to 2 chars per token for
   the payload strings (payload also contains structure), as expected.
4. Totals across the 60 conversations: 963 generations, input 10.87M, cache-read 62.7M,
   output 1.16M. Cache-read dwarfs input, so the dashboard must show the cache column.
5. `steps.error_details` (10 rows in 60 DBs) only contains tool errors ("file does not
   exist", "cannot kill task", "permission check", "invalid argument"). No quota text.

## Quota / limit messages

Not in the SQLite files (no `RESOURCE_EXHAUSTED`/429 step or error_details). They are in
`~/.gemini/antigravity-cli/log/*.log` only (many files; names like `acp-server-*`,
`acp-worker-*`, `acp-front-*`), glog format `E<MMDD> <HH:MM:SS.micro> ...`, local time of
the machine (+08 here). Example (verbatim, no user data):

```
E1206 15:02:26 errorreport.go:282] agent executor error: generating and executing: transport error (ResourceExhausted, HTTP 429): Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 58m8s.: RESOURCE_EXHAUSTED (code 429): Individual quota reached. ...
W1209 03:02:25 classifier.go:334] autorun: safety gate run failed, asking the user: generating and executing: transport error (ResourceExhausted, HTTP 429): Individual quota reached. ... Resets in ...
```

Pattern for cut-off detection: grep `ResourceExhausted, HTTP 429` and parse
`Resets in (\d+h)?(\d+m)?(\d+s)?`. Reset time = log timestamp + that duration. Seen in
`acp-server-20261206_150223-*`, `acp-worker-20261207_230214-*`, `acp-worker-20261208_000213-*`.
Logs contain no per-call token counts (checked `token` grep: only auth messages), so logs are
useful for limit events only. The log lines carry no conversation id in the lines inspected;
correlate by time against generation timestamps.

## Recommended parser approach (Task 6)

Hand-written minimal protobuf walker, no dependencies:

```
read_varint, parse(buf) -> list[(field, wiretype, value)]   # wt 0 varint, 1 fixed64, 2 len, 5 fixed32
get(msg, *path) -> first occurrence of each field in turn
```

Per conversation DB (copy db + -wal + -shm to a temp dir, open the copy, `PRAGMA query_only`):

1. `trajectory_metadata_blob where id='main'`: workspaces = all `7` strings; pick first
   non-`/tmp`, strip `file://`; start time = `2.1`.
2. `steps where step_type=15`: map `metadata.9.7` -> `metadata.1` (secs, nanos) timestamp.
3. For each `gen_metadata` row: `m = get(data,1)`; `u = get(m,4)`;
   `input=u.2`, `cache_read=u.5 or 0`, `output=u.3`, `model=m.19` (fallback enum map from
   `1.20` kv `model_enum`), `ts = step_ts[u.7]` (fallback step `last_step_index+1`
   or `last_step_index`). Skip rows where `u.2` and `u.3` are both missing.
4. Be tolerant: unknown wire types or truncated length -> skip the row, never crash.
   Cap recursion; do not decode fields 8, 9, 16 of `m` (large system prompt/tool schema).
5. Session key = cascade id (file name); idempotent re-ingest by `(cascade_id, gen idx)`.

Caveats: field meanings for 4.9/4.10/4.6/1.11/1.12 are inferred from arithmetic, not from a
schema; the format has no version marker and may change with CLI updates, so keep the
decoder defensive and add a fixture-based test built from synthetic bytes (not real
conversation content).
