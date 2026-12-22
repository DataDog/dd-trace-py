from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.internal import core
from ddtrace.llmobs._contrib._subscribers import register
from ddtrace.llmobs._contrib._subscribers import unregister
from ddtrace.llmobs._integration_api import is_enabled
from ddtrace.llmobs._integrations.elevenlabs import ElevenLabsIntegration
from ddtrace.llmobs._integrations.elevenlabs_scribe import ScribeCapture
from ddtrace.llmobs._integrations.elevenlabs_speech import capture_speech


def _start_scribe(options: dict[str, Any], parent: Any) -> Optional[ScribeCapture]:
    if is_enabled():
        return ScribeCapture(ElevenLabsIntegration(config.elevenlabs), options, parent)
    return None


def listen() -> None:
    register("elevenlabs", ElevenLabsIntegration)
    core.on("elevenlabs.speech.capture", capture_speech, "capture")
    core.on("elevenlabs.scribe.start", _start_scribe, "capture")


def unlisten() -> None:
    core.reset_listeners("elevenlabs.scribe.start", _start_scribe)
    core.reset_listeners("elevenlabs.speech.capture", capture_speech)
    unregister("elevenlabs")
