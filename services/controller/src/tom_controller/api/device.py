import logging
from dataclasses import dataclass
from typing import Any, List, Optional, Union

import saq
from fastapi import APIRouter, Depends
from pydantic import ValidationError
from fastapi.responses import PlainTextResponse
from starlette.requests import Request

from tom_shared.command_results import result_keys
from tom_shared.models import NetmikoSendCommandModel, ScrapliSendCommandModel
from tom_shared.models.models import (
    InlineSSHCredential,
    StoredCredential,
    NetmikoSendConfigModel,
    ScrapliSendConfigModel,
)
from tom_controller.api.helpers import enqueue_job, plain_text_failure
from tom_controller.api.inventory import get_inventory_store
from tom_controller.api.models import (
    DeviceOverrides,
    JobResponse,
    SendCommandRequest,
    SendCommandsRequest,
    SendConfigsRequest,
    CommandSpec,
)
from tom_controller.exceptions import (
    TomJobEnqueueError,
    TomNotFoundException,
    TomException,
    TomValidationException,
)
from tom_controller.inventory.inventory import InventoryStore, DeviceConfig
from tom_controller.inventory.lookup import find_device
from tom_controller.parsing import parse_output
from tom_controller.validation import adapter_options_problem, describe_validation_error

logger = logging.getLogger(__name__)

router = APIRouter(tags=["device"])


# -----------------------------------------------------------------------------
# Helper functions for response handling
# -----------------------------------------------------------------------------


def _raise_or_plain(
    message: str,
    status_code: int,
    raw_output: bool,
    exception_class: type = TomException,
) -> PlainTextResponse:
    """Either raise an exception or return a PlainTextResponse based on raw_output mode."""
    if raw_output:
        return PlainTextResponse(content=message, status_code=status_code)
    raise exception_class(message)


# -----------------------------------------------------------------------------
# Job execution helpers
# -----------------------------------------------------------------------------


@dataclass
class JobExecutionParams:
    """Parameters for executing a command job."""

    queue: saq.Queue
    device_config: DeviceConfig
    commands: List[str]
    credential: Union[StoredCredential, InlineSSHCredential]
    use_cache: bool
    cache_refresh: bool
    cache_ttl: Optional[int]
    wait: bool
    timeout: int
    retries: int = 3
    max_queue_wait: int = 300


@dataclass
class ConfigJobExecutionParams:
    queue: saq.Queue
    device_config: DeviceConfig
    config_lines: list[str]
    credential: Union[StoredCredential, InlineSSHCredential]
    wait: bool
    timeout: int
    retries: int = 3
    max_queue_wait: int = 300


async def _device_for_request(
    inventory_store: InventoryStore, device_name: str, body: DeviceOverrides
) -> DeviceConfig:
    """The device's configuration from inventory, with what the request changes.

    A request that says how to log in and which driver to use can name a host
    that is not in inventory.
    """
    inline_login = body.username is not None and body.password is not None
    reachable_without_inventory = body.adapter_driver is not None and (
        body.credential_id is not None or inline_login
    )

    device_config = await find_device(
        inventory_store, device_name, exact=reachable_without_inventory
    )
    if device_config is not None:
        overrides = body.model_dump(
            include=set(DeviceOverrides.model_fields), exclude_none=True
        )
        device_config = device_config.model_copy(update=overrides)
    elif reachable_without_inventory:
        device_config = DeviceConfig(
            adapter=body.adapter or "netmiko",
            adapter_driver=body.adapter_driver,
            host=device_name,
            credential_id=body.credential_id or "",
        )
    else:
        raise TomNotFoundException(
            f"Device '{device_name}' not found in inventory. To connect to a host "
            "that is not in it, send adapter_driver and credential_id."
        )

    return _with_request_options(device_config, body.adapter_options)


def _with_request_options(
    device_config: DeviceConfig, options: dict[str, Any]
) -> DeviceConfig:
    """The device's configuration with a request's adapter options applied.

    The request's options are checked on their own, so that an error says
    whether the request or the inventory is at fault.
    """
    if not options:
        return device_config
    if problem := adapter_options_problem(device_config.adapter, options):
        raise TomValidationException(f"Invalid request: {problem}")
    return device_config.model_copy(
        update={"adapter_options": {**device_config.adapter_options, **options}}
    )


