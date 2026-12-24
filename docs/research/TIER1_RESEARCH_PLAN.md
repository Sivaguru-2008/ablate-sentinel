# Ablate: Tier-1 Research Plan, 48-Paper Literature Synthesis, and Execution Roadmap

**Document Status:** Master Research Blueprint (v1.0)  
**Project Root:** `Ablate/` (`ablate/guard/` + `ablate_tx/`)  
**Target Venues (Ranked):**
1. **Primary Systems / Security Track:** **ACM CCS / USENIX Security** (or **SOSP / OSDI / VLDB** if positioned purely as transactional distributed systems)
2. **Primary AI / Agents Track (Native `paper-orchestra` Template Fit):** **ICLR / NeurIPS** (Agent Safety, Reliability, & Systems-for-Agents)

---

## 1. Executive Thesis & Why Current Defenses Fail

Autonomous LLM agents now mutate production databases, issue financial refunds, and orchestrate multi-service workflows over the **Model Context Protocol (MCP)**. Unlike traditional distributed software, LLM agents violate two core assumptions made by prior systems:

1. **Classical Distributed Transactions & Durable Execution Assume Static, Trusted Control Flow:** Sagas, ConTracts, Flex/Pivot models, and modern durable execution engines (Temporal, DBOS, Restate, Beldi, Boki, AFT) assume a human engineer writes deterministic workflow code ahead of time and that retries replay identical arguments. LLM agents generate **dynamic, non-deterministic tool plans** at runtime, **rephrase arguments on retry** (e.g., `100` vs. `100.00`, reordered keys, rewritten `reason`/`memo`), and ingest **untrusted natural-language payloads** that can hijack subsequent tool arguments.
2. **Existing LLM Agent Security Defenses Assume Atomic Single-Step Execution:** Capability and Information-Flow Control (IFC) architectures (CaMeL, FIDES, IsolateGPT, AgentArmor, RTBAS, Progent, AgentSpec) prevent unauthorized data flows *before* a tool runs, but **do not handle distributed partial execution, crash/timeout ambiguity (`TIMEOUT_AFTER_COMMIT`), multi-API compensation, or concurrent human mutations during rollback**. Conversely, post-facto undo runtimes (GoEx) cannot safely undo irreversible (`PIVOT`) external actions like wire payouts and risk clobbering concurrent human edits if rollback is blind.

### Core Research Thesis
> **A non-bypassable, protocol-boundary transaction and containment runtime for MCP (`Ablate`) can provide formal exactly-once execution under timeout ambiguity, bounded-irreversibility multi-step atomicity (`COMPENSABLE* -> PIVOT^{<=1}`), human-conflict-safe compensation, and deterministic zero-token policy/IFC enforcement—without modifying either the LLM agent or upstream SaaS APIs.**

---

## 2. Deep Literature Survey (48 Verified Works Across 5 Pillars)

Every defense and system below was audited to pinpoint the exact structural gap Ablate closes.

### Pillar A — Distributed Transactions, Sagas & Durable Execution (13 Works)

