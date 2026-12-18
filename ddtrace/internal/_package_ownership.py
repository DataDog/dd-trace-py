"""File ownership declared by the product, independent of entry-point trust."""

import re
from typing import Iterable


_NAME_SEPARATORS = re.compile(r"[-_.]+")
_owned_distributions: frozenset[str] = frozenset()


def normalize_distribution_name(name: str) -> str:
    # Use the same spelling as the directories in installed distribution metadata.
    return _NAME_SEPARATORS.sub("_", name).lower()


def set_owned_distributions(names: Iterable[str]) -> None:
    """Set the product's complete ownership declaration during startup."""
    global _owned_distributions
    _owned_distributions = frozenset(normalize_distribution_name(name) for name in names)


def get_owned_distributions() -> frozenset[str]:
    return _owned_distributions
