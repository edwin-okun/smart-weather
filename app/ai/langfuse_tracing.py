"""Langfuse tracing for LLM runs, alongside (and independent of) LangSmith.

Each unit of work is one trace. Its root observation holds only what a reader
needs (the question and the answer), and LangChain's callbacks nest the model and
tool calls below it. With Langfuse off, everything here does nothing.
"""

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

from langchain_core.callbacks import BaseCallbackHandler
from langfuse import Langfuse, LangfuseOtelSpanAttributes, propagate_attributes
from langfuse.langchain import CallbackHandler
from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult, OtelSpanPatch
from opentelemetry.sdk.trace import TracerProvider

from app.config import settings

logger = logging.getLogger(__name__)

SHUTDOWN_TIMEOUT_SECONDS = 10.0
REDACTED = "[redacted]"

_client: Langfuse | None = None


def configure_langfuse() -> bool:
    """Create the Langfuse client from settings; return whether tracing is on.

    On when both keys are set, unless LANGFUSE_TRACING_ENABLED is false. The client
    is built from settings because the SDK itself reads only the process
    environment, not .env.
    """
    global _client
    _client = None
    if not settings.langfuse_tracing_enabled:
        return False
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        if settings.langfuse_public_key or settings.langfuse_secret_key:
            logger.warning(
                "Langfuse needs both LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY; tracing disabled"
            )
        return False

    # The SDK uploads base64 data URIs found in text separately, before the hide_*
    # masking runs. This service is text only, so turn that off; the SDK takes the
    # switch only from the environment.
    os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = "false"
    _client = Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        base_url=settings.langfuse_base_url,
        environment=settings.langfuse_tracing_environment,
        mask_otel_spans=_mask_spans,
        # No exit hook of its own: shutdown_langfuse bounds how long exit can take.
        tracer_provider=TracerProvider(shutdown_on_exit=False),
    )
    logger.info(
        "Langfuse tracing enabled: %s, environment %s",
        settings.langfuse_base_url,
        settings.langfuse_tracing_environment,
    )
    return True


def shutdown_langfuse(timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
    """Send queued traces, waiting at most `timeout` seconds; call before exit.

    The SDK's shutdown takes no timeout, so it runs in a daemon thread that is
    abandoned if Langfuse is unreachable. It also cancels the SDK's exit hook, which
    would otherwise wait again, without a limit, as the process exits. This blocks,
    so call it from a worker thread when on the event loop.
    """
    if _client is None:
        return
    thread = threading.Thread(target=_client.shutdown, name="langfuse-shutdown", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logger.warning("Langfuse shutdown did not finish within %ss; some traces may be lost", timeout)


def _error_category(error: BaseException) -> str:
    """The error's type and HTTP status: never its message, which can echo prompts,
    tool data or credentials. The full error is in the service's own logs."""
    status = getattr(error, "status_code", None)
    return f"{type(error).__name__} (HTTP {status})" if isinstance(status, int) else type(error).__name__


class _SafeErrorHandler(CallbackHandler):
    """Langfuse's LangChain handler, recording error categories instead of messages.

    Done before capture because the masking hook cannot change a span's status or
    its exception events.
    """

    def on_chain_error(self, error: BaseException, **kwargs: Any) -> None:
        super().on_chain_error(RuntimeError(_error_category(error)), **kwargs)

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        super().on_llm_error(RuntimeError(_error_category(error)), **kwargs)

    def on_tool_error(self, error: BaseException, **kwargs: Any) -> None:
        super().on_tool_error(RuntimeError(_error_category(error)), **kwargs)


class TracedRun:
    """One trace in progress: LangChain callbacks to pass on, and its output."""

    def __init__(self, observation: Any = None, callbacks: list[BaseCallbackHandler] | None = None):
        self._observation = observation
        self.callbacks = callbacks or []

    def set_output(self, output: Any) -> None:
        if self._observation is not None:
            self._observation.update(output=output)


@contextmanager
def trace_run(
    name: str,
    *,
    input: Any,
    as_type: Literal["agent", "evaluator"] = "agent",
    user_id: str | None = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[TracedRun]:
    """Trace one unit of work under a root observation called `name`.

    `name` is what dashboards and evaluators filter on, so keep it stable and put
    per-run values in `metadata`. An exception raised inside marks the trace failed.
    """
    if _client is None:
        yield TracedRun()
        return
    error: BaseException | None = None
    # Attributes wrap the root observation so that it carries them too.
    with (
        propagate_attributes(trace_name=name, user_id=user_id, tags=tags, metadata=metadata),
        _client.start_as_current_observation(name=name, as_type=as_type, input=input) as observation,
    ):
        # A new handler per run: it keeps per-run state, and runs are concurrent.
        handler = _SafeErrorHandler(public_key=settings.langfuse_public_key)
        try:
            yield TracedRun(observation, [handler])
        except BaseException as exc:
            # Raised again only once the observation has closed: if it saw the
            # exception it would record the message and the full stack trace.
            observation.update(level="ERROR", status_message=_error_category(exc))
            error = exc
    if error is not None:
        raise error


def _mask_spans(*, params: MaskOtelSpansParams) -> MaskOtelSpansResult | None:
    """Apply the hide_* settings to every observation before it leaves the process."""
    hidden = []
    if settings.langfuse_hide_inputs:
        hidden.append(LangfuseOtelSpanAttributes.OBSERVATION_INPUT)
    if settings.langfuse_hide_outputs:
        hidden.append(LangfuseOtelSpanAttributes.OBSERVATION_OUTPUT)
    if not hidden:
        return None
    return MaskOtelSpansResult(
        span_patches={
            identifier: OtelSpanPatch(set_attributes={key: REDACTED for key in hidden if key in span.attributes})
            for identifier, span in params.spans.items()
        }
    )
