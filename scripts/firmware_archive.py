#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PABL-FB-NonCommercial
"""Fast selective image extractor for compressed Qualcomm/Xiaomi firmware archives.

Extracts only the lightweight partition images required for PABL-FB DXE patching
or new-device adaptation (e.g. uefi.elf, vendor_boot.img, xbl_config.elf,
init_boot.img, dtbo.img, gpt_both4.bin, rawprogram4.xml) from multi-gigabyte
.tgz / .tar.gz / .tar.zst / .tar.xz / .tar / .zip packages without unpacking
super.img or full ROM directories to disk.

Fast path:
- Invokes system `tar` (`bsdtar` on Windows/macOS with `-q`, or GNU `tar` on
  Linux/WSL2 with `--wildcards --occurrence=1`) so decompression terminates
  immediately as soon as the requested files before `super.img` are read.
- Falls back automatically to pure-Python streaming `tarfile` (`mode="r|*"`) or
  central-directory `zipfile` random access when system `tar` is unavailable.
"""

from __future__ import annotations

import argparse
import fnmatch
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Sequence

TAR_SUFFIXES = (
    ".tgz",
    ".tar.gz",
    ".tar.zst",
    ".tar.xz",
    ".tar.bz2",
    ".tar",
)
ARCHIVE_SUFFIXES = TAR_SUFFIXES + (".zip",)
SMALL_TAR_DIRECT_STREAM_BYTES = 64 * 1024 * 1024

PRESET_DXE: tuple[str, ...] = (
    "uefi.elf",
    "vendor_boot.img",
)

PRESET_ADAPTATION: tuple[str, ...] = (
    "uefi.elf",
    "xbl_config.elf",
    "boot.img",
    "init_boot.img",
    "vendor_boot.img",
    "dtbo.img",
    "vbmeta.img",
    "vbmeta_system.img",
    "gpt_main4.bin",
    "gpt_both4.bin",
    "gpt_backup4.bin",
    "rawprogram0.xml",
    "rawprogram1.xml",
    "rawprogram2.xml",
    "rawprogram3.xml",
    "rawprogram4.xml",
    "rawprogram5.xml",
    "patch4.xml",
)

PRESETS: dict[str, tuple[tuple[str, ...], bool]] = {
    "dxe": (PRESET_DXE, False),
    "adaptation": (PRESET_ADAPTATION, True),
}


def is_tar_archive_path(path: Path) -> bool:
    name_l = path.name.lower()
    return any(name_l.endswith(sfx) for sfx in TAR_SUFFIXES)


def is_archive_path(path: Path) -> bool:
    name_l = path.name.lower()
    return any(name_l.endswith(sfx) for sfx in ARCHIVE_SUFFIXES)


