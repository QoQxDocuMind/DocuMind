"""Configuration for `backend.auditing` (Model Tiering, loop caps, HITL, output paths)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class AuditingConfig:
    strong_model: str = "anthropic/claude-haiku-5.5"
    fast_model: str = "anthropic/claude-haiku-5.5"
    strong_reasoning_effort: str = "medium"
    fast_reasoning_effort: str = "low"
    api_base_url: str = "https://openrouter.ai/api/v1"
    api_key: str = ""
    timeout_sec: float = 90.0

    trace_max_steps: int = 5
    verify_max_retries: int = 1
    max_concurrency: int = 8
    require_plan_approval: bool = False

    max_topics_cap: int = 150
    plan_batch_size: int = 35
    plan_max_toc_docs: int = 30
    top_keywords: int = 40
    top_similar_pairs: int = 200
    cluster_sim_threshold: float = 0.65
    cluster_max_size: int = 12
    cluster_max_edges: int = 2000

    outputs_root: Path = Path("data/outputs/audits")
    runs_root: Path = Path("data/outputs/runs")

    @classmethod
    def from_env(cls) -> AuditingConfig:
        repo_root = Path(__file__).resolve().parents[3]
        api_key = (
            os.getenv("OPENROUTER_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or ""
        ).strip()
        default_model = (os.getenv("OPENROUTER_MODEL") or "anthropic/claude-haiku-5.5").strip()
        return cls(
            strong_model=(os.getenv("AUDIT_STRONG_MODEL") or default_model).strip(),
            fast_model=(os.getenv("AUDIT_FAST_MODEL") or default_model).strip(),
            strong_reasoning_effort=(os.getenv("AUDIT_STRONG_THINKING") or "medium").strip().lower(),
            fast_reasoning_effort=(os.getenv("AUDIT_FAST_THINKING") or "low").strip().lower(),
            api_base_url=(os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1").strip().rstrip("/"),
            api_key=api_key,
            trace_max_steps=max(1, _env_int("AUDIT_TRACE_MAX_STEPS", 5)),
            verify_max_retries=max(0, _env_int("AUDIT_VERIFY_MAX_RETRIES", 1)),
            max_concurrency=max(1, _env_int("AUDIT_MAX_CONCURRENCY", 8)),
            require_plan_approval=_env_bool("AUDIT_REQUIRE_PLAN_APPROVAL", False),
            max_topics_cap=max(1, _env_int("AUDIT_MAX_TOPICS_CAP", 150)),
            plan_batch_size=max(5, _env_int("AUDIT_PLAN_BATCH_SIZE", 35)),
            plan_max_toc_docs=max(5, _env_int("AUDIT_PLAN_MAX_TOC_DOCS", 30)),
            cluster_sim_threshold=_env_float("AUDIT_CLUSTER_SIM_THRESHOLD", 0.65),
            cluster_max_size=max(3, _env_int("AUDIT_CLUSTER_MAX_SIZE", 12)),
            cluster_max_edges=max(100, _env_int("AUDIT_CLUSTER_MAX_EDGES", 2000)),
            outputs_root=repo_root / "data" / "outputs" / "audits",
            runs_root=repo_root / "data" / "outputs" / "runs",
        )
