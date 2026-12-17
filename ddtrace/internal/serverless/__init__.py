"""Keep the legacy import path for :mod:`_ddtrace_internal.serverless`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from os import path as path

    from _ddtrace_internal.serverless import MICROVM_RUN_HOOK_METHOD as MICROVM_RUN_HOOK_METHOD
    from _ddtrace_internal.serverless import MICROVM_RUN_HOOK_PATH as MICROVM_RUN_HOOK_PATH
    from _ddtrace_internal.serverless import has_aws_lambda_agent_extension as has_aws_lambda_agent_extension
    from _ddtrace_internal.serverless import in_aws_lambda as in_aws_lambda
    from _ddtrace_internal.serverless import in_aws_lambda_microvm as in_aws_lambda_microvm
    from _ddtrace_internal.serverless import in_aws_lambda_snapstart as in_aws_lambda_snapstart
    from _ddtrace_internal.serverless import in_azure_function as in_azure_function
    from _ddtrace_internal.serverless import in_gcp_function as in_gcp_function
    from _ddtrace_internal.serverless import supports_runtime_identity_refresh as supports_runtime_identity_refresh

    from ddtrace.internal.settings import env as env
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.serverless")
