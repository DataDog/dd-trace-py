"""Bridge: this module *is* ``_ddtrace_internal.serverless``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from os import path as path  # noqa: F401

    from _ddtrace_internal.serverless import MICROVM_RUN_HOOK_METHOD as MICROVM_RUN_HOOK_METHOD  # noqa: F401
    from _ddtrace_internal.serverless import MICROVM_RUN_HOOK_PATH as MICROVM_RUN_HOOK_PATH  # noqa: F401
    from _ddtrace_internal.serverless import (
        has_aws_lambda_agent_extension as has_aws_lambda_agent_extension,  # noqa: F401
    )
    from _ddtrace_internal.serverless import in_aws_lambda as in_aws_lambda  # noqa: F401
    from _ddtrace_internal.serverless import in_aws_lambda_microvm as in_aws_lambda_microvm  # noqa: F401
    from _ddtrace_internal.serverless import in_azure_function as in_azure_function  # noqa: F401
    from _ddtrace_internal.serverless import in_gcp_function as in_gcp_function  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.serverless")
