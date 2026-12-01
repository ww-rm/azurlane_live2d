"""Network layer: gate server queries and CDN downloads."""

import hashlib
import os
import socket
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

import requests

from .config import ClientConfig, VERSION_L2D

# The game talks a small protobuf protocol ("p10") to its gate server:
#   request  = 7 byte header + payload
#   header   = length(2, big endian, payload + 5) | 0x00 | command(2) | index(2)
# A version request is command 10800 with state=21 and platform="0"; the gate
# answers with command 10801 carrying the version strings (field 4) and the
# CDN host list (field 10).
GATE_COMMAND_VERSION = 10800
GATE_FIELD_HASH = 4
GATE_FIELD_CDN = 10
ADV_HEADER_LEN = 7
HEADER_NOID_LEN = ADV_HEADER_LEN - 2


class NetworkError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# minimal protobuf helpers (only varint and length-delimited fields are used)
# --------------------------------------------------------------------------
def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise NetworkError("truncated protobuf varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def parse_protobuf(buf: bytes) -> Dict[int, List[Tuple[int, object]]]:
    """Split a protobuf message into ``field number -> [(wire type, value)]``."""
    fields: Dict[int, List[Tuple[int, object]]] = {}
    pos = 0
    while pos < len(buf):
        key, pos = _read_varint(buf, pos)
        field_number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value, pos = _read_varint(buf, pos)
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            value = buf[pos:pos + length]
            pos += length
        elif wire_type == 5:
            value = buf[pos:pos + 4]
            pos += 4
        elif wire_type == 1:
            value = buf[pos:pos + 8]
            pos += 8
        else:  # pragma: no cover - the gate never sends other wire types
            raise NetworkError("unsupported protobuf wire type {}".format(wire_type))
        fields.setdefault(field_number, []).append((wire_type, value))
    return fields


def encode_version_request(state: int = 21, platform: bytes = b"0") -> bytes:
    """Build the 10800 version request packet."""
    payload = b"\x08" + bytes([state]) + b"\x12" + bytes([len(platform)]) + platform
    total = (len(payload) or 1) + HEADER_NOID_LEN
    header = (
        total.to_bytes(2, "big")
        + b"\x00"
        + GATE_COMMAND_VERSION.to_bytes(2, "big")
        + (0).to_bytes(2, "big")
    )
    return header + payload


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise NetworkError("connection closed by gate server")
        data += chunk
    return data


# --------------------------------------------------------------------------
# version information
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class VersionInfo:
    """One ``$type$...`` version entry returned by the gate server."""

    type_name: str
    version: str
    raw: str

    @property
    def url_path(self) -> str:
        """Path of the hash file on the CDN (relative to ``/android/``)."""
        return "hash/" + self.raw


@dataclass
class GateResponse:
    """Everything the gate server tells us about the current build."""

    versions: Dict[str, VersionInfo] = field(default_factory=dict)
    cdn_urls: List[str] = field(default_factory=list)

    def l2d(self) -> VersionInfo:
        info = self.versions.get(VERSION_L2D)
        if info is None:
            raise NetworkError(
                "gate server did not report an {} version".format(VERSION_L2D)
            )
        return info


def parse_version_string(raw: str) -> VersionInfo:
    parts = raw.split("$")[1:]
    if not parts:
        raise NetworkError("malformed version string {!r}".format(raw))
    type_name = parts[0]
    # $l2dhash$1625$2654d8424fcbda04  ->  version "1625"
    version = parts[1] if len(parts) >= 3 else ""
    return VersionInfo(type_name=type_name, version=version, raw=raw)


def fetch_gate(config: ClientConfig, timeout: float = 20.0) -> GateResponse:
    """Ask the gate server for versions and CDN hosts."""
    try:
        sock = socket.create_connection((config.gate_host, config.gate_port), timeout=timeout)
    except OSError as exc:
        raise NetworkError(
            "cannot reach gate server {}:{}: {}".format(config.gate_host, config.gate_port, exc)
        )
    try:
        sock.sendall(encode_version_request())
        header = _recv_exact(sock, ADV_HEADER_LEN)
        if header[2] != 0:
            raise NetworkError("unexpected gate response header")
        payload_size = int.from_bytes(header[0:2], "big") - HEADER_NOID_LEN
        command_id = int.from_bytes(header[3:5], "big")
        if command_id != GATE_COMMAND_VERSION + 1:
            raise NetworkError("unexpected gate response command {}".format(command_id))
        payload = _recv_exact(sock, payload_size)
    finally:
        sock.close()

    fields = parse_protobuf(payload)
    versions: Dict[str, VersionInfo] = {}
    for wire_type, value in fields.get(GATE_FIELD_HASH, []):
        if wire_type != 2:
            continue
        raw = value.decode("utf-8", "replace")
        if not raw.startswith("$"):
            continue
        info = parse_version_string(raw)
        versions[info.type_name] = info
    cdn_urls = [
        value.decode("utf-8", "replace").rstrip("/")
        for wire_type, value in fields.get(GATE_FIELD_CDN, [])
        if wire_type == 2
    ]
    return GateResponse(versions=versions, cdn_urls=cdn_urls)


def normalize_cdn_urls(primary: str, extra: Iterable[str]) -> List[str]:
    urls: List[str] = []
    for url in [primary] + list(extra):
        if not url:
            continue
        url = url.rstrip("/")
        if url not in urls:
            urls.append(url)
    return urls


# --------------------------------------------------------------------------
# HTTP downloader
# --------------------------------------------------------------------------
class HttpDownloader:
    """Small retrying downloader working against a list of CDN hosts."""

    def __init__(
        self,
        cdn_urls: List[str],
        timeout: float = 30.0,
        retries: int = 3,
        user_agent: str = "azllive2d/1.0 (+https://github.com/)",
    ) -> None:
        self.cdn_urls = cdn_urls
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent})

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "HttpDownloader":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _urls(self, path: str) -> Iterable[str]:
        for base in self.cdn_urls:
            yield "{}/android/{}".format(base, path.lstrip("/"))

    def get_text(self, path: str) -> str:
        last_error: Optional[Exception] = None
        for _attempt in range(self.retries):
            for url in self._urls(path):
                try:
                    response = self.session.get(url, timeout=self.timeout)
                    if response.status_code == 200:
                        return response.text
                    last_error = NetworkError("HTTP {} for {}".format(response.status_code, url))
                except requests.RequestException as exc:
                    last_error = exc
            time.sleep(1.0)
        raise NetworkError("failed to download {}: {}".format(path, last_error))

    def download(
        self,
        path: str,
        destination: os.PathLike,
        expected_size: Optional[int] = None,
        expected_md5: Optional[str] = None,
    ) -> None:
        """Download a CDN ``path`` to ``destination``, verifying size and md5."""
        destination = os.fspath(destination)
        last_error: Optional[Exception] = None
        for _attempt in range(self.retries):
            for url in self._urls(path):
                tmp_path = destination + ".part"
                try:
                    with self.session.get(url, timeout=self.timeout, stream=True) as response:
                        if response.status_code != 200:
                            last_error = NetworkError("HTTP {} for {}".format(response.status_code, url))
                            continue
                        digest = hashlib.md5()
                        written = 0
                        with open(tmp_path, "wb") as handle:
                            for chunk in response.iter_content(chunk_size=262144):
                                if not chunk:
                                    continue
                                handle.write(chunk)
                                digest.update(chunk)
                                written += len(chunk)
                    if expected_size is not None and written != expected_size:
                        raise NetworkError(
                            "size mismatch for {}: got {} expected {}".format(path, written, expected_size)
                        )
                    if expected_md5 is not None and digest.hexdigest() != expected_md5:
                        raise NetworkError(
                            "md5 mismatch for {}: got {} expected {}".format(
                                path, digest.hexdigest(), expected_md5
                            )
                        )
                    os.replace(tmp_path, destination)
                    return
                except (requests.RequestException, NetworkError, OSError) as exc:
                    last_error = exc
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
            time.sleep(1.0)
        raise NetworkError("failed to download {}: {}".format(path, last_error))
