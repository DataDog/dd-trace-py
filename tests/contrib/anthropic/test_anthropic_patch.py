import contextlib
from unittest import mock

import anthropic

from ddtrace.contrib.internal.anthropic.patch import ANTHROPIC_VERSION
from ddtrace.contrib.internal.anthropic.patch import get_version
from ddtrace.contrib.internal.anthropic.patch import patch
from ddtrace.contrib.internal.anthropic.patch import unpatch
from tests.contrib.patch import PatchTestCase


class TestAnthropicPatch(PatchTestCase.Base):
    __integration_name__ = "anthropic"
    __module_name__ = "anthropic"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, anthropic):
        self.assert_wrapped(anthropic._streaming.Stream.__stream__)
        self.assert_wrapped(anthropic._streaming.AsyncStream.__stream__)
        self.assert_wrapped(anthropic.resources.messages.Messages.create)
        self.assert_wrapped(anthropic.resources.messages.AsyncMessages.create)
        if ANTHROPIC_VERSION >= (0, 37):
            self.assert_wrapped(anthropic.resources.beta.messages.messages.Messages.create)
            self.assert_wrapped(anthropic.resources.beta.messages.messages.AsyncMessages.create)

    def assert_not_module_patched(self, anthropic):
        self.assert_not_wrapped(anthropic._streaming.Stream.__stream__)
        self.assert_not_wrapped(anthropic._streaming.AsyncStream.__stream__)
        self.assert_not_wrapped(anthropic.resources.messages.Messages.create)
        self.assert_not_wrapped(anthropic.resources.messages.AsyncMessages.create)
        if ANTHROPIC_VERSION >= (0, 37):
            self.assert_not_wrapped(anthropic.resources.beta.messages.messages.Messages.create)
            self.assert_not_wrapped(anthropic.resources.beta.messages.messages.AsyncMessages.create)

    def assert_not_module_double_patched(self, anthropic):
        self.assert_not_double_wrapped(anthropic._streaming.Stream.__stream__)
        self.assert_not_double_wrapped(anthropic._streaming.AsyncStream.__stream__)
        self.assert_not_double_wrapped(anthropic.resources.messages.Messages.create)
        self.assert_not_double_wrapped(anthropic.resources.messages.AsyncMessages.create)
        if ANTHROPIC_VERSION >= (0, 37):
            self.assert_not_double_wrapped(anthropic.resources.beta.messages.messages.Messages.create)
            self.assert_not_double_wrapped(anthropic.resources.beta.messages.messages.AsyncMessages.create)

    def test_patch_unpatch_without_beta_stream(self):
        if ANTHROPIC_VERSION < (0, 37):
            return
        beta_messages = anthropic.resources.beta.messages.messages
        was_patched = getattr(anthropic, "_datadog_patch", False)
        unpatch()
        try:
            with contextlib.ExitStack() as stack:
                for cls in (beta_messages.Messages, beta_messages.AsyncMessages):
                    if hasattr(cls, "stream"):
                        stack.enter_context(mock.patch.object(cls, "stream"))
                        delattr(cls, "stream")
                patch()
                self.assert_wrapped(beta_messages.Messages.create)
                self.assert_wrapped(beta_messages.AsyncMessages.create)
                unpatch()
                self.assert_not_wrapped(beta_messages.Messages.create)
                self.assert_not_wrapped(beta_messages.AsyncMessages.create)
        finally:
            if was_patched:
                patch()
