# TD — Slice 3: the `num_ctx` policy

**Status:** ruled. **Date:** 2026-12-04. The design for ADR-001 §10's S3 row. The maintainer
ruled on all 16 questions of §10 on #36 (issuecomment-7405627707), taking every recommendation, Q3 (a)
and Q9 (a) as revision 2 gives them. The rulings are recorded as S3-R1 to S3-R16: S3-Rn rules
Qn, with its recommendation (§10).

**Revision 2** answered the pre-review on #130 (Go's folding, N6's oracle, Q9, Q3's
amendment, §2.2, the S3-2 guard, `app.py`, A7 and C1). S3-1 and S3-2 record the details their
code fixes in §2.1 ("Fixed by S3-1", "Fixed by S3-2"), S3-3 in §2.4 ("Fixed by S3-3"), and
S3-4 in §8 ("Fixed by S3-4"). **All four PRs of §9 are done.**

Enforced: yes

(The `td-test-ids` check, SPEC REQ-63, reads this line. S3's code ships as the PRs in §9.
Each PR marks the tests of the IDs its §9 row gives it with `@pytest.mark.td("<ID>")`. The
**last** one, S3-4, set this line to `yes`, so every ID of §8 must now have a passing test:
N1 to N10 run in `test-linux` and `test`, P8 and P9 in the `ppe` job; IDs are discharged from
the `test-linux` and `ppe` reports only.)

**Implements:**
- SPEC REQ-8: the per-pattern limit, the overlap check, and the strict inspection;
- SPEC REQ-9: `num_ctx` on `/v1`;
- SPEC REQ-7: reading never changes the bytes;
- SPEC REQ-17: the holder's `model`, which S3 records and S4a shows;
- SPEC REQ-22: the `model` log field;
- SPEC REQ-23: the `num_ctx_limits` setting.

**Architecture:** ADR-001 D4 (byte-for-byte passthrough; `num_ctx` rejected, never changed),
D7 (standard library only: `json`, `re`).

**Not in this slice:**
- `/seriatim/status`, which shows the slots and their holders (REQ-17; S4a). S3 puts `model`
  in the holder record for S4a to read;
- the gateway's routing on `model` and its reroute on `num_ctx_limit` (REQ-32, REQ-37; S7);
- the context Ollama uses when a request sets no `num_ctx` (a model's `PARAMETER num_ctx`, or
  `OLLAMA_CONTEXT_LENGTH`). REQ-8 limits what a request asks for, not Ollama's default. §7
  records this as a residual risk;
- reloading limits without a restart.

**Still not deployed.** S1 to S3 are not deployed to GPU nodes (TD-slice-1, "Exposure before
S4a"). S4a lifted that barrier (TD-slice-4a, "Deployable after S4a").

## 1. Files

| # | File | Change |
|---|---|---|
| 1 | `node/seriatim_node/num_ctx.py` (new) | `fold()`, `parse_body()`, `inspect()`, `normalise_name()`, `Pattern`, `Limits` and `overlaps()` (§2.1) |
| 2 | `node/seriatim_node/config.py` | the `num_ctx_limits` setting, its validation and the overlap check (§2.2, load step 8) |
| 3 | `node/seriatim_node/gate.py` | `HolderInfo.model`, and `Lease.set_model()` (§2.3) |
| 4 | `node/seriatim_node/proxy.py` | the inspection step between reading the body and sending it, the `BodyRefused` replies, and the `model` log field (§2.4) |
| 5 | `node/seriatim_node/app.py` | the lines the dispatcher logs itself (auth refusals, `/seriatim/*` replies) carry `model: null` (§2.4); S3-2's `main()` guard, removed in S3-3 (§9) |
| 6 | `tests/node/test_num_ctx.py` (new) | N1 to N7; S3-3 replaces the guard's test with one that `main()` serves with limits |
| 7 | `tests/node/test_http_num_ctx.py` (new) | N8 to N10 |
| 8 | `tests/node/harness.py` | `make_settings(num_ctx_limits=…)`; `limit_tables` quotes `pattern` with `json.dumps` (S3-3) |
| 9 | `tests/node/test_http.py` | L1's field list gains `model`; H24's note says it runs with no limits; HL9 and `REFUSALS` gain `model: null` (Appendix B) |
| 10 | `tests/node/test_gate.py` | G6 shows the holder's `model` |
| 10a | `tests/node/test_streaming.py` | S16's "with-the-end" outcome (Appendix B; S3-3) |
| 11 | `tests/node/test_config.py` | C1's `model_dump()` gains `num_ctx_limits: ()` (Appendix B) |
| 12 | `tests/node/test_http_auth.py` | A7 sends `{}` to the gated `/v1` pairs (Appendix B) |
| 13 | `tests/behaviour/test_sidecar.py` | P8 and P9 |
| 14 | `ppe/compose.yaml` and `ppe/node.toml` (new) | `node-a` reads a config file with limits (§6, Q13) |
| 15 | `.env.example` | limits are set in the TOML file, never in the environment |
| 16 | `docs/design/TD-slice-1.md` and `TD-slice-2.md` | the rows S3 changes (Appendix B) |
| 17 | `docs/design/TD-slice-3.md` | the details fixed by the code, and `Enforced: yes` in S3-4 |

**No new dependency.** The contract already has the three codes, `limit`, `hint` and
`Slot.model`, so **no contract change** either. The SPEC and ADR changes are in §7.

## 2. Modules and functions

### 2.1 `num_ctx.py`

Pure functions, with no I/O, so N1 to N7 test them directly.

#### Why the check must read keys the way Ollama does

Ollama decodes a request with Go's `encoding/json` into a struct (`ChatRequest`,
`GenerateRequest`, `EmbedRequest`, and so on), through gin's `ShouldBindJSON`.

**The build this was checked against.** Ollama 0.40.19 (the PPE pin):
- its `go.mod` says `go 1.26.10`, and its Dockerfile builds with that toolchain;
- the Dockerfile sets no `GOEXPERIMENT` and no build tags;
- Go 1.26.10's experiment baseline does not include `jsonv2`, so `encoding/json` is the v1
  implementation, with `fold.go` (`//go:build !goexperiment.jsonv2`).

The v2-backed `encoding/json` (`GOEXPERIMENT=jsonv2`) matches names differently, and this TD
does not cover it. A pin move re-checks these three facts, and P9 is the run-time proof.

Two rules of that decoder decide what Ollama actually uses. The check must follow them, or a
request can carry a `num_ctx` that the check never sees:

