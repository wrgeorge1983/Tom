import json
import os
import uuid

import pytest
import saq


@pytest.fixture
async def queue():
    """A queue on a real Redis, with a unique name so tests cannot see each
    other's jobs."""
    url = os.environ.get("TOM_TEST_REDIS_URL")
    if not url:
        pytest.skip("TOM_TEST_REDIS_URL is not set")
    q = saq.Queue.from_url(url, name=f"test-{uuid.uuid4().hex[:12]}")
    await q.connect()
    yield q
    await q.disconnect()


@pytest.fixture
def queued_job_arguments(queue):
    """Reads the arguments of the only job on the queue, as the worker will."""

    async def read() -> dict:
        info = await queue.info(jobs=True)
        (job,) = info["jobs"]
        return json.loads(job["kwargs"]["json"])

    return read
