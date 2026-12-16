"""The adapters against an SSH server that behaves like a device CLI."""

import asyncio
import re
import socket
import time

import asyncssh
import pytest
from netmiko.exceptions import NetmikoTimeoutException, ReadTimeout
from scrapli.exceptions import ScrapliPrivilegeError, ScrapliTimeout

from tom_shared.models import (
    InlineSSHCredential,
    NetmikoAdapterOptions,
    NetmikoSendCommandModel,
    ScrapliAdapterOptions,
    ScrapliSendCommandModel,
)
from tom_worker.adapters import NetmikoAdapter, ScrapliAsyncAdapter
from tom_worker.adapters.netmiko_adapter import QUESTION
from tom_worker.credentials.credentials import SSHCredentials
from tom_worker.exceptions import AuthenticationException

from fake_device import FakeDevice

# Offered by asyncssh only when asked for, as on devices with old SSH stacks.
LEGACY_KEX = "diffie-hellman-group1-sha1"


@pytest.fixture
async def device(request):
    fake = FakeDevice(**getattr(request, "param", {}))
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def silent_port():
    """A port that accepts TCP connections and never sends an SSH banner."""
    connections = []

    async def hold(reader, writer):
        connections.append(writer)

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    for writer in connections:
        writer.close()
    server.close()
    await server.wait_closed()


