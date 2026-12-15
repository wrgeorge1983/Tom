"""Describing invalid input in one line."""

from typing import Any, Optional

from pydantic import ValidationError

from tom_shared.models import ADAPTER_OPTIONS_MODELS


def describe_validation_error(error: ValidationError, prefix: str = "") -> str:
    """One line naming each invalid field and what is wrong with it."""
    return "; ".join(
        f"{prefix}{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
        for item in error.errors()
    )


def adapter_options_problem(adapter: str, options: dict[str, Any]) -> Optional[str]:
    """What is wrong with a device's adapter options, or None."""
    options_model = ADAPTER_OPTIONS_MODELS.get(adapter)
    if options_model is None:
        return f"Unknown adapter type: {adapter}"
    try:
        options_model.model_validate(options)
    except ValidationError as e:
        return describe_validation_error(e, prefix="adapter_options.")
    return None
