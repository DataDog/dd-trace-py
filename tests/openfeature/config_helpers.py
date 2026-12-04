"""
Helper functions to create properly formatted FFE configurations for tests.
"""


def create_boolean_flag(flag_key, enabled=True, default_value=True):
    """Create a boolean flag with proper server format."""
    return {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "BOOLEAN",
        "variations": {
            "true": {"key": "true", "value": True},
            "false": {"key": "false", "value": False},
        },
        "allocations": [
            {
                "key": "allocation-default",
                "splits": [{"variationKey": "true" if default_value else "false", "shards": []}],
                "doLog": True,
            }
        ],
    }


def create_string_flag(flag_key, value, enabled=True):
    """Create a string flag with proper server format."""
    return {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "STRING",
        "variations": {value: {"key": value, "value": value}},
        "allocations": [
            {
                "key": "allocation-default",
                "splits": [{"variationKey": value, "shards": []}],
                "doLog": True,
            }
        ],
    }


def create_integer_flag(flag_key, value, enabled=True):
    """Create an integer flag with proper server format."""
    variation_key = f"var-{value}"
    return {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "INTEGER",
        "variations": {variation_key: {"key": variation_key, "value": value}},
        "allocations": [
            {
                "key": "allocation-default",
                "splits": [{"variationKey": variation_key, "shards": []}],
                "doLog": True,
            }
        ],
    }


def create_float_flag(flag_key, value, enabled=True):
    """Create a float flag with proper server format."""
    variation_key = f"var-{value}"
    return {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "NUMERIC",
        "variations": {variation_key: {"key": variation_key, "value": value}},
        "allocations": [
            {
                "key": "allocation-default",
                "splits": [{"variationKey": variation_key, "shards": []}],
                "doLog": True,
            }
        ],
    }


def create_json_flag(flag_key, value, enabled=True):
    """Create a JSON flag with proper server format."""
    variation_key = "var-object"
    return {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "JSON",
        "variations": {variation_key: {"key": variation_key, "value": value}},
        "allocations": [
            {
                "key": "allocation-default",
                "splits": [{"variationKey": variation_key, "shards": []}],
                "doLog": True,
            }
        ],
    }


def create_config(*flags):
    """
    Create a complete FFE configuration with proper server format.

    Args:
        *flags: Flag dictionaries created by create_*_flag functions

    Returns:
        Complete configuration dict
    """
    config = {
        "id": "test-config-1",
        "createdAt": "2025-10-31T00:00:00Z",
        "format": "SERVER",
        "environment": {"name": "test"},
        "flags": {},
    }

    for flag in flags:
        config["flags"][flag["key"]] = flag

    return config


def create_model_ab_flag(
    flag_key,
    original_model,
    variants,
    *,
    weights=None,
    enabled=True,
    allocation_key="allocation-model-ab",
    salt="model-ab-salt",
    total_shards=10000,
    subject_type="@trace_id",
):
    """Create a model A/B flag: one allocation targeting a single original model.

    This is the shape the one-click model change feature reads. Pass the flag key through the
    product's own ``flag_key_for_ml_app`` rather than building it here, so tests exercise the real
    sanitisation instead of a copy of it.

    Args:
        flag_key: the flag key, e.g. ``__llmobs__.model.my-app``.
        original_model: the model the allocation targets, matched exactly.
        variants: ``{variation_key: replacement_model}``; a value of ``None`` is the control
            variant, which keeps the original model.
        weights: optional ``{variation_key: percentage}`` summing to 100. Without it the first
            variant takes 100% of the allocation and assignment is deterministic.
        enabled: whether the flag itself is enabled.
        subject_type: the Subject Type attribute every variation carries under ``"subject"``, which
            picks the targeting key; ``None`` leaves it out.

    Returns:
        A flag dict to pass to ``create_config``.
    """
    if weights is not None:
        if set(weights) != set(variants):
            raise ValueError("weights must cover exactly the given variants")
        if sum(weights.values()) != 100:
            raise ValueError("weights must sum to 100")

    subject = {} if subject_type is None else {"subject": subject_type}
    variations = {
        key: {"key": key, "value": dict(subject) if model is None else {"model": model, **subject}}
        for key, model in variants.items()
    }

    # ONE_OF is exact string equality, which is the semantic the feature needs: a pinned snapshot
    # like gpt-4o-2024-08-06 is a different model to the user than gpt-4o. A regex operator would
    # work too, but only as long as every caller remembered to anchor and escape it.
    conditions = [{"attribute": "model", "operator": "ONE_OF", "value": [original_model]}]

    splits = []
    start = 0
    for key in variants:
        if weights is None:
            shards = []
        else:
            end = start + weights[key] * total_shards // 100
            shards = [{"salt": salt, "totalShards": total_shards, "ranges": [{"start": start, "end": end}]}]
            start = end
        splits.append({"variationKey": key, "shards": shards})

    return {
        "key": flag_key,
        "enabled": enabled,
        "variationType": "JSON",
        "variations": variations,
        "allocations": [
            {
                "key": allocation_key,
                "rules": [{"conditions": conditions}],
                "splits": splits,
                "doLog": True,
            }
        ],
    }
