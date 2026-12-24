# Auditing LangGraph Workflow

```mermaid
%%{init: {'flowchart': {'curve': 'basis', 'nodeSpacing': 45, 'rankSpacing': 55}}}%%
flowchart TD
    START(["START"]) --> PLAN

    PLAN["`**1. plan**
    Strong LLM · 1 Call · Structured Output
    DocumentMap: TOC + Keywords + Similar Chunks`"]

    PLAN -.->|"HITL 1 (optional): interrupt()"| HITL1(["User approves / edits topics"])
    HITL1 -.-> PLAN

    PLAN -->|"No topics"| REPORT
    PLAN -->|"Send (×N parallel)"| TRACE

    TRACE["`**2. trace**
    Fast Model · Single Mini-Agent
    Loop 1: max_steps = 5`"]

    subgraph TOOLS["ParadeDB Tools (scoped to document_set_id)"]
        direction LR
        T1["`**search_hybrid**
        BM25 + HNSW + RRF`"]
        T2["`**expand_context**
        1-hop edges + notes`"]
        T3["`**query_table**
        SQL >200 rows`"]
        T4["`**submit_candidates**
        Real unit_ids`"]
    end

    TRACE <-->|"Tool Calls"| TOOLS

    TRACE -->|"CandidateConflict[]"| VERIFY

    VERIFY["`**3. verify**
    DB Re-hydration + Unit Check + Strong LLM/VLM
    No Tools · 4 Universal Questions`"]

    VERIFY -.->|"NEEDS_MORE_CONTEXT (max 1)"| TRACE
    VERIFY -->|"CONFLICT / OUTDATED / CONSISTENT"| REPORT

    REPORT["`**4. report**
    Python · 0% LLM
    Conflicts + Related Links + Matrix[] + Limitations`"]

    REPORT --> OUT[/"audit_report.json"/]
    OUT -.->|"HITL 2: Confirm / False Positive / Resolved"| UI(["UI Split-View & Matrix"])
    REPORT --> END(["END"])
```
