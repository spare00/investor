"""Compatibility for ib_async 2.x zone-less UTC execution timestamps.

Upstream issue #230: YYYYmmdd-HH:MM:SS is UTC, not the host's timezone.
Keep legacy TWS-local and explicitly zoned formats on the library's path.
"""

from datetime import UTC, datetime


def install_execution_time_parser() -> None:
    from ib_async import decoder, util

    def parse(value: str):
        if len(value) == 17 and value[8] == "-" and value[:8].isdigit():
            return datetime.strptime(value, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
        return util.parseIBDatetime(value)

    # Assign against util's unchanged parser so repeated connections don't wrap it.
    decoder.parseIBDatetime = parse
