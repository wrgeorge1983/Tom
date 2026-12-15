"""Both adapters against real devices. Read-only.

Skipped unless TOM_TEST_DEVICES names a YAML file such as:

    logins:
      lab:
        username: someone
        password_command: [op, read, "op://Vault/item/password"]
    devices:
      router1:
        host: 192.0.2.10
        login: lab
        netmiko: cisco_ios       # drivers to test; leave one out to skip it
        scrapli: cisco_iosxe
      firewall1:
        host: 192.0.2.20
        login: lab
        netmiko: cisco_asa
        netmiko_options: {password_as_secret: true}

Each password command runs once. Use --tb=short: pytest's longer tracebacks
print function arguments, which include the password.

Only the commands below are sent, plus what each driver sends to set up its own
session, such as 'terminal length 0'.
"""

import os
import subprocess
from contextlib import asynccontextmanager
from functools import cache
from pathlib import Path

import pytest
import yaml

from tom_shared.models import NetmikoAdapterOptions, ScrapliAdapterOptions
from tom_worker.adapters import NetmikoAdapter, ScrapliAsyncAdapter
from tom_worker.credentials.credentials import SSHCredentials
from tom_worker.exceptions import AuthenticationException

# A command with short output and one with long, by driver.
COMMANDS = {
    "cisco_nxos": ("show version", "show interface"),
    "cisco_asa": ("show version", "show interface"),
    "paloalto_panos": ("show system info", "show system resources"),
}
DEFAULT_COMMANDS = ("show version", "show interfaces")


def load_config() -> dict[str, dict]:
    path = os.environ.get("TOM_TEST_DEVICES")
    return yaml.safe_load(Path(path).read_text()) if path else {}


CONFIG = load_config()
DEVICES = CONFIG.get("devices", {})
TARGETS = [
    pytest.param(name, adapter, id=f"{name}-{adapter}")
    for name, device in DEVICES.items()
    for adapter in ("netmiko", "scrapli")
    if adapter in device
]

pytestmark = pytest.mark.skipif(not TARGETS, reason="TOM_TEST_DEVICES is not set")


@cache
def login_named(name: str) -> SSHCredentials:
    login = CONFIG["logins"][name]
    result = subprocess.run(login["password_command"], stdout=subprocess.PIPE, text=True)
    password = result.stdout.rstrip("\n")
    if result.returncode != 0 or not password:
        pytest.exit(f"No password for login {name!r}", returncode=1)
    return SSHCredentials(name, login["username"], password)


def connect(name: str, adapter: str) -> NetmikoAdapter | ScrapliAsyncAdapter:
    device = DEVICES[name]
    driver = device[adapter]
    options = device.get(f"{adapter}_options", {})
    login = login_named(device["login"])
    address = {"host": device["host"], "port": device.get("port", 22)}

    if adapter == "scrapli":
        return ScrapliAsyncAdapter(
            **address,
            device_type=driver,
            credential=login,
            options=ScrapliAdapterOptions(**options),
        )

    return NetmikoAdapter(
        **address,
        device_type=driver,
        credential=login,
        options=NetmikoAdapterOptions(**options),
    )


def commands_for(name: str, adapter: str) -> tuple[str, str]:
    return COMMANDS.get(DEVICES[name][adapter], DEFAULT_COMMANDS)


@asynccontextmanager
async def session_with(name: str, adapter: str):
    """Connect, and end the whole run if the login is rejected.

    Devices may share an account, and repeated failures can lock it.
    """
    try:
        async with connect(name, adapter) as session:
            yield session
    except AuthenticationException as e:
        pytest.exit(f"{name} rejected the login over {adapter}: {e}", returncode=1)


@pytest.mark.parametrize(("name", "adapter"), TARGETS)
async def test_returns_clean_output_for_each_command(name, adapter):
    short, long = commands_for(name, adapter)
    async with session_with(name, adapter) as session:
        results = await session.send_commands([short, long, short], timeout=60)

    assert list(results) == [short, long, f"{short}_1"]
    for command, output in results.items():
        lines = output.strip().splitlines()
        # Reported by size only, because output can hold sensitive detail.
        assert len(lines) > 3, f"{command}: {len(lines)} lines"
        paged = [n for n, line in enumerate(lines) if "--more--" in line.lower()]
        assert not paged, f"{command}: pager prompt on lines {paged}"
        echoed = lines[0].rstrip().endswith(command.removesuffix("_1"))
        assert not echoed, f"{command}: the command is echoed in its output"


@pytest.mark.parametrize(("name", "adapter"), TARGETS)
async def test_can_connect_again_after_closing(name, adapter):
    for _ in range(2):
        async with session_with(name, adapter) as session:
            short, _ = commands_for(name, adapter)
            assert await session.send_commands([short], timeout=60)