1. **Top-level field names are matched case-insensitively.** Go prefers an exact match but
   accepts a folded one, so `"OPTIONS"`, `"Options"` and `"optionſ"` (long s) all fill
   `options`. Go's `foldName` upper-cases ASCII letters and maps every other rune to
   `foldRune(r)`, the smallest rune in `r`'s `unicode.SimpleFold` orbit.
   - Only two non-ASCII runes have an ASCII letter in their orbit: `ſ` (U+017F, orbit
     `S s ſ`) → `S`, and `K` (U+212A, Kelvin, orbit `K k K`) → `K`.
   - `ı` (U+0131) and `İ` (U+0130) are their own orbits. Go 1.26.10's `caseOrbit` table maps
     each to itself, because only the Turkic mappings relate them to `i`. So `optıons` is
     **not** `options` to Ollama.

   P9 shows real Ollama using a folded `options`.
2. **A repeated field is decoded again, and the last one wins.** For `options`, which is a
   map, Go merges the second object into the first. `{"options":{"num_ctx":1},"options":{}}`
   therefore runs with `num_ctx` 1, and `{"options":{"num_ctx":1},"OPTIONS":{"num_ctx":99999}}`
   runs with 99999.

Inside `options`, Ollama's `Options.FromMap` looks each key up **exactly** (`num_ctx`, never
`NUM_CTX`). A top-level `num_ctx` is not a field of any native request, so Ollama ignores it
(Q4).

#### Functions

```python
def fold(key: str) -> str
```
Go's folding, as above: ASCII letters upper-cased; `ſ`→`S` and `K`→`K`; every other character
unchanged. That is exact for the purpose here: a key folds to one of the ASCII names `MODEL`,
`OPTIONS` or `NUM_CTX` under this function exactly when it does under Go's. Every other
non-ASCII rune folds to a non-ASCII one in Go, so it can't match an ASCII name.

`fold` is not Python's `str.upper()`, which maps `ı` to `I`. N3 checks:
- the two runes;
- that `ı` and `İ` stay non-ASCII;
- that no other code point folds to ASCII.

The sidecar would be safe if it also folded `ı`, because that only refuses more. But it
would refuse bodies Ollama reads plainly, and P9 would then prove the wrong rule.

```python
class BadBody(ValueError): ...  # → 400 BAD_REQUEST_BODY


class Ambiguous(ValueError): ...  # → 400 NUM_CTX_AMBIGUOUS


class Unsupported(ValueError): ...  # → 400 NUM_CTX_UNSUPPORTED_ROUTE


class OverLimit(ValueError):  # → 422 NUM_CTX_EXCEEDS_LIMIT
    limit: int
```

```python
def parse_body(body: bytes) -> Parsed
```
The strict parse:
- the bytes must be UTF-8 (strict decoding; no BOM). Python's `json.loads(bytes)` would
  guess UTF-16 or UTF-32, but Go reads UTF-8 only;
- standard JSON only: `NaN`, `Infinity` and `-Infinity` are refused (`parse_constant`
  raises);
- a nesting depth that exhausts Python's recursion limit is refused (`RecursionError` is
  caught);
- the top level must be an object.

Any of these failures raises `BadBody`. `object_pairs_hook` keeps every object's pairs in
order, so duplicates are seen. `Parsed` holds:
- `top`: the top-level pairs;
- `options`: the pairs of the one `options` value, if it is an object;
- `model`: the `model` string, if there is exactly one folded `model` key and its value is a
  non-empty string, otherwise None.

```python
def inspect(parsed: Parsed, *, v1: bool, limits: Limits | None) -> None
```
The checks, in this order. The first that fails raises:

1. **Duplicates (`Ambiguous`):**
   - two top-level keys that are equal exactly, or that fold to the same one of `MODEL`,
     `OPTIONS` or `NUM_CTX`;
   - two keys inside `options` that are equal exactly.

   This is SPEC REQ-8's "duplicate JSON keys at any level the check reads". The levels are
   the top and `options`; duplicates deeper down (in `messages`, say) are not read (Q6).
2. **`options` (`Ambiguous`):** `null` counts as absent, as it does in Go (Q7). Any other
   non-object value is `Ambiguous`.
3. **Placement (`Ambiguous`):** `num_ctx` both at the top level (folded) and in `options`
   (exact), even with equal values.
4. **Type (`Ambiguous`):** the value present must be a JSON integer above 0. A Python `int`
   that is not a `bool`, so `true`, `4096.0`, `4.096e3`, `"4096"`, `null`, `0` and `-1` are
   all `Ambiguous` (Q8).
5. **Route (`Unsupported`):** on `/v1/*`, any `num_ctx` at all.
6. **Model (`BadBody`):** with limits configured, a native route, and a `num_ctx` present,
   the limit check needs `model`. If `model` is missing, not a string, or empty, the result is
   400 `BAD_REQUEST_BODY`, as SPEC §5's failure table says ("`model` missing or not a string
   … when a check needs the body") (Q9).
   - With no `num_ctx`, or on `/v1`, no check needs `model`, so it may be absent. S1's S17
     posts `{}` to `/v1/chat/completions`, and that still passes.
7. **Limit (`OverLimit`):** `model` matched to a pattern (`Limits.limit_for`), and the value
   above that pattern's `max`. A model that matches no pattern is not limited (Q9).

`inspect` is called only when a check applies (§3). Nothing in it changes `parsed` or the
body.

**Fixed by S3-1** (§1 row 17):
- **`parse_body`** also refuses, as `BadBody`, an empty body, trailing data after the object,
  and a number past Python's 4300-digit integer limit. gin's decoder reads only the first
  value, so Go may accept the last two; refusing them only refuses more, and never lets a
  `num_ctx` through unread. A UTF-8 BOM is refused by `json.loads` itself.
- **The parse keeps objects as pairs.** Each object is held as its key-value pairs, in order,
  so a nested `options` value can be told from an array. `Parsed.options` is None when there
  is no folded `options` key, more than one, or one whose value is not an object.
- **Step 1** checks a key that folds to `MODEL`, `OPTIONS` or `NUM_CTX` by its folded form,
  and any other key exactly. So `stream` and `STREAM` are not duplicates (Q6 names exact
  keys), while `options` and `optionſ` are.
- **The messages** each exception carries are fixed text that never echoes a key or a value,
  except `OverLimit`'s, which is Appendix A's: "num_ctx <n> is over this node's limit for
  <model>", with the request's raw `model` (from S3-3, cut to 256 characters: §2.4).
  `OverLimit.limit` is the pattern's `max`.
