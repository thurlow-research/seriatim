# Seriatim roadmap

This page explains the phases of Seriatim at a high level and points to the issues that track
them.
- **Requirements:** [SPEC](SPEC.md).
- **Decisions:** [ADR-001](adr/ADR-001-architecture.md).
- **Build order:** ADR-001 §10, the slice plan.
- **Each slice's design:** its TD in [`design/`](design/).

Status as of 2026-12-31. The issues are the live record; this page changes only when a phase
or an epic does.

## The two layers

Seriatim is built in two layers. Each is delivered in its own phase.

| Layer | Phase | What it is | Who uses it |
|---|---|---|---|
| **Transport** | Phase 1 (V1) | A sidecar on each GPU machine and a gateway in front of them. Together they give Bearer keys, a bound on the gated work (inference and other GPU-loading requests) each node runs at once, and one address that routes each request to a suitable node. The bound is per sidecar, so per node: `SERIATIM_NODE_SLOTS` gated requests at once, default 1, so two requests to a dual-GPU node still take turns unless the operator raises it (REQ-2). A busy sidecar answers a gated request, such as inference, with `429` at once; ungated reads such as `GET /api/ps` still pass (REQ-3, REQ-5). The gateway tries another eligible node (spill-over) and returns `429` if every one is busy (REQ-36). The planned queue ([#190](https://github.com/thurlow-research/seriatim/issues/190)) would let a request wait up to its time budget first. The transport forwards the client's body bytes and options unchanged and never rewrites a body (REQ-7). Only the headers ADR-001 §5.3 lists are changed; for example, the sidecar consumes the client's key rather than passing it to Ollama (REQ-6). | Every client: chat UIs, scripts, agents, and the Phase 2 harness. |
| **Harness** | Phase 2 | A task-level service that makes local models more accurate. Instead of "complete this prompt", a client asks for a task, such as "review this diff against these instructions". The harness manages what the model sees and checks what it returns. | Opt-in: coding agents and review tools that want better precision and recall from local models. |

The harness calls the transport like any other client. Whatever changes what a model sees, such
as chunking, extra context or re-asks, lives in the harness and never in the transport.

## Phase 1: the transport (V1)

Phase 1 is four deliverables, each an epic whose slices are its sub-issues, in build order.

| Epic | What it delivers | Slices | Status |
|---|---|---|---|
| [#30](https://github.com/thurlow-research/seriatim/issues/30) **D1: a usable sidecar on one node** | The sidecar in front of one Ollama:<br>• the gate and passthrough, with busy `429`s;<br>• keys;<br>• the `num_ctx` policy;<br>• the exposure checks and status;<br>• capacity reporting;<br>• the durable offline/online switch. Going offline unloads the models once work drains, and the GPU is handed over only when the traffic light in the node's status reads red ([SPEC REQ-19a](SPEC.md), "Handing the GPU over"). Until then it stays yellow, for example while work drains, while a slot is stuck, or when the probe can't confirm the release;<br>• node metrics. | S1 [#34](https://github.com/thurlow-research/seriatim/issues/34), S2 [#35](https://github.com/thurlow-research/seriatim/issues/35), S3 [#36](https://github.com/thurlow-research/seriatim/issues/36), S4a [#37](https://github.com/thurlow-research/seriatim/issues/37), S4b [#38](https://github.com/thurlow-research/seriatim/issues/38), S4c [#39](https://github.com/thurlow-research/seriatim/issues/39), S4d [#40](https://github.com/thurlow-research/seriatim/issues/40) | S1–S4d built. Each node's exporter is checked as it moves behind Seriatim ([#195](https://github.com/thurlow-research/seriatim/issues/195)) |
| [#31](https://github.com/thurlow-research/seriatim/issues/31) **D2: the sidecar deployed on Windows and macOS** | Install and service scripts for each OS (WinSW, launchd), the local-only check, and model updates through the sidecar. | S5 [#41](https://github.com/thurlow-research/seriatim/issues/41), S6 [#42](https://github.com/thurlow-research/seriatim/issues/42) | S5 and S6 designs ([TD-slice-5](design/TD-slice-5.md), [TD-slice-6](design/TD-slice-6.md)); no installer yet |
| [#32](https://github.com/thurlow-research/seriatim/issues/32) **D3: the gateway across the fleet** | The gateway:<br>• routing by each model's eligibility rules, with spill-over and failover;<br>• merged `/api/tags`, `/api/ps`, `/api/version` and `/v1/models` views;<br>• the admin switch for the fleet;<br>• `/models/select`;<br>• the container deploy and a two-node PPE. | S7 [#43](https://github.com/thurlow-research/seriatim/issues/43), S8 [#44](https://github.com/thurlow-research/seriatim/issues/44), S9 [#45](https://github.com/thurlow-research/seriatim/issues/45), S10 [#46](https://github.com/thurlow-research/seriatim/issues/46) | Not started |
| [#33](https://github.com/thurlow-research/seriatim/issues/33) **D4: release candidate and release follower** | Optional TLS, the first release candidate (`v0.1.0-rc.1`), and a release follower that installs verified releases and rolls back on failure. Ends with `v0.1.0`. | S11 [#47](https://github.com/thurlow-research/seriatim/issues/47) (optional), S12 [#48](https://github.com/thurlow-research/seriatim/issues/48), follower [#49](https://github.com/thurlow-research/seriatim/issues/49) | Not started |

**Gateway features planned for Phase 1.** Each is tracked on its issue, and none is in the SPEC
yet. Each one's TD will bring it into the gateway slices when D3 starts:
- [#189](https://github.com/thurlow-research/seriatim/issues/189): route by the model and the request's `num_ctx`. A request goes to a node whose limit for that model fits it.
- [#190](https://github.com/thurlow-research/seriatim/issues/190): a FIFO queue with model affinity and caller time budgets.
- [#194](https://github.com/thurlow-research/seriatim/issues/194): warn, never change, when a prompt looks larger than its context window.

Two migration requirements apply to the rollout below rather than to the gateway slices:
- [#195](https://github.com/thurlow-research/seriatim/issues/195): close each node's direct Ollama port as it moves behind Seriatim, and check that its metrics reach Prometheus (rollout step 1).
- [#193](https://github.com/thurlow-research/seriatim/issues/193): the operator's GPU page (per-node status and the offline/online switch) keeps working through the cutover (rollout steps 2 and 3).

### Rollout

The planned order for moving the fleet from an existing gateway to Seriatim:
1. **Sidecars behind the existing gateway.** Each GPU node runs the sidecar (D1, installed by hand or by D2's scripts), while clients still reach the nodes through the existing gateway. Each node follows #195's order: clients and tools that call its Ollama directly move to a gateway first, Ollama moves to a loopback port, the sidecar takes the node's port, the node's firewall lets only the gateway reach that port, and the exposure check must read `local_only` before the node goes back into service. The node also passes the [exporter checklist](design/TD-slice-4d.md#7-delivery) then, recorded on #195. Once those direct users have moved, nothing but the sidecar may reach Ollama, during the later steps or after them.
2. **The Seriatim gateway on the PPE host.** It replaces the existing gateway there, once D3's gateway slices and the offline/online switch (S4c) are done. The operator's GPU page keeps working through the cutover, pointed at Seriatim's status and admin routes (#193).
3. **Production.** Hosts first follow the `prod` branch through the interim deploy (ADR-001 D16). The release follower (D4) then replaces that, host by host, once it has passed PPE. The GPU page stays working here too (#193).

## Phase 2: the harness

Phase 2 is proposed for after V1. Its three issues are open design proposals, parked until
then. The details in this section come from them and are not yet in the SPEC or ADR.

| Issue | What it is |
|---|---|
| [#191](https://github.com/thurlow-research/seriatim/issues/191) **The harness service** | A task service next to the gateway, with a core Python package it imports. One copy of the logic serves every client and logs every call's outcome, which makes per-model quality measurable. Its features are listed below. |
| [#192](https://github.com/thurlow-research/seriatim/issues/192) **The harness client** | A small package that runs where the code is, with two front ends: an MCP server and a CLI. It submits tasks and returns results with their provenance. It supplies the context the service can't reach, either as a bundle sent with the task or by answering the service's read-only tool calls. It is also the supported client library for the gateway's API. |
| [#323](https://github.com/thurlow-research/seriatim/issues/323) **Any model per task, by config** | Generalizes #191 for any client. The client defines its tasks and the acceptance checks the harness runs on each result; config picks each task's model and prompt, which may be a local model through the gateway or a frontier provider. It adds channels with budgets and time-bound A/B tests. The harness supplies the mechanics, and the client decides what counts as acceptable. |

The harness service's features, in the order of expected gain proposed in #191:
1. **Context:** the surrounding code, callers, tests and spec sections.
2. **Mechanical output checks:** drop findings that quote code which isn't in the source, check the format against a JSON schema, and re-ask once if the output is malformed.
3. **Answer-budget handling:** continue or re-ask when the answer is cut off by its length limit.
4. **Structure-aware chunking and merging.**
5. **A verification pass.**
6. **Per-task model choice from measured results.**
7. **Combining models.**
8. **Repeatable settings.**
9. **Provenance:** the model, node, route, chunks and re-asks behind each answer.

The proposed first task is the **code-review spotter**, measured against earlier experiments' baseline of
bare model calls. It is #191's example; under #323 a client defines its own tasks and their
acceptance checks. Open questions, such as the task API's shape and how keys are shared with the
gateway, are listed on #191.

**Outside Seriatim:** HOS, the Human Oversight System, plans to use Seriatim as one backend
behind its dispatch router
([HOS #2372](https://github.com/thurlow-research/HumanOversightSystem/issues/2372)). Once the
gateway is in production, HOS plans a shadow forecast of local models through it
([HOS #2370](https://github.com/thurlow-research/HumanOversightSystem/issues/2370)). Its
replay benchmark on real tasks
([HOS #2373](https://github.com/thurlow-research/HumanOversightSystem/issues/2373)) also needs
the Phase 2 coding harness, so the V1 transport alone isn't enough for it.

## Deferred (not scheduled)

- **Model rollouts from the gateway:** ADR-001 D17, SPEC REQ-71, [#93](https://github.com/thurlow-research/seriatim/issues/93).
- **Admission from measured capacity:** ADR-001 D14. It starts after capacity reporting has run on real NVIDIA and Apple nodes.
