from contextlib import contextmanager
import os
import sys
from unittest import mock

import pytest
from wrapt import FunctionWrapper

from ddtrace.appsec._iast._iast_request_context import get_iast_reporter
from ddtrace.appsec._iast._patch_modules import _testing_unpatch_iast
from ddtrace.appsec._iast.constants import DEFAULT_WEAK_HASH_ALGORITHMS
from ddtrace.appsec._iast.constants import VULN_INSECURE_HASHING_TYPE
from ddtrace.appsec._iast.taint_sinks import weak_hash
from ddtrace.appsec._iast.taint_sinks._base import VulnerabilityBase
from tests.appsec.iast.conftest import iast_context
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import builtin_digest
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import cryptography_finalize
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import cryptography_hash_one_shot
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import cryptography_ssh_fingerprint_md5
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import hashlib_new
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import hashlib_new_digest
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import parametrized_safe_weak_hash
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import parametrized_weak_hash
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import pycryptodome_digest
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import pycryptodome_hmac_md4
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import weak_hash_repeated_line
from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import weak_hash_three_lines
from tests.appsec.iast.iast_utils import get_line_and_hash
from tests.utils import override_env


WEAK_ALGOS_FIXTURES_PATH = "tests/appsec/iast/fixtures/taint_sinks/weak_algorithms.py"
WEAK_HASH_FIXTURES_PATH = "tests/appsec/iast/taint_sinks/test_weak_hash.py"


@pytest.fixture
def iast_context_md5_and_sha1_configured():
    yield from iast_context(dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS="MD5, SHA1"))


@pytest.fixture
def iast_context_only_md4():
    yield from iast_context(dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS="MD4"))


@pytest.fixture
def iast_context_only_md5():
    yield from iast_context(dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS="MD5"))


@pytest.fixture
def iast_context_only_sha1():
    yield from iast_context(dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS="SHA1"))


@pytest.fixture
def iast_context_contextmanager_deduplication_enabled():
    def iast_aux(deduplication_enabled=True, time_lapse=3600.0):
        from ddtrace.internal.security._deduplications import deduplication

        try:
            old_value = deduplication._time_lapse
            deduplication._time_lapse = time_lapse
            yield from iast_context(dict(DD_IAST_ENABLED="true"), deduplication=deduplication_enabled)
        finally:
            deduplication._time_lapse = old_value

    try:
        # Yield a context manager allowing to create several spans to test deduplication
        yield contextmanager(iast_aux)
    finally:
        # Reset the cache to avoid side effects in other tests
        VulnerabilityBase._prepare_report._reset_cache()


@pytest.mark.parametrize(
    "hash_func,method",
    [
        ("md5", "hexdigest"),
        ("md5", "digest"),
        ("sha1", "digest"),
        ("sha1", "hexdigest"),
    ],
)
def test_weak_hash_hashlib(iast_context_defaults, hash_func, method):
    parametrized_weak_hash(hash_func, method)

    line, hash_value = get_line_and_hash(
        "parametrized_weak_hash", VULN_INSECURE_HASHING_TYPE, filename=WEAK_ALGOS_FIXTURES_PATH
    )

    span_report = get_iast_reporter()
    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_ALGOS_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].location.line == line
    assert list(span_report.vulnerabilities)[0].evidence.value == hash_func
    assert list(span_report.vulnerabilities)[0].hash == hash_value


@pytest.mark.parametrize(
    "hash_func,method",
    [
        ("md5", "hexdigest"),
        ("md5", "digest"),
        ("sha1", "digest"),
        ("sha1", "hexdigest"),
    ],
)
@pytest.mark.parametrize(
    "usedforsecurity",
    [True, False],
)
def test_safe_weak_hash_hashlib(iast_context_defaults, hash_func, method, usedforsecurity):
    parametrized_safe_weak_hash(hash_func, method, usedforsecurity)

    span_report = get_iast_reporter()
    assert (span_report is None) is not usedforsecurity


@pytest.mark.parametrize(
    "hash_func,method,fake_line",
    [
        ("md5", "hexdigest", 0),
        ("md5", "hexdigest", -100),
        ("md5", "hexdigest", -1),
    ],
)
def test_ensure_line_reported_is_minus_one_for_edge_cases(iast_context_defaults, hash_func, method, fake_line):
    with mock.patch(
        "ddtrace.appsec._iast.taint_sinks._base.get_caller_frame_info",
        return_value=(WEAK_ALGOS_FIXTURES_PATH, fake_line, "", ""),
    ):
        parametrized_weak_hash(hash_func, method)

    _, hash_value = get_line_and_hash(
        "parametrized_weak_hash", VULN_INSECURE_HASHING_TYPE, filename=WEAK_ALGOS_FIXTURES_PATH, fixed_line=-1
    )

    span_report = get_iast_reporter()
    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_ALGOS_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].location.line == -1
    assert list(span_report.vulnerabilities)[0].evidence.value == hash_func
    assert list(span_report.vulnerabilities)[0].hash == hash_value


@pytest.mark.parametrize("hash_func", ["md5", "sha1"])
def test_weak_hash_hashlib_no_digest(iast_context_md5_and_sha1_configured, hash_func):
    import hashlib

    m = getattr(hashlib, hash_func)()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")

    span_report = get_iast_reporter()
    assert span_report is None


