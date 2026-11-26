"""Windows resource confinement: not implemented, limits are ignored"""

from __future__ import annotations


class ResourceConfinement:
    """Accepts resource limits and applies none of them"""

    def __init__(self, logger):
        self.logger = logger

    def apply(self, limits) -> None:
        self.logger.debug("Resource limits are not supported on Windows, ignored")

    def release(self) -> None:
        pass
