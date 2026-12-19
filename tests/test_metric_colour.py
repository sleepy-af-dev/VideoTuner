from __future__ import annotations

import math
import os
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from videotuner.encoding_utils import (
    IndexerType,
    SampledSource,
    UsableRange,
    VapourSynthEnv,
    build_sampling_vpy_script,
    distorted_index_path,
    indexer_spec,
    write_vpy_script,
)
from videotuner.media import VideoInfo
from videotuner.metric_colour import (
    _FALLBACK_VALUES,  # pyright: ignore[reportPrivateUsage]
    ColourTarget,
    LinearisationMode,
    PeakOrigin,
    ToneSource,
    colour_assumption_notes,
    colour_preamble,
    linearisation_mode,
    missing_colour_tags,
    tonemap_source,
    vmaf_encode_source,
)
from videotuner.ssimulacra2_assessment import (
    _build_ssim2_script,  # pyright: ignore[reportPrivateUsage]
    _calculate_stats_from_scores,  # pyright: ignore[reportPrivateUsage]
    _run_vszip_assessment,  # pyright: ignore[reportPrivateUsage]
)
from videotuner.vmaf_script import build_vmaf_vpy_script, read_ssim2_scores

#: A tone source for tests that only read the emitted text.
_TONE = ToneSource(1000.0, None, None, PeakOrigin.ASSUMED)


def _preamble(
    mode: LinearisationMode,
    *,
    missing: Sequence[str] = (),
    tone: ToneSource = _TONE,
    target: ColourTarget = ColourTarget.SSIM2,
) -> str:
    """``colour_preamble`` with a tone source, which every HDR call needs."""
    return colour_preamble(mode, missing=missing, tone=tone, target=target)


def _fallback_line(src: str) -> str:
    """The line that writes fallback tags, or "" when none is written."""
    prefix = "    clip = core.std.SetFrameProps(clip, _"
    return next((ln for ln in src.splitlines() if ln.startswith(prefix)), "")


@pytest.mark.parametrize(
    ("trc", "expected"),
    [
        ("smpte2084", LinearisationMode.PQ),
        ("pq", LinearisationMode.PQ),
        ("SMPTE2084", LinearisationMode.PQ),
        ("arib-std-b67", LinearisationMode.HLG),
        ("hlg", LinearisationMode.HLG),
        ("bt709", LinearisationMode.SDR),
        ("smpte170m", LinearisationMode.SDR),
        (None, LinearisationMode.SDR),
        ("", LinearisationMode.SDR),
    ],
)
def test_transfer_selects_the_chain_variant(
    trc: str | None, expected: LinearisationMode
) -> None:
    assert linearisation_mode(trc) is expected


def test_untagged_source_reports_every_missing_tag() -> None:
    info = VideoInfo(fps=24.0, duration=1.0)
    assert missing_colour_tags(info) == ["transfer", "primaries", "matrix"]


def test_fully_tagged_source_reports_nothing_missing() -> None:
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="bt709",
        color_primaries="bt709",
        color_space="bt709",
    )
    assert missing_colour_tags(info) == []


def test_partially_tagged_source_names_only_what_is_absent() -> None:
    info = VideoInfo(fps=24.0, duration=1.0, color_trc="bt709")
    assert missing_colour_tags(info) == ["primaries", "matrix"]


def test_pq_preamble_tonemaps_with_libplacebo_bt2390() -> None:
    src = _preamble(LinearisationMode.PQ)
    assert "core.placebo.Tonemap(" in src
    assert "src_csp=1," in src
    # No dot: vs-placebo falls back to spline on a name it does not know.
    assert 'tone_mapping_function_s="bt2390"' in src
    assert "metadata=2" in src
    assert "dynamic_peak_detection=False" in src


def test_hlg_preamble_tonemaps_from_hlg() -> None:
    src = _preamble(LinearisationMode.HLG)
    assert "src_csp=2," in src
    assert 'tone_mapping_function_s="bt2390"' in src


def test_sdr_preamble_does_not_tonemap() -> None:
    assert "core.placebo." not in _preamble(LinearisationMode.SDR)


@pytest.mark.parametrize("mode", [LinearisationMode.PQ, LinearisationMode.HLG])
def test_the_chain_drops_dynamic_and_static_metadata(mode: LinearisationMode) -> None:
    # The RPU is read in every vs-placebo mode, and the static props would
    # let an encode with its own master-display or max-cll get its own curve.
    src = _preamble(mode)
    removed = src[src.index("RemoveFrameProps") : src.index("core.resize.")]
    for prop in ('"DolbyVisionRPU"', '"MasteringDisplay*"', '"ContentLightLevel*"'):
        assert prop in removed
    assert src.index("RemoveFrameProps") < src.index("core.placebo.Tonemap(")


@pytest.mark.parametrize("mode", [LinearisationMode.PQ, LinearisationMode.HLG])
def test_the_tonemap_output_is_retagged_as_bt709(mode: LinearisationMode) -> None:
    # vs-placebo copies the input's props onto its output, and a resize
    # trusts props over its _in arguments. _Range is left alone: the output
    # range follows the input range.
    src = _preamble(mode)
    retag = "core.std.SetFrameProps(out, _Matrix=1, _Transfer=1, _Primaries=1)"
    assert retag in src
    assert src.index("core.placebo.Tonemap(") < src.index(retag)
    assert "_Range" not in src


def test_the_peak_is_passed_as_a_float() -> None:
    # vs-placebo reads luminance as floats; an integer prop reads as 0. The
    # argument is typed float, but the literal stays a float regardless.
    tone = ToneSource(1000, None, None, PeakOrigin.ASSUMED)
    assert "src_max=1000.0," in _preamble(LinearisationMode.PQ, tone=tone)


def test_the_black_is_passed_only_when_known() -> None:
    known = ToneSource(1000.0, 0.005, None, PeakOrigin.MASTERING)
    assert "src_min=0.005," in _preamble(LinearisationMode.PQ, tone=known)
    assert "src_min" not in _preamble(LinearisationMode.PQ)


def test_mastering_primaries_are_written_red_green_blue() -> None:
    prim = ((0.708, 0.292), (0.17, 0.797), (0.131, 0.046), (0.3127, 0.329))
    src = _preamble(
        LinearisationMode.PQ, tone=ToneSource(1000.0, None, prim, PeakOrigin.MASTERING)
    )
    assert "MasteringDisplayPrimariesX=[0.708, 0.17, 0.131]" in src
    assert "MasteringDisplayPrimariesY=[0.292, 0.797, 0.046]" in src
    assert "MasteringDisplayWhitePointX=0.3127" in src
    assert "MasteringDisplayWhitePointY=0.329" in src
    # Written after the props are cleared, or the removal would undo it.
    assert src.index("RemoveFrameProps") < src.index("MasteringDisplayPrimariesX")


