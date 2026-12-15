from typing import Literal, Optional, Dict, Any, List, Union
import json
import re

import saq
from pydantic import BaseModel, Field
from tom_shared.command_results import result_keys
from tom_shared.models import CommandExecutionResult


def summarize_error(error: Optional[str]) -> Optional[str]:
    """Why a job failed, in one line, from the traceback the worker left.

    A library's message can run to many lines, with the cause near the top, so
    the last line of the traceback is often advice rather than the reason.
    """
    if not error or not error.strip():
        return None

    # The exception follows the last traceback's indented stack frames.
    lines = error.split("Traceback (most recent call last):")[-1].splitlines()
    while lines and (not lines[0].strip() or lines[0].startswith(" ")):
        lines.pop(0)
    message = [line.strip() for line in lines if line.strip()]
    if not message:
        return error.strip().splitlines()[-1][:300]

    name, separator, reason = message[0].partition(":")
    if not re.fullmatch(r"[\w.]+", name):
        return message[0][:300]
    if name.split(".")[-1] in ("TimeoutError", "CancelledError") and not reason:
        return "Not finished within the request's timeout"

    reason = reason.strip()
    for line in message[1:]:
        if reason and not reason.endswith(":"):
            break
        reason = f"{reason} {line}".strip()
    return (reason or name.split(".")[-1])[:300]


class JobResponse(BaseModel):
    """Response wrapper for all job-based operations.

    This provides a consistent envelope for all job responses, whether the job
    is queued (wait=false) or completed (wait=true), and whether output is
    raw or parsed.

    The result field structure when job is COMPLETE:
    {
        "data": {
            "command1": <output>,  # string if raw, list/dict if parsed
            "command2": <output>,
            ...
        },
        "meta": {
            "cache": {...}  # cache metadata if available
        }
    }
    """

    job_id: str
    status: Literal[
        "NEW", "QUEUED", "ACTIVE", "COMPLETE", "FAILED", "ABORTED", "ABORTING"
    ]
    result: Optional[str | dict] = None
    group: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None  # Store job args for parsing
    attempts: int = 0
    error: Optional[str] = None
    error_summary: Optional[str] = Field(
        None, description="Why the job failed, in one line"
    )

    @classmethod
    def from_job(cls, job) -> "JobResponse":
        if job is None:
            return cls(
                job_id="",
                status="NEW",
                result=None,
            )

        # Extract metadata from job kwargs if available
        metadata = None
        if hasattr(job, "kwargs") and job.kwargs:
            try:
                # job.kwargs contains our args as JSON string
                if "json" in job.kwargs:
                    metadata = json.loads(job.kwargs["json"])
                    (metadata.get("credential") or {}).pop("password", None)
            except (json.JSONDecodeError, KeyError):
                pass

        return cls(
            job_id=job.key,
            status=job.status.name,
            result=job.result,
            metadata=metadata,
            attempts=getattr(job, "attempts", 0),
            error=getattr(job, "error", None),
            error_summary=summarize_error(getattr(job, "error", None)),
        )

    @classmethod
    async def from_job_id(cls, job_id: str, queue: saq.Queue) -> "JobResponse":
        job = await queue.job(job_id)
        return cls.from_job(job)

    @property
    def command_data(self) -> Optional[Dict[str, str]]:
        """Get command outputs from result."""
        if isinstance(self.result, dict) and "data" in self.result:
            return self.result["data"]
        return None

    @property
    def cache_metadata(self) -> Optional[dict]:
        """Get cache metadata if available."""
        if isinstance(self.result, dict) and "meta" in self.result:
            return self.result["meta"].get("cache")
        return None

    def get_command_output(self, command: str) -> Optional[str]:
        """Get output for a specific command."""
        data = self.command_data
        if data:
            return data.get(command)
        return None

    def with_parsed_result(self, parsed_data: Dict[str, Any]) -> "JobResponse":
        """Return a new JobResponse with parsed data in the result.

        This replaces the raw command output in result.data with parsed output,
        preserving all other job metadata (job_id, status, attempts, etc.)
        and result metadata (cache info, etc.)

        Args:
            parsed_data: Dict mapping command -> parsed output

        Returns:
            New JobResponse with parsed data in result.data
        """
        # Preserve existing meta if present
        meta = {}
        if isinstance(self.result, dict) and "meta" in self.result:
            meta = self.result["meta"]

        new_result = {"data": parsed_data, "meta": meta}

        return JobResponse(
            job_id=self.job_id,
            status=self.status,
            result=new_result,
            group=self.group,
            metadata=self.metadata,
            attempts=self.attempts,
            error=self.error,
            error_summary=self.error_summary,
        )

    def output_in_order(self, commands: List[str]) -> List[str]:
        """The output of each command, including one that was sent twice."""
        data = self.command_data or {}
        # Output from the cache is there once, however often it was asked for.
        return [
            data.get(key, data.get(command, ""))
            for command, key in zip(commands, result_keys(commands))
        ]


