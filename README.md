# Seriatim

**One request at a time per GPU machine by default, routed across a home lab's machines.**

Seriatim sits in front of [Ollama](https://ollama.com) on a small fleet of GPU machines. By
default it makes sure each machine works on one inference request at a time
(`SERIATIM_NODE_SLOTS`, default 1), and it sends each request
only to a machine you have said can hold the model. A machine that is busy says so at once, and the
request moves on to another machine that can take it.

> **Status:** design phase. There is no runnable code yet. The requirements, architecture and
> first-slice design are under review in [`docs/`](docs/).

## Who it is for

Seriatim is built for **home labs and small teams**. These usually have a handful of GPU
machines that were never bought as a matched set. Each machine has a different amount of
video memory, and the set changes over time: a card gets upgraded, a machine is added, an
old one is retired. A lab might have, for example:
- a desktop with one consumer card;
- an older card in a second box;
- a workstation with a large pool of unified memory.

Several people, scripts or agents share these machines. Each machine runs Ollama. Seriatim
makes no assumption about how many machines there are, which operating system they run, or
whose GPUs they have.

It is not a cluster scheduler, and it does not need Kubernetes, a message queue or a database.
Each GPU machine runs one small Python process, and one more process acts as the front door.

## The problem

Ollama on a single machine is easy. A shared set of uneven machines goes wrong in three ways:

- **Two requests on one GPU slow each other down.** When a second request arrives while a
  large model is generating, the two compete for video memory. Ollama either queues the second
  one out of sight, so clients time out with no explanation, or pushes layers onto the CPU.
  Either way both requests get much slower. On a card that a model nearly fills, two at once
  can take longer than two in a row.
- **Models land on machines too small for them.** A client asks for a 32B model, and nothing
  stops that request going to the machine with the smallest card. The model then runs mostly
  on the CPU, or fails.
- **Idle machines sit next to busy ones.** Without a view across the fleet, clients pile onto
  the machine they know about while another machine that could serve the same model does
  nothing.

## Your fleet is configuration

The gateway's configuration file lists the machines in the fleet, and says which models each
one may run. Each machine is one entry (the keys each entry also needs are left out here,
for brevity):

```toml
[[nodes]]
id = "node-a"                       # any label you like
url = "http://node-a.example:11434"
priority = 1                        # lower is tried first
max_params_b = 14                   # may run models up to 14B parameters

[[nodes]]
id = "node-b"
url = "http://node-b.example:11434"
priority = 2
capacity = "unlimited"              # no size check (for example a CPU-only box)

[[nodes]]
id = "node-c"
url = "http://node-c.example:11434"
priority = 3
capacity = "listed_only"            # only the models whose eligible_nodes name it

[models."llama3.1:70b"]
eligible_nodes = ["node-c"]         # this model runs only here
```

**Each machine needs a rule** for the models it should serve: `max_params_b`,
`capacity = "unlimited"`, `capacity = "listed_only"`, or a place in a model's
`eligible_nodes` list. A machine with no rule for a model gets none of it, and the gateway
says why, naming the rule to add. It never guesses.

**You set the numbers from real data.** Each machine's sidecar reports how much GPU memory
Ollama can use: on NVIDIA, the free memory plus what Ollama already holds, from
`nvidia-smi`; on Apple Silicon, the GPU memory budget macOS sets, which does not subtract
what other apps are using. The gateway's node list shows that next to your rules. The list also shows how much of each
loaded model is really in GPU memory, so a model that spilled onto the CPU is easy to spot.
Choosing a machine automatically from those measurements is planned as a later slice, once
it has been calibrated on real machines.

Nothing in the code counts machines, or knows their sizes or platforms. To change the fleet,
you edit that file:
- **Grow.** Install Ollama and the sidecar on the new machine, then add an entry with its
  rule. The gateway checks the new machine's health and models before it routes anything to
  it.
- **Shrink.** Remove the entry. No new work goes to that machine, and requests already
  running there finish normally.
- **Change.** After a card upgrade, check the new measured memory in the node list and
  raise `max_params_b`, or edit an `eligible_nodes` list. Change `priority` to prefer a
  different machine. The next routing decision uses the new values.
- **Models.** Pull or delete models on any machine as usual. The gateway rediscovers each
  machine's models every minute, and at once when a model it was asked for is missing.

The gateway picks up an edited file without a restart. A file that fails validation is
rejected with a logged error, and the gateway keeps the configuration it already has.

**Taking a machine out for maintenance** doesn't need a config edit. An admin call takes it
offline:

```
POST /seriatim/admin/nodes/node-a/offline   {"reason": "driver update"}
POST /seriatim/admin/nodes/node-a/online
```

Work already running there finishes, and no new work is admitted; it goes to the other
machines. The setting is held by the machine's own sidecar, in a state directory on disk,
so once a call has succeeded it survives a reboot (on macOS, a power loss on a volume that
can't flush its drive's cache is the one exception: SPEC REQ-19a). A call that fails (an
error answer) may not: re-send it before restarting the machine. If that state is ever lost
or damaged, the machine starts offline rather than back in service, until someone brings it
online. Clients that talk to that machine directly are refused too.

Once the running work has finished, the machine's sidecar unloads Ollama's models by itself,
so the GPU's memory is free for whatever the maintenance needs. The machine's status
(`/seriatim/status`) and the answer to the offline call carry a traffic light that says when
to take over: `light` is **green** while it is online, **yellow** while work is finishing or
models are unloading (`light_reason` says which, or why an unload failed; it is retried), and
**red** once nothing is running, no model is loaded and the GPU's memory is confirmed free,
with `cleared_at` saying since when. On an Apple Silicon Mac (unified memory), or a machine
whose `SERIATIM_NODE_CAPACITY_PROBE` is set to `cpu-only` (its operator's word that it has
no GPU), that needs only Ollama's model list to be empty. An Intel Mac is outside the supported
hand-off: it turns red on the empty list too, with no proof for a discrete GPU, whatever
the setting, `auto` included (#319). The GPU-probe cases that follow
are for a machine other than a Mac, which needs a GPU reading. Left on `auto`, such a
machine where no probe is found stays yellow, and the reason names `cpu-only` (#313): a GPU whose tool is missing
looks the same. So does one with the setting at `none`, which only turns the probe off: it
is no word that there is no GPU. So does an
NVIDIA machine whose `CUDA_VISIBLE_DEVICES` hides every GPU, and the reason says so. On an
NVIDIA machine red waits for proof that the memory is back (#310): the sidecar measures the
GPU before it unloads, and turns red once a reading after the empty list shows free memory
back by at least 80% of what Ollama held (stricter than Ollama's own 75% check, which
loads anyway after 5 s), with no Ollama process holding GPU memory. That release must be
measured since the node went offline (or since the last red): with nothing loaded then (after a restart while
offline, say, or only CPU-only models) it stays yellow, `… no release measured: …`; load
and release a model, or judge from `free_bytes` in `/seriatim/status`. Until then it
stays yellow with `unload failed: GPU memory not confirmed free: …`, such as `4800 MiB not
yet back on device 0`. With two models loaded on one GPU it may stay yellow until free
memory alone covers both, or until each of two releases seen on one GPU is back. If a
measurement fails (`no reading before the unload: …`, `a listed model's release was not
measured`, or `… MiB listed with no process holding it, on no device the reading can
name`), nothing can prove the release: restart the
sidecar, which keeps the node offline, to start again (unless Ollama refused every
unload with a 4xx: then the next attempt measures again). Those cases show the failure at once (if their reading answers
within the 15 s window; a later one is discarded), as does `no release measured`. A
probe that fails to answer (`unavailable`), or a reading that shows the memory not yet
back, `GPU memory changing`, Ollama holding memory again, or its share only estimated, is read again each second
for up to 15 s. So is a reading that shows a device with more free and Ollama memory than its
total (`device <i> reads more free and Ollama memory than its total`), on one GPU or several:
before the unload it gets up to three attempts, and only then fails the baseline (restart, as
above); after the empty list it sets no target on that device, and a later valid reading in the
same window can still turn the light red. A reading can't tell whose memory came back: if another program frees as
much on the same GPU while the driver still holds Ollama's, the light can turn red a few
seconds early (#342 F18; option A, pending the maintainer's reply on #310).

What follows applies to every machine, macOS and `cpu-only` included. Each attempt first
reads the model list and sends the unloads. A failure on that first list (an `HTTP 500`,
say) ends the attempt at once with that failure; a failed unload ends it too, but only
after every listed model has been tried, with the first failure as the result. Either way
no window opens (#330). Otherwise the attempt's confirmation checks after
those steps have a 15 s window: if it closes before the attempt has finished (a check still
unanswered, or the attempt waiting for its next one), the light reads `unload failed: not
confirmed within 15 s` at once, whatever it showed before, until the attempt ends and its
own result shows (#318).
Before the window closes the light reads `unloading models`, or `slot stuck` while a slot
is stuck (stuck slots don't stop the unload), or, if an earlier attempt had already failed
(an `HTTP 404`, say), that failure, which shows ahead of `slot stuck`. A model-list check
that fails without being cut off (an `HTTP 500`, say, even one answered at or just after
the close, before the cut took effect) ends the attempt at once with its own failure, such as
`GET /api/ps: HTTP 500` (#331); a GPU check that fails is `unavailable`, retried as above.
Otherwise the window's close decides the attempt's own result. If the close didn't cut
the attempt off (a check answered at or after the close, before the cut took effect, or
a wait that ended at it) and its last model-list check named a model, the result is
`still loaded after 15 s: <models>`, whether or not a GPU reading was ever taken (#328).
If the close came while the attempt waited just after a GPU reading that is read again
(above), it is that reading's reason, such as `4800 MiB not yet back on device 0`. Any other close, a cut in the wait after a check that listed a model
included, gives `not confirmed within 15 s`.
A slot whose work never closed (`light_reason` `slot stuck`) keeps the light yellow even
after the models are unloaded, because the sidecar can't prove that work has stopped in
Ollama. Restarting the sidecar clears the slot (the light shows `jobs finishing` through
its startup quarantine, then goes red only once the list is empty and the GPU's release
is confirmed, as above: off macOS, with `auto` finding no probe, a pinned `none`, or on NVIDIA, it stays yellow with
`GPU memory not confirmed free`), but it doesn't stop work still running in Ollama: only
restarting Ollama proves the GPU is idle. A model deleted while it was still loaded can't
be unloaded: the light stays yellow with an `HTTP 404` unload failure naming it until the model's
keep-alive ends, or until you restart Ollama, which is the only way to free one kept
loaded indefinitely. After that the 404 still shows until the next check's own result
replaces it (or its 15 s window closes before it has finished, as above), and the same confirmed-free rule decides red.
While the light is red it checks again every 30 seconds by default
(`SERIATIM_NODE_UNLOAD_RECHECK_S`, 5 to 3600): a model loaded meanwhile turns the light
yellow and is unloaded again. A failed unload is retried sooner, after 1 second with the
delay doubling up to that same setting as its cap. Status never shows red beside a model it lists. If a status
read that began while the light was red lists one first, the light turns yellow then and
stays yellow until that check has unloaded any model still listed and confirmed the GPU
free. If the light turned red while that read was under way, only that answer is yellow:
the next status read that lists nothing shows red again. Bringing the machine online turns
it green and stops the unloading.

**Metrics file.** Set `SERIATIM_NODE_METRICS_TEXTFILE_DIR` to the absolute path of the host
exporter's textfile collector directory, and the sidecar replaces `seriatim_node.prom` there
every 15 seconds. It holds the node's health, the version, capacity and resident models, and
counts of requests, results, errors, admissions, drains, tokens and model loads, with hold and
latency histograms. Unset, the default, no file is written. A relative path is refused.
[deploy/monitoring](deploy/monitoring/README.md) has starter alert rules, the scrape label they
need and the dashboard's queries.

## How Seriatim handles it

```
 clients ──▶ gateway ──▶ sidecar ──▶ Ollama      (machine A)
                   │
                   ├──▶ sidecar ──▶ Ollama      (machine B)
                   └──▶ sidecar ──▶ Ollama      (machine C, …)
```

- **One at a time, enforced at the machine.** A small **sidecar** runs on each GPU machine,
  in front of Ollama. It admits one inference request at a time (configurable). Ollama is
  reachable only through the sidecar, so nothing slips past it.
- **Busy means an immediate answer.** A request that arrives while the machine is working
  gets HTTP 429 with `Retry-After` straight away, without Ollama ever seeing it. It never waits in a hidden queue, so a
  client is never stuck behind someone else's long generation without knowing why.
- **Routing by your rules.** The **gateway** sends a model only to a machine whose rule
  allows it, using the model's size from Ollama's own metadata. A model never goes to a
  machine you haven't allowed it on, even when that machine is idle and the others are busy.
- **No rule means no.** A machine with no rule for a model gets none of it, and the error
  lists every machine with the reason, so you know what to add.
- **Spill-over to keep every machine working.** When a machine answers busy, or refuses
  before starting the work (offline, starting, or a `num_ctx` above its limit), the gateway
  tries the next machine that can serve the same model, in your priority order. Each one is
  tried once, and nothing waits. If none of them takes it, the client gets one answer: a 429
  with the shortest `Retry-After` if any machine was busy; otherwise a refusal that may
  clear soon, such as a machine still starting; otherwise, if every one refused for
  `num_ctx`, that error with the largest limit; otherwise the first machine's refusal.
- **Throughput.** Seriatim admits one job per machine at a time by default
  (`SERIATIM_NODE_SLOTS`, default 1). At that default its requests never compete with each
  other for the machine's GPU memory; a machine set to more slots shares it between them.
  The next job goes to a free machine that may
  run the model. (Other programs on the same machine can still use the GPU.) Work spreads
  across every machine that can serve it, instead of stacking up on one of them.
- **One address.** Clients point their usual Ollama client at the gateway and add a key.
  `/api/tags`, `/api/ps`, `/api/version` and `/v1/models` show every machine at once, in
  Ollama's own format. `/models/select` suggests a model and a machine for a task.
- **Your requests, unchanged.** The bodies Seriatim forwards pass through byte for byte,
  including streaming and every Ollama option. The only responses it builds itself are the
  merged fleet-wide lists, still in Ollama's format, and its own errors. A `num_ctx` that is too large for a model is
  rejected with a clear error. It is never quietly lowered.
- **Failures you can see.** An unreachable machine, a broken stream or an exceeded limit
  comes back as an explicit, machine-readable error. It is never a silent success.
- **Monitoring.** The sidecar and the gateway write Prometheus metrics for the textfile
  collector of the exporter you already run (`node_exporter` or `windows_exporter`): slots,
  busy answers, errors, drains, spill-over, offline machines, measured memory, latency, and
  which models are loaded and how much each is used (never who used them). Seriatim opens no
  extra port for them. If you run more than one gateway, give each its own
  instance name, so each writes its own file.

## Is it the standard API?

Yes, by design. **Every `/api/*` and `/v1/*` response has exactly Ollama's (or OpenAI's)
format, with no extra fields.** Bodies Seriatim forwards pass through unchanged. The one
exception is Seriatim's own refusals, such as "busy", which use its error format and are
marked by `X-Seriatim-*` headers. For the
lists that cover the whole fleet, the gateway merges the machines' answers within that same
format: one `/api/tags` entry per model name (if machines hold different builds under one
name, the entry stands for all of them), every machine's loaded models in `/api/ps`,
and the lowest machine's version in `/api/version`. A list missing some machines is flagged
only by the `X-Seriatim-Partial` header. Which machine holds what is on Seriatim's own
paths, `/seriatim/models` and `/seriatim/nodes`. That will be checked by a test suite that runs the official `ollama`
Python client, and the `openai` Python SDK on Ollama's `/v1` routes, against plain Ollama,
a sidecar and the gateway, requires the same results, and checks every response against
the plain format with no extra keys. (The suite builds the `openai`
client with `max_retries=0`. Its default of 2 retries turns a fast "busy" into a delay, so
set it the same way if you want Seriatim's immediate answer.) When that suite lands, this
section will name the exact versions verified: "a drop-in Ollama endpoint, verified against
Ollama x.y with ollama-python a.b and openai c.d".

Supported Ollama versions. The PPE run in CI verifies only the current pin, on every pull
request; earlier versions were verified while they were pinned:
- 0.40.16, the first one targeted, verified by the PPE until #118 moved the pin;
- 0.40.19, verified by the PPE until #198 moved the pin;
- 0.40.22, the current pin in `ppe/compose.yaml`, which the fixtures are captured from (#198).

## Long requests: how to wait

Seriatim sends no "still working" signal. Streaming is the signal (SPEC REQ-6, #179).
- **Send `stream: true` for anything that may run long and can stream.** Generation
  does: `/api/generate`, `/api/chat`, `/v1/chat/completions` and `/v1/completions`. Chunks
  then arrive as the model produces text or thinking, so you see progress. (Pull and push
  stream progress records, which are not the same signal: see the
  pull bullet below.) A healthy stream can still go
  quiet: before its first chunk, while the model loads and the prompt is read, and later
  while the model writes a tool call, which Ollama (0.40.22, the current pin) holds back
  until the call is complete.
- **Embeddings do not stream.** With Ollama 0.40.22, `/api/embed` returns one JSON body
  after the whole batch completes, even if the request says `stream: true`. Treat the
  embeddings endpoints like `stream: false` (see the single-response bullet below).
- **Use two timeouts:** a generous one to the first chunk, to cover a large model loading,
  and one between chunks after that. Size the second for the longest tool call you expect
  as well as for token gaps; a short one can cut off healthy work.
- **Every request that takes a slot has a total limit.** That is inference and the other
  gated requests (SPEC REQ-5); ungated ones such as `POST /api/pull` take no slot and
  have no total limit, only a limit on each gap between reads
  (`SERIATIM_NODE_UNGATED_READ_TIMEOUT_S`, default 300 s). A gated request is cut off
  once it has held its slot for `SERIATIM_NODE_MAX_HOLD_S` (default 1800 s, SPEC REQ-12),
  streamed or not; a stream that is still sending chunks then ends with an error record
  or is cut off (REQ-24).
- **With `stream: false` on a gated request, or on an embeddings request, budget for the
  limit's own error.** Nothing
  arrives until the whole answer is ready, so the whole wait is silence. When the limit
  expires, the node first closes its request to Ollama, which can take up to
  `SERIATIM_NODE_CLOSE_TIMEOUT_S` (default 5 s), and only then sends the error. So set
  your timeout to at least the hold limit plus that close time plus transit time. If your
  client times out first, Seriatim sees only a disconnect and cannot tell you the answer
  was still coming. Anything else between you and the machine, a gateway included, needs
  a timeout at least that long too.
- **Keep `stream: true` for a pull that may take a while.** With `stream: false`,
  `POST /api/pull` sends nothing until the model is fully downloaded, and an ungated
  request is ended once Ollama has been silent for `SERIATIM_NODE_UNGATED_READ_TIMEOUT_S`
  (default 300 s). A healthy pull longer than that then fails with
  `UPSTREAM_PROTOCOL_ERROR`, however long your own timeout is. Streamed, a pull sends
  progress records as it goes, so the gap limit rarely fires. It is a limit on silence,
  not proof of a stall: Ollama can stay quiet while it verifies a finished download, and
  it can repeat a progress record while no bytes arrive. To tell a moving pull from a
  stuck one, compare the `completed` byte counts of records with the same `digest`
  while a layer is downloading, not their arrival. Ollama leaves `completed` out of a
  record while the count is still zero, so a layer's first record can carry a `digest`
  and no `completed`: read a missing `completed` as 0 before you compare (for example
  `rec.get("completed", 0)`). A new `digest` starts a new layer with its own count, so a
  lower number there is no stall. Later `status` values (for example verifying or
  writing the manifest) carry no byte counts: read them as phases, not as a stall.
- **A thinking model can spend its whole reply on thinking.** A client that reads only
  `content` then sees an empty answer, so read the thinking too: `message.thinking` on
  `/api/chat`; `thinking` on `/api/generate`; on `/v1/chat/completions`,
  `choices[].message.reasoning` in a complete response and `choices[].delta.reasoning` in
  streamed chunks.

## What it does not do

- **No queueing or scheduling.** Seriatim answers "busy" and lets the client decide when to
  retry.
- **No load balancing beyond your priority order**, and no per-user quotas or billing.
- **No translation between API formats.** The OpenAI-compatible `/v1` routes go to Ollama's
  own `/v1` routes.
- **No web UI.**

## Platforms

- **The sidecar** is plain Python 3.12. It runs wherever Python and Ollama run: Linux,
  Windows or macOS, with NVIDIA, AMD, Apple or Intel graphics, or on the CPU alone. The gate
  and the routing work the same on every platform.
- **Memory reporting** is the one per-platform part. NVIDIA (through `nvidia-smi`) and Apple
  Silicon (through Metal) come first. Elsewhere the sidecar reports its memory as unknown,
  never guessed. Routing doesn't depend on it, because it uses your rules. Probes for other
  platforms are welcome contributions.
- **Install scripts** come first for Windows and macOS. That is a packaging order, not a
  supported topology. Other platforms can run the sidecar as an ordinary service, and
  scripts for them are welcome contributions.
- **The gateway** runs on any host with Python 3.12, or in a container.
- **Releases** are built by CI from `main`, with checksums and build-provenance
  attestations, and the install scripts verify both before installing.

## Documents

- [Roadmap](docs/ROADMAP.md): the phases (the V1 transport, then the Phase 2 harness), what
  each one delivers, and the issues that track them.
- [Specification](docs/SPEC.md): what Seriatim must do, and how each requirement is tested.
- [Architecture (ADR-001)](docs/adr/ADR-001-architecture.md): the decisions, the
  alternatives rejected, the HTTP contract and the threat model.
- [Slice 1 design](docs/design/TD-slice-1.md): the first piece of code, in detail.
- [Evaluation](docs/EVALUATION.md): how existing Ollama gateways compared, and why Seriatim
  exists.

## Contributing

Bug-fix pull requests are welcome. For a new feature, please open an issue first. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

MIT. See [LICENSE](LICENSE).
