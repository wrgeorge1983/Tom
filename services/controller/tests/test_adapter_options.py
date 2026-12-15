"""Adapter options, from inventory and requests through to the queued job."""

import json
import logging
import os
import uuid
from types import SimpleNamespace

import pytest
import saq
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError
from starlette.requests import Request

from tom_controller.api.device import (
    ConfigJobExecutionParams,
    JobExecutionParams,
    _execute_config_device_job,
    _execute_device_job,
)
from tom_controller.api.models import RawCommandRequest
from tom_controller.api.raw import send_netmiko_command, send_scrapli_command
from tom_controller.exceptions import TomException, TomValidationException
from tom_controller.inventory.inventory import DeviceConfig
from tom_controller.Plugins.inventory.record_fields import read_mapping
from tom_controller.Plugins.inventory.solarwinds import SolarWindsDeviceAction
from tom_shared.models import NetmikoAdapterOptions, ScrapliAdapterOptions
from tom_shared.models.models import StoredCredential


def unconnected_queue() -> saq.Queue:
    """A real queue that is never connected, for paths that fail before enqueueing."""
    return saq.Queue.from_url("redis://localhost")


def device(adapter: str = "netmiko", **adapter_options) -> DeviceConfig:
    return DeviceConfig(
        adapter=adapter,
        adapter_driver="cisco_ios" if adapter == "netmiko" else "cisco_iosxe",
        host="192.0.2.10",
        credential_id="default",
        adapter_options=adapter_options,
    )


def command_job(queue: saq.Queue, device_config: DeviceConfig) -> JobExecutionParams:
    return JobExecutionParams(
        queue=queue,
        device_config=device_config,
        commands=["show version"],
        credential=StoredCredential(credential_id=device_config.credential_id),
        use_cache=False,
        cache_refresh=False,
        cache_ttl=None,
        wait=False,
        timeout=10,
    )


def config_job(queue: saq.Queue, device_config: DeviceConfig) -> ConfigJobExecutionParams:
    return ConfigJobExecutionParams(
        queue=queue,
        device_config=device_config,
        config_lines=["hostname router1"],
        credential=StoredCredential(credential_id=device_config.credential_id),
        wait=False,
        timeout=10,
    )


class TestOptionModels:
    def test_netmiko_passes_only_the_options_that_are_set(self):
        options = NetmikoAdapterOptions(conn_timeout=20, password_as_secret=True)

        assert options.connection_args() == {"conn_timeout": 20.0}

    def test_scrapli_hands_algorithm_options_to_asyncssh(self):
        options = ScrapliAdapterOptions(
            timeout_ops=45, kex_algs=["diffie-hellman-group1-sha1"]
        )

        assert options.connection_args() == {
            "timeout_ops": 45.0,
            "transport_options": {
                "asyncssh": {"kex_algs": ["diffie-hellman-group1-sha1"]}
            },
        }

    def test_no_options_means_no_arguments(self):
        assert NetmikoAdapterOptions().connection_args() == {}
        assert ScrapliAdapterOptions().connection_args() == {}

    @pytest.mark.parametrize("model", [NetmikoAdapterOptions, ScrapliAdapterOptions])
    def test_unknown_option_is_rejected(self, model):
        with pytest.raises(ValidationError, match="con_timeout"):
            model(con_timeout=20)

    def test_timeout_must_be_positive(self):
        with pytest.raises(ValidationError, match="conn_timeout"):
            NetmikoAdapterOptions(conn_timeout=0)


class TestInventoryOptionsInJobs:
    async def test_misspelled_option_names_the_device_and_the_option(self):
        params = command_job(unconnected_queue(), device(con_timeout=20))

        with pytest.raises(TomException) as failure:
            await _execute_device_job(params, "router1", raw_output=False)

        assert str(failure.value) == (
            "Inventory entry for 'router1' is invalid: "
            "adapter_options.con_timeout: Extra inputs are not permitted"
        )

    async def test_option_for_the_other_adapter_is_rejected(self):
        params = command_job(unconnected_queue(), device("scrapli", conn_timeout=20))

        with pytest.raises(TomException, match="adapter_options.conn_timeout"):
            await _execute_device_job(params, "router1", raw_output=False)

    async def test_raw_output_mode_reports_the_error_as_plain_text(self):
        params = command_job(unconnected_queue(), device(con_timeout=20))

        response = await _execute_device_job(params, "router1", raw_output=True)

        assert isinstance(response, PlainTextResponse)
        assert response.status_code == 500
        assert b"adapter_options.con_timeout" in response.body

    async def test_config_job_rejects_invalid_options(self):
        params = config_job(unconnected_queue(), device(con_timeout=20))

        with pytest.raises(TomException, match="adapter_options.con_timeout"):
            await _execute_config_device_job(params, "router1")


