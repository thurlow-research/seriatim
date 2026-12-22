# TD: Slice S4d, node metrics

Enforced: no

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
| `node/seriatim_node/usage.py` | new: reads the counts from Ollama's final record |
| `node/seriatim_node/config.py` | `metrics_textfile_dir` |
| `node/seriatim_node/app.py` | builds the registry and the writer; the request-log and error observers |
| `node/seriatim_node/proxy.py` | admissions, drains, holds, latency, first byte, usage |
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
  `errors_total`) start at 0 for every value, so `rate()` works from the first event.
- `app.ErrorCode` mirrors the whole contract, gateway codes included, so `metrics.py` holds
  an explicit set of the sidecar's codes. MN5 checks it against the "by" column of ADR-001
  §5.4 (`sidecar` or `both`).
- `render(gauges) -> bytes`: the Prometheus text format, UTF-8, `# HELP` and `# TYPE` for
  every family, families and series in a stable order, a final newline, and no timestamps.
  Label values escape `\`, `"` and newline.
- Gauges are not stored. The writer passes a snapshot to `render` each time, so a series that
  no longer applies (an unloaded model) is simply absent.

### 2.2 `metrics.py`: the writer

`Writer(directory, snapshot, clock, sleep, interval_s=15)`.

- **Lock.** It takes an exclusive lock on `.seriatim_node.prom.lock` with the same OS call as
  the singleton lock, without following a symlink. If another process holds it
  (`app._held`), it logs one `ERROR` naming the file and writes nothing until the sidecar
  restarts. Any other `OSError` (no directory, no permission) is a failed write, retried at
  the next interval.
- With the lock held, it removes leftover `.seriatim_node.prom.*.tmp` files.
- **Write.** Create `.seriatim_node.prom.<pid>.tmp` with `O_CREAT | O_EXCL`, plus
  `O_NOFOLLOW` and `O_BINARY` where the OS has them, set mode 0644 whatever the umask,
  write, close, then `os.replace`. On Windows a `PermissionError` from the replace is retried
  5 times, 100 ms apart. **Every failure path removes the temporary file**, so one full disk
  doesn't block all later writes. The old, complete file stays.
- No `fsync`: the file is rewritten every 15 s.
- The file calls run in a daemon thread of the writer's own, as the capacity sampler's do, so
  a hung directory stalls neither the event loop nor shutdown. While a write is running, no
  other is started.
