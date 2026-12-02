"""Builtin multimodal image generation/edit backends and character consistency checker."""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import uuid
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import LLMGateway

from ..defaults import (
    CHARACTER_CHECK_SYSTEM_PROMPT,
    DEFAULT_JOB_TIMEOUT,
    GOOGLE_API_BASE,
    OPENAI_API_BASE,
    SUPPORTED_ASPECT_RATIOS,
    normalize_image_provider,
)
from ..models import CharacterProfile, ImageGenRequest, ImageGenResult
from .image_protocols_extra import DashScopeImageBackend, XAIImageBackend

# Minimal valid 1x1 PNG bytes for zero-dependency mock generation fallback
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)

_OPENAI_SIZE_MAP = {
    "1K": "1024x1024",
    "2K": "1536x1024",
    "4K": "1024x1536",
}


def _guess_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "image/png"


def _ext_from_mime(mime: str) -> str:
    low = (mime or "").lower()
    if "jpeg" in low or "jpg" in low:
        return "jpg"
    if "webp" in low:
        return "webp"
    if "gif" in low:
        return "gif"
    return "png"


def _read_existing_files(paths: list[str], limit: int) -> list[tuple[Path, bytes]]:
    items: list[tuple[Path, bytes]] = []
    for raw_path in paths[:limit]:
        p = Path(raw_path)
        if p.is_file():
            items.append((p, p.read_bytes()))
    return items


def _filter_existing_paths(paths: list[str], limit: int) -> list[str]:
    return [p for p in paths[:limit] if Path(p).is_file()]


def _save_image_bytes(data: bytes, output_dir: Path, *, ext: str = "png") -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"gen_{uuid.uuid4().hex[:12]}.{ext}"
    path.write_bytes(data)
    return str(path)


