from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from litellm.exceptions import (
    APIConnectionError,
    InternalServerError,
)

from app.infrastructure.config.settings import Settings
from app.infrastructure.vlm.solution_coaching_client import (
    DEFAULT_IMAGE_MEDIA_TYPE,
    FAILURE_CODE_INVALID_RESPONSE,
    FAILURE_CODE_NETWORK,
    FAILURE_CODE_PROVIDER,
    SUPPORTED_IMAGE_MEDIA_TYPES,
    CoachingVLMClient,
    CoachingVLMRequest,
    CoachingMessage,
    SolutionCoachingVLMError,
    SolutionVLMClient,
    SolutionVLMRequest,
    build_image_data_url,
)
from app.infrastructure.vlm.solution_coaching_prompts import (
    ENGLISH_COACHING_SYSTEM_PROMPT,
    MATH_COACHING_SYSTEM_PROMPT,
)


def _mock_response(content: str, reasoning_content: str | None = None) -> Any:
    message = SimpleNamespace(
        role="assistant",
        content=content,
        reasoning_content=reasoning_content,
        provider_specific_fields=None,
    )
    choice = SimpleNamespace(index=0, message=message)
    return SimpleNamespace(choices=[choice])


def _build_solution_client(completion_fn: Callable[..., Any]) -> SolutionVLMClient:
    settings = Settings(
        math_solution_vlm_endpoint="https://solution.example/api",
        math_solution_vlm_model="solution-model",
        math_solution_vlm_api_key="solution-key",
        math_solution_vlm_timeout_seconds=7,
    )
    return SolutionVLMClient(settings=settings, completion_fn=completion_fn)


def _build_coaching_client(completion_fn: Callable[..., Any]) -> CoachingVLMClient:
    settings = Settings(
        math_coaching_vlm_endpoint="https://coaching.example/api",
        math_coaching_vlm_model="coaching-model",
        math_coaching_vlm_api_key="coaching-key",
        math_coaching_vlm_timeout_seconds=9,
    )
    return CoachingVLMClient(settings=settings, completion_fn=completion_fn)


def test_solution_coaching_vlm_clients_use_capability_specific_timeouts() -> None:
    solution_client = SolutionVLMClient(
        settings=Settings(math_solution_vlm_timeout_seconds=123),
    )
    coaching_client = CoachingVLMClient(
        settings=Settings(math_coaching_vlm_timeout_seconds=45),
    )

    assert solution_client._timeout_seconds == 123
    assert coaching_client._timeout_seconds == 45


def test_solution_vlm_client_selects_english_settings_and_prompt() -> None:
    settings = Settings(
        english_solution_vlm_endpoint="https://english-solution.example/api",
        english_solution_vlm_model="english-model",
        english_solution_vlm_api_key="english-key",
        english_solution_vlm_timeout_seconds=99,
    )
    client = SolutionVLMClient(settings=settings, subject="english")

    assert client._endpoint == "https://english-solution.example/api"
    assert client._model == "english-model"
    assert client._api_key == "english-key"
    assert client._timeout_seconds == 99
    assert client._subject == "english"

    payload = client._build_payload(
        user_prompt="test",
        image_url=None,
        image_base64=None,
    )
    messages = payload["messages"]
    assert messages[0]["role"] == "system"
    assert "English" in messages[0]["content"]


@pytest.mark.asyncio
async def test_coaching_vlm_client_selects_english_settings_and_prompt() -> None:
    async def responses_fn(**kwargs):
        assert kwargs["model"] == "openai/english-model"
        assert "instructions" in kwargs
        assert kwargs["input"][0]["role"] == "user"
        assert kwargs["input"][0]["content"][0]["type"] == "input_text"
        assert "English" in kwargs["instructions"]
        assert kwargs["text"] == {"format": {"type": "json_object"}}
        return _mock_responses_response(json.dumps({"text": "hi"}))

    settings = Settings(
        english_coaching_vlm_endpoint="https://english-coaching.example/api",
        english_coaching_vlm_model="english-model",
        english_coaching_vlm_api_key="english-key",
        english_coaching_vlm_timeout_seconds=88,
        english_coaching_vlm_api_mode="responses",
    )
    client = CoachingVLMClient(
        settings=settings, subject="english", responses_fn=responses_fn
    )

    assert client._endpoint == "https://english-coaching.example/api"
    assert client._model == "english-model"
    assert client._api_key == "english-key"
    assert client._timeout_seconds == 88
    assert client._subject == "english"
    assert client._api_mode == "responses"

    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="text",
            correct_answer="ans",
            canonical_steps_markdown="steps",
            canonical_final_answer="ans",
            level_classification="basic",
            new_message="hello",
        )
    )
    assert result.text == "hi"


