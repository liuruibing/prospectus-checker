from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI


_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_TRANSIENT_ERROR_NAMES = frozenset({
    "RateLimitError", "APIConnectionError", "APITimeoutError", "InternalServerError",
})


def _is_transient_llm_error(exc: BaseException) -> tuple[bool, float | None]:
    """Identify retryable 429/5xx/network LLM errors and extract optional Retry-After delay."""
    if isinstance(exc, asyncio.TimeoutError):
        return True, None
    status_code = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status_code is None and response is not None:
        status_code = getattr(response, "status_code", None)
    try:
        status_int = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        status_int = None
    if status_int is not None and status_int not in _TRANSIENT_STATUS_CODES:
        return False, None
    is_transient = (status_int in _TRANSIENT_STATUS_CODES) or (type(exc).__name__ in _TRANSIENT_ERROR_NAMES)
    if not is_transient:
        return False, None
    retry_after: float | None = None
    headers = getattr(response, "headers", None)
    if headers and hasattr(headers, "get"):
        raw_retry = headers.get("retry-after") or headers.get("Retry-After")
        if raw_retry is not None:
            try:
                retry_after = max(0.5, min(30.0, float(raw_retry)))
            except (TypeError, ValueError):
                retry_after = None
    return True, retry_after


def _looks_like_json_payload(text: str) -> bool:
    stripped = str(text or "").strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1].rsplit("```", 1)[0].strip() if "\n" in stripped else ""
    if not stripped.startswith(("{", "[")):
        return False
    try:
        json.loads(stripped)
        return True
    except json.JSONDecodeError:
        return False


class ModelText(str):
    metrics: dict[str, Any]

    def __new__(cls, text: str, metrics: dict[str, Any]):
        value = super().__new__(cls, text)
        value.metrics = metrics
        return value


class LangChainProvider:
    """OpenAI-compatible model adapter using the AI-base LangChain client."""

    def __init__(self) -> None:
        self.base_url = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
        self.api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY", "")
        self.model_name = os.getenv("LLM_MODEL", "").strip()
        self.reasoning_effort = os.getenv("LLM_REASONING_EFFORT", "").strip() or None
        self.timeout = float(os.getenv("PROSPECTUS_LLM_TIMEOUT_SECONDS", "360"))
        self._model = None
        self._slots = asyncio.Semaphore(max(1, int(os.getenv("PROSPECTUS_MODEL_CONCURRENCY", "3"))))
        self._start_lock = asyncio.Lock()
        self._last_start = 0.0
        self.request_interval = max(0.0, float(os.getenv("LLM_REQUEST_INTERVAL_SECONDS", "0")))

    @property
    def cache_namespace(self) -> dict[str, Any]:
        return {"provider": type(self).__name__, "url": self.base_url, "model": self.model_name,
                "temperature": 0, "reasoning_effort": self.reasoning_effort}

    def require_configured(self) -> None:
        missing = [
            name for name, value in
            (("LLM_BASE_URL", self.base_url), ("LLM_MODEL", self.model_name))
            if not value
        ]
        if missing:
            raise RuntimeError("AI_NOT_CONFIGURED: set " + ", ".join(missing) + " in .env")

    def build_model(self) -> ChatOpenAI:
        self.require_configured()
        if self._model is not None:
            return self._model
        self._model = ChatOpenAI(
            model=self.model_name,
            base_url=self.base_url,
            api_key=self.api_key or "not-required",
            temperature=0,
            timeout=self.timeout,
            max_retries=int(os.getenv("LLM_NETWORK_RETRIES", "1")),
            **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
        )
        return self._model

    async def _invoke_messages(self, messages: list[Any], *, expect_json: bool = False) -> ModelText:
        max_corrupted_retries = max(0, int(os.getenv("LLM_CORRUPTED_RETRIES", "1")))
        max_rate_retries = max(0, int(os.getenv("LLM_RATE_LIMIT_RETRIES", "3")))
        base_delay = max(0.05, float(os.getenv("LLM_RETRY_BASE_SECONDS", "2.0")))
        last_metrics: dict[str, Any] = {}
        text = ""
        for attempt in range(max_corrupted_retries + 1):
            transient_attempt = 0
            while True:
                queued = time.monotonic()
                try:
                    async with self._slots:
                        async with self._start_lock:
                            delay = self.request_interval - (time.monotonic() - self._last_start)
                            if delay > 0:
                                await asyncio.sleep(delay)
                            self._last_start = time.monotonic()
                        started = time.monotonic()
                        response = await asyncio.wait_for(self.build_model().ainvoke(messages), timeout=self.timeout)
                    break
                except Exception as exc:
                    transient, retry_after = _is_transient_llm_error(exc)
                    if not transient or transient_attempt >= max_rate_retries:
                        raise
                    sleep_seconds = (
                        retry_after
                        if retry_after is not None
                        else min(30.0, base_delay * (2 ** transient_attempt)) * random.uniform(0.75, 1.25)
                    )
                    transient_attempt += 1
                    await asyncio.sleep(sleep_seconds)
            content: Any = getattr(response, "content", "")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            if not text.strip():
                raise RuntimeError("AI_INVALID_RESPONSE: empty message content")
            metadata = getattr(response, "response_metadata", {}) or {}
            usage = getattr(response, "usage_metadata", None)
            last_metrics = {
                "queue_ms": round((started - queued) * 1000),
                "request_ms": round((time.monotonic() - started) * 1000),
                "usage": usage,
                "finish_reason": metadata.get("finish_reason"),
            }
            is_zero_input_corruption = (
                expect_json
                and isinstance(usage, dict)
                and usage.get("input_tokens") == 0
                and not _looks_like_json_payload(text)
            )
            if not is_zero_input_corruption:
                return ModelText(text, last_metrics)
            if attempt < max_corrupted_retries:
                await asyncio.sleep(0.5 * (attempt + 1))
        return ModelText(text, last_metrics)

    async def generate_text(self, system_prompt: str, user_prompt: str) -> str:
        return await self._invoke_messages(
            [
                ("system", system_prompt),
                ("user", user_prompt),
            ],
            expect_json="json" in str(system_prompt or "").casefold(),
        )

    async def generate_multimodal_text(
        self,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        *,
        mime_type: str = "image/png",
    ) -> str:
        """Invoke the configured vision-capable model with text and inline images."""
        parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for raw in images:
            encoded = base64.b64encode(raw).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{encoded}"}})
        return await self._invoke_messages([
            SystemMessage(content=system_prompt),
            HumanMessage(content=parts),
        ])