@pytest.mark.parametrize("hash_func,method", [("sha256", "digest"), ("sha256", "hexdigest")])
def test_weak_hash_secure_hash(iast_context_md5_and_sha1_configured, hash_func, method):
    import hashlib

    m = getattr(hashlib, hash_func)()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    getattr(m, method)()
    span_report = get_iast_reporter()
    assert span_report is None


def test_weak_hash_new(iast_context_defaults):
    hashlib_new()
    span_report = get_iast_reporter()

    line, hash_value = get_line_and_hash("hashlib_new", VULN_INSECURE_HASHING_TYPE, filename=WEAK_ALGOS_FIXTURES_PATH)
    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_ALGOS_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].location.line == line
    assert list(span_report.vulnerabilities)[0].evidence.value == "md5"
    assert list(span_report.vulnerabilities)[0].hash == hash_value


def test_weak_hash_md5_builtin_py3_unpatched(iast_context_md5_and_sha1_configured):
    _testing_unpatch_iast()
    import _md5

    m = _md5.md5()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert span_report is None


def test_weak_hash_md5_builtin_py3_md5_and_sha1_configured(iast_context_defaults):
    import _md5

    m = _md5.md5()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_HASH_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].evidence.value == "md5"


def test_weak_hash_md5_builtin_py3_only_md4_configured(iast_context_only_md4):
    import _md5

    m = _md5.md5()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert span_report is None


def test_weak_hash_md5_builtin_py3_only_md5_configured(iast_context_only_md5):
    import _md5

    m = _md5.md5()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_HASH_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].evidence.value == "md5"


def test_weak_hash_md5_builtin_py3_only_sha1_configured(iast_context_only_sha1):
    import _md5

    m = _md5.md5()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert span_report is None


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="pycryptodome is not compatible with Python 3.14")
def test_weak_hash_pycryptodome_hashes_md5(iast_context_defaults):
    from Crypto.Hash import MD5

    m = MD5.new()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()
    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_HASH_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].evidence.value == "md5"


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="pycryptodome is not compatible with Python 3.14")
def test_weak_hash_pycryptodome_hashes_sha1_defaults(iast_context_defaults):
    from Crypto.Hash import SHA1

    m = SHA1.new()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_HASH_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].evidence.value == "sha1"


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="pycryptodome is not compatible with Python 3.14")
def test_weak_hash_pycryptodome_hashes_sha1_only_md5_configured(iast_context_only_md5):
    from Crypto.Hash import SHA1

    m = SHA1.new()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert span_report is None


@pytest.mark.skipif(sys.version_info >= (3, 14), reason="pycryptodome is not compatible with Python 3.14")
def test_weak_hash_pycryptodome_hashes_sha1_only_sha1_configured(iast_context_only_sha1):
    from Crypto.Hash import SHA1

    m = SHA1.new()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    m.digest()
    span_report = get_iast_reporter()

    assert list(span_report.vulnerabilities)[0].type == VULN_INSECURE_HASHING_TYPE
    assert list(span_report.vulnerabilities)[0].location.path == WEAK_HASH_FIXTURES_PATH
    assert list(span_report.vulnerabilities)[0].evidence.value == "sha1"


def test_weak_check_repeated(iast_context_defaults):
    import hashlib

    m = hashlib.new("md5")
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    num_vulnerabilities = 10
    for _ in range(0, num_vulnerabilities):
        m.digest()

    span_report = get_iast_reporter()

    assert len(span_report.vulnerabilities) == 1


@pytest.mark.skipif(sys.version_info > (3, 10, 0), reason="hmac has a weak hash vulnerability until Python 3.10")
def test_weak_hash_check_hmac(iast_context_defaults):
    import hashlib
    import hmac

    mac = hmac.new(b"test", digestmod=hashlib.md5)
    mac.digest()
    span_report = get_iast_reporter()
    assert len(span_report.vulnerabilities) == 1


def test_weak_check_hmac_secure(iast_context_defaults):
    import hashlib
    import hmac

    mac = hmac.new(b"test", digestmod=hashlib.sha256)
    mac.digest()
    span_report = get_iast_reporter()
    assert span_report is None


@pytest.mark.parametrize("deduplication_enabled", (False, True))
def test_weak_hash_deduplication_expired_cache(
    iast_context_contextmanager_deduplication_enabled, deduplication_enabled
):
    """
    Test deduplication enabled/disabled over several spans
    Test expired/non expired cache with different time_lapse
    """
    import hashlib
    import time

    time_lapse = 0.01
    for i in range(3):
        with iast_context_contextmanager_deduplication_enabled(deduplication_enabled, time_lapse):
            time.sleep(0.5)
            m = hashlib.new("md5")
            m.update(b"Nobody inspects" * i)
            m.digest()

            span_report = get_iast_reporter()
            assert span_report is not None, f"Failed at iteration {i}. span_report {span_report}"
            assert len(span_report.vulnerabilities) == 1, f"Failed at iteration {i}"


