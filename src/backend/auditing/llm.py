"""OpenRouter LLM clients (Strong Model for Plan/Verify, Fast Model for Trace) + Multimodal helper."""

from __future__ import annotations

import base64
import mimetypes
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from backend.auditing.config import AuditingConfig


def _build_chat_model(
    config: AuditingConfig,
    model_name: str,
    *,
    reasoning_effort: str | None = None,
    temperature: float = 0.0,
) -> ChatOpenAI:
    if not config.api_key:
        raise ValueError("Missing OPENROUTER_API_KEY (or OPENAI_API_KEY) for Auditing LLM.")
    extra_body: dict[str, Any] | None = None
    if reasoning_effort and reasoning_effort != "none":
        extra_body = {"reasoning": {"effort": reasoning_effort}}
    return ChatOpenAI(
        model=model_name,
        api_key=config.api_key,
        base_url=config.api_base_url,
        temperature=temperature,
        timeout=config.timeout_sec,
        max_retries=2,
        extra_body=extra_body,
    )


def create_strong_llm(config: AuditingConfig) -> ChatOpenAI:
    """Strong / High-thinking model for `Plan` (Coverage) and `Verify` (Precision + Multimodal)."""
    return _build_chat_model(
        config,
        config.strong_model,
        reasoning_effort=config.strong_reasoning_effort,
        temperature=0.0,
    )


def create_fast_llm(config: AuditingConfig) -> ChatOpenAI:
    """Fast / Low-thinking model for `Trace` Mini-Agent tool-calling loop."""
    return _build_chat_model(
        config,
        config.fast_model,
        reasoning_effort=config.fast_reasoning_effort,
        temperature=0.0,
    )


def resolve_image_file(runs_root: Path, doc_id: str, image_path: str | None) -> Path | None:
    """Resolve a figure's relative `image_path` (e.g. `images/chart_1.png`) under `data/outputs/runs/<doc_id>/`."""
    if not image_path:
        return None
    p = Path(image_path)
    if p.is_file():
        return p
    cand = runs_root / doc_id / image_path.lstrip("/\\")
    return cand if cand.is_file() else None


def build_cached_system_message(text: str) -> SystemMessage:
    """Build a `SystemMessage` with Anthropic/OpenRouter ephemeral prompt caching (`cache_control`)."""
    return SystemMessage(
        content=[{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]
    )


def build_multimodal_human_message(
    text_prompt: str,
    image_entries: list[tuple[str, Path]],
) -> HumanMessage:
    """Build a LangChain `HumanMessage` attaching original figure/chart PNGs as base64 data URLs."""
    if not image_entries:
        return HumanMessage(content=text_prompt)

    blocks: list[dict[str, Any]] = [{"type": "text", "text": text_prompt}]
    for label, img_path in image_entries:
        mime, _ = mimetypes.guess_type(str(img_path))
        mime = mime or "image/png"
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        blocks.append({"type": "text", "text": f"[Original Image for {label}: {img_path.name}]"})
        blocks.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
        )
    return HumanMessage(content=blocks)
