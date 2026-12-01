"""Rebuild Cubism ``motion3.json`` files from the Unity animation clips.

The game does not ship ``.motion3.json`` files.  A Live2D model is imported
with the Cubism SDK for Unity, which turns every motion into an
``AnimationClip``; those clips are *muscle* clips, i.e. their curves are stored
in the compact Streamed/Dense/Constant form and each curve is bound to a
``CubismParameter`` through a CRC32 of the transform path.

This module decodes that representation and writes the curves back in the
``motion3.json`` segment format.  The layout of the binary format follows the
public Unity serialization (see AssetStudio's ``AnimationClip.cs``) and the
de-facto reference implementation ``UnityLive2DExtractor``.
"""

import math
import struct
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

INF = float("inf")

# Cubism stores motion values as 32-bit floats; anything beyond this range would
# come back as infinity in the reader, so it must not be emitted.
FLOAT32_MAX = 3.4028234663852886e38


def _emittable(number: float) -> bool:
    """True when a number survives a JSON round-trip into a C# ``float``."""
    return math.isfinite(number) and abs(number) <= FLOAT32_MAX

# How many floats a transform binding consumes (position/scale/euler = 3,
# rotation = 4, everything else = 1).
_TRANSFORM_CURVE_COUNT = {1: 3, 2: 4, 3: 3, 4: 3}

# ``m_Script`` class names that bind a model-level curve instead of a path.
_MODEL_BINDINGS = {
    "CubismRenderController": ("Model", "Opacity"),
    "CubismEyeBlinkController": ("Model", "EyeBlink"),
    "CubismMouthController": ("Model", "LipSync"),
}


@dataclass
class CurveKey:
    """One keyframe of a streamed curve."""

    index: int
    coeff: Tuple[float, float, float, float]
    in_slope: float = 0.0

    @property
    def value(self) -> float:
        return self.coeff[3]

    @property
    def out_slope(self) -> float:
        return self.coeff[2]

    def next_in_slope(self, dx: float, rhs: "CurveKey") -> float:
        """Incoming slope of ``rhs`` given this key as predecessor."""
        c0, c1, c2, _value = self.coeff
        if c0 == 0.0 and c1 == 0.0 and c2 == 0.0:
            return INF  # stepped segment
        dx = max(dx, 0.0001)
        dy = rhs.value - self.value
        length = 1.0 / (dx * dx)
        d1 = self.out_slope * dx
        d2 = dy + dy + dy - d1 - d1 - c1 / length
        return d2 / dx


@dataclass
class StreamedFrame:
    time: float
    keys: List[CurveKey]
    key_by_index: Dict[int, CurveKey] = field(default_factory=dict, repr=False)


@dataclass
class MotionCurve:
    target: str
    identifier: str
    # (time, value, in_slope, out_slope)
    keys: List[Tuple[float, float, float, float]] = field(default_factory=list)


@dataclass
class Motion:
    name: str
    duration: float
    sample_rate: float
    curves: List[MotionCurve] = field(default_factory=list)
    user_data: List[Dict[str, object]] = field(default_factory=list)

    def to_json(self) -> Dict[str, object]:
        """Serialize as a Cubism motion3.json document.

        The result only contains finite numbers: a slope that cannot be
        represented turns into a plain linear segment instead of leaking
        ``Infinity`` into the file, which strict JSON readers reject.
        """
        segments: List[Dict[str, object]] = []
        total_segments = 1
        total_points = 1
        for curve in self.curves:
            points = curve.keys
            if not points:
                continue
            payload: List[float] = [0.0, points[0][1]]
            index = 1
            while index < len(points):
                time, value, in_slope, _out_slope = points[index]
                previous = points[index - 1]
                # A 0.01s plateau is how the Cubism importer marks an
                # "inverse stepped" segment that briefly leaves a value.
                if abs(time - previous[0] - 0.01) < 0.0001 and index + 1 < len(points):
                    following = points[index + 1]
                    if following[1] == value:
                        payload.extend([3.0, following[0], following[1]])
                        index += 2
                        total_points += 1
                        total_segments += 1
                        continue
                if in_slope == INF:
                    payload.extend([2.0, time, value])
                    total_points += 1
                elif previous[3] == 0.0 and abs(in_slope) < 0.0001:
                    payload.extend([0.0, time, value])
                    total_points += 1
                else:
                    tangent = (time - previous[0]) / 3.0
                    handle_in = (
                        previous[0] + tangent,
                        previous[3] * tangent + previous[1],
                    )
                    handle_out = (
                        time - tangent,
                        value - in_slope * tangent,
                    )
                    if all(
                        _emittable(number)
                        for number in handle_in + handle_out + (value,)
                    ):
                        payload.extend(
                            [
                                1.0,
                                handle_in[0],
                                handle_in[1],
                                handle_out[0],
                                handle_out[1],
                                time,
                                value,
                            ]
                        )
                        total_points += 3
                    else:
                        # Unity marks steep transitions with huge slopes; a
                        # bezier would overflow, so emit a linear segment.
                        payload.extend([0.0, time, value])
                        total_points += 1
                total_segments += 1
                index += 1
            segments.append({"Target": curve.target, "Id": curve.identifier, "Segments": payload})

        total_user_data = sum(len(str(item.get("Value") or "")) for item in self.user_data)
        document: Dict[str, object] = {
            "Version": 3,
            "Meta": {
                "Duration": round(
                    self.duration if math.isfinite(self.duration) else 0.0, 6
                ),
                "Fps": self.sample_rate,
                "Loop": True,
                "AreBeziersRestricted": True,
                "CurveCount": len(segments),
                "TotalSegmentCount": total_segments,
                "TotalPointCount": total_points,
                "UserDataCount": len(self.user_data),
                "TotalUserDataSize": total_user_data,
            },
            "Curves": segments,
        }
        if self.user_data:
            document["UserData"] = self.user_data
        return document


