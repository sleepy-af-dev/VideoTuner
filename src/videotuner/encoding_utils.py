"""Shared encoding utilities for VideoTuner."""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from io import TextIOWrapper
from pathlib import Path
from typing import IO

from .constants import FPS_DENOMINATOR
from .encoder_type import EncoderType
from .utils import ensure_dir, get_app_root, run_capture, warn_user

# Directory name for bundled VapourSynth portable installation
VAPOURSYNTH_PORTABLE_DIR = "vapoursynth-portable"

# Since VapourSynth R74 the portable install is built by pip installing a wheel,
# so VapourSynth's own binaries sit inside the package rather than at the root of
# the portable directory. Kept in step with build.py by a test.
VS_PACKAGE_SUBDIR = Path("Lib") / "site-packages" / "vapoursynth"

# Relative paths to bundled encoder binaries
X265_BIN_PATH = Path("tools") / "x265.exe"
X264_BIN_PATH = Path("tools") / "x264.exe"

# Map encoder types to their binary paths
ENCODER_BIN_PATHS: dict[EncoderType, Path] = {
    EncoderType.X265: X265_BIN_PATH,
    EncoderType.X264: X264_BIN_PATH,
}


@dataclass(frozen=True)
class CropValues:
    """Crop values for consistent cropping across all encodes."""

    left: int
    right: int
    top: int
    bottom: int


@dataclass(frozen=True)
class SampledSource:
    """One file a job reads, with everything needed to sample it.

    Attributes:
        path: Source video path
        cache_file: Index for that source, built by whichever indexer ran
        usable_range: Frames left after this file's own guard bands
    """

    path: Path
    cache_file: Path
    usable_range: UsableRange


def combine_crop_values(values: Sequence[CropValues]) -> CropValues:
    """Reconcile crops measured on files that make up one source.

    Splicing requires every clip to share dimensions, so one crop must serve
    them all. The smallest wins on each edge independently, which is the same
    direction frames combine within a single file: crop only what every
    analysed frame of every file agrees is black.

    Taking the smallest is associative, so measuring per file and then
    combining gives the same answer as one pass over every frame of every
    file. The two-step split is an implementation detail rather than a second
    rule.

    The alternative, taking the largest, cuts picture on a source whose active
    area changes part way through. A film with taller sequences has bars in
    one file and none in another; the file that reaches the edge is reporting
    content, not a bad measurement, and overruling it crops that footage away.
    Leaving bars on the rest is recoverable. Cutting picture is not.

    Args:
        values: Crop measured for each file, in any order

    Returns:
        The combined crop, or no crop at all when given nothing
    """
    if not values:
        return CropValues(left=0, right=0, top=0, bottom=0)
    return CropValues(
        left=min(v.left for v in values),
        right=min(v.right for v in values),
        top=min(v.top for v in values),
        bottom=min(v.bottom for v in values),
    )


PQ_TRANSFER_CHARACTERISTICS: set[str] = {
    "pq",
    "smpte2084",
    "smpte 2084",
}

HLG_TRANSFER_CHARACTERISTICS: set[str] = {
    "hlg",
    "arib-std-b67",
    "arib std-b67",
}

HDR_TRANSFER_CHARACTERISTICS: set[str] = (
    PQ_TRANSFER_CHARACTERISTICS | HLG_TRANSFER_CHARACTERISTICS
)


def is_hdr_video(color_trc: str | None) -> bool:
    """Check if video uses HDR transfer characteristics.

    Args:
        color_trc: Color transfer characteristic from video metadata

    Returns:
        True if video uses HDR transfer (PQ or HLG), False otherwise
    """
    if not color_trc:
        return False
    return color_trc.lower() in HDR_TRANSFER_CHARACTERISTICS


# The matrix conventionally paired with a set of primaries, used only when the
# source tagged its primaries but left the matrix unset. Keyed on ffprobe's
# names, which is what VideoInfo carries. BT.2020 takes non-constant luminance,
# which is what BT.2020 content uses in practice; constant luminance is rare.
MATRIX_FOR_PRIMARIES: dict[str, str] = {
    "bt2020": "bt2020nc",
    "bt709": "bt709",
    "smpte170m": "smpte170m",
    "bt470bg": "bt470bg",
    "smpte240m": "smpte240m",
}


def is_pq_video(color_trc: str | None) -> bool:
    """Check whether a source is PQ specifically, rather than HDR generally.

    HDR10 is PQ plus static mastering metadata, so the signalling that carries
    that metadata applies to a PQ source and not to an HLG one, which has no
    mastering display or MaxCLL for it to describe.

    Args:
        color_trc: Color transfer characteristic from video metadata

    Returns:
        True for a PQ (SMPTE ST 2084) transfer
    """
    if not color_trc:
        return False
    return color_trc.lower() in PQ_TRANSFER_CHARACTERISTICS