@pytest.fixture
async def stalled_port(device):
    """A port that reaches the device, until the client sends its half of the
    key exchange. That message and later ones are never delivered.
    """
    # The message types of SSH_MSG_KEX_ECDH_INIT and SSH_MSG_KEX_DH_GEX_INIT.
    key_exchange_init = (30, 32)
    tasks = []

    async def to_device(reader, writer):
        writer.write(await reader.readline())
        stalled = False
        while True:
            length = await reader.readexactly(4)
            packet = await reader.readexactly(int.from_bytes(length))
            # The first byte is the padding length, and the second the type.
            stalled = stalled or packet[1] in key_exchange_init
            if not stalled:
                writer.write(length + packet)

    async def to_client(reader, writer):
        while data := await reader.read(4096):
            writer.write(data)

    async def relay(reader, writer):
        device_reader, device_writer = await asyncio.open_connection(
            "127.0.0.1", device.port
        )
        tasks.append(asyncio.create_task(to_device(reader, device_writer)))
        tasks.append(asyncio.create_task(to_client(device_reader, writer)))

    server = await asyncio.start_server(relay, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def device_options(**options):
    return pytest.mark.parametrize("device", [options], indirect=True, ids=[""])


def credentials(device: FakeDevice, password: str | None = None) -> SSHCredentials:
    return SSHCredentials("test", device.username, password or device.password)


def netmiko(
    device: FakeDevice,
    password: str | None = None,
    device_type: str = "cisco_ios",
    **options,
) -> NetmikoAdapter:
    return NetmikoAdapter(
        host="127.0.0.1",
        port=device.port,
        device_type=device_type,
        credential=credentials(device, password),
        options=NetmikoAdapterOptions(**options),
    )


def scrapli(device: FakeDevice, password: str | None = None, **options) -> ScrapliAsyncAdapter:
    return ScrapliAsyncAdapter(
        host="127.0.0.1",
        port=device.port,
        device_type="cisco_iosxe",
        credential=credentials(device, password),
        options=ScrapliAdapterOptions(**options),
    )


BOTH_ADAPTERS = pytest.mark.parametrize(
    "make_adapter", [netmiko, scrapli], ids=["netmiko", "scrapli"]
)


@BOTH_ADAPTERS
async def test_runs_commands_in_order(device, make_adapter):
    async with make_adapter(device) as adapter:
        results = await adapter.send_commands(["show version", "show clock"])

    assert list(results) == ["show version", "show clock"]
    assert results["show version"] == "Fake IOS Software, Version 15.2(4)E10"
    assert results["show clock"] == "12:00:00.000 UTC Mon Dec 14 2026"


@BOTH_ADAPTERS
async def test_repeated_command_gets_its_own_result_key(device, make_adapter):
    async with make_adapter(device) as adapter:
        results = await adapter.send_commands(["show clock", "show clock", "show clock"])

    assert list(results) == ["show clock", "show clock_1", "show clock_2"]


@BOTH_ADAPTERS
async def test_a_command_can_change_the_prompt(device, make_adapter):
    async with make_adapter(device) as adapter:
        results = await adapter.send_commands(
            ["configure terminal", "interface Loopback0", "end", "show clock"]
        )

    assert device.config_lines == ["interface Loopback0"]
    assert results["show clock"] == device.outputs["show clock"]


@pytest.mark.parametrize("answer", ["", "y"])
async def test_netmiko_answers_a_question_with_the_next_command(device, answer):
    async with netmiko(device) as adapter:
        results = await adapter.send_commands(["reload", answer, "show clock"])

    assert device.reload_answers == [answer]
    assert results["reload"] == "Proceed with reload? [confirm]"
    assert "Reload answered" in results[answer]
    assert results["show clock"] == device.outputs["show clock"]


async def test_netmiko_read_timeout_names_the_command(device):
    with pytest.raises(ReadTimeout, match="'show slow' did not finish.*1 of 2"):
        async with netmiko(device) as adapter:
            await adapter.send_commands(["show clock", "show slow"], timeout=1)


@pytest.mark.parametrize(
    "text",
    [
        "Proceed with reload? [confirm]",
        "Save? [yes/no]: ",
        "Do you want to continue? (y or n) ",
        "This command will reboot the system. (y/n)?  [n] ",
        "Commit this? [yes,no] (no) ",
        "Destination filename [startup-config]? ",
    ],
)
def test_questions_are_recognized(text):
    assert re.search(QUESTION, "output\n" + text)


@pytest.mark.parametrize(
    "text",
    [
        "banner: continue? [confirm]\nrouter1#",
        " description uplink (confirmed)",
        "Interface status [up]",
        "Any key to continue (y/n) was pressed",
    ],
)
def test_ordinary_output_is_not_a_question(text):
    assert not re.search(QUESTION, text)


@BOTH_ADAPTERS
async def test_pushes_config_lines(device, make_adapter):
    lines = ["interface Loopback0", "description managed by tom"]

    async with make_adapter(device) as adapter:
        await adapter.send_configs(lines)

    assert device.config_lines == lines


@BOTH_ADAPTERS
async def test_wrong_password_is_an_authentication_failure(device, make_adapter):
    with pytest.raises(AuthenticationException):
        async with make_adapter(device, password="wrong"):
            pass


@device_options(slow_command_seconds=2.0)
async def test_netmiko_read_timeout_override_limits_each_command(device):
    async with netmiko(device) as adapter:
        results = await adapter.send_commands(["show slow"])
    assert results["show slow"] == "slow output"

    with pytest.raises(ReadTimeout):
        async with netmiko(device, read_timeout_override=0.5) as adapter:
            await adapter.send_commands(["show slow"])


@device_options(slow_command_seconds=2.0)
async def test_scrapli_timeout_ops_limits_each_command(device):
    async with scrapli(device) as adapter:
        results = await adapter.send_commands(["show slow"])
    assert results["show slow"] == "slow output"

    with pytest.raises(ScrapliTimeout):
        async with scrapli(device, timeout_ops=0.5) as adapter:
            await adapter.send_commands(["show slow"])


async def test_netmiko_banner_timeout_limits_the_wait_for_a_silent_host(silent_port):
    adapter = NetmikoAdapter(
        host="127.0.0.1",
        port=silent_port,
        device_type="cisco_ios",
        credential=SSHCredentials("test", "admin", "password"),
        options=NetmikoAdapterOptions(banner_timeout=0.5),
    )

    with pytest.raises(NetmikoTimeoutException):
        async with asyncio.timeout(5):
            await adapter.connect()


async def test_netmiko_says_when_a_host_sends_no_ssh_version(silent_port):
    adapter = NetmikoAdapter(
        host="127.0.0.1",
        port=silent_port,
        device_type="cisco_ios",
        credential=SSHCredentials("test", "admin", "password"),
        options=NetmikoAdapterOptions(conn_timeout=0.5),
    )

    with pytest.raises(NetmikoTimeoutException) as failure:
        await adapter.connect()

    message = str(failure.value)
    assert f"127.0.0.1:{silent_port}" in message
    assert "sent no SSH version within 0.5s (conn_timeout)" in message


@pytest.mark.parametrize(
    ("device", "method"),
    [
        (
            {"kex_algs": ["diffie-hellman-group-exchange-sha256"]},
            "diffie-hellman-group-exchange-sha256 (2048 bits)",
        ),
        (
            {"kex_algs": ["curve25519-sha256@libssh.org"]},
            "curve25519-sha256@libssh.org",
        ),
    ],
    indirect=["device"],
    ids=["group exchange", "curve25519"],
)
async def test_netmiko_names_the_key_exchange_that_ran_out_of_time(
    device, stalled_port, method
):
    adapter = NetmikoAdapter(
        host="127.0.0.1",
        port=stalled_port,
        device_type="cisco_ios",
        credential=credentials(device),
        options=NetmikoAdapterOptions(conn_timeout=1),
    )

    with pytest.raises(NetmikoTimeoutException) as failure:
        await adapter.connect()

    message = str(failure.value)
    assert f"127.0.0.1:{stalled_port} did not finish within 1s (conn_timeout)" in message
    assert f"Method: {method}. " in message
    assert "disabled_algorithms" in message


async def test_scrapli_timeout_socket_limits_the_wait_for_a_silent_host(silent_port):
    adapter = ScrapliAsyncAdapter(
        host="127.0.0.1",
        port=silent_port,
        device_type="cisco_iosxe",
        credential=SSHCredentials("test", "admin", "password"),
        options=ScrapliAdapterOptions(timeout_socket=0.5),
    )

    with pytest.raises(ScrapliTimeout, match="Timed out connecting"):
        async with asyncio.timeout(5):
            await adapter.connect()


@device_options(slow_prompt_seconds=0.5)
@BOTH_ADAPTERS
async def test_waits_for_a_slow_first_prompt(device, make_adapter):
    async with make_adapter(device) as adapter:
        results = await adapter.send_commands(["show clock"])

    assert results["show clock"] == "12:00:00.000 UTC Mon Dec 14 2026"


@pytest.mark.parametrize(
    "device",
    [{"slow_login_seconds": 2.0}, {"slow_prompt_seconds": 2.0}],
    indirect=True,
    ids=["login", "prompt"],
)
@BOTH_ADAPTERS
async def test_a_cancelled_connect_leaves_no_connection_open(device, make_adapter):
    """A job that times out while connecting gives up its device on return."""
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1):
            await make_adapter(device).connect()

    await asyncio.sleep(0.2)
    assert device.connections == 1
    assert not device.open_connections

    await asyncio.sleep(2.5)
    assert device.connections == 1
    assert not device.open_connections