def read_streamed_frames(data: Sequence[int]) -> List[StreamedFrame]:
    """Decode ``m_StreamedClip.data`` into frames of curve keys."""
    if not data:
        return []
    buffer = struct.pack("<%dI" % len(data), *data)
    frames: List[StreamedFrame] = []
    position = 0
    size = len(buffer)
    while position + 8 <= size:
        time = struct.unpack_from("<f", buffer, position)[0]
        count = struct.unpack_from("<i", buffer, position + 4)[0]
        position += 8
        if count < 0 or position + count * 20 > size:
            break
        keys: List[CurveKey] = []
        for _ in range(count):
            index = struct.unpack_from("<i", buffer, position)[0]
            coeff = struct.unpack_from("<ffff", buffer, position + 4)
            keys.append(CurveKey(index=index, coeff=coeff))
            position += 20
        frame = StreamedFrame(time=time, keys=keys)
        frame.key_by_index = {key.index: key for key in keys}
        frames.append(frame)

    # Incoming slopes are derived from the previous key of the same curve.
    for frame_index in range(2, len(frames)):
        frame = frames[frame_index]
        for key in frame.keys:
            for previous_index in range(frame_index - 1, -1, -1):
                previous_frame = frames[previous_index]
                previous = previous_frame.key_by_index.get(key.index)
                if previous is not None:
                    key.in_slope = previous.next_in_slope(
                        frame.time - previous_frame.time, key
                    )
                    break
    return frames


def transform_path_map(
    transforms: Dict[int, Tuple[int, int]],
    name_of_gameobject: Dict[int, str],
) -> Dict[int, str]:
    """Build a CRC32(path) -> path map for every transform in the hierarchy.

    ``transforms`` maps a transform path id to ``(gameobject id, father id)``.
    Every path suffix is registered because Unity stores the CRC of the path
    relative to the animated root, which is not always the model root.
    """
    children: Dict[int, List[int]] = {}
    roots: List[int] = []
    for path_id, (_go_id, father_id) in transforms.items():
        if father_id and father_id in transforms:
            children.setdefault(father_id, []).append(path_id)
        else:
            roots.append(path_id)

    mapping: Dict[int, str] = {}

    def walk(path_id: int, prefix: str) -> None:
        go_id = transforms[path_id][0]
        name = name_of_gameobject.get(go_id, "")
        path = (prefix + "/" + name) if prefix else name
        if name:
            _register_path(mapping, path)
        for child in children.get(path_id, ()):
            walk(child, path)

    for root in sorted(roots):
        walk(root, "")
    return mapping


def _register_path(mapping: Dict[int, str], path: str) -> None:
    while True:
        mapping.setdefault(zlib.crc32(path.encode("utf-8")) & 0xFFFFFFFF, path)
        cut = path.find("/")
        if cut < 0:
            return
        path = path[cut + 1:]


def _curve_step(binding: Dict[str, object]) -> int:
    attribute = int(binding.get("attribute") or 0)
    type_id = int(binding.get("typeID") or 0)
    if _is_transform(type_id):
        return _TRANSFORM_CURVE_COUNT.get(attribute, 1)
    return 1


class BindingIndex:
    """Map a curve index to the generic binding that owns it.

    Unity stores one flat curve space per clip; ``FindBinding`` walks the
    bindings adding up how many curves each one consumes.  Doing that for every
    key of every frame is far too slow, so the map is built once per clip.
    """

    def __init__(self, bindings: Sequence[Dict[str, object]]) -> None:
        self._by_curve: Dict[int, Dict[str, object]] = {}
        curve = 0
        for binding in bindings:
            step = _curve_step(binding)
            for offset in range(step):
                self._by_curve[curve + offset] = binding
            curve += step

    def get(self, index: int) -> Optional[Dict[str, object]]:
        return self._by_curve.get(index)


def _is_transform(type_id: int) -> bool:
    # Unity class id 4 == Transform; 224 == RectTransform.
    return type_id in (4, 224)


