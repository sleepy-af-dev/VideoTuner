"""Colour handling shared by the SSIMULACRA2, VMAF and cropdetect paths.

SSIMULACRA2 is an SDR metric: its weights were fitted on SDR still-image
datasets and it has no concept of absolute luminance. The reference
implementation scores in linear light, colour-managed from whatever encoding
the input declares.

vszip does neither. It overwrites ``_Transfer`` with sRGB before linearising
and never reads ``_Primaries``, so an HDR input is linearised through the wrong
curve and scored in a domain the metric was never fitted for.

This module emits the VapourSynth source that tonemaps a tagged clip and
hands it to each metric the way it wants it. An HDR input goes through
libplacebo (vs-placebo), which returns BT.709 SDR video. VMAF takes that video
as limited-range YUV, which is what it was trained on. vszip gets it decoded
to linear RGBS, where both of its conversion paths early-return on such a
clip - RGBS skips its ``toRGBS``, and a linear transfer skips its sRGB step -
so the pre-converted frames reach the metric untouched.

Cropdetect is not a metric, but it needs the same thing VMAF does: an HDR
input carried to SDR by one operator, in its encoded form rather than in
light. It takes the chain at 8 bits, because the threshold it compares
against is a code value.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .constants import ASSUMED_MASTERING_PEAK
from .encoding_utils import is_hdr_video, is_pq_video
from .utils import CHROMATICITY_SCALE, master_display_arg

if TYPE_CHECKING:
    from .media import VideoInfo


#: Label for the operator that takes an HDR input to SDR before scoring. VMAF,
#: SSIMULACRA2 and crop detection all share it: neither metric is defined on
#: HDR, and crop detection needs the same conversion, so an HDR input always
#: goes through it before any of the three reads it.
SSIM2_TONEMAP_BACKEND = "libplacebo BT.2390 (vs-placebo 2.0.5)"


class LinearisationMode(StrEnum):
    """Which conversion an input's transfer requires."""

    PQ = "pq"
    HLG = "hlg"
    SDR = "sdr"


class ColourTarget(StrEnum):
    """Which consumer the converted frames are for.

    All three share the tonemapping front and differ only in what they want
    handed to them: SSIMULACRA2 scores in linear light, VMAF scores ordinary
    SDR video, and cropdetect reads 8-bit luma against a code-value threshold.
    """

    SSIM2 = "ssim2"
    VMAF = "vmaf"
    CROPDETECT = "cropdetect"


# Each consumer's last step, applied to the SDR video the tonemap returns.
# The tonemap output says BT.709 in its props (see _tonemap_source), so the
# transfer and matrix arguments below change nothing; range is load-bearing,
# since libplacebo keeps the input's range and VMAF wants limited.
#
# Only reached for HDR. An SDR clip bound for VMAF is already in the form VMAF
# wants and returns unconverted, which `colour_preamble` handles before it gets
# this far.
#
# SSIMULACRA2 gets linear light. zimg's BT.1886 assumes a black of 0, but
# libplacebo encodes with its default 1000:1 contrast, so the decode is the
# exact inverse of pl_shader_delinearize's BT.1886 branch at v7.387.0:
# L = a * (max(V, 0) + b) ** 2.4, black 1/1000 of white. zimg's version would
# make shadows 2.7x too dark at a 10% signal. _Transfer=8 stops vszip from
# decoding again: std.Expr leaves the props as they were.
#
# Cropdetect takes the same encoded SDR video as VMAF, one step shallower:
# its limit is a code value in 8-bit units, so the depth is part of what
# --cropdetect-limit means.
_BT1886_LB = math.pow(0.001, 1 / 2.4)
_BT1886_A = math.pow(1 - _BT1886_LB, 2.4)
_BT1886_B = _BT1886_LB / (1 - _BT1886_LB)

_TAIL_NAMES = {
    ColourTarget.SSIM2: "decode_for_ssim2",
    ColourTarget.VMAF: "encode_for_vmaf",
    ColourTarget.CROPDETECT: "encode_for_cropdetect",
}

