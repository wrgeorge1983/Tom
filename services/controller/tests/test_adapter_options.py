"""Adapter options, from inventory and requests through to the queued job."""

import logging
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
    send_inventory_command,
    send_inventory_commands,
    send_inventory_configs,
)
from tom_controller.api.models import (
    RawCommandRequest,
    SendCommandRequest,
    SendCommandsRequest,
    SendConfigsRequest,
)
from tom_controller.api.raw import send_netmiko_command, send_scrapli_command
from tom_controller.config import Settings
from tom_controller.exceptions import TomException, TomValidationException
from tom_controller.inventory.inventory import DeviceConfig, InventoryStore
from tom_controller.Plugins.inventory.record_fields import read_mapping
from tom_controller.Plugins.inventory.solarwinds import SolarWindsDeviceAction
from tom_controller.Plugins.inventory.yaml import YamlInventoryPlugin, YamlSettings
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


@pytest.mark.integration
class TestOptionsReachTheQueue:
    async def test_command_job_carries_inventory_options(self, queue, queued_job_arguments):
        params = command_job(queue, device(conn_timeout=20, password_as_secret=True))

        await _execute_device_job(params, "router1", raw_output=False)

        arguments = await queued_job_arguments()
        assert arguments["adapter_options"]["conn_timeout"] == 20.0
        assert arguments["adapter_options"]["password_as_secret"] is True

    async def test_config_job_carries_inventory_options(self, queue, queued_job_arguments):
        params = config_job(queue, device("scrapli", timeout_ops=45))

        await _execute_config_device_job(params, "router1")

        arguments = await queued_job_arguments()
        assert arguments["adapter_options"]["timeout_ops"] == 45.0

    async def test_raw_request_carries_its_options(self, queue, queued_job_arguments):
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

        arguments = await queued_job_arguments()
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


class OneDevice(InventoryStore):
    """An inventory that holds one device."""

    def __init__(self, config: DeviceConfig):
        super().__init__()
        self.config = config

    def get_device_config(self, device_name: str) -> DeviceConfig:
        return self.config


DEVICE_ENDPOINTS = pytest.mark.parametrize(
    ("endpoint", "request_model", "content"),
    [
        (send_inventory_command, SendCommandRequest, {"command": "show version"}),
        (send_inventory_commands, SendCommandsRequest, {"commands": ["show version"]}),
        (send_inventory_configs, SendConfigsRequest, {"config_lines": ["hostname r1"]}),
    ],
    ids=["command", "commands", "configs"],
)


def request_for(queue: saq.Queue) -> Request:
    app = FastAPI()
    app.state.queue = queue
    return Request({"type": "http", "app": app})


class TestDeviceRequestOptions:
    @pytest.mark.integration
    @DEVICE_ENDPOINTS
    async def test_request_options_are_added_to_and_replace_inventory_options(
        self, queue, queued_job_arguments, endpoint, request_model, content
    ):
        config = device(conn_timeout=20, banner_timeout=30, auth_timeout=40)
        body = request_model(
            **content,
            adapter_options={
                "conn_timeout": 5,
                "banner_timeout": None,
                "read_timeout_override": 60,
            },
        )

        await endpoint(request_for(queue), "router1", body, OneDevice(config))

        options = (await queued_job_arguments())["adapter_options"]
        assert options["conn_timeout"] == 5.0
        assert options["banner_timeout"] is None
        assert options["auth_timeout"] == 40.0
        assert options["read_timeout_override"] == 60.0
        assert config.adapter_options["conn_timeout"] == 20

    @DEVICE_ENDPOINTS
    async def test_an_invalid_request_option_is_blamed_on_the_request(
        self, endpoint, request_model, content
    ):
        body = request_model(**content, adapter_options={"con_timeout": 20})

        with pytest.raises(TomValidationException) as failure:
            await endpoint(
                request_for(unconnected_queue()), "router1", body, OneDevice(device())
            )

        assert str(failure.value) == (
            "Invalid request: adapter_options.con_timeout: Extra inputs are not permitted"
        )

    async def test_raw_output_mode_reports_it_as_a_plain_text_400(self):
        body = SendCommandRequest(
            command="show version",
            wait=True,
            raw_output=True,
            adapter_options={"con_timeout": 20},
        )

        response = await send_inventory_command(
            request_for(unconnected_queue()), "router1", body, OneDevice(device())
        )

        assert isinstance(response, PlainTextResponse)
        assert response.status_code == 400
        assert b"adapter_options.con_timeout" in response.body


def test_yaml_inventory_reports_invalid_entries_when_it_loads(tmp_path, caplog):
    (tmp_path / "inventory.yml").write_text("""
good:
  adapter: netmiko
  adapter_driver: cisco_ios
  host: 192.0.2.1
  credential_id: default
  adapter_options: {conn_timeout: 20}
misspelled:
  adapter: netmiko
  adapter_driver: cisco_ios
  host: 192.0.2.2
  credential_id: default
  adapter_options: {con_timeout: 20}
no_host:
  adapter: netmiko
  adapter_driver: cisco_ios
  credential_id: default
empty:
""")

    with caplog.at_level(logging.ERROR):
        inventory = YamlInventoryPlugin(
            YamlSettings(inventory_file="inventory.yml"),
            Settings(project_root=str(tmp_path)),
        )

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 3
    assert "'misspelled'" in messages[0]
    assert "adapter_options.con_timeout: Extra inputs" in messages[0]
    assert "'no_host'" in messages[1] and "host: Field required" in messages[1]
    assert "'empty'" in messages[2] and "expected a mapping" in messages[2]
    assert inventory.get_device_config("good").host == "192.0.2.1"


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
