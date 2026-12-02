from __future__ import annotations

import json
import re
from typing import Any, Callable, Literal

import litellm
import openai
from litellm.exceptions import APIError as LiteLLMAPIError
from litellm.exceptions import APIConnectionError, Timeout, UnsupportedParamsError
from pydantic import ValidationError

from app.infrastructure.vlm._models import _ChatCompletionResponse
from app.infrastructure.vlm._photonmark import recover_responses_payload

FAILURE_CODE_TIMEOUT = "vlm-timeout"
FAILURE_CODE_NETWORK = "vlm-network-error"
FAILURE_CODE_PROVIDER = "vlm-provider-error"
FAILURE_CODE_PROVIDER_REJECTED = "vlm-provider-rejected"
FAILURE_CODE_INVALID_CONFIG = "vlm-invalid-config"
FAILURE_CODE_INVALID_RESPONSE = "vlm-invalid-response"


class BaseVLMError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        retryable: bool,
        status_code: int | None = None,
        raw_provider_response: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status_code = status_code
        self.raw_provider_response = raw_provider_response


class BaseVLMClient:
    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str,
        timeout_seconds: float,
        provider: str = "openai",
        api_mode: Literal["chat", "responses"] = "chat",
        reasoning_effort: Literal[
            "none", "minimal", "low", "medium", "high", "xhigh", "max"
        ] = "none",
        completion_fn: Callable[..., Any] | None = None,
        responses_fn: Callable[..., Any] | None = None,
        error_factory: Callable[..., BaseException] | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._model = model
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._provider = provider
        self._api_mode = api_mode
        self._reasoning_effort = reasoning_effort
        # Configured provider stays the identity (settings output, provenance);
        # only the SDK routing prefix is derived (#704). LiteLLM has no
        # `photonmark` route, so the explicit Photonmark adapter rides the
        # OpenAI route with the configured wire model alias.
        sdk_provider = "openai" if provider == "photonmark" else provider
        self._effective_model = f"{sdk_provider}/{model}"
        self._completion_fn = completion_fn or litellm.acompletion
        self._responses_fn = responses_fn or litellm.aresponses
        self._error_factory = error_factory or BaseVLMError

    async def aclose(self) -> None:
        pass

    async def _send_chat_completion(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            kwargs: dict[str, Any] = dict(
                model=self._effective_model,
                messages=payload["messages"],
                api_base=self._endpoint,
                api_key=self._api_key,
                timeout=self._timeout_seconds,
                num_retries=0,
            )
            # "none" means "no reasoning parameter at all" (#677): requests
            # must stay byte-identical to the pre-reasoning-effort behavior.
            if self._reasoning_effort != "none":
                kwargs["reasoning_effort"] = self._reasoning_effort
            response = await self._completion_fn(**kwargs)
        except Timeout as exc:
            raise self._make_error(
                "VLM request timed out",
                code=FAILURE_CODE_TIMEOUT,
                retryable=True,
            ) from exc
        except APIConnectionError as exc:
            raise self._make_error(
                "VLM network request failed",
                code=FAILURE_CODE_NETWORK,
                retryable=True,
            ) from exc
        except UnsupportedParamsError as exc:
            raise self._translate_local_validation_error(exc) from exc
        except (LiteLLMAPIError, openai.APIError) as exc:
            raise self._translate_provider_error(exc) from exc

        return self._completion_to_dict(response)

    async def _send_responses_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._ensure_responses_input_mentions_json(payload)
        try:
            kwargs: dict[str, Any] = dict(
                model=self._effective_model,
                instructions=payload.get("instructions"),
                input=payload.get("input"),
                text=payload.get("text"),
                api_base=self._endpoint,
                api_key=self._api_key,
                timeout=self._timeout_seconds,
                num_retries=0,
            )
            if self._reasoning_effort != "none":
                kwargs["reasoning"] = {"effort": self._reasoning_effort}
            response = await self._responses_fn(**kwargs)
        except Timeout as exc:
            raise self._make_error(
                "VLM request timed out",
                code=FAILURE_CODE_TIMEOUT,
                retryable=True,
            ) from exc
        except APIConnectionError as exc:
            raise self._make_error(
                "VLM network request failed",
                code=FAILURE_CODE_NETWORK,
                retryable=True,
            ) from exc
        except UnsupportedParamsError as exc:
            raise self._translate_local_validation_error(exc) from exc
        except (LiteLLMAPIError, openai.APIError) as exc:
            # Explicit Photonmark opt-in only (#704), Responses-only: recover
            # the observed keepalive-plus-final-JSON envelope from the already
            # received HTTP-200 body. Any other provider, mode, or shape keeps
            # the existing translation below.
            if self._provider == "photonmark":
                recovered = recover_responses_payload(exc)
                if recovered is not None:
                    return recovered
            raise self._translate_provider_error(exc) from exc

        return self._responses_to_dict(response)

    def _translate_local_validation_error(self, exc: Exception) -> BaseException:
        """Translate an SDK-local parameter-validation failure (#689).

        litellm raises these before any HTTP call (e.g. ``UnsupportedParamsError``
        when a provider does not accept ``reasoning_effort``) and stamps a
        synthetic ``status_code`` on them, so reporting them as a remote
        rejection would misattribute a local config error to the gateway.
        """
        detail = getattr(exc, "message", None) or str(exc)
        return self._make_error(
            f"VLM local parameter validation failed before the request was sent: {detail}",
            code=FAILURE_CODE_INVALID_CONFIG,
            retryable=False,
        )

    def _translate_provider_error(self, exc: Exception) -> BaseException:
        """Translate a provider API error into a BaseVLMError.

        # ponytail: detail comes from the exception's own message (litellm and
        the openai SDK both carry one) so provider-specific types never leak in.
        """
        status_code = getattr(exc, "status_code", None)
        detail = getattr(exc, "message", None) or str(exc)
        if status_code is not None and 500 <= status_code:
            return self._make_error(
                f"VLM provider returned server error {status_code}: {detail}",
                code=FAILURE_CODE_PROVIDER,
                retryable=True,
                status_code=status_code,
            )
        if status_code is not None and 400 <= status_code:
            return self._make_error(
                f"VLM provider rejected request with status {status_code}: {detail}",
                code=FAILURE_CODE_PROVIDER_REJECTED,
                retryable=False,
                status_code=status_code,
            )
        return self._make_error(
            "VLM provider error",
            code=FAILURE_CODE_PROVIDER,
            retryable=True,
        )

    @staticmethod
    def _ensure_responses_input_mentions_json(payload: dict[str, Any]) -> None:
        """Responses API json_object requires 'json' in the input messages.

        # ponytail: only guards the input shapes this codebase builds (a plain
        # string, or [{role, content: [input_text, ...]}] messages); unfamiliar
        # shapes pass through and the provider's 400 remains the loud fallback.
        """
        input_value = payload.get("input")
        if isinstance(input_value, str):
            if "json" not in input_value.lower():
                payload["input"] = f"{input_value}\nReturn your answer as JSON."
            return
        if not isinstance(input_value, list):
            return
        text_parts = [
            part
            for message in input_value
            if isinstance(message, dict) and isinstance(message.get("content"), list)
            for part in message["content"]
            if isinstance(part, dict)
            and part.get("type") == "input_text"
            and isinstance(part.get("text"), str)
        ]
        if text_parts and not any("json" in part["text"].lower() for part in text_parts):
            text_parts[-1]["text"] += "\nReturn your answer as JSON."

    @staticmethod
    def _responses_to_dict(response: Any) -> dict[str, Any]:
        # Use the SDK's canonical output_text accessor
        output_text = getattr(response, "output_text", None)
        if output_text is None:
            # Fallback for non-standard implementations
            output_text = str(response)
        return {"output_text": output_text}

    @staticmethod
    def _completion_to_dict(response: Any) -> dict[str, Any]:
        choices = []
        for choice in response.choices:
            message = choice.message
            msg: dict[str, Any] = {
                "role": message.role,
                "content": message.content,
            }
            reasoning = getattr(message, "reasoning_content", None)
            if reasoning is None:
                psf = getattr(message, "provider_specific_fields", None)
                if isinstance(psf, dict):
                    reasoning = psf.get("reasoning_content")
            if reasoning is not None:
                msg["reasoning_content"] = reasoning
            choices.append({"index": choice.index, "message": msg})
        return {"choices": choices}

    def _make_error(
        self,
        message: str,
        *,
        code: str,
        retryable: bool,
        status_code: int | None = None,
        raw_provider_response: Any | None = None,
    ) -> BaseException:
        return self._error_factory(
            message,
            code=code,
            retryable=retryable,
            status_code=status_code,
            raw_provider_response=raw_provider_response,
        )

    @staticmethod
    def _strip_json_code_fences(content: str) -> str:
        stripped = content.strip()
        if not stripped.startswith("```"):
            return stripped

        lines = stripped.splitlines()
        if len(lines) < 2:
            return stripped

        if not lines[0].strip().startswith("```") or lines[-1].strip() != "```":
            return stripped

        return "\n".join(lines[1:-1]).strip()

    @staticmethod
    def _strip_thinking_content(content: str) -> tuple[str, str | None]:
        """Strip a single leading <think>...</think> block and return the rest plus reasoning.

        Only a complete leading block (allowing leading whitespace) is removed.
        Returns (content_with_block_removed, extracted_reasoning_or_none).
        """
        match = re.match(r"^\s*<think>(.*?)</think>", content, re.DOTALL)
        if not match:
            return content, None
        reasoning = match.group(1).strip()
        remaining = content[match.end() :].strip()
        return remaining, reasoning or None

    def _load_json_content(self, content: str) -> dict[str, Any]:
        candidates = [self._strip_json_code_fences(content), content.strip()]
        raw = content.strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            candidates.append(raw[start : end + 1])

        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed

        raise self._make_error(
            "VLM provider response content was not valid JSON",
            code=FAILURE_CODE_INVALID_RESPONSE,
            retryable=False,
            raw_provider_response=content,
        )

    def _parse_chat_completion_response(self, raw_body: dict[str, Any]) -> dict[str, Any]:
        try:
            completion = _ChatCompletionResponse.model_validate(raw_body)
        except ValidationError as exc:
            raise self._make_error(
                f"VLM provider response failed chat completion validation: {exc}",
                code=FAILURE_CODE_INVALID_RESPONSE,
                retryable=False,
                raw_provider_response=raw_body,
            ) from exc

        if not completion.choices:
            raise self._make_error(
                "VLM provider returned no choices",
                code=FAILURE_CODE_INVALID_RESPONSE,
                retryable=False,
                raw_provider_response=raw_body,
            )

        message = completion.choices[0].message
        content = message.content
        if not content:
            raise self._make_error(
                "VLM provider response content was empty",
                code=FAILURE_CODE_INVALID_RESPONSE,
                retryable=False,
                raw_provider_response=raw_body,
            )

        stripped_content, extracted_reasoning = self._strip_thinking_content(content)
        parsed = self._load_json_content(stripped_content)
        reasoning_content = message.reasoning_content
        if reasoning_content is None:
            reasoning_content = extracted_reasoning
        if reasoning_content is not None:
            parsed["reasoning_content"] = reasoning_content
        return parsed