_TAILS = {
    ColourTarget.SSIM2: (
        '    rgb = core.resize.Bicubic(out, format=vs.RGBS, range_s="full")\n'
        "    lin = core.std.Expr(\n"
        f'        rgb, expr="x 0 max {_BT1886_B!r} + 2.4 pow {_BT1886_A!r} *"\n'
        "    )\n"
        "    return core.std.SetFrameProps(lin, _Transfer=8)"
    ),
    ColourTarget.VMAF: (
        "    return core.resize.Bicubic(out, format=vs.YUV420P10,\n"
        '                               transfer_s="709", matrix_s="709",\n'
        '                               range_s="limited")'
    ),
    ColourTarget.CROPDETECT: (
        "    return core.resize.Bicubic(out, format=vs.YUV420P8,\n"
        '                               transfer_s="709", matrix_s="709",\n'
        '                               range_s="limited")'
    ),
}


def _tail_source(target: ColourTarget) -> str:
    """Emit the function that takes tonemapped frames to ``target``."""
    return f"def {_TAIL_NAMES[target]}(out):\n{_TAILS[target]}\n"


def linearisation_mode(color_trc: str | None) -> LinearisationMode:
    """Pick the conversion for an input's declared transfer.

    HDR is defined as the union of the PQ and HLG transfer sets, so there is no
    third HDR case that can appear here silently.

    Args:
        color_trc: Transfer characteristic from the input's metadata.

    Returns:
        The conversion to apply before scoring.
    """
    if is_pq_video(color_trc):
        return LinearisationMode.PQ
    if is_hdr_video(color_trc):
        return LinearisationMode.HLG
    return LinearisationMode.SDR


def missing_colour_tags(info: VideoInfo) -> list[str]:
    """Name the colour tags an input does not declare.

    Args:
        info: Probed metadata for the input.

    Returns:
        Tag names in the order transfer, primaries, matrix. Empty when the
        input declares all three.
    """
    absent: list[str] = []
    if not info.color_trc:
        absent.append("transfer")
    if not info.color_primaries:
        absent.append("primaries")
    if not info.color_space:
        absent.append("matrix")
    return absent


class PeakOrigin(StrEnum):
    """Where the source peak handed to the tone curve comes from."""

    MASTERING = "mastering display"
    MAXCLL = "MaxCLL"
    ASSUMED = "assumed"
    HLG = "HLG reference display"


@dataclass(frozen=True)
class ToneSource:
    """The static HDR values the tone curve is given, from the probe.

    Attributes:
        peak: Source peak luminance in cd/m2, passed as ``src_max``.
        black: Mastering display black in cd/m2, passed as ``src_min``, or
            None to leave libplacebo's default.
        primaries: Mastering display chromaticities as (x, y) pairs in the
            order red, green, blue, white point, or None when the probe has
            none. libplacebo then assumes Display P3.
        origin: Which rule chose ``peak``.
    """

    peak: float
    black: float | None
    primaries: tuple[tuple[float, float], ...] | None
    origin: PeakOrigin


# The --master-display string master_display_arg builds: chromaticities in
# 0.00002 units, green first, and luminance in 0.0001 cd/m2 units.
_X265_MASTER_DISPLAY_RE = re.compile(
    r"G\((\d+),(\d+)\)B\((\d+),(\d+)\)R\((\d+),(\d+)\)"
    + r"WP\((\d+),(\d+)\)L\((\d+),(\d+)\)"
)


def _light_level(value: str | None) -> float | None:
    """Read a probed light level such as ``"1000 cd/m2"``; None if not above 0."""
    match = re.match(r"\s*(\d+(?:\.\d+)?)", value or "")
    level = float(match.group(1)) if match else 0.0
    return level if level > 0 else None


