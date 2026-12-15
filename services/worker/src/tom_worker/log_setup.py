"""What the worker logs.

At the default level a job gets a line when it starts and a line for how each
execution ended, including why it failed. Library logs that repeat this are
only kept at debug level.
"""

import logging
import sys

import asyncssh
from netmiko.exceptions import NetmikoBaseException
from paramiko.ssh_exception import SSHException
from saq.job import Job
from scrapli.exceptions import ScrapliException

from tom_worker.exceptions import TomException

# Failures that say something about a device, the network, or the request.
# Where in the code they were raised adds nothing. Includes timeouts and
# refused connections, which are OSErrors.
DEVICE_FAILURES = (
    TomException,
    NetmikoBaseException,
    SSHException,
    ScrapliException,
    asyncssh.Error,
    OSError,
)

# These log an error, some with a traceback, and then raise it as well.
RAISES_WHAT_IT_LOGS = ("paramiko", "scrapli")


class SaqFilter(logging.Filter):
    """Keeps request passwords, and expected tracebacks, out of SAQ's logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        # A job prints its arguments, which hold any password in the request.
        if isinstance(record.args, tuple):
            record.args = tuple(
                arg.id if isinstance(arg, Job) else arg for arg in record.args
            )

        error = record.exc_info[1] if record.exc_info else None
        return debugging() or not isinstance(error, DEVICE_FAILURES)


def debugging() -> bool:
    return logging.getLogger().isEnabledFor(logging.DEBUG)


def configure_logging(level: int) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )

    saq_logger = logging.getLogger("saq")
    saq_logger.addFilter(SaqFilter())
    # Never debug: at that level SAQ prints every job with its arguments.
    saq_logger.setLevel(logging.INFO if debugging() else max(level, logging.WARNING))

    if not debugging():
        logging.getLogger("asyncssh").setLevel(max(level, logging.WARNING))
        logging.getLogger("httpx").setLevel(max(level, logging.WARNING))
        for name in RAISES_WHAT_IT_LOGS:
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)
