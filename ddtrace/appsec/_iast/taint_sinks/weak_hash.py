import sys
from typing import Any
from typing import Callable
from typing import Optional

from ddtrace.internal.logger import get_logger
from ddtrace.internal.security._patch_utils import try_unwrap
from ddtrace.internal.settings import env
from ddtrace.internal.settings.asm import config as asm_config

from .._constants import IAST_SPAN_TAGS
from .._iast_request_context_base import get_hash_object_tracking
from .._iast_request_context_base import is_iast_request_enabled
from .._iast_request_context_base import set_hash_object_tracking
from .._logs import iast_error
from .._metrics import _set_metric_iast_executed_sink
from .._metrics import _set_metric_iast_instrumented_sink
from .._patch_modules import WrapFunctonsForIAST
from .._span_metrics import increment_iast_span_metric
from ..constants import DEFAULT_WEAK_HASH_ALGORITHMS
from ..constants import MD2_DEF
from ..constants import MD4_DEF
from ..constants import MD5_DEF
from ..constants import RIPEMD160_DEF
from ..constants import SHA1_DEF
from ..constants import SHA3_224_DEF
from ..constants import SHA3_256_DEF
from ..constants import SHA224_DEF
from ..constants import SHA256_DEF
from ..constants import SHA512_224_DEF
from ..constants import SHA512_256_DEF
from ..constants import VULN_INSECURE_HASHING_TYPE
from ..constants import WEAK_HASH_ALGORITHM_ALIASES
from ._base import VulnerabilityBase


log = get_logger(__name__)

# Identities to report. patch() reads the configuration once, so the digest hooks never parse it.
_WEAK_HASH_ALGORITHMS: frozenset[str] = frozenset(DEFAULT_WEAK_HASH_ALGORITHMS)

# hashlib constructors of opt-in identities, wrapped only when configured, to track usedforsecurity.
_HASHLIB_OPT_IN_CONSTRUCTORS = (SHA224_DEF, SHA256_DEF, SHA3_224_DEF, SHA3_256_DEF)

# CPython builtin hash types as (identity, module, type). Python 3.12 renamed _sha256 to _sha2.
_SHA2_MODULE = "_sha2" if sys.version_info >= (3, 12) else "_sha256"
_BUILTIN_DIGEST_TARGETS = (
    (MD5_DEF, "_md5", "MD5Type"),
    (SHA1_DEF, "_sha1", "SHA1Type"),
    (SHA224_DEF, _SHA2_MODULE, "SHA224Type"),
    (SHA256_DEF, _SHA2_MODULE, "SHA256Type"),
    (SHA3_224_DEF, "_sha3", "sha3_224"),
    (SHA3_256_DEF, "_sha3", "sha3_256"),
)

# PyCryptodome classes as (identities, module, class), besides MD5Hash and SHA1Hash.
# Their hexdigest calls digest, so wrapping digest reports each call once.
_PYCRYPTODOME_DIGEST_TARGETS = (
    ((MD2_DEF,), "Crypto.Hash.MD2", "MD2Hash"),
    ((MD4_DEF,), "Crypto.Hash.MD4", "MD4Hash"),
    ((SHA224_DEF,), "Crypto.Hash.SHA224", "SHA224Hash"),
    ((SHA256_DEF,), "Crypto.Hash.SHA256", "SHA256Hash"),
    ((SHA512_224_DEF, SHA512_256_DEF), "Crypto.Hash.SHA512", "SHA512Hash"),
    ((SHA3_224_DEF,), "Crypto.Hash.SHA3_224", "SHA3_224_Hash"),
    ((SHA3_256_DEF,), "Crypto.Hash.SHA3_256", "SHA3_256_Hash"),
    ((RIPEMD160_DEF,), "Crypto.Hash.RIPEMD160", "RIPEMD160Hash"),
)

# Identity of a PyCryptodome hash object by its oid attribute. Plain SHA-512 (2.16.840.1.101.3.4.2.3) is absent.
_PYCRYPTODOME_HASH_OIDS = {
    "1.2.840.113549.2.2": MD2_DEF,
    "1.2.840.113549.2.4": MD4_DEF,
    "2.16.840.1.101.3.4.2.4": SHA224_DEF,
    "2.16.840.1.101.3.4.2.1": SHA256_DEF,
    "2.16.840.1.101.3.4.2.5": SHA512_224_DEF,
    "2.16.840.1.101.3.4.2.6": SHA512_256_DEF,
    "2.16.840.1.101.3.4.2.7": SHA3_224_DEF,
    "2.16.840.1.101.3.4.2.8": SHA3_256_DEF,
    "1.3.36.3.2.1": RIPEMD160_DEF,
}

# Identity of a cryptography hash algorithm by its name. Algorithms not listed are never reported.
_CRYPTOGRAPHY_HASHES_MODULE = "cryptography.hazmat.primitives.hashes"
_CRYPTOGRAPHY_HASH_NAMES = {
    "md5": MD5_DEF,
    "sha1": SHA1_DEF,
    "sha224": SHA224_DEF,
    "sha256": SHA256_DEF,
    "sha512-224": SHA512_224_DEF,
    "sha512-256": SHA512_256_DEF,
    "sha3-224": SHA3_224_DEF,
    "sha3-256": SHA3_256_DEF,
}