@pytest.mark.parametrize("deduplication_enabled", (False, True))
def test_weak_hash_deduplication_cache(iast_context_contextmanager_deduplication_enabled, deduplication_enabled):
    """
    Test deduplication enabled/disabled over several spans
    Test expired/non expired cache with different time_lapse
    """
    import hashlib
    import time

    time_lapse = 3600.0
    for i in range(10):
        with iast_context_contextmanager_deduplication_enabled(deduplication_enabled, time_lapse):
            time.sleep(0.2)
            m = hashlib.new("md5")
            m.update(b"Nobody inspects" * i)
            m.digest()

            span_report = get_iast_reporter()
            if i > 0 and deduplication_enabled:
                assert span_report is None, f"Failed at iteration {i}"
            else:
                assert span_report is not None, f"Failed at iteration {i}. span_report {span_report}"
                assert len(span_report.vulnerabilities) == 1, f"Failed at iteration {i}"


def test_weak_hash_symbol_db_not_reported(iast_context_defaults):
    """Regression test for APPSEC-68795.

    ``ddtrace`` computes a git-blob sha1 of module source files in
    ``symbol_db/symbols.py`` for identification purposes (not for security).
    IAST must not report this internal, non-security use of sha1 as a weak
    hash vulnerability (false positive on ddtrace's own code).
    """
    from pathlib import Path

    from ddtrace.internal.module import origin
    from ddtrace.internal.symbol_db.symbols import Scope
    from ddtrace.internal.symbol_db.symbols import ScopeData
    import tests.appsec.iast.fixtures.taint_sinks.weak_algorithms as module_to_hash

    module_origin = origin(module_to_hash)
    Scope._get_from(module_to_hash, ScopeData(origin=Path(str(module_origin)), seen=set()))

    span_report = get_iast_reporter()
    assert span_report is None


def test_weak_hash_symbol_db_resolves_sha1_at_call_time(iast_context_defaults):
    """Regression test for APPSEC-68795 (import-ordering variant).

    When Symbol Database is enabled at startup, ``symbol_db/symbols.py`` is
    imported before ``patch_iast()`` runs. A module-level ``from hashlib import
    sha1`` would freeze a stale, unwrapped reference, so ``sha1(usedforsecurity
    =False)`` would bypass IAST's wrapped constructor and the object would never
    be tracked as safe. ``symbols`` must resolve ``hashlib.sha1`` at call time so
    the call always goes through whatever constructor is currently installed.
    """
    import hashlib
    from pathlib import Path

    from ddtrace.internal.module import origin
    from ddtrace.internal.symbol_db.symbols import Scope
    from ddtrace.internal.symbol_db.symbols import ScopeData
    import tests.appsec.iast.fixtures.taint_sinks.weak_algorithms as module_to_hash

    # Rebind hashlib.sha1 *after* symbols has been imported. If symbols captured
    # the constructor at import time this spy is never seen; call-time resolution
    # routes through it.
    original_sha1 = hashlib.sha1
    called = []

    def spy_sha1(*args, **kwargs):
        called.append(kwargs)
        return original_sha1(*args, **kwargs)

    module_origin = origin(module_to_hash)
    with mock.patch("hashlib.sha1", side_effect=spy_sha1):
        Scope._get_from(module_to_hash, ScopeData(origin=Path(str(module_origin)), seen=set()))

    assert called, "symbol_db must resolve hashlib.sha1 at call time, not via a frozen import binding"
    assert called[0].get("usedforsecurity") is False


def test_parametrized_weak_hash_no_exception():
    """Verify that parametrized_weak_hash doesn't raise any exceptions."""
    try:
        parametrized_weak_hash("md5", "hexdigest")
    except Exception as e:
        pytest.fail(f"parametrized_weak_hash raised an exception: {e}")


@mock.patch("ddtrace.appsec._iast.taint_sinks.weak_hash.is_iast_request_enabled")
@mock.patch("ddtrace.appsec._iast.taint_sinks.weak_hash.increment_iast_span_metric")
def test_weak_hash_out_of_context(mock_is_iast_request_enabled, mock_increment_iast_span_metric, iast_context_defaults):
    mock_is_iast_request_enabled.return_value = True
    mock_increment_iast_span_metric.side_effect = Exception(
        "increment_iast_span_metric should not be called in this test"
    )
    try:
        parametrized_weak_hash("md5", "hexdigest")
    except Exception as e:
        pytest.fail(f"parametrized_weak_hash raised an exception: {e}")


ALL_WEAK_HASH_ALGORITHMS = "md2,md4,md5,sha1,ripemd128,ripemd160,sha224,sha256,sha512_224,sha512_256,sha3_224,sha3_256"
DEFAULT_IDENTITIES = ("md2", "md4", "md5", "sha1")
OPT_IN_IDENTITIES = ("ripemd160", "sha224", "sha256", "sha512_224", "sha512_256", "sha3_224", "sha3_256")
SHA2_BUILTIN_MODULE = "_sha2" if sys.version_info >= (3, 12) else "_sha256"
OPENSSL_LEGACY_CONF = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures", "taint_sinks", "openssl_legacy.cnf"
)

