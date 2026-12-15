import asyncio
from dataclasses import dataclass, field
from typing import Any, Optional, Type

from scrapli.driver import AsyncNetworkDriver
from scrapli.driver.core import (
    AsyncEOSDriver,
    AsyncIOSXEDriver,
    AsyncNXOSDriver,
    AsyncIOSXRDriver,
    AsyncJunosDriver,
)
from scrapli.exceptions import ScrapliAuthenticationFailed, ScrapliTimeout

from tom_shared.command_results import result_keys
from tom_shared.models import (
    ScrapliAdapterOptions,
    ScrapliSendCommandModel,
    ScrapliSendConfigModel,
)
from tom_worker.credentials.credentials import SSHCredentials
from tom_worker.exceptions import TomException, AuthenticationException
from tom_worker.Plugins.base import CredentialPlugin


valid_async_drivers = {
    "cisco_iosxe": AsyncIOSXEDriver,
    "cisco_nxos": AsyncNXOSDriver,
    "cisco_iosxr": AsyncIOSXRDriver,
    "arista_eos": AsyncEOSDriver,
    "juniper_junos": AsyncJunosDriver,
}


class ScrapliAsyncAdapter:
    def __init__(
        self,
        host: str,
        port: int,
        device_type: str,
        credential: SSHCredentials,
        options: Optional[ScrapliAdapterOptions] = None,
    ):
        self.host = host
        self.port = port
        self.device_type = device_type
        self.credential = credential
        self.options = options or ScrapliAdapterOptions()
        self.connection: Optional[AsyncNetworkDriver] = None

        self._driver_class = self._resolve_driver(self.device_type)

        connection_args: dict[str, Any] = self.options.connection_args()
        if self.options.password_as_secret:
            connection_args["auth_secondary"] = self.credential.password

        # connection is created now, but doesn't touch the network until .open() is called
        self.connection = self._driver_class(
            host=self.host,
            port=self.port,
            auth_username=self.credential.username,
            auth_password=self.credential.password,
            transport="asyncssh",
            auth_strict_key=False,
            **connection_args,
        )

    @classmethod
    def _resolve_driver(cls, device_type: str) -> Type[AsyncNetworkDriver]:
        result = valid_async_drivers.get(device_type)
        if result is None:
            raise TomException(f"Device type {device_type} not supported")

        return result

    async def connect(self):
        if self.connection is not None:
            try:
                await self.connection.open()
            except BaseException as e:
                # Scrapli leaves the session open if it fails, or is cancelled,
                # between logging in and reaching a usable prompt.
                self.connection.transport.close()

                if not isinstance(e, ScrapliAuthenticationFailed):
                    raise
                # Scrapli reports a connection timeout as an authentication
                # failure. A timeout can be retried; rejected credentials cannot.
                if isinstance(e.__cause__, asyncio.TimeoutError):
                    raise ScrapliTimeout(
                        f"Timed out connecting to {self.host}:{self.port}"
                    ) from e
                raise AuthenticationException(
                    f"Authentication failed for {self.host}:{self.port} - {str(e)}"
                ) from e

    async def close(self):
        if self.connection.isalive():
            await self.connection.close()
            self.connection = None

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        if exc_type is not None:
            # Scrapli logs out at a prompt, which a device that is still
            # answering a command does not give.
            self.connection.transport.close()
        else:
            await self.close()
        return False

    @classmethod
    async def from_model(
        cls, model: ScrapliSendCommandModel|ScrapliSendConfigModel, credential_store: CredentialPlugin
    ) -> "ScrapliAsyncAdapter":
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

    def _limit_commands(self, timeout: Optional[float]) -> None:
        """Set how long to wait for each command's output from here on.

        Scrapli also limits each read from the transport, so a command that
        prints nothing for a while needs both limits raised.
        """
        limit = self.options.timeout_ops or timeout
        if limit:
            self.connection.timeout_ops = limit
            if self.options.timeout_transport is None:
                self.connection.timeout_transport = limit

    async def send_commands(
        self, commands: list[str], timeout: Optional[float] = None
    ) -> dict[str, str]:
        """Run commands and return the output of each.

        :param timeout: Seconds to wait for each command's output, unless the
            device's timeout_ops says otherwise. Scrapli's own limit applies
            without either.
        """
        if self.connection is None:
            raise TomException("Connection not initialized")
        self._limit_commands(timeout)
        results = {}
        for command, key in zip(commands, result_keys(commands)):
            result = await self.connection.send_command(command)
            results[key] = result.result

        return results

    async def send_configs(
        self, config_lines: list[str], timeout: Optional[float] = None
    ) -> str:
        """Send a list of configuration lines to the device.
        returns the full transcript of the configuration session.

        :param timeout: As for send_commands, for each line
        """
        if self.connection is None:
            raise TomException("Connection not initialized")
        self._limit_commands(timeout)

        result = await self.connection.send_configs(configs=config_lines)
        return result.result  # should be full transcript