def detect_system_tar_flavor() -> str | None:
    tar_bin = shutil.which("tar")
    if not tar_bin:
        return None
    try:
        proc = subprocess.run(
            [tar_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return None
    banner = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
    if "bsdtar" in banner:
        return "bsdtar"
    if "gnu tar" in banner:
        return "gnutar"
    return None


def format_tar_oneliners(
    archive_path: str,
    filenames: Sequence[str],
    out_dir: str = "extracted_rom_min",
    strip_components: int = 2,
    early_exit: bool = True,
) -> dict[str, str]:
    """Return copy-pasteable Windows bsdtar and Linux/WSL2 GNU tar one-liners."""
    is_gzip = archive_path.lower().endswith((".tgz", ".tar.gz"))
    tar_flag = "-xzf" if is_gzip else "-xf"
    strip_arg = f" --strip-components={strip_components}" if strip_components > 0 else ""

    ps_patterns = " ".join(f'"*/images/{name}"' for name in filenames)
    sh_patterns = " ".join(f"'*/images/{name}'" for name in filenames)

    bsd_fast = " -q" if early_exit else ""
    gnu_fast = " --occurrence=1" if early_exit else ""

    return {
        "windows_bsdtar": (
            f'New-Item -ItemType Directory -Force "{out_dir}" | Out-Null; '
            f'tar {tar_flag} "{archive_path}" -C "{out_dir}"{strip_arg}{bsd_fast} {ps_patterns}'
        ),
        "linux_gnutar": (
            f'mkdir -p "{out_dir}" && '
            f'tar {tar_flag} "{archive_path}" -C "{out_dir}"{strip_arg} '
            f"--wildcards{gnu_fast} {sh_patterns}"
        ),
    }


def _collect_staged_matches(
    staging_dir: Path,
    wanted_lower: dict[str, str],
) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for item in sorted(staging_dir.rglob("*")):
        if not item.is_file():
            continue
        canon = wanted_lower.get(item.name.lower())
        if canon and canon not in found:
            found[canon] = item
    return found


def _extract_tar_with_system_tar(
    archive: Path,
    staging_dir: Path,
    filenames: Sequence[str],
    *,
    flavor: str,
    allow_missing: bool,
) -> dict[str, Path] | None:
    patterns = [f"*/{name}" for name in filenames]
    cmd = ["tar", "-xf", str(archive), "-C", str(staging_dir)]
    if flavor == "bsdtar":
        if not allow_missing:
            cmd.append("-q")
    elif flavor == "gnutar":
        cmd.append("--wildcards")
        if not allow_missing:
            cmd.append("--occurrence=1")
    else:
        return None
    cmd.extend(patterns)

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    wanted_lower = {name.lower(): name for name in filenames}
    found = _collect_staged_matches(staging_dir, wanted_lower)

    if not allow_missing:
        if proc.returncode != 0 or len(found) < len(wanted_lower):
            return None
    elif not found:
        return None
    return found


def _tar_stream_mode(archive: Path) -> str:
    name_l = archive.name.lower()
    if name_l.endswith((".tgz", ".tar.gz")):
        return "r|gz"
    if name_l.endswith(".tar.bz2"):
        return "r|bz2"
    if name_l.endswith(".tar.xz"):
        return "r|xz"
    return "r|*"


def _extract_tar_with_python_stream(
    archive: Path,
    staging_dir: Path,
    filenames: Sequence[str],
    *,
    allow_missing: bool,
) -> dict[str, Path]:
    wanted_lower = {name.lower(): name for name in filenames}
    found: dict[str, Path] = {}
    with tarfile.open(archive, mode=_tar_stream_mode(archive)) as tf:
        for member in tf:
            if not member.isfile():
                continue
            base_l = PurePosixPath(member.name).name.lower()
            canon = wanted_lower.get(base_l)
            if canon and canon not in found:
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                rel_parts = [
                    p for p in PurePosixPath(member.name).parts if p not in ("", ".", "..")
                ]
                dest = staging_dir.joinpath(*rel_parts) if rel_parts else (staging_dir / canon)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as out_f:
                    shutil.copyfileobj(fobj, out_f, length=1024 * 1024)
                found[canon] = dest
                if not allow_missing and len(found) >= len(wanted_lower):
                    break
    return found


def _extract_zip_selected(
    archive: Path,
    staging_dir: Path,
    filenames: Sequence[str],
) -> dict[str, Path]:
    wanted_lower = {name.lower(): name for name in filenames}
    found: dict[str, Path] = {}
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            base_l = PurePosixPath(info.filename).name.lower()
            canon = wanted_lower.get(base_l)
            if canon and canon not in found:
                rel_parts = [
                    p for p in PurePosixPath(info.filename).parts if p not in ("", ".", "..")
                ]
                dest = staging_dir.joinpath(*rel_parts) if rel_parts else (staging_dir / canon)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_f, dest.open("wb") as out_f:
                    shutil.copyfileobj(src_f, out_f, length=1024 * 1024)
                found[canon] = dest
                if len(found) >= len(wanted_lower):
                    break
    return found


def extract_selected_files(
    source: Path,
    out_dir: Path,
    filenames: Sequence[str],
    *,
    allow_missing: bool = False,
    flatten: bool = True,
) -> dict[str, Path]:
    """Selectively extract named files from a firmware archive or directory into out_dir."""
    if not filenames:
        raise ValueError("filenames must not be empty")
    if not source.exists():
        raise FileNotFoundError(f"Firmware source does not exist: {source}")

    unique_names = list(dict.fromkeys(filenames))
    out_dir.mkdir(parents=True, exist_ok=True)

    if source.is_dir():
        search_dirs = [source]
        if (source / "images").is_dir():
            search_dirs.insert(0, source / "images")
        copied: dict[str, Path] = {}
        for name in unique_names:
            matched: Path | None = None
            for sdir in search_dirs:
                cand = sdir / name
                if cand.is_file():
                    matched = cand
                    break
            if matched is None:
                if allow_missing:
                    continue
                raise FileNotFoundError(f"Required firmware file '{name}' not found under {source}")
            dest = out_dir / matched.name
            if matched.resolve() != dest.resolve():
                shutil.copy2(matched, dest)
            copied[name] = dest
        return copied

    with tempfile.TemporaryDirectory(prefix="pabl_fw_extract_") as tmp_str:
        staging = Path(tmp_str)
        found: dict[str, Path] | None = None

        if source.name.lower().endswith(".zip"):
            found = _extract_zip_selected(source, staging, unique_names)
        elif is_tar_archive_path(source):
            flavor = (
                detect_system_tar_flavor()
                if source.stat().st_size > SMALL_TAR_DIRECT_STREAM_BYTES
                else None
            )
            if flavor is not None:
                found = _extract_tar_with_system_tar(
                    source,
                    staging,
                    unique_names,
                    flavor=flavor,
                    allow_missing=allow_missing,
                )
            if found is None:
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True, exist_ok=True)
                found = _extract_tar_with_python_stream(
                    source,
                    staging,
                    unique_names,
                    allow_missing=allow_missing,
                )
        else:
            raise ValueError(
                f"Unsupported firmware archive format: {source} "
                f"(expected directory or {', '.join(ARCHIVE_SUFFIXES)})"
            )

        missing = [n for n in unique_names if n not in found]
        if missing and not allow_missing:
            raise FileNotFoundError(
                f"Missing required firmware image(s) {missing} inside archive {source}"
            )
        if not found:
            raise FileNotFoundError(
                f"None of the requested firmware files {unique_names} were found in {source}"
            )

        final_paths: dict[str, Path] = {}
        for canon_name, staged_path in found.items():
            if flatten:
                dest = out_dir / canon_name
            else:
                rel = staged_path.relative_to(staging)
                dest = out_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged_path), str(dest))
            final_paths[canon_name] = dest
        return final_paths


