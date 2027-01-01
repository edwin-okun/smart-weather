import json
import time
import unittest
import uuid
from functools import partial
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.ai import langfuse_tracing
from app.exceptions import AIUpstreamError
from app.permissions import AI_ASK
from app.services import ai_service
from tests.test_ai_service import FailingModel, _client, _model

INPUT = "langfuse.observation.input"
OUTPUT = "langfuse.observation.output"


def _patch_settings(**overrides):
    values = {
        "langfuse_tracing_enabled": True,
        # The SDK keeps one client per public key, so each test needs its own.
        "langfuse_public_key": f"pk-lf-{uuid.uuid4().hex}",
        "langfuse_secret_key": "sk-lf-test",
        "langfuse_base_url": "http://127.0.0.1:9",
        "langfuse_tracing_environment": "test",
        "langfuse_hide_inputs": False,
        "langfuse_hide_outputs": False,
    }
    values.update(overrides)
    return patch.multiple(langfuse_tracing.settings, **values)


class ConfigureLangfuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(setattr, langfuse_tracing, "_client", None)

    def test_off_without_both_keys_or_when_disabled(self) -> None:
        for overrides in (
            {"langfuse_tracing_enabled": False},
            {"langfuse_public_key": None, "langfuse_secret_key": None},
            {"langfuse_secret_key": None},
            {"langfuse_public_key": ""},
        ):
            with (
                self.subTest(overrides),
                _patch_settings(**overrides),
                patch.object(langfuse_tracing, "Langfuse") as sdk,
            ):
                self.assertFalse(langfuse_tracing.configure_langfuse())
                sdk.assert_not_called()

    def test_flush_is_bounded(self) -> None:
        langfuse_tracing._client = Mock(flush=lambda: time.sleep(5))
        started = time.perf_counter()
        langfuse_tracing.flush_langfuse(timeout=0.05)
        self.assertLess(time.perf_counter() - started, 2)


class TraceAskTests(unittest.IsolatedAsyncioTestCase):
    async def _spans(self, model, *, error=None, **overrides):
        exporter = InMemorySpanExporter()
        sdk = partial(Langfuse, span_exporter=exporter, tracer_provider=TracerProvider())
        self.addCleanup(setattr, langfuse_tracing, "_client", None)
        self.addCleanup(ai_service._get_agent.cache_clear)
        ai_service._get_agent.cache_clear()
        with (
            _patch_settings(**overrides),
            patch.object(langfuse_tracing, "Langfuse", sdk),
            patch.object(ai_service, "get_chat_model", return_value=model),
        ):
            self.assertTrue(langfuse_tracing.configure_langfuse())
            if error:
                with self.assertRaises(error):
                    await ai_service.ask_weather_assistant("Is it hot?", _client(AI_ASK))
            else:
                await ai_service.ask_weather_assistant("Is it hot?", _client(AI_ASK))
            langfuse_tracing.flush_langfuse()
        return exporter.get_finished_spans()

    def _root(self, spans):
        [root] = [s for s in spans if s.parent is None]
        return root

    async def test_one_trace_with_question_answer_and_generation(self) -> None:
        spans = await self._spans(_model(AIMessage("Probably.")))
        root = self._root(spans)
        self.assertEqual(root.name, "answer-weather-question")
        self.assertEqual(root.attributes[INPUT], "Is it hot?")
        self.assertEqual(root.attributes[OUTPUT], "Probably.")
        self.assertEqual(len({s.context.trace_id for s in spans}), 1)
        self.assertIn("generation", {s.attributes["langfuse.observation.type"] for s in spans})
        for span in spans:
            self.assertEqual(span.attributes["user.id"], "c")

    async def test_failure_marks_the_trace(self) -> None:
        root = self._root(await self._spans(_model(cls=FailingModel), error=AIUpstreamError))
        self.assertFalse(root.status.is_ok)
        self.assertNotIn(OUTPUT, root.attributes)

    async def test_hide_flags_redact_every_observation(self) -> None:
        spans = await self._spans(
            _model(AIMessage("Probably.")), langfuse_hide_inputs=True, langfuse_hide_outputs=True
        )
        self.assertEqual(self._root(spans).attributes[INPUT], langfuse_tracing.REDACTED)
        exported = json.dumps([dict(s.attributes) for s in spans], default=str)
        self.assertNotIn("Is it hot?", exported)
        self.assertNotIn("Probably.", exported)
