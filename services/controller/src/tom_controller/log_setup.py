"""What the controller logs."""

import logging

# Polled every few seconds by load balancers and Prometheus.
POLLED_PATHS = {"/health", "/api/metrics"}


class PolledPathFilter(logging.Filter):
    """Drops access-log lines for successful polls."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's arguments: client, method, path, HTTP version, status.
        if not isinstance(record.args, tuple) or len(record.args) != 5:
            return True
        _, _, path, _, status = record.args
        return str(path).split("?")[0] not in POLLED_PATHS or int(status) >= 400


def configure_logging(level: int) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(levelname)s - %(message)s",
        force=True,  # Override existing logging config
    )
    debugging = level <= logging.DEBUG

    # SAQ repeats what Tom logs for each job. Never debug: at that level it
    # prints every job with its arguments, which hold any password in the request.
    logging.getLogger("saq").setLevel(
        logging.INFO if debugging else max(level, logging.WARNING)
    )

    if not debugging:
        logging.getLogger("uvicorn.access").addFilter(PolledPathFilter())