def get_encoder_bin(encoder_type: EncoderType, cwd: Path | None = None) -> Path:
    """Get path to encoder binary.

    Args:
        encoder_type: Which encoder to locate
        cwd: Working directory (if None, uses relative path)

    Returns:
        Path to encoder binary
    """
    bin_path = ENCODER_BIN_PATHS[encoder_type]
    if cwd:
        return Path(cwd) / bin_path
    return bin_path


def resolve_absolute_path(path: Path, cwd: Path | None = None) -> Path:
    """Convert path to absolute, resolving relative to cwd if provided.

    Args:
        path: Path to resolve
        cwd: Working directory for relative path resolution

    Returns:
        Absolute path
    """
    if path.is_absolute():
        return path
    if cwd:
        return Path(cwd) / path
    return path.resolve()


def write_vpy_script(vpy_path: Path, content: str) -> None:
    """Write VapourSynth script content to file.

    Args:
        vpy_path: Path to .vpy file
        content: VapourSynth script content
    """
    _ = vpy_path.write_text(content, encoding="utf-8")


def create_temp_encode_paths(
    encoder_type: EncoderType,
    temp_dir: Path | None = None,
    name: str = "encode",
) -> tuple[Path, Path]:
    """Create temporary VPY and bitstream file paths.

    Args:
        encoder_type: Encoder type (determines bitstream file extension)
        temp_dir: Directory for temporary files (None for system temp)
        name: Base filename (without extension)

    Returns:
        Tuple of (vpy_path, bitstream_path)
    """
    ext = encoder_type.bitstream_extension

    if temp_dir:
        _ = ensure_dir(temp_dir)
        vpy_path = temp_dir / f"{name}.vpy"
        bitstream_path = temp_dir / f"{name}{ext}"
    else:
        with tempfile.NamedTemporaryFile(
            suffix=".vpy", prefix=f"{name}_", delete=False, mode="w", encoding="utf-8"
        ) as tmp:
            vpy_path = Path(tmp.name)
        with tempfile.NamedTemporaryFile(
            suffix=ext, prefix=f"{name}_", delete=False
        ) as tmp:
            bitstream_path = Path(tmp.name)

    return vpy_path, bitstream_path


class IndexerType(StrEnum):
    """Which source filter reads and indexes a video file."""

    FFMS2 = "ffms2"
    LSMASH = "lsmash"


@dataclass(frozen=True)
class IndexerSpec:
    """How one indexer is called, what it names its index, and what builds it.

    Attributes:
        source_call: Format string for the VapourSynth source-filter call,
            taking ``source`` and ``cache`` fields.
        index_suffix: Extension for the index file. The two differ, so
            switching indexers cannot collide.
        indexer_exe: Executable that builds an index up front, with progress.
        display_name: Name shown to a user, as distinct from the enum value,
            which is the ``--indexer`` CLI token.
    """

    source_call: str
    index_suffix: str
    indexer_exe: str
    display_name: str

    def source_expr(self, source_path: str, cache_file: str) -> str:
        """Build the VapourSynth expression that loads a file.

        Args:
            source_path: Absolute path to the video file.
            cache_file: Absolute path to its index.

        Returns:
            A VapourSynth source-filter call.
        """
        return self.source_call.format(source=source_path, cache=cache_file)


_INDEXERS: dict[IndexerType, IndexerSpec] = {
    IndexerType.FFMS2: IndexerSpec(
        source_call='core.ffms2.Source(r"{source}", cachefile=r"{cache}")',
        index_suffix=".ffindex",
        indexer_exe="ffmsindex.exe",
        display_name="FFMS2",
    ),
    IndexerType.LSMASH: IndexerSpec(
        source_call=(
            'core.lsmas.LWLibavSource(source=r"{source}", cachefile=r"{cache}")'
        ),
        index_suffix=".lwi",
        indexer_exe="LSMASHSource_indexing.exe",
        display_name="LSMASHSource",
    ),
}


def indexer_spec(indexer: IndexerType) -> IndexerSpec:
    """Look up how an indexer is called and indexed.

    Args:
        indexer: The selected indexer.

    Returns:
        Its specification.
    """
    return _INDEXERS[indexer]


def distorted_index_path(dis_path: Path, indexer: IndexerType) -> Path:
    """Index path for one distorted encode, shared by both metrics.

    In shared-sampling mode VMAF and SSIMULACRA2 score the same file, so two
    names for its index would index it twice and a ten-iteration search would
    pay that ten times over.

    The index sits beside the encode rather than in a temp directory, which
    keeps it unique for free: multi-profile mode writes one encode per profile
    under the same stem, and a name derived only from that stem would point
    two different files at one index. ffms2 rejects a mismatched index outright
    rather than rebuilding it, and that failure is swallowed into a dropped
    metric. Source indexes are named the same way, beside what they describe.

    Args:
        dis_path: The distorted encode.
        indexer: Selected source filter, whose suffix names the file.

    Returns:
        The index path for that encode under that indexer.
    """
    return dis_path.with_suffix(indexer_spec(indexer).index_suffix)


