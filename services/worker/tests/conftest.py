import os
import uuid

import pytest
import redis.asyncio as redis
from tom_worker.queue import TomQueue


@pytest.fixture
def redis_url() -> str:
    url = os.environ.get("TOM_TEST_REDIS_URL")
    if not url:
        pytest.skip("TOM_TEST_REDIS_URL is not set")
    return url


@pytest.fixture
async def redis_client(redis_url):
    client = redis.from_url(redis_url)
    yield client
    await client.aclose()


@pytest.fixture
async def queue(redis_url):
    """A queue with a unique name, so tests cannot see each other's jobs."""
    q = TomQueue.from_url(redis_url, name=f"test-{uuid.uuid4().hex[:12]}")
    await q.connect()
    yield q
    await q.disconnect()