class OMPProvider:
    """Run a one-shot OMP request without tools, extensions, or saved sessions."""

    def __init__(self) -> None:
        self.command = os.getenv("PROSPECTUS_OMP_COMMAND", "omp").strip() or "omp"
        self.model_name = os.getenv("PROSPECTUS_OMP_MODEL", "openai-codex/gpt-6-luna").strip()
        self.timeout = float(os.getenv("PROSPECTUS_LLM_TIMEOUT_SECONDS", "360"))

    def require_configured(self) -> None:
        if not shutil.which(self.command):
            raise RuntimeError(f"AI_NOT_CONFIGURED: OMP command not found: {self.command}")
        if not self.model_name:
            raise RuntimeError("AI_NOT_CONFIGURED: set PROSPECTUS_OMP_MODEL")

    async def generate_multimodal_text(
        self,
        system_prompt: str,
        user_prompt: str,
        images: list[bytes],
        *,
        mime_type: str = "image/png",
    ) -> str:
        raise RuntimeError("AI_UNSUPPORTED_MULTIMODAL: OMPProvider does not support inline image recognition")

    async def generate_text(self, system_prompt: str, user_prompt: str) -> str:
        self.require_configured()
        prompt_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="prospectus-omp-", suffix=".txt", delete=False,
            ) as prompt_file:
                prompt_file.write(user_prompt)
                prompt_path = Path(prompt_file.name)

            command = [
                self.command,
                "--print",
                "--no-session",
                "--no-tools",
                "--no-extensions",
                "--no-context-files",
                "--mode", "json",
                "--model", self.model_name,
                "--system-prompt", system_prompt,
                f"@{prompt_path}",
            ]
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=self.timeout)
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.communicate()
                raise RuntimeError(f"AI_TIMEOUT: OMP exceeded {self.timeout:g} seconds") from exc
            if process.returncode:
                detail = stderr.decode("utf-8", errors="replace").strip()[-1000:]
                raise RuntimeError(f"OMP_REQUEST_FAILED: {detail or process.returncode}")
            return _omp_response_text(stdout.decode("utf-8", errors="replace"))
        finally:
            if prompt_path is not None:
                prompt_path.unlink(missing_ok=True)


def _omp_response_text(output: str) -> str:
    assistant_text: list[str] = []
    final_text = ""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message", {})
        if event.get("type") != "message_end" or message.get("role") != "assistant":
            continue
        texts = [
            part["text"] for part in message.get("content", [])
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        if not texts:
            continue
        text = "".join(texts).strip()
        assistant_text.append(text)
        signature = message.get("textSignature")
        try:
            is_final = json.loads(signature).get("phase") == "final_answer"
        except (TypeError, json.JSONDecodeError):
            is_final = False
        if is_final:
            final_text = text
    result = final_text or (assistant_text[-1] if assistant_text else "")
    if not result:
        raise RuntimeError("AI_INVALID_RESPONSE: OMP returned no assistant text")
    return result


def make_provider() -> LangChainProvider | OMPProvider:
    provider_name = os.getenv("PROSPECTUS_LLM_PROVIDER", "langchain").strip().casefold()
    if provider_name == "omp":
        return OMPProvider()
    if provider_name in {"langchain", "openai-compatible"}:
        return LangChainProvider()
    raise ValueError(f"AI_PROVIDER_INVALID: unsupported provider {provider_name!r}")
