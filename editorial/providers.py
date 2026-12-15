"""Five clean provider interfaces and OpenAI Responses/Images/Transcribe implementation."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
from typing import Any, Protocol

import aiohttp

from .config import EditorialConfig


@dataclass(frozen=True)
class TextResult:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    sources: list[str] | None = None


@dataclass(frozen=True)
class ImageResult:
    image_bytes: bytes
    model: str
    revised_prompt: str | None = None
    cost_usd: float = 0.0


@dataclass(frozen=True)
class VisionResult:
    approved: bool
    issues: list[str]
    improved_prompt: str | None
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True)
class SpeechResult:
    text: str
    model: str
    cost_usd: float = 0.0


class TextProvider(Protocol):
    async def generate(self, system_prompt: str, user_prompt: str) -> TextResult: ...


class SearchProvider(Protocol):
    async def research(self, system_prompt: str, query_prompt: str) -> TextResult: ...


class ImageProvider(Protocol):
    async def generate_image(self, prompt: str, high_quality: bool = False) -> ImageResult: ...


class VisionProvider(Protocol):
    async def inspect_image(
        self, image_bytes: bytes, post_text: str, image_prompt: str
    ) -> VisionResult: ...


class SpeechProvider(Protocol):
    async def transcribe(self, audio_bytes: bytes, filename: str = "voice.ogg") -> SpeechResult: ...


def _extract_response_text(data: dict[str, Any]) -> str:
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"].strip()
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                txt = block.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
    return "\n".join(parts).strip()


def _estimate_token_cost(input_tokens: int, output_tokens: int) -> float:
    # Conservative fallback estimate if exact per-model pricing is not returned by API.
    return round((input_tokens * 2.5 + output_tokens * 10.0) / 1_000_000.0, 5)


class OpenAIProviders:
    """Single-app OpenAI adapter implementing all 5 editorial provider interfaces."""

    def __init__(self, config: EditorialConfig, timeout_seconds: int = 90):
        self.config = config
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    def _headers(self) -> dict[str, str]:
        if not self.config.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        return {"Authorization": f"Bearer {self.config.openai_api_key}"}

    async def list_available_models(self) -> list[str]:
        """Free preflight check (GET /v1/models) before any paid generation."""
        url = f"{self.config.openai_base_url}/models"
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.get(url, headers=self._headers()) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /models HTTP {resp.status}: {data}")
                return sorted(str(m.get("id")) for m in data.get("data") or [] if m.get("id"))

    async def _post_responses(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.config.openai_base_url}/responses"
        headers = {**self._headers(), "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /responses HTTP {resp.status}: {data}")
                return data

    async def generate(self, system_prompt: str, user_prompt: str) -> TextResult:
        model = self.config.openai_text_model
        data = await self._post_responses(
            {
                "model": model,
                "input": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        )
        usage = data.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        return TextResult(
            text=_extract_response_text(data),
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(in_tok, out_tok),
        )

    async def research(self, system_prompt: str, query_prompt: str) -> TextResult:
        model = self.config.openai_text_model
        data = await self._post_responses(
            {
                "model": model,
                "tools": [{"type": "web_search_preview"}],
                "input": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": query_prompt},
                ],
            }
        )
        usage = data.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        return TextResult(
            text=_extract_response_text(data),
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(in_tok, out_tok) + 0.01,
        )

    async def generate_image(self, prompt: str, high_quality: bool = False) -> ImageResult:
        model = (
            self.config.openai_image_model_hq
            if high_quality
            else self.config.openai_image_model_default
        )
        url = f"{self.config.openai_base_url}/images/generations"
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload = {
            "model": model,
            "prompt": prompt,
            "size": "1536x1024",
            "output_format": "jpeg",
        }
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /images/generations HTTP {resp.status}: {data}")
        item = (data.get("data") or [{}])[0]
        b64 = item.get("b64_json")
        if not b64:
            raise RuntimeError("OpenAI image response did not contain b64_json")
        img_bytes = base64.b64decode(b64)
        cost = 0.20 if high_quality else 0.06
        return ImageResult(
            image_bytes=img_bytes,
            model=model,
            revised_prompt=item.get("revised_prompt"),
            cost_usd=cost,
        )

    async def inspect_image(
        self, image_bytes: bytes, post_text: str, image_prompt: str
    ) -> VisionResult:
        model = self.config.openai_vision_model
        b64 = base64.b64encode(image_bytes).decode("ascii")
        rubric = (
            "Ты строгий инженер-строитель и фоторедактор. Проверь изображение на строительную "
            "достоверность (краны, опалубка, арматура, СИЗ/каски, геометрия, отсутствие мусорных "
            "надписей и невозможных конструкций). Верни СТРОГО JSON без markdown: "
            '{"approved": true|false, "issues": ["..."], "improved_prompt": "..." или null}.'
        )
        data = await self._post_responses(
            {
                "model": model,
                "input": [
                    {"role": "system", "content": rubric},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": f"Промпт: {image_prompt}\n\nТекст поста:\n{post_text[:1200]}",
                            },
                            {
                                "type": "input_image",
                                "image_url": f"data:image/jpeg;base64,{b64}",
                            },
                        ],
                    },
                ],
            }
        )
        usage = data.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        raw = _extract_response_text(data)
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"approved": False, "issues": [f"Non-JSON verdict: {raw[:160]}"], "improved_prompt": None}
        return VisionResult(
            approved=bool(parsed.get("approved", False)),
            issues=[str(x) for x in (parsed.get("issues") or [])],
            improved_prompt=parsed.get("improved_prompt"),
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(in_tok, out_tok),
        )

    async def transcribe(self, audio_bytes: bytes, filename: str = "voice.ogg") -> SpeechResult:
        model = self.config.openai_stt_model
        url = f"{self.config.openai_base_url}/audio/transcriptions"
        form = aiohttp.FormData()
        form.add_field("model", model)
        form.add_field("language", "ru")
        form.add_field("file", audio_bytes, filename=filename, content_type="audio/ogg")
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=self._headers(), data=form) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /audio/transcriptions HTTP {resp.status}: {data}")
        return SpeechResult(
            text=str(data.get("text") or "").strip(),
            model=model,
            cost_usd=0.01,
        )
