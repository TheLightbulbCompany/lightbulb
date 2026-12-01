"""Compare the backend allow-list with a checked-out Spark desktop engine."""

import os
import re
from pathlib import Path

import pytest

from core.observability.spark_events import APP_EVENTS

# apps/ios/src/core/events.ts and its callers own these three events.
IOS_ONLY_EVENTS = {"phone_paired", "conversation_started", "answer_sent"}


def test_engine_events_match_backend():
    engine_events_path = os.environ.get("SPARK_ENGINE_EVENTS_TS")
    if not engine_events_path:
        pytest.skip("Set SPARK_ENGINE_EVENTS_TS to the Spark checkout's packages/engine/src/account/events.ts")

    source = Path(engine_events_path).read_text(encoding="utf-8")
    declaration = re.search(r"^export const EVENTS = \{\n(.*?)^\} as const\b", source, re.MULTILINE | re.DOTALL)
    assert declaration is not None, f"No EVENTS allow-list found in {engine_events_path}"
    engine_events = set(re.findall(r'^  "?([a-z_][a-z0-9_]*)"?\s*:', declaration[1], re.MULTILINE))

    backend_events = set(APP_EVENTS)
    assert IOS_ONLY_EVENTS <= backend_events
    assert engine_events == backend_events - IOS_ONLY_EVENTS