@pytest.mark.asyncio
async def test_solution_vlm_client_builds_policy_prompt_and_uses_solution_config(monkeypatch) -> None:
    monkeypatch.setenv("MATH_SOLUTION_VLM_REASONING_EFFORT", "max")

    async def completion_fn(**kwargs):
        assert kwargs["model"] == "openai/solution-model"
        assert kwargs["api_key"] == "solution-key"
        assert kwargs["reasoning_effort"] == "max"
        messages = kwargs["messages"]
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        system_prompt = messages[0]["content"]
        user_content = messages[1]["content"]
        user_prompt = user_content[0]["text"]
        assert "written in Simplified Chinese" in system_prompt
        assert "Do not use advanced or out-of-scope methods" in system_prompt
        assert "the answer key may be only one valid wording or format" in system_prompt
        assert "Return valid JSON only" in system_prompt
        assert "wrapped in dollar-sign delimiters" in system_prompt
        assert "`$...$` for inline math" in system_prompt
        assert "`$$...$$` for standalone display math" in system_prompt
        assert "Never output bare LaTeX outside delimiters" in system_prompt
        assert "Do not use a lone `$` for money amounts" in system_prompt
        assert "`steps_markdown` and `final_answer`" in system_prompt
        assert "已知 x + 3 = 5" in user_prompt
        assert '"answerKey": "2"' in user_prompt
        assert messages[1]["content"][1]["image_url"]["url"] == "https://example.com/problem.png"
        return _mock_response(
            json.dumps(
                {
                    "steps_markdown": "1. 两边同时减 3。\n2. 得到 x = 2。",
                    "final_answer": "x = 2",
                    "level_classification": "middle-school",
                }
            )
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(
            problem_text="已知 x + 3 = 5，求 x。",
            correct_answer="2",
            image_url="https://example.com/problem.png",
        )
    )

    assert result.model == "solution-model"
    assert result.final_answer == "x = 2"
    assert result.level_classification == "middle-school"


@pytest.mark.asyncio
async def test_solution_vlm_client_accepts_fenced_json_response() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "```json\n{\"steps_markdown\":\"步骤\",\"final_answer\":\"42\",\"level_classification\":\"primary\"}\n```"
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
    )

    assert result.steps_markdown == "步骤"
    assert result.final_answer == "42"


@pytest.mark.asyncio
async def test_solution_vlm_client_rejects_malformed_response() -> None:
    async def completion_fn(**kwargs):
        return _mock_response("not-json")

    client = _build_solution_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.generate_solution(
            SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
        )

    assert exc_info.value.code == FAILURE_CODE_INVALID_RESPONSE
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_solution_vlm_client_numeric_final_answer_is_coerced_to_string() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            json.dumps(
                {
                    "steps_markdown": "步骤",
                    "final_answer": 0.5,
                    "level_classification": "primary",
                }
            )
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
    )

    assert result.final_answer == "0.5"


@pytest.mark.asyncio
async def test_solution_vlm_schema_validation_error_names_offending_field() -> None:
    # A list stays invalid after coercion, so the detail is testable (issue #642).
    async def completion_fn(**kwargs):
        return _mock_response(
            json.dumps(
                {
                    "steps_markdown": "步骤",
                    "final_answer": ["0.5"],
                    "level_classification": "primary",
                }
            )
        )

    client = _build_solution_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.generate_solution(
            SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
        )

    assert exc_info.value.code == FAILURE_CODE_INVALID_RESPONSE
    assert exc_info.value.retryable is False
    message = str(exc_info.value)
    assert "Solution VLM response failed schema validation" in message
    assert "final_answer" in message


@pytest.mark.asyncio
async def test_coaching_vlm_schema_validation_error_names_offending_field() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            json.dumps(
                {
                    "text": ["hi"],
                    "whiteboard_dsl": None,
                }
            )
        )

    client = _build_coaching_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.send_message(
            CoachingVLMRequest(
                problem_text="text",
                correct_answer="ans",
                canonical_steps_markdown="steps",
                canonical_final_answer="ans",
                level_classification="basic",
                new_message="hello",
            )
        )

    assert exc_info.value.code == FAILURE_CODE_INVALID_RESPONSE
    assert exc_info.value.retryable is False
    message = str(exc_info.value)
    assert "Coaching VLM response failed schema validation" in message
    assert "text" in message