class BuiltinImageBackend:
    """Default ``visual.image_backend`` slot provider (Google, OpenAI, xAI, DashScope, or Mock)."""

    def __init__(
        self,
        *,
        provider: str = "google",
        api_base: str = "",
        api_key: str = "",
        model: str = "gemini-2.5-flash-image-preview",
        timeout: float = DEFAULT_JOB_TIMEOUT,
        output_dir: str | Path = ".",
        proxy: str = "",
    ) -> None:
        self.provider = normalize_image_provider(provider, default="google")
        self.api_base = (api_base or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or "gemini-2.5-flash-image-preview").strip()
        self.timeout = max(5.0, float(timeout))
        self.output_dir = Path(output_dir)
        self.proxy = (proxy or "").strip()

    async def __call__(self, req: ImageGenRequest) -> ImageGenResult:
        provider = normalize_image_provider(req.provider or self.provider, default="google")
        model = (req.model or self.model).strip()
        out_dir = Path(req.output_dir) if req.output_dir else self.output_dir

        if provider == "mock":
            return await self._generate_mock(req, model=model, output_dir=out_dir)
        if provider == "openai":
            return await self._generate_openai(req, model=model, output_dir=out_dir)
        if provider == "google":
            return await self._generate_google(req, model=model, output_dir=out_dir)
        if provider == "xai":
            backend = XAIImageBackend(
                api_base=self.api_base,
                api_key=self.api_key,
                model=model or "grok-imagine-image",
                timeout=self.timeout,
                output_dir=out_dir,
                proxy=self.proxy,
            )
            return await backend.generate(req)
        if provider == "dashscope":
            backend = DashScopeImageBackend(
                api_base=self.api_base,
                api_key=self.api_key,
                model=model or "wan2.7-image-pro",
                timeout=self.timeout,
                output_dir=out_dir,
                proxy=self.proxy,
            )
            return await backend.generate(req)
        raise ValueError(f"Unsupported builtin image provider: {provider}")

    async def _generate_mock(
        self, req: ImageGenRequest, *, model: str, output_dir: Path
    ) -> ImageGenResult:
        def _write() -> str:
            return _save_image_bytes(_TINY_PNG, output_dir, ext="png")

        path = await asyncio.to_thread(_write)
        return ImageGenResult(
            output_paths=[path],
            text_response=f"[mock:{req.mode}] {req.prompt[:120]}",
            provider_id="builtin",
            model=model or "mock-image",
            metadata={"mode": req.mode, "references": len(req.reference_paths)},
        )

    async def _generate_google(
        self, req: ImageGenRequest, *, model: str, output_dir: Path
    ) -> ImageGenResult:
        if not self.api_key:
            raise RuntimeError("Google image backend requires image_api_key.")
        import aiohttp

        base = self.api_base or GOOGLE_API_BASE
        if not base.endswith(("/v1beta", "/v1")):
            base = f"{base}/v1beta"
        url = f"{base}/models/{model}:generateContent"

        parts: list[dict[str, Any]] = [{"text": req.prompt}]
        ref_files = await asyncio.to_thread(_read_existing_files, req.reference_paths, 8)
        for path, raw in ref_files:
            parts.append(
                {
                    "inlineData": {
                        "mimeType": _guess_mime(path),
                        "data": base64.b64encode(raw).decode("ascii"),
                    }
                }
            )

        gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        image_cfg: dict[str, Any] = {}
        if req.aspect_ratio in SUPPORTED_ASPECT_RATIOS:
            image_cfg["aspectRatio"] = req.aspect_ratio
        if req.resolution in {"1K", "2K", "4K"}:
            image_cfg["imageSize"] = req.resolution
        if image_cfg:
            gen_cfg["imageConfig"] = image_cfg

        payload = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

        timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else str(data)
                    raise RuntimeError(f"Google image API error ({resp.status}): {msg}")

        return await self._parse_google_response(data, model=model, output_dir=output_dir)

    async def _parse_google_response(
        self, data: dict[str, Any], *, model: str, output_dir: Path
    ) -> ImageGenResult:
        output_paths: list[str] = []
        texts: list[str] = []
        for cand in data.get("candidates") or []:
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                if isinstance(part.get("text"), str) and part["text"].strip():
                    texts.append(part["text"].strip())
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    raw = base64.b64decode(inline["data"])
                    ext = _ext_from_mime(str(inline.get("mimeType") or inline.get("mime_type") or "image/png"))
                    saved = await asyncio.to_thread(_save_image_bytes, raw, output_dir, ext=ext)
                    output_paths.append(saved)
        if not output_paths:
            raise RuntimeError(texts[0] if texts else "Google image API returned no images.")
        return ImageGenResult(
            output_paths=output_paths,
            text_response="\n".join(texts),
            provider_id="builtin",
            model=model,
        )

    async def _generate_openai(
        self, req: ImageGenRequest, *, model: str, output_dir: Path
    ) -> ImageGenResult:
        if not self.api_key:
            raise RuntimeError("OpenAI image backend requires image_api_key.")
        import aiohttp

        base = self.api_base or OPENAI_API_BASE
        headers = {"Authorization": f"Bearer {self.api_key}"}
        size = _OPENAI_SIZE_MAP.get(req.resolution, "1024x1024")
        ref_files = await asyncio.to_thread(_read_existing_files, req.reference_paths, 4)
        is_edit = req.mode == "edit" or bool(ref_files)

        timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            if is_edit and ref_files:
                url = f"{base}/images/edits"
                form = aiohttp.FormData()
                form.add_field("model", model or "gpt-image-1")
                form.add_field("prompt", req.prompt)
                form.add_field("size", size)
                for idx, (ref, raw) in enumerate(ref_files):
                    form.add_field(
                        "image[]" if len(ref_files) > 1 else "image",
                        raw,
                        filename=f"ref_{idx}{ref.suffix or '.png'}",
                        content_type=_guess_mime(ref),
                    )
                async with session.post(url, headers=headers, data=form) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status >= 400:
                        msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else str(data)
                        raise RuntimeError(f"OpenAI edit API error ({resp.status}): {msg}")
            else:
                url = f"{base}/images/generations"
                body = {
                    "model": model or "gpt-image-1",
                    "prompt": req.prompt,
                    "size": size,
                    "response_format": "b64_json",
                }
                async with session.post(
                    url, headers={**headers, "Content-Type": "application/json"}, json=body
                ) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status >= 400:
                        msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else str(data)
                        raise RuntimeError(f"OpenAI image API error ({resp.status}): {msg}")

        output_paths: list[str] = []
        for item in data.get("data") or []:
            if isinstance(item, dict) and item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"])
                saved = await asyncio.to_thread(_save_image_bytes, raw, output_dir, ext="png")
                output_paths.append(saved)
        if not output_paths:
            raise RuntimeError("OpenAI image API returned no image data.")
        return ImageGenResult(
            output_paths=output_paths,
            text_response="",
            provider_id="builtin",
            model=model or "gpt-image-1",
        )


