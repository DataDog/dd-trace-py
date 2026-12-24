import contextvars


# Annotation registrations use APM trace baggage for lookup. Track which
# registrations are active in this task so deferred tools can keep their scope.
_ACTIVE_ANNOTATION_IDS: contextvars.ContextVar[tuple[int, ...]] = contextvars.ContextVar(
    "llmobs_active_annotation_ids", default=()
)