@pytest.mark.asyncio
async def test_solution_vlm_parser_rejects_empty_choices() -> None:
    async def completion_fn(**kwargs):
        return SimpleNamespace(choices=[])

    client = _build_solution_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.generate_solution(
            SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
        )

    assert exc_info.value.code == FAILURE_CODE_INVALID_RESPONSE
    assert exc_info.value.retryable is False
    assert str(exc_info.value) == "VLM provider returned no choices"


@pytest.mark.asyncio
async def test_solution_vlm_parser_rejects_empty_content() -> None:
    async def completion_fn(**kwargs):
        return _mock_response("")

    client = _build_solution_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.generate_solution(
            SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
        )

    assert exc_info.value.code == FAILURE_CODE_INVALID_RESPONSE
    assert exc_info.value.retryable is False
    assert str(exc_info.value) == "VLM provider response content was empty"


@pytest.mark.asyncio
async def test_solution_vlm_client_classifies_provider_failure_as_retryable() -> None:
    async def completion_fn(**kwargs):
        raise InternalServerError(
            message="overloaded", model="solution-model", llm_provider="openai"
        )

    client = _build_solution_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.generate_solution(
            SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
        )

    assert exc_info.value.code == FAILURE_CODE_PROVIDER
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_coaching_vlm_client_builds_context_prompt_and_uses_coaching_config() -> None:
    async def completion_fn(**kwargs):
        assert kwargs["model"] == "openai/coaching-model"
        assert kwargs["api_key"] == "coaching-key"
        messages = kwargs["messages"]
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        system_prompt = messages[0]["content"]
        user_prompt = messages[1]["content"][0]["text"]
        assert "Write this student-facing tutoring reply in Simplified Chinese" in system_prompt
        assert "Be warm, encouraging, and patient" in system_prompt
        assert "wrapped in dollar-sign delimiters" in system_prompt
        assert "`$...$` for inline math" in system_prompt
        assert "`$$...$$` for standalone display math" in system_prompt
        assert "Never output bare LaTeX outside delimiters" in system_prompt
        assert "Do not use a lone `$` for money amounts" in system_prompt
        assert "canonicalSolutionSteps" in user_prompt
        assert "board.create('text', [x, y, 'label'], {anchorX:'middle', fontSize:12})" in system_prompt
        assert "Never write `board.create('text', [x, y, 'label', {options}])`" in system_prompt
        assert "student: 我想先看第一步" in user_prompt
        assert "coach: 先看已知条件" in user_prompt
        assert "可以给我一个提示吗？" in user_prompt
        assert "可以给我一个提示吗？" not in system_prompt
        assert "tracking" not in user_prompt
        assert "exposureCount" not in user_prompt
        return _mock_response(json.dumps({"text": "先看等式两边同时减 3。"}))

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="已知 x + 3 = 5，求 x。",
            correct_answer="2",
            canonical_steps_markdown="1. 两边同时减 3。\n2. 得到 x = 2。",
            canonical_final_answer="x = 2",
            level_classification="middle-school",
            conversation_history=[
                CoachingMessage(role="student", text="我想先看第一步"),
                CoachingMessage(role="coach", text="先看已知条件"),
            ],
            new_message="可以给我一个提示吗？",
        )
    )

    assert result.model == "coaching-model"
    assert result.text == "先看等式两边同时减 3。"


@pytest.mark.asyncio
async def test_coaching_vlm_client_parses_optional_whiteboard_dsl() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            json.dumps({"text": "看图示。", "whiteboard_dsl": "board.create('point', [0, 0]);"})
        )

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="答案",
            canonical_steps_markdown="步骤",
            canonical_final_answer="答案",
            level_classification="primary",
            new_message="请画图",
        )
    )

    assert result.whiteboard_dsl == "board.create('point', [0, 0]);"