async def test_netmiko_cancelled_before_tcp_connects_hangs_up_without_logging_in():
    loop = asyncio.get_running_loop()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(0)
        server.setblocking(False)
        port = server.getsockname()[1]

        # Fills the backlog, so the adapter's connection waits to be accepted.
        with socket.create_connection(("127.0.0.1", port)):
            adapter = NetmikoAdapter(
                host="127.0.0.1",
                port=port,
                device_type="cisco_ios",
                credential=SSHCredentials("test", "admin", "password"),
            )
            connecting = asyncio.create_task(adapter.connect())
            await asyncio.sleep(0.3)
            connecting.cancel()
            await asyncio.sleep(0.3)
            assert not connecting.done()

            (await loop.sock_accept(server))[0].close()
            async with asyncio.timeout(10):
                client, _ = await loop.sock_accept(server)
            with client:
                with pytest.raises(asyncio.CancelledError):
                    await connecting

                received = b""
                async with asyncio.timeout(1):
                    while chunk := await loop.sock_recv(client, 4096):
                        received += chunk

    # At most the SSH version line, so no key exchange and no login.
    version, _, rest = received.partition(b"\r\n")
    assert version == b"" or version.startswith(b"SSH-2.0-")
    assert rest == b""


@device_options(requires_enable=True, enable_password="enable-password")
async def test_scrapli_refused_privileged_mode_leaves_no_connection_open(device):
    with pytest.raises(ScrapliPrivilegeError):
        await scrapli(device, password_as_secret=True).connect()

    await asyncio.sleep(0.2)
    assert device.connections == 1
    assert not device.open_connections