def _normalize_hash_algorithm(name: str) -> str:
    """Return the canonical identity of a configured name: strip, lowercase, then resolve the alias."""
    name = name.strip().lower()
    return WEAK_HASH_ALGORITHM_ALIASES.get(name, name)


def get_weak_hash_algorithms() -> set:
    CONFIGURED_WEAK_HASH_ALGORITHMS = None
    DD_IAST_WEAK_HASH_ALGORITHMS = env.get("DD_IAST_WEAK_HASH_ALGORITHMS")
    if DD_IAST_WEAK_HASH_ALGORITHMS:
        CONFIGURED_WEAK_HASH_ALGORITHMS = set(
            _normalize_hash_algorithm(algo) for algo in DD_IAST_WEAK_HASH_ALGORITHMS.split(",")
        )

    log.debug(
        "Configuring DD_IAST_WEAK_HASH_ALGORITHMS env var:%s. Result: %s",
        DD_IAST_WEAK_HASH_ALGORITHMS,
        CONFIGURED_WEAK_HASH_ALGORITHMS,
    )

    return CONFIGURED_WEAK_HASH_ALGORITHMS or DEFAULT_WEAK_HASH_ALGORITHMS


class WeakHash(VulnerabilityBase):
    vulnerability_type = VULN_INSECURE_HASHING_TYPE


def get_version() -> str:
    return ""


_IS_PATCHED = False


def patch():
    """Wrap hashing functions.
    Weak hashing algorithms are those that have been proven to be of high risk, or even completely broken,
    and thus are not fit for use.
    """
    global _IS_PATCHED, _WEAK_HASH_ALGORITHMS
    if _IS_PATCHED and not asm_config._iast_is_testing:
        return

    if not asm_config._iast_enabled:
        return
    _IS_PATCHED = True
    iast_funcs = WrapFunctonsForIAST()

    weak_hash_algorithms = _WEAK_HASH_ALGORITHMS = frozenset(get_weak_hash_algorithms())
    num_instrumented_sinks = 0

    iast_funcs.wrap_function("hashlib", "md5", wrapped_init_function)
    iast_funcs.wrap_function("hashlib", "sha1", wrapped_init_function)
    iast_funcs.wrap_function("hashlib", "new", wrapped_init_function)
    iast_funcs.wrap_function("_hashlib", "HASH.digest", wrapped_digest_function)
    iast_funcs.wrap_function("_hashlib", "HASH.hexdigest", wrapped_digest_function)
    num_instrumented_sinks += 2

    for identity in _HASHLIB_OPT_IN_CONSTRUCTORS:
        if identity in weak_hash_algorithms:
            iast_funcs.wrap_function("hashlib", identity, wrapped_init_function)

    for identity, module, type_name in _BUILTIN_DIGEST_TARGETS:
        if identity in weak_hash_algorithms:
            iast_funcs.wrap_function(module, "%s.digest" % type_name, wrapped_digest_function)
            iast_funcs.wrap_function(module, "%s.hexdigest" % type_name, wrapped_digest_function)
            num_instrumented_sinks += 2

    # pycryptodome methods
    if MD5_DEF in weak_hash_algorithms:
        iast_funcs.wrap_function("Crypto.Hash.MD5", "MD5Hash.digest", wrapped_md5_function)
        iast_funcs.wrap_function("Crypto.Hash.MD5", "MD5Hash.hexdigest", wrapped_md5_function)
        num_instrumented_sinks += 2
    if SHA1_DEF in weak_hash_algorithms:
        iast_funcs.wrap_function("Crypto.Hash.SHA1", "SHA1Hash.digest", wrapped_sha1_function)
        iast_funcs.wrap_function("Crypto.Hash.SHA1", "SHA1Hash.hexdigest", wrapped_sha1_function)
        num_instrumented_sinks += 2
    for identities, module, class_name in _PYCRYPTODOME_DIGEST_TARGETS:
        if weak_hash_algorithms.intersection(identities):
            iast_funcs.wrap_function(module, "%s.digest" % class_name, wrapped_pycryptodome_digest_function)
            num_instrumented_sinks += 1

    # cryptography methods
    iast_funcs.wrap_function(_CRYPTOGRAPHY_HASHES_MODULE, "Hash.finalize", wrapped_cryptography_finalize_function)
    iast_funcs.wrap_function(_CRYPTOGRAPHY_HASHES_MODULE, "Hash.hash", wrapped_cryptography_hash_function)
    num_instrumented_sinks += 2

    iast_funcs.patch()

    if num_instrumented_sinks > 0:
        _set_metric_iast_instrumented_sink(VULN_INSECURE_HASHING_TYPE, num_instrumented_sinks)


