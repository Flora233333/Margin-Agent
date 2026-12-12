"""模型接入层。"""

from .client import (
    ChatModel,
    LLMCallAborted,
    LLMCallObservation,
    LLMIncompleteStream,
    LLMResponse,
    LLMTimeout,
    OnDelta,
    OpenAICompatibleClient,
    call_abort,
    call_deadline,
    describe_error,
    is_retryable_before_output,
    is_retryable_for_attempt,
    observe_llm_call,
)

__all__ = [
    "ChatModel",
    "LLMCallAborted",
    "LLMCallObservation",
    "LLMIncompleteStream",
    "LLMResponse",
    "LLMTimeout",
    "OnDelta",
    "OpenAICompatibleClient",
    "call_abort",
    "call_deadline",
    "describe_error",
    "is_retryable_before_output",
    "is_retryable_for_attempt",
    "observe_llm_call",
]
