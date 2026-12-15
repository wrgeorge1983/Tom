"""The job functions, from a queued job to a device that behaves like a CLI."""

import uuid

import pytest
import redis.asyncio as redis
import saq
from netmiko.exceptions import ReadTimeout
from scrapli.exceptions import ScrapliTimeout

from tom_shared.cache import CacheManager
from tom_shared.config import SharedSettings
from tom_shared.models import (
    InlineSSHCredential,
    NetmikoSendCommandModel,
    NetmikoSendConfigModel,
    ScrapliSendCommandModel,
    ScrapliSendConfigModel,
)
from tom_worker.jobs import (
    send_commands_netmiko,
    send_commands_scrapli,
    send_configs_netmiko,
    send_configs_scrapli,
)

from fake_device import FakeDevice

pytestmark = pytest.mark.integration

VERSION = "Fake IOS Software, Version 15.2(4)E10"
CLOCK = "12:00:00.000 UTC Mon Dec 14 2026"

COMMANDS = pytest.mark.parametrize(
    ("job_function", "model", "device_type"),
    [
        (send_commands_netmiko, NetmikoSendCommandModel, "cisco_ios"),
        (send_commands_scrapli, ScrapliSendCommandModel, "cisco_iosxe"),
    ],
    ids=["netmiko", "scrapli"],
)
CONFIGS = pytest.mark.parametrize(
    ("job_function", "model", "device_type"),
    [
        (send_configs_netmiko, NetmikoSendConfigModel, "cisco_ios"),
        (send_configs_scrapli, ScrapliSendConfigModel, "cisco_iosxe"),
    ],
    ids=["netmiko", "scrapli"],
)


@pytest.fixture
async def device():
    fake = FakeDevice(slow_command_seconds=1.5)
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
def run(queue, redis_client, redis_url, device):
    """Queues a job for the device and calls its function as a worker would."""
    settings = SharedSettings(cache_key_prefix=f"test-{uuid.uuid4().hex[:12]}")

    async def run(job_function, model, device_type, *, timeout=10, **arguments):
        arguments = model(
            host="127.0.0.1",
            port=device.port,
            device_type=device_type,
            credential=InlineSSHCredential(
                username=device.username, password=device.password
            ),
            **arguments,
        )
        await queue.enqueue(
            job_function.__name__, timeout=timeout, json=arguments.model_dump_json()
        )
        job = await queue.dequeue(timeout=1)
        job.attempts += 1
        async_cache = redis.from_url(redis_url, decode_responses=True)
        ctx = {
            "job": job,
            "settings": settings,
            "credential_store": None,
            "redis_client": redis_client,
            "cache_manager": CacheManager(async_cache, settings),
        }
        try:
            return await job_function(ctx, **job.kwargs)
        finally:
            # Until a job is finished, later ones wait behind it.
            await job.finish(saq.Status.COMPLETE)
            await async_cache.aclose()

    return run


@COMMANDS
async def test_command_job_returns_each_output(run, job_function, model, device_type):
    result = await run(
        job_function,
        model,
        device_type,
        commands=["show version", "show clock"],
        use_cache=False,
    )

    assert result["data"] == {"show version": VERSION, "show clock": CLOCK}
    assert result["meta"]["cache"]["cache_status"] == "miss"


@COMMANDS
async def test_command_job_only_asks_the_device_for_what_is_not_cached(
    run, device, job_function, model, device_type
):
    async def show(*commands, **options):
        result = await run(
            job_function, model, device_type, commands=list(commands), **options
        )
        return result["data"], result["meta"]["cache"]["cache_status"]

    assert await show("show version") == ({"show version": VERSION}, "miss")

    assert await show("show version") == ({"show version": VERSION}, "hit")
    assert device.connections == 1

    assert await show("show clock", "show version") == (
        {"show clock": CLOCK, "show version": VERSION},
        "partial",
    )
    assert device.connections == 2
    assert device.commands.count("show version") == 1

    await show("show version", cache_refresh=True)
    assert device.commands.count("show version") == 2


@COMMANDS
async def test_command_job_returns_the_output_of_each_repeat(
    run, device, job_function, model, device_type
):
    result = await run(
        job_function,
        model,
        device_type,
        commands=["show clock", "show version", "show clock"],
        use_cache=False,
    )

    assert list(result["data"]) == ["show clock", "show version", "show clock_1"]


@CONFIGS
async def test_config_job_applies_the_lines(
    run, device, job_function, model, device_type
):
    lines = ["interface Loopback0", "description managed by tom"]

    result = await run(job_function, model, device_type, config_commands=lines)

    assert device.config_lines == lines
    assert "description managed by tom" in result["transcript"]


@COMMANDS
async def test_a_command_may_take_as_long_as_the_job_timeout(
    run, job_function, model, device_type
):
    arguments = {"commands": ["show slow"], "use_cache": False}

    result = await run(job_function, model, device_type, timeout=5, **arguments)
    assert result["data"]["show slow"] == "slow output"

    with pytest.raises((ReadTimeout, ScrapliTimeout)):
        await run(job_function, model, device_type, timeout=1, **arguments)


@pytest.mark.parametrize(
    ("job_function", "model", "device_type", "option"),
    [
        (send_commands_netmiko, NetmikoSendCommandModel, "cisco_ios", "read_timeout_override"),
        (send_commands_scrapli, ScrapliSendCommandModel, "cisco_iosxe", "timeout_ops"),
    ],
    ids=["netmiko", "scrapli"],
)
async def test_a_command_limit_from_adapter_options_wins(
    run, job_function, model, device_type, option
):
    with pytest.raises((ReadTimeout, ScrapliTimeout)):
        await run(
            job_function,
            model,
            device_type,
            timeout=10,
            commands=["show slow"],
            use_cache=False,
            adapter_options={option: 0.5},
        )
