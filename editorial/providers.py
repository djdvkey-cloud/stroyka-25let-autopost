"""Five clean provider interfaces and OpenAI Responses/Images/Transcribe implementation (R09, R10)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import re
from typing import Any, Protocol

import aiohttp

from .config import EditorialConfig


class ConfirmedNoChargeError(RuntimeError):
    """Raised ONLY on confirmed pre-execution HTTP errors (400/401/403/404/422) with no billing."""


CONFIRMED_NO_CHARGE_HTTP = frozenset({400, 401, 403, 404, 422})


@dataclass(frozen=True)
class TextResult:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    is_estimated: bool = True
    sources: list[str] | None = None


@dataclass(frozen=True)
class ImageResult:
    image_bytes: bytes
    model: str
    revised_prompt: str | None = None
    cost_usd: float = 0.0
    is_estimated: bool = True


@dataclass(frozen=True)
class VisionResult:
    approved: bool
    issues: list[str]
    improved_prompt: str | None
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    is_estimated: bool = True


@dataclass(frozen=True)
class SpeechResult:
    text: str
    model: str
    cost_usd: float = 0.0
    is_estimated: bool = True


@dataclass(frozen=True)
class AudioSpeechResult:
    audio_bytes: bytes
    model: str
    voice: str
    cost_usd: float = 0.0
    is_estimated: bool = True


class TextProvider(Protocol):
    async def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        image_bytes_list: list[bytes] | None = None,
    ) -> TextResult: ...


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


# Reference per-1M-token USD pricing table (estimated; verify against live OpenAI billing).
MODEL_TOKEN_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-6.1-terra": (2.5, 10.0),
    "gpt-6.2-sol": (5.0, 15.0),
    "gpt-6.3-astra": (10.0, 30.0),
}


def strip_inline_citations(text: str) -> str:
    """Remove auto-injected web_search markdown citations and OpenAI tracking URLs from post text."""
    cleaned = text or ""
    # Parenthesized markdown citations: ([domain.com](https://...)) or multiple comma-separated
    cleaned = re.sub(
        r"[ \t]*\(\s*(?:\[[^\]]+\]\(https?://[^)\s]+\)\s*[,;]?\s*)+\)",
        "",
        cleaned,
    )
    # Standalone markdown links: [domain.com](https://...)
    cleaned = re.sub(r"[ \t]*\[[^\]]+\]\(https?://[^)\s]+\)", "", cleaned)
    # Bare OpenAI web_search tracking URLs
    cleaned = re.sub(r"[ \t]*\(?https?://[^\s)]*utm_source=openai[^\s)]*\)?", "", cleaned)
    # Tidy horizontal spacing before punctuation while preserving paragraph newlines
    cleaned = re.sub(r"[ \t]+([.,!?;:])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = "\n".join(line.rstrip() for line in cleaned.splitlines())
    return cleaned.strip()


def _parse_vision_json(raw: str) -> dict[str, Any]:
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return {
        "approved": False,
        "issues": [
            "Автоматическая проверка изображения не вернула структурированный ответ — оцените фото визуально."
        ],
        "improved_prompt": None,
    }


def _extract_response_text_and_sources(data: dict[str, Any]) -> tuple[str, list[str]]:
    sources: list[str] = []
    seen: set[str] = set()
    parts: list[str] = []

    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for block in item.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("output_text", "text") and isinstance(block.get("text"), str):
                parts.append(block["text"])
            for ann in block.get("annotations") or []:
                if not isinstance(ann, dict):
                    continue
                url = ann.get("url") or (ann.get("url_citation") or {}).get("url")
                title = ann.get("title") or (ann.get("url_citation") or {}).get("title") or ""
                if isinstance(url, str) and url and url not in seen:
                    seen.add(url)
                    sources.append(f"{title} — {url}".strip(" —") if title else url)

    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        text = data["output_text"].strip()
    else:
        text = "\n".join(parts).strip()
    return text, sources


def _estimate_token_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = MODEL_TOKEN_PRICING_PER_1M.get(model, (3.0, 12.0))
    return round((input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0, 5)


class OpenAIProviders:
    """Single-app OpenAI adapter implementing all 5 editorial provider interfaces."""

    def __init__(self, config: EditorialConfig, timeout_seconds: int = 90):
        self.config = config
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    def _headers(self) -> dict[str, str]:
        if not self.config.openai_api_key:
            raise ConfirmedNoChargeError("OPENAI_API_KEY is not configured")
        return {"Authorization": f"Bearer {self.config.openai_api_key}"}

    def _bound_prompt(self, text: str) -> str:
        limit = max(1000, self.config.max_prompt_chars)
        return text[:limit]

    async def list_available_models(self) -> list[str]:
        """Free preflight check (GET /v1/models) before any paid generation."""
        url = f"{self.config.openai_base_url}/models"
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.get(url, headers=self._headers()) as resp:
                data = await resp.json()
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    raise ConfirmedNoChargeError(f"OpenAI /models HTTP {resp.status}: {data}")
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /models HTTP {resp.status}: {data}")
                return sorted(str(m.get("id")) for m in data.get("data") or [] if m.get("id"))

    async def _post_responses(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.config.openai_base_url}/responses"
        headers = {**self._headers(), "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    raise ConfirmedNoChargeError(f"OpenAI /responses HTTP {resp.status}: {data}")
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /responses HTTP {resp.status}: {data}")
                return data

    async def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        image_bytes_list: list[bytes] | None = None,
    ) -> TextResult:
        model = self.config.openai_text_model
        sys_txt = self._bound_prompt(system_prompt)
        usr_txt = self._bound_prompt(user_prompt)

        if image_bytes_list:
            user_content: Any = [{"type": "input_text", "text": usr_txt}]
            for raw_img in image_bytes_list[:3]:
                b64 = base64.b64encode(raw_img).decode("ascii")
                user_content.append(
                    {"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"}
                )
        else:
            user_content = usr_txt

        data = await self._post_responses(
            {
                "model": model,
                "max_output_tokens": self.config.max_output_tokens_text,
                "input": [
                    {"role": "system", "content": sys_txt},
                    {"role": "user", "content": user_content},
                ],
            }
        )
        usage = data.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        text, sources = _extract_response_text_and_sources(data)
        text = strip_inline_citations(text)
        return TextResult(
            text=text,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(model, in_tok, out_tok),
            is_estimated=True,
            sources=sources or None,
        )

    async def research(self, system_prompt: str, query_prompt: str) -> TextResult:
        model = self.config.openai_text_model
        data = await self._post_responses(
            {
                "model": model,
                "max_output_tokens": self.config.max_output_tokens_text,
                "tools": [{"type": "web_search_preview"}],
                "input": [
                    {"role": "system", "content": self._bound_prompt(system_prompt)},
                    {"role": "user", "content": self._bound_prompt(query_prompt)},
                ],
            }
        )
        usage = data.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        text, sources = _extract_response_text_and_sources(data)
        text = strip_inline_citations(text)
        return TextResult(
            text=text,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(model, in_tok, out_tok) + 0.015,
            is_estimated=True,
            sources=sources or None,
        )

    async def generate_image(
        self, prompt: str, high_quality: bool = False, *, size: str = "1536x1024"
    ) -> ImageResult:
        model = (
            self.config.openai_image_model_hq
            if high_quality
            else self.config.openai_image_model_default
        )
        url = f"{self.config.openai_base_url}/images/generations"
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload = {
            "model": model,
            "prompt": prompt[:3500],
            "size": size,
            "output_format": "jpeg",
        }
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    raise ConfirmedNoChargeError(
                        f"OpenAI /images/generations HTTP {resp.status}: {data}"
                    )
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /images/generations HTTP {resp.status}: {data}")
        item = (data.get("data") or [{}])[0]
        b64 = item.get("b64_json")
        if not b64:
            raise RuntimeError("OpenAI image response did not contain b64_json")
        img_bytes = base64.b64decode(b64)
        usage = data.get("usage") or {}
        if usage:
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            cost = max(0.05, _estimate_token_cost(model, in_tok, out_tok))
        else:
            cost = 0.22 if high_quality else 0.08
        return ImageResult(
            image_bytes=img_bytes,
            model=model,
            revised_prompt=item.get("revised_prompt"),
            cost_usd=cost,
            is_estimated=True,
        )

    async def inspect_image(
        self, image_bytes: bytes, post_text: str, image_prompt: str
    ) -> VisionResult:
        model = self.config.openai_vision_model
        b64 = base64.b64encode(image_bytes).decode("ascii")
        rubric = (
            "Ты строгий инженер-строитель и фоторедактор. Проверь изображение на строительную "
            "достоверность (краны, опалубка, арматура, СИЗ/каски, геометрия, отсутствие мусорных "
            "надписей и невозможных конструкций). Пиши кратко (до 2 коротких замечаний). "
            "Верни СТРОГО JSON без markdown: "
            '{"approved": true|false, "issues": ["..."], "improved_prompt": "..." или null}.'
        )
        data = await self._post_responses(
            {
                "model": model,
                "max_output_tokens": self.config.max_output_tokens_vision,
                "input": [
                    {"role": "system", "content": rubric},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": f"Промпт: {image_prompt[:1500]}\n\nТекст поста:\n{post_text[:1200]}",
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
        raw, _sources = _extract_response_text_and_sources(data)
        parsed = _parse_vision_json(raw)
        return VisionResult(
            approved=bool(parsed.get("approved", False)),
            issues=[str(x) for x in (parsed.get("issues") or [])],
            improved_prompt=parsed.get("improved_prompt"),
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(model, in_tok, out_tok),
            is_estimated=True,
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
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    raise ConfirmedNoChargeError(
                        f"OpenAI /audio/transcriptions HTTP {resp.status}: {data}"
                    )
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /audio/transcriptions HTTP {resp.status}: {data}")
        # Conservative estimate scaled by payload size (~$0.006/min; ~10KB/s opus voice)
        est_minutes = max(0.5, len(audio_bytes) / (10_000.0 * 60.0))
        cost = round(est_minutes * 0.01, 4)
        return SpeechResult(
            text=str(data.get("text") or "").strip(),
            model=model,
            cost_usd=cost,
            is_estimated=True,
        )

    async def chat(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        *,
        image_bytes_list: list[bytes] | None = None,
        pdf_file: tuple[str, bytes] | None = None,
        use_web_search: bool = True,
    ) -> TextResult:
        """Multi-turn personal assistant chat via Responses API with optional Web Search, Vision and native PDF."""
        model = self.config.openai_text_model
        input_items: list[dict[str, Any]] = [
            {"role": "system", "content": self._bound_prompt(system_prompt)}
        ]
        safe_msgs = [m for m in messages if (m.get("content") or "").strip()]
        if not safe_msgs:
            safe_msgs = [{"role": "user", "content": "Привет!"}]

        for idx, msg in enumerate(safe_msgs):
            role = "assistant" if msg.get("role") == "assistant" else "user"
            txt = self._bound_prompt(str(msg.get("content") or ""))
            is_last_user = idx == len(safe_msgs) - 1 and role == "user"
            if is_last_user and (image_bytes_list or pdf_file):
                content: Any = [{"type": "input_text", "text": txt}]
                if pdf_file:
                    pdf_name, pdf_bytes = pdf_file
                    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
                    content.append(
                        {
                            "type": "input_file",
                            "filename": pdf_name or "document.pdf",
                            "file_data": f"data:application/pdf;base64,{pdf_b64}",
                        }
                    )
                for raw_img in (image_bytes_list or [])[:3]:
                    b64 = base64.b64encode(raw_img).decode("ascii")
                    content.append(
                        {"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"}
                    )
                input_items.append({"role": role, "content": content})
            else:
                input_items.append({"role": role, "content": txt})

        payload: dict[str, Any] = {
            "model": model,
            "max_output_tokens": self.config.max_output_tokens_text,
            "input": input_items,
        }
        if use_web_search:
            payload["tools"] = [{"type": "web_search_preview"}]

        data = await self._post_responses(payload)
        usage = data.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        text, sources = _extract_response_text_and_sources(data)
        text = strip_inline_citations(text)
        extra = 0.015 if use_web_search else 0.0
        return TextResult(
            text=text,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=_estimate_token_cost(model, in_tok, out_tok) + extra,
            is_estimated=True,
            sources=sources or None,
        )

    async def edit_image(
        self,
        image_bytes: bytes,
        prompt: str,
        *,
        high_quality: bool = True,
        size: str = "auto",
    ) -> ImageResult:
        """Edit or restyle a user-provided photo via OpenAI /images/edits (multipart)."""
        model = (
            self.config.openai_image_model_hq
            if high_quality
            else self.config.openai_image_model_default
        )
        url = f"{self.config.openai_base_url}/images/edits"
        form = aiohttp.FormData()
        form.add_field("model", model)
        form.add_field("prompt", prompt[:3500])
        form.add_field("size", size)
        form.add_field("output_format", "jpeg")
        form.add_field("image[]", image_bytes, filename="photo.jpg", content_type="image/jpeg")
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=self._headers(), data=form) as resp:
                data = await resp.json()
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    raise ConfirmedNoChargeError(
                        f"OpenAI /images/edits HTTP {resp.status}: {data}"
                    )
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI /images/edits HTTP {resp.status}: {data}")
        item = (data.get("data") or [{}])[0]
        b64 = item.get("b64_json")
        if not b64:
            raise RuntimeError("OpenAI image edit response did not contain b64_json")
        img_bytes = base64.b64decode(b64)
        usage = data.get("usage") or {}
        if usage:
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            cost = max(0.06, _estimate_token_cost(model, in_tok, out_tok))
        else:
            cost = 0.24 if high_quality else 0.10
        return ImageResult(
            image_bytes=img_bytes,
            model=model,
            revised_prompt=item.get("revised_prompt"),
            cost_usd=cost,
            is_estimated=True,
        )

    async def synthesize_speech(
        self,
        text: str,
        *,
        voice: str | None = None,
        instructions: str | None = None,
    ) -> AudioSpeechResult:
        """Convert Russian text into Telegram-ready OGG/Opus voice message via /audio/speech."""
        model = self.config.openai_tts_model
        chosen_voice = (voice or self.config.openai_tts_voice or "coral").strip()
        clean_text = (text or "").strip()[:3800]
        if not clean_text:
            raise ConfirmedNoChargeError("Пустой текст для озвучки.")
        url = f"{self.config.openai_base_url}/audio/speech"
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload: dict[str, Any] = {
            "model": model,
            "voice": chosen_voice,
            "input": clean_text,
            "response_format": "opus",
        }
        if "mini-tts" in model.lower():
            payload["instructions"] = (
                instructions
                or "Говори по-русски естественно, тепло, спокойно и выразительно, без роботизированных пауз."
            )
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    err_txt = await resp.text()
                    raise ConfirmedNoChargeError(f"OpenAI /audio/speech HTTP {resp.status}: {err_txt[:300]}")
                if resp.status >= 400:
                    err_txt = await resp.text()
                    raise RuntimeError(f"OpenAI /audio/speech HTTP {resp.status}: {err_txt[:300]}")
                audio_bytes = await resp.read()
        if not audio_bytes:
            raise RuntimeError("OpenAI /audio/speech returned empty audio")
        # ~$0.015 per 1K chars conservative estimate
        est_cost = round(max(0.005, (len(clean_text) / 1000.0) * 0.015), 4)
        return AudioSpeechResult(
            audio_bytes=audio_bytes,
            model=model,
            voice=chosen_voice,
            cost_usd=est_cost,
            is_estimated=True,
        )


def _extract_gemini_image_bytes(data: dict[str, Any]) -> bytes:
    """Extract base64 image bytes from Gemini Interactions API response."""
    out_img = data.get("output_image")
    if isinstance(out_img, dict) and isinstance(out_img.get("data"), str) and out_img["data"]:
        return base64.b64decode(out_img["data"])

    for item in data.get("outputs") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "image" and isinstance(item.get("data"), str) and item["data"]:
            return base64.b64decode(item["data"])
        inline = item.get("inline_data") or item.get("inlineData")
        if isinstance(inline, dict) and isinstance(inline.get("data"), str) and inline["data"]:
            return base64.b64decode(inline["data"])
        for part in item.get("content") or item.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image" and isinstance(part.get("data"), str) and part["data"]:
                return base64.b64decode(part["data"])
            p_inline = part.get("inline_data") or part.get("inlineData")
            if isinstance(p_inline, dict) and isinstance(p_inline.get("data"), str) and p_inline["data"]:
                return base64.b64decode(p_inline["data"])

    raise RuntimeError("Gemini Interactions response did not contain image data")


class GeminiImageProvider:
    """Nano Banana image generation provider backed by Google Gemini Interactions REST API."""

    def __init__(self, config: EditorialConfig, timeout_seconds: int = 120):
        self.config = config
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    async def generate_image(self, prompt: str, high_quality: bool = False) -> ImageResult:
        if not self.config.gemini_api_key:
            raise ConfirmedNoChargeError("GEMINI_API_KEY is not configured")
        model = self.config.gemini_image_model
        url = f"{self.config.gemini_base_url}/interactions"
        headers = {
            "x-goog-api-key": self.config.gemini_api_key,
            "Content-Type": "application/json",
            "Api-Revision": "2026-05-20",
        }
        payload = {
            "model": model,
            "input": prompt[:3500],
            "response_format": {
                "type": "image",
                "aspect_ratio": "3:2",
                "image_size": "2K",
            },
        }
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if resp.status in CONFIRMED_NO_CHARGE_HTTP:
                    raise ConfirmedNoChargeError(
                        f"Gemini /interactions HTTP {resp.status}: {data}"
                    )
                if resp.status >= 400:
                    raise RuntimeError(f"Gemini /interactions HTTP {resp.status}: {data}")
        img_bytes = _extract_gemini_image_bytes(data)
        # Nano Banana 2.1 / Pro 2K estimate (~$0.08–$0.14 per image)
        est_cost = 0.14 if ("pro" in model.lower() or "banana-3" in model.lower()) else 0.08
        return ImageResult(
            image_bytes=img_bytes,
            model=model,
            revised_prompt=None,
            cost_usd=est_cost,
            is_estimated=True,
        )
