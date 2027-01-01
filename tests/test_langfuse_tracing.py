import base64
import json
import os
import socket
import subprocess
import sys
import time
import unittest
import uuid
from functools import partial
from unittest.mock import patch

from langchain_core.messages import AIMessage
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.ai import langfuse_tracing
from app.exceptions import AIUpstreamError
from app.permissions import AI_ASK
from app.services import ai_service
from tests.test_ai_service import FailingModel, _client, _model

INPUT = "langfuse.observation.input"
OUTPUT = "langfuse.observation.output"

HANG_PRELUDE = """
import time
from functools import partial
from app.ai import langfuse_tracing as lt
shutdown = partial(lt.shutdown_langfuse, timeout=0.5)
def emit():
    with lt.trace_run("x", input="q") as run:
        run.set_output("a")
    print(time.time(), flush=True)
"""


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

    def _assert_exit_is_bounded(self, script: str, *, returncode: int) -> None:
        """Run `script`, which prints the time once it has queued a trace, against a
        Langfuse that never answers. A subprocess, because the SDK's exit hooks count
        towards the limit too."""
        with socket.create_server(("127.0.0.1", 0)) as server:  # accepts, never answers
            env = {
                **os.environ,
                "LANGSMITH_TRACING": "false",
                "LANGFUSE_TRACING_ENABLED": "true",
                "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
                "LANGFUSE_SECRET_KEY": "sk-lf-test",
                "LANGFUSE_BASE_URL": f"http://127.0.0.1:{server.getsockname()[1]}",
            }
            result = subprocess.run(
                [sys.executable, "-c", HANG_PRELUDE + script], env=env, capture_output=True, text=True, timeout=60
            )
            exited = time.time()
        self.assertEqual(result.returncode, returncode, result.stderr)
        self.assertLess(exited - float(result.stdout.split()[-1]), 3)
        self.assertIn("did not finish", result.stderr)

    def test_exit_is_bounded_when_langfuse_hangs(self) -> None:
        self._assert_exit_is_bounded("assert lt.configure_langfuse()\nemit()\nshutdown()\n", returncode=0)

    def test_exit_is_bounded_when_an_eval_run_fails(self) -> None:
        script = """
from evals import run
run.shutdown_langfuse = shutdown
async def run_all(*args, **kwargs):
    emit()
    raise RuntimeError("eval crashed")
run.run_all = run_all
run.get_chat_model = lambda *args: None
run.main(["--limit", "1", "--no-judge", "-v"])
"""
        self._assert_exit_is_bounded(script, returncode=1)

    def test_exit_is_bounded_when_app_startup_fails(self) -> None:
        script = """
from fastapi.testclient import TestClient
from app import main
main.shutdown_langfuse = shutdown
async def init_db():
    emit()
    raise RuntimeError("startup failed")
main.init_db = init_db
with TestClient(main.app):
    pass
"""
        self._assert_exit_is_bounded(script, returncode=1)


class TraceAskTests(unittest.IsolatedAsyncioTestCase):
    async def _spans(self, model, *, question="Is it hot?", error=None, **overrides):
        exporter = InMemorySpanExporter()
        sdk = partial(Langfuse, span_exporter=exporter)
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
                    await ai_service.ask_weather_assistant(question, _client(AI_ASK))
            else:
                await ai_service.ask_weather_assistant(question, _client(AI_ASK))
            langfuse_tracing.shutdown_langfuse()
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
            self.assertEqual(span.attributes["langfuse.environment"], "test")

    async def test_failure_marks_the_trace(self) -> None:
        spans = await self._spans(_model(cls=FailingModel), error=AIUpstreamError)
        root = self._root(spans)
        self.assertFalse(root.status.is_ok)
        self.assertEqual(root.status.description, "AIUpstreamError")
        self.assertNotIn(OUTPUT, root.attributes)
        # FailingModel's message holds a secret: the model call is marked failed by
        # type, and the message is in no attribute, status or exception event.
        self.assertIn("RuntimeError", {s.status.description for s in spans})
        for span in spans:
            self.assertNotIn("sk-secret", span.to_json())

    async def test_data_uris_are_never_uploaded(self) -> None:
        payload = base64.b64encode(b"private image bytes" * 5).decode()
        with patch("langfuse._task_manager.media_manager.MediaManager._process_media") as upload:
            spans = await self._spans(
                _model(AIMessage("Probably.")),
                question=f"data:image/png;base64,{payload}",
                langfuse_hide_inputs=True,
                langfuse_hide_outputs=True,
            )
        upload.assert_not_called()
        for span in spans:
            self.assertNotIn(payload, span.to_json())

    async def test_hide_flags_redact_every_observation(self) -> None:
        spans = await self._spans(
            _model(AIMessage("Probably.")), langfuse_hide_inputs=True, langfuse_hide_outputs=True
        )
        self.assertEqual(self._root(spans).attributes[INPUT], langfuse_tracing.REDACTED)
        exported = json.dumps([dict(s.attributes) for s in spans], default=str)
        self.assertNotIn("Is it hot?", exported)
        self.assertNotIn("Probably.", exported)