# What each backend implements. Environment limits (OpenSSL providers, missing packages) skip at run time.
HASHLIB_NEW_IDENTITIES = (
    "md4",
    "md5",
    "sha1",
    "ripemd160",
    "sha224",
    "sha256",
    "sha512_224",
    "sha512_256",
    "sha3_224",
    "sha3_256",
)
HASHLIB_CONSTRUCTORS = ("md5", "sha1", "sha224", "sha256", "sha3_224", "sha3_256")
BUILTIN_CONSTRUCTORS = {
    "md5": ("_md5", "md5"),
    "sha1": ("_sha1", "sha1"),
    "sha224": (SHA2_BUILTIN_MODULE, "sha224"),
    "sha256": (SHA2_BUILTIN_MODULE, "sha256"),
    "sha3_224": ("_sha3", "sha3_224"),
    "sha3_256": ("_sha3", "sha3_256"),
}
PYCRYPTODOME_MODULES = {
    "md2": ("Crypto.Hash.MD2", {}),
    "md4": ("Crypto.Hash.MD4", {}),
    "md5": ("Crypto.Hash.MD5", {}),
    "sha1": ("Crypto.Hash.SHA1", {}),
    "sha224": ("Crypto.Hash.SHA224", {}),
    "sha256": ("Crypto.Hash.SHA256", {}),
    "sha512_224": ("Crypto.Hash.SHA512", {"truncate": "224"}),
    "sha512_256": ("Crypto.Hash.SHA512", {"truncate": "256"}),
    "sha3_224": ("Crypto.Hash.SHA3_224", {}),
    "sha3_256": ("Crypto.Hash.SHA3_256", {}),
    "ripemd160": ("Crypto.Hash.RIPEMD160", {}),
}
CRYPTOGRAPHY_CLASSES = {
    "md5": "MD5",
    "sha1": "SHA1",
    "sha224": "SHA224",
    "sha256": "SHA256",
    "sha512_224": "SHA512_224",
    "sha512_256": "SHA512_256",
    "sha3_224": "SHA3_224",
    "sha3_256": "SHA3_256",
}
IMPLEMENTED_IDENTITIES = {
    "hashlib_new": HASHLIB_NEW_IDENTITIES,
    "hashlib_constructor": HASHLIB_CONSTRUCTORS,
    "builtin": tuple(BUILTIN_CONSTRUCTORS),
    "pycryptodome": tuple(PYCRYPTODOME_MODULES),
    "cryptography_finalize": tuple(CRYPTOGRAPHY_CLASSES),
    "cryptography_hash": tuple(CRYPTOGRAPHY_CLASSES),
}


def _implemented(identities):
    return [
        (backend, identity)
        for backend, implemented in IMPLEMENTED_IDENTITIES.items()
        for identity in identities
        if identity in implemented
    ]


def _hashlib_provides(name):
    import hashlib

    try:
        hashlib.new(name, usedforsecurity=False)
    except ValueError:
        return False
    return True


def _pycryptodome_installed():
    try:
        import Crypto.Hash  # noqa: F401
    except ImportError:
        return False
    return True


def _cryptography_has_hash_one_shot():
    from cryptography.hazmat.primitives import hashes

    return hasattr(hashes.Hash, "hash")


def _backend_available(backend, identity):
    if backend == "hashlib_new":
        return _hashlib_provides(identity)
    if backend == "pycryptodome":
        return _pycryptodome_installed()
    if backend == "cryptography_hash":
        return _cryptography_has_hash_one_shot()
    return True


def _digest_with(backend, identity, method="digest"):
    """Compute a digest of identity with backend and return the label of the fixture line that computes it."""
    if not _backend_available(backend, identity):
        pytest.skip("%s cannot compute %s in this environment" % (backend, identity))
    if backend == "hashlib_new":
        hashlib_new_digest(identity, method)
        return "hashlib_new_digest"
    if backend == "hashlib_constructor":
        parametrized_weak_hash(identity, method)
        return "parametrized_weak_hash"
    if backend == "builtin":
        builtin_digest(*BUILTIN_CONSTRUCTORS[identity], method)
        return "builtin_digest"
    if backend == "pycryptodome":
        module, new_kwargs = PYCRYPTODOME_MODULES[identity]
        pycryptodome_digest(module, method, **new_kwargs)
        return "pycryptodome_digest"
    if backend == "cryptography_finalize":
        cryptography_finalize(CRYPTOGRAPHY_CLASSES[identity])
        return "cryptography_finalize"
    cryptography_hash_one_shot(CRYPTOGRAPHY_CLASSES[identity])
    return "cryptography_hash_one_shot"


def _weak_hash_vulnerabilities():
    span_report = get_iast_reporter()
    if span_report is None:
        return []
    return [
        vulnerability
        for vulnerability in span_report.vulnerabilities
        if vulnerability.type == VULN_INSECURE_HASHING_TYPE
    ]


def _assert_weak_hash_reported(evidence, label):
    line, hash_value = get_line_and_hash(label, VULN_INSECURE_HASHING_TYPE, filename=WEAK_ALGOS_FIXTURES_PATH)
    vulnerabilities = _weak_hash_vulnerabilities()
    assert len(vulnerabilities) == 1, vulnerabilities
    assert vulnerabilities[0].evidence.value == evidence
    assert vulnerabilities[0].location.path == WEAK_ALGOS_FIXTURES_PATH
    assert vulnerabilities[0].location.line == line
    assert vulnerabilities[0].hash == hash_value