@pytest.mark.asyncio
async def test_coaching_vlm_client_preserves_allowed_whiteboard_dsl() -> None:
    allowed_dsl = (
        "board.setBoundingBox([-1, 2, 6, -2]);"
        "var A = board.create('point', [0, 0], {name:'A'});"
        "var B = board.create('point', [5, 0], {name:'B'});"
        "board.create('segment', [A, B], {strokeWidth:2});"
        "board.create('text', [2.5, 0.3, '490米'], {anchorX:'middle', fontSize:12});"
    )

    async def completion_fn(**kwargs):
        return _mock_response(json.dumps({"text": "看图示。", "whiteboard_dsl": allowed_dsl}))

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="答案",
            canonical_steps_markdown="步骤",
            canonical_final_answer="答案",
            level_classification="primary",
            new_message="请画图",
        )
    )

    assert result.whiteboard_dsl == allowed_dsl


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_dsl",
    [
        "fetch('/api/private'); board.create('point', [0, 0]);",
        "while (true) { board.create('point', [0, 0]); }",
        "window.location = 'https://example.com';",
        "new Function('return document.cookie')();",
        "board.constructor.constructor('return window')();",
        "board.create('functiongraph', [function(x) { return x; }, -1, 1]);",
        "board.create('point', [1 + 2, 0]);",
    ],
)
async def test_coaching_vlm_client_drops_unsafe_whiteboard_dsl(unsafe_dsl: str) -> None:
    async def completion_fn(**kwargs):
        return _mock_response(json.dumps({"text": "看图示。", "whiteboard_dsl": unsafe_dsl}))

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="答案",
            canonical_steps_markdown="步骤",
            canonical_final_answer="答案",
            level_classification="primary",
            new_message="请画图",
        )
    )

    assert result.whiteboard_dsl is None


def test_coaching_prompts_exclude_functiongraph_and_disallow_dynamic_javascript() -> None:
    for prompt in [MATH_COACHING_SYSTEM_PROMPT, ENGLISH_COACHING_SYSTEM_PROMPT]:
        assert "functiongraph" not in prompt
        assert "Do not use loops, functions, conditionals, arithmetic expressions" in prompt


@pytest.mark.asyncio
async def test_coaching_vlm_client_extracts_json_from_wrapped_markdown() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "下面是回复：\n```json\n{\"text\":\"先想想已知条件。\",\"whiteboard_dsl\":null}\n```"
        )

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="答案",
            canonical_steps_markdown="步骤",
            canonical_final_answer="答案",
            level_classification="primary",
            new_message="请提示一下",
        )
    )

    assert result.text == "先想想已知条件。"
    assert result.whiteboard_dsl is None


@pytest.mark.asyncio
async def test_coaching_vlm_client_network_failure_is_catchable() -> None:
    async def completion_fn(**kwargs):
        raise APIConnectionError(message="boom", model="coaching-model", llm_provider="openai")

    client = _build_coaching_client(completion_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.send_message(
            CoachingVLMRequest(
                problem_text="题目",
                correct_answer="答案",
                canonical_steps_markdown="步骤",
                canonical_final_answer="答案",
                level_classification="primary",
                new_message="你好",
            )
        )

    assert exc_info.value.code == FAILURE_CODE_NETWORK
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_coaching_vlm_client_parses_reasoning_content() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            json.dumps({"text": "答案是 x=2。"}),
            reasoning_content="先分析等式，两边减3得到x=2。",
        )

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="x + 3 = 5",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            new_message="怎么做？",
        )
    )

    assert result.text == "答案是 x=2。"
    assert result.reasoning_content == "先分析等式，两边减3得到x=2。"


@pytest.mark.asyncio
async def test_coaching_vlm_client_reasoning_content_none_when_absent() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(json.dumps({"text": "简单回答。"}))

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="答案",
            canonical_steps_markdown="步骤",
            canonical_final_answer="答案",
            level_classification="primary",
            new_message="你好",
        )
    )

    assert result.text == "简单回答。"
    assert result.reasoning_content is None


@pytest.mark.asyncio
async def test_solution_vlm_client_extracts_embedded_json_without_fences() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "Here is the solution:\n{\"steps_markdown\":\"Step 1\\nStep 2\",\"final_answer\":\"42\",\"level_classification\":\"primary\"}\nHope this helps!"
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
    )

    assert result.steps_markdown == "Step 1\nStep 2"
    assert result.final_answer == "42"
    assert result.level_classification == "primary"


