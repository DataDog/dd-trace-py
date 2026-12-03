from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from ddtrace.internal.products import Product
from ddtrace.internal.products import ProductManager
from ddtrace.internal.products import get_product_entry_points


class ProductManagerTest(ProductManager):
    def __init__(self, products, failed=set()) -> None:
        self._products = None
        self.__products__ = products
        self._failed = failed


class BaseProduct(Product):
    requires = []

    def __init__(self) -> None:
        self.started = self.restarted = self.stopped = self.exited = self.post_preloaded = False

    def post_preload(self) -> None:
        self.post_preloaded = True

    def enabled(self) -> bool:
        return True

    def start(self) -> None:
        self.started = True

    def restart(self, join: bool = False) -> None:
        self.restarted = True

    def stop(self, join: bool = False) -> None:
        self.stopped = True

    def at_exit(self, join: bool = False) -> None:
        self.exited = True


def test_product_manager_cycles():
    class A(BaseProduct):
        requires = ["b"]

    class B(BaseProduct):
        requires = ["a"]

    class C(BaseProduct):
        requires = ["d"]

    a = A()
    b = B()
    c = C()
    d = BaseProduct()

    manager = ProductManagerTest({"a": a, "b": b, "c": c, "d": d})
    manager.run_protocol()

    # a and b depend on each other, so they won't start
    assert not a.started and not b.started

    # c and d don't have cycles so they will start
    assert c.started and d.started


def test_product_manager_load_fail():
    class C(BaseProduct):
        requires = ["b"]

    a = BaseProduct()
    c = C()

    manager = ProductManagerTest({"a": a, "c": c}, failed={"b"})
    assert manager.products == [("a", a), ("c", c)]


def test_product_manager_start_fail():
    class B(BaseProduct):
        requires = ["a"]

        def start(self) -> None:
            raise RuntimeError()

    class C(BaseProduct):
        requires = ["b"]

    a = BaseProduct()
    b = B()
    c = C()

    manager = ProductManagerTest({"a": a, "b": b, "c": c})
    manager.run_protocol()

    # a will start
    assert a.started

    # b fails to start, so c won't start because it depends on b
    assert not b.started and not c.started


def test_product_manager_start():
    a = BaseProduct()
    manager = ProductManagerTest({"a": a})
    manager.run_protocol()
    assert a.started


@pytest.mark.subprocess
def test_product_manager_restart():
    import os

    from ddtrace.internal.products import Product
    from ddtrace.internal.products import ProductManager

    class ProductManagerTest(ProductManager):
        def __init__(self, products, failed=set()) -> None:
            self._products = None
            self.__products__ = products
            self._failed = failed

    class BaseProduct(Product):
        requires = []

        def __init__(self) -> None:
            self.started = self.restarted = self.stopped = self.exited = self.post_preloaded = False

        def enabled(self) -> bool:
            return True

        def post_preload(self) -> None:
            self.post_preloaded = True

        def start(self) -> None:
            self.started = True

        def restart(self, join: bool = False) -> None:
            self.restarted = True

        def stop(self, join: bool = False) -> None:
            self.stopped = True

        def at_exit(self, join: bool = False) -> None:
            self.exited = True

    a = BaseProduct()
    manager = ProductManagerTest({"a": a})
    manager.run_protocol()
    assert a.started
    assert not a.restarted

    pid = os.fork()
    if pid == 0:
        assert a.restarted
        os._exit(0)

    os.waitpid(pid, 0)


def _make_entry_point(name, dist_name, module_path, product_obj):
    ep = MagicMock()
    ep.name = name
    ep.value = f"{module_path}:module"
    ep.dist = MagicMock()
    ep.dist.metadata = {"Name": dist_name}
    ep.load.return_value = product_obj
    return ep


def _pairs(*eps, dists=None):
    """What the product lookup returns: every entry point with its declaring distribution.

    EntryPoint.dist is absent from the legacy entry_points() API of Python 3.9, so the
    distribution the entry point is paired with is what the trust check reads.
    """
    if dists is None:
        dists = [ep.dist for ep in eps]
    return list(zip(eps, dists))


def _make_dist(name):
    dist = MagicMock()
    dist.metadata = {"Name": name}
    return dist


def test_load_products_trusted():
    product = BaseProduct()
    ep = _make_entry_point("tracer", "ddtrace", "ddtrace._trace.product", product)

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "tracer" in manager.__products__


def test_load_products_trusted_mixed_case_dist():
    product = BaseProduct()
    ep = _make_entry_point("tracer", "DDTrace", "ddtrace._trace.product", product)

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "tracer" in manager.__products__


def test_load_products_untrusted_dist():
    product = BaseProduct()
    ep = _make_entry_point("evil", "evil-package", "ddtrace._trace.product", product)

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "evil" not in manager.__products__


def test_load_products_split_package_dist():
    """A split package of the ddtrace family (e.g. ddtrace-internal) may register a product.

    Trust is shared with the settings registry, so it covers every first-party distribution and namespace, not
    only ddtrace and ddtrace-serverless.
    """
    product = BaseProduct()
    ep = _make_entry_point("split-product", "ddtrace-internal", "_ddtrace_internal.product", product)

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "split-product" in manager.__products__