def _assert_no_weak_hash_reported():
    vulnerabilities = _weak_hash_vulnerabilities()
    assert vulnerabilities == [], [(v.evidence.value, v.location.line) for v in vulnerabilities]


@pytest.fixture
def iast_context_weak_hash_algorithms(request):
    yield from iast_context(dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS=request.param))


@pytest.fixture
def iast_context_all_weak_hash_algorithms():
    yield from iast_context(dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS=ALL_WEAK_HASH_ALGORITHMS))


def test_weak_hash_default_algorithms():
    assert DEFAULT_WEAK_HASH_ALGORITHMS == {"md2", "md4", "md5", "sha1"}
    with mock.patch.dict(os.environ):
        os.environ.pop("DD_IAST_WEAK_HASH_ALGORITHMS", None)
        assert weak_hash.get_weak_hash_algorithms() == {"md2", "md4", "md5", "sha1"}


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("SHA", {"sha1"}),
        ("SHA1", {"sha1"}),
        (" Sha-1 ", {"sha1"}),
        ("SHA224", {"sha224"}),
        ("sha-224", {"sha224"}),
        ("SHA256", {"sha256"}),
        ("Sha-256", {"sha256"}),
        ("SHA-512/224", {"sha512_224"}),
        ("sha512-224", {"sha512_224"}),
        ("SHA512_224", {"sha512_224"}),
        ("sha-512/256", {"sha512_256"}),
        ("SHA512-256", {"sha512_256"}),
        ("sha512_256", {"sha512_256"}),
        ("SHA3-224", {"sha3_224"}),
        ("sha3_224", {"sha3_224"}),
        ("sha3-256", {"sha3_256"}),
        ("SHA3_256", {"sha3_256"}),
        ("RIPEMD160", {"ripemd160"}),
        ("ripemd-160", {"ripemd160"}),
        ("RMD160", {"ripemd160"}),
        ("Ripemd", {"ripemd160"}),
        ("RIPEMD128", {"ripemd128"}),
        ("ripemd-128", {"ripemd128"}),
        ("MD2", {"md2"}),
        ("MD4", {"md4"}),
        ("Md5", {"md5"}),
        ("MD5, SHA1", {"md5", "sha1"}),
        (" SHA-512/224 ,sha-1,  RMD160 ", {"sha512_224", "sha1", "ripemd160"}),
        ("NOTexist", {"notexist"}),
        ("", {"md2", "md4", "md5", "sha1"}),
    ],
)
def test_weak_hash_algorithms_configuration(configured, expected):
    with override_env(dict(DD_IAST_WEAK_HASH_ALGORITHMS=configured)):
        assert weak_hash.get_weak_hash_algorithms() == expected


@pytest.mark.parametrize("backend,identity", _implemented(DEFAULT_IDENTITIES))
def test_weak_hash_default_identities_reported(iast_context_defaults, backend, identity):
    label = _digest_with(backend, identity)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("backend,identity", _implemented(OPT_IN_IDENTITIES))
def test_weak_hash_opt_in_identities_not_reported_by_default(iast_context_defaults, backend, identity):
    _digest_with(backend, identity)
    _assert_no_weak_hash_reported()


@pytest.mark.subprocess(env=dict(DD_IAST_ENABLED="true", OPENSSL_CONF=OPENSSL_LEGACY_CONF), err=None)
def test_weak_hash_hashlib_md4_with_openssl_legacy_provider():
    import hashlib

    import pytest

    try:
        hashlib.new("md4")
    except ValueError:
        pytest.skip("OpenSSL has no legacy provider for md4")

    from ddtrace.appsec._iast._iast_request_context import get_iast_reporter
    from ddtrace.appsec._iast.constants import VULN_INSECURE_HASHING_TYPE
    from tests.appsec.iast.conftest import iast_context
    from tests.appsec.iast.fixtures.taint_sinks.weak_algorithms import hashlib_new_digest
    from tests.appsec.iast.iast_utils import get_line_and_hash

    fixtures_path = "tests/appsec/iast/fixtures/taint_sinks/weak_algorithms.py"
    context = iast_context(dict(DD_IAST_ENABLED="true"))
    next(context)
    try:
        hashlib_new_digest("md4", "hexdigest")
        span_report = get_iast_reporter()
        vulnerabilities = list(span_report.vulnerabilities) if span_report else []
    finally:
        context.close()

    line, hash_value = get_line_and_hash("hashlib_new_digest", VULN_INSECURE_HASHING_TYPE, filename=fixtures_path)
    assert len(vulnerabilities) == 1, vulnerabilities
    assert vulnerabilities[0].type == VULN_INSECURE_HASHING_TYPE
    assert vulnerabilities[0].evidence.value == "md4"
    assert vulnerabilities[0].location.path == fixtures_path
    assert vulnerabilities[0].location.line == line
    assert vulnerabilities[0].hash == hash_value


@pytest.mark.parametrize("identity", HASHLIB_NEW_IDENTITIES)
@pytest.mark.parametrize("method", ["digest", "hexdigest"])
def test_weak_hash_configured_hashlib_new(iast_context_all_weak_hash_algorithms, identity, method):
    label = _digest_with("hashlib_new", identity, method)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("identity", HASHLIB_CONSTRUCTORS)