class DeviceOverrides(BaseModel):
    """What a device request can say about the device, over its inventory."""

    adapter: Optional[Literal["netmiko", "scrapli"]] = Field(
        None, description="Adapter to use instead of the device's from inventory"
    )
    adapter_driver: Optional[str] = Field(
        None,
        description="Driver to use instead of the device's from inventory. With "
        "this and credential_id (or username and password), the device need not be "
        "in inventory: its name is then taken as the address to connect to.",
    )
    credential_id: Optional[str] = Field(
        None,
        description="Stored credential to use instead of the device's from inventory",
    )


class SendCommandRequest(DeviceOverrides):
    """Request body for sending a single command to a device."""

    command: str = Field(..., description="The command to execute")
    wait: bool = Field(False, description="Wait for job completion")
    raw_output: bool = Field(
        False,
        description="Return raw command output as plain text. This opts out of the "
        "standard JobResponse envelope - you get just the raw device output as "
        "text/plain. Requires wait=True. Errors return appropriate HTTP status "
        "codes with plain text error messages. Mutually exclusive with parse.",
    )
    parse: bool = Field(False, description="Parse output using specified parser")
    parser: Literal["textfsm", "ttp"] = Field("textfsm", description="Parser to use")
    template: Optional[str] = Field(
        None, description="Explicit template name for parsing"
    )
    template_source: Optional[str] = Field(
        None,
        description="Where to load template from. For textfsm: 'custom' or 'ntc'. "
        "For ttp: 'custom' or 'ttp_templates'. If not specified, checks custom first, "
        "then falls back to library templates.",
    )
    include_raw: bool = Field(False, description="Include raw output along with parsed")
    timeout: int = Field(
        10,
        description="Seconds each attempt may spend on the device, including connecting. "
        "With wait=true, also how long the request waits for a result.",
    )
    retries: int = Field(
        3,
        description="Number of times to try the command in all, when it fails for a reason that may pass. Use 1 for a command that must not run twice.",
    )
    use_cache: bool = Field(False, description="Use cache for command results")
    cache_ttl: Optional[int] = Field(None, description="Cache TTL in seconds")
    cache_refresh: bool = Field(False, description="Force refresh cache")
    adapter_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Connection options for this request. They are added to the "
        "device's options from inventory, and replace those with the same name.",
    )
    # Optional credentials override
    username: Optional[str] = Field(
        None, description="Override username (requires password)"
    )
    password: Optional[str] = Field(
        None, description="Override password (requires username)"
    )


class RawCommandRequest(BaseModel):
    """Request body for raw command endpoints (no inventory lookup)."""

    host: str = Field(..., description="Device hostname or IP")
    device_type: str = Field(
        ..., description="Device type (e.g., cisco_ios, arista_eos)"
    )
    command: str = Field(..., description="The command to execute")
    port: int = Field(22, description="SSH port")
    adapter_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Connection options for the adapter, as documented for "
        "inventory. Unknown options are rejected.",
    )
    wait: bool = Field(False, description="Wait for job completion")
    timeout: int = Field(
        10,
        description="Seconds each attempt may spend on the device, including connecting. "
        "With wait=true, also how long the request waits for a result.",
    )
    # Output mode
    raw_output: bool = Field(
        False,
        description="Return raw command output as plain text. This opts out of the "
        "standard JobResponse envelope - you get just the raw device output as "
        "text/plain. Requires wait=True. Errors return appropriate HTTP status "
        "codes with plain text error messages. Mutually exclusive with parse.",
    )
    # Parsing options
    parse: bool = Field(False, description="Parse output using specified parser")
    parser: Literal["textfsm", "ttp"] = Field("textfsm", description="Parser to use")
    template: Optional[str] = Field(
        None, description="Explicit template name for parsing"
    )
    template_source: Optional[str] = Field(
        None,
        description="Where to load template from. For textfsm: 'custom' or 'ntc'. "
        "For ttp: 'custom' or 'ttp_templates'. If not specified, checks custom first, "
        "then falls back to library templates.",
    )
    include_raw: bool = Field(False, description="Include raw output along with parsed")
    # Caching options
    use_cache: bool = Field(False, description="Use cache for command results")
    cache_ttl: Optional[int] = Field(None, description="Cache TTL in seconds")
    cache_refresh: bool = Field(False, description="Force refresh cache")
    # Credentials - must provide either credential_id or username+password
    credential_id: Optional[str] = Field(None, description="Stored credential ID")
    username: Optional[str] = Field(
        None, description="SSH username (requires password)"
    )
    password: Optional[str] = Field(
        None, description="SSH password (requires username)"
    )