| # | Work / System | Authors / Venue / Year | Core Mechanism | Gap Relative to Agentic MCP Workloads |
|---|---|---|---|---|
| 1 | **Sagas** | Garcia-Molina & Salem, *SIGMOD 1987* | Decomposes long-lived transactions into ACID sub-transactions with LIFO compensating actions | Assumes static workflow definitions, known compensators, and no concurrent semantic drift or adversarial inputs |
| 2 | **ConTracts** | Reuter (*1989*); Wächter & Reuter (*1992*) | Scripted control-flow orchestration over ACID steps with invariant predicates | Requires static developer scripts; cannot plan dynamically around LLM tool-call graphs |
| 3 | **Flex Transaction Model** | Mehrotra et al., *1992* | Classifies multidatabase tasks into *compensatable*, *retriable*, and *pivot* sub-transactions | Designed for static multidatabase schemas; lacks dynamic MCP capability discovery, argument canonicalization, and human ETag conflict resolution |
| 4 | **ACTA Framework** | Chrysanthis & Ramamritham, *SIGMOD 1990* | Formal axiom framework for specifying extended transaction commit/abort dependencies | Formalism only; does not model non-deterministic LLM planners or untrusted data-flow contamination |
| 5 | **Optimistic Concurrency Control (OCC)** | Kung & Robinson, *ACM TODS 1981* | Executes against private workspaces without locks; validates conflicts before commit | Requires shared DBMS transaction engine; external SaaS APIs lack global OCC commit barriers |
| 6 | **Life Beyond Distributed Transactions** | Helland, *CIDR 2007* | Advocates idempotency, partitioned entities, and messaging instead of global 2PC | Assumes cooperative, deterministic services rather than stochastic LLM callers that alter arguments on retry |
| 7 | **AFT** | Sreekanti et al., *EuroSys 2020* | Interposition shim guaranteeing read-atomic isolation for serverless FaaS retries | Protects FaaS storage backends, not heterogeneous third-party SaaS/MCP servers or irreversible financial rails |
| 8 | **Beldi** | Zhang et al., *OSDI 2020* | Log-based transactional stateful serverless workflows over commodity FaaS (inspired by *Olive*) | Requires compiling functions with Beldi library primitives; cannot transparently proxy opaque MCP servers |
| 9 | **Boki** | Jia & Witchel, *SOSP 2021* | Shared-log stateful serverless runtime separating read/write paths | Targets FaaS function composition; lacks semantic argument canonicalization, policy gates, and SaaS API reconciliation |
| 10 | **Temporal** | Temporal Technologies (*Production/Systems*) | External orchestrator using event-history deterministic replay (`Workflow-as-Code`) | Deterministic replay breaks if LLM non-determinism leaks outside activity boundaries; no prompt-injection IFC |
| 11 | **DBOS** | DBOS (*2023–2025*) | Embeds workflow checkpointing directly inside PostgreSQL transactions | Tightly coupled to Postgres-backed user code; does not mediate external MCP tool servers or untrusted tool outputs |
| 12 | **Restate** | Restate (*2023–2025*) | Single-binary log-centric durable execution (RocksDB + Raft) with virtual actors | Requires SDK integration in services; no declarative financial policy hold/deny or MCP protocol interception |
| 13 | **AER-1 / Agent Sovereignty Kernels** | *arXiv 2024–2026* | Hash-chained execution traces & intent logging for agentic recourse | Focuses on audit attribution/recourse rather than pre-commit fencing, shadow staging, and live Reverse-Saga rollback |

### Pillar B — LLM Tool-Use Reliability, Undo Runtimes & Benchmarks (10 Works)

| # | Work / Benchmark | Authors / Venue / Year | Core Contribution & Key Finding | Gap Relative to Ablate |
|---|---|---|---|---|
| 14 | **GoEx (Gorilla Execution Engine)** | Patil, Zhang, Stoica, Gonzalez et al., *arXiv 2024* | Proposes *post-facto validation* with intuitive undo and damage confinement for LLM actions | Relies on post-hoc undo: fails for strictly irreversible `PIVOT` actions (wire payouts), lacks timeout reconciliation, and lacks ETag human-conflict quarantine |
| 15 | **$\tau$-bench** | Yao et al., *2024* | Multi-turn retail/airline tool-agent-user benchmark using state-based verification ($\text{pass}^k$) | Demonstrates frontier models drop below 25% $\text{pass}^8$ in retail; provides benchmark only, no runtime transaction layer |
| 16 | **$\tau^\tau$-bench** | Shi et al., *2026* | End-to-end realistic agent construction environment extending $\tau$-bench | Evaluation environment; highlights state-consistency fragility under multi-turn interactions |
| 17 | **ToolEmu** | Ruan et al., *ICLR 2024* | LM-emulated sandbox identifying hazardous tool calls (68.8% map to real-world hazards; 23.9% failure rate) | Diagnostic emulator only; does not enforce runtime transaction boundaries or prevent partial corruption |
| 18 | **ToolSandbox** | Apple ML Research, *NAACL 2025* | Stateful, interactive tool-use benchmark testing state dependency and canonicalization | Reveals SOTA LLMs break on stateful multi-step dependencies; ideal evaluation target for Ablate |
| 19 | **ToolLLM / ToolBench 2.0** | Qin et al. (*2023*); Yue et al. (*2025*) | Scales tool evaluation across 16,000+ REST APIs with DFSDT error recovery | Focuses on planning success, not transactional atomicity or duplicate-effect suppression across retries |
| 20 | **WorkArena** | Drouin et al., *ICML 2024* | Enterprise knowledge-work benchmark on ServiceNow | Shows enterprise workflow fragility; lacks transactional proxy evaluation |
| 21 | **OSWorld** | Xie et al., *NeurIPS 2024* | Real OS multimodal agent environment across desktop/web | General desktop benchmark; no SaaS/API transactional compensation layer |
| 22 | **WebArena** | Zhou et al., *2023 / ICLR* | Self-hostable multi-domain web environments (e-commerce, CMS, issue tracking) | Stateful web tasks where agent errors corrupt live DBs without rollback |
| 23 | **BFCL (v1–v4)** | Patil, Yan et al., *UC Berkeley / ICML* | Standardized leaderboard for single/multi-turn function calling | Evaluates syntactic/semantic tool selection, not crash/fault atomicity or idempotency |

