"""Finding the device a request means."""

from tom_controller.exceptions import TomNotFoundException
from tom_controller.inventory.inventory import DeviceConfig, InventoryStore


async def find_device(
    store: InventoryStore, target: str, exact: bool = False
) -> DeviceConfig | None:
    """The device with this name, or None.

    Unless exact, a name in another case or the device's address will do. That
    lists the whole inventory, which can be slow for a remote one.
    """
    try:
        if device := await store.aget_device_config(target):
            return device
    except (TomNotFoundException, KeyError):
        pass

    if exact:
        return None

    wanted = target.lower()
    for node in await store.alist_all_nodes():
        name = node.get("Caption")
        # SolarWinds has its own name for the address.
        address = node.get("host") or node.get("IPAddress")
        if name and wanted in (name.lower(), str(address).lower()):
            return await store.aget_device_config(name)
    return None
