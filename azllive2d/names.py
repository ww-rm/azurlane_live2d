"""Resolve Chinese ship/skin names from the game configuration tables."""

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

PLACEHOLDER = re.compile(r"\{namecode:(\d+)\}")
PURE_PLACEHOLDER = re.compile(r"^\{namecode:(\d+)\}$")
# Names such as "{namecode:197}(μ兵装)" or "{namecode:6}.改": a placeholder plus
# a short variant marker.
PLACEHOLDER_PREFIX = re.compile(r"^\{namecode:\d+\}(?P<suffix>[^，,。！!？?；;：:、\s]{0,10})$")
# "改" marks retrofit skins; the resource name uses a "_g" marker for them.
RETROFIT_SUFFIX = ".改"

# Trailing resource-name markers: _2 / _g (retrofit) / _hx (harmonised) / ...
_TRAILING_MARKER = re.compile(r"_(?:\d+|g|hx|super|doa|asmr|cv)$", re.IGNORECASE)

# Bundles whose name carries one of these markers do not have their own row in
# the skin table: they are a variant of the base skin.  The label is appended
# to the Chinese name so both folders stay identifiable.
VARIANT_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("_hx", "hx"),
)


@dataclass(frozen=True)
class SkinInfo:
    skin_id: int
    name: str
    prefab: str
    painting: str
    ship_group: int
    group_index: int


@dataclass(frozen=True)
class ShipInfo:
    group: int
    name: str


def _as_skin(row: Dict[str, object]) -> Optional[SkinInfo]:
    try:
        skin_id = int(row["id"])  # type: ignore[arg-type]
        prefab = str(row.get("prefab") or "")
        painting = str(row.get("painting") or prefab)
        ship_group = int(row.get("ship_group") or 0)  # type: ignore[arg-type]
        group_index = int(row.get("group_index") or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if skin_id < 0 or not prefab:
        return None
    return SkinInfo(
        skin_id=skin_id,
        name=str(row.get("name") or "").strip(),
        prefab=prefab,
        painting=painting,
        ship_group=ship_group,
        group_index=group_index,
    )


class NameCatalog:
    """Ship/skin name database built from ``sharecfgdata`` tables."""

    def __init__(
        self,
        skin_rows: Iterable[Dict[str, object]],
        ship_rows: Iterable[Dict[str, object]],
    ) -> None:
        self.skins: List[SkinInfo] = [s for s in (_as_skin(r) for r in skin_rows) if s]
        self.ships: Dict[int, ShipInfo] = {}

        for row in ship_rows:
            try:
                ship_id = int(row["id"])  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            group = ship_id // 10
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            # id = group * 10 + index (1..4); the first row of a group wins.
            self.ships.setdefault(group, ShipInfo(group=group, name=name))

        self._default_prefab: Dict[int, str] = {}
        for skin in self.skins:
            if skin.group_index == 0 and skin.ship_group:
                self._default_prefab.setdefault(skin.ship_group, skin.prefab)

        # Some skin names are pure "{namecode:NN}" placeholders (mostly the
        # default skin of a ship).  Those codes can be bound to a ship group,
        # which lets us expand placeholders without any client-side table.
        self._learned_codes: Dict[str, str] = {}
        for skin in self.skins:
            match = PURE_PLACEHOLDER.match(skin.name or "")
            if not match or not skin.ship_group:
                continue
            ship = self.ships.get(skin.ship_group)
            if ship:
                self._learned_codes.setdefault(match.group(1), ship.name)

        self._by_painting: Dict[str, SkinInfo] = {}
        self._by_prefab: Dict[str, SkinInfo] = {}
        for skin in self.skins:
            self._by_painting.setdefault(skin.painting.casefold(), skin)
            self._by_prefab.setdefault(skin.prefab.casefold(), skin)

    # -- lookup -----------------------------------------------------------
    def match_skin(self, asset_base: str) -> Optional[SkinInfo]:
        """Find the skin that owns a ``live2d/<asset_base>`` bundle."""
        key = asset_base.casefold()
        return self._by_painting.get(key) or self._by_prefab.get(key)

    def resolve(self, asset_base: str) -> Optional[Tuple[SkinInfo, str]]:
        """Match a bundle name, falling back to its variant marker.

        ``beianpudunii_2_hx`` has no row of its own; it is the harmonised
        variant of ``beianpudunii_2``.  Returns ``(skin, variant label)``.
        """
        skin = self.match_skin(asset_base)
        if skin is not None:
            return skin, ""
        key = asset_base.casefold()
        for marker, label in VARIANT_MARKERS:
            if not key.endswith(marker):
                continue
            skin = self.match_skin(asset_base[: -len(marker)])
            if skin is not None:
                return skin, label
        return None

    def ship_of(self, skin: SkinInfo) -> Optional[ShipInfo]:
        return self.ships.get(skin.ship_group)

    def ship_key(self, skin: SkinInfo) -> str:
        prefab = self._default_prefab.get(skin.ship_group)
        if not prefab:
            prefab = _TRAILING_MARKER.sub("", skin.prefab)
        return prefab.casefold()

    # -- placeholders -----------------------------------------------------
    def expand(self, text: str) -> str:
        if not text or "{namecode:" not in text:
            return text

        def replace(match: "re.Match[str]") -> str:
            code = match.group(1)
            return self._learned_codes.get(code) or match.group(0)

        return PLACEHOLDER.sub(replace, text)

    def skin_name(self, skin: SkinInfo, variant: str = "") -> str:
        raw = (skin.name or "").strip()
        ship_name = self.ship_name(skin)
        expanded = self.expand(raw).strip()

        if expanded and not PLACEHOLDER.search(expanded):
            name = expanded
        else:
            name = self._fallback_name(raw, ship_name)

        if skin.prefab.casefold().endswith("_g") and name and not name.endswith("改"):
            name += RETROFIT_SUFFIX
        if variant and name and variant not in name:
            name = "{}·{}".format(name, variant)
        return name

    def _fallback_name(self, raw: str, ship_name: str) -> str:
        if not ship_name:
            return raw
        match = PLACEHOLDER_PREFIX.match(raw)
        if match:
            # "{namecode:197}(μ兵装)" -> "博伊西(μ兵装)"
            return (ship_name + match.group("suffix")).strip()
        if raw and PLACEHOLDER.search(raw):
            # "小{namecode:480}" -> "小埃吉尔"; only accept when the ship's own
            # name ends up in the result, so placeholders that point at some
            # other entity are rejected.
            candidate = PLACEHOLDER.sub(ship_name, raw).strip()
            if candidate and ship_name in candidate:
                return candidate
        return ship_name

    def ship_name(self, skin: SkinInfo) -> str:
        ship = self.ship_of(skin)
        return ship.name if ship else ""