- **`Limits`, in S3-1,** is a `typing.Protocol` with `limit_for` only, so `inspect` has its
  final signature. S3-2 replaces it with the class above.

```python
def normalise_name(name: str) -> str
```
A model name in Ollama's short form (Q1):
1. ASCII-lower-cased;
2. without a leading `registry.ollama.ai/`, then without a leading `library/`;
3. with `:latest` added when the last `/`-segment has no `:`.

So `Llama3`, `library/llama3` and `registry.ollama.ai/library/llama3:latest` all become
`llama3:latest`; `hf.co/Org/Repo:Q4_K_M` becomes `hf.co/org/repo:q4_k_m`. This is how Ollama
resolves a name, and how `/api/tags` lists it.

```python
@dataclass(frozen=True)
class Pattern:
    text: str  # in normal form, with `*` as the only wildcard
    max: int
    def matches(self, name: str) -> bool  # `name` already normalised; `*` matches any run, `/` included

class Limits:
    def __init__(self, patterns: Sequence[Pattern]) -> None  # raises ValueError on an overlap
    def limit_for(self, model: str) -> int | None
```
`limit_for` normalises `model`, then returns the `max` of the one pattern that matches, or
None. At most one can match, because `Limits` refuses overlapping patterns.

```python
def overlaps(a: str, b: str) -> bool
```
**The deterministic overlap test (REQ-8).** Two patterns overlap when some name matches both.
- **The method.** Each pattern is a small automaton, with one state per position and a
  self-loop on `*`. `overlaps` searches their product breadth-first.
- **The alphabet.** Every literal character of either pattern, plus one symbol standing for
  "any other character". That is enough: a character that appears in neither pattern can
  only be consumed by a `*`, in both automata alike.
- **The result.** It is true exactly when the product reaches both end states together.
  It takes O(|a|·|b|·|alphabet|) time, with no backtracking, and the same answer every run.

So `qwen2.5:*` and `qwen*` overlap (on `qwen2.5:x`), and `*:q4*` and `llama3*` overlap (on
`llama3:q4`). `qwen2.5:*` and `llama3:*` don't. `*` overlaps every pattern, so `*` can only be
the sole pattern.

**N6's oracle, and why it is sound.** If two patterns share a name, they share one of length
at most `lit(a) + lit(b)`, where `lit` counts a pattern's literal (non-`*`) characters.
- Take a shortest shared name. If one of its characters were matched by a `*` in both
  patterns, deleting it would leave a shorter name that both patterns still match. So every
  character is matched by a literal of at least one pattern.
- Each literal matches at most one character of the name, so the name has at most
  `lit(a) + lit(b)` characters.
- Each character equals a literal, so names over the patterns' own literal characters are
  enough.

N6's brute force therefore enumerates every name over `{a, b, :}` of length up to
`lit(a) + lit(b)`, and nothing shorter is assumed. With patterns of up to 5 characters, that
is at most 10, or about 88 000 names for the worst pair. `aaaaa*` and `*bbbbb`, which share
only `aaaaabbbbb` and longer names, are in N6's fixed table.

**Fixed by S3-2** (§1 row 17):
- **`overlaps`' alphabet** is the literal characters of the two patterns only. The "any other
  character" symbol never changes the answer: by N6's proof, a shortest shared name has only
  characters that some literal matches. `shared_name(a, b)` returns such a shortest name, or
  None, and `overlaps(a, b)` is `shared_name(a, b) is not None`.
- **`Pattern.matches`** finds the literal runs between the `*`s from left to right with
  `str.find`. That is exact for a `*`-only pattern and never backtracks, so a long `model`
  costs time linear in its length.
- **The tag rule.** In "its last segment has a `:` unless it contains a `*`", "it" is the
  last `/`-segment. So `*/repo` must be written `*/repo:latest`: as written it could match no
  name, since every normalised name ends in a tag.
- **`limit_for("")`** is None, even with `*` as a pattern, as N7 asks, although
  `normalise_name("")` is `:latest`. `inspect` never asks about an empty name.
- **Where each check runs.** `max`'s type and bounds, missing fields and unknown keys are
  checked as the settings are built (load step 3), as for `keys`, so an unknown key goes
  through `_where()`. `max` is a strict integer there, so `"1"`, `1.0` and `true` are refused.
  Step 8 builds `Limits`, which checks each pattern's form, the count, uniqueness and
  overlaps. It also checks `max`'s bounds, for a `Limits` built without `load_settings`, and
  raises `LimitsError` (a `ValueError`), whose `where` names the table.
- **The messages.** `SERIATIM_NODE_NUM_CTX_LIMITS[i].pattern` says the pattern does not
  match `^[a-z0-9_.:/*-]{1,200}$`, or is not in normal form (with the normal form, when
  that passes the form check: §2.4, "Fixed by S3-3"), or is
  repeated, or overlaps `[j]` (naming both and a shared name). `[i].max` and
  `[i].<unknown field>` carry pydantic's message. The form check runs on the pattern with its
  ASCII letters lower-cased, so upper case gets the normal form rather than a character
  error. A list over 256 tables, and the variable in the environment, are named as the whole
  list (`SERIATIM_NODE_NUM_CTX_LIMITS: …`), as the keys are.