@device_options(kex_algs=[LEGACY_KEX])
async def test_scrapli_kex_algs_reaches_a_device_with_legacy_key_exchange(device):
    with pytest.raises(asyncssh.KeyExchangeFailed):
        async with scrapli(device):
            pass

    async with scrapli(device, kex_algs=[LEGACY_KEX]) as adapter:
        results = await adapter.send_commands(["show clock"])
    assert results["show clock"] == "12:00:00.000 UTC Mon Dec 14 2026"


@device_options(kex_algs=["diffie-hellman-group14-sha256"])
async def test_netmiko_disabled_algorithms_are_not_offered(device):
    async with netmiko(device) as adapter:
        await adapter.send_commands(["show clock"])

    with pytest.raises(NetmikoTimeoutException, match="no acceptable kex algorithm"):
        async with netmiko(
            device, disabled_algorithms={"kex": ["diffie-hellman-group14-sha256"]}
        ):
            pass


@device_options(requires_enable=True)
async def test_scrapli_password_as_secret_enters_privileged_mode(device):
    async with scrapli(device, password_as_secret=True) as adapter:
        await adapter.send_commands(["show clock"])

    assert device.privileged_sessions == 1


@device_options(requires_enable=True)
async def test_netmiko_asa_password_as_secret_enters_privileged_mode(device):
    async with netmiko(device, device_type="cisco_asa", password_as_secret=True) as adapter:
        await adapter.send_commands(["show clock"])

    assert device.privileged_sessions == 1


async def test_netmiko_asa_at_a_privileged_prompt(device):
    """Netmiko's ASA driver runs 'login' unless it has an enable secret.

    With a secret it checks the prompt first, and sends neither 'login' nor
    'enable' when the session is already privileged.
    """
    async with netmiko(device, device_type="cisco_asa"):
        pass
    assert "login" in device.commands

    device.commands.clear()
    async with netmiko(device, device_type="cisco_asa", password_as_secret=True) as adapter:
        results = await adapter.send_commands(["show clock"])

    assert results["show clock"] == "12:00:00.000 UTC Mon Dec 14 2026"
    assert "login" not in device.commands
    assert "enable" not in device.commands


@device_options(slow_command_seconds=2.0)
async def test_netmiko_job_model_options_reach_the_adapter(device):
    job = NetmikoSendCommandModel(
        host="127.0.0.1",
        port=device.port,
        device_type="cisco_ios",
        commands=["show slow"],
        credential=InlineSSHCredential(username=device.username, password=device.password),
        adapter_options={"read_timeout_override": 0.5},
    )
    received = NetmikoSendCommandModel.model_validate_json(job.model_dump_json())

    adapter = await NetmikoAdapter.from_model(received, credential_store=None)

    with pytest.raises(ReadTimeout):
        async with adapter:
            await adapter.send_commands(received.commands)


@device_options(slow_command_seconds=2.0)
async def test_scrapli_job_model_options_reach_the_adapter(device):
    job = ScrapliSendCommandModel(
        host="127.0.0.1",
        port=device.port,
        device_type="cisco_iosxe",
        commands=["show slow"],
        credential=InlineSSHCredential(username=device.username, password=device.password),
        adapter_options={"timeout_ops": 0.5},
    )
    received = ScrapliSendCommandModel.model_validate_json(job.model_dump_json())

    adapter = await ScrapliAsyncAdapter.from_model(received, credential_store=None)

    with pytest.raises(ScrapliTimeout):
        async with adapter:
            await adapter.send_commands(received.commands)


@device_options(slow_command_seconds=5.0)
@BOTH_ADAPTERS
async def test_a_cut_off_command_does_not_hold_up_the_end_of_the_session(
    device, make_adapter
):
    start = time.monotonic()

    with pytest.raises(TimeoutError):
        async with make_adapter(device) as adapter, asyncio.timeout(1):
            await adapter.send_commands(["show slow"], timeout=1.5)

    assert time.monotonic() - start < 3