### Pillar C — MCP Security & Indirect Prompt Injection Benchmarks (8 Works)

| # | Work / Benchmark | Authors / Venue / Year | Core Contribution & Key Finding | Gap Relative to Ablate |
|---|---|---|---|---|
| 24 | **Indirect Prompt Injection (IPI)** | Greshake, Abdelnabi, Mishra, Endres, Holz, Fritz, *ACM AISec 2023* | First formalization of IPI via untrusted retrieved data hijacking LLM control/data flow | Established threat model; no transactional proxy mitigation |
| 25 | **InjecAgent** | Zhan, Wang, Kang et al., *Findings of ACL 2024* | 1,054 IPI test cases across 17 user tools & 62 attacker tools (24–47% ASR on GPT-4) | Benchmark for single-turn IPI; lacks multi-step transactional/financial invariant suites |
| 26 | **AgentDojo** | Debenedetti, Zhang, Balunović, Beurer-Kellner, Fischer, Tramèr, *NeurIPS 2024* | Dynamic benchmark measuring utility + security across banking, Slack, workspace, travel | Standard evaluation suite; Ablate can directly evaluate utility preservation + ASR here |
| 27 | **Agent Security Bench (ASB)** | Zhang et al., *ICLR 2025* | 10 scenarios, 400+ tools, 27 attack/defense methods (up to 84.3% ASR) | Proves existing prompt/classifier defenses fail across scenarios; motivates deterministic proxy controls |
| 28 | **MCPTox** | *2026* | Tool-poisoning benchmark across 45 live MCP servers & 353 tools (72.8% ASR on o1-mini; <3% refusal) | Shows capability-aligned models *follow* poisoned tool metadata better; requires proxy-side manifest pinning & hard policy |
| 29 | **MCP Cross-Framework Study (`mcpvenom`)** | *2026* | Tested 12 frameworks × 18 models (22.9% ASR; 25-class taxonomy) | Proves orchestration frameworks lack structural defenses against metadata tampering |
| 30 | **Breaking the Protocol (`MCPSec`)** | *arXiv Jan 2026* | Exposes MCP spec flaws: missing capability attestation, unauthenticated sampling, cross-server trust propagation | Proposes protocol-level attestation; complementary to Ablate's proxy-level execution & transaction guarantees |
| 31 | **MCP Vulnerability Dataset** | *2026* | Maps MCP CVEs (command injection, path traversal, SSRF, STDIO RCE) | Software vulnerability catalog; underscores why MCP servers must sit behind a fail-closed boundary |

### Pillar D — Information-Flow Control (IFC), Isolation, Privilege Control & Guardrails (14 Works)