class CommandSpec(BaseModel):
    """Specification for a single command with optional parsing configuration."""

    command: str = Field(..., description="The command to execute")
    parse: Optional[bool] = Field(
        None, description="Whether to parse this command's output"
    )
    parser: Optional[Literal["textfsm", "ttp"]] = Field(
        None, description="Parser to use for this command"
    )
    template: Optional[str] = Field(
        None, description="Explicit template to use for parsing this command"
    )
    template_source: Optional[str] = Field(
        None,
        description="Where to load template from. For textfsm: 'custom' or 'ntc'. "
        "For ttp: 'custom' or 'ttp_templates'.",
    )
    include_raw: Optional[bool] = Field(
        None, description="Include raw output along with parsed result"
    )


class SendCommandsRequest(DeviceOverrides):
    """Request body for sending multiple commands with per-command configuration."""

    commands: Union[List[str], List[CommandSpec]] = Field(
        ...,
        description="List of commands to execute. Can be strings for simple execution "
        "or CommandSpec objects for per-command configuration",
    )
    # Global defaults that can be overridden per command
    raw_output: bool = Field(
        False,
        description="Return raw command output as plain text. This opts out of the "
        "standard JobResponse envelope - you get the raw device output for all "
        "commands concatenated as text/plain. Requires wait=True. Errors return "
        "appropriate HTTP status codes with plain text error messages. Mutually "
        "exclusive with parse.",
    )
    parse: bool = Field(False, description="Default: whether to parse command outputs")
    parser: Literal["textfsm", "ttp"] = Field(
        "textfsm", description="Default parser to use"
    )
    template_source: Optional[str] = Field(
        None,
        description="Default template source. For textfsm: 'custom' or 'ntc'. "
        "For ttp: 'custom' or 'ttp_templates'.",
    )
    include_raw: bool = Field(
        False, description="Default: include raw output with parsed"
    )
    wait: bool = Field(False, description="Wait for job completion")
    timeout: int = Field(
        10,
        description="Seconds each attempt may spend on the device, including connecting. "
        "With wait=true, also how long the request waits for a result.",
    )
    retries: int = Field(
        3,
        description="Number of times to try the commands in all, when they fail for a reason that may pass (network errors, command timeouts, etc.). Use 1 for commands that must not run twice. Waiting for a busy device does not count.",
    )
    max_queue_wait: int = Field(
        300,
        description="Maximum total seconds to wait for device semaphore acquisition across all retry attempts",
    )
    use_cache: bool = Field(True, description="Use cache for command results")
    cache_refresh: bool = Field(False, description="Force refresh cache")
    cache_ttl: Optional[int] = Field(None, description="Cache TTL in seconds")
    adapter_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Connection options for this request. They are added to the "
        "device's options from inventory, and replace those with the same name.",
    )
    # Optional credentials override
    username: Optional[str] = Field(
        None, description="Override username (requires password)"
    )
    password: Optional[str] = Field(
        None, description="Override password (requires username)"
    )

    def get_normalized_commands(self) -> List[CommandSpec]:
        """Convert all commands to CommandSpec format with defaults applied."""
        normalized = []
        for cmd in self.commands:
            if isinstance(cmd, str):
                # Convert string to CommandSpec with request-level defaults
                normalized.append(
                    CommandSpec(
                        command=cmd,
                        parse=self.parse,
                        parser=self.parser,
                        include_raw=self.include_raw,
                    )
                )
            else:
                # Apply defaults to any unspecified fields in CommandSpec
                if cmd.parse is None:
                    cmd.parse = self.parse
                if cmd.parser is None:
                    cmd.parser = self.parser
                if cmd.include_raw is None:
                    cmd.include_raw = self.include_raw
                normalized.append(cmd)
        return normalized


class SendConfigsRequest(DeviceOverrides):
    """Request body for sending configuration commands."""
    config_lines: list[str] = Field(..., description="List of configuration commands to apply")
    wait: bool = Field(False, description="Wait for job completion")
    timeout: int = Field(
        10,
        description="Seconds each attempt may spend on the device, including connecting. "
        "With wait=true, also how long the request waits for a result.",
    )
    retries: int = Field(3, description="Number of times to try in all, when it fails for a reason that may pass. Use 1 to never apply the lines twice.")
    max_queue_wait: int = Field(300, description="Maximum total seconds to wait for device semaphore acquisition across all retry attempts")
    adapter_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Connection options for this request. They are added to the "
        "device's options from inventory, and replace those with the same name.",
    )
    username: Optional[str] = Field(None, description="Override username (requires password)")
    password: Optional[str] = Field(None, description="Override password (requires username)")