@pytest.mark.parametrize("method", ["digest", "hexdigest"])
def test_weak_hash_configured_hashlib_constructor(iast_context_all_weak_hash_algorithms, identity, method):
    label = _digest_with("hashlib_constructor", identity, method)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("identity", sorted(BUILTIN_CONSTRUCTORS))
@pytest.mark.parametrize("method", ["digest", "hexdigest"])
def test_weak_hash_configured_builtin_type(iast_context_all_weak_hash_algorithms, identity, method):
    label = _digest_with("builtin", identity, method)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("identity", sorted(PYCRYPTODOME_MODULES))
@pytest.mark.parametrize("method", ["digest", "hexdigest"])
def test_weak_hash_configured_pycryptodome(iast_context_all_weak_hash_algorithms, identity, method):
    label = _digest_with("pycryptodome", identity, method)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("method", ["digest", "hexdigest"])
def test_weak_hash_configured_pycryptodome_sha512_not_reported(iast_context_all_weak_hash_algorithms, method):
    pytest.importorskip("Crypto.Hash")
    pycryptodome_digest("Crypto.Hash.SHA512", method)
    _assert_no_weak_hash_reported()


@pytest.mark.parametrize("identity", sorted(CRYPTOGRAPHY_CLASSES))
def test_weak_hash_configured_cryptography_finalize(iast_context_all_weak_hash_algorithms, identity):
    label = _digest_with("cryptography_finalize", identity)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("identity", sorted(CRYPTOGRAPHY_CLASSES))
def test_weak_hash_configured_cryptography_hash(iast_context_all_weak_hash_algorithms, identity):
    label = _digest_with("cryptography_hash", identity)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("algorithm_class", ["SHA384", "SHA512"])
def test_weak_hash_configured_cryptography_other_algorithms_not_reported(
    iast_context_all_weak_hash_algorithms, algorithm_class
):
    cryptography_finalize(algorithm_class)
    if _cryptography_has_hash_one_shot():
        cryptography_hash_one_shot(algorithm_class)
    _assert_no_weak_hash_reported()


@pytest.mark.parametrize(
    "iast_context_weak_hash_algorithms,identity",
    [(" SHA-512/224 ", "sha512_224"), ("sha-1", "sha1")],
    indirect=["iast_context_weak_hash_algorithms"],
    ids=["sha512_224_alias", "sha1_alias"],
)
@pytest.mark.parametrize("backend", ["hashlib_new", "pycryptodome", "cryptography_finalize"])
def test_weak_hash_alias_configured(iast_context_weak_hash_algorithms, identity, backend):
    label = _digest_with(backend, identity)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("iast_context_weak_hash_algorithms", ["SHA256"], indirect=True)
@pytest.mark.parametrize("backend,identity", _implemented(DEFAULT_IDENTITIES))
def test_weak_hash_configured_list_replaces_defaults(iast_context_weak_hash_algorithms, backend, identity):
    _digest_with(backend, identity)
    _assert_no_weak_hash_reported()


@pytest.mark.parametrize("iast_context_weak_hash_algorithms", ["SHA256"], indirect=True)
@pytest.mark.parametrize("backend,identity", _implemented(["sha256"]))
def test_weak_hash_configured_list_reports_its_names(iast_context_weak_hash_algorithms, backend, identity):
    label = _digest_with(backend, identity)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("iast_context_weak_hash_algorithms", ["NOTexist"], indirect=True)
@pytest.mark.parametrize("backend,identity", _implemented(DEFAULT_IDENTITIES + ("sha256",)))
def test_weak_hash_unknown_name_reports_nothing(iast_context_weak_hash_algorithms, backend, identity):
    _digest_with(backend, identity)
    _assert_no_weak_hash_reported()


@pytest.mark.parametrize("iast_context_weak_hash_algorithms", [""], indirect=True)
@pytest.mark.parametrize("backend,identity", [("cryptography_finalize", "md5"), ("pycryptodome", "md2")])
def test_weak_hash_empty_value_uses_defaults(iast_context_weak_hash_algorithms, backend, identity):
    label = _digest_with(backend, identity)
    _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("identity", HASHLIB_CONSTRUCTORS)
@pytest.mark.parametrize("usedforsecurity", [False, True, None])
def test_weak_hash_usedforsecurity_hashlib_constructor(
    iast_context_all_weak_hash_algorithms, identity, usedforsecurity
):
    if usedforsecurity is None:
        parametrized_weak_hash(identity, "digest")
        label = "parametrized_weak_hash"
    else:
        parametrized_safe_weak_hash(identity, "digest", usedforsecurity)
        label = "parametrized_safe_weak_hash"

    if usedforsecurity is False:
        _assert_no_weak_hash_reported()
    else:
        _assert_weak_hash_reported(identity, label)