def read_indexed_frame_count(
    source_path: Path,
    cache_file: Path,
    *,
    indexer: IndexerType,
    cwd: Path | None = None,
) -> int | None:
    """Count a source's frames by opening it through the indexer.

    ``estimate_frame_count`` multiplies a frame rate by a duration, which no
    single rate describes for a variable frame rate file, so its answer can
    run past the end of the clip. Every script that samples the source loads
    it through this same source filter, so the length reported here is the
    one the sampler will actually see rather than a closer approximation of
    it.

    The index is normally already on disk by the time this is called, which
    is what makes it cheap: the source filter reuses it instead of scanning
    the file again.

    Args:
        source_path: Video to count.
        cache_file: Index file for it, built or reused by the source filter.
        indexer: Source filter to open it with.
        cwd: Working directory, for locating ``vapoursynth-portable``.

    Returns:
        The frame count, or None if the clip could not be opened. A frame
        count must never end a run, so every failure returns None and leaves
        the caller to keep whatever it already had.
    """
    log = logging.getLogger(__name__)
    vs_env = VapourSynthEnv.from_cwd(cwd)
    spec = indexer_spec(indexer)

    source_expr = spec.source_expr(
        str(resolve_absolute_path(source_path, cwd)), str(cache_file)
    )
    script = (
        "import vapoursynth as vs\n"
        "core = vs.core\n"
        f"clip = {source_expr}\n"
        'print("FRAMES:%d" % len(clip))\n'
    )

    try:
        with tempfile.TemporaryDirectory(prefix=".vt_count_") as temp_dir:
            vpy_path = Path(temp_dir) / "count.vpy"
            write_vpy_script(vpy_path, script)
            output = run_capture(
                [str(vs_env.vs_dir / "python.exe"), str(vpy_path)],
                cwd=cwd,
                env=vs_env.build_env(),
            )
    except Exception as e:
        log.debug("Could not count frames through %s: %s", spec.display_name, e)
        return None

    for line in output.splitlines():
        if line.startswith("FRAMES:"):
            return int(line[7:])

    log.debug("%s reported no frame count for %s", spec.display_name, source_path.name)
    return None


def build_source_index(
    source_path: Path,
    cache_file: Path,
    *,
    indexer: IndexerType,
    cwd: Path | None = None,
    line_handler: Callable[[str], bool] | None = None,
) -> bool:
    """Build a source index up front, so encodes and assessment share one.

    The index is built ahead of time purely for the progress display: the
    source filter builds its own silently if this is skipped.

    Args:
        source_path: Path to the source video file
        cache_file: Path where the index file should be created
        indexer: Which indexer to run
        cwd: Working directory (for locating vapoursynth-portable)
        line_handler: Optional callback for progress parsing

    Returns:
        True if indexing succeeded, False if the executable is missing or failed

    Raises:
        RuntimeError: If indexing fails critically
    """
    log = logging.getLogger(__name__)

    # If index already exists, skip
    if cache_file.exists():
        log.debug("Index already exists: %s", cache_file)
        return True

    spec = indexer_spec(indexer)
    vs_env = VapourSynthEnv.from_cwd(cwd)
    indexer_exe = vs_env.vs_plugin_dir / spec.indexer_exe

    if not indexer_exe.exists():
        log.debug(
            "%s not found, %s will build its index automatically (no progress display)",
            spec.indexer_exe,
            spec.display_name,
        )
        return False

    # Ensure cache directory exists
    _ = ensure_dir(cache_file.parent)

    # Build absolute path for source
    abs_source_path = resolve_absolute_path(source_path, cwd)

    index_args = [str(indexer_exe), str(abs_source_path), str(cache_file)]

    try:
        log.info("Building %s index for source...", spec.display_name)
        # The indexer exe loads VapourSynth DLLs, so it needs the same portable
        # environment every other VS process runs with.
        _ = run_capture(
            index_args,
            cwd=cwd,
            env=vs_env.build_env(),
            line_callback=line_handler,
        )
        log.info("%s index created successfully", spec.display_name)
        return True
    except Exception as e:
        other = next(member for member in IndexerType if member is not indexer)
        warn_user(
            log,
            "%s failed, the index will be built automatically: %s. "
            + "If this input cannot be read at all, try --indexer %s",
            spec.indexer_exe,
            e,
            other.value,
        )
        if cache_file.exists():
            cache_file.unlink()  # Remove partial index
        return False


