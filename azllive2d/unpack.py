"""Extract a standard Cubism model from one ``live2d/<name>`` asset bundle.

The game ships Live2D models the way the Cubism SDK for Unity imports them,
not as a ready-to-use Cubism folder: the ``.moc3`` binary lives inside a
``CubismMoc`` component, the physics document is a ``TextAsset``, the textures
are ``Texture2D`` objects named ``texture_00``, ``texture_01``, ..., and every
motion is an ``AnimationClip``.  :func:`unpack_bundle` turns all of that back
into the ordinary Cubism file layout::

    <name>.model3.json
    <name>.moc3
    <name>.physics3.json
    motions/<motion>.motion3.json
    textures/texture_00.png
"""

import io
import json
import math
import os
import re
import struct
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import UnityPy

from .motion import Motion, MotionReader, motion_file_name, transform_path_map

# AzurLane bundles advertise a placeholder Unity version while their content
# was built with a modern editor; UnityPy needs the real one to pick the
# correct type trees.
FALLBACK_UNITY_VERSION = os.environ.get("AZLLIVE2D_UNITY_VERSION", "2022.3.51f1")
UnityPy.config.FALLBACK_UNITY_VERSION = FALLBACK_UNITY_VERSION

try:  # UnityPy warns about the placeholder Unity version on every bundle
    from UnityPy.helpers import UnityVersionFallbackWarning
except Exception:  # pragma: no cover - warning class is optional

    class UnityVersionFallbackWarning(Warning):  # type: ignore[no-redef]
        pass


warnings.filterwarnings("ignore", category=UnityVersionFallbackWarning)
warnings.filterwarnings("ignore", message="No valid Unity version found.*")

MODEL3_SUFFIX = ".model3.json"
PHYSICS_SUFFIXES = (".physics3", ".physics3.json")

_WINDOWS_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class UnpackError(RuntimeError):
    pass


@dataclass
class Live2dModel:
    """One Cubism model extracted from a bundle."""

    name: str
    moc3: bytes
    directory: str = ""  # "" = the skin folder itself, else a sub folder
    textures: Dict[str, bytes] = field(default_factory=dict)  # relative path -> PNG
    physics3: str = ""
    motions: List[Tuple[str, bytes]] = field(default_factory=list)  # relative path, json
    groups: List[Dict[str, object]] = field(default_factory=list)

    # -- paths -------------------------------------------------------------
    def _path(self, relative: str) -> str:
        return relative if not self.directory else self.directory + "/" + relative

    @property
    def moc3_path(self) -> str:
        return self._path(self.name + ".moc3")

    @property
    def model3_path(self) -> str:
        return self._path(self.name + MODEL3_SUFFIX)

    @property
    def physics3_path(self) -> str:
        return self._path(self.name + ".physics3.json") if self.physics3 else ""

    @property
    def texture_paths(self) -> List[str]:
        return [self._path(relative) for relative in self.textures]

    @property
    def motion_paths(self) -> List[str]:
        return [self._path(relative) for relative, _data in self.motions]

    # -- documents ---------------------------------------------------------
    def build_model3(self) -> Dict[str, object]:
        references: Dict[str, object] = {
            "Moc": self.name + ".moc3",
            "Textures": list(self.textures),
        }
        if self.physics3:
            references["Physics"] = self.name + ".physics3.json"
        if self.motions:
            references["Motions"] = {
                "": [{"File": relative} for relative, _data in self.motions]
            }
        document: Dict[str, object] = {"Version": 3, "FileReferences": references}
        if self.groups:
            document["Groups"] = self.groups
        return document

    def files(self) -> Dict[str, bytes]:
        """All files of the model, keyed by path relative to the skin folder."""
        files: Dict[str, bytes] = {self.name + ".moc3": self.moc3}
        files[self.name + MODEL3_SUFFIX] = _json_bytes(self.build_model3())
        if self.physics3:
            files[self.name + ".physics3.json"] = self.physics3.encode("utf-8")
        for relative, data in self.motions:
            files[relative] = data
        for relative, data in self.textures.items():
            files[relative] = data
        if self.directory:
            files = {self._path(relative): data for relative, data in files.items()}
        return files

    def metadata(self) -> Dict[str, object]:
        """Compact description for ``index.json``."""
        entry: Dict[str, object] = {
            "name": self.name,
            "model3": self.model3_path,
            "moc3": self.moc3_path,
            "textures": self.texture_paths,
            "motions": self.motion_paths,
        }
        if self.physics3_path:
            entry["physics3"] = self.physics3_path
        return entry