async def _execute_device_job(
    params: JobExecutionParams,
    device_name: str,
    raw_output: bool,
) -> Union[JobResponse, PlainTextResponse]:
    """Execute a job on a device, handling adapter selection and error responses.

    Returns JobResponse on success, or PlainTextResponse for errors in raw_output mode.
    Raises TomException for errors when not in raw_output mode.
    """
    adapter = params.device_config.adapter

    kwargs = {
        "host": params.device_config.host,
        "device_name": device_name,
        "device_type": params.device_config.adapter_driver,
        "commands": params.commands,
        "credential": params.credential,
        "port": params.device_config.port,
        "use_cache": params.use_cache,
        "cache_refresh": params.cache_refresh,
        "cache_ttl": params.cache_ttl,
        "max_queue_wait": params.max_queue_wait,
        "adapter_options": params.device_config.adapter_options,
    }

    try:
        if adapter == "netmiko":
            args = NetmikoSendCommandModel(**kwargs)
            job_function = "send_commands_netmiko"
        elif adapter == "scrapli":
            args = ScrapliSendCommandModel(**kwargs)
            job_function = "send_commands_scrapli"
        else:
            return _raise_or_plain(
                f"Unknown adapter type: {adapter}",
                500,
                raw_output,
            )
    except ValidationError as e:
        return _raise_or_plain(
            f"Inventory entry for '{device_name}' is invalid: "
            f"{describe_validation_error(e)}",
            500,
            raw_output,
        )

    try:
        response = await enqueue_job(
            params.queue,
            job_function,
            args,
            wait=params.wait,
            timeout=params.timeout,
            retries=params.retries,
            max_queue_wait=params.max_queue_wait,
            job_label=device_name,
        )
    except TomJobEnqueueError as e:
        return _raise_or_plain(str(e), 500, raw_output)

    return response


async def _execute_config_device_job(
    params: ConfigJobExecutionParams,
    device_name: str,
) -> Union[JobResponse, PlainTextResponse]:
    """Execute a job on a device, handling adapter selection and error responses."""
    adapter = params.device_config.adapter
    kwargs = {
        "host": params.device_config.host,
        "device_name": device_name,
        "device_type": params.device_config.adapter_driver,
        "config_commands": params.config_lines,
        "credential": params.credential,
        "port": params.device_config.port,
        "max_queue_wait": params.max_queue_wait,
        "adapter_options": params.device_config.adapter_options,
    }
    try:
        if adapter == "netmiko":
            args = NetmikoSendConfigModel(**kwargs)
            job_function = "send_configs_netmiko"
        elif adapter == "scrapli":
            args = ScrapliSendConfigModel(**kwargs)
            job_function = "send_configs_scrapli"
        else:
            return _raise_or_plain(
                f"Unknown adapter type: {adapter}",
                500,
                False,
            )
    except ValidationError as e:
        return _raise_or_plain(
            f"Inventory entry for '{device_name}' is invalid: "
            f"{describe_validation_error(e)}",
            500,
            False,
        )

    try:
        response = await enqueue_job(
            params.queue,
            job_function,
            args,
            wait=params.wait,
            timeout=params.timeout,
            retries=params.retries,
            max_queue_wait=params.max_queue_wait,
            job_label=device_name,
        )
    except TomJobEnqueueError as e:
        return _raise_or_plain(str(e), 500, False)

    return response


def _handle_job_completion_logging(
    response: JobResponse, device_name: str, command_desc: str
) -> None:
    """Log job completion status."""
    if response.status == "FAILED":
        logger.error(
            f"Device {command_desc} FAILED for {device_name}: "
            f"{response.error[:200] if response.error else 'Unknown error'}"
        )
    elif response.status == "COMPLETE":
        logger.info(
            f"Device {command_desc} completed for {device_name} after "
            f"{response.attempts} attempt(s)"
        )


def _format_raw_output_single(response: JobResponse, command: str) -> PlainTextResponse:
    """Format response as plain text for a single command."""
    output = response.get_command_output(command)
    return PlainTextResponse(content=output or "")


def _format_raw_output_multi(
    response: JobResponse, commands: List[str]
) -> PlainTextResponse:
    """Format response as plain text for multiple commands."""
    outputs = zip(commands, response.output_in_order(commands))
    return PlainTextResponse(
        content="\n\n".join(f"### {cmd} ###\n{output}" for cmd, output in outputs)
    )


# -----------------------------------------------------------------------------
# API Endpoints
# -----------------------------------------------------------------------------