def tonemap_source(info: VideoInfo) -> ToneSource:
    """Choose the static HDR values the tone curve is given for an input.

    Every clip of a run, the reference and each encode, gets these values in
    place of its own metadata, so a profile that overrides ``master-display``
    or ``max-cll`` cannot give its encodes a different curve. They are
    passed as arguments because vs-placebo reads the luminance props as
    floats, and an integer prop reads as 0.

    The mastering display comes from ``master_display_arg``, the same gate
    that decides what the reference encode carries. For PQ the peak is the
    mastering display peak, then MaxCLL, then an assumed 1000 cd/m2. A
    mastering peak of 0, or a black at or above the peak, counts as absent.
    HLG always uses 1000 cd/m2: libplacebo would otherwise build its curve
    from whatever MaxCLL or mastering peak an HLG input carries.

    Args:
        info: Probed metadata for the input.

    Returns:
        The values to emit into the tonemap call.
    """
    primaries: tuple[tuple[float, float], ...] | None = None
    peak: float | None = None
    black: float | None = None
    arg = master_display_arg(
        info.mastering_display_color_primaries,
        info.mastering_display_luminance,
    )
    match = _X265_MASTER_DISPLAY_RE.fullmatch(arg or "")
    if match:
        gx, gy, bx, by, rx, ry, wx, wy, lmax, lmin = (int(g) for g in match.groups())
        primaries = tuple(
            (x / CHROMATICITY_SCALE, y / CHROMATICITY_SCALE)
            for x, y in ((rx, ry), (gx, gy), (bx, by), (wx, wy))
        )
        if 0 <= lmin < lmax:
            peak = lmax / 10000
            black = lmin / 10000 if lmin > 0 else None

    if linearisation_mode(info.color_trc) is LinearisationMode.HLG:
        return ToneSource(ASSUMED_MASTERING_PEAK, None, primaries, PeakOrigin.HLG)
    if peak is not None:
        return ToneSource(peak, black, primaries, PeakOrigin.MASTERING)
    cll = _light_level(info.maximum_content_light_level)
    if cll is not None:
        return ToneSource(cll, None, primaries, PeakOrigin.MAXCLL)
    return ToneSource(ASSUMED_MASTERING_PEAK, None, primaries, PeakOrigin.ASSUMED)


# Written only for the tags a partially- or un-tagged input actually omits.
# BT.709 is the right guess for an SDR input with no tags at all - it is what
# every other tool in the chain assumes for an untagged input. It is the
# WRONG guess for an HDR one: a PQ or HLG input that omits its primaries or
# matrix is overwhelmingly BT.2020, not BT.709, so those modes fall back to
# BT.2020 instead. A missing transfer always selects SDR mode -
# linearisation_mode(None) returns SDR - so the transfer fallback is only
# ever reachable there; the PQ and HLG tables below correctly have no
# transfer entry, and a lookup that needed one would be a bug upstream.
#
# Writing the properties rather than passing resize's `_in` arguments makes
# the assumption visible in the frame properties, and is the only thing that
# works: a present property beats those arguments, and an absent one is what
# is being fixed.
_TAG_PROPS = {"transfer": "_Transfer", "primaries": "_Primaries", "matrix": "_Matrix"}

_FALLBACK_VALUES: dict[LinearisationMode, dict[str, int]] = {
    LinearisationMode.SDR: {"transfer": 1, "primaries": 1, "matrix": 1},
    LinearisationMode.PQ: {"primaries": 9, "matrix": 9},
    LinearisationMode.HLG: {"primaries": 9, "matrix": 9},
}


def _tonemap_source(tone: ToneSource, src_csp: int) -> list[str]:
    """Emit the body of ``tonemap(clip)`` after any fallback tags.

    Dynamic metadata is dropped so that base layers are compared: the
    Dolby Vision RPU (which vs-placebo reads in every mode), and all static
    props, which ``tone`` replaces. Peak detection is off because it makes a
    frame's curve depend on the frames before it. vs-placebo copies the
    input's props onto its output, so the last step states what the output
    really is; its range already follows the input's.
    """
    lines = [
        "    clip = core.std.RemoveFrameProps(clip, props=[",
        '        "DolbyVisionRPU", "MasteringDisplay*", "ContentLightLevel*"])',
    ]
    if tone.primaries is not None:
        (rx, ry), (gx, gy), (bx, by), (wx, wy) = tone.primaries
        lines += [
            "    clip = core.std.SetFrameProps(",
            f"        clip, MasteringDisplayPrimariesX=[{rx!r}, {gx!r}, {bx!r}],",
            f"        MasteringDisplayPrimariesY=[{ry!r}, {gy!r}, {by!r}],",
            f"        MasteringDisplayWhitePointX={wx!r},",
            f"        MasteringDisplayWhitePointY={wy!r})",
        ]
    black = "" if tone.black is None else f" src_min={tone.black!r},"
    lines += [
        "    clip = core.resize.Bicubic(clip, format=vs.YUV444P16)",
        "    out = core.placebo.Tonemap(",
        f"        clip, src_csp={src_csp}, dst_csp=0,"
        + f" src_max={float(tone.peak)!r},{black}",
        "        dynamic_peak_detection=False, metadata=2,",
        '        tone_mapping_function_s="bt2390")',
        "    return core.std.SetFrameProps(out, _Matrix=1, _Transfer=1, _Primaries=1)",
    ]
    return lines