- **Failure.** Any `Exception` from the snapshot, the render or the file calls is logged at
  `WARNING`, at most once a minute, and the loop goes on. Nothing from the writer or the
  capacity task reaches the lifespan's task group, so neither can cancel the sidecar's other
  tasks or a request. A missing or unwritable directory is not a startup error. Whether the
  exporter can see the directory (REQ-67's container case) can't be told from inside the
  sidecar; the install and local-only checks do that (S5, S6, S10).
- **Shutdown.** After the lifespan's tasks are cancelled, one last write with `up 0`, waited
  for at most `close_timeout_s`. If an earlier write is still running, the last one is
  skipped, so an old `up 1` can never replace a newer file.

### 2.3 Where each figure comes from

**Requests.** `RequestLog` takes an observer, called for every request line **before** the
level filter, so `DEBUG` lines (health, status) count too. It feeds
`requests_total{kind, status}`. `kind` is the line's `kind`; a request refused before
classification (505, the framing 400, `BAD_PATH`) is `unclassified`. `status` is the class of
the line's `status` (`1xx` to `5xx`), or `none` when the line has none.

**Errors.** `ErrorFactory.response` feeds `errors_total{error_code}`, and so does the place
that builds an in-stream error record. An error Ollama returned and the sidecar passed
through has no Seriatim code and is not counted here.

**Admissions** (gated only, once each, from `_refuse` and `_end`):

| Case | `result` |
|---|---|
| the admission 429 | `busy` |
| offline, exposure, starting, or the `num_ctx` limit | `refused` |
| a slot was taken and the request ended with no send to Ollama attempted, for any reason | `rejected` |
| a slot was taken and the request went to Ollama, a failed connect included | `acquired` |

A 413 on `Content-Length`, a bad path and an auth refusal happen before admission and are not
counted here.

**Drains**, when `_end` ends a lease as not clean: `disconnect` if the client left, else
`deadline` if the hold limit passed, else `upstream_error` for a transport error, else
`cancel`. A stuck slot is not a drain; `slots{state="stuck"}` shows it.

**Holds and latency.** `hold_seconds` takes the log line's `hold_ms`.
`request_duration_seconds{kind, model}` and `time_to_first_byte_seconds{kind, model}` cover
`gated` and `ungated` requests that were sent to Ollama. A refusal answers in microseconds
and would hide real latency; it is in the counters. **Sent to Ollama** means the send was
attempted, a failed connect included: a new `Outcome.send_attempted`, set before
`client.send` and never reset (`sent_upstream` is reset on a failed connect). Both start at
the request's arrival. First byte is the first non-empty body message relayed from Ollama's
response; the sidecar's own error reply is not one, so such a request has no observation.
Duration ends when the request's line is written.

**State gauges**, read at each write: `slots{state}` and `starting` from the gate,
`admin_offline` from the switch, `exposure{state}` from the monitor.

**Ollama.** The writer reads `/api/version` and `/api/ps` with `status.read_ollama`, under
`health_probe_timeout_s`, on a client of its own with two connections. On the status client
a metrics read could hold both, and a status request would report Ollama unreachable. It passes no `before_ps`, so a metrics read
never touches the hand-over light. `ollama_reachable` comes from the version read. A failed or
unreadable `/api/ps` leaves every residency series out. `loaded_models` checks only that each
entry is an object, so an entry without a non-empty string `name` is skipped, and a size or
context length that isn't a non-negative integer (a boolean is not one) is left out.

**Capacity.** A task of its own calls `CapacitySampler.get()` every 15 s, so a slow probe never
delays a write. The write uses `last()`. Before the first result there are no capacity
series. `capacity_measured_timestamp_seconds` shows a stale report.

### 2.4 The `model` label

A client chooses the `model` string, so it can't be a label value as sent.

- The source is the parsed body's `model` (`Parsed.model`), not the holder's copy, which is
  cut for display. A name over 256 characters, one that can't be encoded as UTF-8, or one
  containing `://` is `other`.
- The value is `num_ctx.normalise_name(name)`, so `Llama3` and `llama3:latest` are one series.
- The registry keeps the set of **known** models. A name joins it only from Ollama: a name
  listed by `/api/ps`, or the model of a gated request that Ollama answered with a 2xx in full.
- A name that isn't known is `model="other"`, and so is a request with no model, an ungated
  request and a route the sidecar never parses.
- The set holds at most 256 names. After that, new ones are `other`.

So an invented name creates no series, and neither does a request Ollama answers 404.

### 2.5 `usage.py`: counts from Ollama's final record

The relay stays byte for byte (REQ-7). For a gated inference route with a 2xx, no
`Content-Encoding`, and a JSON, NDJSON or event-stream content type, a `Tail` is fed a copy of
each chunk sent. It keeps only the last two non-empty lines, each at most 4 MiB. Ollama writes
a whole JSON answer as one line and a stream as one record per line, so this holds the final
record in every case. A longer line is dropped, and counts nothing.

When the response ends in full, `usage.counts` parses the final record with `json.loads` in a
worker thread and reads **only its own keys**:

- native: `prompt_eval_count`, `eval_count`, `load_duration`, at the top level of the last
  line;
- `/v1`: `prompt_tokens` and `completion_tokens` inside the top-level `usage` object, of the
  whole answer or of the last `data:` line before `[DONE]`.

Text a model wrote and a tool call's arguments are nested deeper, so they are never read, even
when a count is absent. Only a non-negative integer counts. An unparsable record, a missing
count, an abort, a `/v1` stream without `usage` and `/api/embeddings` add no tokens.

A `load_duration` of 0.5 s or more is a load: `model_loads_total` and `model_load_seconds`. A
warm model reports milliseconds. `/v1` answers carry no load time, so loads made by `/v1`
requests are not counted; the residency gauges still show them.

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
| `admissions_total` | counter | `result` |
| `requests_total` | counter | `kind`, `status` |
| `errors_total` | counter | `error_code` |
| `drains_total` | counter | `cause` |
| `model_requests_total` | counter | `model`, `status` |
| `model_tokens_total` | counter | `model`, `direction`: `prompt`, `completion` |
| `model_loads_total` | counter | `model` |
| `hold_seconds` | histogram | none |
| `request_duration_seconds`, `time_to_first_byte_seconds` | histogram | `kind`, `model` |
| `model_load_seconds` | histogram | `model` |

- `hold_seconds` buckets: 1, 5, 15, 60, 300, 900, 3600 (REQ-67).
- The latency and load buckets: 0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900, 3600.
- `model_requests_total` counts every gated inference request. One refused before its body
  is read has no model, so it is `other`.
- `model_resident_bytes` is `/api/ps`'s `size_vram` and `model_size_bytes` its `size`, so
  calibration data builds up from the start (#277). The residency series use `/api/ps`'s names,
  normalised. Two entries with one name are summed (bytes) or take the larger context length.
- A figure that is `null` or absent is left out, never written as 0.
- The file has no key, key id, client name, principal, prompt, body, address or path.

## 4. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SERIATIM_NODE_METRICS_TEXTFILE_DIR` | unset: no file is written, and none of §2.3's reads are made | the collector's directory; a relative path exits 2 |

The interval is REQ-67's 15 s and is not a setting.

## 5. SPEC and ADR changes

In the same PR as this TD: REQ-67 allows the bounded `model` label and bans clients and keys,
adds the latency, per-model and residency families, `unclassified` and `none`, and states the
non-gated cases above. ADR-001 T12 no longer says the file has no model names: anyone who can
reach the host exporter sees which models the node runs and how much.

## 6. Tests to write

| ID | Test | REQ |
|---|---|---|
| MX1 | PPE: the file passes a pinned `promtool check metrics`, a pinned `node_exporter` serves every series from it, and the alert rules pass `promtool check rules` | 67 |
| MX2 | no sample line has a third field; every family has `# HELP` and `# TYPE`; the temporary name doesn't end in `.prom` | 67 |
| MX3 | after one request of each kind, the families and labels are exactly §3's | 67 |
| MX4 | reads during repeated writes always see a complete file; mode 0644 under a umask of 077 | 67 |
| MX5 | Windows: the replace with the file held open is retried, then keeps the old complete file | 67 |
| MX6 | a missing directory and a failing replace: serving is unaffected, one `WARNING` a minute | 67 |
| MX7 | a `null` capacity figure and a failed `/api/ps` leave their series out | 67 |
| MX8 | planted keys, key ids, client names, prompts and addresses never appear in the file | 67 |
| MX9 | a second writer on one directory writes nothing and logs the `ERROR` | 67 |
| MN1 | unset: no file; a relative path exits 2 | 67 |
| MN2 | each admission case of §2.3 counts once, with one `result` | 67 |
| MN3 | each drain cause; a clean end and a rejection count none | 67 |
| MN4 | `requests_total` counts `DEBUG` lines, `unclassified` refusals and `none` | 67 |
| MN5 | `errors_total` counts a reply and an in-stream record, and not Ollama's own error | 67 |
| MN6 | invented, differently cased, 404 and over-256 names: `other`, or one series | 67 |
| MN7 | counts read from native and `/v1`, streamed and not; a count written inside model text or tool arguments is not taken, the real count present or absent; the client's bytes are unchanged | 67, 7 |
| MN8 | loads at and below 0.5 s; an aborted stream adds no tokens | 67 |
| MN9 | latency and first byte: forwarded requests only; a cold start shows in first byte | 67 |
| MN10 | a metrics read doesn't move the hand-over light; a hung probe doesn't delay a write; a metrics read in flight doesn't make status report Ollama unreachable; unset, no extra read or probe | 67, 19a |
| MN11 | shutdown writes `up 0`; a label value with `\`, `"` and newline is escaped | 67 |
| MN12 | a failed write then a good one succeeds; an exception in the snapshot leaves the other tasks running; a hung file call doesn't hang shutdown, and no `up 0` is written beside it | 67 |

### 6.1 Alert rules

| Alert | Fires when |
|---|---|
| `SeriatimNodeStale` | `time() - seriatim_node_metrics_timestamp_seconds > 60` for 2 min |
| `SeriatimNodeDown` | `seriatim_node_up == 0` for 2 min |
| `SeriatimOllamaExposed` | `seriatim_node_exposure{state="exposed"} == 1` |
| `SeriatimOllamaUnreachable` | `seriatim_node_ollama_reachable == 0` for 5 min |
| `SeriatimSlotStuck` | `seriatim_node_slots{state="stuck"} > 0` |
| `SeriatimErrorRate` | real failures over 10 % of requests for 10 min (below) |

The error rate reads error codes, not statuses: health answers 503 while a node is offline on
purpose, and a stream that breaks after a 200 is logged as 200.

```
sum(rate(seriatim_node_errors_total{error_code=~"INTERNAL|UPSTREAM_UNAVAILABLE|UPSTREAM_PROTOCOL_ERROR|UPSTREAM_STREAM_BROKEN|LOCK_HOLD_EXCEEDED|NODE_SATURATED"}[10m]))
  / sum(rate(seriatim_node_requests_total{kind!="seriatim"}[10m])) > 0.1
```

The dashboard notes give panels for health, requests and errors by status, latency and first
byte by model, slots held, capacity, and models resident and loaded.

## 7. Delivery

| PR | Content | Tests |
|---|---|---|
| S4d-1 | `metrics.py` (registry, renderer, writer), the setting | MX2, MX4–MX6, MX9, MN1, MN11, MN12 |
| S4d-2 | requests, errors, admissions, drains, holds | MN2–MN5 |
| S4d-3 | state gauges, Ollama and capacity reads, `usage.py`, latency and the per-model families | MX3, MX7, MX8, MN6–MN10 |
| S4d-4 | PPE check, alert rules, dashboard notes, `Enforced: yes` | MX1 |

S4d-4 changes the `ppe` job and may add an image to the mirror's allowlist, both gates, so it
needs the maintainer's approval (#227).

Before S4d closes, each node's exporter is checked to have its textfile collector on and to be
scraped. That is a release checklist item for the migration (#195).

## 8. Questions for the maintainer

None.