@pytest.mark.asyncio
async def test_coaching_vlm_client_extracts_embedded_json_without_fences() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "Here is the reply:\n{\"text\":\"先想想已知条件。\"}\nDone"
        )

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="答案",
            canonical_steps_markdown="步骤",
            canonical_final_answer="答案",
            level_classification="primary",
            new_message="请提示一下",
        )
    )

    assert result.text == "先想想已知条件。"


@pytest.mark.asyncio
async def test_solution_vlm_client_preserves_reasoning_content_in_raw_response() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            json.dumps({"steps_markdown":"步骤","final_answer":"42","level_classification":"primary"}),
            reasoning_content="推理过程",
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
    )

    assert result.raw_provider_response["reasoning_content"] == "推理过程"


@pytest.mark.asyncio
async def test_solution_vlm_client_normalizes_leading_think_block() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "<think>internal reasoning</think>\n"
            + json.dumps(
                {"steps_markdown": "步骤", "final_answer": "42", "level_classification": "primary"}
            )
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
    )

    assert result.steps_markdown == "步骤"
    assert result.raw_provider_response["reasoning_content"] == "internal reasoning"


@pytest.mark.asyncio
async def test_coaching_vlm_client_normalizes_leading_think_block() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "<think>internal reasoning</think>"
            + json.dumps({"text": "先看等式两边同时减 3。"})
        )

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="x + 3 = 5",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            new_message="怎么做？",
        )
    )

    assert result.text == "先看等式两边同时减 3。"
    assert result.reasoning_content == "internal reasoning"


@pytest.mark.asyncio
async def test_solution_vlm_client_explicit_reasoning_wins_over_think_block() -> None:
    async def completion_fn(**kwargs):
        return _mock_response(
            "<think>think reasoning</think>"
            + json.dumps(
                {"steps_markdown": "步骤", "final_answer": "42", "level_classification": "primary"}
            ),
            reasoning_content="explicit reasoning",
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42", image_url="https://example.com/problem.png")
    )

    assert result.raw_provider_response["reasoning_content"] == "explicit reasoning"


# Tests for Responses API mode

def _mock_responses_response(content: str) -> Any:
    """Mock a Responses API response using the SDK's output_text accessor."""
    return SimpleNamespace(output_text=content)


def _build_solution_client_responses(
    responses_fn: Callable[..., Any],
    api_mode: str = "responses",
) -> SolutionVLMClient:
    settings = Settings(
        math_solution_vlm_endpoint="https://solution.example/api",
        math_solution_vlm_model="solution-model",
        math_solution_vlm_api_key="solution-key",
        math_solution_vlm_timeout_seconds=7,
        math_solution_vlm_api_mode=api_mode,
    )
    return SolutionVLMClient(settings=settings, responses_fn=responses_fn)


def _build_coaching_client_responses(
    responses_fn: Callable[..., Any],
    api_mode: str = "responses",
) -> CoachingVLMClient:
    settings = Settings(
        math_coaching_vlm_endpoint="https://coaching.example/api",
        math_coaching_vlm_model="coaching-model",
        math_coaching_vlm_api_key="coaching-key",
        math_coaching_vlm_timeout_seconds=9,
        math_coaching_vlm_api_mode=api_mode,
    )
    return CoachingVLMClient(settings=settings, responses_fn=responses_fn)


@pytest.mark.asyncio
async def test_solution_vlm_client_responses_mode_happy_path(monkeypatch) -> None:
    """Responses mode should parse output_text and validate solution schema."""
    monkeypatch.setenv("MATH_SOLUTION_VLM_REASONING_EFFORT", "max")

    async def responses_fn(**kwargs):
        # Verify Responses API structure
        assert kwargs["reasoning"] == {"effort": "max"}
        assert "instructions" in kwargs
        assert "input" in kwargs
        assert kwargs["input"][0]["role"] == "user"
        assert kwargs["input"][0]["content"][0]["type"] == "input_text"
        assert kwargs["text"] == {"format": {"type": "json_object"}}
        input_text = kwargs["input"][0]["content"][0]["text"]
        assert "json" in input_text.lower()
        
        return _mock_responses_response(
            json.dumps({
                "steps_markdown": "步骤 1: x + 3 = 5\\n步骤 2: x = 2",
                "final_answer": "2",
                "level_classification": "primary",
            })
        )

    client = _build_solution_client_responses(responses_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="x + 3 = 5", correct_answer="2")
    )

    assert result.steps_markdown == "步骤 1: x + 3 = 5\\n步骤 2: x = 2"
    assert result.final_answer == "2"
    assert result.level_classification == "primary"


