"""Reading values from NetBox and Nautobot device records."""

import logging
from typing import Any, Literal

logger = logging.getLogger(__name__)

FieldSource = Literal["custom_field", "config_context"]


def read_mapping(device: Any, source: FieldSource, field: str) -> dict[str, Any]:
    """Read a mapping, such as adapter options, from a device record.

    :param device: NetBox or Nautobot device record
    :param source: Where to read from
    :param field: Custom field name, or dot-separated config context path.
        Empty means the setting is not in use.
    :return: The mapping, or an empty one when the field is unset, absent, or
        holds something other than a mapping
    """
    if not field:
        return {}

    if source == "custom_field":
        value = (getattr(device, "custom_fields", None) or {}).get(field)
    else:
        value = getattr(device, "config_context", None) or {}
        for key in field.split("."):
            value = value.get(key) if isinstance(value, dict) else None

    if value is None or value == "":
        return {}

    if not isinstance(value, dict):
        logger.warning(
            f"Ignoring {source} '{field}' on device {getattr(device, 'name', '?')}: "
            f"expected a mapping, found {type(value).__name__}"
        )
        return {}

    return value