@dataclass(frozen=True)
class VapourSynthEnv:
    """Unified VapourSynth environment for encoding and assessment tools.

    VapourSynth is mandatory for both x265 encoding and SSIMULACRA2 assessment.
    This class provides strict validation and comprehensive environment setup.

    Usage:
        vs_env = VapourSynthEnv.from_cwd(cwd)
        vs_env.validate()  # Raises FileNotFoundError if files missing
        env = vs_env.build_env()  # Get comprehensive environment dict
    """

    vs_dir: Path
    vs_plugin_dir: Path
    vsscript_dll: Path
    ffms2_dll: Path
    lsmash_dll: Path
    vspipe_bin: Path

    @classmethod
    def from_cwd(cls, cwd: Path | None) -> VapourSynthEnv:
        """Resolve VapourSynth paths from working directory.

        Args:
            cwd: Working directory. If None, uses relative path from current dir.

        Returns:
            VapourSynthEnv with all paths resolved.
        """
        vs_dir = (
            Path(cwd) / VAPOURSYNTH_PORTABLE_DIR
            if cwd
            else Path(VAPOURSYNTH_PORTABLE_DIR)
        )
        return cls._from_dirs(vs_dir, vs_dir / "vs-plugins")

    @classmethod
    def _from_dirs(cls, vs_dir: Path, vs_plugin_dir: Path) -> VapourSynthEnv:
        """Derive the individual file paths from the two directories."""
        package_dir = vs_dir / VS_PACKAGE_SUBDIR
        return cls(
            vs_dir=vs_dir,
            vs_plugin_dir=vs_plugin_dir,
            vsscript_dll=package_dir / "vsscript.dll",
            ffms2_dll=vs_plugin_dir / "ffms2.dll",
            lsmash_dll=vs_plugin_dir / "LSMASHSource.dll",
            vspipe_bin=package_dir / "vspipe.exe",
        )

    @classmethod
    def from_args(
        cls,
        vs_dir_arg: Path | None,
        vs_plugin_dir_arg: Path | None,
        repo_root: Path,
    ) -> VapourSynthEnv:
        """Resolve VapourSynth paths from CLI args with repo root fallback.

        Args:
            vs_dir_arg: User-provided --vs-dir argument (None if not specified)
            vs_plugin_dir_arg: User-provided --vs-plugin-dir argument (None if not specified)
            repo_root: Repository root for default path resolution

        Returns:
            VapourSynthEnv with all paths resolved.
        """  # noqa: E501  # TODO(E501): shorten line
        vs_dir = (
            vs_dir_arg
            if vs_dir_arg is not None
            else repo_root / VAPOURSYNTH_PORTABLE_DIR
        )
        vs_plugin_dir = (
            vs_plugin_dir_arg
            if vs_plugin_dir_arg is not None
            else vs_dir / "vs-plugins"
        )
        return cls._from_dirs(vs_dir, vs_plugin_dir)

    def validate(self) -> None:
        """Validate that required VapourSynth files exist.

        Raises:
            FileNotFoundError: If vsscript.dll, ffms2.dll, or LSMASHSource.dll
                is missing.
        """
        if not self.vsscript_dll.exists():
            raise FileNotFoundError(
                f"VapourSynth vsscript.dll not found at: {self.vsscript_dll}"
            )
        if not self.ffms2_dll.exists():
            raise FileNotFoundError(f"FFMS2 plugin not found at: {self.ffms2_dll}")
        if not self.lsmash_dll.exists():
            raise FileNotFoundError(
                f"LSMASHSource plugin not found at: {self.lsmash_dll}"
            )
        if not self.vspipe_bin.exists():
            raise FileNotFoundError(f"vspipe not found at: {self.vspipe_bin}")

    def build_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        """Build comprehensive environment dict with all VapourSynth paths.

        Configures VAPOURSYNTH_PORTABLE, PATH, VAPOURSYNTH_EXTRA_PLUGIN_PATH,
        VAPOURSYNTH_LIBRARY_PATH, and VSSCRIPT_LIBRARY_PATH.

        Args:
            base_env: Base environment to copy from. If None, uses os.environ.

        Returns:
            New environment dict with all VS paths configured.
        """
        env = dict(base_env) if base_env is not None else os.environ.copy()
        package_dir = self.vs_dir / VS_PACKAGE_SUBDIR

        # Set VAPOURSYNTH_PORTABLE for tools that use it
        env["VAPOURSYNTH_PORTABLE"] = str(self.vs_dir)

        # Prepend VapourSynth directories to PATH so DLLs are found first.
        # package_dir holds libvapoursynth.dll and vsscript.dll, vs_dir holds
        # python*.dll, and vs_plugin_dir holds ffms2.dll and the other plugins.
        path_additions = os.pathsep.join(
            str(p) for p in (package_dir, self.vs_dir, self.vs_plugin_dir)
        )
        env["PATH"] = path_additions + os.pathsep + env.get("PATH", "")

        # Since R74, autoloading no longer picks up a directory by its location
        # beside portable.vs. The bundled plugins are reached by this variable,
        # which is searched after VapourSynth's own plugins directory.
        if self.vs_plugin_dir.exists():
            env["VAPOURSYNTH_EXTRA_PLUGIN_PATH"] = str(self.vs_plugin_dir)

        # Set library paths for DLLs
        vsdll = package_dir / "libvapoursynth.dll"
        if vsdll.exists():
            env["VAPOURSYNTH_LIBRARY_PATH"] = str(vsdll)
        if self.vsscript_dll.exists():
            env["VSSCRIPT_LIBRARY_PATH"] = str(self.vsscript_dll)

        return env


