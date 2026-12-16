import asyncio
import re
from dataclasses import dataclass
from typing import Any, Optional

from netmiko import ConnectHandler, BaseConnection
from netmiko.exceptions import (
    NetmikoAuthenticationException,
    NetmikoTimeoutException,
    ReadTimeout,
)
from paramiko import Transport

from tom_shared.command_results import result_keys
from tom_shared.models import (
    NetmikoAdapterOptions,
    NetmikoSendCommandModel,
    NetmikoSendConfigModel,
)
from tom_worker.credentials.credentials import SSHCredentials
from tom_worker.exceptions import TomException, AuthenticationException
from tom_worker.Plugins.base import CredentialPlugin

# The end of a line where the device has stopped to ask something, such as
#   Proceed with reload? [confirm]
#   Do you want to continue? (y or n)
#   Destination filename [startup-config]?
QUESTION = (
    r"(?i:[(\[](?:y(?:es)?(?:/|,| or )no?|confirm)[)\]]|\]\?)"
    r"[ \t:?]*(?:[(\[]\w*[)\]])?[ \t:?]*\Z"
)


class NetmikoAdapter:
    def __init__(
        self,
        host: str,
        port: int,
        device_type: str,
        credential: SSHCredentials,
        options: Optional[NetmikoAdapterOptions] = None,
    ):
        self.host = host
        self.port = port
        self.device_type = device_type
        self.credential = credential
        self.options = options or NetmikoAdapterOptions()
        self.connection: Optional[BaseConnection] = None
        # The connection while it is being opened, for _abandon() to reach.
        self._opening: Optional[BaseConnection] = None
        self._abandoned = False

    def _connect(self):
        if self.credential is None:
            raise TomException("SSH Credentials missing!")

        connection_args: dict[str, Any] = self.options.connection_args()
        if self.options.password_as_secret:
            connection_args["secret"] = self.credential.password

        self._opening = ConnectHandler(
            host=self.host,
            username=self.credential.username,
            password=self.credential.password,
            device_type=self.device_type,
            port=self.port,
            auto_connect=False,
            **connection_args,
        )
        if self._abandoned:
            return

        handshake_timeout = self._watch_handshake(self._opening)
        try:
            self._opening._open()
        except NetmikoAuthenticationException as e:
            # Wrap authentication exceptions so they won't be retried
            raise AuthenticationException(
                f"Authentication failed for {self.host}:{self.port} - {str(e)}"
            ) from e
        except NetmikoTimeoutException as e:
            if "No existing session" in str(e) and handshake_timeout:
                raise NetmikoTimeoutException(handshake_timeout[0]) from e
            raise

        self.connection = self._opening
        if self._abandoned:
            self._close()

    def _watch_handshake(self, opening: BaseConnection) -> list[str]:
        """Have Netmiko leave a description of a handshake that it gives up on.

        When conn_timeout runs out during the SSH handshake, Paramiko only says
        "No existing session". Its transport knows how far it got, but Netmiko
        discards that in paramiko_cleanup(), before raising its own error.

        :return: A list that will hold the description, if there is one
        """
        found: list[str] = []
        clean_up = opening.paramiko_cleanup

        def describe_and_clean_up() -> None:
            client = getattr(opening, "remote_conn_pre", None)
            transport = client.get_transport() if client is not None else None
            # An inactive transport was disconnected, and did not time out.
            if transport is not None and transport.is_active():
                found.append(self._describe_handshake(transport, opening.conn_timeout))
            clean_up()

        opening.paramiko_cleanup = describe_and_clean_up
        return found

    def _describe_handshake(self, transport: Transport, conn_timeout: float) -> str:
        """Say what an SSH handshake was doing when conn_timeout ran out."""
        device = f"{self.host}:{self.port}"
        limit = f"within {conn_timeout:g}s (conn_timeout)"
        if not transport.remote_version:
            return f"{device} accepted the connection but sent no SSH version {limit}"

        problem = f"SSH key exchange with {device} did not finish {limit}"
        # Not set before a method is agreed on.
        kex = transport.kex_engine
        if kex is None:
            return f"{problem}. Try a longer conn_timeout."

        # Some of these classes do not carry the method's name.
        methods = transport._kex_info  # pyright: ignore[reportAttributeAccessIssue]
        method = next(name for name, cls in methods.items() if cls is type(kex))
        # Only group exchange has a group chosen by the device, and some choose
        # one so large that it takes seconds of CPU time.
        group = getattr(kex, "p", None)
        size = f" ({group.bit_length()} bits)" if group else ""
        return (
            f"{problem}. Method: {method}{size}. Try a longer conn_timeout, "
            f"or disabled_algorithms to use another method."
        )

    async def connect(self):
        """Open the connection.

        If this is cancelled, no session is open on the device by the time it
        raises, and none is opened later.
        """
        attempt = asyncio.create_task(asyncio.to_thread(self._connect))
        try:
            # Unlike awaiting the attempt, this does not cancel it. Cancelling
            # would lose track of the thread without stopping it.
            await asyncio.wait([attempt])
        except asyncio.CancelledError:
            # Nobody else will look at how the attempt ended.
            attempt.add_done_callback(lambda a: a.cancelled() or a.exception())
            await self._abandon(attempt)
            raise
        await attempt

    async def _abandon(self, attempt: asyncio.Task) -> None:
        """End a connection attempt that is running in a thread.

        Closing the SSH transport makes the attempt fail. There is no transport
        until TCP has connected, which Netmiko's conn_timeout limits, and never
        one for telnet. In those cases this waits for the attempt to end.
        """
        self._abandoned = True
        while not attempt.done():
            if self._opening is None:
                # Not started. _connect() will see the flag and stop.
                return
            client = getattr(self._opening, "remote_conn_pre", None)
            transport = client.get_transport() if client is not None else None
            if transport is not None and transport.is_active():
                transport.close()
                return
            await asyncio.wait([attempt], timeout=0.1)

        # The attempt succeeded just before it was abandoned.
        await self.close()

    def _close(self):
        if self.connection is not None:
            self.connection.disconnect()
            self.connection = None

    async def close(self):
        return await asyncio.to_thread(self._close)

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        client = getattr(self.connection, "remote_conn_pre", None)
        if exc_type is not None and client is not None:
            # Netmiko logs out at a prompt, which a device that is still
            # answering a command does not give.
            client.close()
        await self.close()
        return False

    @classmethod
    async def from_model(
        cls, model: NetmikoSendCommandModel|NetmikoSendConfigModel, credential_store: CredentialPlugin
    ) -> "NetmikoAdapter":
        if model.credential.type == "stored":
            credential = await credential_store.get_ssh_credentials(
                model.credential.credential_id
            )
        elif model.credential.type == "inlineSSH":
            credential = SSHCredentials(
                "inline", model.credential.username, model.credential.password
            )
        else:
            raise TomException(f"Credential type {model.credential.type} not supported")

        return cls(
            host=model.host,
            device_type=model.device_type,
            credential=credential,
            port=model.port,
            options=model.adapter_options,
        )

    def _send_command(
        self, command: str, timeout: Optional[float], is_answer: bool
    ) -> str:
        """Send a command and return its output, with the prompt that ends it."""
        # Another mode, such as configuration, changes what follows the name.
        name = re.escape(self.connection.base_prompt)
        end = rf"(?m:^){name}[^\n>#$%]{{0,60}}[>#$%][ \t]*\Z|{QUESTION}"
        if not is_answer:
            # Finding the prompt sends a return, which would be the answer.
            end = f"{re.escape(self.connection.find_prompt().strip())}|{end}"

        return self.connection.send_command(
            command,
            expect_string=end,
            # A device can act on an answer without echoing it.
            cmd_verify=not is_answer,
            strip_prompt=False,
            **self._read_limit(timeout),
        )

    @staticmethod
    def _read_limit(timeout: Optional[float]) -> dict[str, float]:
        """The argument that limits one command's output.

        Passed with each command because read_timeout_override also applies
        while logging in, where drivers depend on their own short limits. When
        that option is set, Netmiko uses it instead of this.
        """
        return {"read_timeout": timeout} if timeout else {}

    def _send_commands(
        self, commands: list[str], timeout: Optional[float]
    ) -> dict[str, str]:
        if self.connection is None:
            raise TomException("Connection not initialized")
        results = {}
        asked = False

        for command, key in zip(commands, result_keys(commands)):
            try:
                output = self._send_command(command, timeout, is_answer=asked)
            except ReadTimeout as e:
                raise ReadTimeout(
                    f"{command!r} did not finish. Commands completed before it: "
                    f"{len(results)} of {len(commands)}"
                ) from e
            asked = re.search(QUESTION, output) is not None
            if not asked:
                output = self.connection.strip_prompt(output)
            results[key] = output.strip()

        return results

    def _send_configs(self, config_lines: list[str], timeout: Optional[float]) -> str:
        if self.connection is None:
            raise TomException("Connection not initialized")
        return self.connection.send_config_set(
            config_lines, **self._read_limit(timeout)
        )

    async def send_commands(
        self, commands: list[str], timeout: Optional[float] = None
    ) -> dict[str, str]:
        """Run commands and return the output of each.

        A command's output also ends where the device asks for confirmation. The
        next command is then the answer.

        :param timeout: Seconds to wait for each command's output, unless the
            device's read_timeout_override says otherwise. Netmiko's own limit
            applies without either.
        """
        return await asyncio.to_thread(self._send_commands, commands, timeout)

    async def send_configs(
        self, config_lines: list[str], timeout: Optional[float] = None
    ) -> str:
        """Send a list of configuration lines to the device.
        returns the full transcript of the configuration session.

        :param timeout: As for send_commands, for each line
        """
        return await asyncio.to_thread(self._send_configs, config_lines, timeout)