_SDR_CHAIN = """\
    out = core.resize.Bicubic(clip, format=vs.RGBS, transfer_s="linear",
                              primaries_s="709", range_s="full")"""


def colour_preamble(
    mode: LinearisationMode,
    *,
    missing: Sequence[str],
    tone: ToneSource | None = None,
    target: ColourTarget = ColourTarget.SSIM2,
) -> str:
    """Emit the VapourSynth source defining ``prepare(clip)``.

    ``prepare`` converts a tagged clip to what ``target`` wants. For an HDR
    input the source also defines ``tonemap(clip)`` and the target's tail
    function (``decode_for_ssim2``, ``encode_for_vmaf`` or
    ``encode_for_cropdetect``), and ``prepare`` is the tail applied to
    ``tonemap``. A combined pass calls those directly, so that both metrics
    share one tonemap.

    Only the output side of each conversion is stated. The input transfer,
    primaries, matrix and range come from the frame properties, which the
    source filter attaches from the container; zimg treats the ``_in``
    arguments as fallbacks for an absent property, so passing them on a tagged
    clip would have no effect.

    Args:
        mode: Which conversion the input's transfer requires.
        missing: Tag names to write a fallback value for, from
            ``missing_colour_tags``. A tag that is present is left alone;
            only the ones actually absent get overwritten. Empty means the
            input is fully tagged, and no ``SetFrameProps`` call is emitted.
        tone: The static HDR values from ``tonemap_source``. Required for
            PQ and HLG; ignored for SDR, which never tonemaps.
        target: Which consumer the frames are for. All three share the
            tonemapping front; SSIMULACRA2 has it decoded to linear RGBS,
            VMAF takes it as limited-range BT.709 YUV at 10 bits, and
            cropdetect takes the same at 8 bits.

    Returns:
        Python source defining ``prepare(clip)``, for embedding in a .vpy.

    Raises:
        ValueError: If ``mode`` is PQ or HLG and ``tone`` is None.
    """
    # The emitted docstring describes what this particular chain does, since a
    # reader meets it in a generated .vpy with no other context.
    if mode is LinearisationMode.SDR and target is ColourTarget.VMAF:
        summary = "Tag a clip VMAF can score as it stands."
    elif mode is LinearisationMode.SDR and target is ColourTarget.CROPDETECT:
        summary = "Tag an SDR clip and reduce it to 8-bit for crop detection."
    elif target is ColourTarget.VMAF:
        summary = "Tonemap an HDR clip to SDR and encode it back for VMAF."
    elif target is ColourTarget.CROPDETECT:
        summary = "Tonemap an HDR clip to 8-bit SDR for crop detection."
    else:
        summary = "Convert a tagged clip to linear RGBS, tonemapping HDR first."
    tags: list[str] = []
    if missing:
        values = _FALLBACK_VALUES[mode]
        assigns = ", ".join(f"{_TAG_PROPS[tag]}={values[tag]}" for tag in missing)
        tags.append(f"    clip = core.std.SetFrameProps(clip, {assigns})")

    if mode is not LinearisationMode.SDR:
        if tone is None:
            raise ValueError("An HDR input needs the tonemap_source values")
        src_csp = 1 if mode is LinearisationMode.PQ else 2
        lines = [
            "def tonemap(clip):",
            '    """Tonemap an HDR clip to BT.709 SDR video with libplacebo."""',
            *tags,
            *_tonemap_source(tone, src_csp),
            "",
            "",
            _tail_source(target),
            "",
            "def prepare(clip):",
            f'    """{summary}"""',
            f"    return {_TAIL_NAMES[target]}(tonemap(clip))",
        ]
        return "\n".join(lines) + "\n"

    lines = ["def prepare(clip):", f'    """{summary}"""', *tags]
    if target is ColourTarget.VMAF:
        # Nothing to do. VMAF reads code values, and its models were fitted on
        # SDR video in its native encoded form, so the frames it wants are the
        # ones already on disk. Converting to linear RGB and back would
        # resample chroma 420-444-420, apply a 709 EOTF/OETF pair, convert
        # range twice and requantise - every step lossy, and none of it buying
        # anything when nothing is being tonemapped. It also smooths both
        # clips alike, which makes them more similar to each other, which
        # flatters the score: measured at 0.04 to 0.07 VMAF points upward.
        #
        # Depth is still handled downstream: build_vmaf_filter emits
        # format=yuv420p10le in ffmpeg either way.
        #
        # A tag written above still applies - the passthrough skips the
        # conversion, not the tagging, and vspipe -c mkv carries those
        # properties into the stream ffmpeg reads.
        lines.append("    return clip")
        return "\n".join(lines) + "\n"

    if target is ColourTarget.CROPDETECT:
        # Nothing to tonemap, but the depth still has to drop. cropdetect's
        # limit is a code value: the default 24 is 24/255, so handing it a
        # 10-bit clip reinterprets the flag by a factor of four. ffmpeg did
        # this with format=yuv420p before the decode moved here.
        #
        # No range_s, so limited stays limited and full stays full, which is
        # what ffmpeg's format filter did.
        lines.append("    return core.resize.Bicubic(clip, format=vs.YUV420P8)")
        return "\n".join(lines) + "\n"

    lines.append(_SDR_CHAIN)
    lines.append("    return out")
    return "\n".join(lines) + "\n"


