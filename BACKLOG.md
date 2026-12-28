# ESKit backlog

This is a record of deferred work, non-blocking limitations, and ideas for review. An entry does not commit ESKit to implementation. Active plans, historical findings, and user documentation live separately. Priorities and target releases require explicit agreement.

| ID | Area | Title | Type | Status |
|---|---|---|---|---|
| OBS-001 | Observability | Source-level observation timestamps | Limitation | Deferred |
| OBS-002 | Observability | Chronological cross-layer trace timeline | Enhancement | Deferred |
| OBS-003 | Observability | Network queue overflow reporting | Limitation | Deferred |
| OBS-004 | Observability | HTTP exchange and MCP message correlation | Architecture | Needs Investigation |
| OBS-005 | Observability | Extended HTTP network metrics | Investigation | Needs Investigation |
| OBS-006 | Observability | Network failure coverage | Limitation | Deferred |
| OBS-007 | Observability | HTTP body observation boundaries | Investigation | Deferred |
| OBS-008 | Observability | Shared native command lifecycle observation | Architecture | Deferred |
| OBS-009 | Observability | Extended network observability across ESKit transports | Investigation | Needs Investigation |
| SEC-001 | Data policy and security | Operational diagnostic redaction | Limitation | Proposed |
| SEC-002 | Data policy and security | Actionable human-readable failure output | Enhancement | Proposed |
| SEC-003 | Data policy and security | Disclosure coverage across destinations | Architecture | Needs Investigation |
| SEC-004 | Data policy and security | Credentials embedded in URL paths | Limitation | Deferred |
| SEC-005 | Data policy and security | Interactive prompt suppression under sensitive policy | Limitation | Resolved |
| MCP-001 | MCP integration | Discovery caching | Investigation | Needs Investigation |
| MCP-002 | MCP integration | Extended server health diagnostics | Enhancement | Needs Investigation |
| MCP-003 | MCP integration | Bounded invocation retries | Design | Needs Investigation |
| MCP-004 | MCP integration | Application-level cancellation | Design | Deferred |
| MCP-005 | MCP integration | Provider schema fidelity for discovered tools | Limitation | Resolved |
| SDK-001 | MCP SDK maintenance | Local SDK synchronization and compatibility | Investigation | Needs Investigation |
| AI-001 | AI agent harness | Optional planning and agent state | Investigation | Needs Investigation |
| AI-002 | AI agent harness | Trace-based agent and model evaluation | Investigation | Needs Investigation |
| AI-003 | AI agent harness | Persistent memory and prior-session retrieval | Investigation | Needs Investigation |

## Observability

- **OBS-001 — Source-level observation timestamps.** Trace envelope timestamps currently mark event creation. Protocol records already include an `observed_at` field, but there is no consistent source timestamp across network and protocol layers. Review capture points and clock semantics before extending the contract. Related: [README trace ordering][readme], 0070, 0099.
- **OBS-002 — Chronological cross-layer trace timeline.** Buffers can publish HTTP and MCP records independently. Sequence IDs order publication. Explore viewer support that distinguishes source observation, publication order, and uncertain ordering while preserving original timestamps. Depends on OBS-001. Earlier viewer proposals on filtering and time display are related and should be reconciled when viewer work is scoped. Related: 0066, [README trace ordering][readme].
- **OBS-003 — Network queue overflow reporting.** The bounded network queue currently drops new records when full. Evaluate bounded reporting that distinguishes lost observations from confirmed missing exchanges and cannot worsen queue pressure. Existing protocol omission counts address a different boundary. Related: 0099.
- **OBS-004 — HTTP exchange and MCP message correlation.** Network IDs associate HTTP request and response records. MCP records have separate correlation, and an SSE exchange can contain several messages or lack a usable initiating ID. Explore an authoritative association with explicit unknown states. Avoid inferring matches from arrival time, repeated payloads, or RPC IDs alone. Related: 0070, 0094, 0099.
- **OBS-005 — Extended HTTP network metrics.** Current elapsed time reaches response headers. Investigate stream termination and completion timing, encoded and decoded payload sizes, and compression ratios. Distinguish natural consumption from full exchange lifetime and reads from actual transmission. Any stream-level work should preserve ownership and avoid additional reads. Related: 0070, 0098.
- **OBS-006 — Network failure coverage.** Hook-based tracing reports HTTP request errors that reach ESKit, while some are handled by the SDK or never produce response headers. Review which additional failure and termination signals are authoritative and worth exposing. Related to OBS-005. Related: 0098, 0099.
- **OBS-007 — HTTP body observation boundaries.** Network tracing captures metadata. MCP protocol capture covers a different representation and is not a general HTTP body record. If a concrete diagnostic need arises, investigate bounded partial or encoded representations and separate disclosure rules without a competing reader. Related to OBS-005 and SEC-003. Related: 0070, 0097, 0098.
- **OBS-008 — Shared native command lifecycle observation.** Standalone MCP traces cover instrumented operations. Command-level start and completion, and wider native execution migration, were deferred to avoid MCP-only command contracts. Revisit with shared CLI and tool lifecycle semantics. Related: 0055, 0069.

