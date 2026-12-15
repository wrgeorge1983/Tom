"""Which device a request reaches, and what it gets back when there is no output."""

import pytest
import saq
from fastapi import FastAPI
from saq import Status
from starlette.requests import Request

from tom_controller.api.device import (
    send_inventory_command,
    send_inventory_commands,
    send_inventory_configs,
)
from tom_controller.api.helpers import plain_text_failure
from tom_controller.api.models import (
    JobResponse,
    SendCommandRequest,
    SendCommandsRequest,
    SendConfigsRequest,
    summarize_error,
)
from tom_controller.config import Settings
from tom_controller.exceptions import TomNotFoundException
from tom_controller.inventory.lookup import find_device
from tom_controller.Plugins.inventory.yaml import YamlInventoryPlugin, YamlSettings
from tom_shared.models import InlineSSHCredential, NetmikoSendCommandModel


@pytest.fixture
def inventory(tmp_path) -> YamlInventoryPlugin:
    (tmp_path / "inventory.yml").write_text("""
ROUTER1:
  adapter: netmiko
  adapter_driver: cisco_ios
  host: 192.0.2.1
  port: 2222
  credential_id: default
""")
    return YamlInventoryPlugin(
        YamlSettings(inventory_file="inventory.yml"),
        Settings(project_root=str(tmp_path)),
    )


def request_for(queue: saq.Queue) -> Request:
    app = FastAPI()
    app.state.queue = queue
    return Request({"type": "http", "app": app})


ENDPOINTS = pytest.mark.parametrize(
    ("endpoint", "request_model", "content"),
    [
        (send_inventory_command, SendCommandRequest, {"command": "show version"}),
        (send_inventory_commands, SendCommandsRequest, {"commands": ["show version"]}),
        (send_inventory_configs, SendConfigsRequest, {"config_lines": ["hostname r1"]}),
    ],
    ids=["command", "commands", "configs"],
)


class TestFindDevice:
    @pytest.mark.parametrize("target", ["ROUTER1", "router1", "192.0.2.1"])
    async def test_by_name_in_any_case_or_address(self, inventory, target):
        device = await find_device(inventory, target)

        assert (device.host, device.port) == ("192.0.2.1", 2222)

    async def test_unknown_device(self, inventory):
        assert await find_device(inventory, "router") is None

    async def test_exact_only_takes_the_name_itself(self, inventory):
        assert await find_device(inventory, "ROUTER1", exact=True)
        assert await find_device(inventory, "192.0.2.1", exact=True) is None


class TestDeviceOverrides:
    @pytest.mark.integration
    @ENDPOINTS
    async def test_request_replaces_driver_and_credential(
        self, queue, queued_job_arguments, inventory, endpoint, request_model, content
    ):
        body = request_model(
            **content, adapter_driver="paloalto_panos", credential_id="other"
        )

        await endpoint(request_for(queue), "ROUTER1", body, inventory)

        arguments = await queued_job_arguments()
        assert (arguments["host"], arguments["port"]) == ("192.0.2.1", 2222)
        assert arguments["device_type"] == "paloalto_panos"
        assert arguments["credential"]["credential_id"] == "other"

    @pytest.mark.integration
    @ENDPOINTS
    async def test_a_host_outside_inventory_needs_a_driver_and_a_login(
        self, queue, queued_job_arguments, inventory, endpoint, request_model, content
    ):
        for incomplete in ({}, {"adapter_driver": "cisco_ios"}, {"credential_id": "x"}):
            with pytest.raises(TomNotFoundException, match="192.0.2.9"):
                await endpoint(
                    request_for(queue),
                    "192.0.2.9",
                    request_model(**content, **incomplete),
                    inventory,
                )

        body = request_model(**content, adapter_driver="cisco_ios", credential_id="x")
        await endpoint(request_for(queue), "192.0.2.9", body, inventory)

        arguments = await queued_job_arguments()
        assert (arguments["host"], arguments["port"]) == ("192.0.2.9", 22)


@pytest.mark.integration
async def test_raw_output_says_so_when_there_is_no_result_in_time(queue, inventory):
    """No worker takes the job, so the wait for it ends first."""
    body = SendCommandRequest(
        command="show version", wait=True, raw_output=True, timeout=1
    )

    response = await send_inventory_command(
        request_for(queue), "ROUTER1", body, inventory
    )

    assert response.status_code == 504
    assert b"is QUEUED" in response.body


def job(status: Status, **fields) -> saq.Job:
    arguments = NetmikoSendCommandModel(
        host="192.0.2.1",
        port=22,
        device_type="cisco_ios",
        commands=["show version"],
        credential=InlineSSHCredential(username="admin", password="hunter2"),
    )
    return saq.Job(
        "send_commands_netmiko",
        kwargs={"json": arguments.model_dump_json()},
        status=status,
        **fields,
    )


def test_a_failed_job_is_a_502_with_the_reason():
    error = (
        "Traceback (most recent call last):\n  File ...\nOSError: no route to host\n"
    )

    response = plain_text_failure(JobResponse.from_job(job(Status.FAILED, error=error)))

    assert response.status_code == 502
    assert response.body == b"no route to host"


def test_a_job_response_leaves_out_the_password():
    response = JobResponse.from_job(job(Status.COMPLETE))

    assert response.metadata["credential"]["username"] == "admin"
    assert "hunter2" not in response.model_dump_json()


def test_output_in_order_tells_repeats_apart():
    response = JobResponse(
        job_id="1",
        status="COMPLETE",
        result={
            "data": {
                "show clock": "12:00",
                "show version": "v1",
                "show clock_1": "12:05",
            }
        },
    )

    assert response.output_in_order(["show clock", "show version", "show clock"]) == [
        "12:00",
        "v1",
        "12:05",
    ]


@pytest.mark.parametrize(
    ("error", "summary"),
    [
        (None, None),
        ("cancelled", "cancelled"),
        (
            "Traceback (most recent call last):\n"
            '  File "a.py", line 1, in connect\n'
            "    raise X\n"
            "tom_worker.exceptions.AuthenticationException: Authentication failed for r1:22\n",
            "Authentication failed for r1:22",
        ),
        (
            "Traceback (most recent call last):\n"
            '  File "a.py", line 1, in connect\n'
            "OSError: first\n\n"
            "The above exception was the direct cause of the following exception:\n\n"
            "Traceback (most recent call last):\n"
            '  File "b.py", line 2, in open\n'
            "netmiko.exceptions.NetmikoTimeoutException: TCP connection to device failed.\n\n"
            "Common causes of this problem are:\n"
            "1. Incorrect hostname or IP address.\n\n"
            "Device settings: cisco_ios 192.0.2.1:22\n",
            "TCP connection to device failed.",
        ),
        (
            "Traceback (most recent call last):\n"
            '  File "a.py", line 1, in wait\n'
            "asyncio.exceptions.CancelledError\n\n"
            "The above exception was the direct cause of the following exception:\n\n"
            "Traceback (most recent call last):\n"
            '  File "b.py", line 2, in process\n'
            "TimeoutError\n",
            "Not finished within the request's timeout",
        ),
    ],
    ids=["none", "no traceback", "one line", "chained and long", "job timeout"],
)
def test_summarize_error(error, summary):
    assert summarize_error(error) == summary
