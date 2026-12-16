from typing import Literal, Union, Optional, Any, Dict

from pydantic import BaseModel, ConfigDict, Field


class StoredCredential(BaseModel):
    type: Literal["stored"] = "stored"
    credential_id: str


class InlineSSHCredential(BaseModel):
    type: Literal["inlineSSH"] = "inlineSSH"
    username: str
    password: str = Field(None, repr=False)


CredentialSource = StoredCredential | InlineSSHCredential


class NetmikoAdapterOptions(BaseModel):
    """Per-device connection options for the Netmiko adapter.

    Unknown options are rejected. Apart from ``password_as_secret``, each
    option is passed to Netmiko's ``ConnectHandler`` under the same name.
    """

    model_config = ConfigDict(extra="forbid")

    conn_timeout: Optional[float] = Field(
        default=None,
        gt=0,
        description="Seconds to wait for the TCP connection, and again for the "
        "SSH handshake up to login",
    )
    auth_timeout: Optional[float] = Field(
        default=None, gt=0, description="Seconds to wait for authentication"
    )
    banner_timeout: Optional[float] = Field(
        default=None, gt=0, description="Seconds to wait for the SSH banner"
    )
    read_timeout_override: Optional[float] = Field(
        default=None, gt=0, description="Seconds to wait for each command's output"
    )
    global_delay_factor: Optional[float] = Field(
        default=None, gt=0, description="Multiplier for Netmiko's internal delays"
    )
    fast_cli: Optional[bool] = Field(
        default=None, description="Netmiko fast_cli mode"
    )
    global_cmd_verify: Optional[bool] = Field(
        default=None, description="Whether Netmiko waits for each command to be echoed"
    )
    disabled_algorithms: Optional[Dict[str, list[str]]] = Field(
        default=None,
        description="SSH algorithms Paramiko must not use, by category: "
        "kex, ciphers, macs, keys, pubkeys",
    )
    password_as_secret: bool = Field(
        default=False, description="Use the login password as the enable secret"
    )

    def connection_args(self) -> Dict[str, Any]:
        """The options that are ConnectHandler arguments, omitting unset ones."""
        return self.model_dump(exclude_none=True, exclude={"password_as_secret"})


_ASYNCSSH_OPTIONS = ("kex_algs", "encryption_algs", "mac_algs", "server_host_key_algs")


class ScrapliAdapterOptions(BaseModel):
    """Per-device connection options for the Scrapli adapter.

    Unknown options are rejected. The timeouts are passed to the Scrapli
    driver under the same names. The ``*_algs`` options are passed to asyncssh.
    """

    model_config = ConfigDict(extra="forbid")

    timeout_socket: Optional[float] = Field(
        default=None, gt=0, description="Seconds to wait for the TCP connection"
    )
    timeout_transport: Optional[float] = Field(
        default=None, gt=0, description="Seconds to wait on the SSH transport"
    )
    timeout_ops: Optional[float] = Field(
        default=None, gt=0, description="Seconds to wait for each command's output"
    )
    kex_algs: Optional[list[str]] = Field(
        default=None, description="Key exchange algorithms to offer"
    )
    encryption_algs: Optional[list[str]] = Field(
        default=None, description="Encryption algorithms to offer"
    )
    mac_algs: Optional[list[str]] = Field(
        default=None, description="MAC algorithms to offer"
    )
    server_host_key_algs: Optional[list[str]] = Field(
        default=None, description="Server host key algorithms to accept"
    )
    password_as_secret: bool = Field(
        default=False, description="Use the login password as the enable secret"
    )

    def connection_args(self) -> Dict[str, Any]:
        """The options as Scrapli driver arguments, omitting unset ones."""
        set_options = self.model_dump(exclude_none=True, exclude={"password_as_secret"})
        asyncssh_options = {
            name: set_options.pop(name)
            for name in _ASYNCSSH_OPTIONS
            if name in set_options
        }
        if asyncssh_options:
            set_options["transport_options"] = {"asyncssh": asyncssh_options}
        return set_options


ADAPTER_OPTIONS_MODELS: Dict[str, type[BaseModel]] = {
    "netmiko": NetmikoAdapterOptions,
    "scrapli": ScrapliAdapterOptions,
}


def device_label(host: str, port: int, device_name: Optional[str] = None) -> str:
    """How log lines identify a device: its inventory name, when the job came
    from inventory, and the address the worker connects to."""
    address = f"{host}:{port}"
    return f"{device_name} ({address})" if device_name else address


