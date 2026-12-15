"""LLMObs product — Remote Config support for `llmobs_enabled` / `llmobs_ml_app`.

Wires into the APM_TRACING RC product via the "apm-tracing.rc" event hub so
that operators can enable/disable LLMObs and set the ml_app name at runtime
without restarting the service.
"""

import sys
import typing as t

from ddtrace.internal.native import RemoteConfigCapabilities


requires = ["apm-tracing-rc"]


APMCapabilities = (RemoteConfigCapabilities.LlmObsActivation,)


def enabled() -> bool:
    from ddtrace import config

    return bool(config._llmobs_enabled)


def activated() -> bool:
    # start() does nothing when Remote Config disabled LLMObs after the product manager checked enabled().
    from ddtrace.llmobs import LLMObs

    return LLMObs.enabled


def start() -> None:
    from ddtrace.llmobs import LLMObs

    # Decide under the lifecycle lock, so a Remote Config update that lands after the product
    # manager checked enabled() is not overridden.
    LLMObs._reconcile_enabled()


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    # Keep completion listeners and disabled-LLMObs shadow tags for patched integrations.
    pass


def post_preload() -> None:
    """Track LLM integrations detected in the environment."""
    from ddtrace import config
    from ddtrace.internal.module import is_module_installed
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.llmobs._constants import SUPPORTED_LLMOBS_INTEGRATIONS

    llm_oneclick_supported: bool = False
    if config._remote_config_enabled:
        for module_name in SUPPORTED_LLMOBS_INTEGRATIONS.values():
            if is_module_installed(module_name):
                llm_oneclick_supported = True
                break

    telemetry_writer.add_configuration("llmobs_oneclick_supported", llm_oneclick_supported, origin="code")

    # Started here, not in start(): post_preload runs on the main thread after ddtrace-run's module cloning,
    # so the openfeature import this needs is not dropped afterwards.
    from ddtrace.llmobs import LLMObs

    LLMObs._start_model_ab()


def apm_tracing_rc(lib_config: dict[str, t.Any], dd_config: t.Any) -> None:
    """Handle APM_TRACING RC payloads for LLMObs fields.

    Expected lib_config shape:
      llmobs.enabled      (bool) — enable or disable LLMObs at runtime.
      llmobs.ml_app_name  (str)  — ML application name; applied alongside enablement.

    Config values are written via the standard remote_config source so they
    participate in the normal config precedence chain.
    """
    llmobs_config = lib_config.get("llmobs") or {}

    enabled_config = dd_config._config["_llmobs_enabled"]
    enabled_config.set_value(llmobs_config.get("enabled"), "remote_config")

    ml_app_config = dd_config._config["_llmobs_ml_app"]
    ml_app_config.set_value(llmobs_config.get("ml_app_name"), "remote_config")

    # Only load the LLMObs SDK when there is something to reconcile: LLMObs is being enabled, or it was
    # already imported (and may need disabling). A payload that leaves LLMObs off stays cheap.
    if dd_config._llmobs_enabled or "ddtrace.llmobs._llmobs" in sys.modules:
        from ddtrace.llmobs import LLMObs

        LLMObs._reconcile_enabled()