def test_no_primaries_props_without_a_mastering_display() -> None:
    assert "MasteringDisplayPrimaries" not in _preamble(LinearisationMode.PQ)


@pytest.mark.parametrize("mode", [LinearisationMode.PQ, LinearisationMode.HLG])
def test_an_hdr_preamble_needs_a_tone_source(mode: LinearisationMode) -> None:
    with pytest.raises(ValueError, match="tonemap_source"):
        _ = colour_preamble(mode, missing=[])


_BT2020_LUMINANCE = "min: 0.0050 cd/m2, max: 1000 cd/m2"


def _hdr_info(trc: str = "smpte2084", **kw: str) -> VideoInfo:
    return VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc=trc,
        color_primaries="bt2020",
        color_space="bt2020nc",
        **kw,  # pyright: ignore[reportArgumentType]
    )


def test_the_mastering_display_sets_peak_black_and_primaries() -> None:
    tone = tonemap_source(
        _hdr_info(
            mastering_display_color_primaries="BT.2020",
            mastering_display_luminance=_BT2020_LUMINANCE,
            maximum_content_light_level="4000 cd/m2",
        )
    )
    assert tone.origin is PeakOrigin.MASTERING
    assert tone.peak == 1000.0  # the mastering peak wins over MaxCLL
    assert tone.black == 0.005
    assert tone.primaries == (
        (0.708, 0.292),
        (0.17, 0.797),
        (0.131, 0.046),
        (0.3127, 0.329),
    )


def test_display_p3_primaries_come_out_red_green_blue() -> None:
    tone = tonemap_source(
        _hdr_info(
            mastering_display_color_primaries="Display P3",
            mastering_display_luminance=_BT2020_LUMINANCE,
        )
    )
    assert tone.primaries == (
        (0.68, 0.32),
        (0.265, 0.69),
        (0.15, 0.06),
        (0.3127, 0.329),
    )


def test_coordinate_primaries_come_out_red_green_blue() -> None:
    # MediaInfo prints coordinates for a set it cannot name.
    tone = tonemap_source(
        _hdr_info(
            mastering_display_color_primaries=(
                "R: x=0.640000 y=0.330000, G: x=0.300000 y=0.600000, "
                + "B: x=0.150000 y=0.060000, White point: x=0.312700 y=0.329000"
            ),
            mastering_display_luminance=_BT2020_LUMINANCE,
        )
    )
    assert tone.primaries == ((0.64, 0.33), (0.3, 0.6), (0.15, 0.06), (0.3127, 0.329))


def test_maxcll_is_the_peak_without_a_mastering_display() -> None:
    tone = tonemap_source(_hdr_info(maximum_content_light_level="1000 cd/m2"))
    assert tone == ToneSource(1000.0, None, None, PeakOrigin.MAXCLL)


@pytest.mark.parametrize("cll", [None, "0 cd/m2", "unknown"])
def test_the_peak_is_assumed_without_a_usable_maxcll(cll: str | None) -> None:
    tone = tonemap_source(
        _hdr_info() if cll is None else _hdr_info(maximum_content_light_level=cll)
    )
    # The literal rather than the constant on purpose: changing the assumed
    # peak should break a test and be argued for, not pass silently.
    assert tone == ToneSource(1000.0, None, None, PeakOrigin.ASSUMED)


@pytest.mark.parametrize(
    "luminance",
    ["min: 0.0050 cd/m2, max: 0 cd/m2", "min: 2000 cd/m2, max: 1000 cd/m2"],
    ids=["zero_peak", "black_above_peak"],
)
def test_an_unusable_mastering_peak_counts_as_absent(luminance: str) -> None:
    # libplacebo resets such values and then falls to 10000, not 1000.
    tone = tonemap_source(
        _hdr_info(
            mastering_display_color_primaries="BT.2020",
            mastering_display_luminance=luminance,
            maximum_content_light_level="600 cd/m2",
        )
    )
    assert tone.origin is PeakOrigin.MAXCLL
    assert tone.peak == 600.0
    assert tone.black is None
    assert tone.primaries is not None


def test_luminance_without_primaries_is_not_a_mastering_display() -> None:
    tone = tonemap_source(_hdr_info(mastering_display_luminance=_BT2020_LUMINANCE))
    assert tone.origin is PeakOrigin.ASSUMED


def test_hlg_always_uses_the_reference_display() -> None:
    # libplacebo would build an HLG curve from MaxCLL or the mastering peak.
    tone = tonemap_source(
        _hdr_info(
            "arib-std-b67",
            mastering_display_color_primaries="BT.2020",
            mastering_display_luminance="min: 0.0050 cd/m2, max: 4000 cd/m2",
            maximum_content_light_level="400 cd/m2",
        )
    )
    assert tone.origin is PeakOrigin.HLG
    assert tone.peak == 1000.0
    assert tone.black is None


def test_fully_missing_sdr_writes_all_three_bt709_fallbacks() -> None:
    src = _preamble(LinearisationMode.SDR, missing=["transfer", "primaries", "matrix"])
    assert "SetFrameProps" in src
    assert "_Transfer=1" in src
    assert "_Primaries=1" in src
    assert "_Matrix=1" in src


@pytest.mark.parametrize("mode", list(LinearisationMode))
def test_fully_tagged_input_leaves_the_properties_alone(
    mode: LinearisationMode,
) -> None:
    assert _fallback_line(_preamble(mode, missing=[])) == ""


def test_pq_with_only_primaries_missing_does_not_touch_transfer() -> None:
    # The regression this guards: a partially-tagged PQ input had its
    # correct transfer overwritten with BT.709 just because primaries was
    # also missing, silently linearising real PQ samples through the wrong
    # curve.
    src = _fallback_line(_preamble(LinearisationMode.PQ, missing=["primaries"]))
    assert "_Primaries=9" in src
    assert "_Transfer=" not in src


def test_hlg_with_only_matrix_missing_touches_only_matrix() -> None:
    src = _fallback_line(_preamble(LinearisationMode.HLG, missing=["matrix"]))
    assert "_Matrix=9" in src
    assert "_Transfer=" not in src
    assert "_Primaries=" not in src


REPO_ROOT = Path(__file__).resolve().parents[1]
VS_DIR = REPO_ROOT / "vapoursynth-portable"
VS_PYTHON = VS_DIR / "python.exe"
VS_PLUGINS = VS_DIR / "vs-plugins"

requires_vapoursynth = pytest.mark.skipif(
    not VS_PYTHON.exists() or not (VS_PLUGINS / "vszip").exists(),
    reason="vapoursynth-portable is not provisioned; run tools/update_vs.py",
)


