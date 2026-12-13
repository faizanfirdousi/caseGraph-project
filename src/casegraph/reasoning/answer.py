"""Answerer: one prompt, one model, temperature 0, structured output (§7.5).

Every call is cached on disk (``model + prompt_version + question + context_hash``),
so a rerun is free and exactly reproducible (§4.4, §8.2).

Mock-first: with no provider key configured, a deterministic extractive answerer
is used so the harness runs end to end offline. The returned object has the same
shape as the LLM path.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

from casegraph.config import VALID_ANSWER_MODES, require_api_key
from casegraph.reasoning.verify import CitedClaim
from casegraph.retrieval.packer import PackedContext
from casegraph.storage.cache import DiskCache, cache_key

PROMPT_VERSION = "answer-v2"

PROMPT = """You answer questions using ONLY the numbered evidence passages below.
Return a single JSON object with these keys:
  "answer": the shortest exact answer string (e.g. "Yes", "No", or the concise entity/name/value with no full-sentence padding; use "Insufficient information." when status is "insufficient").
  "status": one of "supported", "partially_supported", "insufficient".
  "claims": list of {"text", "document_id", "quote", "published_at"} where
            "quote" is copied verbatim from a passage and "document_id" matches
            that passage's header (empty list [] when status is "insufficient").
  "unknowns": list of what the evidence does not establish.
If the passages do not establish the answer, set "status" to "insufficient",
"answer" to "Insufficient information.", and "claims" to []. Never assert beyond the passages."""


@dataclass
class Answer:
    answer: str
    status: str
    claims: list[CitedClaim] = field(default_factory=list)
    graph_path: list[str] = field(default_factory=list)
    independence: dict | None = None
    unknowns: list[str] = field(default_factory=list)
    model: str = ""
    cost_usd: float = 0.0
    cached: bool = False


def context_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _first_sentence(text: str) -> str:
    stripped = text.strip()
    for end in (". ", "! ", "? "):
        idx = stripped.find(end)
        if idx != -1:
            return stripped[: idx + 1]
    return stripped


def _to_dict(answer: Answer) -> dict[str, Any]:
    data = asdict(answer)
    data["claims"] = [asdict(c) for c in answer.claims]
    return data


def _from_dict(data: dict[str, Any], *, cached: bool) -> Answer:
    claims = [CitedClaim(**c) for c in data.get("claims", [])]
    return Answer(
        answer=data.get("answer", ""),
        status=data.get("status", "insufficient"),
        claims=claims,
        graph_path=data.get("graph_path", []),
        independence=data.get("independence"),
        unknowns=data.get("unknowns", []),
        model=data.get("model", ""),
        cost_usd=float(data.get("cost_usd", 0.0) or 0.0),
        cached=cached,
    )


class Answerer:
    def __init__(
        self,
        cache: DiskCache,
        *,
        model: str = "gpt-4o-mini",
        prompt_version: str = PROMPT_VERSION,
        mode: str = "llm",
        completion_fn: Any = None,
    ) -> None:
        if mode not in VALID_ANSWER_MODES:
            raise ValueError(f"answer_mode must be one of {sorted(VALID_ANSWER_MODES)}; got {mode!r}")
        if mode == "llm" and completion_fn is None:
            require_api_key(f"Answerer (mode=llm, model={model})", model=model)
        self.cache = cache
        self.model = model
        self.prompt_version = prompt_version
        self.mode = mode
        self._completion_fn = completion_fn

    def answer(
        self,
        question: str,
        packed: PackedContext,
        *,
        system_id: str = "",
        graph_path: list[str] | None = None,
        system_prompt: str | None = None,
        prompt_version: str | None = None,
    ) -> Answer:
        effective_model = self.model if self.mode == "llm" else "stub"
        effective_pv = prompt_version or self.prompt_version
        key = cache_key(effective_model, effective_pv, question, context_hash(packed.context_text))
        cached = self.cache.get(key)
        if cached is not None:
            answer = _from_dict(cached, cached=True)
            if graph_path:
                answer.graph_path = graph_path
            return answer

        if self.mode == "llm":
            answer = self._llm(question, packed, graph_path, system_prompt=system_prompt)
        else:
            answer = self._mock(question, packed)
        self.cache.set(key, _to_dict(answer), model=effective_model)
        return answer

    def _mock(self, question: str, packed: PackedContext) -> Answer:
        if not packed.passages:
            return Answer(
                answer="Insufficient information.",
                status="insufficient",
                model="stub",
                unknowns=["no evidence packed"],
            )
        top = packed.passages[0]
        quote = _first_sentence(top.text)
        claim = CitedClaim(
            text=question,
            document_id=top.document_id,
            quote=quote,
            published_at=top.published_at,
        )
        return Answer(
            answer=quote,
            status="supported",
            claims=[claim],
            model="stub",
            unknowns=["stub answerer (--allow-stub): extractive stub, not an LLM"],
        )

    def _llm(
        self,
        question: str,
        packed: PackedContext,
        graph_path: list[str] | None,
        *,
        system_prompt: str | None = None,
    ) -> Answer:
        import json

        import litellm

        active_prompt = system_prompt or PROMPT
        if self._completion_fn is not None:
            messages = [
                {"role": "system", "content": active_prompt},
                {"role": "user", "content": f"{packed.context_text}\n\nQuestion: {question}"},
            ]
            content = self._completion_fn(messages)
            cost = 0.0
        else:
            require_api_key(f"Answerer (mode=llm, model={self.model})", model=self.model)
            messages = [
                {"role": "system", "content": active_prompt},
                {"role": "user", "content": f"{packed.context_text}\n\nQuestion: {question}"},
            ]
            extra = {"drop_params": True} if self.model.startswith("gemini/") else {}
            response = litellm.completion(
                model=self.model,
                messages=messages,
                temperature=0,
                max_tokens=2048,
                response_format={"type": "json_object"},
                **extra,
            )
            content = response.choices[0].message.content
            cost = float(getattr(response, "_hidden_params", {}).get("response_cost", 0.0) or 0.0)
        if isinstance(content, str):
            stripped = content.strip()
            if stripped.startswith("```"):
                stripped = stripped.strip("`").removeprefix("json").strip()
            content = stripped
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            return Answer(
                answer="Insufficient information.",
                status="insufficient",
                claims=[],
                graph_path=graph_path or [],
                unknowns=["LLM returned unparseable JSON"],
                model=self.model,
                cost_usd=cost,
            )

        claims = [
            CitedClaim(
                text=c.get("text", ""),
                document_id=c.get("document_id", ""),
                quote=c.get("quote", ""),
                published_at=c.get("published_at"),
            )
            for c in data.get("claims", [])
            if isinstance(c, dict)
        ]
        return Answer(
            answer=str(data.get("answer", "")),
            status=str(data.get("status", "insufficient")),
            claims=claims,
            graph_path=graph_path or list(data.get("graph_path", [])),
            unknowns=list(data.get("unknowns", [])),
            model=self.model,
            cost_usd=cost,
        )
