import sys

import pytest


# DEV: kept apart from test_module.py, whose type check follows an import of a deliberately broken test fixture.
pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 10), reason="zipimporter has no exec_module before Python 3.10, so get_code is not wrapped"
)


@pytest.mark.subprocess
def test_module_watchdog_transform_sees_each_module_of_a_shared_loader():
    # Modules imported from the same zip file share one zipimporter, whose get_code is wrapped to run the
    # transformers: each import must be transformed with its own module, not the first one imported.
    import os
    import sys
    import tempfile
    import zipfile

    from ddtrace.internal.module import ModuleWatchdog

    seen = []

    class Recorder(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                seen.append(module.__name__)
            return code

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_a.py", "value = 'a'\n")
            zf.writestr("dd_shared_loader_b.py", "value = 'b'\n")
        sys.path.insert(0, archive)

        Recorder.install()
        try:
            import dd_shared_loader_a
            import dd_shared_loader_b

            assert (dd_shared_loader_a.value, dd_shared_loader_b.value) == ("a", "b")
        finally:
            Recorder.uninstall()
            sys.path.remove(archive)

    assert seen == ["dd_shared_loader_a", "dd_shared_loader_b"], seen


@pytest.mark.subprocess
def test_module_watchdog_shared_loader_get_code_returns_untransformed_code_for_other_modules():
    # The shared loader's get_code stays wrapped after an import. Fetching the code of a
    # different module through it (e.g. runpy, inspect) must not apply the transformers of
    # the module that was imported last.
    import os
    import sys
    import tempfile
    import zipfile

    from ddtrace.internal.module import ModuleWatchdog

    module_source = "value = 'x'\n"

    class Rewriter(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                # Keep the original statements and mark the transform, so the value of
                # the module variable tells whether the transform was applied.
                return compile(module_source + "value = 'transformed'\n", "<test>", "exec")
            return code

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_x.py", module_source)
            zf.writestr("dd_shared_loader_y.py", "value = 'y'\n")
        sys.path.insert(0, archive)

        Rewriter.install()
        try:
            import dd_shared_loader_x

            assert dd_shared_loader_x.value == "transformed"

            code = dd_shared_loader_x.__loader__.get_code("dd_shared_loader_y")
            assert "transformed" not in code.co_consts
            assert "y" in code.co_consts
        finally:
            Rewriter.uninstall()
            sys.path.remove(archive)


@pytest.mark.subprocess(parametrize={"WRAPT_FINDER_FIRST": ["1", "0"]})
def test_module_watchdog_shared_loader_with_wrapt_hook_transforms_across_reload():
    # A pending wrapt post-import hook chains wrapt's own loader into the import machinery,
    # in either order: wrapt's chained loader wrapping the shared loader, which the
    # watchdog loader then wraps, or the watchdog loader wrapping the shared loader, which
    # wrapt's chained loader then wraps. The get_code wrapper must resolve the shared
    # loader in both cases, and the transform must apply during the first import and on a
    # later reload, when wrapt's hook has been popped and is no longer in the chain.
    from importlib import reload
    import os
    import sys
    import tempfile
    import zipfile

    from wrapt import importer as wrapt_importer
    from wrapt.importer import ImportHookFinder

    from ddtrace.internal.module import ModuleWatchdog
    from ddtrace.internal.module import _UniversalModuleWatchdog

    wrapt_finder_first = os.environ["WRAPT_FINDER_FIRST"] == "1"

    hook_calls = []
    seen = []

    class Rewriter(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                seen.append(module.__name__)
                return compile(
                    "value = %r\ntransform_count = %d\n" % (module.__name__, len(seen)),
                    "<test>",
                    "exec",
                )
            return code

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_w.py", "value = 'w'\n")
        sys.path.insert(0, archive)

        # Importing ddtrace already registered a post-import hook, so wrapt's finder
        # is already in sys.meta_path and installing the watchdog puts the universal
        # finder ahead of it. Move wrapt's finder to index 0 to test the reverse order.
        Rewriter.install()
        wrapt_importer.register_post_import_hook(
            lambda module: hook_calls.append(module.__name__), "dd_shared_loader_w"
        )
        universal = _UniversalModuleWatchdog._instance
        wrapt_finder = next(f for f in sys.meta_path if isinstance(f, ImportHookFinder))
        if wrapt_finder_first:
            sys.meta_path.remove(wrapt_finder)
            sys.meta_path.insert(0, wrapt_finder)
            assert sys.meta_path.index(wrapt_finder) < sys.meta_path.index(universal)
        else:
            assert sys.meta_path.index(universal) < sys.meta_path.index(wrapt_finder)

        try:
            import dd_shared_loader_w

            assert dd_shared_loader_w.value == "dd_shared_loader_w"
            assert dd_shared_loader_w.transform_count == 1
            # The wrapt hook ran, so wrapt's chained loader was part of the chain.
            assert hook_calls == ["dd_shared_loader_w"]

            reload(dd_shared_loader_w)

            assert dd_shared_loader_w.value == "dd_shared_loader_w"
            # The reloaded module code was transformed again.
            assert dd_shared_loader_w.transform_count == 2
        finally:
            Rewriter.uninstall()
            sys.path.remove(archive)


@pytest.mark.subprocess
def test_module_watchdog_shared_loader_concurrent_imports_apply_own_transform():
    # Import locks are per module, so two threads can import different modules from the same
    # shared loader at the same time. The get_code wrapper is installed once, on the first
    # import, and resolves the module to transform from the active exec context, which is
    # context-local: each module must be transformed with its own module, no matter how the
    # two imports interleave on the shared loader.
    from importlib import import_module
    import os
    import sys
    import tempfile
    import threading
    import zipfile

    from ddtrace.internal.module import ModuleWatchdog

    first = "dd_shared_loader_first"
    second = "dd_shared_loader_second"

    class Rewriter(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                return compile("value = %r" % module.__name__, "<test>", "exec")
            return code

    # Hold the import of the first module between the wrapping of the shared loader's
    # get_code and the execution of the module code, which is exactly where a concurrent
    # import can run through the same shared loader. The pre-exec hook conditions are
    # evaluated there.
    first_in_window = threading.Event()
    second_import_done = threading.Event()
    held = []

    def hold_first_module(name):
        if name == first:
            first_in_window.set()
            held.append(second_import_done.wait(10))
        return False

    def noop(loader, module):
        pass

    def import_second():
        import_module(second)
        second_import_done.set()

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_first.py", "value = 'first'\n")
            zf.writestr("dd_shared_loader_second.py", "value = 'second'\n")
        sys.path.insert(0, archive)

        Rewriter.install()
        Rewriter.register_pre_exec_module_hook(hold_first_module, noop)
        try:
            t_first = threading.Thread(target=import_module, args=(first,))
            t_first.start()
            assert first_in_window.wait(10)
            t_second = threading.Thread(target=import_second)
            t_second.start()
            t_first.join(30)
            t_second.join(30)
            assert not t_first.is_alive()
            assert not t_second.is_alive()
            assert held == [True]

            assert sys.modules[first].value == first
            assert sys.modules[second].value == second
        finally:
            Rewriter.remove_pre_exec_module_hook(hold_first_module, noop)
            Rewriter.uninstall()
            sys.path.remove(archive)


@pytest.mark.subprocess
def test_module_watchdog_shared_loader_transforms_module_not_in_sys_modules():
    # The module to transform is resolved from the active exec context, not from
    # sys.modules or from the module that triggered the wrapping: a module executed via
    # module_from_spec/spec.loader.exec_module without being registered in sys.modules
    # is still transformed with its own module.
    import importlib.util
    import os
    import sys
    import tempfile
    import zipfile

    from ddtrace.internal.module import ModuleWatchdog

    module_source = "value = 'm'\n"

    class Rewriter(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                return compile(module_source + "value = 'transformed'\n", "<test>", "exec")
            return code

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_m.py", module_source)
        sys.path.insert(0, archive)

        Rewriter.install()
        try:
            spec = importlib.util.find_spec("dd_shared_loader_m")
            assert spec is not None
            assert "dd_shared_loader_m" not in sys.modules

            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            assert mod.value == "transformed"
            assert "dd_shared_loader_m" not in sys.modules
        finally:
            Rewriter.uninstall()
            sys.path.remove(archive)


@pytest.mark.subprocess
def test_module_watchdog_shared_loader_get_code_during_module_body_returns_untransformed_code():
    # The code executed for the module is fetched through the wrapped get_code, and is
    # transformed there. A get_code call made from the module's own body (e.g. via
    # inspect, linecache or runpy) must return the original code, not the transformed
    # code a second time.
    import os
    import sys
    import tempfile
    import textwrap
    import zipfile

    from ddtrace.internal.module import ModuleWatchdog

    module_source = textwrap.dedent(
        """
        code = __loader__.get_code(__name__)
        body_code_consts = [c for c in code.co_consts if isinstance(c, str)]
        value = 'g'
        """
    )

    class Rewriter(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                return compile(module_source + "value = 'transformed'\n", "<test>", "exec")
            return code

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_g.py", module_source)
        sys.path.insert(0, archive)

        Rewriter.install()
        try:
            import dd_shared_loader_g

            # The module code that ran was transformed ...
            assert dd_shared_loader_g.value == "transformed"
            # ... and the get_code call made from the module body returned the
            # untransformed code.
            assert "transformed" not in dd_shared_loader_g.body_code_consts
            assert "g" in dd_shared_loader_g.body_code_consts
        finally:
            Rewriter.uninstall()
            sys.path.remove(archive)


@pytest.mark.subprocess
def test_module_watchdog_shared_loader_failed_reload_leaves_get_code_untransformed():
    # A module that raises while being reloaded fails the reload, but must not leave the
    # shared loader's get_code in a state that transforms whatever code is fetched
    # afterwards: the active exec context is restored even when execution fails.
    from importlib import reload
    import os
    import sys
    import tempfile
    import textwrap
    import zipfile

    from ddtrace.internal.module import ModuleWatchdog

    module_source = textwrap.dedent(
        """
        import os
        if os.environ.get("DD_SHARED_LOADER_RAISE"):
            raise RuntimeError("boom")
        value = 'f'
        """
    )

    class Rewriter(ModuleWatchdog):
        def transform(self, code, module):
            if module.__name__.startswith("dd_shared_loader_"):
                return compile(module_source + "value = 'transformed'\n", "<test>", "exec")
            return code

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "modules.zip")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("dd_shared_loader_f.py", module_source)
        sys.path.insert(0, archive)

        Rewriter.install()
        try:
            import dd_shared_loader_f

            assert dd_shared_loader_f.value == "transformed"

            os.environ["DD_SHARED_LOADER_RAISE"] = "1"
            try:
                reload(dd_shared_loader_f)
            except RuntimeError:
                pass
            else:
                raise AssertionError("reload should have failed")

            code = dd_shared_loader_f.__loader__.get_code("dd_shared_loader_f")
            assert "transformed" not in code.co_consts
            assert "f" in code.co_consts
        finally:
            os.environ.pop("DD_SHARED_LOADER_RAISE", None)
            Rewriter.uninstall()
            sys.path.remove(archive)
