"""Parsing and diffing of the CDN hash lists (``path,size,md5`` CSV)."""

from dataclasses import dataclass
from typing import Dict


@dataclass(frozen=True)
class HashEntry:
    path: str
    size: int
    md5: str

    @property
    def resource_path(self) -> str:
        """Path of the resource on the CDN (relative to ``/android/``)."""
        return "resource/" + self.md5


class HashListError(ValueError):
    pass


def parse_hash_list(text: str) -> Dict[str, HashEntry]:
    entries: Dict[str, HashEntry] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) != 3:
            raise HashListError("malformed hash list line: {!r}".format(line))
        path, size, md5 = parts
        entries[path] = HashEntry(path=path, size=int(size), md5=md5)
    return entries
