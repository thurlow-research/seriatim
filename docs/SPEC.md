# Seriatim — Specification

**Status:** revision 6, for review (Phase 1). **Date:** 2026-11-16.

**Companion documents:**
- [ADR-001](adr/ADR-001-architecture.md): architecture, contract, threat model, slice plan.
- [TD-slice-1](design/TD-slice-1.md): the first code slice only.
- [TD-slice-2](design/TD-slice-2.md): slice S2, sidecar authentication.
- [EVALUATION](EVALUATION.md): the comparison that led here.

Seriatim is a one-at-a-time GPU gate for [Ollama](https://ollama.com). It has two parts:
- **A sidecar on each GPU machine.** It sits in front of Ollama and admits a limited number of
  inference requests at a time, one by default. A request that arrives while the GPU is busy
  gets an immediate HTTP 429 with `Retry-After`; it is never queued.
- **A thin gateway.** It gives clients one address, routes each request to a machine the
  operator has made eligible for that model, and combines the read-only Ollama views across machines.

The words MUST, MUST NOT, SHOULD and MAY follow RFC 2119. Each requirement has an ID (`REQ-n`)
and the tests that prove it. The test IDs for slices 1 and 2 are defined in TD-slice-1 §8 and
TD-slice-2 §8; the tests for later slices are named in ADR-001 §10.

---

## 1. Background

The [evaluation](EVALUATION.md) (2026-11-15) compared a predecessor gateway with LiteLLM, Olla,
lollms_hub and ollama_load_balancer in a CPU-only test environment. Its test numbers are used
here as tags: `E1a`, `E1b`, and `E2` to `E6`. No candidate passed both *busy → immediate 429*
(E2) and *Bearer auth* (E4) without custom code. The evaluation also found four defects:

| tag | defect found in the predecessor | addressed by |
|---|---|---|
| F1 | One global lock: while machine A was busy, a request for idle machine B also got 429 | One lock per machine, in the sidecar (REQ-2); busy state never couples machines (REQ-36) |
| F2 | No routing by size: a 32B request went to a machine too small for it | Routing by size (REQ-32, REQ-33) |
| F3 | `num_ctx` above an internal table was silently lowered (30000 → 24576), and on the OpenAI route it had no effect | `num_ctx` is never changed; an over-limit value is rejected (REQ-7 to REQ-9) |
| F4 | `/api/tags`, `/api/ps` and `/api/version` showed only one machine | Merged across machines in Ollama's own shape, with per-node detail on `/seriatim/models` and `/seriatim/nodes` (REQ-38) |

| evaluation requirement | requirements here |
|---|---|
| E1a native options unchanged, including `num_ctx` | REQ-6, REQ-7 |
| E1b `num_ctx` on the OpenAI route | REQ-9 |
| E2 busy → immediate 429 with `Retry-After` | REQ-2 to REQ-4, REQ-36 |
| E3 routing by size, including a machine down | REQ-32 to REQ-35, REQ-37 |
| E4 Bearer-key auth | REQ-13 to REQ-15, REQ-31 |
| E5 GPU-memory awareness | REQ-16, REQ-42 (and ADR-001 D14) |
| E6 native `/api/tags`, `/api/ps` and `/api/version` | REQ-6 (sidecar), REQ-38 (gateway) |

## 2. Goals and non-goals

### Goals

1. **G1. Exclusive GPU.** At most *N* inference requests run on a GPU machine at a time; *N*
   is configurable and defaults to 1.
   - **What is guaranteed.** The sidecar never *admits* more than *N*. It covers every request
     that reaches Ollama through the sidecar, and its exact scope is given in §6.1.
   - **The one window.** After an abnormal end, a slot waits a fixed drain time before it is
     reused (REQ-10). Ollama gives no signal that a cancelled generation has stopped. If it
     takes longer than the drain, Ollama's own one-at-a-time setting (REQ-4) makes the next
     request wait inside Ollama, so the two still do not run together. That wait is the one
     place a request can queue, and it is bounded by the cancellation time.
2. **G2. Busy is a fast answer.** A request that cannot run now is told so at once, with a hint
   for when to retry. It never waits in a hidden queue.
3. **G3. Transparent.** Request and response bodies pass through byte for byte, including
   streams and every Ollama option. Existing Ollama clients work with nothing changed except
   the base URL and a Bearer key.
4. **G4. One address.** Clients use one gateway. It sends each request to a machine the
   operator has made eligible for the model, and merges the model lists of every machine.
5. **G4a. Any fleet, defined by configuration.** The set of machines is whatever the
   gateway's configuration lists. Its size and makeup are not fixed: any number of machines,
   each with any amount of memory, on any platform that runs Python and Ollama.
   - **Changing it is a configuration edit.** Growing, shrinking or resizing the fleet takes
     effect without a code change or a gateway restart (REQ-44 to REQ-46).
   - **No assumptions in the code.** Nothing assumes a machine count, a memory size, an
     operating system or a GPU vendor. Install scripts exist first for Windows and macOS,
     but that is a packaging order, not a supported topology.
6. **G5. Visible failure.** Every failure is an explicit, machine-readable error. A timeout,
   an unavailable dependency or an answer that cannot be parsed is never treated as success,
   and is never quietly downgraded.
7. **G6. Safe to publish.**
   - Ollama is reachable only through the sidecar.
   - GPU machines never store keys in plain text.
   - The repository holds no host names, addresses or keys.
8. **G7. Replaceable.** The HTTP contract (ADR-001 Appendix A) is the interface. A future
   implementation in another language must pass the same black-box behaviour tests.

### Non-goals

- **Queueing or scheduling.** Seriatim rejects work; it never holds it.
- **Translating between APIs.** OpenAI-format requests go to Ollama's own `/v1` routes,
  unconverted (REQ-9).
- **A model catalogue.** Model facts come from Ollama and from operator configuration, never
  from tables in the code.
- **A CPU lane that bypasses the lock.** It was dropped for v1 (ruling Q4); see §9.
- **Load balancing** across identical replicas, beyond a configured priority order.
- **Per-client quotas, rate limits or billing.**
- **A web UI, cookie sessions or CORS support.**
- **HTTP/2.** Seriatim speaks HTTP/1.1 only, at both ends.
- **Managing TLS certificates.** TLS is optional in v1 (REQ-27).
- **Automatic admission from measured capacity.** Phase 1 measures and reports each node's
  capacity (REQ-16), but routes only by the operator's rules (REQ-32). Deriving fit from
  model size, context and measured memory is the later "Measured fit" slice (ADR-001 D14),
  calibrated against recordings from real nodes.
- **Install scripts for every platform in v1.** The sidecar runs on any platform with Python
  3.12 and Ollama (REQ-46). The v1 install scripts cover Windows and macOS. That is a
  packaging order, not a supported topology. Elsewhere the sidecar is installed as an ordinary service by hand.
  Scripts for other platforms are welcome as contributions.
- **The Rust version.** It is only a design constraint (G7).

## 3. Terms

| term | meaning |
|---|---|
| **node** | One GPU machine, running one Ollama and one sidecar |
| **sidecar** | `node/`: the process on port 11434 of a node; the lock authority |
| **gateway** | `gateway/`: the router clients talk to; it has no lock |
| **slot** | One unit of a node's concurrency limit. A slot is *free*, *held* (by one admitted request), *draining* (§4.1, REQ-10) or *stuck* (closing its upstream connection could not be proven; freed only by a restart) |
| **gated request** | A request that needs a slot (REQ-5) |
| **admission 429** | The sidecar's own busy answer (REQ-3), marked by `X-Seriatim-Gate: busy`. An Ollama 429 passed through is *not* one |
| **replay-safe** | Ollama provably never received the request, so it may be sent again anywhere (REQ-25) |
| **Ollama** | The real Ollama server on the node, bound to `127.0.0.1:11435` |
| **error envelope** | The JSON error body Seriatim produces (ADR-001 §5.4) |
| **PPE** | The Docker Compose test environment with CPU-only micro-models (§8.3) |

## 4. Requirements

### 4.1 Sidecar: classification, gate and passthrough

- **REQ-1. Placement.**
  - The sidecar MUST listen on a configurable address and port (default port 11434).
  - It MUST forward to Ollama at a configured URL (default `http://127.0.0.1:11435`).
  - It MUST refuse to start if that URL is not a loopback literal, or if it is HTTPS. Plain
    HTTP over loopback is the only upstream.

  *Tests:* C4, P1.
- **REQ-2. One at a time.**
  - The sidecar MUST admit at most `SERIATIM_NODE_SLOTS` gated requests at once (an integer
    ≥ 1, default 1).
  - A *draining* slot counts as in use.
  - The limit MUST hold under every interleaving of arrivals, completions, disconnects,
    errors, keep-alive reuse and cancellation.

  *Tests:* G1–G12, B4, H8, E16.
- **REQ-3. Immediate admission 429.** When no slot is free, a gated request MUST get HTTP 429
  with all of these:
  - `Retry-After` in whole seconds: the configured value (default 15), or the time left in a
    drain, whichever is larger;
  - `X-Seriatim-Gate: busy`;
  - an error envelope with `error_code: GPU_BUSY`, `retryable: true`, `replay_safe: true`,
    `source: sidecar` and `retry_after`.

  The sidecar MUST answer **before reading the request body** and **without contacting
  Ollama**. CI proves both, with packet capture in the PPE. CI also checks a latency bound of
  p99 < 250 ms in the PPE; the in-process component test bound is 100 ms.

  *Tests:* B1, B3, P2.
- **REQ-4. No queue.**
  - The sidecar MUST NOT wait for a slot.
  - The deployed Ollama MUST run with `OLLAMA_NUM_PARALLEL=1`, and the deploy check REQ-53
    verifies it. Admission never relies on it. It is the backstop for the drain window
    described in G1.

  *Test:* B1 (the rejected request's latency).
- **REQ-5. Classification.** Every request is classified once, from its method and its **raw**
  path, into one of three classes (`classify()` in TD-slice-1 §2.2). That one result decides
  both admission (gated or not) and, from slice S2, the scope a key needs.
  - **Seriatim's own paths.** Anything under `/seriatim/` is reserved. A known path with the
    right method is served by Seriatim. A known path with the wrong method gets 405
    `METHOD_NOT_ALLOWED`. Any other path under `/seriatim/` gets 404 `NOT_FOUND`. These are
    never forwarded to Ollama.
    - **Their scopes** are fixed by the contract (`x-seriatim-scope` on each path):
      `/seriatim/health` needs no key; the sidecar's `/seriatim/status` needs any key
      (`any`: `infer`, `control` or `admin`); `/seriatim/nodes`, `/seriatim/models` and
      `/models/select` need `infer`; the sidecar's `/seriatim/admin/offline` and `/online`
      need `control` (TD-slice-4c §2.4, #131); every other `/seriatim/admin/*` route needs
      `admin`.
    - **Redaction.** With an `infer` or a `control` key, the operator's offline `reason`, `changed_by`, and
      every slot's holder details (`path`, `model` and `request_id`) are returned as
      `null`. A key can't be matched to a slot across the gateway, so no slot is shown in
      full to an `infer` or a `control` key. On `/seriatim/nodes` the gateway redacts its cached copies,
      fetched with the node's admin key: each `admin_state`, and the embedded status's
      `admin_state` and slots. An `admin` key sees everything. The fields stay present, so the
      schema is the same for every scope. In unauthenticated test mode, where no key is presented
      and every route passes, status is shown in full (TD-slice-4a Q11).
    - **Capacity is not redacted** (TD-slice-4b Q16, S4b-R16). Status's `capacity` is the
      same for every key, each device's `uuid`, `name` and figures included: it is
      information for operators, and a GPU's identity gives an `infer` holder nothing to act
      on. The risk this leaves is ADR-001's T12.
  - **Explicit allowlist (ungated).** Exact method and path pairs, each verified to exist in
    the supported Ollama version. S0b probes every listed pair against that version and
    records the result, and a test checks the allowlist against the record:
    - `GET /`, `HEAD /`, `GET /api/tags`, `GET /api/ps`, `GET /api/version`, `POST /api/show`
      and `GET /v1/models` need the `infer` scope;
    - `POST /api/pull`, `POST /api/push`, `POST /api/copy`, `DELETE /api/delete`, `HEAD /api/blobs/sha256:<64 hex>` and
      `POST /api/blobs/sha256:<64 hex>` need the `admin` scope.
  - **Known inference (gated, `infer` scope):** `POST /api/generate`, `POST /api/chat`,
    `POST /api/embed`, `POST /api/embeddings`, `POST /v1/chat/completions`,
    `POST /v1/completions` and `POST /v1/embeddings`.
  - **Gated, `admin` scope:** `POST /api/create`. Converting and quantising a model loads the
    machine, so it waits for the GPU like inference does.
  - **Everything else** is gated **and** needs the `admin` scope (ruling Q5). This covers
    unknown paths, other methods on known paths (including `OPTIONS`) and new Ollama
    endpoints. A new endpoint therefore fails safe.
  - **Paths are matched exactly.** No trailing-slash folding, no case folding and no segment
    collapsing.

  *Tests:* K1, K2, K5, K6, H6, H7, H22.
- **REQ-6. Passthrough.**
  - The sidecar MUST forward the method, the raw path, the query string and the request body
    bytes unchanged.
  - It MUST return Ollama's status and body bytes unchanged, including `application/x-ndjson`
    and `text/event-stream` streams and `/api/pull` progress.
  - It MUST forward streams incrementally: a chunk reaches the client before Ollama sends the
    next one.
  - Only the headers listed in ADR-001 §5.3 are changed. Those are hop-by-hop headers, `Host`,
    credentials, `Accept-Encoding`, CORS headers and Seriatim's reserved headers.
  - No `Access-Control-*` header appears on any sidecar response: not on Seriatim's own
    responses (errors, refusals, health), and not on Ollama's, from which every such header is
    removed. Seriatim serves no CORS (ruling S2-R7).
  - **No heartbeat.** Seriatim MUST NOT add a liveness line (a heartbeat, "still working" or
    acknowledgement) to a response. REQ-24's single final error record, followed by an
    abort, is not one. For generation, streaming is the liveness signal: with `stream: true`
    a generation request gets chunks as the model produces text or thinking, and the
    sidecar forwards each chunk incrementally (above). Pull and push send progress
    records (status, byte counts), also forwarded incrementally, but a record is not a
    liveness signal: a stalled transfer can keep emitting records with unchanged `digest`
    and `completed` values (ADR-001 D4), so a client must not reset a stall deadline on a
    record alone. Embeddings do not stream
    (Ollama 0.40.22): a `POST /api/embed` batch returns one JSON body when it completes,
    whatever `stream` says, so a caller treats it like `stream: false`. A healthy stream can still be silent, before its first chunk
    and while Ollama holds back a tool call until it is complete; the sidecar adds nothing
    to fill the gap. A heartbeat
    was considered and rejected (#179; ADR-001 D4): it would change the bytes, NDJSON has
    no comment syntax for one, and it would hide a stuck model behind a node that keeps
    saying "working". README's "Long requests" section tells clients how to wait.

  *Tests:* H1–H5, S1–S3, P1, P3, P5; TD-slice-2 §8: A14.
- **REQ-7. Options unchanged.** Seriatim MUST NOT re-serialise a body, add or remove a field, or
  change any option. It MUST never lower `num_ctx`. A body is read only to apply REQ-8 and
  REQ-9 on the sidecar, and on the sidecar to record `model` for status and the log (REQ-17,
  REQ-22), by a parse that never refuses or changes the body, and on the gateway to read
  `model` for routing (REQ-32) (TD-slice-3 Q3). Reading never changes the bytes forwarded.
  The sidecar's own unload requests while offline (REQ-19a; TD-slice-4c §2.3) are not a
  client's: `POST /api/generate` with `{"model": <name>, "keep_alive": 0}` and no prompt,
  for an embedding model too. They never pass the gate, take no slot
  and write no access line; each request is logged at `INFO` as
  `unload model=<name> path=<route> result=<…>`.

  *Tests:* H2, P1; TD-slice-3 §8: N8, P8; TD-slice-4c §8: AS24.
- **REQ-8. `num_ctx` limit (ruling Q2: reject).**
  - An operator MAY set a maximum `num_ctx` per model pattern (exact names or `*` globs). Two
    patterns that can match the same name are a configuration error at startup; S3 defines a
    deterministic overlap test.
  - **The setting.** The limits are `[[num_ctx_limits]]` tables, each a `pattern` and its
    `max` (1 to 2³¹−1), in the `SERIATIM_NODE_CONFIG` file only (REQ-23). There are at most
    256 tables.
    - A pattern is written in Ollama's short form: lower case, without the
      `registry.ollama.ai/` and `library/` prefixes, and with a tag, unless the last segment
      has a `*`.
    - A request's `model` is put into that same form before it is matched, so `Llama3` and
      `library/llama3` are both `llama3:latest`.
    - Patterns must be unique and must not overlap; startup stops with exit code 2 otherwise.
    - A model that matches no pattern is not limited.
  - **Read as Ollama reads.** Top-level keys are matched case-insensitively, under Go's
    `encoding/json` folding, so `OPTIONS` and `optionſ` are `options`. Keys inside `options`
    are matched exactly.
  - A request over its limit gets HTTP 422 `NUM_CTX_EXCEEDS_LIMIT`, with `limit` and a `hint`.
    Ollama is not contacted.
  - There is no clamp mode and no flag mode. With no limits configured, native routes are not
    checked; `/v1` routes always are (REQ-9, S3-R2).
  - **Strict inspection.** Each of these gets 400 `NUM_CTX_AMBIGUOUS` and is never guessed at:
    duplicate JSON keys at any level the check reads; a `num_ctx` that is not a positive
    integer (booleans, floats, strings and negatives are all rejected); and `num_ctx` set both
    at the top level and in `options`, even to equal values.
  - A gated JSON body that cannot be parsed while a check needs it gets 400
    `BAD_REQUEST_BODY`.

  *Tests:* TD-slice-3 §8: N1–N10, P8, P9.
- **REQ-9. `num_ctx` on `/v1` (ruling Q3: reject with a hint).** Ollama's `/v1` routes ignore
  `num_ctx` (E1b). A `/v1/*` request that carries `num_ctx`, at the top level or in `options`,
  MUST get 400 `NUM_CTX_UNSUPPORTED_ROUTE`. Its `hint` names the native `/api/chat`, where
  `options.num_ctx` works. The strict inspection rules of REQ-8 apply.

  *Tests:* TD-slice-3 §8: N4, N8.
- **REQ-10. Release and drain.** A held slot ends in one of two ways:
  - **Clean end.** Ollama's response finished normally, and the sidecar read all of it from
    Ollama. The slot becomes *free*. The GPU work is over at that point. If the final write
    to the client then fails, that is logged, but it does not change the slot, because
    nothing is running on Ollama any more.
  - **Abnormal end.** The client disconnected, Ollama failed, the hold limit passed, or an
    internal error occurred after the request was sent to Ollama. The upstream connection MUST
    be closed first. The slot then becomes *draining* for `SERIATIM_NODE_DRAIN_S` (default 10,
    at least 1), and only then free.

  Closing a connection makes Ollama cancel the generation, but it does not prove that the GPU
  has stopped. The drain covers that window, and it is time-based, not proof (G1).
  - **Choosing the default.** It is checked against the cancellation latency measured in the
    PPE (P6). S5 and S6 measure it again on each GPU node, and record it.
  - **Replacing it.** A later slice may replace it with a positive signal, but only if one is shown to be
    reliable.
  - **Unproven closure.** If closing the upstream connection fails or times out, closure is
    unproven. The slot then stays *stuck* until the sidecar restarts, health reports it, and
    it is never freed by a timer (REQ-11).
  - **Rejected before Ollama.** A request rejected after taking its slot but before
    anything was sent to Ollama frees the slot at once, with **no drain**, because nothing
    ran: 400 (`BAD_REQUEST_BODY`, `NUM_CTX_AMBIGUOUS`, `NUM_CTX_UNSUPPORTED_ROUTE`), 408
    `REQUEST_BODY_TIMEOUT`, 413 `BODY_TOO_LARGE` (a body that grows past the limit), 422
    `NUM_CTX_EXCEEDS_LIMIT`, and a client that disconnects while its body is being read.
    (`BAD_PATH`, and a 413 on `Content-Length`, are answered before any slot is taken.) A failed connect to Ollama (502 `UPSTREAM_UNAVAILABLE`) sent
    nothing either, and also frees the slot with no drain.
  - While a slot drains, `/seriatim/status` reports it, and new gated requests get the
    admission 429.

  *Tests:* B2, S4–S9, S11, S14–S16, S20, S21, E1, E3–E5, E7, E9, E15, F1–F5.
- **REQ-11. No forced release.** The sidecar MUST NOT free a slot while the request holding it
  may still be talking to Ollama. A leaked slot shows up as a fault (REQ-18), never as two
  requests running at once.

  *Tests:* G5, S7, S11–S13, F4, E16.
- **REQ-12. Maximum hold.** A request MUST be cut off once it has held its slot for
  `SERIATIM_NODE_MAX_HOLD_S` seconds (default 1800).
  - Before the response headers were sent: HTTP 504 `LOCK_HOLD_EXCEEDED`.
  - After the headers were sent: an error record or an abort, as in REQ-24.
  - In both cases: upstream closed, then drain, and a `CRITICAL` log line.

  *Tests:* S7, S8.
- **REQ-12a. Restart.** On startup, the sidecar MUST treat every slot as draining for
  `SERIATIM_NODE_DRAIN_S`, and answer gated requests with 503 `NODE_STARTING` plus
  `Retry-After`. A previous sidecar process that was killed with work in flight had its
  upstream sockets closed by the operating system, which is the same cancellation that the
  drain covers. Ollama is not restarted with the sidecar; ADR-001 D10 says why.

  *Tests:* R1, R2.
- **REQ-12b. One sidecar per Ollama.**
  - At startup the sidecar MUST take an exclusive, host-wide lock (an OS file lock) named
    after its upstream's port (`upstream-<port>.lock`). The upstream is always loopback, so
    the port identifies it on the host.
  - **Where the lock lives.** The lock directory is fixed and system-wide:
    `%ProgramData%\seriatim\run` on Windows, `/Library/Application Support/seriatim/run`
    on macOS, `/run/seriatim` on Linux. On macOS that is outside Homebrew's tree, whose
    directories may belong to an unprivileged user, or may not exist (Apple Silicon uses
    `/opt/homebrew`). Every account therefore meets the same lock.
  - **No override in production.** `SERIATIM_NODE_LOCK_DIR` can change it only in test
    mode (`ALLOW_UNAUTHENTICATED=true`); from S4a-5 the PPE runs as a node and sets the
    default. That way two production sidecars can never be configured apart.
  - **Second line of defence.** The local-only check (REQ-53) also verifies that exactly one
    sidecar process runs on the host.
  - If the lock is held by another process, or cannot be created, the sidecar MUST exit with
    code 3 and a message.

  *Tests:* R3, R4, R6–R9.

### 4.2 Sidecar: authentication (slice S2)

- **REQ-13. Bearer keys.**
  - Every endpoint except `GET /seriatim/health` MUST require `Authorization: Bearer <key>`.
  - **Health reads no credentials.** `GET /seriatim/health` never reads `Authorization`, so
    a missing, wrong or ambiguous one never changes its answer (ruling S2-R5).
  - **Credentials come from headers only.** A key is read only from the `Authorization`
    header, never from the query string, cookies or any other header. `X-API-Key` is not
    accepted; no existing client uses it (ruling Q7).
  - **Residual risk: keys in URLs.** A client that puts a key in the query string leaks it to
    whatever logs URLs: proxies, browser history, and Ollama itself, which receives the query
    string unchanged (REQ-6). The sidecar does not accept it as a credential and never logs
    query values (REQ-22) (ruling S2-R6).
  - **Ambiguous credentials** get 400 `AUTH_AMBIGUOUS`: more than one `Authorization` header,
    a scheme other than Bearer, or a Bearer value with embedded whitespace.
  - The sidecar MUST compare the request key's SHA-256 against **every** configured hash with
    a constant-time comparison, without stopping early.
  - A missing key gets 401 `AUTH_MISSING`. A wrong key gets 401 `AUTH_INVALID`. Both carry
    `WWW-Authenticate: Bearer` and `retryable: false`.
  - Credentials MUST NOT be forwarded to Ollama or logged.

  *Tests:* TD-slice-2 §8: A1, A2, A6, A8–A11, A13; in the PPE, P10 (from S4a-5).
- **REQ-14. Scopes (ruling Q5).**
  - A key has the scope `infer`, `control` or `admin`. The admin key is a separate key; an
    `admin` key may also use `infer` and `control` routes.
  - A `control` key (#131, TD-slice-4c §2.4) may use only the sidecar's offline/online
    switch and the read-only `/seriatim/status` and `/seriatim/health`: never an Ollama
    route, gated or not, and never an `admin` route. It lets a program that shares a node's
    GPU hand the GPU over and back without holding a key that can delete models.
  - The scope each route needs comes from REQ-5, so unknown endpoints need `admin`.
  - A key without the scope a route needs gets 403 `FORBIDDEN_SCOPE`.

  *Tests:* TD-slice-2 §8: A2, A7; TD-slice-4c §8: AS21, AS22 (the `control` scope).
- **REQ-15. Fail closed on missing keys.**
  - With no keys configured, the sidecar MUST refuse to start, unless
    `SERIATIM_NODE_ALLOW_UNAUTHENTICATED=true` is set. That setting exists for tests (and,
    until S4a-5, for the PPE, which runs with keys from then on, §8.3); it logs a `WARNING` at
    startup and, from S2, every hour, whether or not keys are configured (ruling S2-R1). The hourly `WARNING` line is written whatever
    `SERIATIM_NODE_LOG_LEVEL` says (TD-slice-2 §2.4).
  - When keys are configured, `ALLOW_UNAUTHENTICATED=true` MUST NOT disable authentication
    (ruling S2-R1).
  - The sidecar MUST refuse a non-loopback listen address unless authentication is configured
    and the exposure check (REQ-19) is active. `ALLOW_UNAUTHENTICATED=true` never relaxes
    this: with it set, the sidecar listens on loopback only (ruling S2-R2). The exposure
    check has no off switch, so from S4a it is active in every sidecar, and the rule is
    (TD-slice-4a §2.6; ruling S4a-R15):
    - `SERIATIM_NODE_LISTEN_HOST` MUST be an IP literal, IPv4 or IPv6, without a zone
      (`%…`). A host name is refused: uvicorn would resolve it after these checks, so they
      couldn't know what it binds;
    - it MUST be loopback, a wildcard (`0.0.0.0` or `::`), a unicast IPv4 address, or a
      global-unicast or unique-local (ULA) IPv6 address (ruling on #164). Link-local,
      multicast and IPv4-mapped addresses are refused in every mode, as are the IPv4
      broadcast address, the reserved `240/4` block, the "this network" `0/8` block other
      than `0.0.0.0`, and any other IPv6 address outside the global `2000`/3 and
      unique-local `fc00`/7 prefixes (TD-slice-4a §2.6 gives each prefix). Keys stay required for anything that isn't
      loopback: trust rests on the keys, not on the network;
    - a loopback address (`127.0.0.0/8`, `::1`) is accepted in every mode;
    - any other address, the wildcards `0.0.0.0` and `::` included, is accepted only when
      keys are configured and `ALLOW_UNAUTHENTICATED` is not set. The refusal names what is
      missing;
    - `SERIATIM_NODE_LISTEN_PORT` MUST differ from the port of `SERIATIM_NODE_OLLAMA_URL`, so
      the exposure check can never mistake the sidecar for Ollama.

    Each refusal exits with code 2 (REQ-23). `::` listens on IPv6 only, on every platform;
    set `0.0.0.0` or a specific address to reach IPv4 clients. In slices S1 to S3 the
    sidecar listened on loopback only, and the PPE reached it through container networking
    (S2-R2). From S4a-5 the PPE's sidecar listens on `0.0.0.0` with keys, as a node does
    (§8.3; ruling S4a-R16).

  *Tests:* C5, C11; TD-slice-2 §8: A4, A12; TD-slice-4a §8: X7.
- **REQ-15a. Source check (macOS nodes; TD-slice-6 §4.3).** When
  `SERIATIM_NODE_ALLOWED_PEERS` names one or more IP addresses, the sidecar MUST refuse a
  connection whose socket peer is neither loopback nor one of them, before authentication or
  any body read, with 403 `PEER_NOT_ALLOWED`, logging a `peer_refused` event without the
  address. It MUST NOT take the peer from a proxy header. An IPv4-mapped peer is judged
  by its IPv4 address. An entry that isn't a single IP address exits 2, and so does an IPv6
  link-local one: the socket's address names no interface, so the same address on another
  link would pass. Unset, nothing changes.
  The macOS installer sets it to the gateway's addresses, so that a lapse of the packet filter
  admits no one else.

  *Tests:* TD-slice-6 §9: NP1.

### 4.3 Sidecar: status, health, capacity, admin switch and exposure (slices S4a to S4c, as noted)

- **REQ-16. Capacity, measured and reported (slice S4b).** `GET /seriatim/status` reports a
  `capacity` object (contract schema `Capacity`). Every figure names its source, and none is
  ever estimated or invented.
  - **What it is for.** In Phase 1 the report is **information**. The gateway shows it in
    `/seriatim/nodes` next to each node's configured eligibility (REQ-42), so the operator can
    set those numbers from real data. Routing does not use it (REQ-32). Automatic admission
    from measured capacity is a later slice, "Measured fit" (ADR-001 D14).
  - **NVIDIA** (`source: nvidia-smi`). One sample is these steps, in this order:
    1. **Inventory A:** `nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used,memory.free,pci.bus_id
       --format=csv,noheader,nounits` (the bus id for the index rule below, TD-slice-4b Q12).
    2. **Processes:** `nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory
       --format=csv,noheader,nounits`.
    3. **The tree:** the Ollama service's process tree (below), read in every sample, after
       the process query, so every Ollama process the query lists already existed when the
       tree was read, and a runner a model load starts during a measurement is found by the
       sample that lists it.
    4. **Ollama's view:** `GET /api/ps` on the local Ollama.
    5. **Inventory B:** the same query as step 1.

    Figures are MiB, converted to bytes as × 1 048 576.
    - **The inventory is authoritative.** The process rows' `gpu_uuid` values must be a
      **subset** of the inventory's UUIDs. A device with no process rows has
      `ollama_used = 0`; an idle GPU is normal, not an error. An inventory that fails (a
      non-zero exit, a timeout at its own 2 s, output that is malformed or past the output
      cap) ends the measurement with its error, and one that lists no device is
      `unavailable` with the error `nvidia-smi listed no devices`: a host with `nvidia-smi`
      and no device is a broken GPU host, not one with no GPU. A bracketed inventory memory
      field (`[N/A]`, `[Not Supported]`) makes the inventory malformed.
    - **Three outcomes of the process query are kept apart:**
      - **Succeeded and empty** (exit 0, no rows): no compute processes.
      - **Failed** (a non-zero exit, a timeout at its own 2 s, or a run refused because an
        abandoned probe command still runs): attribution is unavailable on every device,
        and the WDDM rule below applies.
      - **Malformed** (a row with the wrong field count, or a UUID not in the inventory): the
        sample is discarded, and the probe reports `unavailable` with an error.
    - **Whose memory it is.** Memory is credited to Ollama only through the **process tree
      of the configured Ollama service**. The sidecar finds the service's main PID from the
      service manager, by `SERIATIM_NODE_OLLAMA_SERVICE`. Its default is the service the
      install script creates: `seriatim-ollama` (Windows Service Control Manager),
      `org.seriatim.ollama` (launchd) or `ollama.service` (systemd).
      - **The tree** is that PID, plus `psutil.Process(pid).children(recursive=True)`. On
        systemd it also includes every PID in the unit's cgroup (`cgroup.procs`), so a
        runner that was re-parented is still found. A process that exits while the tree
        is read (`NoSuchProcess`) is skipped, and `AccessDenied` makes attribution
        unavailable.
      - **The rule.** A process row counts as Ollama's only if its PID is in that tree.
      - **The cross-check.** On a node with one visible device whose attribution is
        otherwise available (the tree read, the process query succeeded, the tree's rows
        numeric), if `/api/ps` reports `size_vram > 0` but no row in the tree has memory,
        attribution is treated as unavailable (below), and the sample counts as a failed
        check (retried; if the last complete sample's check fails, see below). Matching on executable names is
      not enough, because another Ollama could run on the same machine.
      - **Names are compared by basename, case-insensitively.** Windows reports
        `process_name` as a full path in varying case. Names are only a cross-check, on the
        process rows whose memory is credited: a row whose PID is in the tree and whose
        basename is not one of Ollama's executables is still counted, and that basename is
        logged once per PID. The tree's processes without a process row (such as a service
        wrapper) are not compared (TD-slice-4b Q20). A `process_name` that is wholly
        bracketed (`[Insufficient Permissions]`, as a non-admin `nvidia-smi` on Windows
        prints it) is unknown, not unexpected: the row is counted by the rule above, and
        nothing is logged.
      - **Which service managers.** The lookup is built for the Service Control Manager and
        systemd, where NVIDIA nodes run. launchd's is not: no supported Mac has an NVIDIA
        GPU, and the Apple probe never attributes, so on macOS the setting's default,
        `org.seriatim.ollama`, is read only by REQ-53's check (TD-slice-4b Q8). The name is
        1 to 256 characters, without control characters, and MUST NOT begin with `-`, since
        it is passed to `systemctl`; anything else is exit code 2.
      - **If the service PID can't be found,** or the tree can't be read, attribution is
        unavailable on every device, and the report carries the warning `attribution
        unavailable: <the tree's error>`.
    - **Usable memory, per device.**
      `usable = min(total, free + ollama_used)`, with `basis: free_plus_ollama`. Each device
      reports `ollama_used_bytes`: the attributed figure, the credited `/api/ps` figure under
      `free_plus_ps`, or `null` under `free_only`, and `other_used_bytes`, other programs'
      memory: `used_bytes - ollama_used_bytes` floored at 0, or `null` where
      `ollama_used_bytes` is `null` (#134). Ollama's own
      models can be evicted, so they don't reduce capacity; memory used by any other process
      does.
    - **When per-process attribution is unavailable for a device**, it falls back as below.
      That happens when any row of Ollama's tree on that device has an unknown
      `used_memory`: any bracketed value, `[N/A]` (as under the Windows WDDM driver),
      `[Insufficient Permissions]` and the like (TD-slice-4b Q12). An unknown figure on a
      row outside the tree changes nothing, since that memory is in `memory.used` already.
      It also happens when the process query failed, or when the
      service's process tree could not be read, including descendants it was denied
      access to. The process figures and the `/api/ps` credit are never added together
      for the same device. The fallback:
      - **One visible device** (after `CUDA_VISIBLE_DEVICES` filtering, so a multi-GPU host
        restricted to one device counts as one):
        `ollama_used = min(Σ size_vram from /api/ps, total − free)`, with
        `basis: free_plus_ps`. So the memory Ollama already holds is still counted as its
        own, and a second request for a loaded model does not see a smaller GPU. Each
        model's `size_vram` must be an integer of 0 or more; a model whose `size_vram` is
        missing or anything else makes the `/api/ps` read count as failed (below), so no
        credit is ever negative or fractional.
      - **More than one visible device:** `/api/ps` doesn't say which device holds what, so
        each device reports `usable = free`, with `basis: free_only`, and a warning.
      - **If `/api/ps` also fails,** `basis: free_only`.
    - **The sample is not atomic.** The figures are reported from inventory B. Inventory A
      is a consistency check:
      - **What must agree.** A and B must list the same UUIDs with the same totals.
        `memory.used` and `memory.free` on every device must each differ by at most 1 % of
        that device's total.
      - **Also checked:** `ollama_used ≤ min(used_A, used_B)` on every device whose
        attribution is available (the tree read, the process query succeeded, the tree's
        rows numeric). A sample that breaks it is retried.
      - **Retries.** A sample whose device lists or totals differ, whose figures differ, or
        whose check fails is retried: up to 3 retries, so at most 4 samples, within the
        measurement's time bound (TD-slice-4b Q4). The first sample that agrees and passes
        is reported.
      - **If none agrees, the last complete sample decides** (TD-slice-4b Q19), whatever
        the earlier ones gave:
        - **its device lists or totals differ:** there is no pair to compare. The report
          is `source: unavailable`, with the error `inventory changed`;
        - **its figures differ:** every device reports, from that sample,
          `free_bytes = min(free_A, free_B)`, `used_bytes = max(used_A, used_B)`,
          `usable = free_bytes` and `basis: free_only`, and the report has
          `transition: true`;
        - **its check failed:** that sample is reported with attribution unavailable on
          every device (the fallback above), with the warning `attribution cross-check
          failed`, and without `transition`: the inventories agree, so only the
          attribution is in doubt (TD-slice-4b Q18).
      - **The time bound.** A sample the measurement's time bound cuts short is
        incomplete and ignored, and the probe makes no further call; a command cut by it
        is not a tool failure. If no sample completed, the report is `unavailable` with
        the error `capacity probe timed out`.
      - **What the check can't catch.** A model that loads and unloads between A and B, or
        memory that moves between Ollama and another process at a constant total. The
        report is therefore a measurement with an uncertainty of up to that 1 % plus one
        model's change, not an exact figure. That is acceptable in Phase 1, where it is
        information for the operator (D14).
    - **Which devices.** If `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` is set, only the devices it
      names are reported. It must equal the Ollama service's `CUDA_VISIBLE_DEVICES`, and the
      local-only check (REQ-53) verifies that it does.
      - **Full UUIDs** (`GPU-` followed by the whole UUID) are matched against the
        inventory's `uuid`, the hex part case-insensitively and the `GPU-` prefix as
        written. CUDA also accepts unique prefixes, but Seriatim deliberately
        rejects them as a configuration error, so that both sides name exactly one device.
      - **Indices** are accepted only if the Ollama service also sets
        `CUDA_DEVICE_ORDER=PCI_BUS_ID`, verified by REQ-53. The probe never assumes that a
        CUDA index equals `nvidia-smi`'s `index`. It queries `pci.bus_id` too, sorts the
        devices by bus id, and maps CUDA index *n* to the *n*-th device's UUID. Bus ids
        that are not all known and distinct (empty, bracketed such as `[N/A]`, or
        repeated) give no order: the probe reports `unavailable` with the error
        `pci.bus_id unknown or repeated: CUDA_VISIBLE_DEVICES indices cannot be mapped`.
      - **An empty value, or `-1`,** hides every GPU, as it does for CUDA. The probe then
        reports `source: none`, with a warning.
      - **Other forms**, such as negative numbers or text, are configuration errors. An
        entry that matches nothing (a UUID no device has, an index past the last device) is
        found by the probe, which reports `unavailable` with the error
        `CUDA_VISIBLE_DEVICES entry matches no device` (TD-slice-4b Q10); each inventory is
        matched as it lists the devices.
      - **MIG entries** (`MIG-…`) are not supported in v1. The probe reports `unavailable`
        with the error `MIG devices are not supported`, without running `nvidia-smi`.
      - **The filter comes after the checks.** Each inventory and the process query are
        validated whole first; then a hidden device's inventory rows are dropped, and a
        process row counts only through a visible device's UUID, so a process on a hidden
        GPU is neither malformed nor counted. The visible devices are chosen from each
        inventory as soon as it is validated, so an entry that matches nothing in inventory
        A (or bus ids that can't be ordered) ends the measurement right after it, before the
        process query runs.
    - **More than one device.** Every device's figures are listed. The node's `usable_bytes`
      is the **largest single device's** `usable`, because Ollama's split of a model across
      GPUs is not exposed. The node's `basis` is that device's basis; a tie goes to the
      lowest index.
  - **Apple Silicon** (`source: apple-metal`):
    - **Apple Silicon is required.** The probe reports `apple-metal` only when `sysctl
      hw.optional.arm64` is 1 and, when Metal can be read, Metal's `hasUnifiedMemory` is
      true. Metal's flag alone is not enough: an Intel Mac's integrated GPU reports unified
      memory too. Any other Mac is `source: none`.
      - **A missing OID** (`unknown oid`) for `hw.optional.arm64` means "not Apple
        Silicon", so `source: none`, not a probe failure. Any other failed read of it is
        `unavailable` with the error `hw.optional.arm64 unreadable`: the probe can't tell
        whether the machine is Apple Silicon.
      - **"Metal can't be read"** covers: the binding is not installed, the import fails,
        or `MTLCreateSystemDefaultDevice()` returns `None`, as it can in a daemon or
        headless context; and, so no budget is ever negative, a negative
        `recommendedMaxWorkingSetSize()`. PyObjC exposes `hasUnifiedMemory()` and
        `recommendedMaxWorkingSetSize()` as methods.
      - **A failed read of `iogpu.wired_limit_mb`**, including an unknown OID, gives
        `wired_limit_mb: null`, and the next budget source is used. It is not a probe
        failure. A negative value is read as a failed one.
    - **The total** unified memory comes from `sysctl hw.memsize`, as `total_bytes`. If it
      can't be read, or is not above 0, the probe reports `unavailable` with the error
      `hw.memsize unreadable`.
    - **The GPU budget** (`usable_bytes`), the first that applies:
      1. **A raised wired limit.** `sysctl iogpu.wired_limit_mb` above 0 means the operator
         raised the GPU limit on purpose. Then `usable_bytes = min(wired_limit_mb × 1 048 576,
         hw.memsize)`, with `basis: wired_limit`. This applies even when Metal can't be read,
         as can happen under a LaunchDaemon.
      2. **Metal's recommendation.** `MTLCreateSystemDefaultDevice().recommendedMaxWorkingSetSize`,
         read through the `pyobjc-framework-Metal` dependency, which every macOS install
         has (its marker is `sys_platform == 'darwin'`; `basis: recommended_working_set`). It is Apple's *recommended* budget
         for keeping performance, not a measurement of free memory, and not a hard cap.
         Like the wired limit, it is capped at `hw.memsize`.
      3. **Neither** (no raised limit, and Metal unavailable): the probe reports `unavailable`
         with an error. There is no fallback to a fraction of RAM.

      `wired_limit_mb` itself is reported: 0 when unset, `null` when unreadable. S6 records
      both values on real hardware, before and after raising the limit.
    - **Memory pressure.** `sysctl kern.memorystatus_vm_pressure_level` is mapped
      explicitly: 1 → `normal`, 2 → `warn`, 4 → `critical`.
      - **Any other value, or a failed read,** gives `memory_pressure: null` and a
        `pressure_error`. The rest of the report still stands.
      - **Not used for routing in Phase 1.** It is reported for the operator.
    - **The limitation.** Memory that other programs use on a Mac is not subtracted, because
      it cannot be attributed to the GPU.
  - **No GPU found** (`source: none`): no probe applies, for example a CPU-only machine,
    AMD or Intel graphics, or a Mac without unified memory. `usable_bytes: null`, and no
    devices.
  - **Which probe runs** (TD-slice-4b Q2) is decided at each measurement, by
    `SERIATIM_NODE_CAPACITY_PROBE`:
    - **`auto`** (the default): on macOS the Apple probe, which itself reports
      `apple-metal` or `none` (above). Anywhere else the NVIDIA probe when `nvidia-smi` is
      on the sidecar's `PATH`, and otherwise `source: none`: a Linux or Windows host without
      `nvidia-smi` is a host with no supported GPU (or one whose `nvidia-smi` is missing
      from the sidecar's `PATH`, so REQ-19a treats it as no evidence of a node without a
      GPU, #313).
    - **`nvidia-smi` or `apple-metal`** pins that probe, which always runs. A pinned NVIDIA
      probe with no `nvidia-smi` on `PATH` is `unavailable` with the error `nvidia-smi not
      found`, never `none`, so a GPU node that lost its tool is not reported as having no
      GPU. A pinned Apple probe off macOS reads nothing it can use, and is `unavailable`.
    - **`none`** reports `source: none` without running anything.
    - **`cpu-only`** reports as `none` does, and is also the operator's word that the node
      has no GPU, so REQ-19a's hand-off needs no GPU reading (#313). A pinned `none` only
      turns the probe off, and a GPU may still be there.
  - **A probe that fails, times out or returns malformed output** gives
    `source: unavailable`, `usable_bytes: null`, no devices and an `error`. The contract
    has one shape for every failure, whatever the platform.
  - **The time bound** (TD-slice-4b Q3). Each command stops at 2 s, and the whole
    measurement, retries included, at `SERIATIM_NODE_CAPACITY_PROBE_TIMEOUT_S`
    (`0 < t ≤ 30`, default 10 s). A measurement that hasn't handed its result back 1.5 s
    after that (the wait for a cut command, and the probe's own work) is `unavailable`
    with the error `capacity probe timed out`.
  - **Context and cache settings** are reported for the operator and for the later "Measured
    fit" slice: `default_num_ctx`, `kv_cache_type` and `flash_attention`. They come from
    `SERIATIM_NODE_OLLAMA_CONTEXT_LENGTH`, `SERIATIM_NODE_OLLAMA_KV_CACHE_TYPE` and
    `SERIATIM_NODE_OLLAMA_FLASH_ATTENTION`, which must equal the Ollama service's own
    settings. The local-only check (REQ-53) verifies that they do. Each is `null` when unset.
  - **Freshness** (TD-slice-4b Q5). The sidecar measures on a status request, and caches the
    report for at most 5 s from the end of its measurement; a failed report is cached like
    any other. One measurement runs at a time: requests that arrive while it runs wait for
    it, and none starts a second, so a node measures at most once per 5 s however often
    status is polled. Every report carries `measured_at`, the moment its figures describe.
    The one exception is `online` (REQ-19a; TD-slice-4c §2.5, #134): it never reports
    figures from a measurement that started before the call. It may share an eligible one,
    a measurement that started after the call: two `online` calls that both arrive while
    an earlier measurement runs may get the same next report, whether they join it while
    it runs or find it cached. Still one measurement at a time: a call awaits a
    measurement that started before it, within that measurement's bound, then starts its
    own unless an eligible one is running or cached. If the earlier measurement passes its
    bound, the call answers `capacity probe timed out` and starts no second probe; so does
    a call that finds a probe thread still held, at once. Its report is cached like any other. So `online` calls
    that don't overlap measure each time, and the 5 s cache bounds status's requests only.
  - **Status and `online`'s 200 wait for it, but nothing else does.** Status reads Ollama (REQ-17) and the
    capacity at the same time, so it answers within the larger of
    `SERIATIM_NODE_HEALTH_PROBE_TIMEOUT_S` and the capacity's bound above, never their sum.
    No measurement happens at startup. Capacity is information: no probe outcome changes
    health, admission or a refusal.
  - **The same for every key** (TD-slice-4b Q16). The report is not redacted for `infer`
    keys (REQ-5).
  - **Pluggable probes.** Each probe is a small platform adapter behind one interface, so
    support for another platform can be added without touching the gate or the router.
  - **Fixtures, not hardware.** In tests, and only in test mode, probes can replay recorded
    output (`SERIATIM_NODE_PROBE_FIXTURE`, accepted only with `ALLOW_UNAUTHENTICATED`). No
    test needs a real GPU.
  - **Before S4b-4** (slices S4a to S4b-3), status reported a staged `capacity`:
    `source: unavailable`, `usable_bytes` and `basis` null, no devices, the context and cache
    settings null, `measured_at` the request's time and `error: "capacity probe not built"`
    (TD-slice-4a §2.2). From S4b-4 it reports the measured one.

  *Tests:* M1–M17 and K-CAP1, with the recorded probe fixtures (§8.1); CP1 (the settings), CP2 (status
  with a replayed probe), CP3 (the probe fixture in a real process); ST4 (the document
  against the contract, with a replayed `none` report); P12 (S4b: the real probes' `none` in
  the PPE, with `default_num_ctx` configured, and the cache); TD-slice-4c §8: AS29
  (`online`'s fresh measurement), AS30 (`other_used_bytes`).
- **REQ-17. Loaded models and slots (slice S4a).** Status includes:
  - Ollama's `/api/ps` list, unchanged. If `/api/ps` fails or cannot be parsed, the field is
    `loaded_models: null` with `loaded_models_error`, never an empty list.
    - **Read on each request.** Status reads `GET /api/version` and `GET /api/ps` at the same
      time, under one deadline of `health_probe_timeout_s` started at the same instant, with
      no cache (TD-slice-4a Q13). It reads through a client of its own, with two
      connections, so proxied traffic and health never delay it, and it never delays
      health. A body over 1 MiB is an error, and its reading stops at the network chunk
      that crosses 1 MiB, so at most one chunk past it is read (TD-slice-4a §2.2).
    - **Fixed errors.** `loaded_models_error` is one of `ollama unreachable` (a connect
      error or any timeout), `ollama answered <status>`, `unreadable /api/ps response` (not
      strict UTF-8 JSON, compressed, not an object, or `models` missing, not a list, or
      with an item that isn't an object) and `/api/ps response too large`. Strict JSON
      refuses a BOM, encodings other than UTF-8, `NaN`, the infinities, numbers that
      overflow a float (`1e999`) and lone surrogate escapes: whatever the response can't
      serialize, since status serializes what it reads. `ollama.reachable`
      and `ollama.version` follow health's rule for `/api/version` (REQ-18), on a body
      parsed as strictly: a `/api/version` body that health reads but strict JSON refuses
      is `reachable: false` in status while health is `ok` (TD-slice-4a §2.3).
    - **Always answered.** Once authorised, status answers 200 whatever Ollama does, during
      the startup quarantine, and whatever the exposure state, which it reports as
      `ollama.exposure` (REQ-19).
  - Each slot's `state` (`free`, `held`, `draining` or `stuck`), and for each holder its
    `path`, its `model` (when known), its `request_id`, `started_at`, `elapsed_s` and
    `drain_remaining_s` (contract `Slot`). `path`, `model` and `request_id` are `null` for
    `infer` and `control` keys (REQ-5).

  *Tests:* G6 (S1); ST1–ST5 (S4a: the `/api/ps` error state, slot details, redaction for
  `infer` keys, the contract, and the route); P10 (S4a: status in the PPE, for both keys,
  against Ollama's own answers); P12 (S4b: capacity in the PPE's status, and its cache).
- **REQ-18. Health (slice S1, extended in S4a and S4c).** `GET /seriatim/health` requires no
  authentication.
  - It returns 200 `{"status":"ok"}` only when all of these hold:
    - Ollama answers `GET /api/version` within 2 s with HTTP 200 and a JSON object whose
      `version` is a non-empty string;
    - no slot has been held longer than its maximum hold plus 30 s, and no slot is stuck
      because closing its upstream connection timed out (TD-slice-1 §3.3);
    - the node is not starting;
    - from S4a, the exposure check has passed;
    - from S4c, the node is not offline by the admin switch (REQ-19a).
  - Otherwise it returns 503. The body has `status: offline` whenever the switch is on, and
    `status: degraded` otherwise. `reasons` lists every cause, including `offline_admin`,
    so an offline node with another fault shows both.
    - **The order of `reasons`:** `ollama_unreachable` or `ollama_bad_response`,
      `slot_overdue`, `slot_stuck`, `starting`, then `ollama_exposed` or
      `exposure_unverified` (from S4a, as REQ-19's check reports), then `offline_admin`
      (from S4c).
  - The body never contains versions, models or addresses.

  *Tests:* HL1–HL9, G11; X5 (S4a: the exposure reasons, in this order); P11 (S4a:
  `ollama_exposed` in the PPE).
- **REQ-19. Exposure check (ruling: fail closed).**
  - At startup and every 5 minutes, the sidecar tries to connect to Ollama's port on each of
    the host's non-loopback interface addresses, IPv4 and IPv6. IPv6 link-local addresses are
    probed with their interface scope id.
  - **No gated request is admitted until the first check has passed.**
  - If any connection succeeds, gated requests get 503 `OLLAMA_EXPOSED` (`retryable: false`).
  - If the addresses cannot be listed, a probe times out, or the check is incomplete, gated
    requests get 503 `EXPOSURE_UNVERIFIED` (`retryable: true`). An uncertain check never
    counts as a pass.
  - There is no warn-only mode.
  - **The check** (TD-slice-4a §2.1):
    - **The addresses:** every address of every interface but loopback (`127.0.0.0/8`,
      `::1`), link-local and unique-local ones included, each once. An IPv6 link-local
      address without a usable scope id makes the listing fail.
    - **One probe** per address: a TCP connect to Ollama's port, closed at once, with
      nothing sent. It ends refused, connected, timed out, or in another error.
    - **The result,** the first rule that applies: the listing failed or found no address →
      unverified (Q6); any address connected → exposed, whatever else timed out (Q7); any
      probe timed out or failed otherwise → unverified (Q5); every probe refused → a pass.
      One exception (ruling S4a-R18, Q18): a timeout on an IPv6 link-local address doesn't
      count once another address was definitely refused or connected, as a macOS node's own
      tunnel addresses never answer. The same holds for an `ENETDOWN` error (Windows:
      `WSAENETDOWN`) on an IPv6 link-local address (#199): its interface is down (a Mac's `nan0`), so nothing can reach
      it. Every other error, and `ENETDOWN` on any other address, still counts. An address
      whose probe never started always counts.
    - **The probe timeout** is `SERIATIM_NODE_EXPOSURE_PROBE_TIMEOUT_S`, 5 s by default,
      because Windows reports a refused connect only after about 2 s (Q4). The listing is
      bounded by the timeout, and the probes, at most 32 at once, by twice it plus 1 s, so a
      check ends within three times the timeout plus 1 s (16 s by default), whatever the OS
      does. A probe still running then counts as timed out.
  - **The monitor** (TD-slice-4a §2.1, §2.3):
    - **The first check runs before the listener opens** (Q2), so no request of any kind
      reaches the sidecar until it has a result. Whatever the result, the sidecar then
      serves health, status and ungated routes.
    - **The schedule is measured from each check's start** (Q3): the next check starts
      300 s after a pass started and 30 s after any other result started, at once if the
      check took longer. Checks never overlap. Recovery needs no restart.
    - **Staleness.** A result whose check started more than 300 s plus the check's bound
      ago counts as unverified, so a stalled loop never leaves a pass in force longer.
    - **`EXPOSURE_UNVERIFIED`'s `Retry-After`** (Q8) is the whole seconds until the next
      check is due, at least 1, or the probe timeout rounded up while a check is running or
      before the first result. `OLLAMA_EXPOSED` has none.
    - **Admission stays one step.** The exposure refusal is read right before the slot is
      asked for, with no await between them, after `Content-Length`'s 413 and before
      `NODE_STARTING` and busy (REQ-19a's precedence). No slot is taken, the body is never
      read, and Ollama is not contacted.
    - **The fixture.** In test mode only, `SERIATIM_NODE_EXPOSURE_FIXTURE` replaces the
      address list and the probes with a JSON file read at each check (Q14, REQ-23). A file
      that can't be read or parsed is a failed listing.
  - **Limits of the check.** It is a detector, not the enforcement boundary. The boundary is
    the bind address and the firewall (§6.1).
    - **The window.** Between two checks, a rebind can go unnoticed for up to 5 minutes.
    - **Blind spots.** A probe from the host itself cannot see port forwarding or NAT done
      elsewhere.
    - **Deploy order.** The deploy scripts therefore stop the sidecar before they reconfigure
      Ollama, and the check runs again before admission resumes.
    - **Other blind spots** (TD-slice-4a §2.1): a bind on another port, and a host firewall
      that rejects the node's connections to its own address while it lets the LAN in.

  *Tests:* X1–X6, X8, X9; P10 and P11 (the real check in the PPE: `local_only`, then
  `exposed` while a listener holds Ollama's port on the namespace's own address).
- **REQ-19a. Admin offline/online switch (slice S4c).** The operator can take a node out of
  service on purpose, and the sidecar owns that state.
  - **Routes**, both in the `control` scope (an `admin` key has it too; #131, TD-slice-4c §2.4):
    - `POST /seriatim/admin/offline`, with an optional JSON body `{"reason": "…"}`. The
      reason is at most 200 printable characters; anything else gets 400
      `BAD_REQUEST_BODY`.
    - `POST /seriatim/admin/online`, with no body. A non-empty body gets 400
      `BAD_REQUEST_BODY`.
    - **The reason.** No body, `{}` and `{"reason": null}` all mean no reason. A reason is
      a string of 1 to 200 characters, each of which is in a Unicode general category L,
      M, N, P or S, or is the space U+0020. That rule is language-independent, and it is
      what Python's `str.isprintable()` checks. So no control or format characters, line
      breaks, or other spaces such as U+00A0. Contract cases include each of those, and
      an accepted letter, accent and symbol.
    - **The body limit.** Either route's body is capped at the smaller of 4 KiB and
      `SERIATIM_NODE_MAX_BODY_BYTES` (REQ-20). Both limits apply, so a node configured
      below 4 KiB refuses a larger switch body. Above the cap, declared or chunked, the
      route returns 413 `BODY_TOO_LARGE` and the state is unchanged.

    Both return 200 with the resulting state: `offline` as contract `AdminState`, `online`
    as contract `OnlineResult`, which adds `gpu` (below).
    - **Going offline** sets `offline: true`, the reason, `since` (now) and `changed_by`.
    - **Going online** sets `offline: false` and `reason: null`, with `since` and
      `changed_by` recording that change.
    - **`online` reports the GPU** (#134; TD-slice-4c §2.5). After the commit point, or
      once a no-op is decided, `online` reports a capacity measurement (REQ-16) that
      started after the call, never one that started before it. That may be a cached
      report, or one already running, from a measurement that started after the call
      (REQ-16's eligibility rule). Its 200 carries `gpu`: per device
      `index`, `other_used_bytes` and `total_bytes`, and the sample's `measured_at`. On
      Apple `gpu.devices` is empty (REQ-16). A probe that fails or times out, or a node
      with no capacity probe, gives `gpu: null` with `gpu_error`. The commit is not
      delayed; only the 200 waits for the probe, at most two of the probe's timeout plus
      its grace (REQ-16). For each device whose `other_used_bytes` is above
      `SERIATIM_NODE_OTHER_USE_WARN_SHARE` of its `total_bytes` (REQ-23), `online` logs a
      `WARNING` (`gpu_other_use`); a warning that can't be written doesn't cost the
      200. Health doesn't change (REQ-16's Phase 1 rule).
    - **After `init-state`** (below), every field but `offline: false`, `epoch` and
      `revision: 0` is `null`.
    - **Idempotent.** A call that would change no field is a **no-op**: nothing is
      written, `revision` doesn't change, and the 200 carries the current state. That holds
      only while the state is persisted: after a fail-closed start (below), whose state is
      in memory only, and after a write that failed after its rename (below), whose state
      may not be durable, every `offline` or `online` call writes a fresh file. So a
      repeated `online` on an online node does nothing. A repeated `offline` with a
      different reason or key replaces `reason` and `changed_by`, keeps `since`, and
      increments `revision`.
  - **While offline:**
    - **A new gated request** gets 503 `NODE_OFFLINE` (`retryable: false`,
      `replay_safe: true`). Ollama is not contacted.
    - **A request already admitted** runs to completion. Going offline never aborts work in
      progress, and its slot ends and drains as usual (REQ-10).
    - **Gated admin requests** are refused too, with the same `NODE_OFFLINE`: `POST
      /api/create` and every unknown endpoint (REQ-5), because they wait for the GPU.
    - **Ungated requests are still served,** so the operator can inspect and maintain the
      node: the `infer` ones (`/api/tags`, `/api/ps`, `/api/version`, `/api/show`,
      `/v1/models`) and the ungated `admin` ones (pull, push, copy, delete, blobs), as well
      as `/seriatim/*`.
    - **Admin pulls in particular.** An offline node, drained or not, MUST accept `POST
      /api/pull` with an `admin` key, and MUST NOT refuse it with `NODE_OFFLINE`. Updating a
      node's models while it is out of service is what the switch is for: `update-models`
      (REQ-54) and the gateway's model rollout (REQ-71) both pull into an offline node. A
      pull is ungated (REQ-5), so it takes no slot and never waits for one (a maintainer
      ruling on #93).
  - **Handing the GPU over** (#133; slice S4c-3c, TD-slice-4c §2.3). Going offline always
    unloads Ollama's models once admitted work has finished. `offline` returns at once;
    it never waits for the drain or the unload, and `online` never loads anything.
    - **The traffic light.** `AdminState` carries `light`, `light_reason` and
      `cleared_at`, derived on every read and never stored, so a restart recomputes them:
      - `green`: online;
      - `yellow`: offline, but a slot is held or draining (`jobs finishing`, the startup
        quarantine included), a slot is stuck (`slot stuck`), the models are not yet
        confirmed unloaded or the GPU's release not yet confirmed while the first
        confirmation is open (`unloading models`), or an unload or that confirmation
        failed (`unload failed: <error>`, below);
      - `red`: offline, every slot free, an `/api/ps` read made in this offline period,
        after its unloads, listed nothing, and the GPU was then confirmed free (below).
        `cleared_at` is when it turned red, and null otherwise. A red from an earlier
        offline period is never shown.
    - **A stuck slot** keeps the light yellow, though the models are still unloaded:
      closing upstream was not proven (REQ-12), so the GPU may still be in use.
    - **The unload.** Once no slot is held or draining, the sidecar reads `/api/ps`, sends
      one unload per listed model (each tried though another fails), then reads `/api/ps`
      once a second. A model still listed after 15 s, an answer after them, an unreadable
      or encoded `/api/ps` body, or any call failing is `unload failed`, never red
      (TD-slice-4c §2.3 lists the cases); it is retried after 1 s with the delay doubling up
      to the re-check interval (`SERIATIM_NODE_UNLOAD_RECHECK_S`, 30 s by default), logged at `WARNING` when the error first appears or
      changes and at `INFO` when it clears.
    - **The GPU confirmed free** (#306 F13; ruling A on #133). An empty `/api/ps` is not
      enough on a discrete GPU: the driver may not yet have the memory back. Red needs a
      capacity measurement (REQ-16) started after the empty read that proves the release
      (TD-slice-4c §2.3). Apple's unified memory, and a node whose operator set
      `SERIATIM_NODE_CAPACITY_PROBE=cpu-only` (their word that it has no GPU), need only
      the empty list. `auto` finding no probe is no such word: a discrete GPU whose tool is
      missing reads the same, so off macOS that node stays yellow, with `cpu-only` named
      in the reason (#313); on macOS, an Intel Mac's `auto` included, the sidecar takes no
      reading and the empty list suffices (#319). Nor is a pinned `none`, which only turns the probe off on a node that
      may still have a GPU: off macOS it stays yellow with the same reason (#317), while
      on macOS, where the sidecar takes no reading, the empty list suffices whatever the
      setting (#319). Nor is
      NVIDIA's `none` when `CUDA_VISIBLE_DEVICES` hides every GPU: it stays yellow, and
      the reason gives the probe's warning, not a missing probe (#317). Unified memory means Apple Silicon (§7.4); an Intel Mac is outside the
      supported hand-off. On an NVIDIA node the proof is Seriatim's own recovery rule
      (#310), stricter than the pinned scheduler's (growth over 75%, then it loads anyway
      after 5 s). While the models are listed, before their unloads, the sidecar measures
      each device's free memory and Ollama's share and reads the models' `size_vram`. Red
      needs a reading after the empty list with Ollama's measured share at 0 on every
      device (any share is a new allocation, whose release then joins the pending one; an
      estimate from `/api/ps` proves nothing), and free memory back by at least 80% of what
      Ollama held on each device, `size_vram` no process held included (a reading can't
      tell whose memory came back, so another program's coincident release can give an
      early red: #342 F18, pending the maintainer on #310). Such memory that
      can't be placed on one device fails the measurement, as does a
      device that keeps reading more than its total (#342 F26, #364: on one device too). A reading after the empty list that shows one device over its total sets no target there (#344). A pending release is kept across
      passes and offline periods until free memory alone proves it, and a later release
      on a device where free memory alone doesn't show it adds to its target once: a share
      read again from the previous listing, with the same names and sizes in the same offline
      period, adds nothing; a runner not in the previous listing (new, or gone and back), or listed there but never measured, or followed by a listing giving it no size, adds the reading's whole rise, though
      another's has the same size; a reading after the empty list with no share on a device ends that
      device's deduplication (a device the reading omits keeps its own, and one that still
      shows a share keeps its own), so a later allocation there adds its own rise whatever
      its name and size; a share read with no listing, after a listed runner, is told apart
      only by its rise from an earlier such share on the same device since that listing: the
      first adds its whole rise though a listed runner's was the same size, the same share
      read again adds nothing, a larger one adds its rise less the total already added to the
      target during the run since that listing (cumulative, not just the preceding sample's addition: rises of 240,
      400 and 480 MiB add 240, 160 and 80), and a listing ends the run (#375, #379); and
      a stacked target never falls below the new reading's own (#342 F22, #346, #373); a model listed
      later (during the confirmation window, by the red re-check, or reloaded) is measured
      too. Red also needs a release measured in the current offline period since the GPU
      was last shown free: with none (an empty first list, a restart while offline, only
      CPU-only models) the light stays yellow, `GPU memory not confirmed free: no release
      measured: …`, since flat readings can't tell an idle GPU from a driver still holding
      an exited runner's memory. A failed measurement proves nothing once an unload that
      may have started went out (one Ollama refused with a 4xx started nothing), at once if
      taken in the window or by the re-check, whose model isn't unloaded there, or if
      `online` cut it off: the light stays yellow (`GPU memory not confirmed free: no
      reading before the unload: <why>`, `… a listed model's release was not measured`, or
      the unplaced memory's reason) until the sidecar restarts. TD-slice-4c §2.3 has the rule.
      Until proved the light stays yellow, `unload failed: GPU memory not confirmed free:
      <why>`, retried as above (TD-slice-4c §2.3). While the first confirmation is
      still open the reason is `unloading models`, or `slot stuck` while a slot is stuck,
      or an earlier pass's failure if this offline period already had one (a 404 below,
      say), which shows ahead of `slot stuck`, until this pass's own result replaces it. Once this pass's 15 s window closes while the pass is still in it (a read
      still out, or the pass waiting between reads), the light reads `unload failed: not
      confirmed within 15 s` at once, in place of any of these, until the pass leaves the
      window and records its own result, which then shows (#318). The pass records `GPU
      memory not confirmed free` at once for a reading that can't prove a release (`none`,
      an NVIDIA device whose Ollama share is unknown, a failed baseline, no release
      measured in this period) if it returns
      before the deadline; one returned at or after it is
      discarded, whatever its source. Otherwise the close decides, by whether it cut the
      pass off. Cut off,
      the pass records the reason of a reading taken again each second (`unavailable`, a
      transition, an estimated share, Ollama holding memory, memory not yet back or not
      shown back) only if the cut came in the wait just after that reading, and `not confirmed within 15 s`
      for any other cut: during a read, or in the wait after a list that named a model.
      Not cut off (a read whose answer came at or after the close, before the cut took
      effect, or a wait that ended at it), it records `still loaded after 15 s: <models>` if the last
      list named a model, such a reading's reason if it ended in the wait after one, and `not confirmed within 15 s` otherwise, a GPU reading returned at or after
      the close (discarded, whatever its source) and a window that closed before its
      first read included. The one exception: a list read that fails without being cut
      off, before the close, at it, or after it before the cut took effect, ends the pass
      at once with its own failure (`GET /api/ps: HTTP 500`, say), as a failure in the
      first list does before the window opens (#331). A failed unload doesn't end the
      pass at once: every listed model is still tried, and the first failure is recorded
      after the last model's unload.
    - **A model deleted while loaded** can't be unloaded (its unload answers 404 while
      `/api/ps` still lists it): the light stays yellow with the 404 until its keep-alive
      ends or Ollama is restarted. That ends the 404, not the yellow: red then
      still needs the GPU confirmed free as above, so where no reading can prove the
      release the light stays yellow, `GPU memory not confirmed free`. The 404 shows until
      that pass's own result replaces it, at the timing above, except once that pass's
      15 s window has closed while the pass is still in it: from then the light reads
      `unload failed: not confirmed within 15 s` in its place, until that pass leaves the
      window and its recorded result, chosen as above for a cut or an uncut close, shows
      (#318).
    - **While red,** `/api/ps` is read every 30 s by default (the re-check interval,
      `SERIATIM_NODE_UNLOAD_RECHECK_S`, REQ-23); a model
      loaded since (a local client on Ollama's own port) turns the light yellow and is
      unloaded again. Status reads `/api/ps` itself, and red never stands beside a
      nonempty `loaded_models` in its answer (#314). If its `/api/ps` read began under
      red and lists a model, the light turns yellow `unloading models` and stays so,
      though the model goes, until the re-check has unloaded whatever it still lists and
      confirmed the GPU free again, with a new `cleared_at`. If red came while that read
      was out, only that answer is yellow: the list may predate the red, so the red
      stands and the next read listing nothing shows it with its original `cleared_at`.
      Status sends no unload itself.
    - **`online` cancels** an unload in progress. An unload already sent may still
      complete, and may evict a model that a request admitted just after `online` loaded;
      that request waits for a reload, and its answer is unchanged.
    - **Health** does not change with the light: `offline` is its one reason (REQ-18).
  - **One commit point.** Changes are serialised by an admin lock of their own, never by
    the gate's lock:
    - **Persist first.** The new state is written and made durable (below) in a worker
      thread (`anyio.to_thread`), holding only the admin lock. Neither the event loop nor
      the gate's lock is held during that I/O, so admission never waits for a disk. Two
      changes are published without being confirmed durable, and both answer 500 with
      `persisted` false (below). A write that **failed after its rename** (the directory
      fsync) is published at its new revision, in the same epoch: the file may already hold it, but its
      durability is uncertain. An `offline` the ownership check **refuses** is held in
      memory only, in a new epoch, until the directory is put right and the call re-sent.
    - **Then publish.** The new state replaces the in-memory one in one synchronous step on
      the event loop. Admission is itself a synchronous check on the event loop (TD-slice-1
      §3.2), so the two never interleave. That step is the **commit point**, and the 200 is
      sent after it.
    - **Not cancellable.** From the start of persistence to publication, the work is
      shielded from the request's cancellation and keeps the admin lock. A client that
      disconnects doesn't leave the file and memory apart.
    - **A crash between persisting and publishing** leaves the new state on disk, so the
      next process starts with it. The call's outcome is then unknown to its caller, and
      re-sending it is safe.
    - **What it guarantees.** After the commit point, there are **no new admissions**: a
      gated request that asks for a slot gets `NODE_OFFLINE`. A request admitted before it
      keeps running, and may still reach Ollama afterwards, because a body is buffered after
      admission (REQ-20). The switch never claims otherwise.
    - **Concurrent calls** are serialised by the admin lock. Once each call has finished,
      memory and disk hold the state of the last call, if it succeeded. If the last call
      answered 500, memory holds what its error says and the file may not match it: an
      `offline` refused by the ownership check is in memory only, and an `online` refused
      after the rename leaves memory as the previous call left it (offline, for instance)
      while the file may say online. In those two cases `persisted` is false, so the next
      call writes again; after any other failure before the rename, memory and the file are
      as the previous call left them.
  - **Epoch and revision.** The state carries two values, persisted with it, so an
    observer can always order what it sees. There are two exceptions, and in each the new
    epoch, at `revision: 0`, is held in memory only until a later call writes it, so status
    can show an epoch the file does not hold: a fail-closed start from a lost or unreadable
    state (below), and an `offline` the ownership check refused (below):
    - **`epoch`:** 32 random hex characters. A new epoch is started by `init-state`, and by
      every recovery from a lost or unreadable state (below), and by every `offline` held
      in memory only because the ownership check refused its directory (below), each such
      call another. A new epoch is never one used before, though a restart after such an
      `offline` may return to the epoch its file holds; a
      random epoch is never the zero epoch (32 zeros), which only S4a's staged state used.
    - **`revision`:** an integer that starts at 0 in each epoch and increments on every
      committed change within it.

    A recovered node therefore never depends on an old revision number that it can no
    longer read. REQ-42a defines how the gateway orders observations.
  - **Precedence of refusals** for a new gated request: `NODE_OFFLINE`, then the exposure
    codes (`OLLAMA_EXPOSED`, `EXPOSURE_UNVERIFIED`), then `NODE_STARTING`, then busy (a
    maintainer decision).
    - **Before the body.** All of them are answered before the request body is read, as
      busy is, so a refused request costs no upload.
    - **Marked.** Each carries `X-Seriatim-Gate: refused` (busy keeps `busy`), so the
      gateway knows that Seriatim refused it and Ollama was not contacted (REQ-37). So an
    offline node that restarts says it is offline, which is not retryable, rather than
    starting, which is.
    - **Independent of slots.** The admin state is separate from slot state. `online` never
      shortens the startup quarantine, a drain or a held slot. `offline` never frees or
      aborts one.
  - **Visible.** `/seriatim/status` reports `admin_state` (contract `AdminState`:
    `offline`, `reason`, `since`, `changed_by`, the key id that changed it, `epoch`,
    `revision`, and the traffic light's `light`, `light_reason` and `cleared_at`, above),
    and health reports `offline` (REQ-18).
    - **Before S4c-2c** (slices S4a to S4c-2b), status reported a staged state: online, the
      zero epoch, revision 0, every other field null (TD-slice-4a §2.2). From S4c-2c it
      reports the switch's published state.
    Health carries no reason text: it is unauthenticated, and the reason is operator
    text (T12). Every change is logged
    at `WARNING`, with the key id, the reason and the previous state.
  - **Gateway or not.** The switch also applies to clients that call the sidecar directly,
    because the sidecar holds the lock.
  - **It survives a restart.** The state is kept in `node-state.json` in a **persistent
    state directory**, separate from the runtime lock directory (REQ-12b), which may be a
    tmpfs:
    - `%ProgramData%\seriatim\state` on Windows, `/Library/Application Support/seriatim/state`
      on macOS, and `/var/lib/seriatim` on Linux;
    - **owned by the sidecar's service account,** with every parent directory owned by an
      administrator (`root:wheel` on macOS, `root` on Linux), so no other account can
      rename or replace it;
    - **checked at startup on POSIX, not set** (TD-slice-4c §2.1): the directory is owned by
      the process's effective uid and has no group or other permission bit, and every parent
      up to `/` is owned by uid 0 with no group or other write bit unless it has the sticky
      bit. The group is not checked. A failed check is logged at `ERROR` naming the path and
      the bit, and the state is treated as unreadable (below). A directory that can't be
      looked up (a parent denying access) fails the check too; it is not taken for a
      missing one. The switch runs the same check before every write, and again once the
      file is in place, so a change made while it writes is caught: it never writes to a
      directory it refuses before the write, and never reports a write that a refused
      directory holds. On POSIX the second check judges, through one handle on the
      directory, both the directory and the file in it, which must hold exactly what was
      written, so a directory replaced during the write is refused as well. `online` fails
      (500 `INTERNAL`) with memory unchanged (refused after the rename, the file may now
      say online: see the failures below), and `offline` takes effect in memory only, not persisted, and also answers 500, its
      error saying to put the directory right and re-send `offline` before any restart (a
      start while the directory stays refused is offline anyway, but one after it is put
      right reads whatever file is there, which may be the old one). In test mode only the
      directory itself is checked. On Windows the installer's ACL (REQ-57) is not checked
      by the sidecar;
    - **fixed in production,** like the lock directory. `SERIATIM_NODE_STATE_DIR` can
      change it only in test mode (`ALLOW_UNAUTHENTICATED=true`), which the PPE no longer
      runs in from S4a-5;
    - on POSIX, mode 0700 for the directory and 0600 for the file. On Windows the
      directory's ACL (REQ-57) protects it, because a file mode means nothing there.
    - **`seriatim-node init-state`** is a first-install step. It creates the directory and an
      online state with a new epoch. It runs as the service account, except on Windows: there
      the elevated installer runs it with the service's config, because no session can enter a
      virtual account, and the file inherits the directory's ACL (TD-slice-5 §4).
      - **Already initialised:** a valid file is left unchanged, and it exits 0 saying so.
      - **Unreadable file:** it is never overwritten; `init-state` exits non-zero.
      - **Refused installation:** on POSIX it checks what it cannot repair itself before it
        creates anything: an existing directory owned by another account, and in production
        mode the directory's parents (the same rule as the startup check: root-owned, not group or
        other writable unless sticky). A refusal by these checks, which run before the write,
        creates no new state file for a rerun to inherit (#260); a file already present is left
        as it was. A refusal by the checks that run after the write (the directory's own mode)
        can leave the new file in place.
      - **Who runs it:** the install scripts (REQ-57, REQ-58), and `ppe/ppe up` on a state
        volume with no record of a finished first initialisation that still has its pending
        mark or its state file, which `init-state` only rechecks (§8.3). An ordinary service
        start, and an `up` that finds the record, never run it; an `up` that finds neither the
        mark nor a state file stops, and the node stays offline until a `purge`. So lost state is
        never re-initialised automatically, but for one PPE exception (§8.3): an `up` killed
        after writing the record and before removing the mark, whose volume then loses every
        file before the next `up`.
    - **Writes are atomic and durable.** A temporary file with a unique name
      (`node-state.json.<pid>.<random>.tmp`) in the same directory is written and fsynced, then renamed over the old one, then made durable:
      - **POSIX:** `os.replace`, then an fsync of the directory. On macOS each fsync is
        `fcntl(F_FULLFSYNC)`, because a plain `fsync` there does not flush the drive's
        cache. A file system that refuses it (`ENOTSUP` or `EINVAL`) gets a plain `fsync`
        instead: the write then survives a crash of the OS, but **may not survive a power
        loss** (TD-slice-4c §2.1). The default state directory is on the boot volume,
        which supports it.
      - **Windows:** the temporary file is closed after its fsync, then moved with
        `MoveFileExW` and `MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH`, which returns
        only when the move is on disk. A sharing or access-denied error (a scanner holding
        the file) is retried up to 5 times, 100 ms apart. If it still fails, the rename and
        the flush were one call, so the sidecar decides which side of the rename it is on by
        checking whether the temporary file still exists.
    - **A failure before the rename** gets 500 `INTERNAL`. Neither the file nor memory
      changes, and the temporary file is removed, except for an `offline` whose directory
      the ownership check now refuses: that `offline` takes effect in memory only (below).
    - **A failure after the rename** (the directory fsync) gets 500 `INTERNAL` too. The
      file may already hold the new state, so memory takes the new state as well, and an
      `ERROR` says the change may not survive a power loss. Re-sending the same call is
      safe, because it is idempotent. An `offline` the ownership check refuses (above) is
      answered the same way, and its `ERROR` says the change is in memory only: refused
      before the write, or after a write that failed before the rename, nothing was
      written; refused by the check after the rename, the
      file may hold the offline, but a refused directory is no record to rely on, so it
      counts as not persisted and the next call writes again. Held in memory only, that
      `offline` begins a **new epoch** with `revision: 0`, as a fail-closed start does, so
      the file an ordinary restart reads once the directory is put right is a different
      epoch, which the gateway reconciles (REQ-42a), never a lower revision it would
      ignore. An `online` refused after the rename leaves memory as it was, though the
      file may now say online. After the write, the check also confirms that the state
      file's name still holds the file it read back (the same inode, size and timestamps),
      so a file restored, removed, or rewritten in a way that changes its size or
      timestamps meanwhile refuses the call too. A same-size rewrite within one timestamp
      tick is not seen: that residual window is accepted, as for any change after the check.
    - **At startup** the sidecar reads the file before it admits anything.
    - **Lost or unreadable state fails closed.** A missing directory, a missing file, or a
      file that cannot be read or parsed means **offline**:
      - the reason is `state file missing` or `state file unreadable`;
      - a **new epoch** begins, with `revision: 0`, held in memory, with `since` the
        startup time and `changed_by: null`;
      - an `ERROR` is logged.

      A missing file is never taken as a first start: only `init-state` makes one.
    - **Recovery.** An explicit `online` call writes a fresh file in the new epoch
      (`revision: 1`), and the node returns to service. The gateway accepts it, because the
      epoch is new (REQ-42a), whatever revision it held before. An explicit `offline` call
      also writes a fresh file (`revision: 1`), keeping the node offline with the
      operator's reason. Either needs a directory the ownership check accepts: into one it
      refuses, `online` answers 500 and the node stays offline (above).
    - **A missing state directory is the install step's to recreate** (TD-slice-4c §2.1).
      Its parent is an administrator's, so the service account cannot create it there. In
      production a write to a missing directory fails before the rename (500 `INTERNAL`,
      "state directory missing: re-run the install step") and changes nothing: the node
      keeps the state it had, so one that started offline stays offline, while an online
      node whose directory was removed stays online after an `offline` that fails with
      that error, whichever
      lookup before the rename finds it gone. A start
      with the directory still missing fails closed (above). The
      recovery is the install scripts' step: create the directory as an administrator, then
      `init-state` (REQ-57, REQ-58; who runs it is above). In test mode
      (`SERIATIM_NODE_STATE_DIR`) a write recreates it with mode 0700. `init-state` creates
      a missing directory with mode 0700, and sets an existing one it owns to 0700, since an
      install step or a container volume makes it with the default umask. On POSIX, a path
      that is a symlink or not a directory is refused, and left untouched. Windows does not
      check this: there the install step creates the directory and its ACL (REQ-57), and
      preventing a junction is its job.
    - **Stale temporary files** (`node-state.json.*.tmp`, left by a kill mid-write) are
      removed at startup, after the file is read.
    - **In the PPE** (§8.3), node-a's state directory is a named Docker volume at Linux's
      default. `ppe/ppe up` runs `init-state` when it creates the volume, or finishes one an
      interrupted or failed `up` left (on the conditions above and in §8.3), before it starts
      node-a, so the sidecar is stopped while `init-state` runs, as an install step requires;
      an existing volume is otherwise left as it is, and `ppe/ppe purge` deletes it.
    - **A reboot during maintenance** therefore never brings a GPU back into service, even
      where the lock directory is on a tmpfs, provided the last call succeeded. There are
      three exceptions. Two are on a power loss: after a write that failed after the rename
      (above: the call got 500 and an `ERROR` was logged), and on a macOS file system that
      refuses `F_FULLFSYNC` (above). In both the last change may be lost, so the node may
      come back in the state before it (online, if that was it). The third is a call
      refused by the ownership check (above, 500): if the directory is put right and the
      node restarts before the call is re-sent, it reads the file that is there, which may
      be online. Re-send `offline` before any restart.

  *Tests:* AS1–AS20:
  - offline refuses new gated work with `NODE_OFFLINE`, while a request already admitted
    finishes;
  - **barrier tests:** an `offline` that commits while a request is between "read state"
    and "take slot" (that request gets `NODE_OFFLINE`, or was admitted before the commit
    and finishes); concurrent `offline` and `online` end with memory, file and `revision`
    agreeing;
  - **precedence:** an offline node gets `NODE_OFFLINE`, never `GPU_BUSY` or
    `NODE_STARTING`, including during the startup quarantine; `online` during the
    quarantine or a drain does not shorten either;
  - ungated and admin requests still work;
  - the state persists across a restart, and across a kill during the write; a first
    write and a replacement are tested separately, with failures injected before and after
    the rename;
  - an unreadable file, a missing file and a missing state directory each start the node
    offline, in a new epoch; on Linux, the state survives with the lock directory on a
    tmpfs that is emptied between runs;
  - `init-state` leaves a valid file unchanged (exit 0) and never overwrites an unreadable
    one (non-zero);
  - **cancellation and crashes:** a client disconnect during an `offline` call, and a
    process kill between persisting and publishing, each leave memory and disk agreeing
    after restart;
  - **sidecar-side recovery:** after corruption, `online` reports `revision: 1` in a new
    epoch, and so does `offline`, staying offline (the gateway side is GA, in S8); in test
    mode `online` also recreates a missing directory, while in production a write to a
    missing directory fails (500 `INTERNAL`, the node keeps the state it had) until the
    install step and `init-state` recreate it;
  - a repeated `online` on an online node writes nothing and keeps `revision`;
  - gated admin requests (`/api/create`, an unknown endpoint) get `NODE_OFFLINE`, while
    ungated admin requests are served;
  - state I/O never runs under the gate's lock: with an injected slow fsync during an
    `offline` call, ungated requests and the admission check keep answering;
  - an `infer` key gets 403; a reason that is too long, empty or has a control character
    gets 400;
  - **AS29** (#134): `online`'s `gpu` comes from a probe started after the commit, though
    status has just cached a sample, and a no-op `online` measures too; the state is
    committed while the probe runs; Apple gives empty `devices`, and a failed, timed-out
    or absent probe `gpu: null` with `gpu_error`; a device above the share is warned of,
    and a warning that can't be written still leaves the 200.
  - **AS23–AS28** (#133): the light goes green, yellow (`jobs finishing`, then `unloading
    models`) and red, and a new offline period starts yellow; one `keep_alive: 0` per
    model on `/api/generate`, an embedding model too, never through the gate; a failure
    is yellow with its reason, warned of when it first appears or changes (a repeat of
    the same error is not warned of again), retried with a doubling delay and never
    crashes the worker; a model loaded while red is unloaded at the re-check; status never
    shows red beside a model it lists, and a listing from a read begun under red turns the
    light yellow until the re-check confirms, while a red reached during the read stands
    (#314);
    `online` cancels the unload; a stuck slot stays yellow; a restart while offline is
    yellow through the quarantine;
  - **P13** (#351): the PPE through the sidecar, with the real `auto`: a chat is refused
    with `NODE_OFFLINE`, a pull is served, `/api/ps` empties, the light is yellow with its
    no-probe reason, a restart stays offline in the same epoch, and `online` is green.

### 4.4 Sidecar: limits, process, errors and logging

- **REQ-20. Request limits.**
  - **Buffered bodies.** Every request body is read completely before anything is forwarded,
    with one exception (below).
    - A body larger than `SERIATIM_NODE_MAX_BODY_BYTES` (default 64 MiB) gets 413
      `BODY_TOO_LARGE`.
    - A body that has not fully arrived within `SERIATIM_NODE_BODY_TIMEOUT_S` (default 30)
      gets 408 `REQUEST_BODY_TIMEOUT`.
    - In both cases nothing is forwarded, so the error is replay-safe, and the slot is freed
      at once.
  - **Blob uploads are streamed.** `POST /api/blobs/sha256:<hex>` (admin, ungated) can carry
    gigabytes, so it is streamed with no size limit. `BODY_TIMEOUT_S` then applies between
    chunks.
    - A stall or a disconnect before the first byte is forwarded gets 408
      `REQUEST_BODY_TIMEOUT`.
    - After the first byte, it gets 408 `UPLOAD_INTERRUPTED`, which is **not** replay-safe.

  *Tests:* E3, E4, E6–E13, B7, H10, H26, H27.
- **REQ-20a. Path safety.** Before classifying, the sidecar MUST reject with 400 `BAD_PATH`
  any raw path that contains any of the following. The check is case-insensitive and runs
  before any decoding or normalisation:
  - a path that does not start with `/`;
  - a `.` or `..` segment, `%2e` (`.`), `%2f` (`/`), `%5c` (`\`), `%00`, or a literal `\`;
  - an empty segment (`//`);
  - a NUL byte or a control character (below `0x20`, or `0x7f`).

  *Tests:* K2, K4.
- **REQ-21. Single process, HTTP/1.1.** The lock is in-process state, so the sidecar runs as one
  process with one event loop. There is no setting for more workers. It serves HTTP/1.1 only
  (h11), and talks HTTP/1.1 only to Ollama. Any other HTTP version gets 505
  `HTTP_VERSION_UNSUPPORTED`. This covers HTTP/1.0 in particular, because an HTTP/1.0
  response ends when the connection closes, so an abort would look like a complete
  response.

  *Tests:* C8, H28.
- **REQ-22. Logs.**
  - One JSON line per request, with the fields given in TD-slice-1 Appendix A. Health
    requests (`/seriatim/health`) are logged at `DEBUG`, so at the default `INFO` level a
    load balancer's polling adds no lines (TD-slice-1 HL9).
  - **The `model` field** (slice S3). Every line that has `client` has `model` after it: the
    request body's `model` string as sent, not normalised (REQ-8), or `null` when the body
    was never read (a refusal at admission or by auth, health, an ungated route such as
    `/api/show`, `/api/create`, an unknown gated route, a `/seriatim/*` 404 or 405),
    can't be parsed, or holds no one non-empty `model` string. Lines the sidecar writes before
    it classifies a request (a 505, a framing 400, a missing raw path's 500, `BAD_PATH`) have
    neither field.
    - The value is cut to its first 256 characters, counted as characters, not bytes, with
      `…` (U+2026) added when it is longer, so a large body can't make a large line. A lone
      surrogate escape in it (`"\ud800"`) is shown as U+FFFD, as Ollama reads it. The
      holder's `model` in status (REQ-17) and the model the 422's `error` names (REQ-8) are
      cut and shown the same way. The limit is matched on the whole value, and the body is forwarded
      unchanged (REQ-7).
  - Never a request or response body, beyond that `model` value, never a credential, and
    never query values: the `path` field is the path without its query string, so a key put
    in a URL is not logged (REQ-13; ruling S2-R6).
  - **The admin switch** (slice S4c; TD-slice-4c §2.6): a gated request refused because
    the node is offline has `outcome: offline`, at `INFO`. The switch's own calls are
    logged with their method: a 200 is `ok` and its 400, 408 and 413 `rejected`, at `INFO`;
    a failed state write is `internal_error` at `ERROR`; a call whose task is cancelled
    directly (a shutdown, for one) while its body arrives or its write runs is `cancelled`
    at `INFO` with `status` null, since the change may still have committed; one cancelled
    while its answer is sent keeps that answer's outcome and status and marks
    `client_write_failed` (L2), as every refusal the node sends does, the gated request's
    `offline` 503 included. A cancel scope's cancellation during the write is held until
    the write attempt finishes and whatever it publishes is published: nothing when the
    write fails and the node stays as it was, and the new state when the change took
    effect, persisted or not. That includes an `offline` the ownership check refuses,
    which takes effect in memory only even when its write failed before the rename
    (TD-slice-4c §2.6, §4; #237 F16). If the
    cancellation then reaches the answer's send, it is logged that
    second way, with `client_write_failed`, though the client may have received nothing;
    if the answer goes out before it lands, the call is logged as usual (TD-slice-4c
    §2.6). An `online` that succeeds awaits its capacity probe (REQ-19a) before it sends:
    a cancellation, direct or a cancel scope's still pending, that lands while it awaits a
    measurement is logged `cancelled` at `INFO` with `status` null, nothing is sent, and
    the change stays committed (the cancellation doesn't undo it). When the probe returns at once (a thread still held, a
    measurement past its give-up instant, or a thread that can't start), the send rules
    above apply. A line that can't be written while a cancellation propagates (the
    `cancelled` line, or an answer's with `client_write_failed`) is dropped, and the task
    still ends cancelled (TD-slice-4c §2.6, AS33; #302). The change itself is not a request
    line: it is the `WARNING` of REQ-19a, written by the switch as a plain log record (as
    the startup's configuration errors are), and it is the one place the operator's reason
    appears in the log, since that is the record REQ-19a asks for. The key id appears both
    there and, for an authenticated switch call, in that call's request line as its
    `client` (TD-slice-2 §2.5), on its 200 and on its refusals alike.
  - **Exposure** (slice S4a; TD-slice-4a §2.1, §2.4):
    - both exposure refusals have `outcome: exposure`, at `INFO` (Q9);
    - status requests, like health's, are logged at `DEBUG`, or `ERROR` for an internal
      error, so the gateway's polling adds no lines at `INFO` (Q12); a status line has the
      `any` scope (any configured key; `infer` before S4c-2a, TD-slice-4c §2.4) and the
      key's `client`;
    - each check's result is an `event: exposure` line with its state, reason, port, the
      number of addresses probed, the addresses that accepted and those that timed out or
      failed: `INFO` for a pass when it is the first result or a change, `ERROR` for an
      exposed result or a failed check, `WARNING` for any other unverified one. Addresses
      appear in this local log only, never in health, status, an error body or a metric
      (Q10; threat T12).
  - **Capacity** (slice S4b; TD-slice-4b §2.8, Q17, Q20):
    - an `event: capacity` line when a measurement's `source`, `basis`, `error`,
      `transition` or set of warnings differs from the previous one's, and for the first:
      `WARNING` for `unavailable` or a transition, `INFO` otherwise, with `source`, `basis`,
      `error`, `warnings` and `usable_bytes`. A probe that raised is an `ERROR` line on
      every such measurement, with the exception's type only, in `exception`;
    - an `event: capacity_tree_name` line at `INFO`, once per PID, for a process row in
      Ollama's tree whose executable is not one of Ollama's, with that basename only;
    - the probe's commands, their `stderr`, the `/api/ps` body, device names, UUIDs, PIDs
      and paths are never logged.

  *Tests:* L1–L3, H18, HL9; TD-slice-2 §8: A11; TD-slice-3 §8: N8, N9; TD-slice-4a §8: X1,
  X5, X6, ST5; TD-slice-4b §8: M14.
- **REQ-23. Configuration.**
  - The sidecar reads only `SERIATIM_NODE_*` environment variables, plus an optional TOML file
    named by `SERIATIM_NODE_CONFIG`; environment variables take precedence. The gateway reads
    only `SERIATIM_GW_*`. Other `SERIATIM_*` variables are ignored, so developer tooling
    variables cannot collide.
  - **Keys are configured in the file only.** The sidecar's keys (REQ-13) are `[[keys]]`
    tables in the `SERIATIM_NODE_CONFIG` file. They have no environment form:
    `SERIATIM_NODE_KEYS` in the environment MUST stop startup with exit code 2 (ruling S2-R4).
  - **So are the `num_ctx` limits** (REQ-8): `[[num_ctx_limits]]` tables in the same file,
    with no environment form. `SERIATIM_NODE_NUM_CTX_LIMITS` in the environment MUST stop
    startup with exit code 2 (TD-slice-3 Q10).
  - An unknown key under the process's own prefix, a value out of range, or a missing config
    file MUST stop startup with exit code 2 and a message that names the key.
  - **The exposure check's settings** (slice S4a; TD-slice-4a §2.6):
    `SERIATIM_NODE_EXPOSURE_PROBE_TIMEOUT_S`, a float, `0 < t ≤ 30`, default 5 (Q4); and
    `SERIATIM_NODE_EXPOSURE_FIXTURE`, a path, accepted only with
    `ALLOW_UNAUTHENTICATED=true`, like REQ-16's probe fixture; otherwise exit code 2 naming
    it (Q14). The check's intervals (300 s and 30 s) are not settings.
  - **The capacity settings** (slice S4b-4; TD-slice-4b §2.6, §6), each read from S4b-4:
    - `SERIATIM_NODE_CAPACITY_PROBE`: `auto` (the default), `nvidia-smi`, `apple-metal`,
      `none` or `cpu-only` (Q2); `cpu-only` reports as `none` and also declares the node
      has no GPU, so the admin light turns red on the empty list; a pinned `none` does not,
      except on macOS, where the light takes no GPU reading: Apple Silicon's unified memory
      needs no reading, and an Intel Mac, outside the supported hand-off, turns red with no
      proof of a discrete GPU's release (REQ-19a, #313, #317, #319);
    - `SERIATIM_NODE_CAPACITY_PROBE_TIMEOUT_S`: a float, `0 < t ≤ 30`, default 10 (Q3);
    - `SERIATIM_NODE_OLLAMA_SERVICE`: the Ollama service's name, not beginning with `-`,
      default `seriatim-ollama` on Windows, `ollama.service` on Linux and
      `org.seriatim.ollama` on macOS (Q8);
    - `SERIATIM_NODE_CUDA_VISIBLE_DEVICES`: unset, empty, `-1`, full `GPU-` UUIDs and `MIG-`
      entries, or decimal indices without sign or leading zero, comma-separated, never mixed
      or repeated (Q10);
    - `SERIATIM_NODE_CUDA_DEVICE_ORDER` (new in S4b): unset, `PCI_BUS_ID` or
      `FASTEST_FIRST`, the sidecar's copy of the service's `CUDA_DEVICE_ORDER`; indices in
      `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` need `PCI_BUS_ID` (Q11);
    - `SERIATIM_NODE_OLLAMA_CONTEXT_LENGTH` (an integer, 1 or more),
      `SERIATIM_NODE_OLLAMA_KV_CACHE_TYPE` (1 to 32 of `[a-z0-9_]`) and
      `SERIATIM_NODE_OLLAMA_FLASH_ATTENTION` (a boolean), each unset by default;
    - `SERIATIM_NODE_PROBE_FIXTURE`: a path, accepted only with
      `ALLOW_UNAUTHENTICATED=true` (REQ-16).

    Anything else is exit code 2 naming the variable. The cache's 5 s, the 3 retries, each
    command's 2 s and the 1 % tolerance are not settings (REQ-16).
  - **The admin state's directory** (slice S4c-1; TD-slice-4c §6):
    `SERIATIM_NODE_STATE_DIR`, a path, default the OS's persistent state directory
    (REQ-19a). It is accepted only with `ALLOW_UNAUTHENTICATED=true`; set outside test mode
    it stops startup with exit code 2 naming it.
  - **The other-use warning's share** (slice S4c-3b; TD-slice-4c §2.5, §6):
    `SERIATIM_NODE_OTHER_USE_WARN_SHARE`, a float from 0 to 1, default 0.10. `online` warns
    of a device whose other programs use above this share of its memory (REQ-19a).
    Anything else is exit code 2 naming it.
  - **The unload's re-check interval** (slice S4c-3d; TD-slice-4c §2.3, §6):
    `SERIATIM_NODE_UNLOAD_RECHECK_S`, a float from 5 to 3600 seconds, default 30. While
    the light is red, `/api/ps` is read again this often, and a failed unload's retry delay
    doubles up to it (REQ-19a). Anything else is exit code 2 naming it.
  - **The metrics directory** (slice S4d): `SERIATIM_NODE_METRICS_TEXTFILE_DIR`, an absolute
    path, unset by default: no metrics file is written (REQ-67). A relative path exits 2.
  - **The source check's list** (slice S6-8; TD-slice-6 §4.3): `SERIATIM_NODE_ALLOWED_PEERS`
    (`allowed_peers` in the file), a comma-separated list of IP addresses without a zone,
    unset by default: every peer is served (REQ-15a). An empty list, an entry that isn't a
    single such address, or an IPv6 link-local one exits 2.
  - Only `.env.example`, with placeholder values, is committed.

  *Tests:* C1–C7, C9, C10; TD-slice-2 §8: A3; TD-slice-3 §8: N5; TD-slice-4a §8: X9;
  TD-slice-4b §8: CP1; TD-slice-4c §8: AS34; TD-slice-4d §6: MN1; TD-slice-6 §9: NP1.
- **REQ-24. Errors after the response headers.** If Ollama fails, or the hold limit passes,
  after the headers were sent:
  - **Error record.** The sidecar MAY send one final error record, but only when it can be
    framed safely. That means the response is chunked (no `Content-Length`), its
    `Content-Encoding` is identity (the sidecar strips `Accept-Encoding` upstream, so Ollama
    does not compress), its content type is NDJSON or SSE, and the bytes sent so far end at a
    record boundary (`\n` for NDJSON, `\n\n` for SSE). The record is one NDJSON line, or one
    SSE `data:` event. A partial line or event is never completed, because the client would
    parse a truncated record.
  - **Abort.** It then MUST abort the connection without the terminating chunk. When a record
    cannot be framed safely, it only aborts.

  Either way, the client cannot mistake the response for a complete one.

  *Tests:* S6, S7, S10, S17–S20.
- **REQ-25. The error envelope.** Every error Seriatim produces uses the envelope in ADR-001
  §5.4:
  - `error` (a string, so Ollama clients still work), `error_code`, `retryable`,
    `replay_safe` and `source`, plus `retry_after` where it applies;
  - `replay_safe` is true only when Ollama provably never received the request;
  - `retryable` and `replay_safe` come from one table, never from the call site.

  Errors from Ollama itself are passed through unchanged, as described in the contract's
  `UpstreamError`.

  *Tests:* K-OAS2, K-OAS3, H19, H25.
- **REQ-26. Upstream failures.**
  - Connection refused or a connect timeout: 502 `UPSTREAM_UNAVAILABLE`, with
    `replay_safe: true`.
  - A protocol error or reset before the response headers: 502 `UPSTREAM_PROTOCOL_ERROR`,
    with `replay_safe: false`.
  - An unexpected internal error: 500 `INTERNAL`, with `replay_safe: false`.
  - The slot follows REQ-10 in every case.

  *Tests:* E1, E5, E15, F1–F3, H23, H26.
- **REQ-27. TLS (ruling Q6: optional in v1; slice S11).** Both the sidecar and the gateway
  accept a certificate and key file, and then serve HTTPS. The default is plain HTTP.

### 4.5 Gateway (slices S7 to S10)

- **REQ-30. One address.** The gateway serves:
  - the native Ollama API and the `/v1` routes;
  - `/models/select`;
  - `GET /seriatim/health`, `GET /seriatim/nodes` and `GET /seriatim/models`;
  - `POST /seriatim/admin/nodes/{id}/offline` and `.../online` (REQ-42a);
  - once its slice is built, `POST /seriatim/admin/rollouts` and
    `GET /seriatim/admin/rollouts/{job_id}` (REQ-71, deferred and not yet scheduled);
  - `GET /` and `HEAD /`, which answer 200 `Ollama is running` when at least one node is
    healthy, and 503 `FLEET_UNAVAILABLE` otherwise (REQ-35).

  Its classification uses the same table as REQ-5.
- **REQ-31. Gateway auth.**
  - Clients are authenticated as REQ-13 to REQ-15 require.
  - The gateway authenticates to each node with that node's own keys (one `infer` key and one
    `admin` key), kept in its configuration.
  - A client's key is never forwarded.
- **REQ-32. Routing by the operator's eligibility rules.** For each request that names a
  model, the gateway decides which nodes may run it. In Phase 1 that decision comes **only
  from the operator's configuration**. Measured capacity (REQ-16) is shown next to it, but
  does not decide anything (ADR-001 D14).
  - **`POST /api/show`** names a model but runs nothing, so the rules don't apply to it.
    It goes to the highest-priority healthy node that lists the model, and otherwise gets
    the first two errors below (`DISCOVERY_INCOMPLETE`, `MODEL_NOT_FOUND`) or
    `GPU_OFFLINE`. An operator can therefore inspect a model before writing a rule for it.
    - **Named in `X-Seriatim-Node`,** it goes to that node even when the node is `offline`,
      because an offline sidecar still serves ungated requests (REQ-19a), so a model can be
      inspected during maintenance. It is not forwarded to an `unhealthy` node; that gets
      `GPU_OFFLINE`.
  - **Reading the request.** The gateway reads only `model` from the body. It gets 400
    `BAD_REQUEST_BODY` from the gateway, before any node is contacted, if the body is not
    valid JSON, its top level is not an object, the top level has duplicate keys, or
    `model` is missing, not a string or empty. (`NUM_CTX_AMBIGUOUS` stays a sidecar code.) The gateway does not read `num_ctx`; the sidecar applies REQ-8 and REQ-9.
  - **The rules** (REQ-44). For a node and a model, the first rule that applies decides:
    1. **The model's eligible-nodes list.** If the configuration has
       `[models."<name>"] eligible_nodes = [...]` for this model, the node is eligible
       exactly when it is in the list. Names match exactly, after Ollama's usual `:latest`
       default is applied.
    2. **`capacity = "unlimited"` on the node.** Eligible, with no size check. This is for
       CPU-only or unusual machines, by the operator's explicit choice.
    2a. **`capacity = "listed_only"` on the node.** Not eligible (reason `listed_only`).
       Such a node runs only the models whose eligible-nodes lists name it (rule 1), which
       is how a node is kept for a few chosen models.
    3. **`max_params_b` on the node.** Eligible when the model's parameter count is at most
       `max_params_b`.
    4. **None of these.** The node has **no size policy** for this model. It is **excluded**,
       and Seriatim never guesses.

    **Configuration errors**, rejected at startup and on reload (REQ-45):
    - setting `max_params_b` together with any `capacity` value on one node;
    - an eligible-nodes list that names an unknown node;
    - two `[models."…"]` tables whose names normalise to the same model, such as
      `[models."m"]` and `[models."m:latest"]`.
  - **Parameter counts are per node.** Each node is judged against the model as that node's
    own `/api/tags` describes it, because two nodes can hold different models under one name.
    - **The node's own `details.parameter_size` first,** parsed as
      `^([0-9]+(\.[0-9]+)?)([MB])$` (M = 10⁶, B = 10⁹).
    - **`size_overrides` only where that fails.** A table from a model to a positive,
      finite number of billions of parameters. It is consulted only for a node whose own
      `parameter_size` can't be parsed, such as `8x7B`, so an override never changes a
      node whose size is already known. Its keys are:
      - `"<name>@<digest>"`, such as `"mixtral:8x7b@sha256:…"`, for exactly that model;
      - or `"<name>"`, for any digest under that name.

      A digest key wins over a name key. Names are normalised with Ollama's `:latest`
      default.
    - **Override errors.** Two keys that normalise to the same name and digest, or a value
      that is not positive and finite, are configuration errors.
    - **Otherwise** the count is unknown, and the verdict is `size_unknown`.
  - **A node named in the request.** A request that names its node in `X-Seriatim-Node` and
    names a model is checked against **that node only**.
    - **An unknown node id** gets 404 `NOT_FOUND`.
    - **One node in scope.** The candidates and the error order below are evaluated as
      if it were the only node, so another node's eligibility never lets a request through
      that the named node refuses.
    - **Every verdict listed.** The error body still lists every configured node's
      verdict.
    - **Admin routes** (REQ-41) don't name a model in the sense of this rule, and are not
      checked.
  - **A per-node verdict for every configured node**, exactly one of:
    - `eligible`;
    - `not_eligible` (not in the model's list, `listed_only`, or `max_params_b` too small);
    - `no_size_policy` (rule 4);
    - `size_unknown` (rule 3 applies, but the parameter count is unknown);
    - `model_absent` (its last discovery answered and did not list the model);
    - `discovery_unknown` (its last discovery failed or could not be parsed, REQ-34);
    - `offline` (the node's admin switch is off, REQ-19a);
    - `unhealthy`.

    **The order of checking** (the list above is not the order):
    1. `offline`;
    2. `unhealthy`;
    3. `discovery_unknown`;
    4. `model_absent`;
    5. only then the rules, giving `eligible`, `not_eligible`, `no_size_policy` or
       `size_unknown`.

    The first that applies is the node's verdict. So a node that is both unhealthy and
    unknown is `unhealthy`, and an `unlimited` node that does not list the model is
    `model_absent`, never `eligible`.

    **Presence is kept separately.** Each node also has a `lists_model` value, whatever its
    verdict:
    - `unknown` if its last discovery attempt failed, or none has succeeded yet;
    - otherwise `true` or `false`, from that discovery;
    - **for an `offline` or `unhealthy` node** that has been discovered at least once, the
      value from its last successful discovery, even if later attempts failed. A node taken
      offline and rebooted, or one that crashed while it was the only holder of a model,
      therefore gives `GPU_OFFLINE`, not `DISCOVERY_INCOMPLETE`. That retained value only
      chooses the error; it never makes a node a candidate.
    - **Back in service.** When an `offline` or `unhealthy` node becomes routable again, its
      `lists_model` becomes `unknown` until its `/api/tags` is refreshed (REQ-42a), because
      its models may have changed meanwhile.

    **The rules are also applied to `offline` and `unhealthy` nodes**, on their last known
    metadata, to give a `rule_verdict` (`eligible`, `not_eligible`, `no_size_policy` or
    `size_unknown`). It is never used to route, only to choose the error.
    - **`rule_verdict` is `null`** unless `lists_model` is `true`: without the node's own
      entry for the model there is no metadata to judge.
    - **A node that could still be eligible.** A node with `lists_model: unknown` *could be
      eligible* unless its rules exclude the model by name alone: it is not in the model's
      eligible-nodes list, or it is `listed_only` and not named there. Otherwise (it is in the
      list, `unlimited`, or `max_params_b` with the size not yet known) it could be eligible.

    The error order below is defined on `lists_model`, not on the verdict. So an
    unreachable node, whose verdict is `unhealthy` and whose `lists_model` is `unknown`,
    still makes a model that no other node lists `DISCOVERY_INCOMPLETE`, as REQ-34
    requires.
  - **Verdict reasons** never contain the operator's offline reason or a key id. An offline
    node's reason is `offline_admin`. The full `AdminState` is in `/seriatim/nodes`, for
    admin keys (REQ-42).
  - **Candidates** are the nodes whose verdict is `eligible`, in configured priority order.
  - **When there are no candidates,** the first of these that applies is returned, so each
    case has exactly one answer:
    1. **`DISCOVERY_INCOMPLETE` (503, `Retry-After`).** No node has `lists_model: true`,
       and some node has `lists_model: unknown`.
    2. **`MODEL_NOT_FOUND` (404).** Every node has `lists_model: false`.
    3. **`GPU_OFFLINE` (503).** Some node with `lists_model: true` is `unhealthy` or
       `offline` and has `rule_verdict: eligible`, and no node is a candidate. The model
       could run there once the node is back. Existing clients already treat this code as
       fail-fast (ruling Q7), so it has `retryable: false` and **no** `Retry-After`. The verdicts in
       `nodes` tell an admin switch apart from a failure.
    4. **`DISCOVERY_INCOMPLETE` (503, `Retry-After`)** again, when some node with
       `lists_model: unknown` could be eligible (above). That node may hold the model and
       take it soon, so a retryable answer comes before the operator errors below, which
       another node's rules would otherwise give.
    5. **`SIZE_POLICY_MISSING` (503, `retryable: false`).** Some node that lists the model
       has `no_size_policy` as its verdict or its `rule_verdict`. The operator has to add a rule; retrying won't help.
       The `hint` names the node and the four ways to fix it (an eligible-nodes list,
       `unlimited`, `listed_only`, `max_params_b`).
    6. **`MODEL_SIZE_UNKNOWN` (422).** Some node that lists the model has `size_unknown` as
       its verdict or its `rule_verdict`. `size_overrides` fixes it.
    7. **`MODEL_NOT_ELIGIBLE` (422).** Every node that lists the model has `not_eligible` as
       its verdict or its `rule_verdict`, and no node with `lists_model: unknown` could be
       eligible. No node could run it, even with every node back.

    **Every one of these lists every configured node's verdict** in `nodes`, each with its
    id, verdict and reason (contract `ErrorEnvelope.nodes`).
  - **Discovery** refreshes every 60 s, and immediately when a model is missing.
- **REQ-33. Never outside the operator's rules.** The gateway MUST NOT send a model to a node
  where it is not `eligible`, even when every eligible node is down or busy. That prevents
  the failure this rule exists for: a model sent to a machine too small for it, where Ollama
  spills layers onto the CPU (E3).
  - **What this guarantees.** The guarantee is relative to the operator's configuration.
    Seriatim checks the rules exactly. Whether a rule is right for the hardware is the
    operator's judgement, informed by the measured capacity and by the loaded models'
    `size_vram` that `/seriatim/nodes` shows next to it (REQ-42).
- **REQ-34. Unknown model vs unknown state.**
  - 404 `MODEL_NOT_FOUND` only when **every** configured node answered its last discovery
    with a valid `/api/tags`, and none lists the model.
  - If a node has **never** been discovered, or its last discovery failed or could not be
    parsed while it is healthy and online, its state is unknown. A model not found on the
    others then gets 503 `DISCOVERY_INCOMPLETE` with `Retry-After`.
  - An `offline` or `unhealthy` node that was discovered before keeps its last successful
    answer (REQ-32), so a model it listed gets `GPU_OFFLINE`, not `DISCOVERY_INCOMPLETE`.
- **REQ-35. No healthy node.** If a node that lists the model and whose rules admit it
  is `unhealthy` or `offline`, and no node is a candidate (REQ-32, case 3), the request gets 503
  `GPU_OFFLINE` with `retryable: false`, its per-node verdicts, and no `Retry-After`. The
  code and the `retryable` value match what existing clients already treat as fail-fast
  (ruling Q7).
  - **Fleet-wide answers are different.** A route that names no model (`/`, `HEAD /` and
    the merged views of REQ-38) gets 503 `FLEET_UNAVAILABLE` when no node answers. That is
    `retryable: true`, with `Retry-After: 15`, the health-check interval, and no per-node
    verdicts.
- **REQ-36. Busy and spill-over (ruling Q1).** The gateway has no lock and no queue. REQ-37
  extends the same rule to Seriatim's other refusals.
  - **Admission 429.** When a candidate answers with an admission 429 (`X-Seriatim-Gate: busy`
    and `error_code: GPU_BUSY` with `source: sidecar`), the gateway MUST try the next eligible
    candidate at once. It tries each eligible candidate **once**, in priority order, and never
    waits.
  - **All busy.** If every candidate gives an admission 429, the client gets that 429 with the
    **smallest** `Retry-After`.
  - **Ollama's 429.** An Ollama 429 (no `X-Seriatim-Gate: busy`) is passed through and never
    triggers spill-over.
  - **No coupling.** One node's busy state never affects another node (F1).
  - **Reroute headers.** A response served after spill-over carries `X-Rerouted-From: <first
    node id tried>` and `X-Reroute-Reason`, with the same values as the metric's `reason`.
    Nodes skipped without being tried are not reported there.
- **REQ-37. Node failure.**
  - **One failover rule.** The gateway MUST try the next eligible candidate at once, in
    priority order and once each, exactly when one of these holds. In none of them was
    Ollama contacted:
    1. **The gateway's connect to the node failed.** The gateway records it as 502
       `UPSTREAM_UNAVAILABLE` with `source: gateway`, `replay_safe: true` and the node's
       id, and that is the answer the client gets if it is the one chosen below.
    2. **The node answered with an `ErrorEnvelope`** whose `source` is `sidecar` and whose
       `replay_safe` is `true`, and whose code and `X-Seriatim-Gate` value are one of these
       pairs:

       | `error_code` | `X-Seriatim-Gate` | reroute reason |
       |---|---|---|
       | `GPU_BUSY` (REQ-36) | `busy` | `busy` |
       | `NODE_OFFLINE` | `refused` | `offline` |
       | `OLLAMA_EXPOSED`, `EXPOSURE_UNVERIFIED` | `refused` | `exposure` |
       | `NODE_STARTING` | `refused` | `starting` |
       | `NUM_CTX_EXCEEDS_LIMIT` (REQ-8: the nodes may have different limits) | `refused` | `num_ctx_limit` |
       | `NODE_SATURATED` | `ungated` | `saturated` |
       | `UPSTREAM_UNAVAILABLE` (the sidecar's connect to Ollama failed) | `acquired` or `ungated` | `unreachable` |

       A gateway connect failure (case 1) also has the reason `unreachable`.

    Nothing else fails over: not the status code alone, not an envelope with another
    `source`, and not another replay-safe sidecar code (such as `BAD_PATH`), which every
    node would answer the same way.
  - **Which reason is reported.** `X-Rerouted-From` names the first node tried, and
    `X-Reroute-Reason` is that node's reason from the table. Each spill-over is counted
    separately in `spillovers_total` with its own node and reason (REQ-67).
  - **When every candidate refuses,** the client gets one answer, the first that applies:
    1. if any candidate was busy, that 429, with the smallest `Retry-After`;
    2. if any refusal was retryable (`NODE_STARTING`, `EXPOSURE_UNVERIFIED`,
       `NODE_SATURATED`, `UPSTREAM_UNAVAILABLE`, or a failed connect), the first of those,
       because that node may take the request soon;
    3. if every candidate refused for `num_ctx`, that 422, with the **largest** `limit`
       among them, and a `hint` naming that node;
    4. otherwise, the first refusal that is not for `num_ctx` (`NODE_OFFLINE`,
       `OLLAMA_EXPOSED`).
  - **Marking.** A `NODE_OFFLINE` answer marks that node offline until its next status
    read, and never marks it down. Only `UPSTREAM_UNAVAILABLE` and a failed connect mark a
    node down. `NODE_SATURATED` and the other refusals do not.
  - **Only routed requests fail over.** A request the gateway routed itself may be retried on
    another candidate. A request that names its node in `X-Seriatim-Node`, which every admin
    request must (REQ-41), is never retried elsewhere. Its failure goes back to the
    client.
    Those nodes are marked down or busy as appropriate.
  - A failure after the request reached Ollama is never retried; the client gets it as in
    REQ-24.
  - A node that is down is checked again through `/seriatim/health` every 15 s. When it
    answers healthy again, its `lists_model` becomes `unknown`, its `/api/tags` is refreshed
    at once, and it is not a candidate until that succeeds (REQ-42a).
- **REQ-38. Merged views, in the standard shapes (maintainer decision).** A response on an
  Ollama-native (`/api/*`) or OpenAI-compatible (`/v1/*`) route has **exactly Ollama's
  schema**. Seriatim adds no body field there, not even in a merged view. Seriatim's own
  data lives on `/seriatim/*` paths and in `X-Seriatim-*` headers. Seriatim's own refusals
  are its `ErrorEnvelope`, marked by `X-Seriatim-*` headers, as before.
  - **`GET /api/tags`:** one entry per model name, so a client sees one model once.
    - **The source node** for a name is chosen among the nodes whose answer lists it, by
      priority, in this order: first a node whose verdict is `eligible`; then one whose
      `rule_verdict` is `eligible` (it is offline or unhealthy now); then any node that
      answered. The entry is that node's, unchanged, in Ollama's fields only. So the entry
      describes the model that requests are routed to first.
    - **Different models under one name** (the nodes' digests differ) still give one entry,
      the source node's. That entry is **representative**: if the source node is busy, a
      request may fail over to a node with a different digest under the same name. Which
      node holds which digest is in `/seriatim/models`, with `digests_differ`.
    - **Order:** by `modified_at`, newest first, as Ollama orders its own list, then by
      name. `modified_at` is compared as a parsed instant, because each node writes it in
      its own time zone and precision.
    - **Priority ties** between nodes are broken by their order in the configuration file,
      here and everywhere else.
  - **`GET /api/ps`:** every node's entries, unchanged and concatenated in node priority
    order. A model loaded on two nodes appears twice, which Ollama's list allows.
  - **`GET /api/version`:** `{"version": "<v>"}`, Ollama's shape, where `<v>` is the
    lowest of the nodes' versions, compared as dotted integers after removing any `-…` or
    `+…` suffix. A node whose version still can't be parsed is left out and named in
    `X-Seriatim-Partial`. If no version can be parsed, the answer is 503
    `FLEET_UNAVAILABLE`.
  - **`GET /v1/models`:** OpenAI's list shape exactly: one entry per model id, from the same
    source node as `/api/tags`, so `created` and `owned_by` agree with it. Ordered by
    `created`, newest first, then by id.
    - **If the source node's `/v1/models` fails,** or doesn't list the id, the entry comes
      from the next node in the same order whose `/v1/models` lists it, and the source node
      is named in `X-Seriatim-Partial`. If no node's list has it, the id is left out.
  - **Partial results** are signalled only by the `X-Seriatim-Partial` header, which names
    the nodes that didn't answer, or whose answer didn't validate against the plain shape
    and was therefore left out. If no valid answer remains, the view gets 503
    `FLEET_UNAVAILABLE`.
  - **Per-node detail** is on Seriatim's own paths:
    - `GET /seriatim/models` (scope `infer`): for each model name, every node that lists
      it, with that node's `digest`, `size`, `parameter_size` and `modified_at`, plus
      `digests_differ` when they don't agree. Models are ordered by name, and each model's
      nodes by priority. A node that didn't answer is listed in `partial`.
  - **Live, not cached.** The merged views and `/seriatim/models` ask the nodes at the time
    of the request, each bounded by the discovery timeout; if no node answers, they get 503
    `FLEET_UNAVAILABLE`.
    - `/seriatim/nodes` (REQ-42): each node's loaded models and Ollama version.
  - **Checked against the plain shapes.** Every merged response validates against the
    response shape recorded from the pinned Ollama version by S0b, with no extra keys (F4,
    and REQ-62a).
- **REQ-39. `/models/select`.**
  - It picks a model and a node for a `task`, from operator-configured preference lists, model
    presence and the eligibility rules (REQ-32).
  - **The chosen node** is always `eligible`. `eligibility_basis` names the rule that made
    it so: `eligible_nodes`, `unlimited` or `max_params_b`.
  - **`alternatives`** lists the other configured nodes for the chosen model, each with its
    verdict and reason.
  - **When no preferred model has a candidate,** it returns the error that REQ-32 would
    return for the first preferred model.
  - `context_tokens` is accepted and echoed, for compatibility. It doesn't affect the choice
    in Phase 1.
  - An unknown task gets 400 `UNKNOWN_TASK`.
- **REQ-40. Gateway passthrough.** The gateway meets REQ-6, REQ-7 and REQ-24 end to end.
- **REQ-41. Admin requests through the gateway** (pull, push, create, copy, delete, blobs, and
  unknown endpoints) MUST name a node in `X-Seriatim-Node`. Otherwise they get 400
  `NODE_REQUIRED`.
- **REQ-42. Gateway health.**
  - `/seriatim/health` returns 200 when at least one node is healthy, otherwise 503.
  - `/seriatim/nodes` (scope `infer`, redacted for `infer` keys as REQ-5 says) returns, for
    each node:
    - its id, health, priority, last check time, Ollama version and status;
    - its `admin_state`, and `reconciling` while the gateway reconciles a new epoch
      (REQ-42a);
    - **its configured eligibility:** `size_policy` (`unlimited`, `listed_only`,
      `max_params_b` or `none`),
      `max_params_b` when set, and `eligible_for_models`: the models whose eligible-nodes
      lists name it;
    - **its measured capacity**, next to that eligibility: the node's last `Capacity` report
      (REQ-16), or `null` with the reason it could not be read;
    - **the loaded models** from the node's `/api/ps`, each with `size` and `size_vram`. A
      model with `size_vram < size` is partly on the CPU, which tells the operator that
      the node's rule allows a model that is too large;
    - **warnings**, for example a node with no size policy at all.
- **REQ-42a. The admin switch through the gateway (slice S8).**
  - **Routes**, with the gateway's admin key: `POST /seriatim/admin/nodes/{id}/offline`
    (same optional body as REQ-19a) and `POST /seriatim/admin/nodes/{id}/online`.
  - **They forward** to that node's sidecar route, with the node's admin key from the
    gateway configuration.
  - **Success only after confirmation.** The gateway returns 200, with the sidecar's
    `AdminState` and the node id, only after the sidecar has answered 200. For `online`
    the sidecar answers `OnlineResult` (REQ-19a): the gateway validates it as such, then
    takes every field that contract `AdminState` defines (`offline`, `reason`, `since`,
    `changed_by`, `epoch`, `revision`, `light`, `light_reason` and `cleared_at`) for both
    its observation and its own 200's `admin_state`, and drops only `gpu` and
    `gpu_error`, so the gateway's 200 keeps one shape for both routes. It returns:
    - 404 `NOT_FOUND` for an unknown node id;
    - 502 `UPSTREAM_UNAVAILABLE` when the connection fails, before anything is sent;
    - 502 `UPSTREAM_PROTOCOL_ERROR` when the call was sent but no HTTP answer arrives, as
      after a 10 s timeout (70 s for `online`, whose 200 waits for up to two capacity
      probes on the node, each at most 30 s plus 1.5 s; REQ-19a, REQ-16). The outcome is then **unknown**, because the sidecar may have
      committed. The error says so, and the gateway answers at once: it does **not** wait
      for the status refresh it then starts in the background, itself bounded at 10 s.
      Re-sending is still safe, because the call is idempotent;
    - the sidecar's HTTP error, unchanged, when the sidecar answers with one;
    - 502 `UPSTREAM_PROTOCOL_ERROR` when a 200 body is not a valid `AdminState` (for
      `offline`) or `OnlineResult` (for `online`, REQ-19a).

    It never retries on another node.
  - **No state of its own.** The sidecar is the source of truth, and the gateway persists
    nothing.
    - **What it keeps** is an in-memory observation of each node's `AdminState`, with the
      time it was read.
    - **Where it comes from:**
      - **authoritative:** the sidecar's `/seriatim/status`, read with the node's admin key
        every 15 s, including while health is degraded, and the `AdminState` returned by a
        confirmed admin call (for `online`, the `AdminState` fields of its `OnlineResult`,
        as above). A confirmed call **in the held epoch** is applied at once, so
        routing changes before the next read; one in a new epoch goes through
        reconciliation (below);
      - **hints only:** health saying `offline`, and a `NODE_OFFLINE` answer. Neither
        carries an epoch or revision, so neither overwrites the observation. Each marks the
        node offline for routing and triggers an immediate status read. A hint whose
        request was sent before the held observation was received is ignored, so a slow
        health check can't undo a confirmed `online`.
    - **Unreachable while offline.** A node that stops answering keeps its last observed
      `AdminState`, so a node rebooted during maintenance stays `offline`, not `unhealthy`,
      until a status read shows otherwise.
    - **Ordering: one authoritative operation per node at a time.** Status reads and admin
      calls to a node are serialised by a per-node lock on the gateway, so their answers
      can't cross.
      - **Fencing.** Each operation takes a sequence number. An operation that timed out
        is fenced: its late answer, if one ever arrives, is discarded.
      - **Same epoch:** an observation with a lower `revision` than the one held is
        ignored.
      - **A different epoch: reconciliation.** Any authoritative answer, a status read or
        a confirmed admin call, that carries an epoch other than the held one puts the node
        in the **reconciling** state:
        1. **Out of routing at once.** Its verdict is `unhealthy` with the reason
           `admin_state_reconciling`, and health hints don't change that. The held
           observation is kept for display only.
        2. **One immediate fenced status read,** under the per-node lock, started after the
           new epoch was seen. The answer that triggered reconciliation never decides on
           its own.
        3. **It decides.** If that read shows the same new epoch, its `AdminState` becomes
           the held observation (any revision is accepted, because the epoch is new) and the
           node leaves reconciling. If it shows yet another epoch, or fails, the read is
           retried up to 3 times, 1 s apart.
        4. **Not yet routable.** A new epoch means the sidecar restarted, recovered or held
           an `offline` in memory only, so its models may have changed. On leaving
           reconciling, its `lists_model` becomes `unknown` and it is routed to only after
           its `/api/tags` is refreshed (below), whatever its state was before.
        5. **Bounded.** After those retries the node stays reconciling, out of routing, and
           the regular 15 s status read tries again. No answer from before the new epoch can
           end reconciliation, because every read in it was started after the epoch was
           seen.
  - **Coming back into service.** When a node's observation turns from offline to online,
    or it leaves reconciling, or it turns from unhealthy to healthy, its `lists_model`
    becomes `unknown` and the gateway refreshes its `/api/tags` before routing to it,
    because models may have changed meanwhile. Until then the node is not a candidate. Two
    gates must both be passed to route: a confirmed online state in the current epoch, and
    a successful discovery after it.
    - **After a confirmed `online` call,** the gateway does, in order and still holding
      the per-node lock: reconciliation's status read, if the answer was in a new epoch;
      then that refresh, bounded by the discovery timeout; then the 200. A request sent
      right after the 200 can therefore be routed to the node.
      - **When a new-epoch `online` takes effect:** when the reconciliation read shows that
        epoch with `offline: false`. The node becomes routable when the discovery refresh
        after it succeeds.
      - **If the read or the refresh fails,** the 200 still stands, because the sidecar
        committed. The node stays out of routing until reconciliation, then discovery,
        succeeds in the background.
    - **After a status read** that shows the change, the refresh runs in the background.
  - **Routing.** An offline node is out of routing (verdict `offline`, REQ-32), so requests
    spill over to the other eligible nodes.
  - **Visible.** `/seriatim/nodes` shows each node's full `admin_state`: `offline`,
    `reason`, `since`, `changed_by`, `epoch`, `revision`, `light`, `light_reason` and
    `cleared_at`, and whether the gateway is reconciling it (below). `reason` and
    `changed_by` are redacted for `infer` and `control` keys (REQ-5); the light is shown to
    every key.

  *Tests:* GA1–GA14:
  - the gateway forwards the call and reports success only after the sidecar confirms;
  - an unreachable sidecar gives 502, and the node's state is unchanged in the view;
  - a timeout after the sidecar committed gives 502 with the outcome unknown, and the next
    status read shows the committed state;
  - an older observation never replaces a newer `revision` in the same epoch; health and
    `NODE_OFFLINE` never overwrite the observation;
  - **barrier tests for epochs:** a status read that snapshots the old epoch while a
    confirmed admin call reports the new one; a timed-out call whose answer arrives after
    recovery (fenced); in each, the node is out of routing while reconciling, the
    reconciliation read decides, and the node is routed again after recovery although the
    gateway held a higher revision;
  - **reconciliation bounds:** a reconciliation read that fails 3 times leaves the node out
    of routing until a later read succeeds; a new-epoch `online` returns 200 only after its
    reconciliation read and refresh, or with the node still reconciling if they failed;
  - after `online`, the node is not routed to until its discovery has been refreshed;
  - an unknown id gives 404;
  - requests fail over around an offline node;
  - online restores routing;
  - a non-admin key gets 403.
- **REQ-43. Compatibility (ruling Q7).** The headers and fields existing clients read keep
  their names. §7.1 documents the full compatibility surface.
- **REQ-44. The fleet is configuration.**
  - **One place.** The gateway's configuration file is the only description of the fleet.
    - **Per node:** `id`, `url`, keys and `priority`, plus an optional size policy:
      `max_params_b`, `capacity = "unlimited"` or `capacity = "listed_only"`.
    - **Per model** (optional): `[models."<name>"] eligible_nodes = [...]`.
    - **Fleet-wide:** `size_overrides` and the task preferences.
  - **Measured, but not yet trusted.** Each node measures and reports its capacity (REQ-16).
    `/seriatim/nodes` shows it next to the configured rules, so the operator can set them
    from real data. Admission from measured capacity is the later "Measured fit" slice.
  - **Any size.** The gateway MUST work with any number of nodes from one upwards.
  - **No hardware assumptions in production code or defaults.** They MUST NOT contain a node
    count, a node name, a GPU model, a memory size, an operating-system pairing or a role such
    as "small machine" or "large machine". There is no default size policy: a node without
    one is excluded (REQ-32).
    - **Allowed:** platform adapters (the probes of REQ-16, the per-OS install scripts),
      which by nature know their platform.
    - **Allowed:** sanitised recorded fixtures and generated test fleets, which carry
      concrete figures as data.
  - **Tests** run the same routing suite against fleets of 1, 2 and 5 nodes, mixing the three
    size policies and nodes with none, so no test depends on one particular fleet. Property
    tests generate fleets, rules and models, and check REQ-32's error order and REQ-33 for
    every combination.
- **REQ-45. Changing the fleet without a restart.**
  - **When it reloads.** The gateway reloads its configuration when the file's content
    changes, checked every 10 s, and on `SIGHUP` where the platform has it.
  - **Validation first.** The new file is validated exactly as at startup.
    - If it is invalid, the gateway keeps the configuration it has and logs an `ERROR` that
      names the key.
    - `/seriatim/nodes` then shows the error and when it happened.
    - A bad edit never takes the gateway down, and never leaves it half-applied.
  - **Atomic swap.** A valid file replaces the routing table in one step. A request that is
    already running keeps the node it was sent to. Each request sees either the old table or
    the new one, never a mix.
  - **Effects:**
    - **A node added:** its state is *unknown* until its first health check and discovery
      have succeeded. Until then it is not a candidate, and a model not found elsewhere gets
      `DISCOVERY_INCOMPLETE`, not `MODEL_NOT_FOUND` (REQ-34).
    - **A node removed:** it stops being a candidate at once. Requests already running on it
      finish normally, and its cached health and models are dropped.
    - **`priority`, `max_params_b`, `capacity`, an eligible-nodes list or `size_overrides`
      changed:** applies from the next routing decision.
    - **A node's `url` or keys changed:** treated as removing the old node and adding a new
      one.
    - **Client keys** added or removed: apply from the next request. A gateway key can
      therefore be rotated without a restart.
  - **The sidecar is different.** Its configuration changes need a restart, because a
    restart is what safely resets its lock state (REQ-12a).
- **REQ-46. Platform independence.**
  - **The sidecar** MUST run on Linux, Windows and macOS, and its unit and component tests run
    on all three in CI (REQ-60).
  - **Nothing depends on a GPU vendor except the memory probes** (REQ-16). The gate, the
    passthrough and the routing never do.
  - **Deploying** a node needs only Python 3.12, Ollama bound to loopback, the sidecar as a
    service, and the firewall rule (§6.1). The install scripts (§7.3, §7.4) automate this for
    their platforms. The local-only check (REQ-53) states what must hold on any platform.

### 4.5a Monitoring (sidecar in S4d, gateway in S8)

- **REQ-67. Prometheus metrics through the textfile collector.**
  - **The mechanism.** Each sidecar, and the gateway, writes its metrics in the Prometheus
    text exposition format to a file that the host's standard exporter already serves:
    - `node_exporter` on Linux and macOS, with `--collector.textfile.directory`;
    - `windows_exporter` on Windows, with its `textfile` collector.

    Seriatim opens no metrics port of its own, so the exposure and authentication rules
    (§6) are unchanged. ADR-001 D15 explains why.
  - **Configuration.**
    - `SERIATIM_NODE_METRICS_TEXTFILE_DIR` or `SERIATIM_GW_METRICS_TEXTFILE_DIR` names the
      collector's directory. When it is unset, no file is written.
    - **One writer per file.** The file is `seriatim_node.prom` on a node, and
      `seriatim_gateway_<instance>.prom` for a gateway, where `<instance>` is
      `SERIATIM_GW_INSTANCE` (default `default`), which must match
      `^[a-z0-9][a-z0-9-]{0,31}$`, or the gateway exits with code 2. Several gateway copies
      may run, so each needs its own instance name. Every gateway series carries the label
      `gateway="<instance>"`.
    - **Enforced.** A writer holds an exclusive lock on `.<file>.lock` in the directory. A
      second writer that can't take it writes no metrics and logs an `ERROR` naming the
      file.
  - **Writing.** Every 15 s, and at shutdown, the file is written atomically: a temporary
    file in the same directory, then a rename. The collector therefore never reads half a
    file.
    - **The temporary name** is `.<file>.<pid>.<random>.tmp`. It doesn't end in `.prom`, so
      the collector never reads it. The random part makes it unique to the writer, even where
      two processes have the same pid (two containers).
    - **No sample timestamps.** `node_exporter` rejects a whole file that has them.
      Freshness is the value of `metrics_timestamp_seconds`.
    - **On Windows** a reader can hold the file open. The rename is retried up to 5 times,
      100 ms apart. If it still fails, the old, complete file stays, and the failure is
      logged.
    - **Mode** 0644, because the exporter must read it. On Windows, the file takes its ACL by
      inheritance from the directory, where the install script grants the exporter's
      account read and the sidecar's account modify, both inherited by new files
      (`(OI)(CI)`). The sidecar sets no ACL itself.
    - **In a container,** the directory must be a bind mount of the host's collector
      directory, writable by the container's user. A named volume the exporter can't see is
      a configuration error. A service can't tell this from inside its container, so no
      startup check is made: the local-only check reports it for a node (REQ-53), and the
      gateway's deployment refuses it for the gateway (REQ-59). A containerised node outside
      the supported installs has no automatic check: its operator verifies the mount, and a
      missing series is the symptom.
    - **A failed write** is logged at `WARNING` at most once a minute, and never affects
      serving.
  - **What the file must not contain:** keys, key hashes, prompts, request bodies or
    addresses. Labels may carry only configured node ids, the gateway instance name, device
    indices, error codes, the Seriatim version, model names bounded as below, and the fixed
    values listed below for each label.
    - **A retired gateway instance's file** stays in the directory until removed. The
      install notes say to remove it, and alerts on `metrics_timestamp_seconds` catch one
      that was forgotten.
    - **Model names** may be the `model` label, on the families where the model matters
      (maintainer, 2026-12-09). A client can't create series: a name is used only once
      Ollama has shown it to be real (listed as loaded, or answered with a result that is `ok`),
      and every
      other value is `other`. The values are normalised as `num_ctx` matching does, and never
      carry a registry host. Two separate bounds apply: a label is at most 256 characters,
      and counters and histograms use at most 256 distinct names. The residency gauges show
      what is loaded now, so they don't use up, or depend on, that second bound.
    - **No client, key id or principal in any label,** configured client names included. The
      request log (REQ-22) answers "who".
  - **The baseline for every service** (maintainer, 2026-12-09, #40), each name under the
    service's own prefix:
    - **health:** `up`, `build_info{version}`, `metrics_timestamp_seconds`, and a readiness
      gauge for each dependency the service needs;
    - **traffic and errors:** `requests_total{kind, status}` and `errors_total{error_code}`;
    - **latency:** `request_duration_seconds{kind}` and `time_to_first_byte_seconds{kind}`,
      with buckets from 0.1 s to 1 h;
    - **saturation:** its limited resource (a node's slots, the gateway's queue, the
      harness's jobs running and queued).

    The sidecar carries it in S4d, the gateway in S8, the harness service (#191) from its
    first slice, and any later service likewise. The harness client (#192) is not a service.
  - **Sidecar metrics** (prefix `seriatim_node_`):
    - **Every family** has `# HELP` and `# TYPE` lines. Info and state metrics, such as
      `build_info`, `capacity_source` and `exposure`, are gauges with the value 1 for the
      current label value.
    - `up`: 1 while serving, and 0 in the file written at a clean shutdown. If an earlier
      write is still running then (a hung directory), that last write is skipped. Then, and
      after a crash, the exporter keeps serving the last file, so alerts must use
      `time() - metrics_timestamp_seconds`, not `up` alone;
    - `build_info{version}` and
      `metrics_timestamp_seconds`, which lets a stale file be alerted on;
    - `slots{state}`: the number of slots in each of `free`, `held`, `draining`, `stuck`;
    - `admissions_total{result}`: each gated request is counted **once**, by its final
      admission outcome:
      - `acquired`: it took a slot and went on to Ollama, even if the connect to Ollama then
        failed;
      - `busy`: the admission 429;
      - `refused`: every answer with `X-Seriatim-Gate: refused` (`NODE_STARTING`,
        `NODE_OFFLINE`, `OLLAMA_EXPOSED`, `EXPOSURE_UNVERIFIED`, and
        `NUM_CTX_EXCEEDS_LIMIT`, which is decided after the slot was taken);
      - `rejected`: it took a slot and then ended with no send to Ollama attempted, for any
        other reason: a 400, 408 or 413, or the client disconnecting while its body was
        being read (REQ-10), for example.

      A request that took a slot and was then refused or rejected is never also counted as
      `acquired`. A request turned away before the admission check (a bad path, or a gated
      request's 413 on its `Content-Length`) is not an admission, and is not counted in
      `admissions_total`. It counts in `requests_total` and `errors_total`. A bad path is
      refused before classification, so it is `unclassified`. The 413's route is already
      classified as gated, so it also counts once in `model_requests_total{model="other"}`,
      with the `status` defined below (normally `4xx`);
    - `requests_total{kind, status}`: `kind` is `gated`, `ungated`, `seriatim`, or
      `unclassified` for a request refused before it was classified; `status` is the HTTP
      status class (`1xx` to `5xx`) of the response start the server accepted, or `none`
      when there was none. `model_requests_total` uses the same values;
    - `request_results_total{kind, result}`, for the error-rate alert: each `gated` or
      `ungated` request counted once as `failed` (a failure in the sidecar or between it and
      Ollama, an Ollama 5xx, an error inside an Ollama stream, or a 2xx that ends without its
      route's terminal record, a malformed one included), `ok`, or `unknown` (that record was
      needed and couldn't be checked: too large, or in an encoding or content type the sidecar
      doesn't read; or a long line of the answer was not examined because the sidecar's bounded
      observation memory was full; or it was still being examined at shutdown; left out of the error
      rate). Deliberate refusals, 4xx answers and clients
      that left aren't counted at all, unless the request failed first: `failed` wins;
    - `errors_total{error_code}`, for every code the **sidecar** can produce (the codes
      marked "sidecar" or "both" in ADR-001 §5.4), including in-stream
      `UPSTREAM_STREAM_BROKEN` records. Gateway-only codes never appear in the sidecar's
      file;
    - `hold_seconds`: a histogram of gated slot hold times, with buckets 1, 5, 15, 60,
      300, 900 and 3600 s;
    - `drains_total{cause}`, one per abnormal end (REQ-10):
      - `disconnect`: the client went away;
      - `deadline`: the hold limit passed (`LOCK_HOLD_EXCEEDED`);
      - `upstream_error`: Ollama failed after the request was sent
        (`UPSTREAM_PROTOCOL_ERROR`, `UPSTREAM_STREAM_BROKEN`);
      - `cancel`: an `INTERNAL` error after sending, or a shutdown that cut a request off.

      A rejection before Ollama (REQ-10) has no drain, so it has no cause;
    - `admin_offline` (0 or 1), `starting` (0 or 1);
    - `exposure{state}`: 1 for the current state of `local_only`, `exposed` or
      `unverified`;
    - `ollama_reachable` (0 or 1);
    - **capacity, from REQ-16:** `capacity_usable_bytes`, `capacity_source{source}` and
      `device_memory_bytes{index, kind}`, where `kind` is `total`, `free` or `usable`. A
      figure that is `null` in the report is left out of the file, never written as 0.
      `capacity_measured_timestamp_seconds` shows the report's age;
    - **latency:** histograms `request_duration_seconds{kind, model}` and
      `time_to_first_byte_seconds{kind, model}`, for the gated and ungated requests sent to
      Ollama, with buckets 0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900 and 3600 s;
    - **per model:** `model_requests_total{model, status}`,
      `model_tokens_total{model, direction}` (`prompt` or `completion`, read from Ollama's
      final record and never altered, REQ-7), `model_loads_total{model}` and
      `model_load_seconds{model}` (a `load_duration` of 0.5 s or more; an explicit load,
      which reports none, is counted but not timed), `model_usage_unobserved_total{model}`
      (answers whose final record is too large to read, so their tokens and load are not
      counted), and from `/api/ps`
      `model_resident{model}`, `model_resident_bytes{model}` (`size_vram`),
      `model_size_bytes{model}` and `model_context_length{model}`, with
      `model_residents_unlabelled` counting the loaded models that no safe label tells apart.
      TD-slice-4d §2 gives the exact cases.
  - **Gateway metrics** (prefix `seriatim_gw_`):
    - `up`, `build_info{version}`, `metrics_timestamp_seconds`;
    - **per node:** `node_healthy{node}` and `node_offline{node}`. Per-node series exist only
      for the nodes currently configured: a node removed by a reload disappears from the
      next file;
    - `routed_total{node, outcome}`, where `outcome` is `served`, `spilled` or `failed`;
    - `spillovers_total{from_node, reason}`: a tried node answered with a replay-safe
      refusal (REQ-37) and the next was tried. `reason` is `busy`, `offline`, `starting`,
      `saturated`, `exposure`, `num_ctx_limit` or `unreachable`. Skipping a node already known to be offline
      or down is not a spill-over, and is counted in `skipped_total{node, verdict}`;
    - `routing_errors_total{error_code}`, for the REQ-32 errors;
    - `config_reloads_total{result}` (`applied` or `rejected`) and
      `config_last_applied_timestamp_seconds`;
    - **the baseline** above (slice S8), with `upstream_duration_seconds{node}`, so queueing
      and execution are told apart, and latency also by `{node, model}`;
    - **per model:** `model_requests_total{node, model, outcome}`. `outcome` takes
      `routed_total`'s values. A request rejected before routing has no node and is not in this
      family; it counts in `requests_total`, and a REQ-32 error also in
      `routing_errors_total`;
    - **with the feature that adds each:** the queue (#190): `queue_length`,
      `queue_wait_seconds{model}`, `queue_outcomes_total{outcome}`,
      `affinity_dispatches_total{node, kind, model}` and `model_switches_total{node, model}`
      (the model switched to); routing
      (#189): `route_decisions_total{node, reason}` and `route_preflight_total`; the context
      warning (#194): `ctx_warnings_total{node}`.
    - **fixed values** (maintainer, 2026-12-09, #40):
      - `queue_outcomes_total`'s `outcome`: `dispatched`, `wait_expired`, `disconnected`,
        `full` or `requeued`;
      - `affinity_dispatches_total`'s `kind`: `same_model`, `head` or `head_forced`, where
        `head_forced` counts the times the starvation bound fired;
      - `route_decisions_total`'s `reason`: `preference`, `ctx_fit` or `spill`.
  - **Counters reset** when the process restarts, as Prometheus expects.
  - **The install scripts** (§7.3, §7.4) set the directory when an exporter with a textfile
    collector is present, and never install or reconfigure the exporter. They read the
    directory from the exporter's own configuration (`--collector.textfile.directory`, or
    `windows_exporter`'s `--collector.textfile.directories`), never assume a path.

  *Tests:* MX1–MX12:
  - a second writer for the same file writes nothing and logs the error; two gateway
    instances write two files with distinct `gateway` labels;
  - a node removed by a reload has no series in the next file;
  - the file parses with a pinned `promtool check metrics`, and a pinned `node_exporter`
    serves every series from it;
  - no sample has a timestamp (no sample line has a third field), every family has
    `# HELP` and `# TYPE`, and the temporary file is never read;
  - on Windows, a rename while the exporter has the file open keeps the old file intact;
  - every documented metric and label is present, and nothing else;
  - the write is atomic under concurrent reads;
  - a failed write doesn't affect serving;
  - a `null` capacity figure is left out;
  - no key, key id, client name or address appears in the file, and an invented model name
    creates no series;
  - an unset directory writes nothing;
  - the gateway's per-node series follow config reloads.

### 4.5b Gateway: model rollout (deferred, not yet scheduled)

**Status.** This section records a design the maintainer agreed on issue #93. It is not
part of any slice yet and nothing in it is built. It has no slice row in ADR-001 §10 beyond
the *Deferred* entry, no TD and no test IDs. When it is scheduled, its slice gets a TD that
names the tests and adds the routes, schemas and error codes to the contract (ADR-001
Appendix A, §5.4). Until then no code may claim REQ-71.

- **REQ-71. Gateway-triggered model rollout.** An operator can ask the gateway to update the
  models on a list of nodes. The gateway does the work itself, over routes the sidecar
  already has, so the sidecar gains no new power and never starts a process because a
  remote caller asked (ADR-001 D17).
  - **Scope: model updates only.** A rollout pulls models. It never upgrades Ollama, which
    stays under REQ-56 and its PPE-first order, and never updates Seriatim (ruling Q10).
  - **Routes**, on the gateway, in the `admin` scope:
    - `POST /seriatim/admin/rollouts` starts a rollout. Its body names the nodes, in the
      order they are updated, and the models to pull on each. Both lists are explicit and
      non-empty (93-4); an unknown node id, a duplicate, or an empty or malformed list gets 400
      `BAD_REQUEST_BODY`, and nothing starts. It returns 202 with a job id at once, before
      any node is touched.
    - `GET /seriatim/admin/rollouts/{job_id}` returns the job: its overall state
      (`running`, `succeeded` or `failed`), when it started and ended, the key id that
      started it, and each node's state. An unknown job id gets 404 `NOT_FOUND`.
  - **Progress is polled**, never streamed. Each node's state is one of:
    - `queued`: not reached yet;
    - `draining`: taken offline, waiting for in-flight work to end;
    - `pulling <model> <pct>`: the latest progress of that model's pull stream, where
      `<pct>` comes from the latest record that carries both `completed` and `total`, or
      is `-` before one has arrived. The gateway keeps only the latest record of each
      stream, not the whole stream;
    - `online`: updated, verified and back in service;
    - `failed: <reason>`: stopped, with the reason (below).
  - **One node at a time.** The gateway finishes one node, back `online`, before it touches
    the next, so at most one node is ever out of service because of the rollout and the
    others keep serving. A gateway instance runs at most one rollout at a time; a `POST`
    while one is running is refused, and the running one is unaffected.
    - **More than one gateway.** That limit holds only within one gateway instance, because
      gateways share no state. B, a cross-gateway lock using the sidecars' offline state, is
      required before more than one gateway is deployed (a maintainer ruling on #93, 93-5).
  - **For each node, in order:**
    1. **Precondition.** The node must be online and healthy when its turn comes, and the
       body names it explicitly with the models to pull (93-4). A node
       that is already offline, reconciling (REQ-42a) or unhealthy is not touched: it
       fails, so a rollout never brings back a node someone else took out of service.
    2. **Drain.** The gateway takes the node offline through the admin switch (REQ-42a),
       with a reason that names the rollout's job id. It counts as offline only once the
       sidecar has confirmed it. It then polls the sidecar's `/seriatim/status` with the
       node's admin key until every slot is `free`: no request held, none draining
       (REQ-10). A `stuck` slot fails the node at once, because only a restart frees it.
    3. **Pull.** For each model, the gateway pulls through the sidecar's admin
       `POST /api/pull`, with the node's admin key, never through Ollama's port. An offline
       node accepts the pull (REQ-19a). The pull uses the shared pull-and-verify
       implementation (REQ-54a), so the stream rule is exactly REQ-54's: the HTTP status is
       200, no record has `error`, and the last record is `{"status":"success"}`.
    4. **Verify.** The gateway reads the sidecar's `/api/tags` and confirms that every
       model it pulled is listed (also part of REQ-54a).
    5. **Online.** Only then does the gateway bring the node back through the admin switch
       (REQ-42a), which refreshes its discovery before routing to it again.
  - **Fail closed.** On any failure the node is left as the failure found it: offline if
    the rollout took it offline, and untouched if it failed the precondition or the call
    that would take it offline failed. The rollout stops, and the reason is reported in the
    job and logged. No later node is touched; they stay
    `queued` in a job whose state is `failed`. A node is **never** brought back online
    automatically after a failure: a person looks at it, then calls `online` (REQ-42a)
    if the rollout took it offline.
    - **What counts as a failure:** a precondition that doesn't hold; an admin call that
      fails or whose outcome is unknown (REQ-42a's 502s); a drain that doesn't end within
      its timeout; a stuck slot; a pull that breaks REQ-54's stream rule, fails to connect,
      or stalls or overruns its timeouts; a model missing from `/api/tags`; an `online`
      call that fails.
    - **Every wait is bounded:** the drain, each pull (a total time and a stall time with
      no record), and the tags read. The timeouts are gateway configuration; their
      defaults are set in the slice's TD.
    - **A gateway restart mid-rollout** loses the job, because the gateway persists nothing
      (REQ-42a). A node the rollout had taken offline stays offline, since the sidecar keeps
      its state across restarts (REQ-19a), and its offline reason names the job. That is the same
      fail-closed outcome. A `GET` on the lost job id gets 404.
  - **Access.**
    - **An allow list.** The gateway configuration holds the admin key ids that may start
      a rollout. The default is an empty list, so **no key may** until the operator names
      one. A key that is not on the list gets 403, even with `admin` scope. Reading a job
      needs only `admin` scope.
    - **To the nodes,** the gateway uses each node's own admin key from its configuration
      (REQ-31), as the admin switch does.
    - **Logged.** Every rollout is logged at `WARNING` when it starts and when it ends,
      with the key id that started it, the job id, the nodes and the models. Every node
      state change is logged with the job id. A refused `POST` is logged with its key id.
  - **The local-only check** is not run by the rollout. A pull changes no binding, service
    setting or firewall rule, and the next weekly maintenance run covers it (REQ-53, REQ-55).

### 4.6 Repository and process

- **REQ-50. Licence and contributing.** MIT licence. `CONTRIBUTING.md` says that bug-fix PRs
  are welcome and that features start as an issue.
- **REQ-51. No identifying data.**
  - The repository holds no host names, no IP addresses other than the allowed ones, and no
    keys or tokens. The allowed addresses are loopback (`127.0.0.0/8` and `::1`), the
    unspecified addresses (`0.0.0.0` and `::`, however written) and the RFC 5737
    documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`).
    - An IPv4-mapped IPv6 address (in `::ffff:0:0/96`, the IPv4 part written dotted or in
      hex) is judged by the IPv4 address it maps to, so a hex form can't hide a private
      address.
    - Every other IPv6 address is refused, the IPv6 documentation prefix (RFC 3849)
      included.
    - Neither sentence punctuation after an address (`.`, `,`, `)`, `:`) nor labels
      straight before one (`IP:`, `host.ip:`, `ns:host:`, `a:`, `12:`: words of letters,
      digits and `_` that may hold dots and hyphens, in any order; up to 32 of them in
      all, counted from the start of the run; a hex run that a hyphen or dot ends, such as
      `1:2:3-x:`, is part of the labels) hides an address
      written with `::`, a final `::` included. A run of hex labels and an address is
      reported as the longest address at its end, tried at every start before a final `:`
      or `.` is taken for punctuation. Nor does a dot or a name before a dotted quad, or
      zero-padded octets. `Ruby::Cafe`-style names,
      `std::vector`, hash prefixes such as `sha256:`, fingerprints and hex dumps (nine or
      more hex groups joined by single colons) and versions after a `v` word (`v1.2.3.4`)
      are not addresses.
    - Nor is a slice: a start of at most three hex digits, `::` and a step, straight after
      an index bracket (`xs[0::2]`, `xs[a::b, :]`), or decimal after a comma inside one
      (`a[:, 0::2]`, `a[b[0], 0::2]`), followed by `]` or `,`. An index bracket follows a
      name or a closing bracket, and is the innermost bracket still open (one in a quoted
      string, single, double or triple-quoted, such as `a["(", 0::2]`, doesn't count; a
      string may have opened before the 200 characters looked at). With a space
      before the bracket (`xs [0::2]`), which prose has too, the start is one decimal
      digit. Slices are recognised within one line (the 200 characters before them),
      and the closing `]` or `,` must come within the 80 characters after them,
      only spaces and tabs between; one further away is reported as an address. A
      start of four hex digits is always an address's first group.
    - The check scans every tracked regular file of the whole repository, from wherever it
      runs. Submodules, symlinks and tracked files missing from the working tree are
      skipped.
  - It holds no personal names other than the licence's copyright line, and no
    developer-workflow tooling.
  - CI enforces this (REQ-63).
- **REQ-52. Project infrastructure only.** The repository holds only:
  - the code and its tests;
  - CI and the secret scan;
  - the docs;
  - `.gitignore`, `.env.example`, the licence, CODEOWNERS and CONTRIBUTING.

## 5. Failure behaviour

| condition | sidecar | gateway |
|---|---|---|
| No free slot, or a slot is draining | 429 `GPU_BUSY` + `Retry-After` + `X-Seriatim-Gate: busy`; body not read; Ollama not contacted | Tries each other eligible node once; if all are busy, the smallest `Retry-After` |
| The sidecar is starting | 503 `NODE_STARTING` + `Retry-After` + `X-Seriatim-Gate: refused`; body not read | Tries the next node (replay-safe) |
| Ollama 429 or 503 | Passed through unchanged | Passed through; no spill-over |
| Connection to Ollama refused, or connect timeout | 502 `UPSTREAM_UNAVAILABLE`, replay-safe; slot freed | Marks the node down; tries the next node |
| Ollama fails before the response headers | 502 `UPSTREAM_PROTOCOL_ERROR`, not replay-safe; upstream closed, then drain | Passed through; no retry |
| Ollama fails mid-stream | A framed error record if safe, then abort; then drain | The same, end to end |
| Hold limit passes | 504, or a record and abort; upstream closed, then drain; `CRITICAL` log | Passed through |
| Client disconnects | Upstream closed, then drain | Closes its node connection |
| Sidecar killed or restarted | OS closes upstream sockets; the new process starts with all slots draining | Node unhealthy, then recovers |
| A second sidecar for the same Ollama | Exit code 3 at startup | — |
| Body too large or too slow | 413 / 408; slot freed at once | The same limits apply |
| Unsafe raw path | 400 `BAD_PATH` | 400 `BAD_PATH` |
| An HTTP version other than 1.1 | 505 `HTTP_VERSION_UNSUPPORTED` | The same |
| A streamed blob upload interrupted after bytes were forwarded | 408 `UPLOAD_INTERRUPTED`, not replay-safe | Passed through; no retry |
| The ungated connection pool is full | 503 `NODE_SATURATED`; inference is unaffected (it has its own connections) | A routed request tries the next node; one aimed at a named node gets the 503. The node is not marked down |
| Closing the upstream connection fails or times out | Slot *stuck*; health degraded; freed only by a restart (REQ-10) | Node unhealthy |
| Unknown `/seriatim/*` path, or the wrong method on one | 404 `NOT_FOUND` / 405 `METHOD_NOT_ALLOWED` | The same |
| `num_ctx` over its limit, ambiguous, or sent on `/v1` | 422 / 400; Ollama not contacted; the over-limit 422 carries `X-Seriatim-Gate: refused` | Over the limit: the next eligible candidate is tried, and if all refuse, the largest limit is returned (REQ-37). Ambiguous or on `/v1`: passed through, because every node would refuse it |
| Body cannot be parsed, or `model` missing or not a string | 400 `BAD_REQUEST_BODY`: an unparsable body when a check needs the body (REQ-8, REQ-9); a missing, non-string or empty `model` when REQ-8's limit check runs, which needs `num_ctx` present and limits configured (so `{}` on `/v1` passes) | 400 `BAD_REQUEST_BODY` before routing (REQ-32); no node contacted |
| GPU probe fails / `/api/ps` fails | `source: unavailable`, with an error / `loaded_models: null`, with an error | Shown in `/seriatim/nodes`. Routing is unaffected, because it uses the configured rules (REQ-32) |
| Ollama reachable from the LAN | 503 `OLLAMA_EXPOSED` + `X-Seriatim-Gate: refused` on gated routes; health degraded | Tries the next eligible node (REQ-37); node unhealthy |
| Exposure check uncertain | 503 `EXPOSURE_UNVERIFIED`; never treated as safe | Tries the next node |
| Invalid or unknown config key | Exit code 2, naming the key | The same |
| No keys configured | Refuses to start (REQ-15) | The same |
| Model missing / node state unknown / no healthy node / size unknown | — | 404 `MODEL_NOT_FOUND` / 503 `DISCOVERY_INCOMPLETE` / 503 `GPU_OFFLINE` / 422 `MODEL_SIZE_UNKNOWN` |
| Node switched offline by the operator | 503 `NODE_OFFLINE` for new gated requests; in-flight requests finish; state persists across restarts | Node out of routing (verdict `offline`); spill-over to other eligible nodes; `GPU_OFFLINE` if none is left |
| No eligible node / a node with no size policy | — | 422 `MODEL_NOT_ELIGIBLE` / 503 `SIZE_POLICY_MISSING`, in the order of REQ-32, with every node's verdict; never sent to a node outside the rules |
| Some nodes unreachable in a merged view | — | Partial result, in Ollama's shape, flagged only by `X-Seriatim-Partial`; 503 `FLEET_UNAVAILABLE` if none answered |
| Admin state lost or unreadable at startup | Node starts offline in a new epoch, `ERROR` logged; an explicit `online` recovers it (REQ-19a) | Node out of routing until a status read shows it online |
| A pre-admission refusal (offline, exposure, starting, `num_ctx` limit) | 503 or 422 with `X-Seriatim-Gate: refused`; body not read (except for the `num_ctx` check); Ollama not contacted | The next eligible candidate is tried (REQ-37) |
| A slot leaked through a bug | Health degraded, and status shows the holder's age; never force-freed (REQ-11) | Node unhealthy |

Scripts follow the same rule. Every native command's exit code is checked, and any failure
makes the script exit non-zero. In PowerShell, a `try`/`catch` around a native command never
fires, so it does not count as a check.

## 6. Security

### 6.1 Ollama is reachable only through the sidecar

**Scope of the guarantee.** The one-at-a-time guarantee covers every request that reaches
Ollama through the sidecar: from the network, from the gateway, and from Seriatim's own
maintenance scripts, which use the sidecar's admin routes (REQ-54). A process running
locally on the node can still connect to `127.0.0.1:11435` directly. Local users are trusted
by assumption, and the guarantee says so explicitly (ADR-001 §7, T1).

Four independent layers protect the bind:
1. **Bind.** Ollama runs with `OLLAMA_HOST=127.0.0.1:11435`. The sidecar refuses a
   non-loopback upstream (REQ-1).
2. **Firewall.** Inbound traffic is allowed to port 11434 (the sidecar) only. There is no rule
   for 11435.
3. **Deploy check (REQ-53).** It runs after install, after every model update by
   `update-models`, after every Ollama upgrade, and weekly. The weekly run covers model
   updates the gateway runs (REQ-71).
4. **Runtime exposure check (REQ-19).** It fails closed: no gated request is admitted until
   the check passes.

### 6.1a The admin switch

The offline switch (REQ-19a, REQ-42a) can take a node out of service, so it needs a key
of its own scope, and every change is logged with the key id. On the sidecar the switch
needs `control` (#131), which an `admin` key also has; on the gateway it needs `admin`
until S8 (#44). A `control` key can do nothing else but read status, so the GPU-sharing
program that holds one can take its node out of service and nothing more; a holder of an
admin key can already delete models, so for it the switch adds no new class of power.
An offline node still serves the read-only routes, so taking it offline hides nothing from
the operator. It also accepts admin pulls (REQ-19a), so its models can be updated while it
is out of service.

The gateway's model rollout (REQ-71, deferred) drives the switch and the pulls from the
gateway. It uses only these existing routes, and the sidecar has **no route that starts a
process**: no remote caller can make a node run a script. Starting a rollout needs an admin
key that the gateway's allow list names, and the list is empty by default.

### 6.2 Key handling

- **Generation (S2).** `seriatim-node keygen --id <client> --scope infer|control|admin` prints a new
  256-bit random key once, with the config line (`id`, `scope`, `sha256`). The key itself is
  never written to disk.
- **On nodes.** Only SHA-256 hashes are stored. Plain SHA-256 is enough for 256-bit random
  keys, which are not passwords.
- **On the gateway.**
  - It must send each node's keys, so it holds them in plain text in a config file or the
    environment. The file must be readable only by the service account: an ACL on Windows,
    mode 0600 elsewhere.
  - Client keys are stored as hashes.
- **Rotation and revocation.** Several keys can be valid at once. To rotate one, add the new
  hash, move the client over, then remove the old hash. That takes a configuration reload on
  the gateway (REQ-45) and a restart on a node. A key's id appears in
  logs; the key itself never does.
- **Transport.** Plain HTTP on a trusted LAN by default, which is a residual risk (ADR-001 §8).
  TLS is optional (REQ-27).
  - **Active attackers are out of scope while TLS is off.** Someone who can read or change
    LAN traffic can steal keys. They can also forge a node's admission 429, so that the
    gateway runs a request twice.
  - **Where the LAN is not trusted,** TLS between the gateway and the nodes is required.
- **In the repository.**
  - gitleaks runs in the pre-commit hook and in CI (workflow `secret-scan`, check `gitleaks`).
    From S2 its configuration adds a rule for the sidecar's key prefix, so a committed key is
    caught (TD-slice-2 §7; ruling S2-R7).
  - A private list of terms that must never appear (host names and personal names) is kept as
    a CI secret and checked in CI (REQ-63). The check never runs code from a pull request,
    and never prints a matched term.

## 7. Deployment, compatibility and upgrade

### 7.1 Compatibility with existing clients (ruling Q7)

**Kept wire-compatible:**
- `Authorization: Bearer <key>`;
- on a 429, the `Retry-After` header and the body field `retry_after`;
- the envelope fields `error`, `error_code` and `retryable`, and the code `GPU_BUSY`;
- 401 and 403 as fatal, non-retryable errors;
- 503 with `error_code: GPU_OFFLINE` and `retryable: false` as fail-fast. Revision 5 keeps
  that: it has no `Retry-After`. The fleet-wide case is the new `FLEET_UNAVAILABLE`, which
  falls under the next line;
- other 502 and 503 responses as retryable with backoff.

**Optional response headers** (clients already treat their absence as a default):

| header | sent by Seriatim |
|---|---|
| `X-Resolved-Model` | the gateway: the model the request named |
| `X-Model-Digest` | the gateway: from its discovery cache, when known |
| `X-Execution-Device` | always `gpu` (there is no CPU lane) |
| `X-Rerouted-From`, `X-Reroute-Reason` | the gateway, after spill-over (REQ-36) |
| `X-Context-Clamped` | **never**, because nothing is clamped |

**Changed, and documented for clients:**
- **No `X-API-Key`.** Send the Bearer header only.
- **`device: "cpu"` no longer selects a CPU lane.** The field is passed to Ollama unchanged,
  which ignores it, and the request is gated like any other.
- **`auto:*` model aliases are gone.** Use `/models/select`.
- **Clamping is gone.** An over-limit `num_ctx` is rejected (422) instead.
- **`/models` and `/status` are replaced** by `/api/tags` (merged, in Ollama's shape),
  `/seriatim/models` and `/seriatim/nodes`.
- **No Seriatim fields in standard bodies.** The `/api/*` and `/v1/*` responses are exactly
  Ollama's (REQ-38). Per-node detail is on `/seriatim/*`.
- **`X-GPU-Status` is not sent.** No existing client reads it.

### 7.2 Scripts

Every script reads its configuration from a config file beside it, holds no host names in the
repository, is idempotent, logs with timestamps, and exits non-zero on any failure.

- **REQ-53. Local-only check** (`deploy/<os>/check-local-only`). It checks all of these:
  - Ollama's port (the one `SERIATIM_NODE_OLLAMA_URL` names, 11435 by default) listens on
    loopback only;
  - port 11434 belongs to the sidecar process, and exactly one sidecar process is running;
  - Ollama's own auto-start (the tray app or login item) is disabled;
  - the Ollama service environment sets `OLLAMA_HOST` and `OLLAMA_NUM_PARALLEL=1`;
  - the sidecar's copies of the Ollama settings it reports (REQ-16) equal the Ollama
    service's own: `OLLAMA_CONTEXT_LENGTH`, `OLLAMA_KV_CACHE_TYPE`, `OLLAMA_FLASH_ATTENTION`,
    `CUDA_VISIBLE_DEVICES` and `CUDA_DEVICE_ORDER` (`SERIATIM_NODE_CUDA_DEVICE_ORDER`,
    TD-slice-4b Q11). Each must be either unset on both sides or equal;
  - when `CUDA_VISIBLE_DEVICES` uses indices, the Ollama service sets
    `CUDA_DEVICE_ORDER=PCI_BUS_ID`;
  - the sidecar's `SERIATIM_NODE_OLLAMA_SERVICE` names the installed Ollama service (on
    macOS, its launchd label), so the capacity probe reads the right process tree (REQ-16;
    TD-slice-4b Q8). S5 and S6 build this check;
  - the firewall has no rule that admits Ollama's port;
  - on macOS, the packet filter's effective policy admits the sidecar's port from loopback and
    the gateway only, the guard that keeps it is loaded, and the sidecar's allowed peers
    (REQ-15a) are the gateway's addresses (TD-slice-6 §4.1, §7);
  - on Windows, the only rule that admits 11434 is the installer's gateway-only rule, and the
    interface that routes to the gateway is on the profile that rule applies to; every
    firewall profile is on, blocks inbound by default and excludes no non-loopback interface
    (TD-slice-5 §6);
  - when the sidecar runs in a container with `SERIATIM_NODE_METRICS_TEXTFILE_DIR` set, that
    directory is a bind mount of the directory the host's exporter reads (REQ-67). S5 and S6
    build this check.

  - **When it runs:** after install, after every model update by `update-models` (REQ-54),
    after every Ollama upgrade, and weekly (REQ-55).
  - **Model updates the gateway runs** (REQ-71) are covered by the weekly run, not by a run
    after each update. A pull changes none of what this check verifies (bindings, service
    settings, the firewall), and the gateway cannot run the check remotely: the sidecar has
    **no route that starts a process**, and none may be added to run this check or
    `update-models` (a maintainer ruling on #93).

  It is tested with Pester (Windows) and bats (macOS), with system commands stubbed.
- **REQ-54. Model update** (`deploy/<os>/update-models`).
  - It pulls models **through the sidecar's admin route** (`POST /api/pull` with the node's
    admin key, from the local config), never through 11435 directly.
  - **It reads the whole progress stream** for each pull. A pull counts as successful only if
    the HTTP status is 200, no record contains `error`, and the last record is
    `{"status":"success"}`. Ollama can report an error inside an HTTP 200 stream, so the
    status alone proves nothing.
  - **It does both through the shared pull-and-verify implementation** (REQ-54a), never
    with its own stream parsing.
  - It prints one line per model, and exits non-zero if any pull failed.
  - It then runs the local-only check.
- **REQ-54a. One pull-and-verify implementation** (a maintainer ruling on #93).
  - **One implementation, two callers.** Pulling a model through a sidecar and verifying it
    is implemented once, in Python, and used by both `update-models` (REQ-54) and the
    gateway's model rollout (REQ-71). Neither has a second copy of the stream rule, and
    `update-models` on every OS calls this implementation rather than reading the stream
    in PowerShell or shell.
  - **What it does,** for one sidecar URL, that node's admin key and one model:
    1. sends `POST /api/pull` to the sidecar, never to Ollama's port;
    2. reads the whole progress stream and applies REQ-54's rule: HTTP 200, no record with
       `error`, and a last record of `{"status":"success"}`. A record that isn't valid JSON
       fails the pull;
    3. hands each progress record to its caller as it arrives, so the caller can report
       progress (REQ-71 keeps only the latest);
    4. bounds the pull by a total timeout and a stall timeout, either of which fails it;
    5. reads the sidecar's `/api/tags` and confirms the model is listed.

    It returns success, or a failure with a reason that names the step that failed. It
    never treats a timeout, a broken stream or an unparseable answer as success (G5).
  - **One test suite** covers it, for both callers: a 200 stream with an `error` record, a
    non-200 status, a stream that ends without `success`, a `success` that isn't last, an
    invalid record, a stall, an overrun, and a model missing from `/api/tags`.
  - **Where it lives** (a module both packages depend on) is fixed in the TD of the first
    slice that needs it: S5 for `update-models`, or the rollout's slice if that comes first.
- **REQ-55. Weekly maintenance.**
  - It runs the model update, the local-only check and log rotation, and writes a summary.
  - Its local-only check also covers every model update the gateway ran since the last
    weekly run (REQ-53, REQ-71).
  - It does **not** update Seriatim (ruling Q10). Seriatim changes only through a verified
    release (§7.6, §7.7), or, until the follower has passed PPE on that host, the interim
    deployment (§7.8).
- **REQ-56. Ollama upgrades.** These steps run in order, and a failure stops the sequence:
  1. In the PPE, capture fixtures and the route probe with the new Ollama version.
  2. Run the contract, allowlist and behaviour tests against them, in CI.
  3. Upgrade one node.
  4. Run the local-only check.
  5. Send a smoke request through the gateway.
  6. Upgrade the other nodes.

  Supported Ollama versions are listed in `README.md`; the first is 0.40.16. The PPE job
  verifies only the current pin in `ppe/compose.yaml`; each earlier version was verified
  while it was pinned.

  The gateway's model rollout (REQ-71) never upgrades Ollama; upgrades follow these steps
  only.

### 7.3 Windows (GPU node)

- **REQ-57.** `deploy/windows/install.ps1` does the following:
  - creates the state directory `%ProgramData%\seriatim\state`, with an ACL for the
    sidecar's service account and Administrators only, and runs `seriatim-node init-state`
    (REQ-19a). It creates the lock directory `%ProgramData%\seriatim\run` the same way
    (REQ-12b), under a root that only administrators can write;
  - if `windows_exporter` is installed with its textfile collector, reads its directory from
    the service's `--collector.textfile.directories`, sets
    `SERIATIM_NODE_METRICS_TEXTFILE_DIR`, and grants the sidecar's service account modify
    rights on that directory (REQ-67). It never changes the exporter;
  - requires Python 3.12+ installed for all users (it stops and names the `winget` command if
    there is none), and installs a release, verified as REQ-68a requires, into a venv under
    `%ProgramFiles%\seriatim`;
  - puts the config in `%ProgramData%\seriatim\`, with an ACL for the service account and
    Administrators;
  - registers two services with WinSW: `seriatim-ollama` (`ollama serve`, with `OLLAMA_HOST`,
    `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MODELS`, and `OLLAMA_MAX_LOADED_MODELS`,
    `OLLAMA_KEEP_ALIVE` and `OLLAMA_MAX_QUEUE` set explicitly) and `seriatim-node`, which
    depends on it. Both run as their own virtual service accounts, and run a copy of Ollama
    that only administrators can change;
  - disables the Ollama tray app's auto-start;
  - adds a firewall rule for inbound TCP 11434 on the Private profile, from the gateway's
    address only (#195), and disables other inbound allow rules that reach 11434 or Ollama's
    port. It never starts the sidecar before that restriction holds, and going back disables
    and stops the sidecar before widening it. It refuses when a firewall profile excludes a
    non-loopback interface;
  - runs only from a checkout under `%ProgramFiles%` that administrators alone can write, and
    stages the scripts SYSTEM runs from the verified commit (TD-slice-5 §2, §4);
  - runs the local-only check;
  - on any failure after it starts changing what serves, undoes its changes, so the node
    serves as it did before; `-Rollback` does the same later (TD-slice-5 §5). Going back to
    an earlier version of an installed node keeps the tray app and the other rules disabled.

  The weekly task runs from Task Scheduler. To upgrade Seriatim, Ollama's copy or both, run
  `install.ps1` again: it stages beside the running version, switches the services, runs the
  local-only check and goes back on a failure (TD-slice-5 §4). There is no manual procedure.

### 7.4 macOS (Apple Silicon node)

- **REQ-58.** `deploy/macos/install.sh` does the following:
  - if `node_exporter` runs with `--collector.textfile.directory` (it has no default on
    macOS), sets `SERIATIM_NODE_METRICS_TEXTFILE_DIR` to that directory (REQ-67). It never
    changes the exporter;
  - installs a release, verified as REQ-68a requires, into a venv under `/usr/local/seriatim`;
  - puts the config in `/usr/local/etc/seriatim/` (mode 0600);
  - runs the sidecar's LaunchDaemon as a dedicated service account (`UserName` in the
    plist), not as root;
  - creates `/Library/Application Support/seriatim/run` and `.../state` owned by that
    account (mode 0700), with every parent owned by `root:wheel`, then runs
    `seriatim-node init-state` as that account (REQ-12b, REQ-19a);
  - adds launchd plists `org.seriatim.ollama` and `org.seriatim.node`, with `KeepAlive`. Each
    runs as its own dedicated account, and Ollama runs a copy that only root can change. The
    Ollama plist sets the same variables explicitly as REQ-57's service;
  - removes the Ollama.app login item, by archiving the app and removing it from `Applications`, and disables
    other auto-starts of Ollama;
  - adds an application-firewall rule, and packet-filter rules that admit 11434 from loopback
    and the gateway's address only (#195) and block Ollama's port on every interface but
    loopback. A root LaunchDaemon, `org.seriatim.guard`, keeps them loaded and is the only
    thing that starts the sidecar, so it never starts before they hold, and stops it when it
    finds that they no longer do (TD-slice-6 §4). The sidecar also checks the source itself
    (REQ-15a);
  - refuses to cut over a node whose daemon-run Ollama doesn't use the GPU, where there is a
    local model to test it with (TD-slice-6 §6). The node is not added to the gateway until
    Metal has been proved with no one logged in (TD-slice-6 §11);
  - runs the local-only check;
  - on any failure after it starts changing what serves, undoes its changes, so the node
    serves as it did before; `--rollback` does the same later (TD-slice-6 §5).

  Slice S6 tests whether Metal works under a LaunchDaemon, and records the result. The weekly
  job uses `StartCalendarInterval`.

### 7.5 Gateway host

- **REQ-59.** The gateway ships an OCI image and an example systemd unit. The deployment
  refuses a metrics directory mount that the host's exporter can't see (REQ-67). Its config lists
  each node's id, URL, keys and priority, its optional size policy (`max_params_b` or
  `capacity`), the per-model eligible-nodes lists, and `size_overrides` (REQ-44), and
  is reloaded live (REQ-45). Examples use placeholders only, such as `node-a.example`, and
  show fleets of more than one shape.

### 7.6 Releases (slices S0a, S10 and S12)

- **REQ-68. Release workflow.** `.github/workflows/release.yml` is the only way a release is
  made. It runs on CI only; nothing is published from a laptop.
  - **Tags from `main` only.** It runs on a pushed `v*` tag, and refuses, failing closed, any
    tag whose commit is not reachable from `main`, and any tag not named exactly `vX.Y.Z` or
    `vX.Y.Z-rc.N` (ASCII digits, no leading zeros, `N` from 1). These checks, and the
    version checks below, run in a build job with read permission only, before anything is
    published (`tools/ci/release_checks.py`).
  - **The version is set before tagging.** The package version is the static `__version__`
    in `node/seriatim_node/__init__.py`, bumped by a normal pull request before the tag is
    pushed. The build fails unless it, and the built wheel's and sdist's names and metadata,
    are the tag's version: `X.Y.Z`, or the PEP 440 form `X.Y.ZrcN` for an rc. Nothing is
    rewritten at build time. The build also fails unless the checkout's `HEAD` is the commit
    the tag names, and unless both archives' metadata name the distribution `seriatim-node`.
  - **What it builds:** the sdist and wheels, and from S10 the gateway container image.
  - **The build backend is hash-pinned.** `uv build` runs with `--build-constraints
    node/build-constraints.txt --require-hashes`, so the build backend and each of its
    dependencies is installed only from a file whose SHA-256 that committed file lists. The
    file is compiled from `node/build-constraints.in` by `uv pip compile --generate-hashes`,
    with the exact command recorded in its header. Before building, the build job checks
    that the file pins every `[build-system]` requirement in `node/pyproject.toml` at its
    exact version (`tools/ci/release_checks.py build-constraints`), so a backend bump without
    a recompiled file fails. CI runs the same check and the same build on every pull request.
  - **The lock matches the manifests.** Before building, the build job runs `uv lock
    --check --offline`, which fails if `uv.lock` no longer matches the `pyproject.toml`
    manifests, so a release declares the dependency set CI tested and audited (#252).
    Offline, a stale lock fails without uv fetching an unpinned build backend to read the
    package's metadata.
  - **What it publishes:** a GitHub Release with a SHA-256 checksum for every asset, and a
    build-provenance attestation (`actions/attest-build-provenance`) for each. The image
    goes to GHCR, and deployers refer to it **by digest**, never by tag.
  - **Two channels, one workflow:**
    - **pre-release:** `vX.Y.Z-rc.N`, published as a GitHub pre-release, for PPE and testing;
    - **release:** `vX.Y.Z`, a full release, for production.

    The same commit can be tagged rc first, then released.
  - **Who may publish.**
    - **Tags:** only the maintainer may create a `v*` tag, and **no one** may move or delete
      one, so a tag names one commit forever. The repository's immutable-releases setting
      also stops a published release's assets from being replaced (§7.9).
    - **Credentials:** only `release.yml`'s publish job holds write permissions
      (`contents: write`, `id-token: write`, `attestations: write`, and from S10, for the
      image, `packages: write`; until then it doesn't have it), and
      it runs in the `release` environment, which the maintainer must approve and which
      accepts only `v*` tags. That approval applies to every `v*` tag, rc included. Every
      other workflow has no write permission to contents or packages, except the
      `ppe-mirror` workflow's `mirror` job, with `packages: write` (#333), which chooses to write only the PPE mirror packages
      `ollama`, `netshoot` and `python`, byte-identical copies of the allowlisted Docker Hub
      images pinned by digest in `ppe/upstream/compose.yaml` (§7.9); its token can write
      any package that grants this repository access (below). No personal token
      publishes anything.
    - **What enforces this, and what doesn't.** A workflow's `permissions:` and its job's
      `if:` are not a boundary on their own: GitHub runs the workflow file of the branch it is
      pushed to or dispatched on, and any branch's workflow may ask for `contents: write` or
      `packages: write`. `ppe-mirror`'s "runs only from `main`" condition only stops a
      mistaken dispatch from another branch. What is enforced: only accounts with write
      access to this repository (the maintainer and the repository's own apps) can push a
      branch, and only those with Actions write can dispatch a workflow; a pull request from a fork gets a read-only token; `main`
      and `v*` tags change only through their rulesets; and the `release` environment's
      approval gates its secrets and deployment. GHCR grants package access to a
      repository, not to a job or a workflow (#334 F12): any job in this repository whose
      token has `packages: write` can write every package that grants this repository
      Actions write access (a package this repository's token first pushed gets that grant),
      and can create a new package in the organization. So `ppe-mirror`'s `mirror` job could
      write the `release` image package once S10 grants this repository access to it; the
      planner's allowlist limits only what that workflow chooses to write, not what its token
      can. Likewise an account with write access could, from its own branch, write the mirror
      packages, the `release` package or a new package without review. A release image
      written that way carries no attestation from `release.yml` at its tag, so installers
      and the follower refuse it (REQ-68a, ADR-001 T18), but a tag in the package can still
      be moved. The maintainer accepts that risk (#334); narrowing it, for example by
      publishing with a credential other than the repository's Actions token, is future
      design work, because GHCR documents publishing from Actions only with `GITHUB_TOKEN`
      or a personal access token.
    - **Publishing order,** because immutable releases can't take assets once published:
      `release.yml` first checks that the downloaded assets are exactly the files
      `SHA256SUMS` lists plus `SHA256SUMS` itself, that each listed file matches its
      checksum, and that `SHA256SUMS` is present alongside them (an unlisted file stops
      the job before anything is attested or uploaded). It then attests every
      asset and the checksum list, creates the release as a
      draft, uploads them, and only then publishes it (as a pre-release for an rc), then
      checks that it is published on the right channel with every asset. If a step fails
      after the draft exists, the run stops there; the maintainer deletes the draft and
      re-runs it.
- **REQ-68a. Installers verify before installing.** The install scripts (REQ-57, REQ-58),
  the gateway deployment and the follower (REQ-69) install a release only after all of
  these hold, for the **exact tag they expect**. Any failure is a hard stop.
  - **The tag's commit.** The expected tag `vX.Y.Z[-rc.N]` is resolved to its commit in
    this repository. Tags are immutable (REQ-68), so that commit is fixed.
  - **The checksum:** each asset's SHA-256 matches the release's checksum list.
  - **The attestation, bound to tag, commit and digest:** `gh attestation verify` on each
    asset, and on the image as `oci://ghcr.io/…@sha256:<digest>`, with:
    - `--repo` this repository;
    - `--signer-workflow` this repository's `.github/workflows/release.yml`;
    - `--source-ref refs/tags/<expected tag>`;
    - `--source-digest <that commit>`;
    - `--deny-self-hosted-runners`.

    An older release, or an rc, therefore can't pass as a newer or full release, even
    though the same workflow built it.
  - **The version inside matches the tag.** For tag `vX.Y.Z` the package's own version is
    `X.Y.Z`; for `vX.Y.Z-rc.N` it is the PEP 440 form `X.Y.ZrcN`. The image's
    `org.opencontainers.image.version` label is the tag without its leading `v` (`X.Y.Z` or
    `X.Y.Z-rc.N`).
  - **The channel:** the release channel accepts only `vX.Y.Z` tags of full releases,
    never an rc or a release marked as a pre-release.
### 7.7 The release follower (a slice right after S12)

Releases are the only thing that will deploy. This replaces the deploy-branch design of
revision 2, and with it both revision-2 blocking findings: the follower needs no promotion App
and no ruleset bypass. (The interim deployment, §7.8, uses an App only to open pull requests,
with no bypass and no push to `ppe` or `prod`.)

- **REQ-69. The follower.** A generic, config-driven host agent in `deploy/`. Its config
  sets the channel, the install path or image, the service name and the health URL. No host
  appears in the repository. It:
  - polls GitHub Releases for its channel;
  - verifies each candidate exactly as REQ-68a requires;
  - installs side by side: a new venv, or the image by digest;
  - runs the health and local-only checks, then switches;
  - **rolls back automatically** to the last-good version if a check fails;
  - logs and reports the version, tag, commit and digest it runs, in status and in
    metrics.

  It covers both the sidecar (Windows and macOS services) and the gateway container.
  - **Channels and their order.**
    - **Pre-release** accepts `vX.Y.Z-rc.N` and `vX.Y.Z`; **release** accepts only `vX.Y.Z`
      (REQ-68a).
    - Versions are ordered as semantic versions, an rc before its release. The follower
      installs only a version **newer** than its last-good one.
  - **Durable record.** In its own state directory (owned like REQ-19a's, written
    atomically and durably), the follower keeps:
    - the current and last-good versions, each with tag, commit and artifact digests;
    - the held versions;
    - the pin, if any.

    A missing or unreadable record fails safe: the follower keeps running whatever is
    installed, installs nothing, and reports the error until an operator repairs it.
  - **Anti-downgrade.** A version older than the last-good one is refused, even if it
    verifies, unless the operator **pins** it in the host's local follower config, by tag
    and digest. A pin is never read from GitHub or from any release.
  - **Cached, verified rollback.** The last-good version's artifacts stay on disk, with
    their digests in the record. Rollback re-checks those digests and needs no network.
  - **Held versions.** A version that failed its checks is held in the record and never
    retried, until the operator clears the hold. A newer version is still considered.
  - **Rollback that fails** leaves an explicit `rollback_failed` state, reported in status
    and metrics, and the follower then does nothing more until an operator acts.
  - **GitHub unavailable** (an outage, a rate limit, or an attestation lookup that fails):
    the follower keeps running the current version, retries with backoff up to once an
    hour, reports the condition, and never installs anything it could not fully verify.
  - **PPE follows the pre-release channel,** with the same follower, so every rc exercises
    the code path production uses before any full release exists. Production follows the
    release channel.
  - **Promotion is a human action.** The maintainer publishes `vX.Y.Z` only after the
    matching rc has passed PPE.
  - **Carried over from the old deferred list:** one captured version used throughout,
    with immutable artifacts and frozen dependencies; and honest wording for a multi-node
    rollout, which is best effort, one node at a time, not coordinated.
  - **Still an open problem:** an automated check, before a full release is allowed, that
    the rc passed PPE. It needs a check whose source can be authenticated (the revision-2
    provenance finding), so it is not designed here.
  - **Order:** S12 publishes the first rc (`v0.1.0-rc.1`) → the follower slice lands and the
    PPE host's follower installs that rc → the maintainer publishes `v0.1.0` → production
    follows it. So `v0.1.0` itself closes the follower slice, not S12.

  Threats: ADR-001 T18 to T20.

### 7.8 Interim deployment, until the follower has passed PPE

Until the release follower has passed PPE on a host, that host deploys the way the
maintainer's existing services do: by following a `ppe` or a `prod` branch, through a
GitHub Actions self-hosted runner. This lets the gateway and sidecars run on real hosts long
before S12. It is temporary.

- **REQ-70. Interim deployment.**
  - **Promotion is a pull request the maintainer approves.** Nobody pushes `ppe` or `prod`
    directly, and no App may bypass their ruleset. GitHub merges pull requests with a merge
    commit (it can't fast-forward), so each promotion adds one merge commit.
  - **The flow, with the maintainer as the gate:**
    1. a branch is deployed to `ppe` for testing;
    2. it is merged to `main`, through the usual review;
    3. `main` is deployed to `ppe`;
    4. a smoke test runs on PPE;
    5. `main` is deployed to `prod`.

    Before approving the `prod` promotion, the maintainer checks that the same `main` commit
    passed step 4; if `main` has moved since, steps 3 and 4 run again. Automating that
    check stays deferred, because it needs a PPE result whose source can be authenticated
    (§7.7).
  - **Sources:**
    - **`ppe`:** only a `promote/ppe-<sha12>` branch of this repository, made by the
      promotion builder (below) from any branch of this repository. **Never a fork.**
    - **`prod`:** **only `main`**, as a plain pull request. `prod` only ever merges `main`
      commits, so its merged tree always equals the `main` commit's.
  - **The promotion builder** (`deploy/promote-ppe.py`, a stdlib Python script using the
    REST API). It exists because a merge into `ppe` would otherwise keep an abandoned
    branch's changes, after which the tree check below fails forever, and the ruleset
    forbids any reset.
    - **What it does,** given a source branch:
      1. reads the source head `S` and the `ppe` tip `T`, and refuses if `S`'s `.github/`
         differs from `main`'s;
      2. creates a commit `P` whose tree is **exactly `S`'s tree**, with `T` as its first
         parent and `S` as its second (`git commit-tree S^{tree} -p T -p S`, done through
         the git-data API);
      3. pushes `promote/ppe-<first 12 hex of S>` at `P`;
      4. opens the pull request into `ppe`, naming `S` and the source branch.
      - **Repeated promotions.** If `promote/ppe-<sha12>` already exists, with an open pull
        request whose commit still has the current `ppe` tip as its first parent, the
        builder reports that pull request and stops. Otherwise it rebuilds the branch on the
        current `ppe` tip, force-updates it (only the App may), and reuses or opens the pull
        request. So promoting A, then B, then A again works.
      - **Its HTTP client** sends the token only to `GITHUB_API_URL` (https only) and
        **refuses every redirect**, because urllib's default handler copies the
        `Authorization` header to any redirect target, of any origin or scheme (#249). The
        workflows that call the API with a token (`deploy.yml`, `promotion-source.yml`) fail
        at once on a redirect, without retrying. A 301, 302, 303, 307 or 308 counts as a
        redirect whether or not it carries a `Location`. A redirect, an HTTP error, a
        transport failure (DNS, timeout, reset), or a response that is empty, isn't JSON or
        is nested past the decoder's limit ends the builder with exit 1 and one line naming
        the request. A promotion ref counts as absent only on an HTTP 404 status, never from
        the error's text. Upstream text in that
        line (an error body, a transport reason) has the token replaced by `[redacted]`
        before its line breaks are collapsed and it is cut to 300 characters. Each response
        must be the JSON type its operation reads (an object, or an array for the open pull
        request search), and a wrong type names the request. Every lookup is checked before
        the builder writes anything: the source commit and tree, the ppe tip, both
        `.github` trees, an existing promotion ref and its parents are each a 40-hex-digit
        SHA, and each pull request in the search has a usable `https` `html_url` (one with
        a host, any port from 1 to 65535, and no space or control character). Each write's
        response is checked when it arrives (the new commit's SHA, the ref write reporting
        that commit, the new pull request's usable `https` `html_url`), and a bad one names
        the write, which has already been applied. Any of these ends it with exit 1 and a
        one-line error.
        A `GH_TOKEN` that is not all visible ASCII (a space, control or non-ASCII
        character) is refused with exit 2 before any request. Neither ever prints a
        traceback or the token.

      While `T` is still the `ppe` tip, `T` is the merge base, so the merge's tree equals
      `S`'s tree. If `ppe` has moved, the promotion is out of date: the ruleset blocks its
      merge, `promotion-source` refuses it, and the builder rebuilds it on the new tip.
    - **Who runs it, as whom.** The dev session runs it locally at the maintainer's request,
      with a short-lived `seriatim-worker` App token from the environment (`GH_TOKEN`). No
      App key sits in Actions secrets.
      - It can't use a workflow's `GITHUB_TOKEN`: branches and pull requests made with it
        trigger no workflows, so `promotion-source` would never run and its required check
        would block the merge.
      - The bot opens the pull request, so the maintainer, who must approve it, is never
        its author.
      - ADR-001 D16 records the choice, and T21 its threat.
  - **The `promotion-source` check** (`.github/workflows/promotion-source.yml`) is required
    on both branches.
    - **How it runs:** on `pull_request_target`, with `permissions: contents: read` and no
      checkout, so it never runs code from the pull request. It reads only the event and
      the REST API.
      - It must be `pull_request_target`: under `pull_request` the workflow file would come
        from the pull request, which could edit it to pass.
      - GitHub runs a `pull_request_target` workflow from the default branch. **`main` stays
        the default branch,** a protected invariant (§7.9). The check fails if the event
        reports another default branch.
    - **What it refuses:**
      - **any base:** a head repository other than this repository;
      - **`prod`:** a head branch other than `main`;
      - **`ppe`:**
        - a head branch not named `promote/ppe-<sha12>`;
        - a head commit that is not a two-parent commit whose tree equals its second
          parent's, with that second parent's first 12 hex characters in the branch name,
          and whose first parent is the **current `ppe` tip**. Only then is the merge's tree
          exactly the source's; a promotion built on an older tip is refused and rebuilt;
        - **a tree that differs from `main`'s under `.github/`.** Workflow changes reach
          `ppe` only through `main`. It compares the `.github` subtree of the head commit with
          `main`'s, through the git-trees API.
    - **When it runs:** on `opened`, `synchronize`, `reopened` and `edited`, so a pull
      request retargeted to another base is checked again.
    - **Event values** reach it only through `if:` or `env:`, never interpolated into `run:`.
    - **Its limits, and why a counterfeit check can't help.** Binding the check to the
      GitHub Actions app keeps other integrations out, but any Actions job named
      `promotion-source` would satisfy it. A pull request's `pull_request` workflows come from
      its own tree, so a counterfeit needs a promotion tree whose `.github/` differs from
      `main`'s. That can't be built:
      - only the `seriatim-worker` App can create or update a `promote/**` branch (ruleset
        `promote-branches`, §7.9), and `ppe` accepts only those branches;
      - the builder refuses a source whose `.github/` differs from `main`'s, before it
        creates anything.

      So every workflow that can run on a `ppe` promotion pull request is one of `main`'s,
      which passed `main`'s review rules. A `prod` promotion's tree is a `main` commit's. Where
      the organisation can require a workflow by rule (an organisation-required workflow),
      that is stronger still, and §7.9 prefers it.
  - **The deploy workflow** (`.github/workflows/deploy.yml`) runs only on `push` to `ppe` or
    `prod`, which only a merged promotion can cause. It never runs on `pull_request`,
    `pull_request_target` or `workflow_run`.
    - **Scope:** `permissions: contents: read`, no repository secrets. It declares the
      environment `ppe` or `prod`, and runs on `[self-hosted, seriatim-ppe]` or
      `[self-hosted, seriatim-prod]`.
    - **It checks out the pushed SHA,** and fails closed unless all of these hold:
      - the pushed commit is still the pushed branch's current tip, as fetched when the job
        checked out (read by exact ref, so a missing tracking ref fails closed). An older
        promotion's run, approved or re-run after a newer promotion, stops before the PPE wipe
        instead of removing the project the newer one deployed. The check is a snapshot: the
        branch can still advance while this run is active, when another promotion merges after
        the fetch. The deployment that merge triggers can't overlap this one, because
        deployments on one branch never run at the same time. The
        group queues its runs (`queue: max`, up to 100 pending) instead of keeping only one, so a
        run still waiting is not replaced when a further one enters. A rerun of an older
        promotion keeps its original ref and SHA; it waits its turn and then fails this check,
        and the newer promotion's run still deploys (#444) (#251);
      - the pushed commit `M` is a merge commit whose first parent is the branch's previous
        tip;
      - `M`'s tree equals its second parent's tree, so the merge adds nothing of its own;
      - **the merged pull request**, looked up by its merge commit
        (`GET /repos/{repo}/commits/{sha}/pulls`), came from this repository. Its head is
        `M`'s second parent, and its **base equals the pushed branch**, so a pull request
        retargeted after its check is refused. GitHub fills that lookup asynchronously, so
        an empty answer is retried up to 6 times, 10 s apart. It needs no `pull-requests`
        permission only while the repository is public; if it ever becomes private, the
        lookup fails and the job fails closed;
      - **for `ppe`:**
        - the head branch is `promote/ppe-<sha12>`;
        - the head commit `P` has two parents; its first parent is the previous `ppe` tip
          (`M`'s first parent); its tree equals its second parent `S`'s; and `S` matches the
          branch name;
        - `M`'s `.github/` tree equals `origin/main`'s, so a promotion whose check went stale
          while `main` changed its workflows is refused;
      - **for `prod`:** the head branch is `main`, and the head commit is on `origin/main`.
    - **These checks run from the pushed tree,** so they can't defend against a
      `deploy.yml` that was itself changed. The `.github/` rule in `promotion-source`, and
      review on `main`, are what keep that file trustworthy; the runner groups pin only its
      path and ref, not its contents.
    - **It logs the deployed source commit:** `S` for `ppe`, the `main` commit for `prod`.
    - **Every `ppe` deployment is a clean wipe.** Before deploying, it tears down all of the
      PPE project's own resources: its containers, volumes, networks and state, then
      deploys from scratch, so nothing carries over between tests.
      - **Scoped strictly to the PPE project.** The runner's environment names the project
        (`SERIATIM_PPE_COMPOSE_PROJECT`, which must match `^seriatim-ppe(-[a-z0-9]+)*$`, or
        the job fails). The job removes exactly the containers, then the networks, then the
        volumes whose `com.docker.compose.project` label equals that name, and fails if any
        remain. The containers also include any whose `org.seriatim.ppe.first-init-run`
        label equals that name: the PPE's one-off first-init container has no Compose label,
        and one cut short between create and start still holds the state volume (#297).
        It never loads a Compose file for the wipe: a promoted file could name an
        unrelated volume explicitly (`name:`), and `-p` does not namespace explicit names.
      - **All PPE state lives in that project's volumes,** never in a host path, so the
        wipe needs no file deletion on the host.
      - **Never** anything else on the host, and never `docker system prune` or any other
        prune.
      - **`prod` is never wiped.**
    - **The deploy step** is a no-op until there is a service to deploy. From then on it
      installs with locked dependencies (`uv sync --locked`, which refuses a stale
      `uv.lock` (#252), or the image by digest), runs
      the health and local-only checks, rolls back to the previous deployment if they fail
      (`prod`), and logs what it runs.
    - **No hosts in the repository.** The file is generic. Host-specific values come from
      the runner's own environment.
  - **CI is unchanged.** A `prod` deployment is always a `main` commit. A `ppe` deployment of
    another branch runs only after the maintainer has approved both the pull request and
    the `ppe` environment, and only with `main`'s workflows.
  - **Retirement.** Each host leaves this mechanism as soon as the release follower has
    passed PPE on it. The follower is pull-based and needs no runner, so the runner is then
    removed.

  Threat: ADR-001 T17. The controls are in the next section.

### 7.9 Repository settings

The maintainer applies these settings; each slice's pull request says which rows it adds.

| setting | value | from |
|---|---|---|
| Ruleset `main` | pull request with 1 approval, which a new push dismisses, and not from the last pusher; an approval from the `seriatim-maintainers` team for a change under `.github/` or `tools/ci/`, or to `ci/gates.toml`; no force push, no deletion; required checks, each bound to **GitHub Actions** and named by job: `gitleaks` (workflow `secret-scan`; applied), then `ci` (S0a part 1; applied; it includes `td-test-ids` from part 1b and, from #431, `test-quality` and, from #392, `test-quality-types`, pull-request-only subchecks that a push to `main` may skip; the ruleset's contexts are unchanged), `private-terms` (S0a part 1b; applied after its canary run, #19), `security` (S0a part 2; the roll-up of `security.yml`) and `ppe` (S0b; a job in `ci.yml`, so `ci` already includes it, and also required by its own name, as §8.3 requires), each added by the PR that introduces it | now, extended per slice |
| Default branch | `main`, and it stays `main`: `pull_request_target` workflows run from it, so changing it would change which `promotion-source` runs. `promotion-source` fails if the event reports another default branch | now |
| Ruleset `deploy-branches` (targets `ppe`, `prod`; already active) | changes by pull request only, with the code owner's approval after the last push (CODEOWNERS has a catch-all `*` entry for the maintainer, so every promotion needs that approval); stale approvals dismissed; threads resolved; merge commits only; no force push, no deletion; an empty bypass list, so no App, `seriatim-worker` included, can bypass it | interim deploy |
| Rulesets `deploy-checks-ppe` and `deploy-checks-prod` | require the check `promotion-source`, bound to the **GitHub Actions** app, so no other integration can report it. **"Require branches to be up to date before merging" is on for `ppe` only** (`deploy-checks-ppe`, strict), so a promotion built on an older `ppe` tip can't merge and is rebuilt instead. `deploy-checks-prod` is not strict: every merge adds a merge commit to `prod` that `main` never has, so a strict rule would leave every later `main` → `prod` pull request behind. Where the organisation supports it, also an organisation-required workflow pinned to `promotion-source.yml` on `main`, which no branch workflow can stand in for | interim deploy |
| Ruleset `promote-branches` (targets `promote/**`) | creation, update and deletion restricted, with only the `seriatim-worker` App as bypass actor, so only the promotion builder makes promotion branches; force-push allowed for the App only, so it can rebuild one | interim deploy |
| Environments `ppe`, `prod` | the maintainer as required reviewer; deployment branches limited to `ppe` and `prod` respectively; no secrets | interim deploy |
| `seriatim-worker` App | `contents: write` and `pull-requests: write`. GitHub can't limit an App to a branch prefix, so its reach is bounded by the rulesets: it can't push `main`, `ppe`, `prod` or a `v*` tag. It is a bypass actor only on `promote-branches`, so that it alone makes promotion branches. It pushes working branches and `promote/ppe-*`, and opens pull requests. Its key never sits in Actions secrets; tokens are minted per use, outside the repository | interim deploy |
| Fork pull request workflows | "Require approval for all external contributors". It does not cover members of the repository or organisation, so it adds to the runner-group limits and does not replace them | now |
| Changes to the CI definition | the `main` ruleset requires an approval from the `seriatim-maintainers` team for a pull request that changes `.github/`, `tools/ci/` or `ci/gates.toml`. GitHub applies the rule, so a pull request can't edit it. It replaces the `ci-change-gate` workflow (#469). **Settings** (the maintainer's): the team, with the Write role; the ruleset's required reviewer for those paths, 1 approval; only the maintainer and the overseer and proxy Apps can dismiss a review; a bypass is for emergencies only. **Limits:** (a) the rule does not check the order of reviews, so the maintainer approves only after the overseer has reviewed the latest commit; (b) it covers the CI definition only: other merged code (tests, the lockfile, the build backend) also runs in CI, under the ordinary review boundary; (c) the overseer's review is not required, so the maintainer's approval alone satisfies the rule and the approval count; (d) the team is the maintainer only, so a pull request that changes these paths and that the maintainer opened or pushed last can't merge without a bypass: the worker's App opens them; (e) Dependabot's workflow updates need the team approval too, and the overseer reviews only the worker's pull requests today; (f) not tested: a merge that undoes a CI change, a rename out of a protected path, and a change list too long for GitHub to return | now |
| Threshold changes | the minimum coverage and mutation score are in `ci/gates.toml`, which the coverage step and the mutation gate read. The job `Threshold changes` (workflow `PR file checks`, `pull_request_target`, GitHub-hosted) runs `main`'s checker over `main`'s file and the pull request's, read as data, and fails a lowered or removed value until a login in `ENGSYS_THRESHOLD_APPROVERS` (**the maintainer's setting**) approves the current head. **Setting** (the maintainer's): `ci/gates.toml` is among the team rule's paths, because the values left `.github/` and `tools/ci/`. **Limits:** it is not a required check until the check cutover, so until then it only shows a failure; an approval dismissed after a passing re-run does not turn it red again | now |
| OS release (policy) | Seriatim's OS version is locked to the development host's: CI's Linux machines run the Ubuntu release that host runs, LTS releases only, with updates and point releases applied. They move when the development host moves, not before. **Met on the VM pool:** a job log of 2026-12-23 shows its image on Ubuntu 26.04, the development host's release. **Met on GitHub-hosted runners:** every hosted Linux job (`ppe`, `release.yml`, every routed job while `ENGSYS_VM_LABEL` is unset, and every routed job of another repository's pull request) names `ubuntu-26.04`, never `ubuntu-latest`, which GitHub moves; a test holds this | now |
| CI runner group (Linux CI) | one organisation runner group, `engsys-vm`, limited to this repository, with public repositories allowed. Its runners are virtual machines that each take one job and are then destroyed, at most 2 at once (other jobs wait in GitHub's queue), with a 360-minute lifetime that includes up to 10 minutes waiting for the job. The job user has passwordless `sudo` and Docker. Outbound traffic is limited to HTTP/HTTPS to public addresses and DNS to the configured resolvers. The Linux jobs of `ci` (but `ppe`), `security`, `secret-scan`, `private-terms`, `promotion-source`, `ppe-mirror` and `record-capacity` run there, on the events that trigger each workflow (`promotion-source` only for pull requests into `ppe` or `prod`; `ppe-mirror` only for a push to `main` that changes its inputs, or a dispatch from `main`): `runs-on` names the group `engsys-vm` and the label in the variable `ENGSYS_VM_LABEL`, so a runner outside the group with that label is never chosen, and is `ubuntu-26.04` while the variable is unset, so deleting it returns those jobs to GitHub-hosted runners with no code change. `ppe` stays on `ubuntu-26.04` until a run of it passes on a VM. The image is minimal, so a job installs the other tools it needs when `runner.environment` is `self-hosted`. Windows and macOS jobs and `release.yml` (REQ-68a refuses a self-hosted attestation) stay on GitHub-hosted runners; `deploy.yml` uses the deployment runners below. **Two lanes (#527):** pushes, schedules, dispatches and this repository's own pull requests use the pool; a pull request from another repository, or whose head repository is missing (a pull request event with no pull request in its payload included), runs every job on GitHub-hosted runners, `private-terms` and `promotion-source` (on `pull_request_target`, without fork approval) included. Check names are the same in both lanes, and the lane skips no job. **Limit:** a `pull_request` run uses the pull request's own workflow files, so a fork can edit a `runs-on` or add a workflow that names the pool. Routing does not stop that: the control is that an external contributor's fork runs wait for approval (the fork setting above), and the approver checks its workflow and CI paths first. A member's fork runs do not wait, so for those nothing but the fork's own routing keeps them off the pool. The `pull_request_target` workflows come from `main`, so a fork can't edit their routes. **Decided:** the runner group is not also restricted to named workflows, because that restriction needs each workflow pinned to a ref, and this repository's own pull requests run at their merge refs; reply on #527 to overrule | now |
| Self-hosted runners | one per host, labelled `seriatim-ppe` or `seriatim-prod`. **Two organisation runner groups**, each limited to this repository: the PPE group only to `thurlow-research/seriatim/.github/workflows/deploy.yml@refs/heads/ppe`, the production group only to `…/deploy.yml@refs/heads/prod`. Labels route jobs; groups authorise them. One group for both refs would let a `ppe` promotion run a job on the production runner. The groups are created once `deploy.yml` exists on those refs. Each runner: a non-administrator service account with no access to unrelated credentials or clones; ephemeral or just-in-time where practical; registered only to its group | interim deploy |
| Tag ruleset `tags-create` (`refs/tags/v*`) | restrict creations; the maintainer is the only bypass actor. A ruleset's bypass list covers all its rules, so this ruleset holds only this rule | S0a; applied |
| Tag ruleset `tags-immutable` (`refs/tags/v*`) | restrict updates and deletions, block force pushes; an **empty** bypass list, so nobody, the maintainer included, can move or delete a published tag | S0a; applied |
| Immutable releases | on, so a published release's assets and tag can't be changed | S0a; applied |
| Environment `release` | the maintainer as required reviewer; deployment limited to `v*` tags; the only environment whose job holds publish permissions (REQ-68) | S0a; applied |
| GHCR package | linked to this repository; write access only from this repository's Actions, written by the `release` job; no personal access token. GHCR's Actions access is granted to the repository, not to a job, so any job here with `packages: write` (today `ppe-mirror`'s `mirror` job, next row) can write this package too; what binds a release image to the `release` job is its attestation (REQ-68, REQ-68a) | S10 |
| GHCR packages `ollama`, `netshoot`, `python` (the PPE mirror) | written by the `ppe-mirror` workflow's `GITHUB_TOKEN` (`packages: write`, in its `mirror` job only; its `plan` job reads the file with `contents: read`): on a push to `main` that changes `ppe/upstream/compose.yaml`, `tools/ci/ppe_mirror.py` or the workflow, and on dispatch from `main`, whose `ref` input may name another ref whose upstream file is read as data only. The job's "from `main`" condition stops a mistaken dispatch; it is not a boundary, because a branch's own workflow file can ask for the same permission (REQ-68, "What enforces this"). Package write access is the repository's, not the job's: this job's token can write every package that grants this repository Actions write access, the S10 `release` package included, and the planner's allowlist limits only what the workflow chooses to write (#334 F12). It looks each allowlisted image pinned there up in the mirror by digest: only a digest the registry reports absent is pulled from Docker Hub. Absent means the manifest request's own answer, which skopeo prints as `reading manifest <tag or digest> in <name>: …`, names that reference and is `MANIFEST_UNKNOWN`, `NAME_UNKNOWN` or a 404 whose body skopeo couldn't parse; a ping, token or transport failure (`fetching manifest …`) is never absence, even one that carries a 404 (#334 F10). The absent digest is copied by digest (`skopeo copy --all --preserve-digests`) and the copy's digest checked against the pin; a digest the mirror holds is never pulled from Docker Hub again, and if its tag points elsewhere the tag is moved by a copy within the mirror. Any other lookup failure (a timeout, a 5xx, a denied login) is tried three times and then fails the run, so an unknown answer never causes a Docker Hub pull (#334 F10). The tag is a label only: the PPE pulls by digest. Runs are serialized in one queue (`queue: max`, first in, first out, up to 100 pending), so no two runs copy at once and no pending request replaces another. A digest is ready when a run whose log names the source commit (its `plan` job prints `source commit <sha>`) and lists that digest has finished green, or when `skopeo inspect docker://ghcr.io/thurlow-research/<name>@<digest>` succeeds (once the package is public, or with a login). GHCR creates the packages private; the maintainer sets each one **public**, so the `ppe` job pulls them with no login, and checks each package's Actions access. No personal access token. The packages are public (2026-12-18), and `ppe/compose.yaml` pulls every PPE image from these names, with the same digests, so the `ppe` job makes no Docker Hub pull (#333, #327); `tools/ci/ppe_mirror.py check` refuses a Docker Hub name there, and the PPE lock's image is the mirror's `python` (§8.3) | #333 |
| Dependabot | `.github/dependabot.yml`: the `uv` and `github-actions` ecosystems, and `docker-compose` (`directories: ["/ppe/upstream"]`, the image digests pinned in `ppe/upstream/compose.yaml`, the GHCR mirror's source, #333; `ppe/compose.yaml`, from S0b, pins the same digests at the mirror's names, so Dependabot doesn't watch it, and a test fails if the two files differ or `ppe/compose.yaml` names a Docker Hub image. A bump's PR is completed in three steps, and an `ollama` version bump in four: (1) the maintainer dispatches `ppe-mirror` (dispatching needs Actions write, which the worker's app does not hold) with the workflow ref `main`, which supplies the workflow and its `packages: write` token, and the `ref` input set to the exact commit SHA at the head of the Dependabot branch, never the branch name, which can move (`gh workflow run ppe-mirror.yml --ref main -f ref=<sha>`); the `ref` supplies only the upstream file to copy; (2) wait for that run to finish green, and check that its `source commit` is that SHA and its plan lists the pins the PR's `ppe/upstream/compose.yaml` now has; (3) only then the worker (or the maintainer) pushes a second commit that rewrites `ppe/compose.yaml` to those pins, so the test passes and the `ppe` job pulls the new digest from the mirror; (4) for an `ollama` version bump, that `ppe` run is still expected to fail in two required behaviour tests, by design: `test_ollama_answers_with_the_pinned_version` (the expected version) and `test_the_committed_fixtures_match_a_fresh_capture` (the committed capture). The bump is complete only when the worker (or the maintainer) commits that run's `ppe-capture` artifact as `tests/fixtures/ollama-<new version>.json`, after checking it with `tools/capture_fixtures.py compare` against the old capture and recording what changed, and moves the version and the fixture name everywhere they are read: `OLLAMA_VERSION` and `FIXTURES` in `tests/behaviour/test_ppe_s0b.py`, `tests/node/harness.py`, `tests/node/test_gate.py`, the `ppe` job in `.github/workflows/ci.yml` (the capture path, the `ppe-capture` upload and the models cache key), README's supported versions, §8's fixture name and TD-slice-1's S0b row. The old capture is deleted, and a capture too large for `pr-size` goes in its own PR first, unread, as #185 and #198 did. Neither test is skipped, loosened or made optional to get the bump green; a `ppe` that still fails after step 4 is a compatibility finding about the new Ollama, not a step to skip. A digest-only bump (the same version) needs no step 4. If the branch's upstream pins change after step 1 (a Dependabot rebase or a new version), steps 1 and 2 are repeated for the new SHA before step 3. If `ppe` fails because a digest is missing from the mirror, the fix is to finish steps 1 and 2 and then re-run `ppe`. Both files are limited to the compose subset `tools/ci/ppe_mirror.py` can verify: top-level `name`, `services`, `volumes` and `networks` only, and no `include`, `extends` or YAML merge key (`<<`), so each file's images are exactly its services' `image` values, and YAML nested no more than 64 levels deep as written, counting the root mapping and the innermost scalar (deeper nesting, even in an `x-` extension, is refused with an error rather than read, #334 F14; an alias use counts as one level where it is written, and the anchored subtree it refers to is counted only where that subtree is written, not again at each use, so a value built through aliases may be deeper and is still read, and one deep enough to exhaust Python's stack while it is built is refused with the same error, #336); the `python` image's minor and major bumps are ignored, because it tracks `UV_PYTHON` and a new Python is a migration across CI, the release and the PPE, #112), each in one weekly grouped PR; never auto-merged (no auto-merge is enabled on Dependabot PRs; they pass the same checks and review as any PR). It doesn't watch the Pester package that `ci.yml` pins for `td-test-ids`'s third report (`PESTER_VERSION`, `PESTER_SHA256`; REQ-63), nor the bats-core commit it pins for the fourth (`BATS_COMMIT`): those pins are moved by hand, as is the Windows installer's WinSW pin (`deploy/windows/winsw.sha256`). A `uv` bump that changes a sidecar dependency also needs `deploy/windows/requirements.txt` exported again (TD-slice-5 §1), or its test (WI9) fails | S0a part 2 |
| Auto-merge, delete branch on merge | on | now |

## 8. Test plan

**Checks are executed, not attested.** CI on GitHub Actions is the authority for tests,
coverage, mutation, the PPE behaviour tests and secret scanning. Every one of them is a
required check on `main`. Local runs are pre-checks only. A PR quotes CI results or pasted
command output, and never just says "tests pass".

### 8.1 Unit and component tests

- **REQ-60. Coverage and platforms.**
  - pytest on `ubuntu-26.04`, with two coverage gates for each package, checked by a named
    step of the `test-linux` job after the tests. The minimum is `coverage` in `ci/gates.toml`,
    today 80 (§7.9 guards it). Both gates read the committed file:
    - **≥ 80 %** (today) combined coverage (`percent_covered` from `coverage json`, measured with `--cov-branch`);
    - **≥ 80 %** (today) branch coverage on its own, checked separately from `coverage json`.
  - The unit and component suites also run on `windows-latest` and `macos-latest`.
  - **Test-scenario IDs are part of the test contract.** Each slice's TD lists its test
    scenarios by ID (`C1`, `HL4`, `K-OAS1`: the first column of its test tables). A test
    names the IDs it proves with `@pytest.mark.td("<ID>", ...)`; a Pester test, which the
    Windows leg also runs for the deploy scripts, starts its `It` name with them (`[WC1]`),
    and a bats test, which the macOS leg runs for them, starts its name with them (`[MC1]`,
    REQ-63). Once a TD says
    `Enforced: yes`, every ID in it must be discharged by a test that ran and passed in CI
    (`td-test-ids`, REQ-63). The coverage and mutation targets are unchanged; this check adds
    to them. Whether a tagged test really exercises its scenario stays a review job: the
    human-proxy reads the mapped tests at each slice PR.
- **Component tests** start the real sidecar (uvicorn on an ephemeral loopback port) in front
  of a scriptable fake Ollama that is also a real HTTP server. Process-level tests (restart and
  duplicate start) run the sidecar as a subprocess.
- **Real data over synthetic data.** The fake Ollama replays **captured real Ollama 0.40.22
  responses** (`tests/fixtures/ollama-0.40.22.json`, recorded in the PPE). Hand-written
  fixtures are used only for faults that cannot be captured: resets, stalls and malformed
  chunks.
  - **How the file is made and kept true.** `tools/capture_fixtures.py` records it against
    `ollama-a` (format: TD-slice-1 App. B). Every `ppe` run captures afresh, uploads the
    capture as the artifact `ppe-capture`, and fails unless the committed file matches it
    in shape: the same exchanges, statuses, content types, chunking and JSON structure, and
    the same route probe, with every REQ-5 pair present. In both files every response's
    chunk lengths must be positive and add up to its body (an empty body has none), because
    the replay follows them. The committed file is a reviewed
    copy of a CI capture, never edited by hand.
- **Probe fixtures, not hardware (REQ-16).** Capacity tests replay recorded probe output
  under `tests/fixtures/probes/`, one JSON file per group, each holding its cases:
  - the NVIDIA cases, in one file per part of the PR that builds the probe
    (`nvidia_a1.json`, `nvidia_a2.json` and `nvidia_b.json`; TD-slice-4b Q14):
    - inventories for one and for two devices;
    - an idle GPU (no process rows);
    - Ollama's service tree using memory, and another process using memory;
    - `used_memory` `[N/A]` with `/api/ps` succeeding and failing;
    - a failed and a malformed process query;
    - a transition between the inventories, with and without recovery;
    - Windows full-path process names in mixed case;
    - `CUDA_VISIBLE_DEVICES` given as indices, as UUIDs, as an unmatched entry and as MIG;
  - `apple.json`:
    - Metal readable, with the wired limit unset and raised;
    - Metal unreadable, with the wired limit raised and unset;
    - each pressure level, and an unmapped value;
    - a Mac without unified memory;
  - `none.json`: no probe applies;
  - `failure.json`: a non-zero exit, a timeout and malformed output.

  **What the fixtures contain.** They are recorded from real tools by the capture tool,
  `seriatim-capture` (`seriatim_node.capture`, TD-slice-4b §2.7). It runs a fixed script of
  raw calls on the node, each NVIDIA sample with the Ollama service's process tree (the
  service named with `--service`, or found by its lookup), and sanitises the result before
  writing it:
  - device names become placeholders (`gpu-0`), UUIDs fixed-width placeholder UUIDs, bus ids
    ordered placeholders, PIDs small numbers, consistently, so tree membership survives;
  - only Ollama's executable names are kept: another program's name becomes `proc-<n>`, a
    model's `model-<n>`, and a path's directories one fixed placeholder; a failed command's
    output is dropped;
  - each shape whose expected report carries a memory figure (an NVIDIA or an Apple report,
    not `none` or `unavailable`) is at two memory sizes, so no size is special
    (TD-slice-4b Q13).

  The tool checks its own output (`check_sanitised`) and writes nothing if any field is not
  of a sanitised form; the same check runs again on every file handed over, and on the
  committed fixtures. A recording is handed to the dev session privately and read before it
  is committed. A case derived from a recording by an edit names the
  recording and the edit, and a case that drops the recorded attempts its replay never
  reaches is marked `trimmed`.

  **Independent expectations.** The expected reports are written by hand from each
  fixture's raw figures, not computed by the probe under test. Every test runs in CI on all
  three operating systems, and none needs a GPU.

### 8.2 Mutation testing

- **REQ-61. Mutation score.**
  - mutmut, pinned to one major version (`mutmut>=3.3,<4`), runs on the Python code a
    change touches under `node/` and `gateway/`.
  - **Scope** (ruled, #240). **A pull request** mutates only the functions and methods
    whose lines its diff touches (decorators included). A function counts when its new
    lines hold an added or changed line, or its lines at the merge base held a removed or
    changed one, or an insertion landed between two of its lines there, or one of its
    unchanged lines was outside every span of the same function or method (class and name)
    there (so a method
    moved to another class, or whose class was renamed, counts though none of its own lines
    changed); a deletion also
    touches the lines either side of it. Every mutant of a file
    the PR adds counts. A moved or renamed file counts as
    added. A mutant the gate can't attribute to a function or method of its file, such as
    module-level code, always counts. A file whose diff the gate can't map to lines (no
    hunk, a lone carriage return on either side, or a merge-base version that doesn't
    parse) counts whole. **A push to main** mutates its changed files whole, as the
    backstop: the mutants of an untouched function in a file the PR changed, whose tests
    the PR weakened, are scored in main's run after the merge. That run fails only if the
    package's score falls below the threshold, so a weakened test can still pass it. A PR that
    weakens tests only (no file under `node/` or `gateway/`) is not scored by either run.
    The score, the threshold and every fail-closed rule are the same for both.
  - **Score** = (killed + per-mutant timeouts) ÷ (all mutants − skipped). Survivors, mutants
    with no covering test and suspicious mutants count against the score.
  - **Per-mutant timeouts count as killed** (ruled): a mutant that hangs has changed the
    program's behaviour, and the test run noticed.
  - **A whole-run timeout fails the job** (the shard job's `timeout-minutes`, 60 per shard).
    It never counts as a pass.
  - **The score must be at least `mutation` in `ci/gates.toml`**, today 75 % (§7.9 guards it). The
    parser reads mutmut's CI statistics export. A missing,
    malformed or unknown-format export fails the job, and so does one with a non-integer
    field, an interrupted run, or categories that don't add up to its total (unchecked
    mutants).
  - **CI may shard the run** (#239). Each shard counts its own mutants in the export's
    format, from mutmut's records, and the gate scores the sum per package. A missing,
    failed, duplicated or foreign shard fails the job, and so do counts that don't add up to
    the planned mutants.
  - **Nothing to score.** Four cases pass with a visible notice, and none computes a
    score from zero mutants:
    - the change adds or modifies no Python file under `node/` or `gateway/` (a moved file
      counts at its destination; a change that only deletes files has none);
    - its changed files have no mutable code (mutmut generates no mutants, such as for a
      version-only change);
    - on a PR, its changed files generate mutants but none is in scope (the diff touches no
      function or method, such as a constant only);
    - mutants are run, but every one is skipped, so the score's denominator is zero.

    In sharded CI the plan decides the first from the changed-file list and the next two
    from its own generation of the mutants, and no shard runs. The fourth is decided after
    the run: shards run, and the merge finds no mutant left to score once the skipped ones
    are removed. In the one-machine run, mutmut exits non-zero and writes no export when it
    generates no mutants, so the gate decides from mutmut's own per-file records. A failed
    run that did generate mutants, or a missing export after a successful run, still fails.
  - **How it runs** (TD-slice-1 Appendix B): from each package directory, with `only_mutate`
    set to the changed files, and with `tests/` and `contract/` staged beside the mutated
    code, so every test result really comes from a mutant.

### 8.3 HTTP behaviour tests (PPE)

- **REQ-62. A black-box suite.** `tests/behaviour/` is parametrised by base URL, so it can run
  unchanged against a future implementation in another language.
- **REQ-62a. Client compatibility ("is it the standard API?") (slice S10).** A PPE suite
  runs real clients against plain Ollama, a sidecar and the gateway, and compares the
  results.
  - **Clients:** the official `ollama` Python client, and the `openai` Python SDK pointed at
    Ollama's `/v1`. Both are pinned to exact versions in `uv.lock`.
  - **Operations:**
    - with `ollama`: chat and generate, each streamed and not, `embed` (`/api/embed`) and
      the older `embeddings` (`/api/embeddings`), plus `list` (`/api/tags`) and `ps`
      (`/api/ps`);
    - with `openai`: `chat.completions` and `completions`, each streamed and not,
      `embeddings` with `encoding_format="float"` (the SDK asks for base64 by default when
      `numpy` is installed), and `models.list` (`/v1/models`).
  - **Errors, through both clients:** a busy node (429 `GPU_BUSY`), `GPU_OFFLINE`,
    `NODE_OFFLINE`, `MODEL_NOT_ELIGIBLE` and a stream broken by fault injection.
    - **How each is triggered in the two-node PPE:** busy, by holding both nodes' slots;
      `GPU_OFFLINE`, by switching both nodes offline through the gateway; `NODE_OFFLINE`,
      by switching one node offline and calling its sidecar directly; `MODEL_NOT_ELIGIBLE`,
      by a live config reload (REQ-45) that sets `max_params_b = 1` on both nodes and then
      requesting `qwen2.5:1.5b`; a broken stream, through the capture container's fault
      injection. Each client must raise its
    documented exception, and never treat an error record as a finished answer.
    - **No hidden retries.** The `openai` client is built with `max_retries=0`, so a fast
      429 stays fast. The README says so, and says what the default of 2 retries does.
  - **What is pinned:** the Ollama image digest, each model's digest, the execution
    settings (CPU only, `OLLAMA_NUM_PARALLEL=1`, one runner), and plain Ollama as the
    baseline.
  - **Equivalent results.** Generation requests use `temperature: 0` and a fixed `seed`.
    - **Baseline first.** Each generation case runs twice against plain Ollama. Exact
      equality is required only if those two agree. If they don't, the case is reported as
      unstable and fails, so a non-repeatable baseline is never mistaken for a Seriatim
      difference.
    - **Text:** the response text, `done_reason` and finish reason are equal.
    - **Embeddings** (no sampling): equal length, and every component within 1e-6 of the
      baseline's.
    - **Streams:** the concatenated content and the final record's `done_reason` are equal.
      Records may be split differently.
    - **Never compared:** timing fields, `created_at`, `created`, `id`,
      `system_fingerprint`, and token counts that depend on the prompt cache
      (`prompt_eval_count`, `usage.prompt_tokens`).
    - **Bytes.** That Seriatim passes bodies through unchanged is checked by the capture
      tests (P-series), not here.
  - **Listing.** `ollama` parses `/api/tags` and `/api/ps`, and `openai` parses
    `/v1/models`. Each is compared with the baseline:
    - **through a sidecar,** the same entries;
    - **through the gateway,** the merge of REQ-38: one entry per name (`/api/tags`,
      `/v1/models`), or every node's entries (`/api/ps`).
  - **Plain shapes, no extra keys.** Every successful standard response, and every error
    that Ollama itself produced, through a sidecar and through the gateway, validates
    against the plain Ollama or OpenAI shape recorded by S0b from the pinned versions, with
    no keys beyond it. Seriatim's own refusals validate against `ErrorEnvelope` instead,
    and in-stream failures against `StreamErrorRecord`. That is asserted on the raw JSON, because the
    clients ignore unknown keys and would hide them.
  - **Recorded versions.** CI records the Ollama version and both client versions. The
    README states, from that record: "a drop-in Ollama endpoint, verified against Ollama
    x.y with ollama-python a.b and openai c.d".

  *Tests:* CC1–CC18.
- **Where it runs.**
  - The PPE is Docker Compose with CPU-only micro-models. **The `ppe` CI job on
    `ubuntu-26.04` is a required check** (ruling Q9).
  - When the job fails or is cancelled (a timeout included), it uploads every container's
    whole timestamped log as the artifact `ppe-logs`, kept 30 days, before it stops the
    PPE (#163). A second artifact, `ppe-state`, also kept 30 days, holds each container's status, processes and
    Docker state (never its environment) and Docker's container lifecycle events, since a
    container that does not come back may log nothing (#480). It is collected after `ppe-logs`
    and the test report are uploaded, so its queries cannot take their time; a job cut off
    then may leave no `ppe-state`. The queries share a budget of about 60 s. A query that fails,
    times out or finds the budget spent is named in its file, and collection carries on. Both
    artifacts are for diagnosis only: no test or gate reads them.
  - Local runs are pre-checks on a designated CPU-only development host. A local run refuses to
    start unless the hostname matches the gitignored `ppe/.allowed-host`.
  - CI declares itself explicitly with `--ci` (`ppe/ppe up --ci`, `down --ci`,
    `purge --ci`), which is accepted only when `GITHUB_ACTIONS=true`. `up`, `down` and
    `purge` all make this check.
  - The PPE never runs on, or connects to, a production or GPU machine.
- **The guard** checks the *effective* Compose configuration (`docker compose config`) before
  it starts. It is an **allowlist**: a form it doesn't know is refused. It refuses any of
  these:
  - a service key that is not on the guard's list of known-safe keys, or a `deploy` key
    other than resource limits (CPUs, memory), `replicas` and `placement`. Host-sharing keys
    are therefore refused, for example `privileged`, `pid`, `ipc`, `userns_mode`,
    `devices`, `security_opt`, `cgroup_parent`, `sysctls` and `volumes_from`, as are device
    reservations;
  - a `network_mode` other than `service:<another service of this project>`, such as
    `host` or `container:<name>`;
  - an external network or an external named volume (refused by `up` only: Compose's
    `down` never removes an external resource);
  - a network or named volume whose effective name is not the project's own
    (`seriatim-ppe_<key>`), or one that exists already with another Compose project's
    label, or none. Compose (v5.5.1) reuses a network or volume by name at `up` and
    removes a named volume by name at `purge` (`down --volumes`), without comparing the
    label. `down` and `purge` render the configuration and make both checks too, before
    they remove anything;
  - a network driver other than the default `bridge` (so `host`, `macvlan` and `ipvlan`
    are refused), or any network `driver_opts`;
  - a volume driver other than `local`, or volume `driver_opts` other than a bind
    (`type: none`, `o: bind`) of a device inside `ppe/data/`, which `purge` deletes:
    Docker's removal of a bind-backed volume leaves the device's files, so a device
    elsewhere would keep the volume's data past a `purge`
    (`up` makes the device again; `purge` names each such device it leaves, and names a
    volume that has a device but is no proven local bind, by name alone. One rule
    serves purge and recovery: driver `local`, a `bind` or `rbind` among the `o` values
    and no `remount`, and a device that is a POSIX absolute path, as the Linux Docker
    daemon reads it (a drive-shaped value, a UNC or `host:/path` share is not one). The PPE
    runs on a Linux daemon, which reads the stored options; the guard's own operating
    system does not change that, except that a guard run as a Windows CLI cannot tell the
    daemon or probe its paths, so it proves no bind and names every volume that has a
    device by name alone (#366). The driver and flags are read first, before any path is
    probed. The
    stored filesystem type is ignored, as Linux ignores it for a bind, with one exception:
    a device with exactly two leading slashes, which Moby may rewrite for a CIFS or NFS
    label, counts only with the `none` label (or none) and a directory that exists on the
    host running the guard (a regular file does not). A share device, the `none`
    placeholder and a remount-only option are no proof. The name-only line prints the
    volume's name and nothing else: never its device or its options, which may hold a host
    or a password); the device is a
    directory of its own there: not
    `ppe/data/` itself, and overlapping neither `ollama`, `capture`, `config` or
    `keys.json` in it, any service's bind source (such as `ppe/data/node`), nor another
    volume's device; and any `driver_opts` on `state-a`, which uses Docker's own storage;
  - a named volume of the PPE's own, `state-a` among them, that exists already with a
    driver or driver options other than the checked ones: Compose reuses an existing volume
    as it is, so an older configuration's bind device would be mounted unchecked. A bind
    device must be the checked real path as Docker stored it, not a symlink to it, which
    Docker would follow when it mounts. The guard reports the volume and the names of the
    options that differ, never their values, which may hold a mount password, and removes
    nothing. The operator removes it, after `ppe/ppe down`, to have it made again. Removing
    a bind-backed volume (as defined above, the one rule that serves purge and recovery, two-slash exception included) keeps the device's files;
    removing any other, of Docker's own storage, another driver's or unknown, may delete
    what it holds, so the guard says so and the operator copies out anything to keep
    first, for example from a one-off container that mounts the volume (#285);
  - a `node-a` that does not mount `state-a`, writable and whole, at `/var/lib/seriatim`,
    or that mounts anything else there or below it;
  - a service mount type other than `bind`, `volume` and `tmpfs`;
  - a sum of per-service limits above **4 CPUs or 6 GiB**, where each service counts once
    for every container its `scale` or `deploy.replicas` starts;
  - a published port that is not on `127.0.0.1`;
  - capabilities beyond `NET_RAW`/`NET_ADMIN` on the capture containers, a Docker socket
    mount, or a bind mount outside `ppe/`;
  - a resolved host path (bind source, bind device, config or secret file) that contains
    `$`, because Compose interpolates the checked file again when `up` loads it;
  - a `ppe/data`, `ppe/data/ollama`, `ppe/data/capture` or `ppe/data/config` that is a
    symlink or resolves outside `ppe/`. This is checked before anything is created, and
    `ppe/data/capture` is made writable for the capture container only after the guard
    passes;
  - a Docker context or `DOCKER_HOST` that is not the local socket.

  **No gap between the check and the start.** The guard resolves every bind source to its
  real path once, before it checks. It writes the configuration it checked, with those real
  paths, to a file of mode 0600 in a fresh private temporary directory, checks the file's
  hash again just before `compose create`, and starts the PPE from that file. Docker gets
  the path the guard checked, so a symlink swapped in afterwards can't redirect a mount. The
  file differs from the checked configuration in one way: `state-a` is an external volume
  of the same name, which `up` itself creates from the checked driver.

  **Known limit.** A real path names a directory but doesn't pin it. If an ancestor
  directory of a bind source is replaced by a symlink after the check and before Docker
  mounts it, the mount still follows the symlink. Closing this fully needs descriptor-based
  pinning or a re-check after `up`. Until then, the PPE's data directories must not be
  writable by anyone the guard is meant to stop.
- **Models.** These are real micro-models with real, different `parameter_size` metadata:
  - `qwen2.5:0.5b` (0.5B) on every node;
  - `all-minilm:22m`, a small embedding model, on every node, for the embedding cases of
    REQ-62a;
  - `qwen2.5:1.5b` (1.5B) on both nodes of the two-node PPE. Two is the smallest fleet that
    exercises spill-over; fleets of other sizes are covered by the component tests (REQ-44).

  The PPE nodes have no GPU. Size routing there goes through `max_params_b`, set between
  those sizes and checked against Ollama's real `details.parameter_size`, and through an
  eligible-nodes list. From S4b each sidecar runs the real capacity probes (`auto`, REQ-16;
  ruling S4b-R1): its container has no `nvidia-smi`, so it reports `source: none`, as a
  CPU-only host does. A probe fixture is accepted only in test mode, which the PPE no longer
  runs in (S4a-R16), so the PPE never shows a GPU's figures; those stay with the recorded
  fixtures of the component tests (M1–M13) and CP2. `node-a` sets
  `SERIATIM_NODE_OLLAMA_CONTEXT_LENGTH` to `ollama-a`'s `OLLAMA_CONTEXT_LENGTH`, so the
  report carries a configured `default_num_ctx`. The PPE does not use `ollama cp` aliases,
  which keep the source model's metadata. `size_overrides` is tested separately. The models
  are cached between CI runs.
- **Topology.**
  - Each node is an Ollama container with the sidecar in its network namespace. Ollama binds
    `127.0.0.1:11435` inside that namespace, as in production.
  - **The sidecar runs as a node runs** (from S4a-5; TD-slice-4a §6, ruling S4a-R16): with
    keys and not in test mode, listening on `0.0.0.0:11436` inside the namespace, which the
    host publishes on `127.0.0.1:11436` only. So the PPE runs a non-loopback listen address
    (REQ-15), keys and the real exposure check (REQ-19) together, against real Ollama.
    - **The keys.** Each `ppe/ppe up` generates an `infer` key and an `admin` key in
      `seriatim-node keygen`'s format. It writes the keys to `ppe/data/keys.json` (mode 0600)
      for the PPE tests, and the sidecar's settings file, `ppe/node.toml` with the keys'
      `[[keys]]` tables (digests only), to `ppe/data/config/node.toml`, which the sidecar
      mounts read-only. Both are under the gitignored `ppe/data/`; no key is ever committed.
      `up` recreates the containers, so the sidecar always starts with the keys just written.
    - **The admin state** (from S4c-1; REQ-19a): the sidecar's state directory is the named
      volume `state-a` at `/var/lib/seriatim`, apart from its tmpfs lock directory. `up`
      creates the volume, when it is missing, with the label `org.seriatim.ppe.first-init`
      and the configured driver, and runs `seriatim-node init-state` in it, so the sidecar
      starts online. `up` creates the containers with none started, runs the first-init step
      in a one-off container (`seriatim-ppe-first-init`) with node-a's mounts, image,
      environment and CPU and memory limits, no network and no capabilities, and only then
      starts them, so no sidecar runs, and no admin write can land, between `init-state`'s
      check and its write. The environment reaches it on its standard input, never in its
      arguments or its own environment, as one JSON object that the step gives `init-state`
      as its whole environment, so any value Compose allows, a multiline one too, arrives as
      it is, however long the environment, with no image default mixed in; an unreadable
      answer about node-a's container is never echoed. A first-init container left
      unstarted, by an `up` cut short between Docker's create and start, is removed by the
      next `up` or `purge`,
      by the id whose label and state were checked; one still running stops either, and a
      container of that name whose label is not exactly the PPE's is never removed. A
      `ppe` deployment's wipe also removes it, by that label (REQ-70, #297). `up`
      then starts the other containers it created with `compose start`, which makes none
      (with no other service, there is none), and node-a's last, by the container id it
      checked, never by a fresh lookup, so it stops if that container is gone or replaced,
      and waits, by that id, for it to run and, if its image has a health check, to be
      healthy, as `compose up --wait` did, within the readiness wait of 120 s (each inspect's
      subprocess deadline is the wait's end plus 30 s, enforced once its launch returns (a
      launch that itself stalls is not cut short, so the first kill can come after the
      deadline), after which it is killed and given up to 30 s more to exit, so a stalled
      inspect can delay `up`'s report past both; a
      ready state an inspect returns after the wait is late, and stops `up` as one never
      ready does, as does Ollama's version received after the same wait for it); a
      service that depends on
      node-a, by `depends_on` or `network_mode`, is refused, as `compose start` would start
      node-a with it, and so is any node-a dependency condition but `service_started`, as
      `compose start --wait`, not seeing node-a, would wait for a service completing
      (`service_completed_successfully`) as one that stays running, and accept one needed
      healthy (`service_healthy`) running with no health check, which Compose's own start
      refuses. `up` needs a Compose whose `docker compose start --help` lists `--wait`
      (v2.40.3's does not), and checks for it before it changes anything. The step's mounts come by
      `--volumes-from`, which cannot copy a tmpfs mount, so node-a's tmpfs lock directory uses Compose's `tmpfs` key and a tmpfs
      `volumes` entry on node-a is refused; `purge` deletes the volume. `up`, `down`
      and `purge` each take the Docker daemon's PPE lock just after their endpoint check
      and hold it to their end, so one
      waits for another, from any checkout, socket, account or filesystem: the daemon's one
      running container named `seriatim-ppe-lock` (node-a's digest-pinned image from the
      rendered configuration, which must be the GHCR mirror's `python`, #333; if Docker lacks
      it, the first local image of that repository or of Docker Hub's `python`, such as an
      older checkout's node-a's, tagged or cached by digest alone, whose trial run, started
      as the lock is (the same invocation, pipes and output decoding, under a name of its
      own), prints the lock's handshake as its first line, as the lock reads it, keeps
      running for 1 s more with its stdin open, as a held lock does, then, its stdin ended
      as the lock's release ends it, exits 0 within its share, a Python 2 image being passed
      over, so a teardown needs no registry; the trial and the lock each read stderr
      alongside stdout, so neither blocks on a full pipe, and keep at most 4096 characters
      of each (the first line; Docker's error); else the pin, pulled; no network or
      capabilities; the trials, before the wait
      and outside its 15 minutes, share one 30 s limit, their launches counted, each given
      an equal share of what is left of it, but at least 10 s of it, and none started past
      it; a trial still running at its share, or ending after it, or interrupted at any
      point once its launch returns, proves nothing: a client still running is killed, given 30
      seconds after the kill to exit, once only, even if that is interrupted, its stdin
      closed, and each output pipe closed by its reader once that pipe ends (by the guard if
      its reader never started), its readers given 5 seconds more each to stop (as after any
      trial, and as for each attempt at the lock), and, once the
      trials end, a removal of its container, which has a name of its own, is tried,
      with a deadline of 30 s measured from before its launch and enforced once the launch
      returns (a launch that itself stalls is not cut short), and 30 s more for the reap
      after a kill at that deadline, its failure (Docker's error, a failed
      launch, an undecodable error) changing neither the image chosen nor an error
      already raised; a lock whose client has already ended when it is taken, or before
      the command starts, is no lock, and the command fails), so
      exactly those who can use the daemon can take it. Its stdin is the
      command's pipe and it takes no signals, so it is removed once the command ends,
      however it ends. A wait of 15 minutes stops, its attempts and looks included (a stalled
      Docker call, its launch counted, is killed by then, or 30 seconds after, an attempt's
      output readers given 5 seconds more each once its client ends; an attempt started before it
      may still take the lock up to 30 seconds after it, and one that says it holds the
      lock any later lets it go at once, its client killed if still running, and fails; one whose
      first line is not the handshake has its stdin ended at once and is given only the time
      left for Docker's error, which is read by line, so a line is kept as soon as it is
      written even while a helper process keeps stderr open, and one that ends with none
      read by the end of its readers' 5 seconds each fails naming the lock, its Docker
      client's exit status and, if its first line has any text once its leading and
      trailing whitespace is stripped, up to the first 200 characters of that text, never
      with a blank reason, and that reason is never read as the lock in use, whatever the
      line says; no attempt or look
      starts at or after it, even when the look before it ran late), as does one seen created or exited
      for 30 seconds from the first such look (a start cut short), naming it; a command whose
      lock is removed meanwhile fails, and a `purge` checks the lock again before it removes pending marks and
      `ppe/data/`, and removes only marks it listed before that check, so a new `up`'s mark
      survives a lost lock (a removal of `ppe/data/` already under way can still overlap).
      Each command pins the endpoint it checked in `DOCKER_HOST`. Docker commands
      outside the guard take no lock. Killing
      the guard alone can leave a Docker command it started running after the lock is
      released; stopping the whole process group, as Ctrl-C does, cannot. A `purge` then
      cannot remove the pending mark (below) of an `up` from another checkout that makes
      its mark and volume meanwhile. The rules below still hold for what the lock does not
      cover: a Docker prune, or a volume removed by hand. The volume uses Docker's own storage, never a bind
      device: the state directory must be root's, with no group or other permissions, and a
      device that a launcher without root makes is its own, which the sidecar, with every
      capability dropped, can neither use nor change. The sidecar must mount it, writable
      and whole, at its state directory, with nothing else mounted there or below it, so the volume
      whose label `up` reads is the storage the first-init step writes. `up` gives Compose the volume as
      external, so if it is removed outside the lock before `compose create`, `compose
      create` fails instead of making one without the label. If it is removed after Compose's
      check, Docker makes it again when it creates the sidecar's container, with no labels
      at all. A volume's name alone says nothing of where it came from, so a volume or
      network with no labels, or another Compose project's, is never taken as the
      project's: `up`, `down` and `purge` refuse one that exists when they begin. If the
      sidecar mounts one after `compose create` (Docker's replacement at the mount, or one
      that `docker volume create` reused, as Docker does for an existing name: nothing
      tells the two apart), `up` removes the sidecar's container and stops, and never
      initialises or removes the volume. The next `up`, `down` and `purge` refuse it, until
      it is removed by hand (`docker volume rm`); the `up` after that creates the volume
      afresh and initialises it. A `purge` from another checkout on the same daemon
      deletes only its own `ppe/data/`, so it names the bind device of any other volume it
      keeps, where the stored options prove a bind (by the classification rule above; a
      Windows CLI proves none and names only the volume). `up` names the sidecar's
      container, created and not started, before it reads the
      label and takes the first-init step's mounts from that container, so if the volume is
      replaced after the read, the step fails, because Docker removes no volume a container
      uses, even one not started.
      The record that the first initialisation finished is `.ppe-initialised`, a
      regular file in the volume itself (anything else there stops `up`). One first-init step
      checks for it and, with none, runs `init-state` and then writes it, so the
      record always lands in the volume `init-state` initialised, even if a `purge` and
      another `up` replace the volume meanwhile. It is created and removed with the volume,
      so a `purge` that overlaps an `up`, or an `up` from another checkout on the same
      Docker daemon, sees the same record as the volume. Before it starts the sidecar, `up`
      runs `init-state` only on a volume without the record, so a first initialisation that is
      cut short is finished by the next `up`, from either checkout. The first-init label's
      value is a nonce. Just before it creates the state volume, `up` makes an empty
      pending mark named for it (`seriatim-ppe_state-a-first-init-<nonce>`, labelled with the
      nonce), and removes it once the record is written. Only a labelled volume whose
      pending mark exists gets a first initialisation, so if its files are lost later,
      record and all, its lost state stays offline: `up` stops until a `purge`. Losing a
      mark only withholds an initialisation: a mark that a Docker prune removes before the
      first initialisation finishes leaves the volume offline until a `purge` if its state
      file is missing or unusable (a valid one is rechecked and the record written). An `up`
      cut short between the record and the mark's removal leaves the record, and the next `up`
      removes the mark; the one gap left is a volume that loses all its files inside that
      window, before the next `up`, which that `up` initialises again (REQ-19a's one PPE
      exception). Once the state
      volume is gone, `purge` removes the project's pending
      marks, and only volumes whose name, nonce label and project label agree, never one
      the configuration declares. Nothing is
      rolled back, because `init-state` may have written state even if it reported a failure.
      An `up` killed between a successful `init-state` and the record makes the next one only
      recheck the valid state file. A failed start of the containers after the record leaves
      the state; the next `up` recreates them. A volume made before the record existed
      has Compose's labels but neither the first-init label nor the record: a valid state
      is rechecked and kept, and a lost or unreadable one stops `up` until a `purge`, rather
      than being re-initialised.
    - **Every P request carries a key,** except P10's two refusal requests (one with no key,
      one with a key no table holds): the `infer` key, or the `admin` key on the admin
      routes and on the gate probe, an unknown gated pair (REQ-5). Health needs none.
  - A packet-capture container records the raw bytes Ollama receives.
  - `/api/ps` `context_length`, read directly, shows the `num_ctx` that was loaded.
- **Suites.** P1–P7 cover the sidecar (from S1), P8–P9 its `num_ctx` limits (from S3,
  with `ppe/node.toml`'s limit for `qwen2.5:0.5b`), and P10–P11 its status and exposure
  check (from S4a): P10 first sends a gated request with no key and one with a wrong key
  (401 `AUTH_MISSING` and `AUTH_INVALID`, REQ-13), then reads status with both keys, while
  a stream holds the slot and against Ollama's own `/api/version` and `/api/ps`; P11 starts
  a `socat` listener on the namespace's own address at Ollama's port, with `docker compose
  exec` in the debug container, restarts the sidecar around it, and always stops it (ruling
  S4a-R17). P12 checks capacity (from S4b): status with the `infer` key reports `source:
  none`, no figures and no devices, `default_num_ctx` as configured, and a `measured_at`
  inside REQ-16's 5 s cache, the same on a second request unless the cache aged out between
  them (ruling S4b-R1). P13 checks the offline switch through the sidecar (from S4c): with
  a generation and an embedding model loaded, `offline` refuses a chat with `NODE_OFFLINE`
  and still serves a pull, `/api/ps` empties, the light stays yellow because the real `auto`
  finds no probe there, a restart stays offline in the same epoch, and `online` turns the
  light green (REQ-19a).
  P-GW1–P-GW7 cover the gateway (from S10).

### 8.4 CI checks (rules as checks, not prose)

- **REQ-63. CI on `ubuntu-26.04` runs these checks** (or the Ubuntu VMs of §7.9, which
  `ubuntu-26.04` here and elsewhere in CI's requirements includes):
  - **The lock is current.** Every job that installs the project (in `ci.yml` and
    `security.yml`) does so with `uv sync --locked`, never `--frozen`, so a `uv.lock` that
    no longer matches the `pyproject.toml` manifests fails the job before any test or
    scanner runs on the old dependency set (#252). The `uv run --frozen` and `uv export
    --frozen` steps after it use the lock that step has just checked. A test
    (`tests/tools/test_locked_sync.py`) fails a workflow job that uses the lock without a
    completed check before it. The scan credits only a check it can establish: one in a
    step whose script is a single line of plain `uv` commands joined by `&&` (no newline,
    `;`, `||`, pipe, `&`, `!`, redirect, quotes, `$` or grouping), because there every later
    command runs only after the check succeeds, whatever the shell's `-e` or `pipefail`
    settings, in a step with no custom `shell:` (bash, sh or pwsh only) and no
    `working-directory`. Within that step it covers the commands after it. It completes for
    later steps only if the step also has no `if:` and no `continue-on-error`, in a job
    without `continue-on-error`. A step whose `if:` uses a status function other than
    exactly `success()` (`always()`, `failure()`, `cancelled()`, `!success()`, or
    `success()` combined with anything) can run after a failure, so it must check the lock
    in that step. `--locked` counts only as uv's own
    option: for `uv run`, only the options before the launched program (a check written
    after an option's value isn't credited). A check with `--no-sync` or `--no-project`
    (which make uv skip it), with `--help`, `-h`, `--version` or `-V` (alone or bundled,
    `-qh`) or `--show-settings`, which make uv print and exit 0 without checking, or with
    `--project`, `--directory` or `--script` (which aim it at another project) isn't
    credited. For `uv run` these options are looked for in every word before `--`, since
    the scan can't tell an option's value from the launched program, so
    `uv run --locked pytest -h` isn't credited either. Before the program, a print-only
    command isn't a rewrite. `UV_FROZEN`, `UV_NO_SYNC`,
    `UV_NO_PROJECT`, `UV_PROJECT`, `UV_WORKING_DIRECTORY` or its alias `UV_WORKING_DIR`, in
    any letter case (Windows reads environment names that way), in any workflow, job,
    job container or step `env` fails the scan. uv's global options before the subcommand
    are read with their values (`uv --cache-dir sync lock` is a `uv lock`). A `uv`
    command whose subcommand the scan can't read, but which has a subcommand name after it,
    fails the scan: an option the scan doesn't know, or a value that quotes, `$(...)` or
    `${{ }}` break up (`uv --cache-dir "" lock`).
    A `uv run --locked` or `uv export --locked` without those checks the lock itself. Each
    check must be made on the lock the commit brought: before a job's first completed
    check, a `uv lock` without `--check`, `--locked` or `--dry-run`, a `uv sync`,
    `uv run`, `uv export`, `uv tree`, `uv add`, `uv remove`, `uv version`, `uv check` or
    `uv audit` without
    `--locked` or `--frozen`, or a script that names `uv.lock` in any letter case before
    its own first check (`git checkout -- uv.lock`, `cp`, a redirect, and also a read such
    as `cat` or `hashFiles`) fails the scan when a lock check follows it. Since quotes are
    read through, a `uv` in a quoted string counts as such a command too. The
    release scan applies the same rules to `uv build`, and the same rewrite rule before
    its `uv lock --check --offline`. uv takes the later of `--offline` and `--no-offline`,
    so a check that names `--no-offline` anywhere isn't credited, the safe direction
    (#274 F14). To find lock users, the test reads `run:` scripts through grouping, subshells, command substitution and quotes (a `#`
    inside quotes starts no comment; from an unquoted `$'` on, which bash and dash read
    differently, nothing is dropped as a comment). It splits commands where the shell does,
    at a lone `&` too (not a `2>&1` or `>&2` redirect; `&>` is split, as dash reads it),
    and removes a backslash-newline outside single quotes as the shell does, so a word
    split across lines stays one word (#274 F15, F16); after an unquoted `$'` it reads the
    rest both with and without its continuations joined, and credits no check there. It
    sees uv invoked as `uv` or `uv.exe` in any
    letter case, bare or by a path; a check is credited only when written as a bare `uv`.
    It does not follow a `uv` reached through a variable, an alias or another script, or a
    reusable workflow or composite action; it doesn't see environment set by a script
    through `$GITHUB_ENV`; it doesn't notice a lock rewritten after the job's first
    completed check, nor at any point by an action a `uses:` step runs or by a command
    that replaces it without naming it (a whole-tree or glob checkout, a reset, `cp uv.*`);
  - ruff (lint and format);
  - mypy `--strict` on the sidecar package (`node/seriatim_node`), job `typecheck`
    (#124). The tests a pull request changes are type-checked by the separate
    `test-quality-types` job (below), not by `typecheck`;
  - pytest with coverage;
  - mutmut;
  - the contract lint (`openapi-spec-validator`, OpenAPI 3.1 only) and the
    allowlist-vs-route-list test;
  - **the TD test-ID check (`td-test-ids`)**, in `ci.yml`, counted in the `ci` roll-up:
    - **IDs from the TDs, parsed strictly.** Every `docs/design/TD-slice-<N>.md` is read.
      Its test tables are the Markdown tables whose header starts `| id |`; the first cell
      of every row must be an ID. A table without its separator row, a row that isn't an ID,
      a TD with no test table and an ID listed twice (in one TD or across TDs) all fail.
    - **An explicit, ratcheted start signal.** Each TD carries exactly one line
      `Enforced: yes` or `Enforced: no` in its first 20 lines; a missing line or any other
      value fails. A slice delivered in one PR sets `yes` in that PR, so the PR that adds the
      code also discharges the IDs. A slice delivered as a series of PRs (its TD's §9) sets
      `yes` in the **last** PR of the series. Until then each PR marks the tests for the IDs
      its §9 row gives it, and the reviewer sends back a PR that doesn't discharge exactly
      those IDs, or a single-PR slice that adds files its ADR-001 §10 row names while the
      TD still says `no`. The TD's slice comes from
      its file name (`TD-slice-1.md` is S1), and a TD whose slice has no row in §10's
      slice-plan table fails; a row in another table, elsewhere in the ADR, in a fenced
      code block or in an HTML comment doesn't count (#254). The plan table is the one
      after the line `<!-- slice-plan -->`, which the ADR holds exactly once, at column 0,
      outside code and comments, in §10 (no heading of level 1 or 2, at any indent or in a
      list or quote, between `## 10. ` and it). Then come one blank line (spaces and tabs
      only, or a one-line comment), the `| slice |` header and a GFM delimiter row with as
      many cells, with only spaces and tabs around each cell's dashes, all at column 0, and
      the rows end at a blank line or the end of the file. Both blanks are read as written:
      after the marker only a one-line comment may stand for the blank line, after the rows
      a fence or any comment fails, and so does a line of only `|` (with spaces, tabs,
      `\v` or `\f`), which ends a GFM table early. A row names its slice by a first cell
      that, trimmed of spaces and tabs, starts `**S<N>**`. Exactly one line reads as a
      `10.` heading (`10.` then a space, a tab or the line's end, so `10.1` is another
      section), at any level or indent or in a list or quote, and it is `## 10. ` at
      column 0. The check reads a strict subset of Markdown and fails closed outside it:
      outside a fence, a fence that doesn't start at column 0 (indented, in a list item or
      in a quote; a backtick run with a backtick after it is inline code, not a fence), an
      HTML tag or autolink starting a line other than a comment, `<!--`
      anywhere but the start of a line, a `<` after a comment's `-->`, or `---` or `===`
      straight under a line of text fails; the tag and underline rules read a line after
      any indent, quote or list marker, so they hold in a list or quote too.
    - **Discharge by execution only.** `td-test-ids` reads four JUnit XML reports, with each
      test's `td` IDs recorded as properties: the `test-linux` job's
      (artifact `junit-test-ubuntu`), the `ppe` job's (artifact `junit-ppe`, the PPE
      behaviour tests, so P1–P7 can be discharged from S1), the Windows `test` leg's
      Pester report (artifact `junit-pester`) and the macOS `test` leg's bats report (artifact
      `junit-bats`). pytest writes the first two (`--junitxml`)
      and `tests/conftest.py` records their IDs. **Pester** runs in the Windows `test` leg on
      Windows PowerShell 5.1, from a package pinned by version and SHA-256, over
      `tests/deploy/windows`; a failed test, block or file fails the leg. A Pester test
      starts its `It` name with its IDs in brackets (`[WC1]`). Only that name, as written,
      declares them, and they end at the first thing that is not an ID: a bracket in a `Describe` or `Context` name, later in a title or from
      `-ForEach` data declares nothing. `tools/ci/run_pester.ps1` writes each test's name
      and result, and `tools/ci/pester_td.py` turns them into the JUnit report with the
      `td` properties (Pester's own report joins the names with dots, so it isn't used).
      The same leg checks this on a real Pester run over `tests/tools/pester_names`. The
      leg uploads the report also when a test failed; missing, empty or malformed results
      write nothing and fail the leg. **bats** runs in the macOS `test` leg on `/bin/bash` (3.2),
      fetched by pinned commit, over `tests/deploy/macos`; a failed test fails the leg. A bats
      test's name starts with its IDs in brackets, read as a Pester name's are;
      `tools/ci/bats_td.py` adds the `td` properties to bats' own JUnit report, and the same
      leg checks this on a real bats run over `tests/tools/bats_names`. That report too is
      uploaded when a test failed, and a missing, empty or malformed one fails the leg. The windows and macos `test`
      legs upload their pytest reports too (`junit-test-windows-latest`,
      `junit-test-macos-latest`, also when the tests fail, if pytest ran), for per-test
      timings only; `td-test-ids` never reads those. `td-test-ids` has
      `needs: [test-linux, test, ppe]` and downloads exactly `junit-test-ubuntu`,
      `junit-ppe`, `junit-pester` and `junit-bats` from the same run, never another workflow's
      results. An ID counts only through a test case with no failure, error or skip;
      skipped, xfailed (`xfail_strict` is on) and uncollected tests leave it unresolved. A
      missing, empty or malformed JUnit file fails, each one on its own; it never means
      "nothing to check".
      **It fails closed:** if `test-linux`, `test` or `ppe` failed, was cancelled or was skipped, or any
      of the four reports is missing, empty or malformed, `td-test-ids` fails, even while every TD says
      `Enforced: no`. It never counts fewer IDs instead. A test that names an ID absent from
      every TD fails.
    - **For an enforced TD,** every ID without a passing test fails, with the tests that
      carried it and didn't pass. For a TD at `Enforced: no`, a visible notice gives its
      count of IDs and how many are already discharged.
    - **Obligations can't silently shrink** (pull requests only), against the base commit:
      - an ID that disappears fails unless the PR body has a line
        `TD-ID-REMOVED: <ID> - <reason>`;
      - so does an ID that an enforced base TD lists and the PR moves into a TD at
        `Enforced: no`, even while its test passes, since a later PR could drop the test
        unseen (#254);
      - a TD that is `Enforced: yes` on the base and turns `no`, or is deleted, fails unless
        the PR body has a line `TD-ENFORCEMENT-OFF: TD-slice-<N> - <reason>`.

      The separator may be ` - ` or ` — `. The human-proxy confirms each waiver at review.
      The PR body reaches the script only as the file `gh api` wrote, whose path the step
      exports as `PR_BODY_FILE`: never interpolated into a command, and never as an
      environment value, which a long body overflows (#254). The job reads the pull
      request's current body from the API when it runs, not the event's copy, so after
      adding a waiver line, re-running the failed jobs of the head's run re-checks it
      (`ci.yml` doesn't run on `edited`, so a body edit never starts a second run; #239).
      Deleting a waiver line re-runs nothing; the human-proxy's review covers that.
      A base TD written before
      this check existed has no `Enforced:` line and counts as `no`.
    - **On a push to `main`** the removal and enforcement checks are skipped, with a
      visible notice. `main` changes only by pull request, whose run enforced them, and a
      merge commit's first-parent diff would show the very removal that pull request
      waived.
  - **security scanners**, each a required check, under one failure policy:
    - **Fail on findings and on errors.** Every scanner job exits non-zero on a finding at
      or above its threshold. It also fails when the scanner could not run properly: a
      crash, a timeout, a failed download of its vulnerability database, or missing or
      unreadable output. A scanner that did not finish never counts as a pass.
    - **Exceptions are explicit.** A finding may be ignored only through a committed ignore
      file, where each entry gives a reason and an expiry date. CI fails on an entry without
      both, and on an expired one. Inline suppressions such as `# nosec` need a reason on
      the same line, and a lint checks for it.
      - **The ignore file** is `.security-ignore.toml`: `[[ignore]]` tables with exactly
        `tool` (`bandit`, `pip-audit` or `trivy`), `id` (the finding's id in that tool's
        form), `reason` (non-empty) and `expires` (a TOML date). An entry fails from the day
        after its expiry. Any other key, an unknown tool or a malformed id also fails.
      - **The lint** (`tools/ci/security_ignore.py lint`, job `ignore-lint`) checks that
        file, and every `# nosec` comment in the tracked Python files, read as comment
        tokens. The required form is `# nosec B603 # <reason>` (several ids are separated by
        `, `): Bandit reads test ids only up to the second `#`, so the reason after it never
        reaches Bandit as a test name. The lint finds suppressions with Bandit's own patterns,
        so every comment Bandit would honour is checked, including forms such as `nosecB602`.
        It fails on any other form, including one with no test id (`# nosec # <reason>`),
        and on a test id the pinned Bandit doesn't know: Bandit drops unknown ids, and a
        suppression left with none silences every finding on its line. A test checks the lint's patterns and id list against the installed Bandit.
      - **How exceptions reach the tools.** `security_ignore.py exec` checks the file again,
        so an expired entry fails every scanner job, then adds each tool's own arguments:
        Bandit `--skip`, pip-audit `--ignore-vuln`, Trivy `--ignorefile`.
    - **Pinned tools.** Each scanner is pinned to an exact version and verified by checksum:
      Bandit 1.9.4 and pip-audit 2.10.1 through hash-locked `uv.lock` entries (the root
      `dev` group); Trivy 0.76.1 as a release tarball checked against a SHA-256 pinned in
      the workflow. That checksum was recorded after verifying the release's checksums file
      and its sigstore bundle (signed by aquasecurity/trivy's release workflow).
    - **Where they run.** `.github/workflows/security.yml`, on every pull request, every push
      to `main`, and weekly (Mondays). Its jobs are `ignore-lint`, `bandit`, `pip-audit` and
      `trivy`, and its roll-up job **`security`** fails unless every one of them passed. The
      ruleset requires `security`. gitleaks stays in `secret-scan.yml`, whose check
      `gitleaks` is already required, and runs on the same weekly schedule.
    - **The scanners and their thresholds:**
      - **gitleaks** (workflow `secret-scan`, check `gitleaks`): `--exit-code 1` on any
        finding.
      - **Bandit** (Python SAST, over `node/`, `tools/`, `deploy/` and `tests/`): fails on
        medium or high severity (`-ll`). Its JSON output is checked: any result fails, any
        file Bandit couldn't scan fails, and so does missing or unreadable output or an exit
        code above 1. The report must also carry a positive scanned-line count in its metrics,
        and an exit code of 1 with no result and no error in the report fails as contradictory.
      - **pip-audit**, on the locked third-party dependencies (`uv export --frozen
        --no-emit-workspace --format requirements-txt`, then `pip-audit --strict --no-deps
        --disable-pip -r` on that file): `--strict`, so a
        package that cannot be audited fails too. Fails on any known vulnerability. It runs
        on Ubuntu, macOS and Windows, since pip-audit skips a requirement whose platform
        marker doesn't match its runner (`pyobjc-framework-Metal` and the PyObjC packages it
        brings are `darwin`-only), so each OS's install is audited on that OS.
      - **Trivy**: `trivy fs --scanners vuln,misconfig,secret` on the repository and, from
        S10, `trivy image` on the gateway image. Each runs twice on the same cached
        database:
        - a full report at every severity, with `--exit-code 0`, written to the job summary;
        - the gate, with `--severity HIGH,CRITICAL --exit-code 1`. A failed database download fails the job; the scan is
        never run silently against a stale or empty database.

        The database is downloaded once, in its own step (`--download-db-only`); both runs
        then use it with `--skip-db-update`, and the gate also with `--skip-check-update`, so
        both see the same database and checks. Any fatal Trivy error exits non-zero, so it
        fails the job whatever `--exit-code` says.
  - **the private-terms check.**
    - **What it does.** It scans the pull request's changes against a list of private terms
      (host names and personal names) held in a CI secret.
    - **A pull request from another repository** (a fork) is not scanned: the check fails
      before any step is given the secret, with "maintainer scan needed". That is fixed text and
      asks nobody to act: the pull request stays refused and waits, and isn't handed to the
      maintainer. If the secret is unavailable, the check fails; it never passes in that case.
    - **Accepting a fork's change is not built yet** (its design is in `docs/design/ci-cd-integration.md`). Until it
      is, a fork's change is not accepted. The flow must guarantee that:
      - the overseer reviews the pull request first, reading it as data and running none of it,
        and covering safe execution, including `.github/` and everything the workflows run;
      - findings go to the contributor, and the maintainer isn't asked or notified while any
        are open. For a private-terms match the contributor gets only the fixed failure line, and
        the design says who handles the match;
      - the maintainer acts once, at the end: every fork pull request needs his approval, on a
        head the overseer has reviewed and found clean. Approving a fork's workflow run (§7.9)
        must not become a second or earlier request to him;
      - what is imported and merged is exactly the approved head; a new push needs a new review
        and approval;
      - he does no manual steps: tooling or a bot does the private-terms scan and any import to
        a branch here;
      - it merges without a bypass. A change to CI paths needs the team approval of §7.9, so the
        design says how that fits the one approval at the end;
      - an imported change can't run as this repository's own before that approval. A fork's
        commits on a branch here let its workflows run with this repository's rights, possibly
        with its secrets in reach, so the design says what stops that, or imports only after the
        approval, without asking him to approve twice.
    - **It also runs on every push to `main`,** scanning the whole tree at the pushed
      commit, and every pushed commit's metadata (the commits after the previous tip).
    - **Matching.** Each non-blank line of the secret is one rule. Matching is on bytes and
      ignores ASCII case, on both the term and the phrase side. An empty term list fails the
      check. The examples here are made up:
      - `myhost`: the term matches as a plain substring.
      - `=myhost`: the term matches only as a whole word. A boundary is the start or end of
        the text, or any byte other than an ASCII letter or digit.
      - `myhost !! MyProduct myhost !! myhost-docs`: an occurrence of the term is
        **suppressed** only when it lies inside an occurrence of one of the listed phrases
        in the same text. Every other occurrence still matches. The prefix combines with
        exceptions (`=myhost !! MyProduct myhost`). Space around `!!` and around the line is
        ignored, so a term or phrase cannot contain `!!` or start with `=`.
      - **Rules are independent.** If the same term is listed twice, once without
        exceptions, the bare rule still catches every occurrence.
      - **Fail closed.** A malformed line fails the check with the generic line, like any
        other scan error: an empty term, an empty phrase, or a phrase that does not contain
        the term as the rule matches it (for `=myhost`, as a whole word within the phrase).
        The report names the line number only, never its text.
    - **Triggers.** `pull_request_target` on `opened`, `synchronize`, `reopened` and
      `edited`, and `push` to `main`.
    - **Injection rules.** It runs under `pull_request_target`, so it must never let the
      pull request control what runs:
      - **Code from `main` only.** The workflow, the scanner script and its config come
        from the tip of the base branch that the event runs on (`GITHUB_SHA`), never from
        the pull request. `github.event.pull_request.base.sha` is used only to bound
        the commits scanned.
      - **Minimal token.** `permissions: contents: read` and nothing else; checkout with
        `persist-credentials: false`. The term list is its only secret, and it reaches the
        scanner through an environment variable, never on a command line or in the log.
      - **A validated head SHA.** `github.event.pull_request.head.sha` must match
        `^[0-9a-f]{40}$`. Exactly that object is fetched, never a branch name, and
        `git cat-file -t` must say `commit`.
      - **What is scanned.** Everything the pull request introduces, across its whole
        commit range, so a term added in one commit and deleted in a later one is still
        found:
        - **A fresh, complete repository.** The job runs `git init --bare` in an empty
          directory and adds the remote `origin` as
          `https://github.com/${{ github.repository }}`: the base repository, from the
          workflow context, never from the pull request's metadata. The repository is
          public, so the fetch needs no credentials, and none are configured. It then runs
          `git fetch --no-tags --no-write-fetch-head origin <base.sha> <head.sha>`. That is a full fetch, with no `--depth` and no
          `--filter`, so every commit and blob is local. It is never run inside the
          checkout of `main`, which may be shallow. `git rev-parse --is-shallow-repository`
          must print `false`.
        - **The commits:** `git rev-list --topo-order <head.sha> --not <base.sha>`, the one
          authoritative list. If it fails, or lists no commit, the check fails.
        - **Every blob introduced** by those commits, including in merges:
          - **The listing.** For each commit,
            `git diff-tree -r -z -m --no-renames --no-textconv --no-ext-diff --root <commit>`
            lists the added and modified blobs. With `-m`, a merge commit is compared with
            each of its parents, so content introduced only while resolving a merge is
            listed too.
          - **Reading.** Blob ids are deduplicated, then read with `git cat-file --batch`,
            as bytes. That includes blobs of files deleted later.
          - **Completeness.** A `missing` answer, a short read or a non-zero exit fails the
            check.
        - **Every path** in those lists.
        - **Every commit's metadata**: its message, and its author and committer names and
          emails.
        - **Git's configuration is neutral.** `GIT_CONFIG_NOSYSTEM=1`,
          `GIT_CONFIG_GLOBAL=/dev/null`, `-c core.hooksPath=/dev/null`, and no textconv,
          external diff or filter drivers, so nothing in the repository's attributes can
          run code or change what is read.
      - **The pull request is data.** It is never checked out into the working tree. It is
        read only as objects, through `cat-file`, so hooks, LFS smudging and submodules never
        come into play.
      - **No shell.** Subprocesses take argument arrays (`shell=False`). Nothing uses
        `shell=True`, `os.system` or string-built commands.
      - **No interpolation.** Values the pull request controls are never interpolated into
        a `run:` script or a `${{ }}` expression inside one: the title, the body, the branch
        name, labels, filenames and commit messages. Filenames are handled as NUL-separated
        bytes.
      - **No cache** is used, so it cannot be poisoned, and the job has a timeout.
    - **What it reports.**
      - **Publicly** (the check result, the job log and the summary): only "Private-terms
        check failed. The maintainer can decrypt the report artifact." No file, line, count or term, and
        the output is the same for one match as for many. A refused pull request says only
        "maintainer scan needed". Workflow logs and artifacts of a
        public repository are readable by anyone, so they get nothing more.
      - **For the maintainer:** the match locations are encrypted to the maintainer's
        public key (an `age` recipient kept as a repository variable) and uploaded as an
        artifact that only the maintainer can decrypt.
        - **What it lists.** Each match gives the item (blob and path, path, or commit), the
          rule that matched and the byte offsets (the first five, then a count). Suppressed
          occurrences are listed separately, with the phrase that covered each, so the
          maintainer can check that an exception is not hiding a real leak. Suppressed
          occurrences alone do not fail the check.
        - **No size signal.** The artifact is uploaded on every scanned run, pass or fail, under a
          fixed name. Its plaintext is padded to a fixed 64 KiB before encryption; a
          longer report is cut short, with a note that says so.
        - **No plaintext leak.** The plaintext exists only in memory and is never written
          to disk or to the log. If encryption or upload fails, the job fails with the same
          generic message. So does any error during the scan; its reason goes into the
          encrypted report only.
        - **The artifact** is `private-terms-report` (one `age` file, kept 30 days). The
          recipient must have the form of an `age` X25519 recipient (`age1` and 58
          characters), or the check fails.
        - **Known limitation: the `age` binary's provenance.** `age` 1.3.2 is downloaded
          from its GitHub release and verified against a SHA-256 pinned in the workflow.
          That checksum was recorded from the release asset, without verifying the
          release's sigsum transparency-log proof, so it proves only that the binary hasn't
          changed since it was pinned.
    - **The accepted trade-off.** Pass or fail is still a one-bit signal. A contributor
      who can push a branch here could in principle learn whether one candidate name is on the
      list by opening a pull request that contains it; a fork gets no result. That is accepted for three reasons:
      - each probe costs a public pull request, which the maintainer sees;
      - each probe tests one guess and reveals nothing else;
      - hiding the result altogether would mean the check cannot block a leak.
  - an IP-literal check (`ip-literals`), over every tracked file, enforcing REQ-51;
  - the PPE suite;
  - a PR-size check (`pr-size`): ≤ 15 changed files (`uv.lock` excluded), and a diff of
    ≤ 150 KB (150,000 bytes: the text diff, plus the full size of every changed binary
    file, because git's binary patches are compressed), so
    that one reviewer can read the whole change.
  - a test-quality screen (#325). The `test-quality` CI job runs it on pull requests only, and the
    `ci` roll-up requires it (skipped on a push to `main`, where there is no change to judge).
    Over the Python test files a pull request adds or edits, `tools/ci/test_quality.py` fails on a wording assert
    (a `match=` keyword unless its literal pattern appears in a line the change adds to the
    code under test, or an `assert` against a string literal of 12 or more characters with a
    space), a patch of a private name (`setattr`, `monkeypatch.setattr`, `patch`,
    `patch.object` on a name starting with `_`, dunders excepted), an object built with
    `__new__`, and a helper stub that raises under an `is None` check in a function not
    itself named `test_*`. A finding passes if its line carries `# quality-ok: <reason> #<issue>` (a bare
    marker fails) or it is in the committed baseline `tools/ci/test_quality_baseline.json`,
    which holds today's findings, keyed by file, rule, the test or helper that holds the finding
    and its source line, so the existing tests aren't red, and a finding moved to another
    test is new; a new finding fails. The baseline is read at the merge base of the change, so a
    change can't add to its own allowance. A finding the change did not write (the base's file
    has the same one, owner and line) and that the head's whole code excuses (comments
    removed) passes too, so editing another test in the file doesn't fail a `match=` an earlier
    change made valid. A file Git shows as renamed is judged under its
    old path's entries, and the change's own baseline must carry them to the new path
    (`--refresh-baseline --base <sha> --head <sha>` writes exactly that: each entry at its
    count or lower, moved to the renamed path, nothing added, and only with `--head` checked out and `tests/` clean; `--write-baseline` is the
    rollout that creates the file and refuses to run once it exists, and the check fails a
    head baseline that gains an entry the base's does not allow): they may move, never grow. A rewrite Git shows as a delete and an
    add has no old path, so its findings are new: fix them or mark them `quality-ok`. A
    `match=` is excused only by a plain, non-empty literal (optional `^`/`$` anchors and
    backslash-escaped punctuation; a dot, class, group, quantifier or an escape such as `\d`
    makes it a regex, not a literal) that one line the change adds contains, with comments
    (a whole line or the tail of one) removed, in a file the test refers to: a reference,
    an import or a dotted string passed to a call such as a patch target, that starts with
    the file's whole module path (its package directories and name, or its path from the
    repository root). A partial path (`first.mod` for `second/first.py`), a mention of a
    file's name in a comment or an unrelated import does not refer to it. A finding that spans lines (a wording assert, or a private patch written over several
    lines) is keyed on all its lines. An alias of `pytest.raises`, `warns` or
    `unittest.mock.patch` counts as the original, as a bare name, in the scope that imports
    it, until the line where a function rebinds the name, never where a parameter or local of the
    same name hides it (this holds for `pytest` and `patch` too); `patch` means that API
    (`patch`, `mock.patch`, `unittest.mock.patch`), not an object's `.patch` method, and
    `setattr` means the builtin or the method of a name that is `monkeypatch`, `mp`, `m` or `mpatch`, not another object's method (a differently named `MonkeyPatch` is a stated limit). With no
    baseline file at the merge base (the rollout), the findings the base's tests already had
    are the allowance, so touching an old test does not fail on its old findings. An
    `is None` check, alone, joined by `and`, or in a chained comparison (`x is None is y`),
    still guards a raise. The command reads each test file from the `--head`
    commit, not from the checkout. The always-run baseline test requires every baseline
    entry to match the tree exactly, and lets a finding stand outside the baseline only when
    the code excuses it. A bare `quality-ok` marker is an error wherever it
    stands, in the tree scan (`--all`, the baseline test) as well, and only a real comment
    counts.
  - a type check and a flake guard over changed tests (#325 part 2, #392). The
    `test-quality-types` CI job runs `tools/ci/test_quality_types.py` on pull requests only, over
    the pull request's merge checkout, with the event's base SHA defining the change (#446); the
    `ci` roll-up requires it (skipped on a push to `main`). It runs under
    `tools/ci/in_own_cgroup.sh`, which gives the run a delegated cgroup and `bwrap`, with an
    AppArmor profile that lets `bwrap` alone past Ubuntu's restriction on unprivileged user
    namespaces (the restriction stays on for everything else), so that the sandbox tests of `experiments/mutkill` run rather than skip (#335). `test-linux` runs those
    tests the same way, in a step of their own. Over the Python test files a pull
    request adds, edits or renames, it runs mypy (the pinned version and the strict
    `[tool.mypy]` config) with the sidecar package, the typed test helpers (`tests/node`) and the
    file's own directory on `MYPYPATH`, that directory first as pytest puts it first on
    `sys.path`, one run per directory, so a call into any of them is checked against its real
    signature. A file fails when it has more errors than the committed baseline
    `tools/ci/test_quality_types_baseline.json` holds. The baseline records today's errors by file
    and message (not line) with a count (each distinct message is stored once, and a file's
    entries refer to it by index), and each diagnostic is judged on its own: it passes only
    if the baseline holds that message for the file (under the old path for a rename; an added
    file has none) at that count or higher. A mypy upgrade that rewords an inherited error needs
    the baseline re-keyed under a maintainer ruling (a stated limit). The baseline is read at the
    merge base, so a change can't add to its own allowance. The head baseline is validated (a
    `messages` list and a `files` object whose entries are known indexes with positive integer counts), may not be
    deleted, may not exceed the base's entry for any diagnostic (a rename is measured against the
    old path), and for each changed file holds exactly what mypy reports now, so a fixed error
    leaves it and a renamed file's entries move. `--write-baseline` is the rollout; it refuses to
    run once the file exists. Changed files come from NUL-delimited git output, so quotes, tabs
    and non-ASCII names work; a git type change (symlink to file) counts as an addition. A mypy
    error line that can't be attributed fails the check, and lines are attributed by the file's
    own name, so a colon or U+2028 in a name can't hide one. A test file name with a CR or LF, or
    with `[` or `::` if pytest collects it (it reads those as a node-id selector and exits before any test runs),
    fails the check: a stated filename restriction. A file that doesn't parse fails before mypy.
    The check then runs each test function the change adds or whose code it changes. The
    comparison is a line-number-free AST dump against the base's function, read as Python source
    (BOM and coding declaration honoured); only `test_*.py` and `*_test.py` under `tests/`; a
    function in a `Test*` class without an `__init__`, in a `unittest.TestCase` subclass or at
    module level, also under an `if`, `try`, `with` or `match`. Part of a test are the data its
    decorators name (a parametrize table, with in-place updates such as `CASES.append(2)`, a
    table in a class body, a module-level call to a helper that fills it, such as `fill(CASES)` or `fill()`, with the helper's
    body; a helper in a class body) and the conditions
    it sits under (an `if` test, a `with` item, a `match` subject, the exception a handler
    catches). A renamed file from a path the suite did not collect has all its tests new. Limits:
    a module-level `pytest.skip(..., allow_module_level=True)` under an `if` is not followed; a
    change to a fixture, helper or conftest selects no test.
    Selection also follows what pytest collects: a test with a case pytest collects at the head
    and did not at the base (same file, old path for a rename; a flag, a branch move, a class table,
    whatever the source form) is selected, and a class test the scan names but pytest skips is
    left out. A test pytest collects that discovery does not know fails the check, naming it. A
    test the marker expression deselects fails it, and so does an unfiltered collection that hangs
    or fails (no answer is not "pytest skips it"). The base side is collected in a worktree of the
    merge base with the head's installed package: a case that only a production table the change
    extends adds is not seen (a stated limit).
    Every subprocess answers to one `--budget` (900 s in the job, 1500 s in the `ppe` step), so the
    check ends with its own message before Actions cancels it; blob reads obey it, and the
    worktree cleanup, which must run after a spent budget, is outside it with each command capped
    at 60 s and one timing out not skipping the rest. An operation reaching its own cap with no
    budget spent says so. `--head` must name the checked-out commit with no tracked changes:
    discovery reads its blobs while mypy and pytest read the working tree. The selected tests
    run three times in a row with `CI=true` on the unmutated code, each run limited to 240 s. A
    run fails if the process fails, if any collected case (each parameter set) has no PASSED
    result, if it reports a case the first collection did not hold, if the collection the repeats
    use lacks a case the first collection held, or if that collection exits nonzero. Results are
    read from pytest's verbose lines by the last outcome word, so a parameter id holding `PASSED`
    is no result. A skip, a deselected case or an uncollected case proves nothing, so a test
    skipped on the CI platform can't pass (a stated limit). The `tests/behaviour/` tests get the
    same three runs in the `ppe` job (`--behaviour`, after the behaviour tests, each run limited
    to 600 s) and must pass alone and after the full suite: run 1 is the whole selection
    together, runs 2 and 3 run each selected test alone. That job runs the pull request's merge
    checkout, so the guard selects from and runs in that tree (`--head HEAD`): a file main renamed
    is found at its new path.
  - **The contract lint until slice 1.** With no `contract/` directory, `contract-lint`
    passes with a visible notice. Once anything exists under `contract/`, `openapi.yaml`
    must exist, declare `openapi: 3.1.x`, and pass the **OpenAPI 3.1** validator, never one
    the document chooses for itself, so a 3.0 contract fails. Every `$ref` must resolve.

  **Check names.** Rulesets match a check by its job name. `ci.yml`'s jobs are `lint`,
  `typecheck`, `test-linux`, `test` (Windows and macOS), `ppe` (S0b; §8.3), `td-test-ids`,
  `mutation`, `contract-lint`, `ip-literals`, `pr-size`, `test-quality` and `test-quality-types`, and its roll-up job **`ci`**
  fails unless every one of them passed
  (`pr-size`, `test-quality` and `test-quality-types` may be skipped on a push to `main`, where there's no pull request). The ruleset
  requires `ci`, not the individual jobs.

  **Order.** `mutation-plan` waits for `test-linux` (tests and coverage), so nothing is mutated
  until both have passed. If `test-linux` fails, `mutation-plan` and so `mutation` are skipped,
  and `ci` fails.

  **Mutation's own jobs** (#239). `mutation-plan` and `mutation-shard` feed `mutation`; `ci`
  doesn't list them, because `mutation` runs unless `mutation-plan` was skipped, and fails unless `mutation-plan`
  succeeded and the shards succeeded. The one exception: a plan with no mutants starts no
  shards, so `mutation-shard` is skipped and `mutation` passes with its notice.

  **The survivor report** (#324, report only). Each shard's score step writes its counts and
  they are uploaded first, under the job's own 60 minutes as before. The shard then reads the
  clock: it keeps 5 minutes back for the upload and the job's closing steps and gives the
  report step what is left, at most 4 minutes, as its timeout; with less than a minute left
  the report and its upload are skipped. The report step lists and classifies the shard's
  surviving mutants, may fail, and uploads them as a separate artifact. The `mutation` job
  scores from the counts alone, as it did before the report. A separate job, `mutation-report`,
  that the `ci` rollup does not need and that may fail, validates the counts again, reads the
  reports from a directory of their own, and adds to the job summary a table of survivors by
  class and the diffs of the first behavioural ones, and writes all of them as the
  `mutation-survivors` JSON artifact. So nothing in the report can fail the score or take the
  job past its limit (60 minutes); the shard report can hold the `mutation` job back by at
  most its 4 minutes and the upload's 2. A shard job notes its end as now + 60 minutes, and
  the budget step keeps 5 minutes back, so the report ends no later than minute 55; the
  report's upload has its own 2-minute allowance after that.
  A report is accepted only for the execution whose counts it read. The report's time budget
  decides whether it is published; the step's own timeout is what ends its work. The data can
  be incomplete: a shard whose report step failed, was skipped or ran out of time, or a
  survivor mutmut produced no diff for. A package whose records number fewer than its
  validated survivors is named incomplete in the summary and the JSON; a survivor without a
  diff is counted in `diff_unavailable`, for all packages together. Where a package's selected
  tests give no usable platform evidence, the classifier keeps its conservative `behavioural`
  class and the shard's log carries a warning; the summary does not name that package.
  Scores use the validated shard counts only, never the report.

  CI runs on every pull request (`opened`, `synchronize`, `reopened`) and on every push to
  `main`, with one run per head: a newer push to the same pull request cancels its run in
  progress, and a body edit starts no run (the waiver rule above). Nor does a retarget to
  another base: push, or close and reopen the PR, to run CI against the new base. The security
  scanners also run weekly on a schedule, to catch newly disclosed vulnerabilities in pinned
  dependencies. Actions are pinned by commit SHA, and dependencies are locked (`uv.lock`).

### 8.5 Review

Each slice is reviewed independently before it merges, by a reviewer who is not its author.
The maintainer approves promotions, changes under `.github/` or `tools/ci/`, and escalations. Another pull request into `main` needs one approval (§7.9).

## 9. Rulings (2026-11-16)

The maintainer ruled on the open questions of revision 1 as follows.

| # | question | ruling | where applied |
|---|---|---|---|
| Q1 | Spill over to a mirror? | Yes, once per eligible machine, and only on Seriatim's own admission 429, never on an upstream 429 | REQ-36, REQ-37 |
| Q2 | Default for an over-limit `num_ctx`? | Reject | REQ-8 |
| Q3 | `num_ctx` on `/v1`? | Reject, with a hint | REQ-9 |
| Q4 | A CPU lane that bypasses the lock? | Dropped in v1 | Non-goals, §7.1 |
| Q5 | An admin scope? | A separate admin key for model management; unknown endpoints need it too | REQ-5, REQ-14 |
| Q6 | TLS by default? | Optional in v1 | REQ-27 (slice S11) |
| Q7 | Compatibility? | Keep the header names and fields existing clients use; document everything else | REQ-43, §7.1 |
| Q8 | S0 without a TD? | Yes | ADR-001 §10 |
| Q9 | PPE in CI? | Yes, as a required check. The host guard applies to local runs only; CI declares itself | §8.3 |
| Q10 | Should maintenance update Seriatim? | No. Seriatim is updated by a verified release (§7.6, §7.7), or by the interim deployment (§7.8) until the follower has passed PPE | REQ-55, §7.6 |
| Q11 | Publish the evaluation? | Yes, cleaned, as `docs/EVALUATION.md` | `docs/EVALUATION.md` |

Two points were raised in review and decided without change. Ollama **0.40.16** is the real
version the evaluation ran. Per-mutant timeouts count as killed, and the whole-run timeout
fails closed (REQ-61).

**Issue #93 (2026-11-23).** The maintainer agreed the design for gateway-triggered model
updates, with three changes, then answered two follow-up questions
(https://github.com/thurlow-research/seriatim/issues/93#issuecomment-7095037459). They are
applied as follows:

| # | ruling | where applied |
|---|---|---|
| 93-1 | A drained node accepts admin pulls | REQ-19a, §6.1a |
| 93-2 | The weekly run covers the local-only check for gateway-run updates; no sidecar route starts a process | REQ-53, REQ-55, §6.1, §6.1a |
| 93-3 | One shared pull-and-verify implementation for `update-models` and the gateway | REQ-54, REQ-54a, REQ-71 |
| 93-4 | Q1: A. The `POST` names the nodes and the models explicitly | REQ-71 (routes, precondition) |
| 93-5 | Q2: A, one rollout at a time per gateway instance; and B, a cross-gateway lock using the sidecars' offline state, is required before more than one gateway is deployed | REQ-71 (one node at a time), ADR-001 D17, T22 |

**Issue #35 (2026-11-23), slice S2.** The maintainer ruled on the questions of TD-slice-2 §10
(https://github.com/thurlow-research/seriatim/issues/35#issuecomment-7109174985). They are
applied as follows. A second ruling
(https://github.com/thurlow-research/seriatim/issues/35#issuecomment-7109496940) settles the
rest, as S2-R8, so every question in TD-slice-2 §10 is ruled:

| # | ruling | where applied |
|---|---|---|
| S2-R1 | Q4: A. Configured keys are always enforced; the hourly `WARNING` fires whenever `ALLOW_UNAUTHENTICATED` is set, with or without keys | REQ-15; TD-slice-2 §2.2, §2.4, §6, A12 |
| S2-R2 | REQ-15's PPE exception: A. `ALLOW_UNAUTHENTICATED` still forces a loopback listen address; the PPE reaches the sidecar through container networking | REQ-15; TD-slice-2 §2.2, §6, §9 (S2-2), A4 |
| S2-R3 | Q6: unknown `/seriatim/*` paths and wrong methods need `admin`, as the contract's `x-seriatim-unknown-endpoint` says | TD-slice-2 §2.3, §4, A7, A8 |
| S2-R4 | Q1: A. Keys are configured in the file only, with no environment form | REQ-23; TD-slice-2 §2.2, §6, A3 |
| S2-R5 | Q7: A. Health reads no credentials | REQ-13, ADR-001 D6; TD-slice-2 §2.1, A8 |
| S2-R6 | Query strings: a credential comes from headers only; the residual risk of a key in a URL is recorded; a test shows query values never reach the log | REQ-13, ADR-001 T3; TD-slice-2 A11 |
| S2-R7 | T11 and T3: no `Access-Control-*` header on any sidecar response; T11's exceptions corrected; a gitleaks rule for the key prefix, added in S2 | REQ-6, ADR-001 T3, T11; TD-slice-2 §7, §9, A14 |
| S2-R8 | Q2, Q3, Q5 and Q8 to Q16 take TD-slice-2's recommended answers. The PPE (the REQ-15 follow-up): A, the flag still forces loopback; `node-a` binds `127.0.0.1` and a `socat` forwarder publishes 11436, within the PPE guard's 4-CPU cap, and the `ppe/` change ships in S2. Gitleaks: a `.gitleaks.toml` that extends the default rules with the `seriatim_` key-prefix rule | REQ-15; TD-slice-2 §6, §7, §9 (S2-2, S2-4), §10 |

**Issue #36 (2026-12-04), slice S3.** The maintainer ruled on the questions of TD-slice-3 §10,
taking every recommendation, Q3 (a) and Q9 (a) as its revision 2 gives them
(https://github.com/thurlow-research/seriatim/issues/36#issuecomment-7405627707). Q17, asked
during S3-2's review, was ruled (a)
(https://github.com/thurlow-research/seriatim/issues/36#issuecomment-7428353897). S3-Rn rules
Qn. They are applied as follows:

| # | ruling | where applied |
|---|---|---|
| S3-R1 | Q1: B. A request's `model` is matched in Ollama's short form (lower case, no `registry.ollama.ai/` or `library/` prefix, `:latest` added) | REQ-8; TD-slice-3 §2.1, N7 |
| S3-R2 | Q2: A. With no limits configured, native routes are not checked; `/v1` always is | REQ-8, REQ-9; TD-slice-3 §3, N8 |
| S3-R3 | Q3: A. The sidecar reads `model` for status and the log even when no check applies, by a parse that never refuses or changes the body | REQ-7, REQ-17, REQ-22, ADR-001 D4; TD-slice-3 §3, N9 |
| S3-R4 | Q4: A. A top-level `num_ctx` on a native route is checked like `options.num_ctx` | REQ-8; TD-slice-3 §2.1, N2 |
| S3-R5 | Q5: A. Top-level keys are read with Go's `encoding/json` folding | REQ-8, ADR-001 T23; TD-slice-3 §2.1, N3, P9 |
| S3-R6 | Q6: A. Any duplicate key at the top level or in `options` is `NUM_CTX_AMBIGUOUS` | REQ-8; TD-slice-3 §2.1, N2 |
| S3-R7 | Q7: A. `options: null` is absent; any other non-object `options` is `NUM_CTX_AMBIGUOUS` | TD-slice-3 §2.1, N2 |
| S3-R8 | Q8: A. `num_ctx: null` is `NUM_CTX_AMBIGUOUS` | REQ-8; TD-slice-3 §2.1, N2 |
| S3-R9 | Q9: A. When the limit check needs `model`, a missing, non-string or empty one is 400 `BAD_REQUEST_BODY`; a model no pattern matches is not limited | REQ-8, §5; TD-slice-3 §2.1, N2 |
| S3-R10 | Q10: A. The limits are set in the TOML file only, as the keys are | REQ-8, REQ-23; TD-slice-3 §2.2, N5 |
| S3-R11 | Q11: A. `max` is 1 to 2³¹−1 | REQ-8; TD-slice-3 §6, N5 |
| S3-R12 | Q12: A. The body is always parsed in a worker thread | TD-slice-3 §2.4, §3, N10 |
| S3-R13 | Q13: A. The PPE's `node-a` reads `ppe/node.toml`, mounted read-only, with a limit for `qwen2.5:0.5b` | §8.3 (Suites); TD-slice-3 §6, P8, P9 |
| S3-R14 | Q14: A. ADR-001 gains threat row T23 | ADR-001 T23 |
| S3-R15 | Q15: A. The 422's log `outcome` is `num_ctx_limit` | TD-slice-3 §2.4, N8 |
| S3-R16 | Q16: A. Only the seven gated inference routes are inspected | TD-slice-3 §3 |
| S3-R17 | Q17: A. S3-3, which starts enforcing the limits, carries the SPEC text for the setting (REQ-8, REQ-23); S3-4 the rest of TD-slice-3 §7 | REQ-8, REQ-23; TD-slice-3 §7, §9 |

**Issue #37 (2026-12-05), slice S4a.** The maintainer ruled on the questions of TD-slice-4a
§10, taking every recommendation
(https://github.com/thurlow-research/seriatim/issues/37#issuecomment-7444414522). Q18, raised
by S4a-1's CI, was ruled (a)
(https://github.com/thurlow-research/seriatim/pull/156#issuecomment-7449179975). S4a-Rn rules
Qn. They are applied as follows:

| # | ruling | where applied |
|---|---|---|
| S4a-R1 | Q1: A. The interface addresses are listed with `ifaddr`, pinned and hash-locked | REQ-19, ADR-001 D7; TD-slice-4a §2.1, X8 |
| S4a-R2 | Q2: A. The first exposure check runs in the lifespan, before the listener opens, so nothing is served until it ends | REQ-19; TD-slice-4a §2.3, X5 |
| S4a-R3 | Q3: A. After a result that isn't a pass the check is repeated after 30 s, after a pass every 300 s, each measured from the check's start | REQ-19; TD-slice-4a §2.1, X6 |
| S4a-R4 | Q4: A. The probe timeout is a setting, `SERIATIM_NODE_EXPOSURE_PROBE_TIMEOUT_S`, default 5 s, at most 30 | REQ-19, REQ-23; TD-slice-4a §2.1, §2.6, X8 |
| S4a-R5 | Q5: A. A probe that fails for any reason other than a refusal or a timeout makes the check incomplete: `unverified` | REQ-19; TD-slice-4a §2.1, X4 |
| S4a-R6 | Q6: A. No non-loopback address at all is a listing failure: `unverified` | REQ-19; TD-slice-4a §2.1, X2 |
| S4a-R7 | Q7: A. One address that accepts makes the node `exposed`, even if another timed out | REQ-19; TD-slice-4a §2.1, X1 |
| S4a-R8 | Q8: A. `EXPOSURE_UNVERIFIED`'s `Retry-After` is the seconds until the next check is due, at least 1 | REQ-19; TD-slice-4a §2.1, X6 |
| S4a-R9 | Q9: A. Both exposure refusals log `outcome: exposure` | REQ-22; TD-slice-4a §2.4, X5 |
| S4a-R10 | Q10: A. The node's `exposure` log lines name the addresses that accepted or failed, in the local log only | REQ-22, ADR-001 T12; TD-slice-4a §2.1, X1 |
| S4a-R11 | Q11: A. Unauthenticated test mode sees status in full | REQ-5, REQ-17; TD-slice-4a §2.2, ST3 |
| S4a-R12 | Q12: A. A status line is `DEBUG` for a 200, like health's, and `ERROR` for an internal error | REQ-22; TD-slice-4a §2.3, ST5 |
| S4a-R13 | Q13: A. Status reads `/api/version` and `/api/ps` on each request, at once, each bounded by `health_probe_timeout_s` | REQ-17; TD-slice-4a §2.2, §2.3, ST5 |
| S4a-R14 | Q14: A. Process tests get a known result from `SERIATIM_NODE_EXPOSURE_FIXTURE`, test mode only | REQ-23; TD-slice-4a §2.1, §2.6, X9 |
| S4a-R15 | Q15: A. A non-loopback listen address is an IP literal, the wildcards included, without a zone, and never the upstream's port | REQ-15; TD-slice-4a §2.6, X7 |
| S4a-R16 | Q16: A. The PPE runs `node-a` as a node: keys generated by `ppe/ppe up` and never committed, no test mode, `0.0.0.0:11436` in the namespace, `fwd-a` removed | §8.3 (Topology); TD-slice-4a §6, P1–P11 |
| S4a-R17 | Q17: A. P11 shows an exposed node with a `socat` listener on the namespace's address at Ollama's port, started and stopped with `docker compose exec` in `dbg-a`, with `node-a` restarted around it | §8.3 (Suites); TD-slice-4a §8, P11 |
| S4a-R18 | Q18: A. An IPv6 link-local `TIMEOUT` doesn't count once another address answered `REFUSED` or `CONNECTED`; it stays in `failed`. Extended by #199 (option a, the maintainer, 2026-12-10): so does an `ERROR` of `ENETDOWN` on an IPv6 link-local address | REQ-19; TD-slice-4a §2.1, X3, X8 |

**Issue #38 (2026-12-07), slice S4b.** The questions of TD-slice-4b §10 were ruled, each
with its recommendation. The review proxy decided Q1 to Q12, Q13's second part, Q14, Q15 and
Q17 to Q21 under the maintainer's rule that a question with a clear best answer is decided
without him
(https://github.com/thurlow-research/seriatim/issues/38#issuecomment-7492508863), and he
overruled none of them. He ruled Q13 (a) and Q16 (a) himself
(https://github.com/thurlow-research/seriatim/issues/38#issuecomment-7493297839). S4b-Rn
rules Qn; S4b-R1 rules this SPEC's open question S4b-Q1. They are applied as follows:

| # | ruling | where applied |
|---|---|---|
| S4b-R1 | Q1 (S4b-Q1): A. The PPE runs the real probes and reports `source: none`; no probe fixture and no test mode there | §8.3 (Models, Suites); TD-slice-4b §6, P12 |
| S4b-R2 | Q2: B. `auto` selects by platform (macOS → Apple; elsewhere NVIDIA if `nvidia-smi` is on PATH, else `none`), and `SERIATIM_NODE_CAPACITY_PROBE` can pin one; a pinned probe that can't run is `unavailable` | REQ-16, REQ-23; TD-slice-4b §2.1, M12 |
| S4b-R3 | Q3: D. `SERIATIM_NODE_CAPACITY_PROBE_TIMEOUT_S` (`0 < t ≤ 30`, default 10) bounds the whole measurement, and each command also stops at REQ-16's 2 s | REQ-16, REQ-23; TD-slice-4b §2.1, M14, CP1 |
| S4b-R4 | Q4: A. "Retries up to 3 times" is three retries: at most 4 attempts, within the deadline | REQ-16; TD-slice-4b §2.2, M7 |
| S4b-R5 | Q5: A. Measured on demand, cached at most 5 s from the measurement's end, one measurement shared by concurrent requests, failures cached too | REQ-16; TD-slice-4b §2.1, M14, CP2 |
| S4b-R6 | Q6: A. Synchronous probes in a daemon thread per measurement, with a bounded `Popen` and an `httpx.Client` of their own for `/api/ps` | REQ-16; TD-slice-4b §2.1, §2.4, M14, CP4, CP8 |
| S4b-R7 | Q7: A. The NVIDIA probe reads `/api/ps` itself, at step 3 of each attempt | REQ-16; TD-slice-4b §2.2, M3, M7 |
| S4b-R8 | Q8: A. The tree lookup supports the Service Control Manager and systemd; launchd is not built, and `SERIATIM_NODE_OLLAMA_SERVICE` keeps its macOS default for REQ-53 | REQ-16, REQ-53; TD-slice-4b §2.4, CP7 |
| S4b-R9 | Q9: A. Five modules: `capacity.py`, `probe_raw.py`, `nvidia.py`, `apple.py`, `host.py` | TD-slice-4b §1, §2 |
| S4b-R10 | Q10: A. `SERIATIM_NODE_CUDA_VISIBLE_DEVICES`' form is checked at load (exit 2); an unmatched or `MIG-` entry is found by the probe (`unavailable`) | REQ-16, REQ-23; TD-slice-4b §2.6, M8, CP1 |
| S4b-R11 | Q11: A. The sidecar keeps a copy, `SERIATIM_NODE_CUDA_DEVICE_ORDER`, checked against the service by REQ-53; indices without `PCI_BUS_ID` exit 2 | REQ-16, REQ-23, REQ-53; TD-slice-4b §2.6, M8, CP1 |
| S4b-R12 | Q12: A. `pci.bus_id` is appended to both inventory queries; any bracketed `used_memory` is unknown, and any bracketed inventory memory field is malformed | REQ-16; TD-slice-4b §2.2, M3, M17 |
| S4b-R13 | Q13: A, on the condition its recommendation set on the recordings. Fixtures are recorded with `seriatim-capture` on real nodes for every shape the fleet has, the others derived by a stated edit; second part: A, only shapes whose expected report carries a memory figure appear at more than one memory size | §8.1; TD-slice-4b §2.7, M15 |
| S4b-R14 | Q14: A. One fixture file per group, each a map of named cases | §8.1; TD-slice-4b §9, App. A, M15 |
| S4b-R15 | Q15: A. `psutil` pinned and hash-locked everywhere; `pyobjc-framework-Metal` a dependency on `sys_platform == 'darwin'`; `types-psutil` a dev dependency | REQ-16, §7.4, ADR-001 D7, T14; TD-slice-4b §7 |
| S4b-R16 | Q16: A. Capacity is shown whole to every key; a risk the maintainer accepted | REQ-5, ADR-001 T12; TD-slice-4b §2.5, CP2 |
| S4b-R17 | Q17: A, A. An `event: capacity` line on change only (`WARNING` for `unavailable` or a transition) and a once-per-PID line for an unexpected name; `sysctl` read through `sysctlbyname` | REQ-22; TD-slice-4b §2.3, §2.8, M14, CP4 |
| S4b-R18 | Q18: A. A cross-check that fails on every attempt while the inventories agree reports the last attempt's fallback with `attribution cross-check failed`, `transition` unset | REQ-16; TD-slice-4b §2.2, M6, M7 |
| S4b-R19 | Q19: A. When no attempt agreed and the outcomes are mixed, the last complete attempt decides | REQ-16; TD-slice-4b §2.2, M7 |
| S4b-R20 | Q20: A. The name cross-check compares the process rows' `process_name` of tree PIDs | REQ-16, REQ-22; TD-slice-4b §2.2, M2 |
| S4b-R21 | Q21: A. `pip-audit` runs on `ubuntu`, `macos` and `windows`, each auditing its own platform's export | §7.9; TD-slice-4b §7 |

## 10. Open questions

None remain from revision 1. New questions found during implementation are raised in that
slice's TD, with a recommendation, the options and the risks.
