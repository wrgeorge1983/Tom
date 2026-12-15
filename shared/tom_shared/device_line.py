"""The line of jobs waiting for each device, in the order they were accepted.

The controller puts a job in line before it answers the request that created
it, so a client that sends two jobs one after the other has them in line in
that order, whichever worker picks up which job first.

A job's place comes from the time it was accepted, which never changes.
Joining again is harmless, and a job that has been dropped from the line gets
its old place back when it next joins.
"""

from redis.asyncio import Redis

# Seconds a line is kept after the last job joined it. Waiting jobs join again
# on every poll, so this only cleans up after a device nobody uses.
LINE_TTL = 3600


def line_key(device_id: str) -> str:
    return f"device_line:{device_id}"


async def join_line(
    redis_client: Redis, device_id: str, job_id: str, accepted: int
) -> None:
    """Put a job in line for a device.

    :param device_id: "host:port", as in the device's lease
    :param accepted: When the job was accepted, in milliseconds (SAQ's Job.queued)
    """
    key = line_key(device_id)
    await redis_client.zadd(key, {job_id: accepted})
    await redis_client.expire(key, LINE_TTL)
