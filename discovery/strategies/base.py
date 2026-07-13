"""Plugin contract every discovery strategy implements. The engine holds an
ordered list of these and tries each in turn — adding a new platform/strategy
means adding a new class here and registering it, never editing an if/else
chain in the engine itself.
"""
from abc import ABC, abstractmethod

from discovery.context import DiscoveryContext


class DiscoveryStrategy(ABC):
    name: str

    @abstractmethod
    def applies(self, ctx: DiscoveryContext) -> bool:
        """Cheap, signal-only check — must not re-parse the page."""
        raise NotImplementedError

    @abstractmethod
    def discover(self, ctx: DiscoveryContext) -> list[str]:
        """Return candidate product URLs, or [] if this strategy found nothing
        despite applying. Doing the real (possibly non-trivial) parse work is
        deferred to here so `applies()` stays cheap."""
        raise NotImplementedError
