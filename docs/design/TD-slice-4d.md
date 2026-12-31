# TD: Slice S4d, node metrics

Enforced: yes

SPEC REQ-67, ADR-001 D15 and the §10 row for S4d. Issue #40; the maintainer approved its
telemetry comments on 2026-12-09 (the per-service baseline, model names as labels, the
per-model families, and no client or key in any label). The last S4d PR sets
`Enforced: yes`.

## 0. Scope

The sidecar writes `seriatim_node.prom` for the host's textfile collector. It opens no port
and adds no route. Out of scope: the gateway's file (S8, MX10–MX12), the install scripts that
set the directory (S5, S6), and any scrape, storage or dashboard server.

## 1. Files

| File | Change |
|---|---|
| `node/seriatim_node/metrics.py` | new: the registry, the renderer and the writer |
| `node/seriatim_node/usage.py` | new: reads the counts, and any error, from Ollama's final record |
| `node/seriatim_node/observe.py` | new: each request's record and when its result is counted (§2.3, commit order) |
| `node/seriatim_node/config.py` | `metrics_textfile_dir` |
| `node/seriatim_node/app.py` | builds the registry, the writer and the Ollama reader; counts each request; the error observer |
| `node/seriatim_node/proxy.py` | admissions, drains, holds, failures, latency, first byte, usage |
| `deploy/monitoring/seriatim-alerts.yml` | new: starter alert rules |
| `deploy/monitoring/README.md` | new: the dashboard's panels and their queries |
| `ppe/` and the `ppe` job | a pinned `node_exporter` and `promtool` |

No new runtime dependency. The text format needed here is small, and a client library would
add code to every node's process (ADR-001 T14) without giving the file, lock or mode rules.

## 2. Modules

### 2.1 `metrics.py`: registry and renderer

- `Registry(node_version)` holds counters and histograms. Every method is synchronous and
  never awaits. It is used only on the event loop, so it needs no lock.
- A family is declared once, with its name, help, type and label names. An update with an
  undeclared family or label set raises, so a typo fails a test.
- Counters whose label values are all fixed (`admissions_total`, `drains_total`,
  `errors_total`, `requests_total`, `request_results_total`) start at 0 for every value, so `rate()` works
  from the first event.
- `app.ErrorCode` mirrors the whole contract, gateway codes included, so `metrics.py` holds
  an explicit set of the sidecar's codes. MN5 checks it against the "by" column of ADR-001
  §5.4 (`sidecar` or `both`).
- `render(gauges) -> bytes`: the Prometheus text format, UTF-8, `# HELP` and `# TYPE` for
  every family, families and series in a stable order, a final newline, and no timestamps.
  Label values escape `\`, `"` and newline; `HELP` text escapes `\` and newline.
- Gauges are not stored. The writer passes a snapshot to `render` each time, so a series that
  no longer applies (an unloaded model) is simply absent.
- A NaN or infinite counter or histogram update is dropped: kept, it would spoil that series
  until a restart. A NaN gauge is written as `NaN`. A negative counter increment is dropped
  too: Prometheus reads a counter that falls as a reset.

### 2.2 `metrics.py`: the writer

`Writer(directory, snapshot, clock, sleep, interval_s=15)`.

- **Lock.** It takes an exclusive lock on `.seriatim_node.prom.lock` with the same OS call as
  the singleton lock, without following a symlink. If another process holds it
  (`app._held`), it logs one `ERROR` naming the file and writes nothing until the sidecar
  restarts. Any other `OSError` (no directory, no permission) is a failed write, retried at
  the next interval.
- **Replaced directory.** The lock holds only for the file it was taken on. Each write checks
  that the lock file at the directory's path is still that one, before creating the temporary
  file and again before the replace. If it isn't at the start of a write, the writer releases
  the old lock and takes the one there, or stops as above if another process holds it. If it
  isn't before the replace, that write fails, and the next one changes locks.
