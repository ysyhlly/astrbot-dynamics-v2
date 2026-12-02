"""Image generation/editing orchestration, character references, and slim SQLite job tracking."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from pathlib import Path
from typing import Any

from chat_dynamics.sdk import BUILTIN_PROVIDER_ID, ExtensionHandle

from ..defaults import DEFAULT_JOB_TIMEOUT, MAX_CHARACTER_REFS, SUPPORTED_ASPECT_RATIOS, normalize_image_provider
from ..models import CharacterProfile, ImageGenRequest, ImageGenResult, ImageJob
from ..store import VisualStore
from .image_backends import BuiltinImageBackend, CharacterChecker
from .sticker_library import StickerLibraryService

_KEY_RE = re.compile(r"^[\w-]{1,64}$")
_ALLOWED_REF_SCOPES = frozenset({"public", "reference"})


class GenerationService:
    """Coordinates multimodal image generation via SDK ``visual.image_backend`` slot."""

    def __init__(
        self,
        handle: ExtensionHandle,
        store: VisualStore,
        library: StickerLibraryService,
        data_dir: str | Path,
        *,
        backend: BuiltinImageBackend | None = None,
        checker: CharacterChecker | None = None,
        templates: Any = None,
        limits: Any = None,
        config_getter: Any = None,
        allowed_dirs: list[str | Path] | None = None,
    ) -> None:
        self.handle = handle
        self.store = store
        self.library = library
        self.data_dir = Path(data_dir).resolve()
        self.output_dir = self.data_dir / "generated"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.allowed_dirs: list[Path] = [self.data_dir]
        for d in allowed_dirs or []:
            self.allowed_dirs.append(Path(d).resolve())
        self.backend = backend or BuiltinImageBackend(output_dir=self.output_dir)
        self.checker = checker or CharacterChecker(llm=handle.llm, enabled=False)
        self.templates = templates
        self.limits = limits
        self._config_getter = config_getter

        self.handle.register_slot(
            "visual.image_backend",
            BUILTIN_PROVIDER_ID,
            self.backend,
            label="内置多模态生图后端（Google / OpenAI / xAI / 阿里云 DashScope）",
            description="默认多模态图像生成与编辑后端，支持 Google/OpenAI/xAI/DashScope 协议、参考图与角色形象核对。",
            is_builtin=True,
        )

    def _cfg(self) -> dict[str, Any]:
        val = self._config_getter() if callable(self._config_getter) else None
        return val if isinstance(val, dict) else {}

    def _validate_allowed_path(self, raw_path: str | Path) -> Path:
        resolved = Path(raw_path).resolve()
        if not any(resolved.is_relative_to(root) for root in self.allowed_dirs):
            raise PermissionError(f"Reference path outside allowed directories: {raw_path}")
        if not resolved.is_file():
            raise ValueError(f"Reference file missing on disk: {raw_path}")
        return resolved

    # ── Character Reference Profiles ──────────────────────────────────────

    def resolve_reference_path(self, ref_id: str) -> Path:
        """Resolve a sticker ID or SHA-256 hash to a safe local reference image path."""
        entry = self.store.get_sticker(ref_id) or self.store.get_sticker_by_sha256(ref_id)
        if entry is None:
            raise ValueError(f"Character reference sticker not found: {ref_id}")
        if entry.scope_mode not in _ALLOWED_REF_SCOPES:
            raise ValueError("Character reference must have scope_mode 'public' or 'reference'.")
        return self._validate_allowed_path(entry.file_path)

    async def save_character(self, data: dict[str, Any]) -> CharacterProfile:
        key = str(data.get("key") or "").strip()
        if not _KEY_RE.fullmatch(key):
            raise ValueError("Character key must be 1-64 alphanumeric/underscore/hyphen characters.")
        raw_refs = data.get("references") or []
        if not isinstance(raw_refs, list) or len(raw_refs) > MAX_CHARACTER_REFS:
            raise ValueError(f"At most {MAX_CHARACTER_REFS} reference images allowed.")
        refs = list(dict.fromkeys(str(r).strip() for r in raw_refs if str(r or "").strip()))
        for ref_id in refs:
            self.resolve_reference_path(ref_id)

        isolate = bool(data.get("isolate_references", False))
        profile = CharacterProfile(
            key=key,
            name=str(data.get("name") or key).strip()[:80],
            appearance=str(data.get("appearance") or "").strip()[:4000],
            style=str(data.get("style") or "").strip()[:2000],
            references=refs,
            isolate_references=isolate,
            updated_at=time.time(),
        )
        self.store.upsert_character(profile)

        if isolate and refs:
            for ref_id in refs:
                entry = self.store.get_sticker(ref_id) or self.store.get_sticker_by_sha256(ref_id)
                if entry is not None:
                    changes: dict[str, Any] = {}
                    if entry.scope_mode != "reference":
                        changes["scope_mode"] = "reference"
                    if not entry.character:
                        changes["character"] = key
                    if changes:
                        await self.library.update_sticker(entry.sticker_id, changes)
        return profile

    def list_characters(self) -> list[CharacterProfile]:
        return self.store.list_characters()

    def get_character(self, key: str) -> CharacterProfile | None:
        return self.store.get_character(key)

    def delete_character(self, key: str, *, restore_references: bool = True) -> bool:
        profile = self.store.get_character(key)
        deleted = self.store.delete_character(key)
        if deleted and restore_references and profile is not None and profile.references:
            still_referenced: set[str] = set()
            for other in self.store.list_characters():
                still_referenced.update(other.references)
            for ref_id in profile.references:
                if ref_id in still_referenced:
                    continue
                entry = self.store.get_sticker(ref_id) or self.store.get_sticker_by_sha256(ref_id)
                if entry is not None and entry.scope_mode == "reference":
                    entry.scope_mode = "public"
                    entry.updated_at = time.time()
                    self.store.upsert_sticker(entry)
        return deleted

    async def update_character_references(
        self,
        key: str,
        *,
        action: str,
        sticker_ids: list[str],
        isolate_references: bool | None = None,
    ) -> CharacterProfile:
        profile = self.store.get_character(key)
        if profile is None:
            raise KeyError(f"Character profile not found: {key}")
        clean_ids = list(dict.fromkeys(str(s).strip() for s in sticker_ids if str(s or "").strip()))
        if action == "attach":
            refs = list(dict.fromkeys([*profile.references, *clean_ids]))
        elif action == "detach":
            drop = set(clean_ids)
            refs = [r for r in profile.references if r not in drop]
        else:
            raise ValueError(f"Unsupported reference action: {action}")
        isolate = profile.isolate_references if isolate_references is None else bool(isolate_references)
        return await self.save_character(
            {
                "key": profile.key,
                "name": profile.name,
                "appearance": profile.appearance,
                "style": profile.style,
                "references": refs,
                "isolate_references": isolate,
            }
        )

    async def test_character_check(
        self,
        key: str,
        *,
        job_id: str = "",
        sticker_id: str = "",
        image_base64: str = "",
        prompt: str = "",
    ) -> dict[str, Any]:
        """Run an on-demand VLM character consistency check against a job output, sticker, or base64 image."""
        import base64

        profile = self.store.get_character(key)
        if profile is None:
            raise KeyError(f"Character profile not found: {key}")
        ref_paths = await asyncio.to_thread(
            self._collect_reference_paths, profile=profile, reference_ids=None, reference_paths=None
        )
        target_paths: list[str] = []
        temp_file: Path | None = None
        used_prompt = prompt
        if job_id:
            job = self.store.get_job(job_id)
            if job is None:
                raise KeyError(f"Generation job not found: {job_id}")
            target_paths = list(job.output_paths)
            used_prompt = used_prompt or job.prompt
        elif sticker_id:
            entry = self.store.get_sticker(sticker_id)
            if entry is None:
                raise KeyError(f"Sticker not found: {sticker_id}")
            target_paths = [str(await asyncio.to_thread(self._validate_allowed_path, entry.file_path))]
        elif image_base64:
            raw_b64 = image_base64.strip()
            if "," in raw_b64 and raw_b64.lower().startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            raw = base64.b64decode(raw_b64, validate=False)
            if not raw:
                raise ValueError("Empty image_base64 for character check.")
            temp_file = self.output_dir / f".check_{uuid.uuid4().hex[:10]}.png"
            await asyncio.to_thread(temp_file.write_bytes, raw)
            target_paths = [str(temp_file)]
        else:
            raise ValueError("Provide job_id, sticker_id, or image_base64 to test character consistency.")

        prev_enabled = self.checker.enabled
        self.checker.enabled = True
        try:
            return await self.checker.check(profile, target_paths, ref_paths, used_prompt)
        finally:
            self.checker.enabled = prev_enabled
            if temp_file is not None:
                await asyncio.to_thread(temp_file.unlink, True)

    async def retry_job(self, job_id: str, *, background: bool = False) -> ImageJob:
        old = self.store.get_job(job_id)
        if old is None:
            raise KeyError(f"Generation job not found: {job_id}")
        return await self.submit_job(
            prompt=old.prompt,
            mode=old.mode,
            character_key=old.character_key,
            reference_paths=old.reference_paths,
            aspect_ratio=old.aspect_ratio,
            resolution=old.resolution,
            model=old.model,
            requester_scope=old.requester_scope,
            background=background,
        )

    def delete_job(self, job_id: str, *, remove_files: bool = False) -> bool:
        job = self.store.get_job(job_id)
        if job is None:
            return False
        deleted = self.store.delete_job(job_id)
        if deleted and remove_files:
            for raw in job.output_paths:
                try:
                    p = self._validate_allowed_path(raw)
                    p.unlink(missing_ok=True)
                except (PermissionError, ValueError, OSError):
                    continue
        return deleted

    # ── Generation & Editing Jobs ─────────────────────────────────────────

    def _compose_prompt(self, prompt: str, profile: CharacterProfile | None) -> str:
        clean = str(prompt or "").strip()
        if not clean:
            raise ValueError("prompt is required.")
        if profile is None:
            return clean
        hints = [f"Character: {profile.name}"]
        if profile.appearance:
            hints.append(f"Appearance: {profile.appearance}")
        if profile.style:
            hints.append(f"Style: {profile.style}")
        return f"{clean}\n\n" + "\n".join(hints)

    def _collect_reference_paths(
        self,
        *,
        profile: CharacterProfile | None,
        reference_ids: list[str] | None,
        reference_paths: list[str] | None,
    ) -> list[str]:
        collected: list[str] = []
        seen: set[str] = set()

        def _add(p: Path) -> None:
            resolved = str(p.resolve())
            if resolved not in seen and p.is_file():
                seen.add(resolved)
                collected.append(resolved)

        if profile is not None:
            for ref_id in profile.references:
                try:
                    _add(self.resolve_reference_path(ref_id))
                except (ValueError, PermissionError):
                    continue
        for ref_id in reference_ids or []:
            _add(self.resolve_reference_path(ref_id))
        for raw_path in reference_paths or []:
            _add(self._validate_allowed_path(raw_path))
        return collected[:MAX_CHARACTER_REFS]

    async def submit_job(
        self,
        *,
        prompt: str,
        mode: str = "generate",
        character_key: str = "",
        template_id: str = "",
        reference_ids: list[str] | None = None,
        reference_paths: list[str] | None = None,
        aspect_ratio: str = "",
        resolution: str = "",
        provider: str = "",
        model: str = "",
        requester_scope: str = "",
        requester_user: str = "",
        background: bool = False,
        run_character_check: bool | None = None,
        options: dict[str, Any] | None = None,
    ) -> ImageJob:
        """Create and execute (inline or via LLMGateway bounded queue) an image job."""
        cfg = self._cfg()
        merged_options = dict(options or {})
        effective_prompt = str(prompt or "").strip()

        # Render prompt template if specified
        tpl_ar = ""
        tpl_res = ""
        if template_id and self.templates is not None:
            rendered = self.templates.render(template_id, effective_prompt, record_use=True)
            effective_prompt = rendered["prompt"]
            tpl_ar = rendered.get("aspect_ratio") or ""
            tpl_res = rendered.get("resolution") or ""
            if rendered.get("negative_prompt") and "negative_prompt" not in merged_options:
                merged_options["negative_prompt"] = rendered["negative_prompt"]

        # Enforce quota & rate limits before executing generation
        if self.limits is not None:
            allowed, deny_reason = self.limits.check_allowed(
                group_id=requester_scope, user_id=requester_user
            )
            if not allowed:
                raise PermissionError(deny_reason)

        job_mode = "edit" if mode == "edit" else "generate"
        raw_ar = aspect_ratio or tpl_ar or str(cfg.get("default_aspect_ratio") or "1:1")
        raw_res = resolution or tpl_res or str(cfg.get("default_resolution") or "1K")
        ar = raw_ar if raw_ar in SUPPORTED_ASPECT_RATIOS else "1:1"
        res = raw_res if raw_res in {"1K", "2K", "4K"} else "1K"

        profile = self.store.get_character(character_key) if character_key else None
        if character_key and profile is None:
            raise KeyError(f"Character profile not found: {character_key}")

        refs = self._collect_reference_paths(
            profile=profile, reference_ids=reference_ids, reference_paths=reference_paths
        )
        composed_prompt = self._compose_prompt(effective_prompt, profile)
        now = time.time()
        job = ImageJob(
            job_id=f"job_{uuid.uuid4().hex[:12]}",
            mode=job_mode,
            status="queued",
            prompt=effective_prompt,
            character_key=character_key,
            provider_id=self.handle.slots.get_active("visual.image_backend"),
            model=model or self.backend.model,
            aspect_ratio=ar,
            resolution=res,
            reference_paths=refs,
            requester_scope=requester_scope,
            created_at=now,
            updated_at=now,
        )
        self.store.upsert_job(job)
        if self.limits is not None:
            self.limits.record_job(group_id=requester_scope, user_id=requester_user, job_id=job.job_id)

        req = ImageGenRequest(
            prompt=composed_prompt,
            mode=job_mode,
            reference_paths=refs,
            character_key=character_key,
            aspect_ratio=ar,
            resolution=res,
            provider=normalize_image_provider(provider, default="") if provider else "",
            model=model,
            output_dir=str(self.output_dir),
            options=merged_options,
        )

        if background:
            bg_timeout = max(float(getattr(self.backend, "timeout", DEFAULT_JOB_TIMEOUT)), 0.05)
            accepted = self.handle.llm.submit_background(
                lambda: self._execute_job(job, req, profile, run_character_check),
                name=f"visual:{job.job_id}",
                timeout=bg_timeout,
            )
            if not accepted:
                job.status = "failed"
                job.error = "background_queue_full"
                job.updated_at = time.time()
                self.store.upsert_job(job)
            return job

        return await self._execute_job(job, req, profile, run_character_check)

    async def _execute_job(
        self,
        job: ImageJob,
        req: ImageGenRequest,
        profile: CharacterProfile | None,
        run_character_check: bool | None,
        *,
        timeout_override: float | None = None,
    ) -> ImageJob:
        job.status = "running"
        job.updated_at = time.time()
        self.store.upsert_job(job)

        invoke_timeout = (
            float(timeout_override)
            if timeout_override is not None
            else max(float(getattr(self.backend, "timeout", DEFAULT_JOB_TIMEOUT)), 0.05)
        )
        try:
            raw_result = await self.handle.slots.invoke(
                "visual.image_backend", req, timeout=invoke_timeout
            )
            result = self._normalize_result(raw_result)
            job.status = "completed"
            job.output_paths = list(result.output_paths)
            job.text_response = result.text_response
            job.provider_id = result.provider_id or job.provider_id
            job.model = result.model or job.model

            should_check = self.checker.enabled if run_character_check is None else bool(run_character_check)
            if should_check and profile is not None and job.output_paths and job.reference_paths:
                prev_enabled = self.checker.enabled
                self.checker.enabled = True
                try:
                    job.check_result = await self.checker.check(
                        profile, job.output_paths, job.reference_paths, job.prompt
                    )
                finally:
                    self.checker.enabled = prev_enabled
        except asyncio.CancelledError:
            job.status = "failed"
            job.error = "timeout"
            job.updated_at = time.time()
            self.store.upsert_job(job)
            raise
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)[:500]
        finally:
            job.updated_at = time.time()
            self.store.upsert_job(job)
        return job

    @staticmethod
    def _normalize_result(raw: Any) -> ImageGenResult:
        if isinstance(raw, ImageGenResult):
            return raw
        if isinstance(raw, dict):
            return ImageGenResult(
                output_paths=list(raw.get("output_paths") or []),
                text_response=str(raw.get("text_response") or ""),
                provider_id=str(raw.get("provider_id") or "custom"),
                model=str(raw.get("model") or ""),
                metadata=dict(raw.get("metadata") or {}),
            )
        raise TypeError("visual.image_backend handler must return ImageGenResult or dict.")
