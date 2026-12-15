import asyncio
import signal
import logging
import sys
import uuid
from importlib.metadata import version as get_version

import redis.asyncio as redis
import saq, saq.types

from tom_shared.cache import CacheManager

from tom_worker.exceptions import TomException
from tom_worker.jobs import (
    send_commands_netmiko,
    send_commands_scrapli,
    list_credentials,
    send_configs_netmiko,
    send_configs_scrapli,
)
from tom_worker.job_hooks import after_job_process, before_job_process
from tom_worker.monitoring import heartbeat_task
from tom_worker.Plugins.base import CredentialPluginManager
from tom_worker.queue import TomQueue
from .config import settings

# Configure logging before creating the queue
logging.basicConfig(
    level=settings.log_level,  # Set root to DEBUG
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

logger = logging.getLogger(__name__)

# Enable debug logging for SAQ
saq_logger = logging.getLogger("saq")
saq_logger.setLevel(settings.log_level)

queue = TomQueue.from_url(settings.redis_url)


async def main():
    logger.info("Starting worker main function")
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    # Generate unique worker ID
    worker_id = f"worker-{uuid.uuid4().hex[:8]}"
    logger.info(f"Worker ID: {worker_id}")

    # Initialize credential plugin
    # This loads the specific plugin configured, checking dependencies and raising
    # clear errors if anything is wrong (missing module, missing deps, etc.)
    plugin_manager = CredentialPluginManager()
    try:
        credential_plugin = plugin_manager.initialize_credential_plugin(
            settings.credential_plugin, settings
        )
        logger.info(f"Loaded credential plugin: {settings.credential_plugin}")
    except ValueError as e:
        logger.error(
            f"Failed to load credential plugin '{settings.credential_plugin}': {e}"
        )
        raise SystemExit(1)

    # Validate the plugin (connectivity, auth, file existence, etc.)
    try:
        await credential_plugin.validate()
        logger.info(
            f"Credential plugin '{settings.credential_plugin}' validated successfully"
        )
    except TomException as e:
        logger.error(f"Credential plugin validation failed: {e}")
        raise SystemExit(1)

    semaphore_redis_client = redis.from_url(settings.redis_url)

    cache_redis = redis.from_url(
        settings.redis_url, decode_responses=True
    )  # needs decode_responses=True
    cache_manager = CacheManager(cache_redis, settings)

    # Start heartbeat task
    monitoring_redis = redis.from_url(settings.redis_url)
    worker_version = get_version("tom-worker")

    heartbeat_coro = heartbeat_task(
        monitoring_redis, worker_id, shutdown_event, version=worker_version
    )
    heartbeat_task_handle = asyncio.create_task(heartbeat_coro)
    logger.info(f"Started heartbeat task for worker {worker_id}")

    def worker_setup(ctx: saq.types.Context):
        ctx["credential_store"] = (
            credential_plugin  # CredentialPlugin has same interface
        )
        ctx["redis_client"] = semaphore_redis_client
        ctx["cache_manager"] = cache_manager
        ctx["settings"] = settings
        ctx["worker_id"] = worker_id
        ctx["monitoring_redis"] = monitoring_redis

    worker = saq.Worker(
        queue,
        functions=[
            send_commands_netmiko,
            send_commands_scrapli,
            send_configs_netmiko,
            send_configs_scrapli,
            list_credentials,
        ],
        concurrency=settings.concurrency,
        startup=worker_setup,
        before_process=before_job_process,
        after_process=after_job_process,
    )

    logger.info("Worker instance created")

    def signal_handler(sig, frame):
        logger.info(f"Received signal {sig}. Shutting down.")
        shutdown_event.set()  # Signal heartbeat to stop
        worker.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, signal_handler, sig, None)
    logger.info("Signal handlers registered")
    try:
        await worker.queue.connect()
        logger.info("Connected to Redis queue")
        logger.info("Starting worker (this will block until shutdown)")
        await worker.start()
        logger.info("Worker has stopped")
    finally:
        logger.info("Disconnecting from queue")
        await worker.queue.disconnect()

        # Clean up heartbeat task
        shutdown_event.set()
        try:
            await asyncio.wait_for(heartbeat_task_handle, timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Heartbeat task did not shutdown cleanly")
            heartbeat_task_handle.cancel()

        # Close monitoring Redis connection
        await monitoring_redis.close()

        logger.info("Cleanup complete")


def run():
    """entrypoint"""
    logger.info("Worker entrypoint started")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt. Shutting down.")
    except asyncio.CancelledError:
        logger.info("Received CancelledError. Shutting down.")
    finally:
        logger.info("Worker shutdown complete")


if __name__ == "__main__":
    run()