- **OBS-009 — Extended network observability across ESKit transports.** Investigate extending HTTP observation to Elasticsearch REST operations and potentially LLM provider requests. Assess transport compatibility, reusable event contracts, authoritative provenance, disclosure, and session trace configuration. Related: 0098, 0109.

## Data policy and security

- **SEC-001 — Operational diagnostic redaction.** The sensitive profile masks the entire missing-credential diagnostic because its diagnostics surface masks message fields wholesale. It does not detect a credential value or match the variable name specifically. Explore structured local diagnostics with explicit safe fields and preserve protection for untrusted error text. Related to SEC-002. Related: [Sensitive profile][sensitive], 0071, and the missing-credential investigation.
- **SEC-002 — Actionable human-readable failure output.** JSON retains `reason: "missing_credential"` when the diagnostic is redacted, while human output can show only `[REDACTED]`. Explore displaying a safe reason or actionable hint through the normal renderer even when prose is withheld. Review together with SEC-001 while keeping rendering separate from disclosure. Related: [CLI diagnostics][cli], 0036.
- **SEC-003 — Disclosure coverage across destinations.** ESKit has destination-aware policy selection and the sensitive profile already covers CLI results, AI console transcript, traces and external listeners. Review remaining or uneven coverage in logging, persisted artifacts, and admission to LLM context, including how trusted provenance reaches each boundary. The current MCP provider admission boundary is passthrough-only. LLM-generated output temporarily uses passthrough for trusted provider IDs. Investigate configurable per-provider LLM disclosure policies as its replacement. Prompt observations can repeat admitted tool results in mixed-source history. Investigate finer-grained provenance and disclosure for mixed histories and broad memory protection. Related: [Policy registry][policy], 0070, 0071, 0073.
- **SEC-004 — Credentials embedded in URL paths.** URL handling protects selected components, but paths may carry tokens with no reliable generic marker. Review supported URI surfaces and policy-driven treatment without claiming comprehensive secret detection. Related to SEC-003. Related: [Sensitive profile][sensitive], 0073, 0099.
- **SEC-005 — Interactive prompt suppression under sensitive policy.** Operator validation found that the sensitive policy can suppress an interactive question while ESKit still waits for operator input. Investigate how to present a safe, actionable prompt or handle a withheld prompt without bypassing disclosure. Resolved through trusted LLM source attribution and refusal before reading stdin when the question cannot be displayed. Related to SEC-001, SEC-002, and SEC-003. Related: 0117, 0122.

## MCP integration

- **MCP-001 — Discovery caching.** Sessions already maintain catalog identity and check registration freshness. ESKit disables the SDK client cache on the controlled connection path. Investigate bounded reuse of discovered tools and resources, with authoritative cache invalidation, policy and configuration scope, and confirmation safety. Confirm which resource discovery surfaces the product should support. AI context activation retains its original catalog until the session ends. Investigate explicit refresh semantics separately from reuse. Related: 0106, [MCP client][client], [Invocation guard][guard].
- **MCP-002 — Extended server health diagnostics.** MCP status, connection, retry and cleanup already provide baseline signals. Identify operator questions those signals cannot answer before adding health probes, health history, or more granular failure classification. Investigate connection loss reporting and recovery separately from context registration. Related: 0055, 0058, 0099, 0106.
- **MCP-003 — Bounded invocation retries.** Connection retries already exist. The invocation guard permits one tool request per authorization and uncertain execution can have remote effects. Investigate repeat authorization, bounded attempts, operator consent, idempotency evidence and behavior after ambiguous outcomes. Connection reuse or request resumption is a separate concern. Related: [MCP client][client], [Invocation guard][guard], 0036, 0094.
- **MCP-004 — Application-level cancellation.** Current interruption and transport cleanup handle the synchronous invocation boundary. A user-visible job cancellation lifecycle was deferred. Revisit with job ownership and the limits of remote cancellation and effect guarantees. Related: 0061,0061, 0094.
- **MCP-005 — Provider schema fidelity for discovered tools.** ESKit preserves literal schema values in both adapters, including `description: null` inside `const` and `enum`. The Ollama SDK can still drop schema keywords at its wire boundary. That provider limitation is documented separately from the resolved ESKit behavior. Execution continues to validate the original discovered schema. Related: 0101, 0102, 0117, SEC-003.

