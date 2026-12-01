"""Static configuration: game clients, CDN hosts and default paths."""

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "docs"
DEFAULT_CACHE_DIR = PROJECT_ROOT / ".cache" / "azllive2d"

# The gate server publishes one version string per asset group, e.g.
#   $l2dhash$1625$2654d8424fcbda04
# ``l2dhash`` is the group that lists the Live2D bundles, which is all this
# tool needs; the big ``azhash`` group holds every other bundle (paintings,
# UI, ...) and is ignored on purpose.
VERSION_L2D = "l2dhash"

# The ``sharecfgdata`` tables that hold the Chinese names live in the main
# asset group, together with every painting/UI bundle.  Only that one small
# hash list is fetched from it.
VERSION_AZL = "azhash"

# Bundle path prefix that holds the Live2D dynamic paintings.
LIVE2D_PREFIX = "live2d/"

# ``sharecfgdata`` tables needed to resolve Chinese names.
TABLE_SKIN = "sharecfgdata/ship_skin_template"
TABLE_SHIP = "sharecfgdata/ship_data_statistics"


@dataclass(frozen=True)
class ClientConfig:
    """Connection parameters for one game client."""

    name: str
    gate_host: str
    gate_port: int
    cdn_url: str
    description: str = ""


# Gate servers answer the version request (command 10800) on the given port;
# the response carries the version strings, the CDN hosts and the URL of the
# current installation package.
CLIENTS: Dict[str, ClientConfig] = {
    "CN": ClientConfig(
        "CN",
        "line1-login-bili-blhx.bilibiligame.net",
        80,
        "https://line3-patch-blhx.bilibiligame.net",
        "国服 (bilibili)",
    ),
    "EN": ClientConfig(
        "EN",
        "blhxusgate.yo-star.com",
        80,
        "https://blhxusstatic.yo-star.com",
        "美服 (YoStar)",
    ),
    "JP": ClientConfig(
        "JP",
        "blhxjploginapi.azurlane.jp",
        80,
        "https://blhxstatic.yo-star.com",
        "日服 (YoStar)",
    ),
    "KR": ClientConfig(
        "KR",
        "bl-kr-gate.xdg.com",
        80,
        "http://blcdn.imtxwy.com",
        "韩服",
    ),
    "TW": ClientConfig(
        "TW",
        "prod-all-login.azurlane.tw",
        10080,
        "http://blhxstatic.azurlane.tw",
        "台服",
    ),
}

DEFAULT_CLIENT = "CN"


def client_config(name: str) -> ClientConfig:
    try:
        return CLIENTS[name.upper()]
    except KeyError:
        raise KeyError(
            "unknown client {!r}, expected one of: {}".format(name, ", ".join(CLIENTS))
        )


def client_names() -> List[str]:
    return list(CLIENTS)
