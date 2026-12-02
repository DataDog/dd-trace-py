# Unless explicitly stated otherwise all files in this repository are licensed under the BSD-3-Clause License.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2015-Present Datadog, Inc
from ddtrace.internal.logger import get_logger

from . import base
from .base import DogStatsd  # noqa:F401
from .base import statsd  # noqa:F401


# Initialize `base.log` with our custom rate limited logger.
# DEV: This helps ensure if there are connection issues we do not spam their logs
# DEV: Overwrite `base.log` instead of `get_logger('datadog.dogstatsd')` so we do
#      not conflict with any non-vendored datadog.dogstatsd logger
base.log = get_logger("ddtrace.vendor.dogstatsd")