def _run_vs(script: Path) -> subprocess.CompletedProcess[str]:
    """Run a script under the portable VapourSynth with the plugins loaded."""
    env = {**os.environ, "VAPOURSYNTH_EXTRA_PLUGIN_PATH": str(VS_PLUGINS)}
    return subprocess.run(
        [str(VS_PYTHON), str(script)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _vulkan_tonemap_works() -> bool:
    """Decide once whether vs-placebo can render a frame on this machine.

    With no Vulkan device the plugin loads, and the first frame crashes the
    process, so only a rendered frame proves anything.
    """
    if not VS_PYTHON.exists() or not (VS_PLUGINS / "vs-placebo").exists():
        return False
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "probe.vpy"
        _ = script.write_text(
            "import vapoursynth as vs\n"
            + "core = vs.core\n"
            + "c = core.std.BlankClip(format=vs.YUV444P16, width=16, height=16, "
            + "length=1)\n"
            + "c = core.std.SetFrameProps(c, _Transfer=16, _Primaries=9, _Matrix=9)\n"
            + "c = core.placebo.Tonemap(c, src_csp=1, dst_csp=0)\n"
            + "c.get_frame(0)\n"
            + 'print("FRAME OK")\n',
            encoding="utf-8",
        )
        proc = _run_vs(script)
    return proc.returncode == 0 and "FRAME OK" in proc.stdout


requires_placebo = pytest.mark.skipif(
    not _vulkan_tonemap_works(),
    reason="vs-placebo cannot render here: not provisioned, or no Vulkan driver",
)


def _ffmpeg_has_libx265() -> bool:
    """Decide once whether the ffmpeg on PATH can encode libx265."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    return "libx265" in proc.stdout


requires_libx265 = pytest.mark.skipif(
    not _ffmpeg_has_libx265(),
    reason="ffmpeg on PATH has no libx265 encoder",
)

# Measured against vs-placebo 2.0.5 (libplacebo v7.387.0). A plugin update
# that moves these is a result worth seeing rather than a test to relax: the
# numbers are the operating point every SSIMULACRA2 score is computed at.
#
# _Range=0 is limited range, _Range=1 is full. The HDR clips are built as
# 16-bit YUV, the way the chain meets real input, and carry hostile props: an
# integer mastering peak and MaxCLL that the chain must ignore in favour of
# the tone source.
_HOSTILE = "MasteringDisplayMaxLuminance=4000, ContentLightLevelMax=4000"
_GREY = (
    "clip = core.std.BlankClip(format=vs.YUV444P16, width=64, height=64, "
    + "length=1, color=[32768, 32768, 32768])\n"
)
_BT2020 = ((0.708, 0.292), (0.17, 0.797), (0.131, 0.046), (0.3127, 0.329))
_CASES: dict[
    str, tuple[LinearisationMode, str, tuple[float, float, float], ToneSource]
] = {
    # case: (mode, clip construction, expected linear value, tone source)
    "sdr": (
        LinearisationMode.SDR,
        "clip = core.std.BlankClip(format=vs.RGB24, width=64, height=64, "
        + "length=1, color=[128, 128, 128])\n"
        + "clip = core.std.SetFrameProps(clip, _Matrix=0, _Transfer=1, "
        + "_Primaries=1, _Range=0)",
        (0.200013, 0.200013, 0.200013),
        _TONE,
    ),
    "pq": (
        LinearisationMode.PQ,
        _GREY
        + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=16, "
        + f"_Primaries=9, _Range=0, {_HOSTILE})",
        (0.441799, 0.441799, 0.441799),
        ToneSource(1000.0, 0.0001, _BT2020, PeakOrigin.MASTERING),
    ),
    "pq-no-mastering-display": (
        LinearisationMode.PQ,
        _GREY
        + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=16, "
        + "_Primaries=9, _Range=0)",
        (0.441799, 0.441799, 0.441799),
        ToneSource(1000.0, None, None, PeakOrigin.ASSUMED),
    ),
    # 1000 cd/m2 is the peak MaxCLL names, so the curve must land it on
    # white exactly: 1.0 in linear light, whatever the curve's shape. With
    # the integer prop read as the peak it would come out near 0.70.
    "pq-maxcll-peak": (
        LinearisationMode.PQ,
        "clip = core.std.BlankClip(format=vs.YUV444P16, width=64, height=64, "
        + "length=1, color=[49058, 32768, 32768])\n"
        + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=16, "
        + "_Primaries=9, _Range=0, ContentLightLevelMax=1000)",
        (1.0, 1.0, 1.0),
        ToneSource(1000.0, None, None, PeakOrigin.MAXCLL),
    ),
    "hlg": (
        LinearisationMode.HLG,
        _GREY
        + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=18, "
        + f"_Primaries=9, _Range=0, {_HOSTILE})",
        (0.287436, 0.287436, 0.287436),
        ToneSource(1000.0, None, None, PeakOrigin.HLG),
    ),
    # Neutral grey is white-point invariant, so the cases above exercise the
    # matrix and gamut mapping not at all. Full-range peak blue does.
    "hlg-saturated-blue": (
        LinearisationMode.HLG,
        "clip = core.std.BlankClip(format=vs.RGB48, width=64, height=64, "
        + "length=1, color=[0, 0, 65535])\n"
        + "clip = core.resize.Point(clip, format=vs.YUV444P16, "
        + 'matrix_s="2020ncl", range_s="full")\n'
        + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=18, "
        + "_Primaries=9, _Range=1)",
        (0.001, 0.037950, 0.943857),
        ToneSource(1000.0, None, None, PeakOrigin.HLG),
    ),
}


def test_every_conversion_has_an_executing_case() -> None:
    assert {mode for mode, _, _, _ in _CASES.values()} == set(LinearisationMode)


@dataclass
class _Chain:
    """What the emitted chain produced for one frame."""

    format: str = ""
    props: dict[str, int] = field(default_factory=dict)
    absent: dict[str, bool] = field(default_factory=dict)
    values: list[float] = field(default_factory=list)
    tonemapped: list[float] = field(default_factory=list)


_STATIC_PROPS = (
    "MasteringDisplayMaxLuminance",
    "MasteringDisplayMinLuminance",
    "ContentLightLevelMax",
)


def _run_chain(tmp_path: Path, case: str) -> _Chain:
    """Execute the emitted chain under the portable VapourSynth."""
    mode, construction, _, tone = _CASES[case]
    hdr = mode is not LinearisationMode.SDR
    script = tmp_path / "chain.vpy"
    _ = script.write_text(
        "import vapoursynth as vs\n"
        + "core = vs.core\n\n"
        + f"{_preamble(mode, tone=tone)}\n"
        + f"{construction}\n"
        + "out = prepare(clip)\n"
        + "f = out.get_frame(0)\n"
        + 'print("FORMAT:" + out.format.name)\n'
        + 'for k in ("_Matrix", "_Transfer", "_Primaries", "_Range"):\n'
        + '    print("PROP:" + k + "=" + str(int(f.props[k])))\n'
        + f"for k in {_STATIC_PROPS!r}:\n"
        + '    print("ABSENT:" + k + "=" + str(k not in f.props))\n'
        + "for p in range(3):\n"
        + "    s = core.std.PlaneStats(out, plane=p).get_frame(0).props\n"
        + '    print("VALUE:%.6f" % float(s["PlaneStatsAverage"]))\n'
        + (
            "t = tonemap(clip)\n"
            + "for p in range(3):\n"
            + "    s = core.std.PlaneStats(t, plane=p).get_frame(0).props\n"
            + '    print("TONEMAPPED:%.9f" % float(s["PlaneStatsAverage"]))\n'
            if hdr
            else ""
        ),
        encoding="utf-8",
    )

    proc = _run_vs(script)
    assert proc.returncode == 0, f"chain failed:\n{proc.stderr}"

    out = _Chain()
    for line in proc.stdout.splitlines():
        if line.startswith("FORMAT:"):
            out.format = line[7:]
        elif line.startswith("PROP:"):
            key, _, value = line[5:].partition("=")
            out.props[key] = int(value)
        elif line.startswith("ABSENT:"):
            key, _, value = line[7:].partition("=")
            out.absent[key] = value == "True"
        elif line.startswith("VALUE:"):
            out.values.append(float(line[6:]))
        elif line.startswith("TONEMAPPED:"):
            out.tonemapped.append(float(line[11:]))
    return out


def _needs(case: str) -> pytest.MarkDecorator:
    """The gate a case needs: SDR runs without Vulkan, HDR does not."""
    sdr = _CASES[case][0] is LinearisationMode.SDR
    return requires_vapoursynth if sdr else requires_placebo


_GATED = [pytest.param(case, marks=_needs(case)) for case in _CASES]


@pytest.mark.parametrize("case", _GATED)
def test_chain_emits_linear_rgbs_in_bt709_primaries(tmp_path: Path, case: str) -> None:
    got = _run_chain(tmp_path, case)

    assert got.format == "RGBS"
    assert got.props["_Matrix"] == 0  # RGB
    assert got.props["_Transfer"] == 8  # linear, so vszip does not decode again
    assert got.props["_Primaries"] == 1  # BT.709
    assert got.props["_Range"] == 1  # full


@pytest.mark.parametrize("case", _GATED)
def test_chain_produces_the_measured_linear_value(tmp_path: Path, case: str) -> None:
    _, _, expected, _ = _CASES[case]
    got = _run_chain(tmp_path, case)

    # Measured on a GPU. lavapipe, a CPU driver, differs by up to 1.21e-4.
    assert got.values == pytest.approx(expected, abs=5e-4)
    for channel in got.values:
        assert 0.0 <= channel <= 1.0 + 1e-4


@requires_placebo
def test_the_chain_strips_the_static_hdr_props(tmp_path: Path) -> None:
    # vs-placebo copies its input's props to its output, so a prop that
    # reached the tonemap would still be on the frame here.
    got = _run_chain(tmp_path, "pq")
    assert all(got.absent[k] for k in _STATIC_PROPS), got.absent


def _bt1886_inverse(signal: float) -> float:
    """libplacebo's BT.1886 decode at 1000:1, written out independently."""
    black = math.pow(0.001, 1 / 2.4)
    gain = math.pow(1 - black, 2.4)
    return gain * math.pow(max(signal, 0.0) + black / (1 - black), 2.4)


@requires_placebo
@pytest.mark.parametrize("case", ["pq", "hlg-saturated-blue"])
def test_the_ssim2_decode_matches_an_independent_bt1886_inverse(
    tmp_path: Path, case: str
) -> None:
    # Decodes the tonemapped YUV by hand: BT.709 matrix, limited or full
    # range as tagged, then the BT.1886 inverse. Flat frames, so the plane
    # means are the pixel values.
    got = _run_chain(tmp_path, case)
    full = "_Range=1" in _CASES[case][1]
    y, cb, cr = (v * 65535 for v in got.tonemapped)
    if full:
        yn, cbn, crn = y / 65535, (cb - 32768) / 65535, (cr - 32768) / 65535
    else:
        yn, cbn, crn = (
            (y / 256 - 16) / 219,
            (cb / 256 - 128) / 224,
            (cr / 256 - 128) / 224,
        )
    kr, kb = 0.2126, 0.0722
    r = yn + 2 * (1 - kr) * crn
    b = yn + 2 * (1 - kb) * cbn
    g = (yn - kr * r - kb * b) / (1 - kr - kb)
    expected = [_bt1886_inverse(c) for c in (r, g, b)]
    assert got.values == pytest.approx(expected, rel=2e-3, abs=2e-5)


def _vmaf_y(
    tmp_path: Path, mode: LinearisationMode, tone: ToneSource, clip: str
) -> float:
    """Mean 10-bit luma code the VMAF chain gives a flat clip."""
    script = tmp_path / "vmaf.vpy"
    _ = script.write_text(
        "import vapoursynth as vs\n"
        + "core = vs.core\n\n"
        + f"{_preamble(mode, tone=tone, target=ColourTarget.VMAF)}\n"
        + f"{clip}\n"
        + "s = core.std.PlaneStats(prepare(clip)).get_frame(0).props\n"
        + 'print("Y:%.4f" % (float(s["PlaneStatsAverage"]) * 1023))\n',
        encoding="utf-8",
    )
    proc = _run_vs(script)
    assert proc.returncode == 0, proc.stderr
    return float(proc.stdout.split("Y:")[1])


def _pq_patch(nits: float, props: str = "") -> str:
    m1, m2 = 0.1593017578125, 78.84375
    c1, c2, c3 = 0.8359375, 18.8515625, 18.6875
    y = math.pow(nits / 10000, m1)
    signal = math.pow((c1 + c2 * y) / (1 + c3 * y), m2)
    code = round((64 + 876 * signal) * 64)
    return (
        "clip = core.std.BlankClip(format=vs.YUV444P16, width=16, height=16, "
        + f"length=1, color=[{code}, 32768, 32768])\n"
        + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=16, "
        + f"_Primaries=9, _Range=0{props})"
    )


@requires_placebo
def test_reference_white_lands_where_bt2390_puts_it(tmp_path: Path) -> None:
    # 203 cd/m2 from a 1000 cd/m2 master: BT.2390 gives an 83.35% signal and
    # spline 69%. Catches the silent fallback to spline on a misspelt curve
    # name, and a range mix-up, which moves the code by about 60.
    tone = ToneSource(1000.0, 0.005, None, PeakOrigin.MASTERING)
    y = _vmaf_y(tmp_path, LinearisationMode.PQ, tone, _pq_patch(203))
    assert y == pytest.approx(64 + 876 * 0.8335, abs=1.5)


@requires_placebo
def test_hlg_ignores_light_level_metadata(tmp_path: Path) -> None:
    # libplacebo would build an HLG curve from these props; the chain removes
    # them and the tone source always says 1000.
    def hlg(props: str) -> str:
        return (
            "clip = core.std.BlankClip(format=vs.YUV444P16, width=16, height=16, "
            + "length=1, color=[46000, 32768, 32768])\n"
            + "clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=18, "
            + f"_Primaries=9, _Range=0{props})"
        )

    tone = tonemap_source(
        _hdr_info("arib-std-b67", maximum_content_light_level="400 cd/m2")
    )
    plain = _vmaf_y(tmp_path, LinearisationMode.HLG, tone, hlg(""))
    tagged = _vmaf_y(
        tmp_path,
        LinearisationMode.HLG,
        tone,
        hlg(", ContentLightLevelMax=400.0, MasteringDisplayMaxLuminance=4000.0"),
    )
    assert tagged == plain


# A colour gradient that brightens 0.3% a frame: below libplacebo's scene
# change thresholds, so a detected peak would carry from frame to frame. With
# metadata=0 and peak detection on, every frame differs between orders.
_RAMP = """
w, h, n = 64, 36, 24
base = core.std.BlankClip(width=w, height=h, format=vs.YUV444P16, length=1, keep=True)


def paint(n, f):
    f = f.copy()
    ym, um, vm = (memoryview(f[i]) for i in range(3))
    for r in range(h):
        c = (64 + (896 * r) // (h - 1)) << 6
        for x in range(w):
            ym[r, x] = (64 + (876 * x) // (w - 1)) << 6
            um[r, x] = c
            vm[r, x] = 65536 - c
    return f


painted = core.std.ModifyFrame(base, base, paint).get_frame(0)
one = core.std.ModifyFrame(base, base, lambda n, f: painted)
clip = core.std.Splice(
    [core.std.Expr(one, [f"x {0.6 + 0.003 * i} *", "", ""]) for i in range(n)]
)
clip = core.std.SetFrameProps(clip, _Matrix=9, _Transfer=16, _Primaries=9, _Range=1)
"""


@requires_placebo
def test_frame_order_does_not_change_the_output(tmp_path: Path) -> None:
    # A detected peak makes a frame's curve depend on the frames before it,
    # so the reference and an encode would be tonemapped differently.
    tone = ToneSource(1000.0, 0.005, None, PeakOrigin.MASTERING)
    preamble = _preamble(LinearisationMode.PQ, tone=tone, target=ColourTarget.VMAF)

    def run(order: str) -> list[str]:
        script = tmp_path / f"{order}.vpy"
        _ = script.write_text(
            "import hashlib\n"
            + "import vapoursynth as vs\n"
            + "core = vs.core\n\n"
            + f"{preamble}\n{_RAMP}\n"
            + "out = prepare(clip)\n"
            + f"order = range(n){'[::-1]' if order == 'reverse' else ''}\n"
            + "for i in order:\n"
            + "    f = out.get_frame(i)\n"
            + "    h = hashlib.sha256(b''.join(bytes(f[p]) for p in range(3)))\n"
            + '    print(f"{i}:{h.hexdigest()}")\n',
            encoding="utf-8",
        )
        proc = _run_vs(script)
        assert proc.returncode == 0, proc.stderr
        return sorted(proc.stdout.split())

    forward = run("forward")
    assert len(forward) == 24
    assert forward == run("reverse")


_DEFAULT_SOURCE = Path("source.mkv")


def _sampling(
    indexer: IndexerType, source: Path = _DEFAULT_SOURCE, frames: int = 24
) -> str:
    """Build the reference half the way the pipeline does, by composing it."""
    return build_sampling_vpy_script(
        sources=[
            SampledSource(
                path=source,
                cache_file=source.with_suffix(indexer_spec(indexer).index_suffix),
                usable_range=UsableRange(start=0, end=frames, frame_count=frames),
            )
        ],
        # SelectEvery refuses a cycle of one, so the smallest selection that
        # keeps every frame is two out of every two.
        interval_frames=2,
        region_frames=2,
        fps=24.0,
        indexer=indexer,
    )


def _script(mode: LinearisationMode, *, missing: Sequence[str] = ()) -> str:
    return _build_ssim2_script(
        ref_script=_sampling(IndexerType.LSMASH),
        dis_path=Path("dis.mkv"),
        dis_cache=Path("dis.lwi"),
        preamble=_preamble(mode, missing=missing),
        indexer=IndexerType.LSMASH,
    )


@pytest.mark.parametrize("mode", list(LinearisationMode))
def test_the_ssim2_script_is_valid_python(mode: LinearisationMode) -> None:
    # A formatted string with the sampling script pasted into it, so a syntax
    # error in either half would pass every other test here and fail only
    # once VapourSynth ran it.
    _ = compile(_script(mode), "ssim2.vpy", "exec")


def test_both_clips_go_through_the_chain() -> None:
    src = _script(LinearisationMode.PQ)
    assert "ref = prepare(ref)" in src
    assert "dis = prepare(dis)" in src


def test_the_chain_runs_before_the_metric() -> None:
    src = _script(LinearisationMode.PQ)
    assert src.index("dis = prepare(dis)") < src.index("vszip.SSIMULACRA2(")


def test_the_metric_call_is_unchanged() -> None:
    # vszip takes no colour arguments; correctness comes from what it is given.
    src = _script(LinearisationMode.SDR)
    assert "ref.vszip.SSIMULACRA2(dis)" in src


def test_sdr_scripts_carry_no_tonemapping() -> None:
    assert "core.placebo." not in _script(LinearisationMode.SDR)


def test_frames_are_requested_concurrently() -> None:
    # A serial get_frame(i) loop forbids frame-level parallelism, which costs
    # about 3x on the tonemapped path. clip.frames() prefetches across the
    # core's worker threads and yields in order, so SCORE: lines stay ordered.
    src = _script(LinearisationMode.PQ)
    assert ".frames(" in src
    assert "get_frame(" not in src


def test_the_frame_loop_bounds_what_it_holds() -> None:
    # Uncapped, prefetch follows the core's thread count and every in-flight
    # frame is an RGBS clip at source resolution, so peak memory scales with
    # core count: measured at 19.2 GiB on 32 threads against 13.3 GiB capped.
    src = _script(LinearisationMode.PQ)
    assert "result.frames(prefetch=8, close=True)" in src


def test_a_tonemapped_script_guards_on_the_plugin() -> None:
    # Missing, the plugin raises AttributeError, which is swallowed upstream:
    # the SSIMULACRA2 column comes back empty with nothing said on the
    # terminal, and only HDR is affected, so it looks like it works.
    src = _script(LinearisationMode.PQ)
    assert "hasattr(core, 'placebo')" in src
    assert "vs-placebo" in src
    assert "Vulkan driver" in src
    assert "tools/update_vs.py" in src


def test_an_sdr_script_does_not_demand_the_tonemap_plugin() -> None:
    # SDR never calls it, so requiring it would fail a run that works.
    assert "hasattr(core, 'placebo')" not in _script(LinearisationMode.SDR)


def test_ssim2_script_loads_through_the_selected_indexer() -> None:
    src = _build_ssim2_script(
        ref_script=_sampling(IndexerType.FFMS2),
        dis_path=Path("dis.mkv"),
        dis_cache=Path("dis.ffindex"),
        preamble=_preamble(LinearisationMode.SDR, missing=[]),
        indexer=IndexerType.FFMS2,
    )
    assert "core.ffms2.Source(" in src
    assert "core.lsmas.LWLibavSource(" not in src


def test_the_indexer_hint_only_answers_a_failed_load() -> None:
    # The likeliest HDR failure is a PQ input with no mastering display
    # metadata, where the tone curve raises for want of a peak luminance.
    # Switching indexers cannot help with that, or with anything else the
    # colour chain or the metric raises, so the hint sits with the loads and
    # the handler around the rest of the script does not repeat it.
    src = _script(LinearisationMode.PQ)
    assert src.count("HINT:") == 1
    assert src.index("dis = core.") < src.index("HINT:") < src.index("ref = prepare(")


def test_ssim2_script_can_still_load_through_lsmash() -> None:
    src = _build_ssim2_script(
        ref_script=_sampling(IndexerType.LSMASH),
        dis_path=Path("dis.mkv"),
        dis_cache=Path("dis.lwi"),
        preamble=_preamble(LinearisationMode.SDR, missing=[]),
        indexer=IndexerType.LSMASH,
    )
    assert "core.lsmas.LWLibavSource(" in src
    assert "core.ffms2.Source(" not in src


def _write_pq_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Write a lossless PQ reference and a CRF 32 encode of the same source.

    Both are tagged PQ and neither declares a mastering display, which is
    exactly the case the assumption exists for. ffmpeg's own test pattern
    gives the metric real structure to score, so the result is not the
    degenerate 100 a flat colour field produces.
    """
    made: list[Path] = []
    for rate, name in (("lossless=1", "ref.mkv"), ("crf=32", "dis.mkv")):
        out = tmp_path / name
        _ = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=256x256:rate=24:duration=1",
                "-pix_fmt",
                "yuv420p10le",
                "-c:v",
                "libx265",
                "-x265-params",
                f"{rate}:colorprim=bt2020:transfer=smpte2084"
                + ":colormatrix=bt2020nc:repeat-headers=1",
                str(out),
            ],
            capture_output=True,
            check=True,
        )
        made.append(out)
    return made[0], made[1]


@requires_placebo
@requires_libx265
def test_a_pq_input_with_no_mastering_display_is_still_scored(
    tmp_path: Path,
) -> None:
    # The assumed peak must reach the tone curve as an argument: with no
    # mastering display or MaxCLL, libplacebo itself would assume 10000.
    ref, dis = _write_pq_pair(tmp_path)
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="smpte2084",
        color_primaries="bt2020",
        color_space="bt2020nc",
    )

    result = _run_vszip_assessment(
        ref_script=_sampling(IndexerType.FFMS2, ref),
        dis_path=dis,
        vs_env=VapourSynthEnv.from_cwd(REPO_ROOT),
        temp_dir=tmp_path,
        info=info,
        indexer=IndexerType.FFMS2,
    )

    assert result.count == 24


@requires_placebo
@requires_libx265
def test_one_pass_scores_exactly_what_two_separate_passes_score(
    tmp_path: Path,
) -> None:
    # The combined pass is only a speed-up if neither metric can tell it from
    # its own pass: VMAF's raw frames and SSIMULACRA2's statistics must match
    # to the bit.
    ref, dis = _write_pq_pair(tmp_path)
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="smpte2084",
        color_primaries="bt2020",
        color_space="bt2020nc",
    )
    ref_script = _sampling(IndexerType.FFMS2, ref)
    dis_cache = distorted_index_path(dis, IndexerType.FFMS2)
    vs_env = VapourSynthEnv.from_cwd(REPO_ROOT)

    separate_ssim2 = _run_vszip_assessment(
        ref_script=ref_script,
        dis_path=dis,
        vs_env=vs_env,
        temp_dir=tmp_path,
        info=info,
        indexer=IndexerType.FFMS2,
    )

    scores = tmp_path / "ssim2.txt"
    scripts: dict[str, Path] = {}
    for name, scores_arg in (("separate", None), ("combined", scores)):
        scripts[name] = tmp_path / f"{name}.vpy"
        write_vpy_script(
            scripts[name],
            build_vmaf_vpy_script(
                ref_script=ref_script,
                dis_path=dis,
                dis_cache=dis_cache,
                indexer=IndexerType.FFMS2,
                info=info,
                ssim2_scores=scores_arg,
            ),
        )

    def frames(name: str, output: int) -> bytes:
        raw = tmp_path / f"{name}-{output}.raw"
        proc = subprocess.run(
            [str(vs_env.vspipe_bin), "-o", str(output), str(scripts[name]), str(raw)],
            capture_output=True,
            text=True,
            env=vs_env.build_env(),
            check=False,
        )
        assert proc.returncode == 0, f"{name} output {output}:\n{proc.stderr}"
        return raw.read_bytes()

    # Output 0 last: every run of the combined script reopens the scores
    # file, and only output 0 writes to it.
    assert frames("combined", 1) == frames("separate", 1)
    assert frames("combined", 0) == frames("separate", 0)

    combined_ssim2 = _calculate_stats_from_scores(read_ssim2_scores(scores))
    assert combined_ssim2 == separate_ssim2


def test_a_fully_declared_input_assumes_nothing() -> None:
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="smpte2084",
        color_primaries="bt2020",
        color_space="bt2020nc",
        mastering_display_color_primaries="BT.2020",
        mastering_display_luminance="min: 0.0001 cd/m2, max: 1000 cd/m2",
    )
    assert colour_assumption_notes(info) == []


def test_an_untagged_sdr_input_reports_the_bt709_assumption() -> None:
    notes = colour_assumption_notes(VideoInfo(fps=24.0, duration=1.0))
    assert len(notes) == 1
    assert "transfer, primaries, matrix" in notes[0]
    assert "BT.709" in notes[0]


def test_an_untagged_pq_input_reports_bt2020_not_bt709() -> None:
    # A PQ input that omits its primaries is overwhelmingly BT.2020. The
    # note has to name what was assumed, not only what was missing.
    info = VideoInfo(fps=24.0, duration=1.0, color_trc="smpte2084")
    notes = colour_assumption_notes(info)
    assert any("BT.2020" in note for note in notes)
    assert not any("BT.709" in note for note in notes)


@pytest.mark.parametrize(
    "trc",
    [
        None,  # untagged SDR: assumes all three tags
        "smpte2084",  # untagged PQ: assumes tags and a mastering peak
        "arib-std-b67",  # untagged HLG: assumes tags, never a peak
    ],
)
def test_every_assumption_note_names_both_metrics(trc: str | None) -> None:
    # Both metrics read through one colour chain, so an assumed tag or an
    # assumed peak shapes a VMAF score exactly as it shapes a SSIMULACRA2
    # one. A note naming a single metric reads as though the other were
    # exempt. That was a real defect: the warning was once gated on
    # SSIMULACRA2 alone and worded for it alone, while VMAF ran the same
    # chain and said nothing.
    #
    # Asserting the pairing rather than the exact sentence, so rewording
    # stays free while dropping a metric does not.
    notes = colour_assumption_notes(VideoInfo(fps=24.0, duration=1.0, color_trc=trc))

    assert notes, "this input should assume something, or it pins nothing"
    for note in notes:
        assert ("VMAF" in note) == ("SSIMULACRA2" in note), (
            f"note names one metric but not the other: {note!r}"
        )


# The note names a colour space in words. _FALLBACK_VALUES holds the numeric
# code the chain actually writes into the frame properties. They are one
# decision expressed twice, so a change to the table that did not reach the
# note would tell a user the wrong thing about their scores, and the tests
# above would not notice because they assert the words. CICP primaries: 1 is
# BT.709, 9 is BT.2020.
_PRIMARIES_NAMES = {1: "BT.709", 9: "BT.2020"}


@pytest.mark.parametrize(
    ("trc", "mode"),
    [
        (None, LinearisationMode.SDR),
        ("smpte2084", LinearisationMode.PQ),
        ("arib-std-b67", LinearisationMode.HLG),
    ],
)
def test_the_note_names_the_primaries_the_chain_writes(
    trc: str | None, mode: LinearisationMode
) -> None:
    notes = colour_assumption_notes(VideoInfo(fps=24.0, duration=1.0, color_trc=trc))

    # The tag note comes first: colour_assumption_notes returns one message
    # per assumption, in the order the chain makes them, and the tags are
    # settled before the tone curve needs a peak.
    tag_note = notes[0]
    expected = _PRIMARIES_NAMES[_FALLBACK_VALUES[mode]["primaries"]]

    assert expected in tag_note
    for other in set(_PRIMARIES_NAMES.values()) - {expected}:
        assert other not in tag_note


def test_a_pq_input_with_no_mastering_display_reports_the_peak() -> None:
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="smpte2084",
        color_primaries="bt2020",
        color_space="bt2020nc",
    )
    notes = colour_assumption_notes(info)
    assert len(notes) == 1
    assert "no mastering display" in notes[0]
    assert "1000 cd/m2" in notes[0]


def test_an_hlg_input_reports_no_peak_assumption() -> None:
    # 1000 cd/m2 is HLG's reference display, not a guess about this input,
    # so there is nothing to report.
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="arib-std-b67",
        color_primaries="bt2020",
        color_space="bt2020nc",
    )
    assert colour_assumption_notes(info) == []


def test_an_sdr_input_reports_no_peak_assumption() -> None:
    info = VideoInfo(
        fps=24.0,
        duration=1.0,
        color_trc="bt709",
        color_primaries="bt709",
        color_space="bt709",
    )
    assert colour_assumption_notes(info) == []


def test_the_ssim2_target_ends_in_linear_rgbs() -> None:
    src = _preamble(LinearisationMode.SDR, missing=[], target=ColourTarget.SSIM2)
    assert "vs.RGBS" in src
    assert "vs.YUV420P10" not in src


def test_the_vmaf_target_ends_in_limited_range_yuv() -> None:
    # PQ rather than SDR: an SDR clip bound for VMAF is already in the form
    # VMAF wants and is returned unconverted, so this tail is only reached
    # once a tone curve has run and the frames have to be encoded back.
    src = _preamble(LinearisationMode.PQ, missing=[], target=ColourTarget.VMAF)
    assert "vs.YUV420P10" in src
    assert 'matrix_s="709"' in src
    assert 'range_s="limited"' in src


def test_the_default_target_is_ssim2() -> None:
    # Every existing caller passes no target, and must keep the chain it had.
    assert _preamble(LinearisationMode.PQ, missing=[]) == _preamble(
        LinearisationMode.PQ, missing=[], target=ColourTarget.SSIM2
    )


def _tonemap_def(src: str) -> str:
    """The ``tonemap`` function an HDR preamble defines."""
    return src[src.index("def tonemap(clip):") : src.index("\n\n\ndef ")]


@pytest.mark.parametrize(
    ("mode", "missing", "tone"),
    [
        (LinearisationMode.PQ, [], _TONE),
        (
            LinearisationMode.PQ,
            [],
            ToneSource(
                1000.0,
                0.005,
                ((0.68, 0.32), (0.265, 0.69), (0.15, 0.06), (0.3127, 0.329)),
                PeakOrigin.MASTERING,
            ),
        ),
        (LinearisationMode.PQ, ["primaries", "matrix"], _TONE),
        (LinearisationMode.HLG, [], _TONE),
        (LinearisationMode.HLG, ["matrix"], _TONE),
    ],
    ids=["pq", "pq_mastering", "pq_untagged", "hlg", "hlg_untagged"],
)
def test_every_target_shares_one_tonemap(
    mode: LinearisationMode, missing: list[str], tone: ToneSource
) -> None:
    # The combined pass hands both metrics one tonemap() and then each its
    # own tail. It scores what the separate passes score only if every
    # target's tonemap() is the same text, and VMAF's tail is the one
    # vmaf_encode_source emits.
    defs = {
        target: _preamble(mode, missing=missing, tone=tone, target=target)
        for target in ColourTarget
    }
    tonemaps = {_tonemap_def(src) for src in defs.values()}
    assert len(tonemaps) == 1
    assert vmaf_encode_source() in defs[ColourTarget.VMAF]
    assert "return encode_for_vmaf(tonemap(clip))" in defs[ColourTarget.VMAF]
    assert "return decode_for_ssim2(tonemap(clip))" in defs[ColourTarget.SSIM2]


def test_the_ssim2_tail_decodes_to_linear_and_says_so() -> None:
    # vszip decodes again through sRGB unless _Transfer is 8, and std.Expr
    # leaves props as they were. The clamp keeps pow away from a negative base.
    src = _preamble(LinearisationMode.PQ)
    tail = src[src.index("def decode_for_ssim2(out):") : src.index("def prepare(")]
    assert "format=vs.RGBS" in tail
    assert '"x 0 max ' in tail
    assert " 2.4 pow " in tail
    assert tail.index("std.Expr(") < tail.index("SetFrameProps(lin, _Transfer=8)")


# Measured against vs-placebo 2.0.5. _Range=0 is limited.
# SDR is absent on purpose: it tonemaps nothing, so its VMAF chain converts
# nothing either and is covered by the passthrough tests below instead.
_VMAF_CASES: dict[str, tuple[str, tuple[float, float, float]]] = {
    "pq": ("pq", (0.656891, 0.500489, 0.500489)),
}


@requires_placebo
@pytest.mark.parametrize("case", list(_VMAF_CASES))
def test_the_vmaf_chain_emits_limited_range_bt709_yuv(
    tmp_path: Path, case: str
) -> None:
    source_case, expected = _VMAF_CASES[case]
    mode, construction, _, tone = _CASES[source_case]
    script = tmp_path / "chain.vpy"
    preamble = _preamble(mode, tone=tone, target=ColourTarget.VMAF)
    _ = script.write_text(
        "import vapoursynth as vs\n"
        + "core = vs.core\n\n"
        + f"{preamble}\n"
        + f"{construction}\n"
        + "out = prepare(clip)\n"
        + "f = out.get_frame(0)\n"
        + 'print("FORMAT:" + out.format.name)\n'
        + 'for k in ("_Matrix", "_Transfer", "_Primaries", "_Range"):\n'
        + '    print("PROP:" + k + "=" + str(int(f.props[k])))\n'
        + "for p in range(3):\n"
        + "    s = core.std.PlaneStats(out, plane=p).get_frame(0).props\n"
        + '    print("VALUE:%.6f" % float(s["PlaneStatsAverage"]))\n',
        encoding="utf-8",
    )

    env = {**os.environ, "VAPOURSYNTH_EXTRA_PLUGIN_PATH": str(VS_PLUGINS)}
    proc = subprocess.run(
        [str(VS_PYTHON), str(script)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"chain failed:\n{proc.stderr}"

    out: dict[str, int | str] = {}
    values: list[float] = []
    for line in proc.stdout.splitlines():
        if line.startswith("FORMAT:"):
            out["format"] = line[7:]
        elif line.startswith("PROP:"):
            key, _, value = line[5:].partition("=")
            out[key] = int(value)
        elif line.startswith("VALUE:"):
            values.append(float(line[6:]))

    assert out["format"] == "YUV420P10"
    assert out["_Matrix"] == 1  # BT.709
    assert out["_Transfer"] == 1  # BT.709
    assert out["_Primaries"] == 1  # BT.709
    assert out["_Range"] == 0  # limited
    assert values == pytest.approx(expected, abs=1e-4)


def test_an_sdr_clip_bound_for_vmaf_is_not_converted_at_all() -> None:
    # VMAF reads code values, and its models were fitted on SDR video in its
    # native encoded form, so the frames it wants are the ones already on
    # disk. Routing them through linear RGB and back resamples chroma
    # 420-444-420, applies a 709 EOTF/OETF pair, converts range twice and
    # requantises — lossy, pointless when nothing tonemaps, and it smooths
    # both clips alike so every SDR score comes out flattered.
    src = _preamble(LinearisationMode.SDR, missing=[], target=ColourTarget.VMAF)
    assert "core.resize." not in src
    assert "core.placebo." not in src
    assert "vs.RGBS" not in src
    assert "return clip" in src


def test_an_sdr_clip_bound_for_ssimulacra2_is_still_converted() -> None:
    # SSIMULACRA2 scores in linear light by definition, so its SDR chain is
    # not the one being removed.
    src = _preamble(LinearisationMode.SDR, missing=[], target=ColourTarget.SSIM2)
    assert "vs.RGBS" in src
    assert 'transfer_s="linear"' in src


@pytest.mark.parametrize("mode", [LinearisationMode.PQ, LinearisationMode.HLG])
def test_an_hdr_clip_bound_for_vmaf_still_tonemaps(mode: LinearisationMode) -> None:
    # Only SDR skips the conversion. HDR genuinely needs it: VMAF is not
    # defined on HDR, so the tonemap and the encode back to SDR both stay.
    src = _preamble(mode, missing=[], target=ColourTarget.VMAF)
    assert "core.placebo.Tonemap(" in src
    assert "vs.YUV420P10" in src


def test_an_untagged_sdr_clip_bound_for_vmaf_still_gets_its_tags() -> None:
    # The passthrough skips the conversion, not the tagging: vspipe -c mkv
    # writes these properties into the stream it hands ffmpeg.
    src = _preamble(
        LinearisationMode.SDR,
        missing=["transfer", "primaries", "matrix"],
        target=ColourTarget.VMAF,
    )
    assert "SetFrameProps" in src
    assert "_Transfer=1" in src
    assert "return clip" in src


def test_cropdetect_hdr_ends_in_eight_bit_yuv() -> None:
    # cropdetect's limit defaults to 24 in 8-bit units, so the depth is part
    # of what the flag means. 10-bit would silently reinterpret it.
    src = _preamble(LinearisationMode.PQ, missing=[], target=ColourTarget.CROPDETECT)
    assert "format=vs.YUV420P8" in src
    assert "format=vs.YUV420P10" not in src
    assert 'range_s="limited"' in src


def test_cropdetect_sdr_converts_format_but_not_colour() -> None:
    # An SDR clip is already BT.709, so nothing is tonemapped. The depth
    # still drops, which is what ffmpeg's format=yuv420p did before.
    src = _preamble(LinearisationMode.SDR, missing=[], target=ColourTarget.CROPDETECT)
    assert "core.resize.Bicubic(clip, format=vs.YUV420P8)" in src
    assert "vs.RGBS" not in src
    assert "core.placebo." not in src
    assert "range_s" not in src


def test_cropdetect_sdr_is_not_vmafs_passthrough() -> None:
    # VMAF returns the clip untouched. Cropdetect must not, or a 10-bit
    # source reaches the filter at 10 bits.
    crop = _preamble(LinearisationMode.SDR, missing=[], target=ColourTarget.CROPDETECT)
    vmaf = _preamble(LinearisationMode.SDR, missing=[], target=ColourTarget.VMAF)
    assert "    return clip\n" in vmaf
    assert "    return clip\n" not in crop


def test_the_emitted_docstring_never_names_the_wrong_consumer() -> None:
    # A reader meets this docstring inside a generated .vpy with no other
    # context. A cropdetect script claiming VMAF would be a plain lie.
    for mode in (LinearisationMode.SDR, LinearisationMode.PQ, LinearisationMode.HLG):
        src = _preamble(mode, missing=[], target=ColourTarget.CROPDETECT)
        assert "VMAF" not in src
        assert "SSIMULACRA2" not in src


def test_cropdetect_still_writes_missing_tag_fallbacks() -> None:
    # The SDR cropdetect branch returns early, so it has to keep the
    # SetFrameProps the branch above it emits.
    src = _preamble(
        LinearisationMode.SDR,
        missing=["transfer", "primaries", "matrix"],
        target=ColourTarget.CROPDETECT,
    )
    assert "core.std.SetFrameProps(clip, _Transfer=1, _Primaries=1, _Matrix=1)" in src
    assert "core.resize.Bicubic(clip, format=vs.YUV420P8)" in src