@pytest.fixture
async def queue():
    url = os.environ.get("TOM_TEST_REDIS_URL")
    if not url:
        pytest.skip("TOM_TEST_REDIS_URL is not set")
    q = saq.Queue.from_url(url, name=f"test-{uuid.uuid4().hex[:12]}")
    await q.connect()
    yield q
    await q.disconnect()


async def queued_job_arguments(queue: saq.Queue) -> dict:
    """The arguments of the only job on the queue, as the worker will read them."""
    info = await queue.info(jobs=True)
    (job,) = info["jobs"]
    return json.loads(job["kwargs"]["json"])


@pytest.mark.integration
class TestOptionsReachTheQueue:
    async def test_command_job_carries_inventory_options(self, queue):
        params = command_job(queue, device(conn_timeout=20, password_as_secret=True))

        await _execute_device_job(params, "router1", raw_output=False)

        arguments = await queued_job_arguments(queue)
        assert arguments["adapter_options"]["conn_timeout"] == 20.0
        assert arguments["adapter_options"]["password_as_secret"] is True

    async def test_config_job_carries_inventory_options(self, queue):
        params = config_job(queue, device("scrapli", timeout_ops=45))

        await _execute_config_device_job(params, "router1")

        arguments = await queued_job_arguments(queue)
        assert arguments["adapter_options"]["timeout_ops"] == 45.0

    async def test_raw_request_carries_its_options(self, queue):
        app = FastAPI()
        app.state.queue = queue
        body = RawCommandRequest(
            host="192.0.2.10",
            device_type="cisco_ios",
            command="show version",
            credential_id="default",
            adapter_options={"read_timeout_override": 60},
        )

        await send_netmiko_command(Request({"type": "http", "app": app}), body)

        arguments = await queued_job_arguments(queue)
        assert arguments["adapter_options"]["read_timeout_override"] == 60.0


class TestRawRequestOptions:
    @pytest.mark.parametrize("endpoint", [send_netmiko_command, send_scrapli_command])
    async def test_unknown_option_is_a_validation_error(self, endpoint):
        app = FastAPI()
        app.state.queue = unconnected_queue()
        body = RawCommandRequest(
            host="192.0.2.10",
            device_type="cisco_ios",
            command="show version",
            credential_id="default",
            adapter_options={"con_timeout": 20},
        )

        with pytest.raises(TomValidationException) as failure:
            await endpoint(Request({"type": "http", "app": app}), body)

        assert str(failure.value) == (
            "Invalid request: adapter_options.con_timeout: Extra inputs are not permitted"
        )


class TestReadMapping:
    def test_from_custom_field(self):
        record = SimpleNamespace(custom_fields={"tom_options": {"conn_timeout": 20}})

        assert read_mapping(record, "custom_field", "tom_options") == {"conn_timeout": 20}

    def test_from_nested_config_context_path(self):
        record = SimpleNamespace(
            config_context={"tom": {"adapter_options": {"timeout_ops": 45}}}
        )

        assert read_mapping(record, "config_context", "tom.adapter_options") == {
            "timeout_ops": 45
        }

    def test_empty_when_the_setting_is_not_in_use(self):
        record = SimpleNamespace(custom_fields={"tom_options": {"conn_timeout": 20}})

        assert read_mapping(record, "custom_field", "") == {}

    @pytest.mark.parametrize(
        "record",
        [
            SimpleNamespace(custom_fields={}),
            SimpleNamespace(custom_fields={"tom_options": None}),
            SimpleNamespace(custom_fields=None),
        ],
        ids=["absent", "null", "no custom fields"],
    )
    def test_empty_when_the_device_has_no_value(self, record):
        assert read_mapping(record, "custom_field", "tom_options") == {}

    def test_empty_when_the_config_context_path_does_not_exist(self):
        record = SimpleNamespace(config_context={"tom": "not a mapping"})

        assert read_mapping(record, "config_context", "tom.adapter_options") == {}

    def test_value_that_is_not_a_mapping_is_ignored_with_a_warning(self, caplog):
        record = SimpleNamespace(name="router1", custom_fields={"tom_options": "fast"})

        with caplog.at_level(logging.WARNING):
            assert read_mapping(record, "custom_field", "tom_options") == {}

        assert "router1" in caplog.text
        assert "tom_options" in caplog.text


class TestSolarWindsMappingOptions:
    def test_options_are_checked_against_the_mapping_adapter(self):
        action = SolarWindsDeviceAction(
            adapter="netmiko",
            adapter_driver="dell_force10",
            adapter_options={"conn_timeout": 20},
        )

        assert action.adapter_options == {"conn_timeout": 20}

    def test_option_for_the_other_adapter_is_rejected(self):
        with pytest.raises(ValidationError, match="kex_algs"):
            SolarWindsDeviceAction(
                adapter="netmiko",
                adapter_driver="dell_force10",
                adapter_options={"kex_algs": ["diffie-hellman-group1-sha1"]},
            )
