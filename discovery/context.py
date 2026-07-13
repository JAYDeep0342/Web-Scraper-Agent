"""Per-page context passed to every discovery strategy — built once by the
engine, read-only to strategies."""
from dataclasses import dataclass

from discovery.platform import Platform
from discovery.signals import TechSignals


@dataclass(frozen=True)
class DiscoveryContext:
    url: str
    html: str
    signals: TechSignals
    platform: Platform