def vspipe_missing_runtime_message(exit_code: int) -> str | None:
    """Guided error text for when vspipe died because a DLL is missing.

    Args:
        exit_code: Exit code of the vspipe probe process.

    Returns:
        The message to show the user, or None when the exit code means
        something else. 0xC0000135 is STATUS_DLL_NOT_FOUND: on hosts without
        the VC++ runtime, vspipe exits with it before printing anything.
    """
    if exit_code == 0xC0000135:
        return (
            "vspipe cannot start: the VC++ 2015-2022 Redistributable (x64) is "
            "missing. Install it from the official Microsoft page "
            "https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist "
            "and then re-run VideoTuner."
        )
    return None


def check_vspipe_runtime() -> str | None:
    """Probe vspipe once at startup; return guided text when its runtime is missing.

    Best effort: when the portable tree or vspipe itself is absent, the error
    paths that already report that are left to speak.
    """
    try:
        vs_env = VapourSynthEnv.from_cwd(get_app_root())
        proc = subprocess.run(
            [str(vs_env.vspipe_bin), "--version"], capture_output=True, timeout=60
        )
    except Exception:
        # A probe that cannot run must not block the run; the real stages
        # report anything still wrong with their own errors.
        return None
    return vspipe_missing_runtime_message(proc.returncode)


# One 16x16 PQ frame through the tonemap. Its raw YUV444P16 output is
# 16 * 16 * 3 planes * 2 bytes. Exit 3 means VapourSynth did not load the
# plugin, wherever it searched.
_VULKAN_PROBE_SCRIPT = """\
import vapoursynth as vs
core = vs.core
if not hasattr(core, "placebo"):
    raise SystemExit(3)
clip = core.std.BlankClip(format=vs.YUV444P16, width=16, height=16, length=1)
clip = core.std.SetFrameProps(clip, _Transfer=16, _Primaries=9, _Matrix=9)
core.placebo.Tonemap(clip, src_csp=1, dst_csp=0, src_max=1000.0).set_output()
"""
_VULKAN_PROBE_BYTES = 16 * 16 * 3 * 2
_PLUGIN_NOT_LOADED = 3

VULKAN_DRIVER_MESSAGE = (
    "An HDR input is tonemapped with libplacebo, which needs a working Vulkan "
    + "driver, and none could render a frame here. Install or update your "
    + "graphics driver. On a machine without a GPU, install a software "
    + "driver: see 'HDR input needs a Vulkan driver' in README.md."
)