def _sanitise_json(value: object) -> object:
    """Replace non-finite floats so the written JSON stays strictly valid.

    Python happily emits ``Infinity`` / ``NaN``, which are not part of JSON and
    are rejected by C# readers such as ``System.Text.Json`` or Newtonsoft.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, dict):
        return {key: _sanitise_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitise_json(item) for item in value]
    return value


def _json_text(document: object) -> str:
    """Serialize a document as compact JSON (no spaces, single line)."""
    return json.dumps(
        _sanitise_json(document), ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _json_bytes(document: object) -> bytes:
    return _json_text(document).encode("utf-8")


def _safe_name(name: str) -> str:
    return _WINDOWS_BAD_CHARS.sub("_", name).strip() or "model"


# --------------------------------------------------------------------------
# bundle parsing helpers
# --------------------------------------------------------------------------
def _pptr_path_id(raw: bytes, offset: int) -> int:
    """Read the ``m_PathID`` of a PPtr that starts at ``offset``."""
    if len(raw) < offset + 12:
        return 0
    return struct.unpack_from("<q", raw, offset + 4)[0]


def _moc_bytes(tree: Dict[str, object]) -> bytes:
    """Pull the moc3 payload out of a ``CubismMoc`` component."""
    for key, value in tree.items():
        if isinstance(value, (bytes, bytearray)):
            data = bytes(value)
        elif isinstance(value, list) and value and isinstance(value[0], int):
            data = bytes(value)
        else:
            continue
        if data[:4] == b"MOC3":
            return data
    return b""


def _texture_png(texture: object) -> Optional[bytes]:
    try:
        image = texture.image  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - unsupported texture format
        return None
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


def _clip_document(obj: object) -> Optional[Dict[str, object]]:
    try:
        tree = obj.read_typetree()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - broken/missing type tree
        return None
    return tree if isinstance(tree, dict) else None


@dataclass
class _BundleContents:
    bundle_name: str
    textures: Dict[str, bytes] = field(default_factory=dict)
    text_assets: Dict[str, bytes] = field(default_factory=dict)
    clips: List[Dict[str, object]] = field(default_factory=list)
    mocs: List[Tuple[str, bytes]] = field(default_factory=list)
    groups: List[Dict[str, object]] = field(default_factory=list)
    path_map: Dict[int, str] = field(default_factory=dict)
    script_names: Dict[int, str] = field(default_factory=dict)


def _read_bundle(path: Union[str, Path]) -> _BundleContents:
    env = UnityPy.load(str(path))
    contents = _BundleContents(bundle_name="")

    mono_scripts: Dict[int, str] = {}
    transforms: Dict[int, Tuple[int, int]] = {}
    game_object_names: Dict[int, str] = {}
    behaviours: List[Tuple[object, int]] = []  # (object, script path id)
    objects = list(env.objects)

    for obj in objects:
        kind = obj.type.name
        try:
            if kind == "MonoScript":
                script = obj.read()
                mono_scripts[obj.path_id] = getattr(script, "m_ClassName", "") or ""
            elif kind == "AssetBundle":
                bundle = obj.read()
                contents.bundle_name = getattr(bundle, "m_Name", "") or ""
            elif kind == "Texture2D":
                texture = obj.read()
                name = getattr(texture, "m_Name", "") or ""
                if name:
                    data = _texture_png(texture)
                    if data is None:
                        # a missing page would shift every later texture index
                        raise UnpackError(
                            "cannot decode texture {} in {}".format(name, path)
                        )
                    contents.textures[name] = data
            elif kind == "TextAsset":
                asset = obj.read()
                name = getattr(asset, "m_Name", "") or ""
                script = asset.m_Script
                payload = (
                    script.encode("utf-8", "surrogateescape")
                    if isinstance(script, str)
                    else bytes(script)
                )
                if name:
                    contents.text_assets[name] = payload
            elif kind == "Transform":
                tree = obj.read_typetree()
                go_id = (tree.get("m_GameObject") or {}).get("m_PathID", 0)
                father_id = (tree.get("m_Father") or {}).get("m_PathID", 0)
                transforms[obj.path_id] = (go_id, father_id)
            elif kind == "GameObject":
                tree = obj.read_typetree()
                game_object_names[obj.path_id] = str(tree.get("m_Name") or "")
            elif kind == "AnimationClip":
                tree = _clip_document(obj)
                if tree is not None:
                    contents.clips.append(tree)
            elif kind == "MonoBehaviour":
                raw = obj.get_raw_data()
                behaviours.append((obj, _pptr_path_id(raw, 16)))
        except UnpackError:
            raise
        except Exception:  # noqa: BLE001 - skip unreadable objects
            continue

    # Resolve the script class of every MonoBehaviour, then read the ones we
    # actually need (moc, blink/mouth markers).  ``m_Script`` sits after
    # ``m_GameObject`` (12 bytes) and ``m_Enabled`` (4 bytes aligned).
    script_of: Dict[int, str] = {}
    for obj, script_id in behaviours:
        script_of[obj.path_id] = mono_scripts.get(script_id, "")

    for obj, _script_id in behaviours:
        script_name = script_of.get(obj.path_id, "")
        if script_name == "CubismMoc":
            try:
                tree = obj.read_typetree()
            except Exception:  # noqa: BLE001
                continue
            data = _moc_bytes(tree)
            if data:
                contents.mocs.append((str(tree.get("m_Name") or ""), data))
        elif script_name in ("CubismEyeBlinkParameter", "CubismMouthParameter"):
            raw = obj.get_raw_data()
            go_id = _pptr_path_id(raw, 0)
            part_name = game_object_names.get(go_id, "")
            if not part_name:
                continue
            group_name = "EyeBlink" if script_name == "CubismEyeBlinkParameter" else "LipSync"
            group = next(
                (g for g in contents.groups if g.get("Name") == group_name), None
            )
            if group is None:
                group = {"Target": "Parameter", "Name": group_name, "Ids": []}
                contents.groups.append(group)
            group["Ids"].append(part_name)  # type: ignore[union-attr]

    contents.path_map = transform_path_map(transforms, game_object_names)
    contents.script_names = script_of
    return contents


def _select_model_name(bundle_name: str, moc_name: str, file_stem: str) -> str:
    for candidate in (moc_name, bundle_name.rsplit("/", 1)[-1], file_stem):
        candidate = _safe_name(candidate or "")
        if candidate and candidate != "model":
            return candidate
    return _safe_name(file_stem)


def _compact_json_text(text: str) -> str:
    """Re-serialize a JSON document from the bundle as compact JSON."""
    try:
        return _json_text(json.loads(text))
    except ValueError:
        return text


def _physics_document(assets: Dict[str, bytes], model_name: str) -> str:
    """Return the physics3 document that belongs to ``model_name``."""
    lowered = {name.casefold(): (name, data) for name, data in assets.items()}
    for suffix in PHYSICS_SUFFIXES:
        hit = lowered.get((model_name + suffix).casefold())
        if hit is not None:
            return _compact_json_text(hit[1].decode("utf-8", "replace"))
    # fall back to the only physics document in the bundle
    physics = [
        data
        for name, data in assets.items()
        if name.casefold().endswith(PHYSICS_SUFFIXES)
    ]
    if len(physics) == 1:
        return _compact_json_text(physics[0].decode("utf-8", "replace"))
    return ""


def _order_motions(motions: List[Motion]) -> List[Motion]:
    """Put a neutral/idle motion first so viewers open on a sane pose."""

    def sort_key(motion: Motion) -> Tuple[int, str]:
        name = motion.name.casefold()
        if name.startswith("idle") or name in ("main_1", "home"):
            return (0, name)
        return (1, name)

    return sorted(motions, key=sort_key)


def _texture_sort_key(name: str):
    """Order texture pages by their numeric suffix (``texture_00`` first).

    The number is the texture index the moc3 refers to, so it decides the order
    of the ``Textures`` array in ``model3.json``.
    """
    match = re.search(r"(\d+)$", name)
    return (int(match.group(1)) if match else 1 << 30, name.casefold())


def unpack_bundle(path: Union[str, Path]) -> List[Live2dModel]:
    """Unpack one ``live2d/<name>`` bundle into Cubism models."""
    contents = _read_bundle(path)
    if not contents.mocs:
        raise UnpackError("no CubismMoc found in {}".format(path))
    if not contents.textures:
        raise UnpackError("no texture found in {}".format(path))

    stem = Path(os.fspath(path)).name
    textures: Dict[str, bytes] = {}
    for name in sorted(contents.textures, key=_texture_sort_key):
        textures["textures/{}.png".format(_safe_name(name))] = contents.textures[name]

    reader = MotionReader(contents.path_map, contents.script_names)
    motions: List[Motion] = []
    for clip in contents.clips:
        motion = reader.convert(clip)
        if motion is not None and motion.curves:
            motions.append(motion)
    motions = _order_motions(motions)

    motion_files: List[Tuple[str, bytes]] = []
    used: set = set()
    for motion in motions:
        base = motion_file_name(motion.name)
        name = base
        index = 2
        while name.casefold() in used:
            name = "{}_{}".format(base, index)
            index += 1
        used.add(name.casefold())
        relative = "motions/{}.motion3.json".format(name)
        motion_files.append((relative, _json_bytes(motion.to_json())))

    models: List[Live2dModel] = []
    for moc_name, moc_data in contents.mocs:
        model_name = _select_model_name(contents.bundle_name, moc_name, stem)
        model = Live2dModel(
            name=model_name,
            moc3=moc_data,
            textures=dict(textures),
            physics3=_physics_document(contents.text_assets, model_name),
            motions=list(motion_files),
            groups=[dict(group) for group in contents.groups],
        )
        models.append(model)

    if len(models) > 1:  # several models in one bundle live in sub folders
        for model in models:
            model.directory = _safe_name(model.name)
    return models