- With the lock held, it removes leftover `.seriatim_node.prom.*.tmp` files.
- **Write.** Create `.seriatim_node.prom.<pid>.<random>.tmp` (the random part is the writer's own) with `O_CREAT | O_EXCL`, plus
  `O_NOFOLLOW` and `O_BINARY` where the OS has them, set mode 0644 whatever the umask (on POSIX),
  write, close, then `os.replace`. On Windows a `PermissionError` from the replace is retried
  5 times, 100 ms apart. A write that makes no progress fails. **Every failure path removes the
  temporary file at the path it was created at**, so one full disk doesn't block all later
  writes. The old, complete file stays. If the directory is renamed during a write, that file
  stays in the renamed directory: it doesn't end in `.prom`, so the collector never reads it.
- No `fsync`: the file is rewritten every 15 s.
- The file calls run in a daemon thread of the writer's own, as the capacity sampler's do, so
  a hung directory stalls neither the event loop nor shutdown. While a write is running, no
  other is started. A write that outlives shutdown releases the lock when it ends. The lock is
  released in a thread too.
- The 15 s run from one write's start to the next; a write that takes longer is followed at
  once.
- **Failure.** Any `Exception` from the snapshot, the render or the file calls is logged at
  `WARNING`, at most once a minute, and the loop goes on. Nothing from the writer, the
  Ollama reader or the capacity task reaches the lifespan's task group, so none can cancel the
  sidecar's other tasks or a request. A missing or unwritable directory is not a startup error. Whether the
  exporter can see the directory (REQ-67's container case) can't be told from inside the
  sidecar; the local-only check does that for a node (REQ-53, built by S5 and S6), and the
  gateway's deployment for the gateway (S10). The sidecar makes no startup check of it.
- **Shutdown.** After the lifespan's tasks are cancelled, the waiting results are committed (§2.3, commit order) and then one last write with `up 0`, waited
  for at most `close_timeout_s`. If an earlier write is still running, the last one is
  skipped, so an old `up 1` can never replace a newer file.

### 2.3 Where each figure comes from

**Requests.** `_Dispatcher.__call__` keeps one record per HTTP request and counts it in
`requests_total{kind, status}` once, in a `finally`, so health, status and cancelled requests
count too.

- `kind` starts as `unclassified` and is set from the route right after `classify`. Every
  request that ends before that stays `unclassified`: 505, the framing 400, the
  missing-`raw_path` `INTERNAL` and `BAD_PATH`.
- `status` describes the response start the server accepted, not the log line's `status`.
  `__call__` wraps `send`, and records the status of `http.response.start` only when that
  `send` returned without raising. The value is its class (`1xx` to `5xx`; a code over 599 is
  `5xx`, as RFC 9110 reads it), or `none` when no start was sent. So a refusal whose start fails to write is `none` although its line says 429,
  and a Starlette 500 is `5xx` although its line has a null status. The request log (REQ-22)
  is unchanged. uvicorn returns without raising once the client has disconnected, so a client
  that had already left can still be counted with the status; the wrapper cannot tell.
- `model_requests_total{model, status}` is committed by the same `finally`, from the same
  record and with the same `status` values, once for every request whose `kind` is `gated`.
  The dispatcher is its only writer, so an auth refusal that never reaches the proxy counts too.
  The `model` label is the one the proxy picked (below), or `other` if the proxy never picked
  one. An `ungated` request counts in `requests_total` only.

**Results.** `request_results_total{kind, result}` is the error rate's own population: a
`gated` or `ungated` request is counted at most once, when it ends, as `failed`, `ok` or
`unknown`. The alert divides `failed` by `failed` and `ok`, so the failures are always among
the requests they are divided by. It is committed as below (commit order); the proxy notes on
the request's record what it needs (sent, Ollama's status, an in-stream error, a missing or
uncheckable terminal record, and any parse still running).

**Commit order.** A result is committed exactly once, after the dispatcher's `finally` has run.
A parse that ends before the commit counts, also one that ends after the request has; once
the result is committed, a parse that ends later is ignored.
If a failure has been seen by then, it is committed at once, since `failed` can't change back.
Otherwise it waits until every parse of that request (§2.5) has ended, and whichever comes last
commits. The parses run as tasks outside the request's cancel scope, and the commit is a
completion callback on them. Nothing awaits it: forwarding, the lease and cancellation go on as
before. At shutdown, before the writer takes its last snapshot, every result still waiting is
committed from the evidence so far: `failed` if a failure was seen, else `unknown` if it would
otherwise be `ok`, else not counted.

- `failed`: the log outcome is `internal_error`, `upstream_unavailable`, `upstream_error`,
  `hold_exceeded` or `saturated` (a stream cut short with no error record included); or Ollama
  answered with a 5xx; or any record the relay received (§2.5) has a top-level `error` value
  other than `null`, which is how Ollama reports a failure inside a 200 stream, or is a
  `response.failed` event on `/v1/responses`; or a 2xx answered in full lacks the route's
  terminal record (§2.5).
- A failure already seen stays: a client that leaves after the error record arrived, before
  the response ended, doesn't turn it into an excluded disconnect.
- A client that left includes one whose response's end could not be written (the write
  failed or timed out), although Ollama's answer was complete. A server's write to a client
  that has gone returns normally, so the sidecar also listens for the disconnect while the end
  is written: from before the write when the answer has no declared length, and otherwise only
  while the write waits on a slow client. A disconnect not yet read at the write isn't seen.