@router.post("/device/{device_name}/send_command", response_model=None)
async def send_inventory_command(
    request: Request,
    device_name: str,
    body: SendCommandRequest,
    inventory_store: InventoryStore = Depends(get_inventory_store),
) -> Union[JobResponse, PlainTextResponse]:
    """Send a single command to a device from inventory.

    By default, returns a JobResponse envelope containing:
    - job_id: Unique identifier for the job
    - status: Job status (QUEUED, COMPLETE, FAILED, etc.)
    - result: When complete, contains {"data": {...}, "meta": {...}}
    - attempts: Number of execution attempts
    - error: Error message if failed

    When wait=true and parse=true, the command output in result.data will be
    the parsed structured data instead of raw text.

    When wait=true, a 200 response may contain a non-complete status (e.g.
    ACTIVE, QUEUED) if the wait timed out. The job was accepted and may still
    complete. Callers should check the `status` field rather than assuming a
    200 means the job completed.

    **Raw Output Mode** (raw_output=true):
    Opts out of the JobResponse envelope entirely. Returns plain text
    (text/plain) with just the device output. Requires wait=true.
    Errors return appropriate HTTP status codes with plain text messages:
    - 404: Device not found
    - 500: Failed to submit job to queue (infrastructure error)
    - 502: Device command execution failed
    - 504: No result within the timeout. The job may still run.
    """
    logger.info(f"Device command request: {device_name} - {body.command[:50]}...")

    # Get device config
    try:
        device_config = await _device_for_request(inventory_store, device_name, body)
    except TomNotFoundException as e:
        return _raise_or_plain(
            str(e), 404, body.raw_output, TomNotFoundException
        )
    except TomValidationException as e:
        return _raise_or_plain(
            str(e), 400, body.raw_output, TomValidationException
        )

    # Build credential
    if body.username is not None and body.password is not None:
        credential: Union[StoredCredential, InlineSSHCredential] = InlineSSHCredential(
            username=body.username, password=body.password
        )
    else:
        credential = StoredCredential(credential_id=device_config.credential_id)

    # Execute job
    params = JobExecutionParams(
        queue=request.app.state.queue,
        device_config=device_config,
        commands=[body.command],
        credential=credential,
        use_cache=body.use_cache,
        cache_refresh=body.cache_refresh,
        cache_ttl=body.cache_ttl,
        wait=body.wait,
        timeout=body.timeout,
        retries=body.retries,
    )

    result = await _execute_device_job(params, device_name, body.raw_output)

    # If we got a PlainTextResponse (error in raw_output mode), return it
    if isinstance(result, PlainTextResponse):
        return result

    response = result

    # Handle completed job
    if body.wait:
        _handle_job_completion_logging(response, device_name, "command")

        # Raw output mode - return plain text
        if body.raw_output:
            if failure := plain_text_failure(response):
                return failure
            return _format_raw_output_single(response, body.command)

        # Parse mode - parse and wrap in JobResponse
        if body.parse and response.status == "COMPLETE":
            raw_output = response.get_command_output(body.command) or ""
            parsed_result = parse_output(
                raw_output=raw_output,
                settings=request.app.state.settings,
                device_type=device_config.adapter_driver,
                command=body.command,
                template=body.template,
                template_source=body.template_source,
                include_raw=body.include_raw,
                parser_type=body.parser,
            )
            return response.with_parsed_result({body.command: parsed_result})

    return response