class MotionReader:
    """Convert the AnimationClips of one Live2D model into :class:`Motion`s."""

    def __init__(self, path_map: Dict[int, str], script_names: Dict[int, str]) -> None:
        self.path_map = path_map
        self.script_names = script_names

    # -- binding -> (target, id) ------------------------------------------
    def _resolve(self, binding: Dict[str, object]) -> Optional[Tuple[str, str]]:
        path_id = int(binding.get("path") or 0)
        if path_id:
            path = self.path_map.get(path_id)
            if not path:
                return None
            segments = path.split("/")
            if len(segments) < 2:
                return None
            identifier = segments[-1]
            target = segments[-2]
            if target == "Parameters":
                target = "Parameter"
            elif target == "Parts":
                target = "PartOpacity"
            if target not in ("Parameter", "PartOpacity"):
                return None
            return target, identifier
        script = binding.get("script") or {}
        script_id = int(script.get("m_PathID") or 0) if isinstance(script, dict) else 0
        name = self.script_names.get(script_id, "")
        return _MODEL_BINDINGS.get(name)

    # -- clip -> motion ---------------------------------------------------
    def convert(self, clip: Dict[str, object]) -> Optional[Motion]:
        name = str(clip.get("m_Name") or "")
        muscle = clip.get("m_MuscleClip") or {}
        if not isinstance(muscle, dict):
            return None
        clip_data = muscle.get("m_Clip") or {}
        # UnityPy wraps the nested ``Clip`` struct in a single "data" node.
        if "m_StreamedClip" not in clip_data and isinstance(clip_data.get("data"), dict):
            clip_data = clip_data["data"]  # type: ignore[assignment]
        bindings = (clip.get("m_ClipBindingConstant") or {}).get("genericBindings") or []
        duration = float(muscle.get("m_StopTime") or 0.0)

        tracks: Dict[Tuple[str, str], MotionCurve] = {}
        order: List[Tuple[str, str]] = []
        binding_index = BindingIndex(bindings)
        track_by_curve: Dict[int, Optional[MotionCurve]] = {}

        def track_for(curve_index: int) -> Optional[MotionCurve]:
            if curve_index in track_by_curve:
                return track_by_curve[curve_index]
            curve: Optional[MotionCurve] = None
            binding = binding_index.get(curve_index)
            if binding is not None:
                resolved = self._resolve(binding)
                if resolved is not None:
                    curve = tracks.get(resolved)
                    if curve is None:
                        curve = MotionCurve(target=resolved[0], identifier=resolved[1])
                        tracks[resolved] = curve
                        order.append(resolved)
            track_by_curve[curve_index] = curve
            return curve

        streamed = clip_data.get("m_StreamedClip") or {}
        frames = read_streamed_frames(streamed.get("data") or [])
        for frame in frames[1:-1]:
            for key in frame.keys:
                curve = track_for(key.index)
                if curve is not None:
                    curve.keys.append(
                        (frame.time, key.value, key.in_slope, key.out_slope)
                    )

        dense = clip_data.get("m_DenseClip") or {}
        dense_curves = int(dense.get("m_CurveCount") or 0)
        samples = dense.get("m_SampleArray") or []
        sample_rate = float(dense.get("m_SampleRate") or 0.0) or 1.0
        begin_time = float(dense.get("m_BeginTime") or 0.0)
        stream_count = int(streamed.get("curveCount") or 0)
        for frame_index in range(int(dense.get("m_FrameCount") or 0)):
            time = begin_time + frame_index / sample_rate
            offset = frame_index * dense_curves
            for curve_index in range(dense_curves):
                position = offset + curve_index
                if position >= len(samples):
                    break
                curve = track_for(stream_count + curve_index)
                if curve is not None:
                    curve.keys.append((time, float(samples[position]), 0.0, 0.0))

        constant = (clip_data.get("m_ConstantClip") or {}).get("data") or []
        base = stream_count + dense_curves
        for curve_index in range(len(constant)):
            curve = track_for(base + curve_index)
            if curve is not None:
                value = float(constant[curve_index])
                curve.keys.append((0.0, value, 0.0, 0.0))
                curve.keys.append((duration, value, 0.0, 0.0))

        user_data: List[Dict[str, object]] = []
        for event in clip.get("m_Events") or []:
            if not isinstance(event, dict):
                continue
            user_data.append(
                {
                    "Time": float(event.get("time") or 0.0),
                    "Value": str(event.get("data") or ""),
                }
            )

        if not order:
            return None
        return Motion(
            name=name,
            duration=duration,
            sample_rate=float(clip.get("m_SampleRate") or 30.0),
            curves=[tracks[key] for key in order],
            user_data=user_data,
        )


def motion_file_name(name: str) -> str:
    """Make an animation name safe for use as a file name."""
    cleaned = "".join("_" if ch in '\\/:*?"<>|' else ch for ch in name).strip()
    return cleaned or "motion"
