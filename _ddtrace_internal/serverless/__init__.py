"""Extracted from dd-trace-py (``ddtrace/internal/serverless/__init__.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from os import path

from _ddtrace_internal.settings import env


# Fixed platform request details for the AWS Lambda MicroVM /run lifecycle hook.
MICROVM_RUN_HOOK_METHOD = "POST"
MICROVM_RUN_HOOK_PATH = "/aws/lambda-microvms/runtime/v1/run"


def in_aws_lambda() -> bool:
    """Returns whether the environment is an AWS Lambda.
    This is accomplished by checking if the AWS_LAMBDA_FUNCTION_NAME environment
    variable is defined.
    """
    return bool(env.get("AWS_LAMBDA_FUNCTION_NAME", False))


def has_aws_lambda_agent_extension() -> bool:
    """Returns whether the environment has the AWS Lambda Datadog Agent
    extension available.
    """
    return path.exists("/opt/extensions/datadog-agent")


def in_gcp_function() -> bool:
    """Returns whether the environment is a GCP Function.
    This is accomplished by checking for the presence of one of two pairs of environment variables,
    with one pair being set by deprecated GCP Function runtimes, and the other set by newer runtimes.
    """
    is_deprecated_gcp_function = env.get("FUNCTION_NAME", "") != "" and env.get("GCP_PROJECT", "") != ""
    is_newer_gcp_function = env.get("K_SERVICE", "") != "" and env.get("FUNCTION_TARGET", "") != ""
    return is_deprecated_gcp_function or is_newer_gcp_function


def in_azure_function() -> bool:
    """Returns whether the environment is an Azure Function."""
    return env.get("FUNCTIONS_WORKER_RUNTIME", "") != "" and env.get("FUNCTIONS_EXTENSION_VERSION", "") != ""


def in_aws_lambda_microvm() -> bool:
    """Returns whether the environment is an AWS Lambda MicroVM."""
    return bool(env.get("AWS_LAMBDA_MICROVM_IMAGE_ARN", "").strip())