@router.post("/device/{device_name}/send_commands", response_model=None)
async def send_inventory_commands(
    request: Request,
    device_name: str,
    body: SendCommandsRequest,
    inventory_store: InventoryStore = Depends(get_inventory_store),
) -> Union[JobResponse, PlainTextResponse]:
    """Send multiple commands to a device with per-command parsing configuration.

    By default, returns a JobResponse envelope containing:
    - job_id: Unique identifier for the job
    - status: Job status (QUEUED, COMPLETE, FAILED, etc.)
    - result: When complete, contains {"data": {...}, "meta": {...}}
    - attempts: Number of execution attempts
    - error: Error message if failed

    When wait=true, a 200 response may contain a non-complete status (e.g.
    ACTIVE, QUEUED) if the wait timed out. The job was accepted and may still
    complete. Callers should check the `status` field rather than assuming a
    200 means the job completed.

    **Raw Output Mode** (raw_output=true):
    Opts out of the JobResponse envelope entirely. Returns plain text
    (text/plain) with all command outputs concatenated (separated by newlines).
    Requires wait=true. Errors return appropriate HTTP status codes with
    plain text messages:
    - 404: Device not found
    - 500: Failed to submit job to queue (infrastructure error)
    - 502: Device command execution failed
    - 504: No result within the timeout. The job may still run.

    This endpoint supports both simple and advanced command execution:

    1. Simple mode: Pass a list of command strings
    2. Advanced mode: Pass CommandSpec objects with per-command parsing config

    Examples:
        Simple (all commands use same settings):
        ```json
        {
            "commands": ["show version", "show ip int brief"],
            "wait": true,
            "parse": true
        }
        ```

        Advanced (per-command control):
        ```json
        {
            "commands": [
                {
                    "command": "show version",
                    "parse": true,
                    "template": "custom_version.textfsm"
                },
                {
                    "command": "show ip int brief",
                    "parse": true
                },
                {
                    "command": "show running-config",
                    "parse": false
                }
            ],
            "wait": true
        }
        ```

        Raw output mode:
        ```json
        {
            "commands": ["show version", "show ip int brief"],
            "wait": true,
            "raw_output": true
        }
        ```
    """
    # Get device config
    try:
        device_config = await _device_for_request(inventory_store, device_name, body)
    except TomNotFoundException as e:
        return _raise_or_plain(
            str(e), 404, body.raw_output, TomNotFoundException
        )
    except TomValidationException as e:
        return _raise_or_plain(
            str(e), 400, body.raw_output, TomValidationException
        )

    # Build credential
    if body.username is not None and body.password is not None:
        credential: Union[StoredCredential, InlineSSHCredential] = InlineSSHCredential(
            username=body.username, password=body.password
        )
    else:
        credential = StoredCredential(credential_id=device_config.credential_id)

    # Normalize commands
    normalized_commands = body.get_normalized_commands()
    command_strings = [cmd.command for cmd in normalized_commands]
    command_specs_map = dict(zip(result_keys(command_strings), normalized_commands))

    # Execute job
    params = JobExecutionParams(
        queue=request.app.state.queue,
        device_config=device_config,
        commands=command_strings,
        credential=credential,
        use_cache=body.use_cache,
        cache_refresh=body.cache_refresh,
        cache_ttl=body.cache_ttl,
        wait=body.wait,
        timeout=body.timeout,
        retries=body.retries,
        max_queue_wait=body.max_queue_wait,
    )

    result = await _execute_device_job(params, device_name, body.raw_output)

    # If we got a PlainTextResponse (error in raw_output mode), return it
    if isinstance(result, PlainTextResponse):
        return result

    response = result

    # Handle completed job
    if body.wait:
        _handle_job_completion_logging(response, device_name, "commands")

        # Raw output mode - return concatenated plain text
        if body.raw_output:
            if failure := plain_text_failure(response):
                return failure
            return _format_raw_output_multi(response, command_strings)

        # Parse mode - parse requested commands and wrap in JobResponse
        if response.status == "COMPLETE":
            commands_to_parse = [cmd for cmd in normalized_commands if cmd.parse]

            if commands_to_parse:
                parsed_results = {}
                command_data = response.command_data

                if command_data:
                    for command_str, raw_output in command_data.items():
                        cmd_spec = command_specs_map.get(command_str)

                        if cmd_spec and cmd_spec.parse and isinstance(raw_output, str):
                            parsed_results[command_str] = parse_output(
                                raw_output=raw_output,
                                settings=request.app.state.settings,
                                device_type=device_config.adapter_driver,
                                command=cmd_spec.command,
                                template=cmd_spec.template,
                                template_source=cmd_spec.template_source,
                                include_raw=cmd_spec.include_raw or False,
                                parser_type=cmd_spec.parser or "textfsm",
                            )
                        else:
                            parsed_results[command_str] = raw_output

                return response.with_parsed_result(parsed_results)

    return response


@router.post("/device/{device_name}/send_configs", response_model=None)
async def send_inventory_configs(
    request: Request,
    device_name: str,
    body: SendConfigsRequest,
    inventory_store: InventoryStore = Depends(get_inventory_store),
) -> Union[JobResponse, PlainTextResponse]:
    """Send multiple configuration commands to a device."""

    device_config = await _device_for_request(inventory_store, device_name, body)

    # Build credential
    if body.username is not None and body.password is not None:
        credential: Union[StoredCredential, InlineSSHCredential] = InlineSSHCredential(
            username=body.username, password=body.password
        )

    else:
        credential = StoredCredential(credential_id=device_config.credential_id)

    params = ConfigJobExecutionParams(
        queue=request.app.state.queue,
        device_config=device_config,
        config_lines=body.config_lines,
        credential=credential,
        wait=body.wait,
        timeout=body.timeout,
        retries=body.retries,
        max_queue_wait=body.max_queue_wait,
    )

    result = await _execute_config_device_job(params, device_name)
    return result
