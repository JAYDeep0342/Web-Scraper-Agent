from dataclasses import dataclass

from discovery.platform import Platform


@dataclass
class DiscoveryResult:
    platform: Platform
    strategy: str | None   # name of the plugin that produced `links`, None if none did
    links: list[str]
    sufficient: bool       # False -> caller should fall back to the browser

    @property
    def used_browser(self) -> bool:
        return False  # this engine never opens a browser itself; see module docstring