def check_vulkan_tonemap(vs_env: VapourSynthEnv) -> str | None:
    """Render one frame through vs-placebo; return guided text if that fails.

    Without a Vulkan device the plugin still loads and the filter is still
    created; the process then crashes on the first frame, or returns no frame
    at all. So only a rendered frame of the right size counts as success, and
    any other outcome fails the check, whatever the exit code or message.
    The plugin is looked for by VapourSynth itself, in every place it
    searches, so the check sees what the assessments will see.

    Args:
        vs_env: The VapourSynth environment the assessments will run in.

    Returns:
        None when a frame rendered, otherwise the text to show the user.
    """
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "vulkan_probe.vpy"
        _ = script.write_text(_VULKAN_PROBE_SCRIPT, encoding="utf-8")
        try:
            proc = subprocess.run(
                [str(vs_env.vspipe_bin), str(script), "-"],
                capture_output=True,
                timeout=120,
                env=vs_env.build_env(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logging.getLogger(__name__).error(
                "Vulkan check could not run vspipe: %s", e
            )
            return VULKAN_DRIVER_MESSAGE
    if proc.returncode == 0 and len(proc.stdout) == _VULKAN_PROBE_BYTES:
        return None
    if proc.returncode == _PLUGIN_NOT_LOADED:
        # Without vulkan-1.dll the installed DLL cannot load either.
        return (
            f"VapourSynth could not load vs-placebo from {vs_env.vs_plugin_dir}. "
            + "If it is not installed, run tools/update_vs.py. If it is, the "
            + "Vulkan runtime (vulkan-1.dll) is probably missing: see 'HDR input "
            + "needs a Vulkan driver' in README.md."
        )
    logging.getLogger(__name__).error(
        "Vulkan check failed: vspipe exit %d, %d bytes of output, stderr:\n%s",
        proc.returncode,
        len(proc.stdout),
        proc.stderr.decode("utf-8", errors="replace").strip(),
    )
    return VULKAN_DRIVER_MESSAGE


@dataclass(frozen=True)
class EncoderPaths:
    """Resolved paths to all encoding tools (encoder binary + VapourSynth).

    Usage:
        paths = EncoderPaths.from_cwd(cwd, encoder_type)
        paths.validate()  # Raises FileNotFoundError if any tool missing
        env = paths.vs_env.build_env()
    """

    encoder_type: EncoderType
    encoder_bin: Path
    vs_env: VapourSynthEnv

    @classmethod
    def from_cwd(cls, cwd: Path | None, encoder_type: EncoderType) -> EncoderPaths:
        """Resolve all encoder paths from working directory.

        Args:
            cwd: Working directory. If None, uses relative paths.
            encoder_type: Which encoder to resolve paths for.

        Returns:
            EncoderPaths with encoder binary and VapourSynth paths resolved.
        """
        encoder_bin = get_encoder_bin(encoder_type, cwd)
        return cls(
            encoder_type=encoder_type,
            encoder_bin=encoder_bin,
            vs_env=VapourSynthEnv.from_cwd(cwd),
        )

    def validate(self) -> None:
        """Validate that all required encoder files exist.

        Raises:
            FileNotFoundError: If encoder binary, vsscript.dll, ffms2.dll, or
                LSMASHSource.dll is missing.
        """
        if not self.encoder_bin.exists():
            raise FileNotFoundError(
                f"{self.encoder_type.value} encoder not found at: {self.encoder_bin}"
            )
        self.vs_env.validate()


@dataclass(frozen=True)
class UsableRange:
    """Result of calculating usable frame range after guard bands.

    Attributes:
        start: First usable frame index
        end: Last usable frame index (exclusive)
        frame_count: Number of usable frames (end - start)
    """

    start: int
    end: int
    frame_count: int


def calculate_sample_count(
    usable_lengths: Sequence[int], interval_frames: int, region_frames: int
) -> tuple[int, int]:
    """Count the samples and frames the sampling script yields.

    Mirrors ``build_sampling_vpy_script``: each file is sampled on its own,
    and SelectEvery keeps a final region that the end of the usable range
    cuts short, so that region counts as a sample.

    Args:
        usable_lengths: Usable frames of each file, in playback order
        interval_frames: Sample every N frames
        region_frames: Consecutive frames per sample

    Returns:
        Tuple of (num_samples, total_sampled_frames)
    """
    num_samples = sum(-(-length // interval_frames) for length in usable_lengths)
    total_sampled_frames = sum(
        (length // interval_frames) * region_frames
        + min(region_frames, length % interval_frames)
        for length in usable_lengths
    )
    return num_samples, total_sampled_frames


def build_sampling_vpy_script(
    sources: Sequence[SampledSource],
    interval_frames: int,
    region_frames: int,
    fps: float,
    cwd: Path | None = None,
    crop_values: CropValues | None = None,
    *,
    indexer: IndexerType,
) -> str:
    """Build VapourSynth script for periodic frame sampling.

    Generates a script that uses SelectEvery to sample frames at regular
    intervals from the usable range of each source.

    Several sources are sampled individually and their samples joined, rather
    than joined and then sampled. Each file keeps its own guard bands, so every
    intro and set of credits is skipped rather than only the outermost; every
    file is guaranteed to contribute, which a grid laid across a joined
    timeline cannot promise for a short one; and no sample region can straddle
    a file boundary and capture a cut that exists in no source.

    Args:
        sources: Files to sample, in playback order, each with its own range
        interval_frames: Sample every N frames
        region_frames: Consecutive frames per sample
        fps: Video framerate
        cwd: Working directory for path resolution
        crop_values: Optional crop values to apply
        indexer: Source filter to load each file with.

    Returns:
        VapourSynth script content as string
    """
    fps_num = int(fps * FPS_DENOMINATOR)

    vpy_lines = [
        "import vapoursynth as vs",
        "core = vs.core",
        "",
        "# Select periodic samples using SelectEvery",
        f"# Every {interval_frames} frames, take {region_frames} consecutive frames",
        f"offsets = list(range({region_frames}))",
        "",
    ]

    names: list[str] = []
    for index, source in enumerate(sources):
        abs_source_path = resolve_absolute_path(source.path, cwd)
        abs_cache_file = resolve_absolute_path(source.cache_file, cwd)
        name = f"sampled{index}"
        names.append(name)
        load = indexer_spec(indexer).source_expr(
            str(abs_source_path), str(abs_cache_file)
        )
        trim = f"[{source.usable_range.start}:{source.usable_range.end}]"
        vpy_lines += [
            f"clip{index} = {load}",
            "# Trim to usable range (skip guard bands)",
            f"usable{index} = clip{index}{trim}",
            f"{name} = usable{index}.std.SelectEvery({interval_frames}, offsets)",
            "",
        ]

    if len(names) == 1:
        vpy_lines.append(f"sampled = {names[0]}")
    else:
        vpy_lines += [
            "# Join each file's samples into one clip",
            f"sampled = core.std.Splice([{', '.join(names)}])",
        ]

    vpy_lines += [
        "",
        "# Reset FPS to original rate (SelectEvery preserves timestamps, creating gaps)",  # noqa: E501  # TODO(E501): shorten line
        "# This renumbers frames sequentially at the original FPS",
        f"sampled = sampled.std.AssumeFPS(fpsnum={fps_num}, fpsden={FPS_DENOMINATOR})",
    ]

    # Apply crop if provided
    if crop_values is not None:
        if (
            crop_values.left > 0
            or crop_values.right > 0
            or crop_values.top > 0
            or crop_values.bottom > 0
        ):
            vpy_lines.append("")
            vpy_lines.append("# Apply crop to sampled frames")
            crop_line = (
                f"sampled = core.std.Crop(sampled, left={crop_values.left}, "
                f"right={crop_values.right}, top={crop_values.top}, bottom={crop_values.bottom})"  # noqa: E501  # TODO(E501): shorten line
            )
            vpy_lines.append(crop_line)

    vpy_lines.append("")
    vpy_lines.append("sampled.set_output()")

    return "\n".join(vpy_lines)


def build_x265_command(
    paths: EncoderPaths,
    output_path: Path,
    encoder_params: list[str],
    preset: str | None,
    cwd: Path | None = None,
) -> list[str]:
    """Build x265 command line arguments for piped y4m input.

    Args:
        paths: Resolved encoder paths
        output_path: Output bitstream path
        encoder_params: Additional x265 parameters
        preset: x265 preset (or None)
        cwd: Working directory for path resolution

    Returns:
        List of command arguments for x265
    """
    abs_output_path = resolve_absolute_path(output_path, cwd)

    args = [str(paths.encoder_bin)]

    if preset is not None:
        args += ["--preset", preset]

    args += ["--output", str(abs_output_path)]
    args += encoder_params
    args += ["--y4m", "--input", "-"]

    return args


def build_x264_command(
    paths: EncoderPaths,
    output_path: Path,
    encoder_params: list[str],
    preset: str | None,
    cwd: Path | None = None,
) -> list[str]:
    """Build x264 command line arguments for piped y4m input.

    Args:
        paths: Resolved encoder paths
        output_path: Output bitstream path
        encoder_params: Additional x264 parameters
        preset: x264 preset (or None)
        cwd: Working directory for path resolution

    Returns:
        List of command arguments for x264
    """
    abs_output_path = resolve_absolute_path(output_path, cwd)

    args = [str(paths.encoder_bin)]

    if preset is not None:
        args += ["--preset", preset]

    args += encoder_params
    args += ["--demuxer", "y4m", "--output", str(abs_output_path), "-"]

    return args


def build_encoder_command(
    paths: EncoderPaths,
    output_path: Path,
    encoder_params: list[str],
    preset: str | None,
    cwd: Path | None = None,
) -> list[str]:
    """Build encoder command line arguments based on encoder type.

    Dispatches to the appropriate command builder for x264 or x265.

    Args:
        paths: Resolved encoder paths (contains encoder_type)
        output_path: Output bitstream path
        encoder_params: Additional encoder parameters
        preset: Encoder preset (or None)
        cwd: Working directory for path resolution

    Returns:
        List of command arguments for the encoder
    """
    if paths.encoder_type == EncoderType.X264:
        return build_x264_command(paths, output_path, encoder_params, preset, cwd)
    return build_x265_command(paths, output_path, encoder_params, preset, cwd)


def build_vspipe_command(
    vs_env: VapourSynthEnv,
    vpy_path: Path,
    cwd: Path | None = None,
) -> list[str]:
    """Build vspipe command to output y4m to stdout.

    Args:
        vs_env: VapourSynth environment with vspipe path
        vpy_path: Path to VapourSynth script
        cwd: Working directory for path resolution

    Returns:
        List of command arguments for vspipe
    """
    abs_vpy_path = resolve_absolute_path(vpy_path, cwd)
    return [str(vs_env.vspipe_bin), "-c", "y4m", str(abs_vpy_path), "-"]


def run_vspipe_encode(
    vspipe_args: list[str],
    encoder_args: list[str],
    vs_env: dict[str, str],
    cwd: Path | None,
    line_handler: Callable[[str], bool] | None,
    stop: threading.Event | None = None,
) -> str:
    """Run vspipe | encoder encoding pipeline.

    Pipes vspipe y4m output to encoder stdin, avoiding direct VapourSynth
    readout which has thread-safety bugs in the x265 VPY reader.

    Args:
        vspipe_args: Command arguments for vspipe
        encoder_args: Command arguments for encoder (x264 or x265)
        vs_env: Environment with VapourSynth paths
        cwd: Working directory
        line_handler: Optional callback for progress lines
        stop: Optional event the line handler may set to end the run early.
            Both processes are then killed and their exit statuses ignored,
            since the caller already has what it needed. Callers that pass
            nothing behave exactly as before.

    Returns:
        Combined process output string

    Raises:
        RuntimeError: If either process fails
    """
    from .utils import format_command_error, iter_stream_output

    log = logging.getLogger(__name__)
    log.info("vspipe cmd: %s", " ".join(shlex.quote(str(c)) for c in vspipe_args))
    log.info("encoder cmd: %s", " ".join(shlex.quote(str(c)) for c in encoder_args))

    cwd_str = str(cwd) if cwd else None
    captured: list[str] = []
    vspipe_errors: list[str] = []

    try:
        vspipe_proc = subprocess.Popen(
            vspipe_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd_str,
            env=vs_env,
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"Command not found: {vspipe_args[0]}") from e

    try:
        encoder_proc = subprocess.Popen(
            encoder_args,
            stdin=vspipe_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd_str,
            env=vs_env,
        )
    except FileNotFoundError as e:
        vspipe_proc.kill()
        _ = vspipe_proc.wait()
        raise RuntimeError(f"Command not found: {encoder_args[0]}") from e

    # Close vspipe stdout in parent so encoder gets EOF when vspipe finishes
    assert vspipe_proc.stdout is not None
    vspipe_proc.stdout.close()

    # Read encoder stderr for progress and vspipe stderr for errors
    assert encoder_proc.stdout is not None
    assert encoder_proc.stderr is not None
    assert vspipe_proc.stderr is not None

    def _read_encoder_stream(stream: IO[bytes]) -> None:
        wrapper = TextIOWrapper(stream, encoding="utf-8", errors="replace")
        try:
            for line in iter_stream_output(wrapper):
                captured.append(line)
                if line and line_handler is not None:
                    try:
                        _ = line_handler(line)
                    except Exception:
                        log.debug("Progress callback error", exc_info=True)
                if stop is not None and stop.is_set():
                    # Killing both closes their pipes, so the other two
                    # reader threads reach end of stream and their joins
                    # return. Two threads can arrive here at once; a second
                    # terminate() on a dead process is a no-op.
                    vspipe_proc.terminate()
                    encoder_proc.terminate()
                    break
        finally:
            _ = wrapper.detach()

    def _read_vspipe_stderr(stream: IO[bytes]) -> None:
        wrapper = TextIOWrapper(stream, encoding="utf-8", errors="replace")
        try:
            for line in iter_stream_output(wrapper):
                if line:
                    vspipe_errors.append(line)
                    log.debug("vspipe: %s", line)
        finally:
            _ = wrapper.detach()

    threads = [
        threading.Thread(target=_read_encoder_stream, args=(encoder_proc.stdout,)),
        threading.Thread(target=_read_encoder_stream, args=(encoder_proc.stderr,)),
        threading.Thread(target=_read_vspipe_stderr, args=(vspipe_proc.stderr,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    encoder_ret = encoder_proc.wait()
    vspipe_ret = vspipe_proc.wait()

    if stop is not None and stop.is_set():
        # Both processes were killed on purpose. Their exit statuses record
        # that they were killed, not that the work failed.
        return "\n".join(captured)

    if encoder_ret != 0 or vspipe_ret != 0:
        encoder_output = "\n".join(captured) if captured else ""
        vspipe_detail = "\n".join(vspipe_errors) if vspipe_errors else ""

        # Prioritize encoder error: when the encoder dies, the pipe breaks,
        # causing vspipe to fail with fwrite(). The encoder error is the root cause.
        if encoder_ret != 0:
            error_msg = format_command_error(encoder_ret, encoder_args, encoder_output)
            if vspipe_ret != 0 and vspipe_detail:
                error_msg += f"\n\nvspipe also failed ({vspipe_ret}):\n{vspipe_detail}"
            raise RuntimeError(error_msg)

        # vspipe-only failure: a script error, or a reader that stopped early
        # but exited 0, so vspipe's next write failed. The reader's last lines
        # show how far it got.
        tail = "\n".join(line for line in captured[-10:] if line)
        if tail:
            vspipe_detail += (
                f"\n\n{Path(encoder_args[0]).name} exited 0 before vspipe "
                + f"finished. Its last output:\n{tail}"
            )
        raise RuntimeError(format_command_error(vspipe_ret, vspipe_args, vspipe_detail))

    return "\n".join(captured)


def mux_and_cleanup(
    bitstream_path: Path,
    output_path: Path,
    vpy_path: Path,
    perform_mux: bool,
    mux_fn: Callable[..., None],
    mkvmerge_bin: str,
    cwd: Path | None,
    mux_handler: Callable[[str], bool] | None,
) -> Path:
    """Mux bitstream to MKV and cleanup temporary files.

    Args:
        bitstream_path: Path to raw bitstream (HEVC or H.264)
        output_path: Output MKV path
        vpy_path: VapourSynth script path to cleanup
        perform_mux: Whether to mux to MKV
        mux_fn: Function to perform muxing
        mkvmerge_bin: Path to mkvmerge binary
        cwd: Working directory
        mux_handler: Optional callback for mux progress

    Returns:
        Final output path (MKV if muxed, bitstream if not)
    """
    log = logging.getLogger(__name__)

    try:
        if perform_mux:
            log.info("Muxing bitstream -> MKV")
            mux_fn(
                bitstream_path=bitstream_path,
                output_path=output_path,
                mkvmerge_bin=mkvmerge_bin,
                cwd=cwd,
                line_handler=mux_handler,
            )
            return output_path
        else:
            return bitstream_path
    finally:
        if perform_mux and bitstream_path.exists():
            bitstream_path.unlink()
        if vpy_path.exists():
            vpy_path.unlink()