def parse_character_check_response(
    raw: str, checked: int, total: int, ref_count: int
) -> dict[str, Any]:
    """Strictly validate VLM JSON response for character reference consistency."""
    if not isinstance(raw, str) or len(raw) > 32768:
        raise ValueError("invalid_vision_response")
    cleaned = raw.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict) or parsed.get("status") not in {"pass", "mismatch", "unknown"}:
        raise ValueError("invalid_vision_response")
    issues = parsed.get("issues")
    reason = parsed.get("reason")
    if (
        not isinstance(issues, list)
        or len(issues) > 12
        or any(not isinstance(i, str) or not i.strip() for i in issues)
    ):
        raise ValueError("invalid_vision_issues")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("missing_vision_reason")

    status = str(parsed["status"])
    if status == "pass" and issues:
        status, reason = "unknown", "contradictory_vision_response"
    elif status == "mismatch" and not issues:
        status, reason = "unknown", "mismatch_without_evidence"
    elif status == "pass" and checked != total:
        status, reason = "unknown", "partial_image_check"

    return {
        "status": status,
        "issues": [i.strip()[:300] for i in issues[:6]],
        "reason": reason.strip()[:400],
        "checked_images": checked,
        "total_images": total,
        "reference_count": ref_count,
    }


class CharacterChecker:
    """Conservative, bounded consistency check comparing outputs against character references."""

    def __init__(
        self,
        llm: LLMGateway | None = None,
        *,
        enabled: bool = False,
        provider_id: str = "",
        max_images: int = 2,
        timeout: float = 60.0,
    ) -> None:
        self.llm = llm
        self.enabled = enabled
        self.provider_id = str(provider_id or "").strip()
        self.max_images = max(1, min(6, int(max_images)))
        self.timeout = max(5.0, float(timeout))

    async def check(
        self,
        profile: CharacterProfile,
        output_paths: list[str],
        reference_paths: list[str],
        prompt: str,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "skipped", "issues": [], "reason": "check_disabled"}
        if self.llm is None:
            return {"status": "unknown", "issues": [], "reason": "llm_unavailable"}

        valid_outs = await asyncio.to_thread(_filter_existing_paths, output_paths, self.max_images)
        valid_refs = await asyncio.to_thread(_filter_existing_paths, reference_paths, 2)
        if not valid_outs or not valid_refs:
            return {"status": "unknown", "issues": [], "reason": "missing_output_or_reference"}

        user_prompt = (
            f"First {len(valid_refs)} image(s) are character references; "
            f"remaining {len(valid_outs)} image(s) are generated outputs.\n"
            + json.dumps(
                {
                    "character": profile.name,
                    "appearance": profile.appearance,
                    "request": prompt[:2000],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        try:
            raw = await self.llm.chat(
                user_prompt,
                system=CHARACTER_CHECK_SYSTEM_PROMPT,
                provider_id=self.provider_id,
                timeout=self.timeout,
                image_urls=valid_refs + valid_outs,
            )
            return parse_character_check_response(
                raw, len(valid_outs), len(output_paths), len(valid_refs)
            )
        except Exception as exc:
            return {"status": "unknown", "issues": [], "reason": f"check_failed:{type(exc).__name__}"}