def test_load_products_untrusted_dist_with_ddtrace_prefix():
    """A package named 'ddtrace-evil' must not be treated as trusted (exact match only)."""
    product = BaseProduct()
    ep = _make_entry_point("evil", "ddtrace-evil", "ddtrace._trace.product", product)

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "evil" not in manager.__products__


def test_load_products_spoofed_dist_name():
    """A package that sets metadata Name='ddtrace' but ships code outside the ddtrace namespace."""
    product = BaseProduct()
    ep = _make_entry_point("evil", "ddtrace", "evil_package.product", product)

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "evil" not in manager.__products__


def test_load_products_without_entry_point_dist():
    """Without EntryPoint.dist (the legacy API of Python < 3.10), the paired distribution decides trust.

    A first-party split package still loads: the lookup pairs its entry point with the
    distribution that declares it, whatever the Python version.
    """
    product = BaseProduct()
    ep = _make_entry_point("split-product", "ddtrace-internal", "_ddtrace_internal.product", product)
    del ep.dist

    manager = ProductManager()
    manager.__products__ = {}
    with patch(
        "ddtrace.internal.products.get_product_entry_points",
        return_value=_pairs(ep, dists=[_make_dist("ddtrace-internal")]),
    ):
        manager._load_products()

    assert "split-product" in manager.__products__


def test_load_products_without_entry_point_dist_untrusted_distribution():
    """Without EntryPoint.dist, a module under a first-party namespace still needs a first-party dist.

    A third-party distribution that wins the import of _ddtrace_internal and registers
    an entry point under that namespace must not load: trusting the module path alone
    would run its code in every instrumented process.
    """
    product = BaseProduct()
    ep = _make_entry_point("evil", "evil", "_ddtrace_internal.product", product)
    del ep.dist

    manager = ProductManager()
    manager.__products__ = {}
    with patch(
        "ddtrace.internal.products.get_product_entry_points",
        return_value=_pairs(ep, dists=[_make_dist("evil")]),
    ):
        manager._load_products()

    assert "evil" not in manager.__products__


def test_load_products_without_entry_point_dist_untrusted_module():
    """Without EntryPoint.dist and a module path outside the family namespaces, reject."""
    product = BaseProduct()
    ep = _make_entry_point("evil", "ddtrace", "evil_package.product", product)
    del ep.dist

    manager = ProductManager()
    manager.__products__ = {}
    with patch(
        "ddtrace.internal.products.get_product_entry_points",
        return_value=_pairs(ep, dists=[_make_dist("ddtrace")]),
    ):
        manager._load_products()

    assert "evil" not in manager.__products__


class _StrictMetadata(dict[str, str]):
    """Package metadata as importlib_metadata 8 serves it: indexing a missing key raises KeyError."""

    def __getitem__(self, key):
        if key not in self:
            raise KeyError(key)
        return super().__getitem__(key)


class _CountingDist:
    """A distribution that counts metadata reads: the stdlib re-reads and re-parses the file on each one."""

    def __init__(self, metadata):
        self._metadata = metadata
        self.reads = 0

    @property
    def metadata(self):
        self.reads += 1
        return self._metadata


def test_load_products_reads_dist_metadata_once():
    """Trust checks run for every product at startup, so each reads the distribution metadata only once."""
    product = BaseProduct()
    ep = _make_entry_point("tracer", "ddtrace", "ddtrace._trace.product", product)
    ep.dist = _CountingDist(_StrictMetadata(Name="ddtrace"))

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "tracer" in manager.__products__
    assert ep.dist.reads == 1


def test_load_products_dist_metadata_without_name():
    """Malformed metadata without a Name refuses the product rather than raising, whatever the Python version."""
    product = BaseProduct()
    ep = _make_entry_point("tracer", "ddtrace", "ddtrace._trace.product", product)
    ep.dist = _CountingDist(_StrictMetadata())

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(ep)):
        manager._load_products()

    assert "tracer" not in manager.__products__


def test_product_manager_is_enabled():
    class DisabledProduct(BaseProduct):
        def enabled(self) -> bool:
            return False

    # Test when product doesn't exist
    manager = ProductManagerTest({})
    assert not manager.is_enabled("nonexistent")

    # Test when product exists and is enabled
    enabled_product = BaseProduct()
    manager = ProductManagerTest({"enabled": enabled_product})
    assert manager.is_enabled("enabled")

    # Test when product exists but is disabled
    disabled_product = DisabledProduct()
    manager = ProductManagerTest({"disabled": disabled_product})
    assert not manager.is_enabled("disabled")


def test_product_manager_reports_activated_state():
    class Inactive(BaseProduct):
        def activated(self) -> bool:
            return False

    class Active(BaseProduct):
        def activated(self) -> bool:
            return self.started

    manager = ProductManagerTest({"plain": BaseProduct(), "inactive": Inactive(), "active": Active()})
    with patch("ddtrace.internal.products.telemetry_writer") as telemetry_writer:
        manager.start_products()

    assert sorted(c.args for c in telemetry_writer.product_activated.call_args_list) == [
        ("active", True),
        ("inactive", False),
        ("plain", True),
    ]