@pytest.mark.parametrize("identity", HASHLIB_NEW_IDENTITIES)
@pytest.mark.parametrize("usedforsecurity", [False, True, None])
def test_weak_hash_usedforsecurity_hashlib_new(iast_context_all_weak_hash_algorithms, identity, usedforsecurity):
    if not _hashlib_provides(identity):
        pytest.skip("OpenSSL does not provide %s" % identity)
    hashlib_new_digest(identity, "hexdigest", usedforsecurity)

    if usedforsecurity is False:
        _assert_no_weak_hash_reported()
    else:
        _assert_weak_hash_reported(identity, "hashlib_new_digest")


def test_weak_hash_usedforsecurity_builtin_fallback(iast_context_defaults):
    """A builtin object that a hashlib constructor created with usedforsecurity=False is not reported."""
    import _md5

    # Keep both objects alive: the tracking is keyed by id(), which a collected object can hand over.
    safe = weak_hash.wrapped_init_function(_md5.md5, None, (), {"usedforsecurity": False})
    safe.digest()
    _assert_no_weak_hash_reported()

    unsafe = _md5.md5()
    unsafe.digest()
    vulnerabilities = _weak_hash_vulnerabilities()
    assert [vulnerability.evidence.value for vulnerability in vulnerabilities] == ["md5"]
    assert vulnerabilities[0].location.path == WEAK_HASH_FIXTURES_PATH


def test_weak_hash_usedforsecurity_tracking_keeps_only_safe_objects(iast_context_defaults):
    """Only usedforsecurity=False objects are tracked, and a freed one never lends its id to a new object."""
    import gc
    import hashlib

    from ddtrace.appsec._iast._iast_request_context_base import get_hash_object_tracking
    from ddtrace.appsec._iast._iast_request_context_base import get_hash_object_tracking_len

    weak_hash.wrapped_init_function(hashlib.md5, None, (), {"usedforsecurity": False})
    gc.collect()
    assert get_hash_object_tracking_len() == 1

    unsafe = [weak_hash.wrapped_init_function(hashlib.md5, None, (), {}) for _ in range(100)]
    assert get_hash_object_tracking_len() == 1
    assert not any(get_hash_object_tracking(obj) for obj in unsafe)


def test_weak_hash_cryptography_digest_inside_library(iast_context_defaults):
    """An MD5 digest that cryptography computes internally is reported at the application line that called it."""
    cryptography_ssh_fingerprint_md5()
    _assert_weak_hash_reported("md5", "cryptography_ssh_fingerprint_md5")


def test_weak_hash_pycryptodome_digest_inside_library(iast_context_defaults):
    pytest.importorskip("Crypto.Hash")
    pycryptodome_hmac_md4()
    _assert_weak_hash_reported("md4", "pycryptodome_hmac_md4")


def test_weak_hash_new_hooks_quota(iast_context_2_vulnerabilities_per_requests):
    weak_hash_three_lines()

    vulnerabilities = _weak_hash_vulnerabilities()
    expected_lines = {
        get_line_and_hash(label, VULN_INSECURE_HASHING_TYPE, filename=WEAK_ALGOS_FIXTURES_PATH)[0]
        for label in ("weak_hash_line_one", "weak_hash_line_two")
    }
    assert {vulnerability.location.line for vulnerability in vulnerabilities} == expected_lines


def test_weak_hash_new_hooks_deduplication(iast_context_contextmanager_deduplication_enabled):
    for i in range(2):
        with iast_context_contextmanager_deduplication_enabled(True, 3600.0):
            weak_hash_repeated_line(10)
            if i == 0:
                _assert_weak_hash_reported("md5", "weak_hash_repeated_line")
            else:
                _assert_no_weak_hash_reported()


def _new_hook_digests():
    """Return one call per new hook kind that can run in this environment."""
    calls = [
        lambda: builtin_digest(SHA2_BUILTIN_MODULE, "sha256", "hexdigest"),
        lambda: hashlib_new_digest("sha3_256", "digest"),
        lambda: cryptography_finalize("MD5"),
        lambda: cryptography_finalize("SHA512_224"),
    ]
    if _cryptography_has_hash_one_shot():
        calls.append(lambda: cryptography_hash_one_shot("SHA1"))
    if _pycryptodome_installed():
        calls.append(lambda: pycryptodome_digest("Crypto.Hash.MD2", "hexdigest"))
        calls.append(lambda: pycryptodome_digest("Crypto.Hash.SHA512", "digest", truncate="256"))
    return calls


def test_weak_hash_new_hooks_outside_request(iast_context_all_weak_hash_algorithms):
    with (
        mock.patch("ddtrace.appsec._iast.taint_sinks.weak_hash.is_iast_request_enabled", return_value=False),
        mock.patch.object(weak_hash.WeakHash, "report") as report,
    ):
        for call in _new_hook_digests():
            call()

    report.assert_not_called()
    _assert_no_weak_hash_reported()


def test_weak_hash_new_hooks_contain_report_errors(iast_context_all_weak_hash_algorithms):
    calls = _new_hook_digests()
    with mock.patch("ddtrace.appsec._iast.taint_sinks.weak_hash.is_iast_request_enabled", return_value=False):
        expected = [call() for call in calls]

    with mock.patch.object(weak_hash.WeakHash, "report", side_effect=Exception("report failed")) as report:
        assert [call() for call in calls] == expected

    assert report.call_count == len(calls)


