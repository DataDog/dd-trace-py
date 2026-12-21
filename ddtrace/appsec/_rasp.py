from ddtrace.appsec._constants import _must_block as _must_block
from ddtrace.internal.settings.asm import config as asm_config


def get_rasp_capability(capability: str) -> bool:
    """Return whether a RASP capability is active for the current request."""
    if not asm_config._asm_enabled or not asm_config._ep_enabled:
        return False

    from ddtrace.appsec._asm_request_context import in_asm_context

    if not in_asm_context():
        return False

    try:
        from ddtrace.appsec._processor import AppSecSpanProcessor
    except Exception:
        # load_appsec owns fatal processor load failures; listeners only need to
        # report the capability as unavailable while imports are in progress.
        return False

    processor = AppSecSpanProcessor._instance
    return processor is not None and bool(getattr(processor, f"rasp_{capability}_enabled", False))