def unpatch_iast():
    try_unwrap("_hashlib", "HASH.digest")
    try_unwrap("_hashlib", "HASH.hexdigest")
    for identity in _HASHLIB_OPT_IN_CONSTRUCTORS:
        try_unwrap("hashlib", identity)
    for _, module, type_name in _BUILTIN_DIGEST_TARGETS:
        try_unwrap(module, "%s.digest" % type_name)
        try_unwrap(module, "%s.hexdigest" % type_name)

    # pycryptodome methods
    try_unwrap("Crypto.Hash.MD5", "MD5Hash.digest")
    try_unwrap("Crypto.Hash.MD5", "MD5Hash.hexdigest")
    try_unwrap("Crypto.Hash.SHA1", "SHA1Hash.digest")
    try_unwrap("Crypto.Hash.SHA1", "SHA1Hash.hexdigest")
    for _, module, class_name in _PYCRYPTODOME_DIGEST_TARGETS:
        try_unwrap(module, "%s.digest" % class_name)

    # cryptography methods
    try_unwrap(_CRYPTOGRAPHY_HASHES_MODULE, "Hash.finalize")
    try_unwrap(_CRYPTOGRAPHY_HASHES_MODULE, "Hash.hash")


def wrapped_init_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    if hasattr(wrapped, "__func__"):
        res = wrapped.__func__(instance, *args, **kwargs)
    else:
        res = wrapped(*args, **kwargs)
    try:
        if is_iast_request_enabled():
            set_hash_object_tracking(res, kwargs.get("usedforsecurity", None) is False)
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_init_function", exc=e)
    return res


def wrapped_digest_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        if is_iast_request_enabled():
            if (
                WeakHash.has_quota()
                and instance.name.lower() in _WEAK_HASH_ALGORITHMS
                and get_hash_object_tracking(instance) is False
            ):
                WeakHash.report(
                    evidence_value=instance.name,
                )

            # Reports Span Metrics
            increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SINK, WeakHash.vulnerability_type)
            # Report Telemetry Metrics
            _set_metric_iast_executed_sink(WeakHash.vulnerability_type)
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_digest_function", exc=e)

    if hasattr(wrapped, "__func__"):
        return wrapped.__func__(instance, *args, **kwargs)
    return wrapped(*args, **kwargs)


def _report_weak_hash(identity: Optional[str]) -> None:
    """Report identity if it is configured, then count the executed sink. Call it inside a request only."""
    if identity in _WEAK_HASH_ALGORITHMS and WeakHash.has_quota():
        WeakHash.report(evidence_value=identity)
    # Reports Span Metrics
    increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SINK, WeakHash.vulnerability_type)
    # Report Telemetry Metrics
    _set_metric_iast_executed_sink(WeakHash.vulnerability_type)


def wrapped_pycryptodome_digest_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        if is_iast_request_enabled():
            _report_weak_hash(_PYCRYPTODOME_HASH_OIDS.get(instance.oid))
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_pycryptodome_digest_function", exc=e)

    if hasattr(wrapped, "__func__"):
        return wrapped.__func__(instance, *args, **kwargs)
    return wrapped(*args, **kwargs)


def wrapped_cryptography_finalize_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        if is_iast_request_enabled():
            _report_weak_hash(_CRYPTOGRAPHY_HASH_NAMES.get(instance.algorithm.name))
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_cryptography_finalize_function", exc=e)

    if hasattr(wrapped, "__func__"):
        return wrapped.__func__(instance, *args, **kwargs)
    return wrapped(*args, **kwargs)


def wrapped_cryptography_hash_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        if is_iast_request_enabled():
            algorithm = args[0] if args else kwargs.get("algorithm")
            _report_weak_hash(_CRYPTOGRAPHY_HASH_NAMES.get(algorithm.name))
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_cryptography_hash_function", exc=e)

    # Hash.hash is a static method, so instance is None: call it with the original arguments.
    return wrapped(*args, **kwargs)


def wrapped_md5_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    return wrapped_function(wrapped, MD5_DEF, instance, args, kwargs)


def wrapped_sha1_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    return wrapped_function(wrapped, SHA1_DEF, instance, args, kwargs)


def wrapped_new_function(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        if is_iast_request_enabled():
            if WeakHash.has_quota() and args[0].lower() in get_weak_hash_algorithms():
                WeakHash.report(
                    evidence_value=args[0].lower(),
                )
            # Reports Span Metrics
            increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SINK, WeakHash.vulnerability_type)
            # Report Telemetry Metrics
            _set_metric_iast_executed_sink(WeakHash.vulnerability_type)
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_new_function", exc=e)

    if hasattr(wrapped, "__func__"):
        return wrapped.__func__(instance, *args, **kwargs)
    return wrapped(*args, **kwargs)


def wrapped_function(wrapped: Callable, evidence: str, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        if is_iast_request_enabled():
            if WeakHash.has_quota():
                WeakHash.report(
                    evidence_value=evidence,
                )
            # Reports Span Metrics
            increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SINK, WeakHash.vulnerability_type)
            # Report Telemetry Metrics
            _set_metric_iast_executed_sink(WeakHash.vulnerability_type)
    except Exception as e:
        iast_error("propagation::sink_point::Error in weak_hash.wrapped_function", exc=e)

    if hasattr(wrapped, "__func__"):
        return wrapped.__func__(instance, *args, **kwargs)
    return wrapped(*args, **kwargs)