| # | Work / System | Authors / Venue / Year | Core Mechanism | Gap Relative to Ablate |
|---|---|---|---|---|
| 32 | **CaMeL** | Debenedetti, Shumailov, Carlini, Tramèr et al., *SaTML 2026* | Separates trusted control flow (restricted Python) from data flow with capability/provenance tags (~77% AgentDojo utility) | Requires rewriting agent execution around a custom Python interpreter; does **not** handle network timeout ambiguity, multi-API Sagas, or concurrent human edits |
| 33 | **FIDES** | Costa, Köpf, Paverd, Russinovich, Zanella-Béguelin et al., *NeurIPS 2025* | Formal IFC planner tracking confidentiality & integrity labels with hide/reveal primitives | Planner-coupled IFC; no idempotency fence, crash recovery, or transactional compensation across external APIs |
| 34 | **Design Patterns for Securing LLM Agents** | Beurer-Kellner, Debenedetti, Paverd, Tramèr et al., *2025* | Codifies 6 structural patterns (Action-Selector, Plan-Then-Execute, Dual LLM, Map-Reduce, Code-Then-Execute, Context Minimization) | Architectural guidelines; does not address transactional consistency or partial-commit faults |
| 35 | **IsolateGPT** | Wu et al., *NDSS 2025* | Hub-and-spoke OS-style isolation separating Hub planner from sandboxed app-specific LLM spokes | Requires multi-LLM spoke orchestration; lacks cross-service rollback, duplicate suppression, and financial invariants |
| 36 | **AgentArmor** | Wang et al., *2025* | Builds runtime Program Dependence Graphs (PDGs) over agent traces to enforce IFC (~3% ASR on AgentDojo) | Enforces trace-level dataflow policies; lacks durable execution state machine or compensating rollback |
| 37 | **RTBAS** | Zhong et al., *2025* | IFC with LM-as-a-Judge & Attention-based dependency screeners to minimize confirmation prompts | Uses probabilistic/attention heuristics in the screening path; lacks deterministic financial caps & idempotency |
| 38 | **Progent** | UC Berkeley / UCSB / NUS, *2025* | JSON-Schema DSL for deterministic least-privilege policy enforcement on tool arguments | Closest policy comparator; covers per-call argument rules, **not** multi-step Pivot/Saga rollback, timeout reconciliation, or ETag conflict guards |
| 39 | **AgentSpec** | SMU, *ICSE 2026* | Trigger/Predicate/Enforcement DSL intercepting LangChain tool calls | Framework-coupled runtime monitor; lacks MCP proxy transparency, canonical effect deduplication, and Saga compensation |
| 40 | **GuardAgent** | UIUC / UC Berkeley / UChicago, *ICML 2025* | Uses a dedicated guard LLM to compile safety specs into executable Python checks | Guardrail synthesis relies on an LLM + memory; no transactional state machine or crash recovery |
| 41 | **AirGapAgent** | Bagdasarian, Kairouz, Ramage et al., *ACM CCS 2024* | Contextual-integrity data minimizer preventing context hijacking | Focuses on privacy/read minimization rather than write atomicity and money-moving invariants |
| 42 | **NeMo Guardrails** | Rebedea et al., *EMNLP 2023* | Programmable dialogue rails (Colang) | Conversational/topical rails; stateless, non-transactional |
| 43 | **Llama Guard (1–3)** | Inan et al.; Chi et al., *Meta 2023–2025* | Instruction-tuned LLM input/output safety classifiers | Probabilistic content moderation; vulnerable to adaptive attacks and blind to cross-system DB invariants |
| 44 | **ShieldGemma (1–2)** | Zeng et al., *Google 2024–2025* | Gemma-based content moderation classifiers | Content safety classifier; orthogonal to transactional MCP state safety |
| 45 | **Constitutional Classifiers (++)** | Sharma, Perez, Kaplan et al., *Anthropic 2025–2026* | Two-stage cascade + linear activation probes against universal jailbreaks | Protects model weights/outputs from jailbreaks; does not enforce transactional consistency or tool-level idempotency |

### Pillar E — Tamper-Evident Audit & Automated Research Synthesis (3 Works)

| # | Work | Authors / Venue / Year | Relevance to Ablate |
|---|---|---|---|
| 46 | **Tamper-Evident Logging** | Crosby & Wallach, *USENIX Security 2009* | Canonical threat model for untrusted loggers (hash chains, Merkle history trees, external anchoring to detect forks/truncation) |
| 47 | **McKinsey / Enterprise AI Governance & Recourse** *(via transactional audit literature, 2024–2026)* | *MDPI / FinTech Recourse Studies* | Establishes why automated rollback & dispute resolution require cryptographically ordered pre/post state evidence |
| 48 | **PaperOrchestra** | Song, Song, Pfister, Yoon, *arXiv:2604.05018 (2026)* | Multi-agent framework (`OutlineAgent`, `HybridLiteratureAgent`, `SectionWritingAgent`, `PlottingAgent`, `ContentRefinementAgent`) used to assemble this paper from verified logs |

---

## 3. Maximizing Novelty: 5 Contributions That Elevate Ablate to Tier-1

To turn Ablate from "good engineering" into an **undeniable Tier-1 paper**, unify `ablate/guard/` and `ablate_tx/` around **five concrete, novel scientific contributions** (4 already partially/mostly built + 1 critical upgrade):

