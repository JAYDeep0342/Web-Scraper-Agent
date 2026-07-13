"""Universal Discovery Engine — plugin-based platform/capability detection and
discovery-strategy selection, decoupled from any single site or agent.

Pipeline: raw HTML -> technical signals -> platform classification -> ordered
strategy plugins tried until one yields links -> DiscoveryResult. Browser
navigation is never a strategy here — it's the caller's fallback when every
plugin in this engine reports insufficient.
"""
from discovery.engine import UniversalDiscoveryEngine, default_engine
from discovery.result import DiscoveryResult
from discovery.platform import Platform

__all__ = ["UniversalDiscoveryEngine", "default_engine", "DiscoveryResult", "Platform"]
