"""Write unpacked models into ``<output>/<ship>/<skin>/`` and build index.json.

Only ``index.json`` and the files it references live in the output directory;
the incremental manifest is kept in the cache directory instead.
"""

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

from .unpack import Live2dModel

INDEX_NAME = "index.json"
MANIFEST_VERSION = 1


@dataclass
class SkinEntry:
    """One skin folder: the ship it belongs to plus its Cubism model(s)."""

    skin_key: str
    ship_key: str
    ship_name: str
    skin_name: str
    bundle_md5: str
    models: List[Dict[str, object]] = field(default_factory=list)

    def to_json(self) -> Dict[str, object]:
        return {
            "ship": self.ship_key,
            "ship_name": self.ship_name,
            "skin_name": self.skin_name,
            "bundle_md5": self.bundle_md5,
            "models": self.models,
        }

    @classmethod
    def from_json(cls, skin_key: str, data: Dict[str, object]) -> "SkinEntry":
        return cls(
            skin_key=skin_key,
            ship_key=str(data.get("ship") or ""),
            ship_name=str(data.get("ship_name") or ""),
            skin_name=str(data.get("skin_name") or ""),
            bundle_md5=str(data.get("bundle_md5") or ""),
            models=list(data.get("models") or []),  # type: ignore[arg-type]
        )


class Organizer:
    def __init__(self, output_dir: Path, manifest_path: Path) -> None:
        self.output_dir = Path(output_dir)
        self.manifest_path = Path(manifest_path)
        self.entries: Dict[str, SkinEntry] = {}
        self.warnings: List[str] = []

    # -- manifest (cache side, never inside the output directory) ---------
    def load_manifest(self) -> None:
        if not self.manifest_path.is_file():
            return
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("version") != MANIFEST_VERSION:
            return
        for skin_key, entry in (data.get("skins") or {}).items():
            self.entries[skin_key] = SkinEntry.from_json(skin_key, entry)

    def save_manifest(self, client: str) -> None:
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": MANIFEST_VERSION,
            "client": client,
            "skins": {key: entry.to_json() for key, entry in sorted(self.entries.items())},
        }
        self.manifest_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )

    # -- files ------------------------------------------------------------
    def skin_dir(self, entry: SkinEntry) -> Path:
        return self.output_dir / entry.ship_key / entry.skin_key

    def write_skin(self, entry: SkinEntry, models: List[Live2dModel]) -> None:
        directory = self.skin_dir(entry)
        directory.mkdir(parents=True, exist_ok=True)

        written: List[str] = []
        for model in models:
            for relative, data in model.files().items():
                target = directory / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                written.append(relative)

        # drop anything this skin no longer produces
        keep = {Path(name).as_posix() for name in written}
        for existing in sorted(directory.rglob("*"), key=lambda p: -len(p.parts)):
            if not existing.is_file():
                continue
            relative = existing.relative_to(directory).as_posix()
            if relative in keep:
                continue
            try:
                existing.unlink()
            except OSError as exc:
                self.warnings.append("cannot remove stale {}: {}".format(existing, exc))
        for existing in sorted(directory.rglob("*"), key=lambda p: -len(p.parts)):
            if not existing.is_dir():
                continue
            try:
                if not any(existing.iterdir()):
                    existing.rmdir()
            except OSError as exc:
                self.warnings.append("cannot remove empty {}: {}".format(existing, exc))

        entry.models = [model.metadata() for model in models]
        self.entries[entry.skin_key] = entry

    def remove_skin(self, skin_key: str) -> bool:
        entry = self.entries.pop(skin_key, None)
        if entry is None:
            return False
        directory = self.skin_dir(entry)
        if directory.is_dir():
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                self.warnings.append("cannot remove {}: {}".format(directory, exc))
                self.entries[skin_key] = entry
                return False
        ship_dir = self.output_dir / entry.ship_key
        try:
            next(ship_dir.iterdir())
        except StopIteration:
            try:
                ship_dir.rmdir()
            except OSError:
                pass
        except OSError:
            pass
        return True

    # -- index ------------------------------------------------------------
    def build_index(self) -> Dict[str, object]:
        ships: Dict[str, Dict[str, object]] = {}
        for entry in self.entries.values():
            ship = ships.setdefault(
                entry.ship_key,
                {"chName": entry.ship_name or entry.skin_key, "skins": {}},
            )
            skins = ship["skins"]
            skins[entry.skin_key] = {  # type: ignore[index]
                "chName": entry.skin_name or entry.skin_key,
                "models": entry.models,
            }
        return {key: ships[key] for key in sorted(ships)}

    def write_index(self) -> Path:
        index = self.build_index()
        target = self.output_dir / INDEX_NAME
        self.output_dir.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        return target