def test_weak_hash_configuration_read_once_per_patch(iast_context_defaults):
    with mock.patch.object(
        weak_hash, "get_weak_hash_algorithms", side_effect=AssertionError("read per digest")
    ) as read:
        parametrized_weak_hash("md5", "digest")
        builtin_digest("_sha1", "sha1", "digest")
        cryptography_finalize("MD5")

    read.assert_not_called()
    assert sorted(v.evidence.value for v in _weak_hash_vulnerabilities()) == ["md5", "md5", "sha1"]


def test_weak_hash_opt_in_hooks_installed_only_when_configured(iast_context_defaults):
    import hashlib
    import importlib

    from cryptography.hazmat.primitives import hashes

    sha2 = importlib.import_module(SHA2_BUILTIN_MODULE)
    assert not isinstance(vars(hashlib)["sha256"], FunctionWrapper)
    assert not isinstance(vars(sha2.SHA256Type)["digest"], FunctionWrapper)
    assert isinstance(vars(importlib.import_module("_md5").MD5Type)["digest"], FunctionWrapper)
    assert isinstance(vars(hashes.Hash)["finalize"], FunctionWrapper)
    if _pycryptodome_installed():
        from Crypto.Hash import MD2
        from Crypto.Hash import SHA256

        assert isinstance(vars(MD2.MD2Hash)["digest"], FunctionWrapper)
        assert not isinstance(vars(SHA256.SHA256Hash)["digest"], FunctionWrapper)


@pytest.mark.subprocess(
    env=dict(DD_IAST_ENABLED="false", DD_IAST_WEAK_HASH_ALGORITHMS=ALL_WEAK_HASH_ALGORITHMS), err=None
)
def test_weak_hash_iast_disabled_installs_no_hooks():
    import _hashlib
    import hashlib

    from cryptography.hazmat.primitives import hashes
    from wrapt import FunctionWrapper

    from ddtrace.appsec._iast.taint_sinks import weak_hash

    weak_hash.patch()

    targets = [(hashlib, "sha256"), (_hashlib.HASH, "digest"), (hashes.Hash, "finalize")]
    try:
        from Crypto.Hash import MD2
        from Crypto.Hash import SHA512
    except ImportError:
        pass
    else:
        targets.extend([(MD2.MD2Hash, "digest"), (SHA512.SHA512Hash, "digest")])
    assert [target for target in targets if isinstance(vars(target[0])[target[1]], FunctionWrapper)] == []


@pytest.mark.subprocess(
    env=dict(DD_IAST_ENABLED="true", DD_IAST_WEAK_HASH_ALGORITHMS=ALL_WEAK_HASH_ALGORITHMS), err=None
)
def test_weak_hash_unpatch_removes_new_hooks():
    import importlib

    from wrapt import FunctionWrapper

    from ddtrace.appsec._iast._patch_modules import _testing_unpatch_iast
    from ddtrace.appsec._iast.taint_sinks import weak_hash
    from tests.utils import override_global_config

    def new_hook_targets():
        import _hashlib
        import hashlib

        from cryptography.hazmat.primitives import hashes

        targets = [(_hashlib.HASH, "digest"), (_hashlib.HASH, "hexdigest"), (hashes.Hash, "finalize")]
        targets.extend((hashlib, identity) for identity in weak_hash._HASHLIB_OPT_IN_CONSTRUCTORS)
        for _, module, type_name in weak_hash._BUILTIN_DIGEST_TARGETS:
            builtin_type = getattr(importlib.import_module(module), type_name)
            targets.extend([(builtin_type, "digest"), (builtin_type, "hexdigest")])
        if hasattr(hashes.Hash, "hash"):
            targets.append((hashes.Hash, "hash"))
        try:
            import Crypto.Hash  # noqa: F401
        except ImportError:
            pass
        else:
            for _, module, class_name in weak_hash._PYCRYPTODOME_DIGEST_TARGETS:
                targets.append((getattr(importlib.import_module(module), class_name), "digest"))
        return targets

    def unwrapped_targets():
        return [target for target in new_hook_targets() if not isinstance(vars(target[0])[target[1]], FunctionWrapper)]

    def wrapped_targets():
        return [target for target in new_hook_targets() if isinstance(vars(target[0])[target[1]], FunctionWrapper)]

    with override_global_config(dict(_iast_enabled=True, _iast_is_testing=True)):
        weak_hash.patch()
        assert unwrapped_targets() == []
        weak_hash.unpatch_iast()
        assert wrapped_targets() == []
        weak_hash.patch()
        assert unwrapped_targets() == []
        _testing_unpatch_iast()
        assert wrapped_targets() == []


def test_weak_hash_call_semantics_unchanged(iast_context_all_weak_hash_algorithms):
    import hashlib
    import hmac

    from cryptography.exceptions import AlreadyFinalized
    from cryptography.hazmat.primitives import hashes

    if "md2" not in hashlib.algorithms_available:
        with pytest.raises(ValueError):
            hashlib.new("md2")

    context = hashes.Hash(hashes.MD5())
    context.finalize()
    with pytest.raises(AlreadyFinalized):
        context.finalize()

    message = b"Nobody inspects the spammish repetition"
    assert hmac.new(b"12345678", message, hashlib.sha256).digest() == hmac.new(b"12345678", message, "sha256").digest()
