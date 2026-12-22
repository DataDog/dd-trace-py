# Sourced (bash) by test jobs. datadog-apm-python's downstream pipelines pass
# the wheels under test (datadog-profiling, ddtrace-native, ddtrace-internal):
#   DATADOG_APM_PYTHON_FIND_LINKS  comma-separated flat indexes
#   DATADOG_APM_PYTHON_OVERRIDES   space-separated name==version pins
# uv then installs those versions over the pins in the lockfiles and in
# ddtrace's metadata. Unset or unexpanded (a literal "$..."), nothing changes.
case "${DATADOG_APM_PYTHON_FIND_LINKS:-}" in
  "" | '$'*) ;;
  *)
    export UV_FIND_LINKS="${DATADOG_APM_PYTHON_FIND_LINKS}"
    export UV_OVERRIDE="${CI_PROJECT_DIR}/.datadog-apm-python-overrides.txt"
    tr ' ' '\n' <<< "${DATADOG_APM_PYTHON_OVERRIDES:-}" > "${UV_OVERRIDE}"
    echo "Using datadog-apm-python wheels from ${UV_FIND_LINKS}:"
    cat "${UV_OVERRIDE}"
    ;;
esac