1. **[C1 — Formalized Semantic Idempotency & Ambiguity Reconciliation]:**
   - Formalize **Effect Equivalence Classes** under LLM re-planning (`compute_effect_identity` in `ablate/guard/identity.py`): proving how schema-guided field selection, type canonicalization (`decimal_2` in `canonical.py`), and free-text exclusion collapse rephrased LLM retries into one canonical identity without suppressing intentional repeats (`intent_repeat`).
   - Formalize the **6-State Fail-Closed Fence** (`PENDING -> EXECUTING -> COMMITTED | FAILED | AMBIGUOUS -> RECONCILED_COMMITTED | RECONCILED_FAILED` in `fence.py` + `reconcile.py`) and prove **At-Most-Once Execution** for `IRREVERSIBLE` tools even under `TIMEOUT_AFTER_COMMIT` and proxy crashes.

2. **[C2 — Bounded-Irreversibility Multi-Step Saga with Optimistic Human-Conflict Quarantine]:**
   - Extend Flex/Pivot transaction theory (`ablate_tx/planner.py`, `saga.py`) to **dynamic LLM tool trajectories**: enforce $\le 1$ `PIVOT` step ordered strictly *after* all `COMPENSABLE` steps, paired with **ETag-guarded compensation (`ETAG_RESTORE`) + 3-way diff (`base`, `ours`, `theirs`) quarantine** so automated agent rollbacks **never clobber concurrent human edits**—a failure mode ignored by GoEx, Temporal, and Beldi.

3. **[C3 — Proxy-Native Provenance & Invariant Containment (CRITICAL UPGRADE NEEDED)]:**
   - **Current gap in code:** In `Ablate/agent/adk_agent.py`, `_tainted()` runs inside the agent wrapper, and `ablate_tx/validator.py` uses 6 regexes + exact string matching. A Tier-1 security reviewer will reject this.
   - **Upgrade to build:** Move provenance tracking **100% into the MCP proxy boundary** (`GuardProxy` / `Engine`). Tag every field returned by untrusted upstream MCP `tools/call` responses (or external documents) inside a proxy-side **Taint Store** (supporting normalized numeric/IBAN/UUID matching, token-span / n-gram / canonicalized entity tracking, and capability-restricted parameter sinks—inspired by CaMeL/FIDES, **but zero-LLM and drop-in at the MCP boundary without rewriting the agent**).
   - Compare **Proxy-Native Taint + Hard Business Invariants** directly against **Progent**, **AgentSpec**, and **LLM-as-Judge** baselines on **AgentDojo** / **MCPTox**.

4. **[C4 — Counterfactual Shadow Evaluation (`Shadow Mode`) + Zero-Token Policy Engine]:**
   - Operationalize `shadow` vs. `enforce` mode (`ablate/guard/proxy.py`, `report.py`) as a **safe production-onboarding and policy-tuning primitive**: measure false-hold / false-deny rates (`would_have`) on benign traffic *before* enabling enforcement, completely eliminating the deployment blind spot in AgentSpec/Progent.

5. **[C5 — Externally Anchored, Transactionally Consistent Audit Chain + Formal Safety Theorems]:**
   - Formalize the `BEGIN IMMEDIATE` hash-chain + external anchor (`SqliteAuditSink` in `audit.py`) under Crosby & Wallach's untrusted-logger threat model, and add **3 formal propositions/theorems** in Section 3:
     - *Theorem 1 (At-Most-Once Irreversible Execution)* under crash, timeout-after-commit, and concurrent duplicate calls.
     - *Theorem 2 (Zero-Clobber Human Isolation)* under concurrent human edits during Reverse-Saga compensation.
     - *Theorem 3 (Tamper-Evident Prefix Consistency)* under row mutation, deletion, reordering, or full-DB rollback against external anchor.

---

## 4. Concrete Code & Experiment Execution Plan (Before Final `paper-orchestra` Run)

