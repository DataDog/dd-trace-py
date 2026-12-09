from ddtrace.internal.appsec import product_subscribers
from ddtrace.internal.settings.asm import config


requires = ["remote-configuration"]


def post_preload() -> None:
    pass


def enabled() -> bool:
    return bool(config._asm_enabled or config._asm_can_be_enabled or config._asm_rc_enabled)


def activated() -> bool:
    # Eligibility for remote activation starts the lifecycle but does not make AppSec active.
    return bool(config._asm_enabled)


def start() -> None:
    if config._asm_enabled or config._asm_can_be_enabled:
        # The product owns common-patch setup for both static and remote activation.
        from ddtrace.appsec._listeners import load_common_appsec_modules

        load_common_appsec_modules()

    # Load AppSec before subscribing to its remote config products. The first remote
    # config response can arrive as soon as the rule products are enabled, and a rule
    # update that reaches the callback before the span processor exists has nowhere to
    # go, yet it is still acknowledged and never delivered again.
    if config._asm_enabled:
        from ddtrace.appsec._listeners import load_appsec

        try:
            load_appsec(reconfigure_tracer=False)
        finally:
            # Remote config still applies ASM_FEATURES settings, such as the login
            # tracking mode, when loading raises after installing the listeners.
            _enable_appsec_rc()
    else:
        _enable_appsec_rc()


def _enable_appsec_rc() -> None:
    # A libddwaf load failure in load_appsec() clears _asm_rc_enabled, which keeps remote
    # config off in that case.
    if config._asm_rc_enabled:
        from ddtrace.appsec._remoteconfiguration import AppSecCallback
        from ddtrace.appsec._remoteconfiguration import enable_appsec_rc

        enable_appsec_rc(AppSecCallback(_enable_asm, _disable_asm))


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    product_subscribers.unregister()


def _disable_asm() -> None:
    if config._asm_enabled:
        from ddtrace.appsec._listeners import disable_appsec
        from ddtrace.internal.telemetry import telemetry_writer
        from ddtrace.internal.telemetry.constants import TELEMETRY_APM_PRODUCT

        disable_appsec(reconfigure_tracer=True)
        if not config._asm_enabled:
            telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.APPSEC, False)


def _enable_asm() -> None:
    if config._asm_can_be_enabled and not config._asm_enabled:
        from ddtrace.appsec._constants import APPSEC
        from ddtrace.appsec._listeners import load_appsec
        from ddtrace.internal.telemetry import telemetry_writer
        from ddtrace.internal.telemetry.constants import TELEMETRY_APM_PRODUCT

        if load_appsec(reconfigure_tracer=True, origin=APPSEC.ENABLED_ORIGIN_RC):
            telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.APPSEC, True)