@pytest.mark.asyncio
async def test_solution_vlm_client_responses_mode_invalid_json() -> None:
    """Responses mode should handle invalid JSON in output_text."""
    async def responses_fn(**kwargs):
        return _mock_responses_response("not valid json")

    client = _build_solution_client_responses(responses_fn)

    with pytest.raises(SolutionCoachingVLMError) as exc_info:
        await client.generate_solution(
            SolutionVLMRequest(problem_text="x + 3 = 5", correct_answer="2")
        )

    assert exc_info.value.code == FAILURE_CODE_INVALID_RESPONSE


@pytest.mark.asyncio
async def test_coaching_vlm_client_responses_mode_happy_path() -> None:
    """Responses mode should parse output_text and validate coaching schema."""
    async def responses_fn(**kwargs):
        # Verify Responses API structure
        assert "instructions" in kwargs
        assert "input" in kwargs
        assert kwargs["input"][0]["role"] == "user"
        assert kwargs["input"][0]["content"][0]["type"] == "input_text"
        assert kwargs["text"] == {"format": {"type": "json_object"}}
        
        return _mock_responses_response(
            json.dumps({
                "text": "先看等式两边同时减 3。",
                "whiteboard_dsl": None,
            })
        )

    client = _build_coaching_client_responses(responses_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="x + 3 = 5",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            new_message="怎么做？",
        )
    )

    assert result.text == "先看等式两边同时减 3。"

@pytest.mark.asyncio
async def test_solution_vlm_client_responses_mode_with_thinking() -> None:
    """Responses mode should strip leading think blocks from output_text."""
    async def responses_fn(**kwargs):
        # Use proper think block syntax
        think_block = "<think>internal reasoning</think>"
        return _mock_responses_response(
            think_block + json.dumps({
                "steps_markdown": "步骤",
                "final_answer": "42",
                "level_classification": "primary",
            })
        )

    client = _build_solution_client_responses(responses_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(problem_text="题目", correct_answer="42")
    )

    assert result.steps_markdown == "步骤"
    assert result.raw_provider_response["reasoning_content"] == "internal reasoning"


# Image MIME handling and GraphDSL request context


def test_build_image_data_url_whitelists_media_type_and_falls_back() -> None:
    assert build_image_data_url("QUJD", "image/jpeg") == "data:image/jpeg;base64,QUJD"
    for supported in SUPPORTED_IMAGE_MEDIA_TYPES:
        assert build_image_data_url("QUJD", supported) == f"data:{supported};base64,QUJD"
    # Unknown or missing values must not become arbitrary data-URL media types.
    assert (
        build_image_data_url("QUJD", "text/html")
        == f"data:{DEFAULT_IMAGE_MEDIA_TYPE};base64,QUJD"
    )
    assert (
        build_image_data_url("QUJD", None)
        == f"data:{DEFAULT_IMAGE_MEDIA_TYPE};base64,QUJD"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["image/png", "image/jpeg"])
async def test_coaching_vlm_client_chat_includes_image_with_whitelisted_media_type(media_type: str) -> None:
    async def completion_fn(**kwargs):
        content = kwargs["messages"][1]["content"]
        assert content[0]["type"] == "text"
        assert content[1]["type"] == "image_url"
        assert content[1]["image_url"]["url"] == f"data:{media_type};base64,QUJD"
        return _mock_response(json.dumps({"text": "看图片。"}))

    client = _build_coaching_client(completion_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            image_base64="QUJD",
            image_media_type=media_type,
            new_message="看看图",
        )
    )

    assert result.text == "看图片。"


@pytest.mark.asyncio
async def test_coaching_vlm_client_chat_without_image_sends_text_only() -> None:
    async def completion_fn(**kwargs):
        content = kwargs["messages"][1]["content"]
        assert len(content) == 1
        assert content[0]["type"] == "text"
        return _mock_response(json.dumps({"text": "ok"}))

    client = _build_coaching_client(completion_fn)
    await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            new_message="你好",
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["image/png", "image/jpeg"])
async def test_coaching_vlm_client_responses_mode_includes_image_with_whitelisted_media_type(media_type: str) -> None:
    async def responses_fn(**kwargs):
        items = kwargs["input"][0]["content"]
        assert items[0]["type"] == "input_text"
        assert items[1]["type"] == "input_image"
        assert items[1]["image_url"] == f"data:{media_type};base64,QUJD"
        return _mock_responses_response(json.dumps({"text": "看图片。"}))

    client = _build_coaching_client_responses(responses_fn)
    result = await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            image_base64="QUJD",
            image_media_type=media_type,
            new_message="看看图",
        )
    )

    assert result.text == "看图片。"