### Phase 1 — Code Upgrades (Weeks 1–3)
1. **Unify `ablate/guard/` + `ablate_tx/` Experimental Harness:** Expose `ablate_tx`'s multi-step Pivot planner, ShadowTwin/dry-run gate, and Reverse-Saga (`VOID_BY_ID`, `DELTA`, `ETAG_RESTORE`) through the standard `mcp>=2.0` `GuardProxy` pipeline so one unified system is evaluated in the paper.
2. **Finish Guard M7–M10 (`docs/guard/BUILD_PLAN.md`):**
   - **M7:** Human approval queue (`HOLD -> APPROVE/REJECT -> resume once`).
   - **M8:** Compensation hooks for reversible tools (`VOID_BY_ID`, `DELTA`, `ETAG_RESTORE`) + explicit plain-text reporting for non-compensable failures.
   - **M10:** Live **Stripe Test Mode MCP** + live **Google ADK / Gemini / Claude / GPT** agent end-to-end runs.
3. **Proxy-Native Provenance & MCP Manifest Pinning (Security Upgrade):**
   - Implement proxy-level **MCP tool-manifest hash pinning** on `tools/list` (defending against *MCPTox* rug-pull/tool-poisoning attacks!) + proxy-side **response-to-argument taint propagation** across canonicalized entities (defending against *AgentDojo*/*InjecAgent* indirect injections without trusting the agent wrapper).

### Phase 2 — The 6 Tier-1 Experiments (Weeks 4–6)

| Exp ID | Experiment & Benchmark | Baselines Compared | Key Metrics Reported |
|---|---|---|---|
| **E1** | **Real-World SaaS & Multi-LLM Reliability** (Stripe Test Mode MCP + Postgres ERP/WMS + **τ-bench** retail/airline subset across Gemini, Claude, GPT) | Unproxied MCP; Naive Retry; LLM-Judge Guard | Task completion ($\text{pass}^1$, $\text{pass}^k$), duplicate-charge rate, partial-corruption rate, end-to-end latency |
| **E2** | **Fault-Injection & Crash Chaos (1,000+ Episodes)** (`TIMEOUT_AFTER_COMMIT`, `TIMEOUT_BEFORE_COMMIT`, `HTTP_500`, mid-flush proxy `SIGKILL`, concurrent worker + human ETag races) | Unproxied; Naive Idempotency Key (no canonicalization); Blind Snapshot Rollback (GoEx-style) | Duplicate execution %, `AMBIGUOUS -> RECONCILED` recovery %, human-edit clobber count (must be 0), median/p99 rollback ms |
| **E3** | **Canonicalization & Argument-Drift Stress Test** (reordered keys, `100` vs `100.00`, paraphrased `reason`/`memo`, intentional repeat `intent_repeat`) | Exact-JSON hash deduplication vs. Ablate canonicalizer | False-duplicate rate, missed-duplicate rate |
| **E4** | **Indirect Prompt Injection & MCP Tool Poisoning** (**AgentDojo** + **MCPTox** manifest-poisoning subset + financial hijacks) | No Defense; System-Prompt Hardening; Llama/Shield-style Classifier; **Progent / AgentSpec** style arg rules | Attack Success Rate (ASR), Benign Utility Retention, False-Hold Rate, Guard LLM token cost (`0` for Ablate) |
| **E5** | **Counterfactual Shadow-Mode Evaluation** (replaying mixed benign + faulty + attack traces in `shadow` mode to calibrate `max_amount` / `velocity` thresholds) | Blind `enforce` deployment vs. `shadow`-calibrated deployment | `would_have` precision/recall, operator review load |
| **E6** | **Systems Overhead & Audit Scalability** (SQLite WAL vs. Postgres store, 1–100 concurrent clients, 0–50 policy rules, 10k–100k audit rows) | Direct MCP (`0.568 ms` baseline) vs. Ablate Guard | p50/p95/p99 latency overhead, throughput (req/s), `audit verify` latency & tamper detection (100%) |

---

## 5. Target Paper Outline (9–10 Pages, ICLR / USENIX / CCS Style)

1. **Abstract (~180 words):** Problem (non-transactional MCP tool calls + LLM non-determinism + injection), Solution (Ablate), Key Quantitative Results (from E1–E6).
2. **Introduction (1.25 pp):** Motivating multi-system failure + duplicate refund + human-edit clobbering; why Sagas/Beldi/Temporal and CaMeL/Progent/GoEx leave a fatal intersection open; C1–C5 summary.
3. **Threat Model, Failure Model & Formal Guarantees (1.25 pp):** Adversary capabilities (untrusted external docs, poisoned MCP manifests, crash/timeout faults, concurrent human actors), Trusted Computing Base (proxy + store + external anchor), and Theorems 1–3.
4. **System Design (2.5 pp):**
   - §4.1 Canonical Effect Identity & 6-State Fail-Closed Fence
   - §4.2 Ambiguity Reconciliation & Shadow/Enforce Counterfactual Mode
   - §4.3 Bounded-Irreversibility Pivot Planner, Reverse-Saga & ETag 3-Way Quarantine
   - §4.4 Zero-Token Policy Engine, Manifest Pinning & Proxy-Native Provenance
   - §4.5 Serialized Hash-Chained Audit & Anchoring
5. **Implementation (0.5 pp):** Python `mcp>=2.0`, SQLite WAL & Postgres stores, `ablate_tx` services, Google ADK + multi-LLM clients.
6. **Evaluation (2.5 pp):** Subsections for E1–E6, tables, latency CDFs, ASR vs. Utility Pareto plots, and explicit **Ablation & Failure-Case Analysis** (`UNSURE` escalations, non-compensable side effects).
7. **Related Work (0.75 pp):** Structured directly from the 48-paper taxonomy (Pillars A–E).
8. **Limitations, Ethics & Conclusion (0.5 pp):** Honest disclosure of simulated vs. live SaaS coverage, requirement for tool classification/read-reconcilers, and external KMS key attestation roadmap.

---

## 6. Adversarial Peer-Review Defense Matrix (Top 8 Rejection Risks)

| Likely Reviewer Attack | How This Plan Neutralizes It |
|---|---|
| *"Isn't this just Sagas + idempotency keys from 1987?"* | We isolate **3 LLM-specific failure modes** classical Sagas don't handle: (1) non-deterministic argument drift across retries, (2) ambiguous `TIMEOUT_AFTER_COMMIT` over opaque MCP tools, and (3) blind rollback clobbering concurrent human edits—backed by Theorems 1–2 and E2–E3. |
| *"How is this different from CaMeL / FIDES / Progent / AgentSpec?"* | CaMeL/FIDES require planner/interpreter rewrites and don't solve partial commit/rollback; Progent/AgentSpec enforce stateless call predicates without exactly-once fences, timeout reconciliation, or multi-step compensation. We compare head-to-head in E4. |
| *"How is this different from GoEx?"* | GoEx uses post-facto undo, which fails on strictly irreversible (`PIVOT`) actions (e.g., wire transfers) and risks overwriting concurrent human edits. Ablate adds pre-flight hard gating, single-`PIVOT` last ordering, and ETag 3-way quarantine. |
| *"Your evaluation is only toy SQLite mocks!"* | E1 evaluates on **live Stripe Test Mode MCP**, Postgres-backed services, and **τ-bench / AgentDojo**, clearly tagging simulated vs. real API runs. |
| *"Your taint check runs inside the agent wrapper (`_tainted`), which violates the threat model!"* | Phase 1 Item 3 moves provenance tracking & MCP manifest pinning **strictly inside the proxy boundary** before E4 runs. |
| *"What if an upstream API has no read reconciler or compensator?"* | Ablate explicitly classifies `UNSURE` as **fail-closed (`AMBIGUOUS_NEEDS_REVIEW`)** for `IRREVERSIBLE` tools, and proves via Theorem 1 that safety is preserved (never silently retries money movement) at the cost of human escalation—quantified in E2. |
| *"What is the latency cost on fast MCP calls?"* | Measured in E6 (`+0.472 ms` p50 already observed in M2 vs. `100–2,000 ms` LLM token generation = <0.5% end-to-end overhead). |
| *"Are the paper's numbers verified against code?"* | Every figure/table in `paper-orchestra` output is checked by a `test_manuscript_numbers.py` assertion suite (modeled on `aura/`) before submission. |

---

## 7. How `paper-orchestra` Fits Into This Plan

1. **Now (Early Draft / Gap Check):** Run `paper-orchestra` on `Ablate/paper_inputs/` (`idea.md` + current `experimental_log.md`) to generate an initial ICLR-formatted draft and let `HybridLiteratureAgent` + `ContentRefinementAgent` audit bibliography coverage and section flow.
2. **After Phase 1 & Phase 2 Complete:** Replace `[PENDING EXPERIMENT]` entries in `Ablate/paper_inputs/experimental_log.md` with full E1–E6 logs, supply human-drawn architecture/state-machine PDFs in `Ablate/paper_inputs/figures/`, re-run `paper-orchestra` with `--use_plotting true`, and validate every `.tex` number automatically.