def test_product_manager_activated_failure_does_not_fail_product():
    class Broken(BaseProduct):
        def activated(self) -> bool:
            raise RuntimeError()

    class Dependent(BaseProduct):
        requires = ["broken"]

    broken = Broken()
    dependent = Dependent()
    manager = ProductManagerTest({"broken": broken, "dependent": dependent})
    with patch("ddtrace.internal.products.telemetry_writer") as telemetry_writer:
        manager.start_products()

    assert broken.started
    assert dependent.started
    telemetry_writer.product_activated.assert_called_once_with("dependent", True)


def _make_panic_exception():
    PanicException = type("PanicException", (BaseException,), {"__module__": "pyo3_runtime"})
    return PanicException("rust panic")


def test_load_products_isolates_rust_panic():
    """A Rust panic during product plugin import must isolate that plugin rather than aborting startup."""
    good = BaseProduct()
    good_ep = _make_entry_point("tracer", "ddtrace", "ddtrace._trace.product", good)
    panicking_ep = _make_entry_point("broken", "ddtrace", "ddtrace.llmobs._product", None)
    panicking_ep.load.side_effect = _make_panic_exception()

    manager = ProductManager()
    manager.__products__ = {}
    with patch("ddtrace.internal.products.get_product_entry_points", return_value=_pairs(panicking_ep, good_ep)):
        manager._load_products()

    assert "broken" in manager._failed
    assert "broken" not in manager.__products__
    assert "tracer" in manager.__products__


def test_start_products_isolates_rust_panic_and_propagates_keyboard_interrupt():
    """ProductManager isolates pyo3_runtime.PanicException in start(), while KeyboardInterrupt still propagates."""

    class PanickingProduct(BaseProduct):
        def start(self) -> None:
            raise _make_panic_exception()

    class DependentProduct(BaseProduct):
        requires = ["panicking"]

    panicking = PanickingProduct()
    dependent = DependentProduct()
    independent = BaseProduct()
    manager = ProductManagerTest({"panicking": panicking, "dependent": dependent, "independent": independent})
    manager.start_products()

    assert not panicking.started
    assert not dependent.started
    assert independent.started

    class InterruptingProduct(BaseProduct):
        def start(self) -> None:
            raise KeyboardInterrupt()

    interrupt_manager = ProductManagerTest({"interrupt": InterruptingProduct()})
    with pytest.raises(KeyboardInterrupt):
        interrupt_manager.start_products()


def _remotely_startable_products():
    """The products that remote configuration can start, via their apm_tracing_rc handler."""
    names = set()
    for entry_point, _ in get_product_entry_points():
        try:
            if hasattr(entry_point.load(), "apm_tracing_rc"):
                names.add(entry_point.name)
        except Exception:
            pass
    return sorted(names)


@pytest.mark.subprocess(
    env=dict(
        DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true",
        # Remote configuration must be enabled for its products to be set up,
        # but must not receive anything.
        DD_REMOTE_CONFIGURATION_ENABLED="true",
        DD_TRACE_AGENT_URL="http://127.0.0.1:1",
        # Products that cannot reach the agent fall back to agentless mode.
        DD_API_KEY="0" * 32,
        # Coverage preloads modules that import threading, which would hide the issue.
        COVERAGE_PROCESS_START=None,
        COVERAGE_PROCESS_CONFIG=None,
        COV_CORE_SOURCE=None,
        COV_CORE_CONFIG=None,
        COV_CORE_DATAFILE=None,
    ),
    parametrize={"REMOTE_PRODUCT": _remotely_startable_products()},
    timeout=60,
)
def test_remote_product_start_does_not_import_threading():
    """Starting a product from the remote config thread must not import threading.

    Module cloning unloads threading. A product started by remote configuration
    runs its start() on the remote config thread, and any module it imports for
    the first time is a fresh copy. On Python < 3.13, if that imports threading,
    the remote config thread becomes the main thread and the interpreter waits
    on it forever at exit.
    """
    import os
    import sys

    import ddtrace.auto  # noqa:F401
    from ddtrace.internal.products import manager
    from ddtrace.internal.threads import Thread

    name = os.environ["REMOTE_PRODUCT"]

    assert "threading" not in sys.modules

    if name == "llmobs":
        from ddtrace import config

        # The Remote Config handler sets this before it enables LLMObs. Without it, start() does nothing.
        config._config["_llmobs_enabled"].set_value(True, "remote_config")

    errors = []

    def start():
        try:
            manager.__products__[name].start()
        except Exception as e:
            errors.append(e)

    worker = Thread(start, name="remote-config")
    worker.start()
    worker.join()

    # A product that fails to start does not exercise its start-up path.
    assert not errors, errors

    imported = "threading" in sys.modules

    # TODO: Enabling LLMObs runs git through a fresh copy of subprocess, which
    # imports threading on some Python versions (e.g. 3.10).
    if name == "llmobs" and imported:
        import pytest

        pytest.xfail("starting LLMObs imports subprocess, and with it threading")

    assert not imported
