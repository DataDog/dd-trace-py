# LLMObs development

## Execution context

Use `get_llmobs_context()` and `activate_llmobs_context(ContextVarKey.LLMOBS, value)`
from `ddtrace.llmobs._utils` for active-span selection and activation notifications.
Selection retains an explicitly active unfinished span; after it finishes, selection
finds its nearest unfinished LLMObs ancestor. Activation notifications identify
LLMObs with `ContextVarKey.LLMOBS`.

Use Core's current-value functions with `ContextVarKey.LLMOBS` when a scope needs
silent storage access. Retain the token returned by `core.set_current_value` and
restore it with `core.reset_current_value` in the same execution context. Reset
restores only LLMObs storage; other products keep their latest values.

Deferred work captures its LLMObs parent when the operation starts. Nova Sonic turns
retain that captured context and the LLMObs key, rather than a provider instance.
When serializing a turn, save the receiver's current context, activate the captured
parent, and restore the receiver in `finally`. Preserve the separately captured
routing context through its own scope. Routing and integration-local state keep
their typed ContextVars in their owning modules.