- `unknown`: otherwise `ok`, but the route needs a terminal record (§2.5) that couldn't be
  checked, the observer's budget (§2.5) dropped a line of the answer, a parse couldn't be started
  (the relay goes on and the line's budget is returned), or a parse was still running
  at shutdown. It is in neither side
  of the alert.
- `ok`: not `failed` or `unknown`, sent to Ollama, answered in full with a status that isn't `4xx`, and,
  where the route needs a terminal record, that record read.
- Anything else is not counted: every deliberate refusal whatever its status (429, the offline,
  starting and exposure 503s, the `num_ctx` limit), an auth refusal, a bad body, an Ollama 4xx
  and a client that left. An Ollama 4xx followed by a transport error is `failed`.
- A `seriatim` or `unclassified` request is never counted.

**Errors.** `ErrorFactory.response` feeds `errors_total{error_code}`, and so does the place
that builds an in-stream error record. An error Ollama returned and the sidecar passed
through has no Seriatim code and is not counted here.

**Admissions** (gated only, once each, from `_refuse` and `_end`):

| Case | `result` |
|---|---|
| the admission 429 | `busy` |
| offline, exposure, starting, or the `num_ctx` limit | `refused` |
| a slot was taken, the request was not `refused`, and no send to Ollama was attempted, for any other reason | `rejected` |
| a slot was taken and the request went to Ollama, a failed connect included | `acquired` |

The `num_ctx` check runs after the slot is taken, so it is `refused` and never also
`rejected`. A 413 on `Content-Length`, a bad path and an auth refusal happen before admission and are not
counted here.

**Drains**, when `_end` ends a lease as not clean: `disconnect` if the client left, else
`deadline` if the hold limit passed, else `upstream_error` for a transport error, else
`cancel`. A stuck slot is not a drain; `slots{state="stuck"}` shows it.

**Holds and latency.** `hold_seconds` takes the proxy's `hold_ms`.
`request_duration_seconds{kind, model}` and `time_to_first_byte_seconds{kind, model}` cover
`gated` and `ungated` requests that were sent to Ollama. A refusal answers in microseconds
and would hide real latency; it is in the counters. **Sent to Ollama** means a connection was
attempted: a new `Outcome.send_attempted`, set before `client.send`. A failed connect keeps it
(`sent_upstream` is reset there). `httpx.PoolTimeout` clears it: that is the sidecar's own
`NODE_SATURATED`, raised while waiting for a free connection, with nothing tried. Both
measurements start at the request's arrival. First byte is the first non-empty body message
relayed from Ollama's response; the sidecar's own error reply is not one, so such a request
has no observation. Duration ends when the response has been finished. An ungated request
whose client leaves while it waits for a connection keeps the flag, which is accepted.

**When they are committed.** The proxy only notes the times while it relays. At the end of the
request, after the lease has ended and the usage counts (§2.5) are read, it picks the `model`
label once (§2.4), leaves it on the request's record, and records both histograms and the
token and load families with it; `model_requests_total` takes it from the record. So a cold
model's first request has the same label in all of them. A cancellation while the counts are
being read records the rest without them.

**State gauges**, read at each write: `slots{state}` and `starting` from the gate,
`admin_offline` from the switch, `exposure{state}` from the monitor.

**Ollama.** A task of its own reads `/api/version` and `/api/ps` with `status.read_ollama`,
the two concurrently, each under `health_probe_timeout_s` (at most 30 s), and starts the next
read 15 s after the last one started, or when it ends if that is later. **The writer never
waits for it:** it uses the last completed read, so a slow Ollama delays no write, and the
Ollama series can then be up to one read older. Before the first read ends there are no
`ollama_reachable` or residency series. The reads use a client of their own with two
connections: on the status client a metrics read could hold both, and a status request would
report Ollama unreachable. No `before_ps` is passed, so a metrics read never touches the
hand-over light. `ollama_reachable` comes from the version read. A failed or unreadable
`/api/ps` leaves every residency series out. A refresh that raises replaces the last sample with
a failed one: `ollama_reachable` is 0 and there are no residency series. `loaded_models` checks only that each
entry is an object, so an entry without a non-empty string `name` gets no series (it is counted in
`model_residents_unlabelled`), and a size or
context length that isn't a non-negative integer (a boolean is not one) is left out.

**Capacity.** A task of its own calls `CapacitySampler.get()` every 15 s, so a slow probe never
delays a write. The write uses `last()`. Before the first result there are no capacity
series. `capacity_measured_timestamp_seconds` shows a stale report.

### 2.4 The `model` label

A client chooses the `model` string, so it can't be a label value as sent.

- The source is the parsed body's `model` (`Parsed.model`), not the holder's copy, which is
  cut for display, or a `/api/ps` entry's `name`. Both go through one function,
  `metrics.model_label(name)`.
- **No registry address.** Ollama accepts `host/namespace/model:tag` with no URL scheme. The
  parts are told apart in the name as sent, before any prefix is stripped. When there are
  three `/`-separated parts, the first is the host and is dropped, but only when it is a
  non-empty `host[:port]` (ASCII letters, digits, `_`, `-`, `.`, then an optional `:` and
  digits). Otherwise the whole name is `other`: `/team/model` is not `team/model`. Two names
  that differ only in the host then share a series, which is accepted.
- What remains must be `model[:tag]` or `namespace/model[:tag]`, in ASCII letters, digits,
  `_` and `-`, with `.` allowed in the model and tag but not in the namespace (Ollama's own
  rule). Anything else, four or more parts and a value over 256 characters included, is
  `other`.
- It then applies `num_ctx.normalise_name`, so `Llama3` and `llama3:latest` are one series,
  and `host/library/model` is `model:latest`, as the default registry's form is.

**Two bounds, kept apart.** A label is at most **256 characters**. The **known** set, which
the counters and histograms use, holds at most **256 distinct labels**. A label joins it only
from Ollama: listed by `/api/ps`, or the model of a gated request whose evidence, when the
  label is picked, makes its result `ok`: a 2xx in full, no failure seen, no parse still
  running, no line dropped by the budget, and the terminal record read where the route needs one. A `failed` or `unknown`
  request doesn't add its name. A label that isn't known is `model="other"`, and so is a request with no model,
an ungated request and a route the sidecar never parses. Once the set is full, new labels are
`other` in the counters and histograms.

**The residency gauges don't use the known set.** They describe only what is loaded now, so
each entry of the current `/api/ps` keeps its own label even when the set is full. Sizes and
context lengths are calibration data for one model (#277), so two models are never summed into
one series. There is no `other` here: an entry is left out of all four residency families, and
counted in `model_residents_unlabelled`, when its name has no safe label, when two entries get
the same label (names that differ only in the host), or when it falls beyond the first 256
labels in name order. That bound is far above what a node can hold: Ollama loads at most
`OLLAMA_MAX_LOADED_MODELS` models, by default 3 for each GPU.

So an invented name creates no series, and neither does a request Ollama answers 404.

### 2.5 `usage.py`: counts from Ollama's final record

The relay stays byte for byte (REQ-7). With metrics unset, none of this section runs: no
`Tail` is made, and nothing is copied or parsed for it. Otherwise, for any `gated` or
`ungated` route with a 2xx, no `Content-Encoding`, and a JSON, NDJSON or event-stream content
type, a `Tail` is fed a copy of each chunk as it arrives from Ollama, before it is sent on.
The error and completion checks below read it on all of them (a pull or a create reports a
failure this way); token and load counts are read on gated inference routes only. It keeps
only the last two non-empty lines (in an event stream, the last two `data:` lines), each at most 4 MiB (and see the budget below). Ollama writes a whole JSON answer as
one line and a stream as one record per line, so this holds the final record unless that line
is longer than the cap. A longer line is dropped, and the `Tail` remembers it, so an earlier
line is never read as the final record.

When the response ends in full, `Tail.end` takes the final record, whose `read` parses it with `json.loads`, in place up to 64 KiB and in a worker
thread above that (so only a budgeted line is ever queued, below), and reads **only its own keys**:

- native: `prompt_eval_count`, `eval_count`, `load_duration` and `done_reason`, at the top
  level of the last line;
- `/v1`: `prompt_tokens` and `completion_tokens` inside the top-level `usage` object, of the
  whole answer or of the last `data:` line before `[DONE]`.

Text a model wrote and a tool call's arguments are nested deeper, so they are never read, even
when a count is absent. Only a non-negative integer counts. An unparsable record, a missing
count, an abort, a `/v1` stream without `usage` and `/api/embeddings` add no tokens.

**Unobserved usage.** When the final record of a gated inference answer was dropped for its
length (a large `/v1/embeddings` or `/api/embed` batch), its `usage` and load figures are not
known. The request counts once in `model_usage_unobserved_total{model}` and adds nothing to
the token or load families. Decided: report the gap rather than scan megabytes of JSON for
four numbers.

**The observer's budget.** One budget for the whole sidecar, 32 MiB, covers every line over
64 KiB that a `Tail` holds or that a parse not yet ended holds. Once a line passes 64 KiB its whole length is taken from the budget, which it gives it back when the line is discarded and no parse holds it. A line
that would exceed the budget is dropped like one over the cap: the relay goes on unchanged,
nothing waits for room, and the request is `unknown` unless it failed (on any route, since the
line may have held the error). If it was the final record, its counts are unobserved. So long lines hold at most 32 MiB,
and fewer than 512 parses are queued. Lines of 64 KiB or less are outside the budget, so a
usual final record can always be read; a response in flight holds two of them at most.

**In-stream errors.** As each line completes, the `Tail` checks a line that contains the bytes
`"error"` (after `data:`, for an event stream): if it parses to an object with a top-level
`error` value other than `null` (`/v1/responses` sends `"error": null` on success), the request
is marked `failed` at once (§2.3). The end of the response completes an unterminated last line,
and it is checked the same way. A line of up to 64 KiB is parsed where it arrives; a longer one
is parsed in a worker thread, and the chunk is sent on without waiting for the result. The
result waits for that parse (§2.3, commit order), so an error found after the client has left,
or after the response ended, still makes the request `failed`. The mark survives a later
disconnect or cancellation. Token and load counts still need the full response. An error in a
line over the cap isn't seen.

On `/v1/responses` the failure is nested under `response`, so it is read from the event's name
instead: a completed line that is exactly `event: response.failed` marks the request `failed`.

**Completion.** HTTP framing that ends cleanly doesn't show that Ollama finished. When a 2xx
is answered in full, these routes also need their terminal record, or the request is `failed`:

| Route | The final record must |
|---|---|
| `/api/generate`, `/api/chat` | have `"done": true` |
| `/api/pull`, `/api/push`, `/api/create` | have `"status": "success"` |
| `/v1/chat/completions`, `/v1/completions`, event stream only | be `data: [DONE]` |
| `/v1/responses`, event stream only | follow the line `event: response.completed` |

In an event stream, both terminal records count only as a whole frame: a blank line must end it,
with nothing after it but blank lines, and it holds one `data:` line. The end of the response
does not end a frame, since a client never receives an unfinished one. For `/v1/responses` the
`event:` line and the `data:` line after it are in that same frame, and the data parses as a JSON
object. A data line dropped for its length (that event's data repeats the whole answer) still
counts and isn't parsed, so the 4 MiB cap doesn't matter here (a budget drop still gives
`unknown`). Pinned Ollama writes each event as one `event:` line, one `data:` line and a blank
line, and no `[DONE]`.

In an event stream the `Tail` ends a line at CR, LF or CR LF, as a client does, even when a
chunk boundary falls inside a CR LF. A stream without a complete sentinel is `failed`, whatever
was dropped, since a dropped line is too long to be one. The `data:` record before the
sentinel, when there is one, must parse as a JSON object, or the request is `failed`; if it was
dropped, the request is `unknown`. The sentinel alone is a complete answer.

Token and load counts are read only when the required terminal record is there. An answer
without it counts nothing; one that is `unknown` only because an earlier line was dropped for
the budget keeps them.

An unparsable final record fails the check. Apart from `/v1/responses`, a final record over the cap can't be checked, and
neither can a response with no `Tail` (a content coding or another content type): such a
request counts as `result="unknown"`, unless it failed. Every other route needs no terminal
record. A cancellation while the record is being parsed doesn't change the result, which is
committed when the parse ends (§2.3).

**Loads.** `load_duration` is an integer in nanoseconds. A value of 500,000,000 or more
(0.5 s, inclusive) is a load: `model_loads_total` and `model_load_seconds`. The threshold is a
heuristic. Ollama measures from the start of its handler until the model is scheduled, so the
figure, and the histogram, include any wait before scheduling; a warm model usually reports
milliseconds.

**An explicit load** (a native generate with an empty prompt, or a chat with no messages) is
answered `done_reason: "load"` with no `load_duration`, warm or cold. It counts in
`model_loads_total` only if the last completed `/api/ps` read did not list the model when the
request arrived (or no read has succeeded), and it adds nothing to `model_load_seconds`. That
read can be up to one interval old, so a repeated warm-up within it can count twice.

`/v1` answers carry no load time, so loads made by `/v1` requests are not counted; the
residency gauges still show them.

## 3. The families

All names start with `seriatim_node_`.

| Family | Type | Labels |
|---|---|---|
| `up`, `metrics_timestamp_seconds`, `starting`, `admin_offline`, `ollama_reachable` | gauge | none |
| `build_info` | gauge | `version` |
| `slots` | gauge | `state`: `free`, `held`, `draining`, `stuck` |
| `exposure` | gauge | `state`: the current one |
| `capacity_usable_bytes`, `capacity_measured_timestamp_seconds` | gauge | none |
| `capacity_source` | gauge | `source`: the current one |
| `device_memory_bytes` | gauge | `index`, `kind`: `total`, `free`, `usable` |
| `model_resident`, `model_resident_bytes`, `model_size_bytes`, `model_context_length` | gauge | `model` |
| `model_residents_unlabelled` | gauge | none |
| `admissions_total` | counter | `result` |
| `requests_total` | counter | `kind`, `status` |
| `request_results_total` | counter | `kind`: `gated`, `ungated`; `result`: `ok`, `failed`, `unknown` |
| `errors_total` | counter | `error_code` |
| `drains_total` | counter | `cause` |
| `model_requests_total` | counter | `model`, `status` |
| `model_tokens_total` | counter | `model`, `direction`: `prompt`, `completion` |
| `model_loads_total` | counter | `model` |
| `model_usage_unobserved_total` | counter | `model` |
| `hold_seconds` | histogram | none |
| `request_duration_seconds`, `time_to_first_byte_seconds` | histogram | `kind`, `model` |
| `model_load_seconds` | histogram | `model` |

- `hold_seconds` buckets: 1, 5, 15, 60, 300, 900, 3600 (REQ-67).
- The latency and load buckets: 0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900, 3600.
- `model_requests_total` counts every `gated` request. One refused before its body
  is read has no model, so it is `other`.
- `model_resident_bytes` is `/api/ps`'s `size_vram` and `model_size_bytes` its `size`, so
  calibration data builds up from the start (#277). The residency series use `/api/ps`'s
  names as §2.4 labels them. `model_residents_unlabelled` is 0 when every entry has its series,
  and is left out when `/api/ps` could not be read.
- A figure that is `null` or absent is left out, never written as 0.
- The file has no key, key id, client name, principal, prompt, body, address or path.

## 4. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SERIATIM_NODE_METRICS_TEXTFILE_DIR` | unset: no file is written, and none of §2.3's reads are made | the collector's directory; a relative path exits 2 |

The interval is REQ-67's 15 s and is not a setting.

## 5. SPEC and ADR changes

In the same PR as this TD: REQ-67 allows the bounded `model` label and bans clients and keys,
records the approved per-service baseline and the later slices' families, adds the latency,
result, per-model and residency families, `unclassified` and `none`, and states the
non-gated cases above. REQ-67 drops the startup check of the metrics mount, which REQ-53 (a node) and
REQ-59 (the gateway) take over, and ADR-001's S5, S6 and S10 rows carry it. ADR-001 T12 no longer says the file has no model names: anyone who can
reach the host exporter sees which models the node runs and how much.

## 6. Tests to write

| ID | Test | REQ |
|---|---|---|
| MX1 | PPE: the file passes a pinned `promtool check metrics`, a pinned `node_exporter` serves every series from it, and the alert rules pass `promtool check rules` | 67 |
| MX2 | no sample line has a third field; every family has `# HELP` and `# TYPE`; the temporary name doesn't end in `.prom` | 67 |
| MX3 | after one request of each kind, the families and labels are exactly §3's | 67 |
| MX4 | reads during repeated writes always see a complete file; on POSIX, mode 0644 under a umask of 077; on Windows, the file inherits the directory's ACL (no numeric mode is asserted) | 67 |
| MX5 | Windows: the replace with the file held open is retried, then keeps the old complete file | 67 |
| MX6 | a missing directory and a failing replace: serving is unaffected, one `WARNING` a minute | 67 |
| MX7 | a `null` capacity figure and a failed `/api/ps` leave their series out | 67 |
| MX8 | planted keys, key ids, client names, prompts and addresses never appear in the file | 67 |
| MX9 | a second writer on one directory writes nothing and logs the `ERROR`; a replaced directory is written only under its own lock | 67 |
| MN1 | unset: no file; a relative path exits 2 | 67 |
| MN2 | each admission case of §2.3 counts once, with one `result`; a `num_ctx` refusal changes only `refused` | 67 |
| MN3 | each drain cause; a clean end and a rejection count none | 67 |
| MN4 | `requests_total` counts health and status as `seriatim`; only refusals before `classify` (a bad path and the missing `raw_path` included) are `unclassified`; a failed response-start write is `none` and a sent Starlette 500 is `5xx`, with the log lines unchanged; both request counters use the same `status` values | 67, 22 |
| MN5 | the set of codes in `metrics.py` equals the codes marked `sidecar` or `both` in ADR-001 §5.4; `errors_total` counts a reply and an in-stream record, and not Ollama's own error | 67 |
| MN6 | two verified spellings of one model (case, `:latest`) share one named series; an invented name, a 404 and a name over 256 characters are `other`, and so is `/team/model` beside a verified `team/model`; a registry-qualified name never puts its host in the file, from a response or from `/api/ps`; a gated request refused for auth, or by the `Content-Length` 413, before admission counts once in `model_requests_total` as `other` (status `4xx`), a forwarded one once, and an ungated request never; a gated stream that sends 200 and breaks before it ends doesn't make its name known, and neither does a cleanly framed one that is `failed` (only `done: false`, or an `error` record) or `unknown`; `host/registry.ollama.ai/model` is `other` | 67 |
| MN7 | counts read from native and `/v1`, streamed and not; a count written inside model text or tool arguments is not taken, the real count present or absent; an answer whose final line is over 4 MiB counts once in `model_usage_unobserved_total`, adds no tokens and is not `failed`; the client's bytes are unchanged | 67, 7 |
| MN8 | a `load_duration` of exactly 500,000,000 ns counts and 499,999,999 doesn't; an explicit load counts for a model not listed by the last read and not for a listed one, with no histogram observation; an aborted stream adds no tokens | 67 |
| MN9 | latency and first byte: forwarded requests only, a failed connect included and a pool timeout not; a cold start shows in first byte; a cold model's first request has one label in every family | 67 |
| MN10 | a metrics read doesn't move the hand-over light; a hung capacity probe doesn't delay a write; separately, a hung `/api/ps` doesn't delay a write; a metrics read in flight doesn't make status report Ollama unreachable; unset, no extra read or probe, and no `Tail` is made or record parsed | 67, 19a |
| MN11 | shutdown writes `up 0`; a label value with `\`, `"` and newline is escaped | 67 |
| MN12 | a failed write then a good one succeeds; an exception in the snapshot leaves the other tasks running; a hung file call doesn't hang shutdown, and no `up 0` is written beside it | 67 |
| MN13 | PPE, `promtool test rules`: one node failing every request it takes on fires `SeriatimErrorRate` beside a busy healthy one, also while most of its requests get a 429 or an offline 503 or most of its results are `unknown`, and when every failure is an Ollama 5xx; management and unclassified errors don't; a target with no Seriatim sample fires `SeriatimNodeMissing` beside a healthy one | 67 |
| MN14 | with the known set full, two different models loaded at once each get their own residency, bytes and context series; two entries whose names differ only in host, and a name with no safe label, get none of the four and are counted in `model_residents_unlabelled`; a newly verified name then is `other` in every counter and histogram family while its residency series keep its label; a custom registry's `library/` form and the default registry's form of one name are one label | 67 |
| MN15 | `request_results_total`: each failure case of §2.3, an Ollama 5xx, an in-stream `error` record (from a generation, a pull and a create) and an Ollama 4xx followed by a transport error are `failed`, as are a cleanly framed 200 with no terminal record (a `/api/generate` stream of only `done: false`, a pull with no `success`, a `/v1` stream with no `[DONE]`) and an `error` record followed by the client leaving before the response ends; a full 2xx with its terminal record is `ok`, also when that record has `"error": null`, while `"error": null` with `done: false` is `failed`; a `/v1/responses` stream ending in `response.completed` is `ok`, also with a data line over 4 MiB, and one ending in `response.failed`, in neither, or in the `response.completed` event line with no data line is `failed`; on a route that needs a terminal record, a content-coded 2xx and (`/v1/responses` apart) a final record over the cap are `unknown`; an `error` record over 64 KiB whose parse is held back past a client's cancellation, and past a clean end, counts once, as `failed`; with the observer's budget used up, the client's bytes are unchanged and an otherwise good answer with a line over 64 KiB is `unknown`, the budget is all returned once the requests and parses end, and with the worker threads held a short final record queues no parse; at shutdown, a request with a known error and another parse held is in the last file as `failed`, and one with only a held parse as `unknown`; every deliberate refusal, an auth refusal, a bad body, a plain Ollama 4xx and a client that left count in none of the three; an unparsable final record is `failed` | 67 |

### 6.1 Alert rules

| Alert | Fires when |
|---|---|
| `SeriatimNodeStale` | `time() - seriatim_node_metrics_timestamp_seconds > 60` for 2 min |
| `SeriatimNodeDown` | `seriatim_node_up == 0` for 2 min |
| `SeriatimNodeMissing` | a node's exporter target has no `seriatim_node_metrics_timestamp_seconds` for 5 min (below) |
| `SeriatimOllamaExposed` | `seriatim_node_exposure{state="exposed"} == 1` |
| `SeriatimOllamaUnreachable` | `seriatim_node_ollama_reachable == 0` for 5 min |
| `SeriatimSlotStuck` | `seriatim_node_slots{state="stuck"} > 0` |
| `SeriatimErrorRate` | real failures over 10 % of requests for 10 min (below) |

The stale and down rules need a sample to exist. A node whose exporter reads the wrong
directory, or whose file was removed, has none, and Prometheus can't know which targets should
have one. So the scrape config labels each Seriatim node's exporter target
`seriatim="node"`; the dashboard notes say so, and the release checklist (#195) checks it.

```
up{seriatim="node"} unless on (job, instance) seriatim_node_metrics_timestamp_seconds
```

The error rate reads §2.3's results, not statuses: health answers 503 while a node is offline
on purpose, and a stream that breaks after a 200 is logged as 200. Deliberate refusals are in
neither side, so they can't hide a node that fails everything it takes on. Ollama's own 5xx
answers and in-stream errors are failures, so a node whose Ollama answers its version probe
and fails every inference still fires. Each scrape target keeps its own ratio, so a quiet
failing node isn't hidden.

```
sum by (job, instance) (rate(seriatim_node_request_results_total{result="failed"}[10m]))
  / sum by (job, instance) (rate(seriatim_node_request_results_total{result=~"ok|failed"}[10m])) > 0.1
```

The dashboard notes give panels for health, requests and errors by status, results (with
`unknown` shown), latency and first
byte by model, slots held, capacity, and models resident and loaded.

## 7. Delivery

| PR | Content | Tests |
|---|---|---|
| S4d-1 | `metrics.py` (registry, renderer, writer), the setting | MX2, MX4–MX6, MX9, MN1, MN11, MN12 |
| S4d-2 | requests, errors, admissions, drains, holds | MN2–MN5 |
| S4d-3a | state gauges, Ollama and capacity reads, the `model` label and the residency families | MX7; MN6, MN10 and MN14 in part |
| S4d-3b | `usage.py`, not yet wired: the last lines, the counts, the terminal record, the in-stream error and the budget | MN7, MN8 and MN15 in part |
| S4d-3c | the wiring: latency, results, the known set and the per-model families | MX3, MX8, MN6–MN10, MN14, MN15 |
| S4d-4 | PPE check, alert rules, dashboard notes, `Enforced: yes` | MX1, MN13 |

S4d-4 needs the maintainer's approval (#227): it adds files under `deploy/`, a deployment
change, and if it adds an image to the mirror's allowlist, that loosens a gate. Adding a PPE
check alone only tightens one and would not need it.

Each node's exporter is checked as that node moves behind Seriatim. It is a release checklist
item for the migration (#195), and it has four parts:

- only the monitoring server can reach the exporter's listener, checked before its textfile
  collector is turned on ([who can read the metrics](../../deploy/monitoring/README.md#who-can-read-the-metrics));
- `SERIATIM_NODE_METRICS_TEXTFILE_DIR` is the directory the exporter reads, and its textfile
  collector is on;
- Prometheus scrapes that exporter, and on that target `seriatim_node_up` reads 1 and
  `seriatim_node_metrics_timestamp_seconds` is under 60 s old and has advanced between two
  reads, taken further apart than a write (15 s) plus a scrape, with the node's and the
  Prometheus server's clocks in step. That the series shows is not enough: a stopped
  sidecar leaves `up 0`, or after a crash the last file with `up 1`, and Prometheus scrapes
  either;
- the scrape target carries the label `seriatim="node"`, which `SeriatimNodeMissing` needs.

Decided: S4d closes before this check, because no node has moved behind Seriatim yet. The check
is due at each node's move, whether the sidecar is installed by hand or by the S5 and S6
scripts.

Decided while building S4d-4: the PPE check fetches `promtool` (Prometheus 3.17.0) and
`node_exporter` (1.13.1) as upstream release archives, checked against a SHA-256 pinned in
`tests/behaviour/test_ppe_metrics.py`, so no image joins the mirror's allowlist. Nothing
watches those pins. node-a writes its file into `ppe/data/metrics/textfile`, a bind mount as
REQ-67 requires of a container, and the pinned `node_exporter` on the runner reads that
directory. Its parent is mode 0700, so no other local account can write there.

Decided while building S4d-3b: `/api/embeddings` carries no counts, so a final line of its own
dropped for length is not counted in `model_usage_unobserved_total`.

## 8. Questions for the maintainer

None.