- **The guard's message** is `SERIATIM_NODE_NUM_CTX_LIMITS: limits are configured, but this
  build does not enforce them yet (TD-slice-3 S3-3)`.

### 2.2 `config.py`

- **The setting:** `num_ctx_limits: tuple[NumCtxLimit, ...] = ()`, from the TOML file only, as
  `keys` is (Q10).
  - `SERIATIM_NODE_NUM_CTX_LIMITS` in the environment → exit 2.
  - Each table has `pattern` and `max`, and no other key.
- **Errors use the existing `_where()` prefix:** `SERIATIM_NODE_NUM_CTX_LIMITS[i].max`, for
  example. An unknown key in a table is shown as `<unknown field>`, as for `keys`. It is
  never named, because `_where()` can't tell a limits table from a keys table, and keys must
  never be echoed. `pattern` values may be named: they are not secrets.
- **The load steps.** The new check is step 8. The startup warning moves from step 8 to
  step 9, and stays last, after every check has passed.
- **Load step 8,** after the keys (step 7). It builds `Limits`, which checks:
  - **the form:** each `pattern` matches `^[a-z0-9_.:/*-]{1,200}$` and is in normal form.
    That means no upper case and no `registry.ollama.ai/` or `library/` prefix. Its last
    segment has a `:` unless it contains a `*`, so `llama3` must be written `llama3:latest`.
    A pattern not in normal form is refused, and the message gives the normal form when
    that itself passes the form check (§2.4, "Fixed by S3-3");
  - **the bounds:** `max` is an integer, 1 ≤ max ≤ 2³¹−1 (Q11);
  - **the count:** at most 256 patterns, each one unique;
  - **no overlap:** no two patterns overlap (§2.1). The `ConfigError` names both patterns and
    a name they share.

  Each failure exits 2, naming `SERIATIM_NODE_NUM_CTX_LIMITS[i].<field>`, as the keys
  errors do.
- **`Settings.limits()`** returns the `Limits`, or None when there are none. With None,
  nothing is checked (REQ-8).

### 2.3 `gate.py`

- `HolderInfo` gains `model: str | None = None`: the request's `model` as sent, not
  normalised, but cut to 256 characters, with lone surrogates as U+FFFD (§2.4, "Fixed by
  S3-3"; #209).
- `Lease.set_model(model: str | None)` replaces the holder's info with
  `dataclasses.replace(info, model=model)`. It is called once, after the parse (§3). It is
  synchronous and runs on the event loop, like every other gate method, so no lock is needed.
- `slots()` returns the model unchanged. `overdue()` and the rest are unchanged.

### 2.4 `proxy.py`

- **`BodyRefused(code, message, extra)`**, a new outcome error. `_error_reply` maps it to its
  code, and `_log_outcome` maps it to:
  - `rejected` at `INFO` for the three 400s;
  - `num_ctx_limit` at `INFO` for the 422.
- **The gate header.** The 422 carries `X-Seriatim-Gate: refused`, as the SPEC's failure table
  and REQ-37 require (the gateway tries the next node). The 400s carry `acquired`, as the 408 and 413
  read after admission already do. The existing mapping gives both, with no branch for
  `BodyRefused`: `app.py`'s `_FIXED_GATE` already forces `refused` for
  `NUM_CTX_EXCEEDS_LIMIT`, and `_finish_response` already sends `acquired` under a lease.
- **The parse's bound (Q12).** The parse runs in a worker thread, but CPython's C JSON scanner
  holds the GIL until it calls back into Python, and `object_pairs_hook` calls back once per
  object. So a large flat array or a long string still stalls the event loop for one whole
  parse: about 0.4 to 0.6 s for a 32 MiB flat array. That is the bound, not zero: health and
  the other requests wait at most one parse, and the hold limit or a disconnect that falls
  during it takes effect at the first await after it (N10).
- **The slot.** Nothing was sent, so `sent_upstream` stays false, and `_end` frees the slot
  with **no drain** (REQ-10, "Rejected before Ollama"). No new path is needed in `_end`.
- **The log line** gains `model` after `client`: the holder's model (cut to 256 characters,
  "Fixed by S3-3"), or `null`.
  - The lines `app.py` logs itself never reach the proxy, so they carry `model: null`. These
    are the auth refusals, the `/seriatim/*` 404 and 405 replies, and `_health_route`'s own
    line for `GET /seriatim/health`.
  - Every request line then has the same fields (L1).

**Fixed by S3-3** (§1 row 17):
- **`Proxy`** takes the limits as an argument, `None` by default. The dispatcher builds them
  once with `Settings.limits()`, and `create_app` refuses limits that `load_settings` would
  refuse (a `Settings` built directly) with a `ConfigError` named like step 8's, as it does
  for keys.
- **The check** is `Proxy._check_body`, called only for the seven `GATED_INFER` pairs, right
  after the body is read whole. Its first await after the parse is an explicit checkpoint, so
  a hold limit or disconnect that fell during a GIL-holding parse ends the request there, with
  nothing sent, even when anyio delivers the cancellation late (to a task whose awaited result
  is already in, anyio cancels at the task's next await).
- **The replies' messages** are the exceptions' own (§2.1, "Fixed by S3-1"). The
  `NUM_CTX_UNSUPPORTED_ROUTE` hint is §4's text.
- **`Lease.set_model`** updates the slot's holder only while the lease has not ended, so a late
  call can never overwrite a newer lease's holder; a stuck slot keeps the model.
- **Pre-`classify` lines** (the 505, the `Transfer-Encoding` and `Content-Length` 400, the
  missing raw path's 500 and `BAD_PATH`) have no `path` or `client`, so they get no `model`
  either. Every line that has `client` has `model` after it.
- **The "write …" suggestion** in a `[i].pattern` message is given only when the suggested
  pattern itself passes the form check (§2.2's characters and length, and its own normal
  form). `library/library/llama3:8b` and a 200-character untagged pattern get the message
  without one.
- **`harness.limit_tables`** writes `pattern` with `json.dumps`, as it does `max`, so a pattern
  holding `"` or `\` reaches the pattern check.
- **`model` is cut before it is stored, logged or echoed** (a review fix of S3-3, from #144's
  pre-review, review 6199342543). A body may be up to `max_body_bytes`, so a raw `model` could
  make a huge holder string, log line or 422 body. `num_ctx.shown_model` keeps the first
  `MODEL_SHOWN_MAX` (256) characters, counted as code points, not bytes, and adds `…`
  (U+2026) when the value is longer. It also replaces each lone surrogate with U+FFFD (#209):
  a `"\ud800"` escape is valid JSON, and `json.loads` keeps it as a surrogate that UTF-8
  can't encode, so status's `JSONResponse` would fail while that request held the slot. Go's
  decoder reads the escape as U+FFFD, so the shown value is the name Ollama sees, and the
  replacement keeps the length. The holder (§2.3), the log line's `model` and
  `OverLimit`'s message, which is the 422's `error` (§4), all use it, so they agree. The match
  (`Limits.limit_for`) reads the whole value, and the body is sent unchanged (REQ-7). The
  422's `hint` names only the `max`, and the config's "write …" suggestion only a pattern
  that passes the form check (at most 200 characters), so neither needs a cut.

## 3. Request flow

S3 adds one step to TD-slice-1 §3.3, between "read the body" and "send it upstream". It
applies only to the seven `GATED_INFER` pairs: `/api/generate`, `/api/chat`, `/api/embed`,
`/api/embeddings`, `/v1/chat/completions`, `/v1/completions` and `/v1/embeddings` (Q16).

1. The body has been read whole by `read_body`, as in S1. Blob uploads are streamed and
   never inspected (they are `ungated` or `admin`).
2. **Parse, in a worker thread:** `parsed = await anyio.to_thread.run_sync(parse_body, body,
   abandon_on_cancel=True)`. A body can be 64 MiB (`max_body_bytes`), and parsing it on the
   event loop would stall every other request, health included (Q12; N10).
   - With `abandon_on_cancel`, a cancellation doesn't wait for the thread. So the hold limit
     and a disconnect end the request at once, and the slot is freed with no drain, because
     nothing was sent.
   - The abandoned parse finishes on its own, and is bounded by the body size.
3. **Record the model:** `lease.set_model(model)` and `where["model"] = model`, where `model`
   is `shown_model(parsed.model)`, cut to 256 characters (§2.4, "Fixed by S3-3"). If the parse
   failed, or the body has no one `model` string, the model stays None.
4. **Decide whether a check applies:**
   - on `/v1/*`, always (REQ-9 has no condition);
   - on the native routes, only when limits are configured (REQ-8: "With no limits
     configured, nothing is checked") (Q2).
5. **If a check applies:**
   - a `BadBody` from step 2 becomes 400 `BAD_REQUEST_BODY`;
   - otherwise `inspect(parsed, v1=…, limits=…)` runs, and each exception it raises becomes
     its reply.

   **If no check applies,** a parse failure is ignored (Q3): the body goes to Ollama
   unchanged, as in S1 (H24).

   **On `/v1`, an empty or non-JSON body is 400 `BAD_REQUEST_BODY`,** because REQ-9's check
   needs it (REQ-8's last rule). Ollama refuses such a body too. S2's A7 sent empty `/v1`
   bodies, so it changes (Appendix B).
6. **Send** the **original bytes**, never a re-serialisation (REQ-7). The parse result is
   used only for the decision.

## 4. Error mapping

| Condition | Reply | `X-Seriatim-Gate` | log `outcome` | slot |
|---|---|---|---|---|
| The body is not UTF-8, not JSON, too deep, `NaN`, or not an object, while a check applies; or `model` is missing, not a string, or empty when the limit check needs it (§2.1 step 6) | 400 `BAD_REQUEST_BODY` | `acquired` | `rejected` | freed, no drain |
| A duplicate key, a bad `options`, both placements, or a bad `num_ctx` type | 400 `NUM_CTX_AMBIGUOUS` | `acquired` | `rejected` | freed, no drain |
| `num_ctx` on `/v1/*` | 400 `NUM_CTX_UNSUPPORTED_ROUTE`, `hint`: "use the native /api/chat (or /api/generate, /api/embed) with options.num_ctx" | `acquired` | `rejected` | freed, no drain |
| Over the pattern's `max` | 422 `NUM_CTX_EXCEEDS_LIMIT`, `error`: "num_ctx <n> is over this node's limit for <model>", with `model` cut to 256 characters and `…` (§2.4, "Fixed by S3-3"), `limit`: the `max`, `hint`: "lower num_ctx to at most <max> on this node" | `refused` | `num_ctx_limit` | freed, no drain |

Each reply is `replay_safe: true` and `retryable: false` (the contract's table), and closes
the connection only if the body was still unread, which it never is here.

## 5. Behaviour fixed in this TD

- **The bytes.** Reading never changes them (REQ-7). N8 compares `fake_ollama`'s recorded bytes
  with the bytes sent, for every accepted request in N1 to N9. P8 does the same on the wire.
- **The order.** S3's step comes after everything S1 and S2 decide first: auth, the gate,
  the body limit and the body timeout. A request refused at admission (429, 503) never has
  its body read, so it is never inspected (B3).
- **Unknown gated pairs and `/api/create`** are never parsed. Their holder's `model` is None.

## 6. Configuration

```toml
[[num_ctx_limits]]
pattern = "qwen2.5:*"
max = 32768

[[num_ctx_limits]]
pattern = "llama3.1:8b"
max = 16384
```

| key | rule |
|---|---|
| `num_ctx_limits` | 0 to 256 tables, only in the TOML file; `SERIATIM_NODE_NUM_CTX_LIMITS` in the environment → exit 2 (Q10) |
| `num_ctx_limits[].pattern` | `^[a-z0-9_.:/*-]{1,200}$`, in normal form (§2.2), unique, overlapping no other (§2.1) |
| `num_ctx_limits[].max` | integer, 1 to 2³¹−1 (Q11) |
| any other key in a table | exit 2; the key is shown as `<unknown field>`, never named (§2.2) |

**PPE.** `node-a` gets `SERIATIM_NODE_CONFIG=/opt/seriatim-config/node.toml`, read-only, from
the new `ppe/node.toml` (Q13). It sets `qwen2.5:0.5b` to 32768, which covers P1's 30000, and
leaves the other two models unlimited.

## 7. SPEC and ADR changes (with the code)

S3-R17 split these between two PRs. **S3-3**, which starts enforcing the limits, carries the
SPEC text for the setting: REQ-8's setting, normal form, overlap and folding bullets, and
REQ-23's file-only rule. **S3-4** carries everything else below. **Both are done:** S3-4 also
added SPEC §9's rulings table for S3-R1 to S3-R17, P8–P9 to §8.3's suites, and the §5 wording
of "Fixed by S3-4" (§8).

- **SPEC REQ-8.** Name the setting and its file-only rule. State the normal form, the overlap
  test and Go's folding (S3-3). Give the tests: N1–N10, P8, P9 (S3-4 adds P8 and P9).
- **SPEC REQ-7 and ADR-001 D4 (Q3 (a), S3-R3).** Both say a body is read only to apply
  REQ-8 and REQ-9 (and, on the gateway, to read `model`). Q3 (a) also reads `model` for the
  holder (REQ-17) and the log (REQ-22) when no check applies. Each gains: "and on the sidecar
  to record `model` for status and the log, by a parse that never refuses or changes the
  body".
- **SPEC REQ-9.** Tests: N4, N8.
- **SPEC REQ-22.** The `model` field, with S3-3's 256-character cut (§2.4, "Fixed by S3-3").
- **SPEC REQ-23.** `num_ctx_limits` is set in the file only, as `keys` is (S3-3).
- **ADR-001 threat model, a new row T23** (Q14):

  | | |
  |---|---|
  | **Threat** | DoS: a context too large for the GPU |
  | **Vector** | a large `num_ctx`, sent openly or hidden by a duplicate or a folded key |
  | **Controls** | the limits; strict inspection that follows Go's decoding (§2.1) |
  | **Residual risk** | Ollama's own default context isn't checked; an admin key can `copy` a model to a name no pattern covers, unless `*` is the sole pattern; a limit is per node |

## 8. Tests to write (exact)

| id | test | REQ |
|---|---|---|
| N1 | `parse_body` → `BadBody` for `{"a":`, the invalid UTF-8 `\xff\xfe`, a UTF-8 BOM, UTF-16 JSON, `NaN`, `Infinity`, `[1]`, `"x"`, `null`, and 100 000 nested `[`. It accepts `{}`, unusual whitespace, `\u` escapes and big integers, and it reads `model` | 8 |
| N2 | `inspect` → `Ambiguous` for: two `model`s; `options` twice; `options` and `OPTIONS`; `options` and `optionſ`, and `options` and `OPTIONſ`; `num_ctx` twice in `options`; `options` as `[]`, `1` or `"x"`; `num_ctx` both at the top level and in `options`, with equal values; `num_ctx` as `true`, `4096.0`, `4.096e3`, `"4096"`, `null`, `0` and `-1`. A `"NUM_CTX"` inside `options` is not `num_ctx` (Ollama ignores it). `options: null` is absent. `options` with `optıons` or `optİons` is **not** a duplicate (Go doesn't fold them). With limits, a native `num_ctx` and `model` missing, `1`, `null` or `""` → `BadBody`; the same with no `num_ctx` passes | 8 |
| N3 | `fold`: ASCII, `ſ` → `S` and `K` → `K` as §2.1 gives them; `ı` and `İ` unchanged. Over every code point, `fold(c)` is ASCII only for ASCII, `ſ` and `K`. `"optionſ"` is read as `options`; `"optıons"` is not | 8 |
| N4 | `/v1/*`: `num_ctx` at the top level, in `options` or folded → `Unsupported`, with limits or without. A `/v1` body with no `num_ctx` passes. The strict rules come first (a duplicate is `Ambiguous`, not `Unsupported`) | 9 |
| N5 | Config: valid tables load in order. These each exit 2, naming the field: a bad pattern character, upper case, the `library/` or `registry.ollama.ai/` prefix, a missing tag without `*`, `max` 0, 2³¹ or `"1"`, an unknown key, 257 tables, a repeated pattern, and limits in the environment. Each message starts `SERIATIM_NODE_NUM_CTX_LIMITS[i]`; an unknown key shows as `<unknown field>`, and its name is in no output. With the flag set, the startup warning is still the last line, after step 8 | 23, 8 |
| N6 | `overlaps`: a table of pairs (the §2.1 examples, `*` with anything, identical patterns, disjoint tags, and `aaaaa*` with `*bbbbb`), plus Hypothesis over patterns of up to 5 characters from `{a, b, :, *}`, compared with brute-force matching of every name over `{a, b, :}` of length up to `lit(a) + lit(b)` (§2.1). A config with an overlapping pair → exit 2, naming both and a shared name | 8 |
| N7 | `normalise_name` and `limit_for`: `Llama3`, `library/llama3`, `registry.ollama.ai/library/llama3:latest` → `llama3:latest`; `hf.co/…` keeps its host; `limit_for` gives each pattern's `max`, and None for no match, an empty name or no limits | 8 |
| N8 | HTTP, with limits: over the limit → 422, the `limit`, `hint` and `X-Seriatim-Gate: refused`, and Ollama is not contacted. The slot is freed with no drain, so the next request is admitted at once. Each 400 of §4 → `acquired`, nothing sent upstream, slot freed. Within the limit → `fake_ollama` records identical bytes. With **no** limits: native bodies pass unchecked (H24 unchanged), and `/v1` still gets `NUM_CTX_UNSUPPORTED_ROUTE` and `BAD_REQUEST_BODY` (an empty `/v1` body included), while `{}` on `/v1` passes. A 10 000-character `model` and a non-ASCII one, each matched by `qwen2.5:*` → the 422's `error` and the line's `model` carry its first 256 characters and `…` | 7, 8, 9, 10 |
| N9 | The holder's `model`: during a held request, `gate.slots()` shows the request's `model` (raw, not normalised), and None for an unparsable body, `/api/create` and an unknown gated pair. The log line has `model` after `client`, and `null` where unknown. A long `model` (10 000 ASCII characters, or 300 non-ASCII ones) is held and logged as its first 256 characters and `…`, and sent unchanged. `shown_model` leaves 256 characters unchanged, cuts 257 to 256 and `…`, and counts characters, not bytes; it shows each lone surrogate as U+FFFD, one for one, and keeps a joined pair (#209); `OverLimit` is matched on the whole `model` and names it cut | 17, 22 |
| N10 | A 32 MiB body with limits, in the worst shape (one flat array, §2.4): the parse runs in a worker thread, so `GET /seriatim/health` is asked and answered, within `WAIT_S`, while the parse call is still in progress: the test's spy parses the body, then holds its call open (GIL released) until health has answered (#164). The scan itself holds the GIL, so it may stall the loop for one scan (§2.4); the test doesn't time that part. A hold limit shorter than the parse ends it as `LOCK_HOLD_EXCEEDED` at the first await after the parse, with nothing sent | 8, 12 |
| P8 | PPE wire capture, with `ppe/node.toml`: a `/api/chat` body for `qwen2.5:0.5b` with `num_ctx` 30000, unusual key order, whitespace and escapes → the bytes captured on the wire equal the bytes sent. The same with 40000 → 422, and **no** request is captured | 7, 8 |
| P9 | PPE, Ollama's folding: `{"model":"qwen2.5:0.5b","optionſ":{"num_ctx":6144}}` sent straight to Ollama (`DIRECT_URL`, through `dbg-a`) → `/api/ps` `context_length` is 6144, so Ollama reads the folded key. The same with `OPTIONS` and 7168. The `optionſ` body through the sidecar with `num_ctx` 40000 → 422 | 8 |

**Fixed by S3-4** (§1 row 17):
- **`ppe/node.toml`** has one table, `qwen2.5:0.5b` with `max` 32768: the exact name, not a
  glob, so `qwen2.5:1.5b` and `all-minilm:22m` match nothing and are not limited (§6).
  `ppe/compose.yaml` binds that one file read-only at `/opt/seriatim-config/node.toml` and
  names it in `node-a`'s `SERIATIM_NODE_CONFIG`; no limit is in the environment (REQ-23).
- **The limit P8 and P9 expect** is read from `ppe/node.toml` with `tomllib`, as `drain_s` is
  read from `compose.yaml`, so the tests stay black-box (REQ-62) and follow the file.
- **The 422** is checked in full: `X-Seriatim-Gate: refused`, the node, Appendix A's `error`
  with the model, `limit`, `hint`, `retryable: false`, `replay_safe: true`, `source: sidecar`.
- **"No request is captured"** is shown by order, not by a wait: once the refused request's
  slot is free, a gate probe with its own `X-Request-Id` is sent, and only after that probe is
  in the capture is the refused request's id looked for, so the capture file has every byte
  sent before it.
- **P8's body** is a `/api/chat` body with `options` first and `model` last, two spaces in
  places, `"stream":false` without one, and a `é` escape. The 30000 case also checks the
  200, `acquired` and the captured `Content-Length`, as P1 does.
- **P9's direct request** goes to `/api/generate` with no prompt, which loads the model with
  the request's options and returns, so the body is exactly the row's. 6144 and 7168 differ
  from P8's 30000, which loaded the model last, and from the PPE's `OLLAMA_CONTEXT_LENGTH`
  (2048), so `context_length` can only come from the folded key. The sidecar's refusal is
  sent to `/api/generate` too.
- **The order.** P8 and P9 run after P6 and before P7, which restarts the sidecar and stays
  last.
- **SPEC §5's `BAD_REQUEST_BODY` row** now says which check needs what: an unparsable body
  when a check needs the body (REQ-8, REQ-9), and a missing, non-string or empty `model` only
  when the limit check needs `model`, so `{}` on `/v1` passes. That is S3-R9 as ruled; only the
  wording changed.

### 8.1 Quality gates for this slice (CI output quoted in each PR)

- Every TD-slice-1 and TD-slice-2 ID still passes.
- Combined line and branch coverage is at least 80 %.
- The mutation score on the changed files is at least 75 %, with every survivor explained.
- `mypy --strict` passes on `node/seriatim_node`.

## 9. Delivery: the S3 PR series

| PR | Scope | IDs | Needs |
|---|---|---|---|
| S3-1 | `num_ctx.py`: `fold`, `parse_body`, `inspect` | N1–N4 | this TD merged |
| S3-2 | `normalise_name`, `Pattern`, `Limits`, `overlaps`, and the config setting, with the guard below | N5–N7 | S3-1 |
| S3-3 | the proxy step, `BodyRefused`, the holder's `model` and the log field; removes the guard; SPEC REQ-8's setting text and REQ-23 (§7, S3-R17) | N8–N10 | S3-2 |
| S3-4 | the PPE config, P8 and P9; the rest of the SPEC and ADR changes (§7); `Enforced: yes`. Closes #36. **Done** | P8, P9 | S3-3 |

**The S3-2 guard (fail closed).** S3-2 accepts `[[num_ctx_limits]]`, but nothing enforces
them until S3-3. In between, a node with limits configured must not start as if they were
enforced, so S3-2 follows S2-2's `KEYS_NOT_ENFORCED`:
- `main()`, in the same `try` as `load_settings`, raises `ConfigError(app.LIMITS_NOT_ENFORCED)`
  when `num_ctx_limits` is not empty;
- it prints `seriatim-node: <message>` and exits 2 before the lock is taken;
- S3-2 tests the guard, and S3-3 removes the guard and its test.

Each PR stays within 15 files and 150 KB, and gets its own review.

## 10. Questions for the maintainer

Each has options and a recommendation (**R**). **Every question is ruled:** the maintainer's
comment on #36 (issuecomment-7405627707) takes every R, Q3 (a) and Q9 (a) as revision 2 gives them. Each ruling is
recorded as S3-Rn for Qn, in the Ruling column. Q17 was asked later, during S3-2's review, and
was ruled (a) on #36 (issuecomment-7428353897). SPEC §9's rulings table for S3-R1 to S3-R17
was added in S3-4, with the rest of §7.

| Q | Ruling | Question | Options | R |
|---|---|---|---|---|
| Q1 | S3-R1: (b) | How is a request's `model` matched to a pattern? | (a) the raw string, exactly; (b) Ollama's short form: lower case, the `registry.ollama.ai/` and `library/` prefixes dropped, `:latest` added | **b.** Ollama resolves `Llama3` and `llama3` to `llama3:latest`, so with (a) a request could dodge a limit by changing its spelling |
| Q2 | S3-R2: (a) | With no limits configured, do native routes get the strict checks? | (a) no, nothing is checked; (b) yes, the 400s always apply | **a.** It's REQ-8's wording, and it keeps S1's opaque-body behaviour (H24) for nodes with no limits. `/v1` is checked either way (REQ-9) |
| Q3 | S3-R3: (a) | Is `model` read for the holder and the log when no check applies? | (a) yes, by a parse that never refuses; (b) only when a check applies | **a.** REQ-17 wants the holder's model whenever it is known, and the parse runs in a thread anyway. But (a) reads bodies REQ-7 and ADR D4 say are read only for REQ-8 and REQ-9, so it needs the amendment in §7. With (b), a node with no limits shows `model` only on `/v1` |
| Q4 | S3-R4: (a) | Is a top-level `num_ctx` on a native route checked? Ollama ignores it there | (a) yes, as `options.num_ctx` is; (b) no | **a.** REQ-8 reads both placements. Checking a value Ollama ignores costs nothing, and refusing both together needs it read anyway |
| Q5 | S3-R5: (a) | Follow Go's case folding for top-level keys? | (a) yes (§2.1); (b) exact keys only | **a.** With (b), `{"OPTIONS":{"num_ctx":…}}` passes unchecked, and Ollama uses it (P9) |
| Q6 | S3-R6: (a) | Is a duplicate key at the top level or in `options` that is not one the check needs (`stream` twice, say) ambiguous? | (a) yes; (b) only `model`, `options` and `num_ctx` | **a.** REQ-8 says "duplicate JSON keys at any level the check reads", and a body with duplicates is one no client should send |
| Q7 | S3-R7: (a) | `options: null`, and an `options` that is not an object? | (a) `null` is absent, any other non-object is `NUM_CTX_AMBIGUOUS`; (b) both `BAD_REQUEST_BODY` | **a.** Go treats `null` as absent; a non-object `options` can't be read for `num_ctx`, which is what the code is about |
| Q8 | S3-R8: (a) | `num_ctx: null`? | (a) `NUM_CTX_AMBIGUOUS`; (b) absent | **a.** REQ-8: "not a positive integer" |
| Q9 | S3-R9: (a) | `num_ctx` present on a native route with limits configured, but `model` missing, not a string or empty, or matching no pattern? | (a) missing, non-string or empty → 400 `BAD_REQUEST_BODY`; no matching pattern → forwarded unlimited; (b) all of them forwarded unlimited, with SPEC §5's failure-table row amended; (c) all of them `NUM_CTX_AMBIGUOUS` | **a.** It is SPEC §5's row as written ("`model` missing or not a string … when a check needs the body"), so no SPEC change. Limits are per pattern, so an unmatched model is not limited; an operator who wants every model limited sets `*` as the sole pattern. With no `num_ctx`, or on `/v1`, `model` isn't needed, so S17's `{}` still passes |
| Q10 | S3-R10: (a) | Are the limits set in the TOML file only? | (a) yes, as `keys` are; (b) also as JSON in the environment | **a.** One way to set them, and an array of tables doesn't fit an environment variable |
| Q11 | S3-R11: (a) | The bounds of `max`? | (a) 1 to 2³¹−1; (b) a smaller cap, such as 2²⁰ | **a.** Seriatim doesn't judge sizes; the cap only keeps the value in range for Ollama's integer |
| Q12 | S3-R12: (a) | Parse in a worker thread? | (a) always; (b) only above a size; (c) never | **a.** One path, and N10 tests it; the cost of a thread hop is tiny next to inference. The GIL bounds what the thread buys: a large flat array or long string still stalls the loop for one whole parse (§2.4) |
| Q13 | S3-R13: (a) | The PPE's limits: a mounted `ppe/node.toml`? | (a) yes, read-only, next to the staged package; (b) none, and test limits only in `tests/node` | **a.** P8 and P9 need real Ollama with limits on. `tools/ppe_guard.py` allows a bind of a path inside `ppe/` |
| Q14 | S3-R14: (a) | Add threat row T23 to ADR-001 (§7)? | (a) yes, in S3-4; (b) no | **a.** The bypasses in §2.1 are the threat that S3's strictness answers |
| Q15 | S3-R15: (a) | The log `outcome` for the 422? | (a) `num_ctx_limit`, a new value; (b) `rejected` | **a.** It matches the gateway's reroute reason and REQ-67's `refused` count, and keeps it apart from client errors |
| Q16 | S3-R16: (a) | Which routes are inspected? | (a) the seven `GATED_INFER` pairs; (b) also `/api/create` and unknown gated pairs | **a.** `/api/create` sets context through a Modelfile, not `num_ctx` in the body, and unknown pairs have no known body format |
| Q17 | S3-R17: (a) | S3-3 removes the guard, so limits are enforced from S3-3. Which PR carries the SPEC text for the setting? | (a) S3-3 carries REQ-8's setting text and REQ-23; S3-4 the rest of §7; (b) all of §7 in S3-4 | **a.** Each merge on `main` should match its SPEC |

## Appendix A — Data shapes

The 422:

```json
{"error":"num_ctx 40000 is over this node's limit for qwen2.5:0.5b","error_code":"NUM_CTX_EXCEEDS_LIMIT",
 "retryable":false,"replay_safe":true,"source":"sidecar","node":"node-a","limit":32768,
 "hint":"lower num_ctx to at most 32768 on this node"}
```

A request line with `model` (TD-slice-2 Appendix A, plus `model` after `client`):

```json
{"ts":"2026-12-03T10:00:00.123Z","level":"INFO","event":"request","request_id":"9f…",
 "method":"POST","path":"/api/chat","kind":"gated","scope":"infer","known":true,
 "client":"client-a","model":"qwen2.5:0.5b","outcome":"num_ctx_limit","status":422,
 "slot_end":"free","wait_ms":0.04,"hold_ms":1.9,"bytes_in":143,"bytes_out":241,"node":"node-a"}
```

## Appendix B — What S3 changes in S1's and S2's tests

- **H24** (bodies are opaque) runs with no limits, so its native cases still pass unchanged
  (Q2). Its note changes from "S3's inspection does not exist yet" to "with no limits
  configured".
- **L1's field list** gains `model` after `client`.
- **HL9** (`tests/node/test_http.py`, `_health_line`) and the dispatcher's **`REFUSALS`** table
  there compare exact log lines, so `_health_route`'s line and the `/seriatim/*` 404 and 405
  lines gain `model: null` after `client`. The pre-`classify` rows of `REFUSALS` have no
  `client`, and gain no `model`.
- **G6** shows the holder's `model`.
- **S16** (`tests/node/test_streaming.py`) still checks its row (one effective end, one line,
  50 runs), but its "with-the-end" case pinned an interleaving in which the watcher had never
  run before upstream's end. The parse's await now starts it first, so the disconnect sent
  with upstream's end is recorded: `client_disconnect`, slot `free` (upstream completed), no
  final message. The "with-the-last-chunk" case is unchanged.
- **`test_proxy_a_failed_final_write_never_changes_the_slot`** (`test_http.py`, no ID) had a
  `receive` double that handed the body back, without suspending, until something was sent.
  With the watcher now running before the first send, that spun the loop for ever; the double
  now hands the body over once and then waits, as an ASGI server does.
- **H2 and P1** send `num_ctx` 30000 with no limits (H2), or under the PPE's 32768 (P1), so
  both are unchanged.
- **S3 and the other `/v1` cases** in TD-slice-1 send no `num_ctx`, so REQ-9 never fires for
  them. S17 posts `{}`, which parses, so it is unchanged.
- **A7** (TD-slice-2, `tests/node/test_http_auth.py`) posts an empty body to every infer pair.
  On the three gated `/v1` pairs, that becomes 400 `BAD_REQUEST_BODY` (§3), so A7 sends `{}`
  there. What A7 checks, the scope rules, is unchanged. TD-slice-2's A7 row notes it.
- **C1** (`tests/node/test_config.py`) compares `Settings.model_dump()` exactly, so its
  expected dict gains `"num_ctx_limits": ()` in S3-2.
- **The PPE tests** run with `ppe/node.toml`'s limits from S3-4 on. Each native body they
  send to `qwen2.5:0.5b` either has no `num_ctx` or one within 32768, and has a string
  `model`. S3-4 runs the whole PPE suite, and lists any test the check now refuses.
  **S3-4's list is empty.** Every native body of P1 to P7 was run through `parse_body` and
  `inspect` with `ppe/node.toml`'s limits: P1's two bodies (6144 and 30000) and the
  `chat()`, P4, P6 and `ttft` bodies all pass, so neither the config nor a test changed.
  S0b's checks go straight to Ollama, and the gate probe is an unknown gated pair, never
  parsed. The `ppe` job's run of the whole suite is the proof.
