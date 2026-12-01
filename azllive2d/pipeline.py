"""End-to-end pipeline: version check -> incremental download -> unpack -> index."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import config
from .hashlist import HashEntry, parse_hash_list
from .names import NameCatalog
from .net import GateResponse, HttpDownloader, VersionInfo, fetch_gate, normalize_cdn_urls
from .organize import Organizer, SkinEntry
from .sharecfg import ShareCfgTable
from .unpack import Live2dModel, unpack_bundle

SKIN_TABLE_KEYS = ("name", "prefab", "painting", "ship_group", "group_index")
SHIP_TABLE_KEYS = ("name", "nationality", "type", "star")


class PipelineError(RuntimeError):
    pass


@dataclass
class PipelineOptions:
    client: str = config.DEFAULT_CLIENT
    output_dir: Path = config.DEFAULT_OUTPUT_DIR
    cache_dir: Path = config.DEFAULT_CACHE_DIR
    jobs: int = 8
    force: bool = False


@dataclass
class RunSummary:
    client: str = ""
    assets_version: str = ""
    updated_skins: int = 0
    reused_skins: int = 0
    removed_skins: int = 0
    downloaded_files: int = 0
    downloaded_bytes: int = 0
    cache_files: int = 0
    cache_bytes: int = 0
    unmatched: List[str] = field(default_factory=list)
    failures: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class _PlannedSkin:
    bundle: HashEntry
    skin_key: str
    entry: SkinEntry
    kind: str = "update"


def _human_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return "{:.1f} {}".format(size, unit)
        size /= 1024
    return "{:.1f} GB".format(size)


class Pipeline:
    def __init__(self, options: PipelineOptions) -> None:
        self.options = options
        self.config = config.client_config(options.client)
        self.cache_root = Path(options.cache_dir) / self.config.name
        self.bundle_dir = self.cache_root / "bundles"
        self.hash_file = self.cache_root / "hashes_l2d.csv"
        self.name_hash_file = self.cache_root / "hashes_azl.csv"
        self.version_file = self.cache_root / "version.json"
        self.name_raw = ""
        self.summary = RunSummary(client=self.config.name)

    # -- helpers ----------------------------------------------------------
    def log(self, message: str) -> None:
        print(message, flush=True)

    def _load_stored_version(self) -> Dict[str, object]:
        if not self.version_file.is_file():
            return {}
        try:
            return json.loads(self.version_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _cached_bundle(self, entry: HashEntry) -> Optional[Path]:
        path = self.bundle_dir / entry.md5
        if path.is_file() and path.stat().st_size == entry.size:
            return path
        return None

    def _manifest_path(self) -> Path:
        """Keep one manifest per output directory, inside the cache."""
        key = str(Path(self.options.output_dir).resolve()).casefold()
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        return self.cache_root / "manifests" / (digest + ".json")

    def _make_organizer(self) -> Organizer:
        return Organizer(Path(self.options.output_dir), self._manifest_path())

    def _select_entries(self, hashes: Dict[str, HashEntry]) -> List[HashEntry]:
        entries = [
            entry
            for entry in hashes.values()
            if entry.path.startswith(config.LIVE2D_PREFIX)
        ]
        entries.sort(key=lambda entry: entry.path)
        return entries

    def _can_reuse(
        self,
        organizer: Organizer,
        existing: Optional[SkinEntry],
        planned: _PlannedSkin,
    ) -> bool:
        """True when the skin is already on disk with the current bundle."""
        if self.options.force or existing is None:
            return False
        if existing.ship_key != planned.entry.ship_key:
            return False
        if not existing.models or not self._skin_files_exist(organizer, existing):
            return False
        return existing.bundle_md5 == planned.entry.bundle_md5

    def _save_state(
        self, version: VersionInfo, cdn_urls: Sequence[str], hashes_text: str
    ) -> None:
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.hash_file.write_text(hashes_text, encoding="utf-8")
        payload = {
            "client": self.config.name,
            "version": version.version,
            "raw": version.raw,
            "name_raw": self.name_raw,
            "cdn": list(cdn_urls),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.version_file.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )

    # -- downloads --------------------------------------------------------
    def _download_all(self, downloader: HttpDownloader, entries: Sequence[HashEntry]) -> None:
        if not entries:
            return
        self.bundle_dir.mkdir(parents=True, exist_ok=True)
        total = len(entries)
        done = 0
        started = time.time()
        failures: List[Tuple[str, str]] = []

        def task(entry: HashEntry) -> Tuple[HashEntry, Optional[str]]:
            target = self.bundle_dir / entry.md5
            try:
                downloader.download(entry.resource_path, target, entry.size, entry.md5)
                return entry, None
            except Exception as exc:  # noqa: BLE001 - reported to the user
                return entry, str(exc)

        with ThreadPoolExecutor(max_workers=max(1, self.options.jobs)) as pool:
            futures = [pool.submit(task, entry) for entry in entries]
            for future in as_completed(futures):
                entry, error = future.result()
                done += 1
                if error:
                    failures.append((entry.path, error))
                    if len(failures) <= 3:
                        self.log("  failed {}: {}".format(entry.path, error))
                self.summary.downloaded_files += 0 if error else 1
                self.summary.downloaded_bytes += 0 if error else entry.size
                if done == total or done % 10 == 0:
                    speed = self.summary.downloaded_bytes / max(time.time() - started, 0.001)
                    self.log(
                        "  downloaded {}/{} ({}, {}/s)".format(
                            done,
                            total,
                            _human_bytes(self.summary.downloaded_bytes),
                            _human_bytes(speed),
                        )
                    )
        self.summary.failures.extend(failures)

    # -- name tables ------------------------------------------------------
    def _name_table_entries(
        self, downloader: HttpDownloader, gate: GateResponse
    ) -> List[HashEntry]:
        """Locate the two ``sharecfgdata`` bundles that hold the names.

        They live in the big ``azhash`` group rather than the Live2D one, so
        that list has to be fetched too.
        """
        azl = gate.versions.get(config.VERSION_AZL)
        if azl is None:
            raise PipelineError(
                "gate server did not report an {} version".format(config.VERSION_AZL)
            )
        reuse = (
            not self.options.force
            and self._load_stored_version().get("name_raw") == azl.raw
            and self.name_hash_file.is_file()
        )
        if reuse:
            text = self.name_hash_file.read_text(encoding="utf-8")
        else:
            self.log("names: downloading {}".format(azl.url_path))
            text = downloader.get_text(azl.url_path)
            self.cache_root.mkdir(parents=True, exist_ok=True)
            self.name_hash_file.write_text(text, encoding="utf-8")
        self.name_raw = azl.raw
        try:
            hashes = parse_hash_list(text)
        except ValueError as exc:
            raise PipelineError("cannot parse the azhash list: {}".format(exc))
        entries: List[HashEntry] = []
        for path in (config.TABLE_SKIN, config.TABLE_SHIP):
            entry = hashes.get(path)
            if entry is None:
                raise PipelineError(
                    "the CDN hash list does not contain {}, cannot resolve names".format(path)
                )
            entries.append(entry)
        return entries

    def _build_catalog(self, paths: Sequence[Path]) -> NameCatalog:
        skin_rows = ShareCfgTable.load(paths[0]).rows(SKIN_TABLE_KEYS)
        ship_rows = ShareCfgTable.load(paths[1]).rows(SHIP_TABLE_KEYS)
        self.log(
            "names: parsed {} skins / {} ships from sharecfgdata".format(
                len(skin_rows), len(ship_rows)
            )
        )
        return NameCatalog(skin_rows, ship_rows)

    # -- main -------------------------------------------------------------
    def run(self) -> RunSummary:
        self.log("client: {} ({})".format(self.config.name, self.config.description))
        self.log("gate: {}:{}".format(self.config.gate_host, self.config.gate_port))
        gate = fetch_gate(self.config)
        version = gate.l2d()
        self.summary.assets_version = version.version
        self.log("assets version: {}".format(version.version))

        cdn_urls = normalize_cdn_urls(self.config.cdn_url, gate.cdn_urls)
        self.log("cdn: {}".format(", ".join(cdn_urls)))

        stored = self._load_stored_version()
        reuse_hash_file = (
            not self.options.force
            and stored.get("raw") == version.raw
            and self.hash_file.is_file()
        )

        with HttpDownloader(cdn_urls) as downloader:
            try:
                if reuse_hash_file:
                    self.log("hash list: unchanged, reusing cache")
                    hashes_text = self.hash_file.read_text(encoding="utf-8")
                    hashes = parse_hash_list(hashes_text)
                else:
                    self.log("hash list: downloading {}".format(version.url_path))
                    hashes_text = downloader.get_text(version.url_path)
                    hashes = parse_hash_list(hashes_text)
                    self.log("  {} entries".format(len(hashes)))
            except ValueError as exc:
                raise PipelineError("cannot parse the CDN hash list: {}".format(exc))

            entries = self._select_entries(hashes)
            if not entries:
                # never let a broken/empty list wipe the existing output
                raise PipelineError(
                    "the CDN hash list contains no {} bundles".format(config.LIVE2D_PREFIX)
                )
            self.log("live2d bundles: {}".format(len(entries)))

            name_entries = self._name_table_entries(downloader, gate)
            name_missing = [
                entry for entry in name_entries if self._cached_bundle(entry) is None
            ]

            self._download_all(downloader, name_missing)
            if any(self._cached_bundle(entry) is None for entry in name_entries):
                raise PipelineError("could not download the sharecfgdata name tables")
            catalog = self._build_catalog(
                [self.bundle_dir / entry.md5 for entry in name_entries]
            )

            self._save_state(version, cdn_urls, hashes_text)

            organizer = self._make_organizer()
            organizer.load_manifest()

            actions: List[_PlannedSkin] = []
            to_download: List[HashEntry] = []
            for entry in entries:
                base = entry.path[len(config.LIVE2D_PREFIX):]
                resolved = catalog.resolve(base)
                if resolved is None:
                    self.summary.unmatched.append(base)
                    continue
                skin, variant = resolved
                planned = _PlannedSkin(
                    bundle=entry,
                    skin_key=base,
                    entry=SkinEntry(
                        skin_key=base,
                        ship_key=catalog.ship_key(skin),
                        ship_name=catalog.ship_name(skin),
                        skin_name=catalog.skin_name(skin, variant),
                        bundle_md5=entry.md5,
                    ),
                )
                existing = organizer.entries.get(base)
                if self._can_reuse(organizer, existing, planned):
                    planned.kind = "reuse"
                else:
                    planned.kind = "update"
                    # the bundle only has to be fetched when it is not already
                    # in the cache; re-unpacking (``--force``) still works offline
                    if self._cached_bundle(entry) is None:
                        to_download.append(entry)
                actions.append(planned)

            self.log(
                "cache: {} bundle(s) to download ({})".format(
                    len(to_download), _human_bytes(sum(e.size for e in to_download))
                )
            )
            self._download_all(downloader, to_download)

        if self.summary.failures:
            self.log("  {} download(s) failed".format(len(self.summary.failures)))

        current_skins = set()
        for planned in actions:
            current_skins.add(planned.skin_key)
            if planned.kind == "reuse":
                existing = organizer.entries[planned.skin_key]
                existing.ship_name = planned.entry.ship_name
                existing.skin_name = planned.entry.skin_name
                existing.bundle_md5 = planned.entry.bundle_md5
                organizer.entries[planned.skin_key] = existing
                self.summary.reused_skins += 1
                continue

            bundle_path = self._cached_bundle(planned.bundle)
            if bundle_path is None:
                self.summary.failures.append((planned.bundle.path, "missing from cache"))
                continue
            try:
                models: List[Live2dModel] = unpack_bundle(bundle_path)
            except Exception as exc:  # noqa: BLE001 - report and keep going
                self.summary.failures.append((planned.bundle.path, "unpack failed: {}".format(exc)))
                continue
            existing = organizer.entries.get(planned.skin_key)
            if existing is not None and existing.ship_key != planned.entry.ship_key:
                # the skin moved to another ship: drop the old folder only now
                # that the replacement unpacked successfully
                organizer.remove_skin(planned.skin_key)
            organizer.write_skin(planned.entry, models)
            self.summary.updated_skins += 1
            if self.summary.updated_skins % 10 == 0:
                self.log("  unpacked {} skins".format(self.summary.updated_skins))

        for skin_key in list(organizer.entries):
            if skin_key not in current_skins:
                if organizer.remove_skin(skin_key):
                    self.summary.removed_skins += 1

        organizer.save_manifest(self.config.name)
        index_path = organizer.write_index()
        for warning in organizer.warnings:
            self.log("  warning: {}".format(warning))
        self.log(
            "index: {} ({} ships, {} skins)".format(
                index_path, len(organizer.build_index()), len(organizer.entries)
            )
        )
        verified = sum(
            1 for entry in organizer.entries.values() if self._skin_files_exist(organizer, entry)
        )
        self.log("completeness: {} skins verified".format(verified))

        self.summary.cache_files, self.summary.cache_bytes = self._cache_stats()
        return self.summary

    def _cache_stats(self) -> Tuple[int, int]:
        """Count the bundles kept in the download cache and their total size."""
        if not self.bundle_dir.is_dir():
            return 0, 0
        files = 0
        total = 0
        for path in self.bundle_dir.iterdir():
            if not path.is_file():
                continue
            files += 1
            total += path.stat().st_size
        return files, total

    def _skin_files_exist(self, organizer: Organizer, entry: SkinEntry) -> bool:
        directory = organizer.skin_dir(entry)
        if not directory.is_dir():
            return False
        for model in entry.models:
            names: List[str] = []
            for key in ("model3", "moc3", "physics3"):
                value = model.get(key)
                if value:
                    names.append(str(value))
            for key in ("textures", "motions"):
                names.extend(str(item) for item in model.get(key) or [])
            for name in names:
                if not (directory / name).is_file():
                    return False
        return True