class NetmikoSendCommandModel(BaseModel):
    host: str
    port: int
    device_name: Optional[str] = None
    device_type: str
    commands: list[str]
    credential: CredentialSource = Field(discriminator="type")
    use_cache: bool = True
    cache_refresh: bool = False
    cache_ttl: Optional[int] = None
    adapter_options: NetmikoAdapterOptions = Field(default_factory=NetmikoAdapterOptions)
    max_queue_wait: int = 300


class NetmikoSendConfigModel(BaseModel):
    host: str
    port: int
    device_name: Optional[str] = None
    device_type: str
    config_commands: list[str]
    credential: CredentialSource = Field(discriminator="type")
    adapter_options: NetmikoAdapterOptions = Field(default_factory=NetmikoAdapterOptions)
    max_queue_wait: int = 300


class ScrapliSendCommandModel(BaseModel):
    host: str
    port: int
    device_name: Optional[str] = None
    device_type: str
    commands: list[str]
    credential: CredentialSource = Field(discriminator="type")
    use_cache: bool = True
    cache_refresh: bool = False
    cache_ttl: Optional[int] = None
    adapter_options: ScrapliAdapterOptions = Field(default_factory=ScrapliAdapterOptions)
    max_queue_wait: int = 300


class ScrapliSendConfigModel(BaseModel):
    host: str
    port: int
    device_name: Optional[str] = None
    device_type: str
    config_commands: list[str]
    credential: CredentialSource = Field(discriminator="type")
    adapter_options: ScrapliAdapterOptions = Field(default_factory=ScrapliAdapterOptions)
    max_queue_wait: int = 300


class CacheMetadata(BaseModel):
    """Metadata about cache usage for command execution."""
    cache_status: Literal["hit", "miss", "partial", "disabled"]
    commands: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="Per-command cache information"
    )
    
    class Config:
        json_schema_extra = {
            "example": {
                "cache_status": "partial",
                "commands": {
                    "show version": {
                        "cache_status": "hit",
                        "cached_at": "2024-01-01T10:00:00Z",
                        "age_seconds": 120.5,
                        "ttl": 300
                    },
                    "show interfaces": {
                        "cache_status": "miss"
                    }
                }
            }
        }


class CommandExecutionResult(BaseModel):
    """Result from executing commands on a network device.
    
    This model is used by workers to return structured results with metadata,
    and by the controller to parse and validate those results.
    """
    data: Dict[str, str] = Field(
        description="Command outputs keyed by command string"
    )
    meta: Dict[str, Any] = Field(
        default_factory=dict,
        description="Metadata about the execution (cache info, timing, etc.)"
    )
    
    @property
    def cache_metadata(self) -> Optional[CacheMetadata]:
        """Extract cache metadata if present."""
        cache_data = self.meta.get("cache")
        if cache_data:
            return CacheMetadata(**cache_data)
        return None
    
    @property
    def cache_status(self) -> str:
        """Get overall cache status."""
        cache_meta = self.cache_metadata
        return cache_meta.cache_status if cache_meta else "disabled"
    
    def get_command_output(self, command: str) -> Optional[str]:
        """Get output for a specific command."""
        return self.data.get(command)
    
    def was_cached(self, command: str) -> bool:
        """Check if a specific command result came from cache."""
        cache_meta = self.cache_metadata
        if not cache_meta:
            return False
        cmd_info = cache_meta.commands.get(command, {})
        return cmd_info.get("cache_status") == "hit"
    
    class Config:
        json_schema_extra = {
            "example": {
                "data": {
                    "show version": "Cisco IOS XE Software...",
                    "show interfaces": "GigabitEthernet0/0 is up..."
                },
                "meta": {
                    "cache": {
                        "cache_status": "partial",
                        "commands": {
                            "show version": {
                                "cache_status": "hit",
                                "cached_at": "2024-01-01T10:00:00Z",
                                "age_seconds": 120.5
                            },
                            "show interfaces": {
                                "cache_status": "miss"
                            }
                        }
                    },
                    "execution_time": 2.5,
                    "device": "router1"
                }
            }
        }


class ConfigExecutionResult(BaseModel):
    """Result from executing config commands on a network device."""
    transcript: str  # raw session output
    class Config:
        json_schema_extra = {
            "example": {
                "transcript": "router1#show version\nCisco IOS XE Software, Version 16.12.01b...",
            }
        }