def load_firmware_blobs(
    source: Path,
    required_files: Sequence[str],
    optional_files: Sequence[str] = (),
) -> dict[str, bytes]:
    """Load required (and optional) firmware images into memory without unpacking super.img."""
    if not source.exists():
        raise FileNotFoundError(f"Firmware source does not exist: {source}")

    if source.is_dir():
        img_dir = (source / "images") if (source / "images").is_dir() else source
        blobs: dict[str, bytes] = {}
        for name in required_files:
            cand = img_dir / name
            if not cand.is_file() and (source / name).is_file():
                cand = source / name
            if not cand.is_file():
                raise FileNotFoundError(
                    f"Could not find '{name}' under {source} or {source / 'images'}"
                )
            blobs[name] = cand.read_bytes()
        for name in optional_files:
            cand = img_dir / name
            if not cand.is_file() and (source / name).is_file():
                cand = source / name
            if cand.is_file():
                blobs[name] = cand.read_bytes()
        return blobs

    with tempfile.TemporaryDirectory(prefix="pabl_fw_blobs_") as tmp_str:
        tmp_dir = Path(tmp_str)
        all_names = list(dict.fromkeys([*required_files, *optional_files]))
        extracted = extract_selected_files(
            source,
            tmp_dir,
            all_names,
            allow_missing=bool(optional_files),
            flatten=True,
        )
        missing_req = [n for n in required_files if n not in extracted]
        if missing_req:
            raise FileNotFoundError(
                f"Missing required firmware image(s) {missing_req} inside archive {source}"
            )
        return {name: path.read_bytes() for name, path in extracted.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive",
        required=True,
        help="Path to stock Fastboot ROM archive (.tgz / .tar.gz / .tar.zst / .tar.xz / .tar / .zip) or folder",
    )
    parser.add_argument(
        "--out-dir",
        default="",
        help="Destination directory for selectively extracted images (required unless --print-cmd is set)",
    )
    parser.add_argument(
        "--preset",
        choices=sorted(PRESETS.keys()),
        default="dxe",
        help="File set preset: 'dxe' (uefi.elf + vendor_boot.img, fast early-exit) or 'adaptation' (all porting images/XMLs, skipping super.img)",
    )
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Explicit list of image filenames to extract (overrides --preset)",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Do not fail if some requested filenames are absent from the archive",
    )
    parser.add_argument(
        "--keep-dirs",
        action="store_true",
        help="Preserve archive subdirectory hierarchy instead of flattening into --out-dir",
    )
    parser.add_argument(
        "--print-cmd",
        action="store_true",
        help="Print equivalent native Windows bsdtar and Linux/WSL2 GNU tar one-liner commands and exit",
    )
    args = parser.parse_args(argv)

    if args.files:
        target_files = tuple(args.files)
        allow_missing = bool(args.allow_missing)
    else:
        preset_files, preset_allow_missing = PRESETS[args.preset]
        target_files = preset_files
        allow_missing = bool(args.allow_missing or preset_allow_missing)

    if args.print_cmd:
        out_hint = args.out_dir.strip() or "extracted_rom_min"
        cmds = format_tar_oneliners(
            args.archive,
            target_files,
            out_dir=out_hint,
            strip_components=0 if args.keep_dirs else 2,
            early_exit=not allow_missing,
        )
        print("# Windows PowerShell (System32 bsdtar):")
        print(cmds["windows_bsdtar"])
        print("\n# Linux / WSL2 (GNU tar):")
        print(cmds["linux_gnutar"])
        return 0

    if not args.out_dir.strip():
        print("[firmware_archive] ERROR: --out-dir is required unless --print-cmd is set", file=sys.stderr)
        return 1

    t0 = time.perf_counter()
    try:
        extracted = extract_selected_files(
            Path(args.archive),
            Path(args.out_dir),
            target_files,
            allow_missing=allow_missing,
            flatten=not args.keep_dirs,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"[firmware_archive] ERROR: {exc}", file=sys.stderr)
        return 1

    elapsed = time.perf_counter() - t0
    total_bytes = sum(p.stat().st_size for p in extracted.values())
    print(
        f"[firmware_archive] Extracted {len(extracted)} file(s) "
        f"({total_bytes / (1024 * 1024):.2f} MiB) in {elapsed:.2f}s -> {args.out_dir}"
    )
    for name, path in extracted.items():
        print(f"  - {name}: {path} ({path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