@pytest.mark.asyncio
async def test_coaching_vlm_client_responses_mode_without_image_sends_text_only() -> None:
    async def responses_fn(**kwargs):
        items = kwargs["input"][0]["content"]
        assert len(items) == 1
        assert items[0]["type"] == "input_text"
        return _mock_responses_response(json.dumps({"text": "ok"}))

    client = _build_coaching_client_responses(responses_fn)
    await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            new_message="你好",
        )
    )


@pytest.mark.asyncio
async def test_coaching_vlm_client_includes_graph_dsl_in_prompt() -> None:
    async def completion_fn(**kwargs):
        user_prompt = kwargs["messages"][1]["content"][0]["text"]
        assert '"graphDsl": "board.create(\'point\', [0, 0]);"' in user_prompt
        return _mock_response(json.dumps({"text": "ok"}))

    client = _build_coaching_client(completion_fn)
    await client.send_message(
        CoachingVLMRequest(
            problem_text="题目",
            correct_answer="2",
            canonical_steps_markdown="步骤",
            canonical_final_answer="2",
            level_classification="primary",
            graph_dsl="board.create('point', [0, 0]);",
            new_message="你好",
        )
    )


def test_coaching_prompts_distinguish_graph_dsl_from_whiteboard_dsl() -> None:
    for prompt in [MATH_COACHING_SYSTEM_PROMPT, ENGLISH_COACHING_SYSTEM_PROMPT]:
        assert "`graphDsl`" in prompt
        assert "not the `whiteboard_dsl`" in prompt


@pytest.mark.asyncio
async def test_solution_vlm_client_uses_whitelisted_image_media_type() -> None:
    async def completion_fn(**kwargs):
        image_part = kwargs["messages"][1]["content"][1]
        assert image_part["image_url"]["url"] == "data:image/jpeg;base64,QUJD"
        return _mock_response(
            json.dumps(
                {"steps_markdown": "s", "final_answer": "2", "level_classification": "primary"}
            )
        )

    client = _build_solution_client(completion_fn)
    result = await client.generate_solution(
        SolutionVLMRequest(
            problem_text="题目",
            correct_answer="2",
            image_base64="QUJD",
            image_media_type="image/jpeg",
        )
    )

    assert result.final_answer == "2"


def test_solution_client_honors_per_subject_reasoning_effort() -> None:
    """Solution construction sites honor their profile's value (#677)."""
    math_settings = Settings(
        math_solution_vlm_endpoint="https://solution.example/api",
        math_solution_vlm_model="solution-model",
        math_solution_vlm_api_key="solution-key",
        math_solution_vlm_reasoning_effort="minimal",
    )
    english_settings = Settings(
        english_solution_vlm_endpoint="https://solution.example/api",
        english_solution_vlm_model="solution-model",
        english_solution_vlm_api_key="solution-key",
        english_solution_vlm_reasoning_effort="none",
    )

    math_client = SolutionVLMClient(settings=math_settings, subject="math")
    english_client = SolutionVLMClient(settings=english_settings, subject="english")

    assert math_client._reasoning_effort == "minimal"
    assert english_client._reasoning_effort == "none"


def test_coaching_client_honors_per_subject_reasoning_effort() -> None:
    """Coaching construction sites honor their profile's value (#677)."""
    math_settings = Settings(
        math_coaching_vlm_endpoint="https://coaching.example/api",
        math_coaching_vlm_model="coaching-model",
        math_coaching_vlm_api_key="coaching-key",
        math_coaching_vlm_reasoning_effort="low",
    )
    english_settings = Settings(
        english_coaching_vlm_endpoint="https://coaching.example/api",
        english_coaching_vlm_model="coaching-model",
        english_coaching_vlm_api_key="coaching-key",
        english_coaching_vlm_reasoning_effort="xhigh",
    )

    math_client = CoachingVLMClient(settings=math_settings, subject="math")
    english_client = CoachingVLMClient(settings=english_settings, subject="english")

    assert math_client._reasoning_effort == "low"
    assert english_client._reasoning_effort == "xhigh"