## MCP SDK maintenance

- **SDK-001 — Local SDK synchronization and compatibility.** A pinned editable development SDK and stock fallback already exist. Explore a reproducible sync workflow, isolated compatibility testing on both variants, and maintenance or retirement criteria for the experimental patch. Upstream acceptance and any submission are separate decisions. Related: 0092, 0096, 0097.

## AI agent harness

- **AI-001 — Optional planning and agent state.** The harness executes multi-step tool interactions and activates contexts. Investigate whether explicit plans or persisted agent state would help beyond existing messages, execution state and events. Origin: initial backlog proposal. Related: [AI session code][ai].
- **AI-002 — Trace-based agent and model evaluation.** Traces already capture agent and tool events. Explore repeatable evaluation over disclosed traces, with versioned fixtures, reproducible criteria and explicit handling of withheld data. Origin: initial backlog proposal. Related: [README tracing][readme], SEC-003.
- **AI-003 — Persistent memory and prior-session retrieval.** Current interaction history supplies session context. Explore opt-in retrieval across sessions, with user control over scope, retention and deletion, and authoritative disclosure before provider admission. Origin: initial backlog proposal. Related: [AI session code][ai], SEC-003.

## Maintenance

- Assign a stable ID when adding an explicitly deferred item or a discovered non-blocking limitation. Never reuse IDs.
- Reference the backlog ID when starting related design or implementation. Use `Planned` or `In Progress` only when work is actually approved or underway.
- Keep resolved, rejected and superseded entries for history. Link findings when marking an item resolved, and link its replacement when superseded.
- Keep entries concise. Link full plans and findings rather than copying them. Record acceptance criteria only when requirements have been established.

### References

Numbered handovers and findings below live in the external ESKit updates folder. Code references are relative to this repository.

[readme]: README.md#mcp-http-network-tracing
[ai]: eskit/cli.py
[cli]: eskit/cli_mcp.py
[client]: eskit/clients/mcp_client.py
[guard]: eskit/clients/mcp_invocation.py
[policy]: eskit/data_policy.py
[sensitive]: eskit/sensitive_data.py
- 0036 — `0036-phase-1c3f-external-tool-diagnostics-completed.md`
- 0055 — `0055-phase-1c5d-standalone-mcp-tracing-completed.md`
- 0058 — `0058-phase-1c5d1-event-contract-enrichment-completed.md`
- 0061 — `0061-phase-1c5e-design-approval.md`
- 0066 — `0066-phase-1c5e2-mcp-protocol-observability-investigation.md`
- 0069 — `0069-mcp-network-observability-and-practical-data-policy-design.md`
- 0070 — `0070-phase-1c5e2-network-observability-and-data-policy-design.md`
- 0071 — `0071-phase-1c5e2-sensitive-data-policy-completed.md`
- 0073 — `0073-sensitive-data-policy-follow-up-completed.md`
- 0092 — `0092-mcp-sdk-local-development-integration-findings.md`
- 0094 — `0094-mcp-sdk-protocol-tracer-integration-findings.md`
- 0096 — `0096-mcp-sdk-protocol-tracer-finalization-findings.md`
- 0097 — `0097-httpx2-maintainer-tracing-hook-findings.md`
- 0098 — `0098-phase-1c5e-basic-network-observability-implementation.md`
- 0099 — `0099-phase-1c5e-basic-network-observability-findings.md`
- 0101 — `0101-phase-1c6a-mcp-tool-exposure-and-registration-plan.md`
- 0102 — `0102-phase-1c6a-mcp-tool-exposure-and-registration-findings.md`
