"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest.report_links``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from urllib.parse import quote as quote  # noqa: F401

    from _ddtrace_internal.settings import env as _env  # noqa: F401
    from _ddtrace_testing.internal.ci import CITag as CITag  # noqa: F401
    from _ddtrace_testing.internal.git import GitTag as GitTag  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import DEFAULT_DATADOG_SITE as DEFAULT_DATADOG_SITE  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import (
        DEFAULT_DATADOG_SUBDOMAIN as DEFAULT_DATADOG_SUBDOMAIN,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.report_links import SAFE_FOR_QUERY as SAFE_FOR_QUERY  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import (
        _build_test_commit_redirect_url as _build_test_commit_redirect_url,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import _build_test_runs_url as _build_test_runs_url  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import _get_base_url as _get_base_url  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import _quote_for_query as _quote_for_query  # noqa: F401
    from _ddtrace_testing.internal.pytest.report_links import (
        print_test_report_links as print_test_report_links,  # noqa: F401
    )
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest.report_links")
