"""Asks the running application whether it answers; for the health check of the image.

``python -m bill_collector.healthcheck`` ends with 0 if it does, and needs no other tool.
"""

import http.client
import sys
from ipaddress import ip_address
from urllib.parse import urlsplit

from bill_collector.config import Settings

_TIME_LIMIT = 4


def _address(host: str) -> str:
    """Where to reach a server that listens on ``host``."""
    try:
        address = ip_address(host)
    except ValueError:
        return host
    if address.is_unspecified:
        return "127.0.0.1" if address.version == 4 else "::1"
    return host


def is_healthy(settings: Settings) -> bool:
    """Whether the application answers as it should."""
    # The host of the public address is always allowed, whatever allowed_hosts says.
    headers = {"Host": urlsplit(settings.public_url).netloc}
    connection = http.client.HTTPConnection(
        _address(settings.host), settings.port, timeout=_TIME_LIMIT
    )
    try:
        connection.request("GET", "/healthz", headers=headers)
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        healthy = is_healthy(Settings())
    except ValueError:
        # Wrong settings, which the application itself reports.
        healthy = False
    sys.exit(0 if healthy else 1)