def vmaf_encode_source() -> str:
    """Emit ``encode_for_vmaf(out)``, the step VMAF adds to the tonemap.

    When both metrics are scored in one pass, both take the frames
    ``tonemap`` produced: SSIMULACRA2 through ``decode_for_ssim2`` and VMAF
    through this. It is the VMAF target's own tail, so both paths run one
    definition of that step and cannot drift apart.

    Only an HDR input reaches this. An SDR clip goes to VMAF unconverted.

    Returns:
        Python source defining ``encode_for_vmaf(out)``, for a .vpy.
    """
    return _tail_source(ColourTarget.VMAF)


def colour_assumption_notes(info: VideoInfo) -> list[str]:
    """Describe what the shared colour chain has to assume for an input.

    Both assumptions follow from the probe alone and hold for a whole run,
    so a caller reports them once rather than once per assessment.

    Args:
        info: Probed metadata for the input.

    Returns:
        One message per assumption, in the order the chain makes them. Empty
        when the input declares everything the chain needs.
    """
    mode = linearisation_mode(info.color_trc)
    notes: list[str] = []

    absent = missing_colour_tags(info)
    if absent:
        # Naming what was assumed, not only what was missing, is what a prior
        # defect here lacked: it silently reset an HDR input's correct
        # transfer to BT.709 and the warning gave no way to notice.
        assumed = "BT.709" if mode is LinearisationMode.SDR else "BT.2020"
        notes.append(
            f"Input declares no {', '.join(absent)}; assuming {assumed} for "
            + "VMAF, SSIMULACRA2 and crop detection. Scores stay comparable "
            + "between encodes of this input, but not against a differently "
            + "tagged one, and a wrong guess also shifts where crop detection "
            + "ends the black bars, changing every encode's dimensions."
        )

    # HLG needs no equivalent: its 1000 cd/m2 is the format's reference
    # display, not a guess about this input.
    if (
        mode is LinearisationMode.PQ
        and tonemap_source(info).origin is PeakOrigin.ASSUMED
    ):
        notes.append(
            "Input declares no mastering display peak or MaxCLL; assuming a "
            + f"{ASSUMED_MASTERING_PEAK:g} cd/m2 peak for VMAF, "
            + "SSIMULACRA2 and crop detection. Scores stay comparable "
            + "between encodes of this input, but not against one that "
            + "declares its own peak, and a wrong peak also shifts where "
            + "crop detection ends the black bars, changing every encode's "
            + "dimensions."
        )

    return notes
