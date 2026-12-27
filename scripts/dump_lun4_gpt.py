#!/usr/bin/env python3
"""Read-only LUN4 GPT extractor (and optional patcher) over rooted ADB.

Dynamically discovers the LUN4 whole-disk block device, sector size, disk
capacity, and primary/backup GPT geometry directly from a connected Android
device without hardcoding device node names (e.g. /dev/block/sde), LUN sizes,
or partition entry counts.

Optionally invokes gpt_tool helpers to emit verified patched/restored GPT
images (and fastboot_both images) from the extracted live table.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import gpt_tool  # noqa: E402

LUN4_PROBE_PARTITIONS: tuple[str, ...] = (
    "boot_a",
    "abl_a",
    "uefi_a",
    "vbmeta_b",
    "boot_b",
    "abl_b",
    "uefi_b",
    "vbmeta_a",
    "xbmeta_a",
)


@dataclass
class AdbDeviceInfo:
    serial: str
    disk_path: str
    disk_name: str
    sector_size: int
    disk_bytes: int
    disk_sectors: int
    probe_partition: str


class AdbError(RuntimeError):
    """Raised when an ADB command fails or returns unexpected output."""


def run_adb(
    serial: str | None,
    args: list[str],
    *,
    check: bool = True,
    capture_bytes: bool = False,
) -> subprocess.CompletedProcess[Any]:
    cmd = ["adb"]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not capture_bytes,
        check=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace") if capture_bytes else proc.stderr
        raise AdbError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{err.strip()}")
    return proc


def resolve_adb_serial(serial: str | None) -> str:
    if serial:
        proc = run_adb(serial, ["get-state"], check=False)
        state = proc.stdout.strip()
        if proc.returncode != 0 or state != "device":
            raise AdbError(f"ADB device '{serial}' is not online (state={state or 'unknown'}).")
        return serial

    proc = run_adb(None, ["devices"])
    online: list[str] = []
    for line in proc.stdout.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            online.append(parts[0])
    if not online:
        raise AdbError("No online ADB devices found.")
    if len(online) > 1:
        raise AdbError(
            f"Multiple ADB devices connected ({', '.join(online)}); pass --serial <id>."
        )
    return online[0]


def adb_shell(serial: str, script: str, *, use_su: bool = False, check: bool = True) -> str:
    cmd_str = f"su -c {shlex.quote(script)}" if use_su else script
    proc = run_adb(serial, ["shell", cmd_str], check=check)
    return proc.stdout.replace("\r\n", "\n")


def detect_root_mode(serial: str) -> bool:
    """Return True if we must wrap shell commands in `su -c`, False if already root."""
    out = adb_shell(serial, "id -u", use_su=False, check=False).strip()
    if out == "0":
        return False
    out_su = adb_shell(serial, "id -u", use_su=True, check=False).strip()
    if out_su == "0":
        return True
    raise AdbError(
        f"Root shell is required on device '{serial}' (shell uid={out or '?'}, su uid={out_su or '?'})."
    )


def strip_partition_suffix(block_path: str) -> str:
    """Map /dev/block/sde12 -> /dev/block/sde or /dev/block/mmcblk0p12 -> /dev/block/mmcblk0."""
    m = re.fullmatch(r"(/dev/block/(?:sd[a-z]+|vd[a-z]+))\d+", block_path)
    if m:
        return m.group(1)
    m = re.fullmatch(r"(/dev/block/(?:mmcblk|nvme\d+n)\d+)p\d+", block_path)
    if m:
        return m.group(1)
    raise AdbError(f"Cannot derive whole-disk path from partition node '{block_path}'.")


def discover_lun4_device(
    serial: str,
    use_su: bool,
    disk_override: str | None = None,
) -> AdbDeviceInfo:
    probe_name = "explicit"
    if disk_override:
        disk_path = disk_override.strip()
        if not disk_path.startswith("/dev/block/"):
            raise AdbError(f"Invalid --disk path '{disk_path}' (expected /dev/block/...).")
    else:
        resolved_disk: str | None = None
        for name in LUN4_PROBE_PARTITIONS:
            part_link = f"/dev/block/by-name/{name}"
            out = adb_shell(
                serial,
                f"if [ -e {shlex.quote(part_link)} ]; then readlink -f {shlex.quote(part_link)}; fi",
                use_su=use_su,
                check=False,
            ).strip()
            if out.startswith("/dev/block/"):
                resolved_disk = strip_partition_suffix(out)
                probe_name = name
                break
        if not resolved_disk:
            raise AdbError(
                "Could not locate LUN4 block device via /dev/block/by-name/*; pass --disk /dev/block/<dev>."
            )
        disk_path = resolved_disk

    disk_name = Path(disk_path).name
    geom_cmd = (
        f"test -b {shlex.quote(disk_path)} || exit 2; "
        f"ss=$(blockdev --getss {shlex.quote(disk_path)} 2>/dev/null || cat /sys/block/{disk_name}/queue/logical_block_size 2>/dev/null); "
        f"bytes=$(blockdev --getsize64 {shlex.quote(disk_path)} 2>/dev/null || true); "
        f"sz512=$(cat /sys/block/{disk_name}/size 2>/dev/null || true); "
        f'printf "ss=%s\\nbytes=%s\\nsz512=%s\\n" "$ss" "$bytes" "$sz512"'
    )
    out = adb_shell(serial, geom_cmd, use_su=use_su, check=True)
    kv: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    try:
        sector_size = int(kv.get("ss", "0"), 10)
    except ValueError as exc:
        raise AdbError(f"Invalid sector size output for {disk_path}: {kv!r}") from exc
    if sector_size not in (512, 4096):
        raise AdbError(f"Unsupported sector size {sector_size} on {disk_path} (expected 512 or 4096).")

    disk_bytes = 0
    if kv.get("bytes", "").isdigit():
        disk_bytes = int(kv["bytes"], 10)
    elif kv.get("sz512", "").isdigit():
        disk_bytes = int(kv["sz512"], 10) * 512

    if disk_bytes <= 0 or disk_bytes % sector_size != 0:
        raise AdbError(
            f"Invalid disk size {disk_bytes} bytes for sector_size={sector_size} on {disk_path}."
        )
    disk_sectors = disk_bytes // sector_size

    return AdbDeviceInfo(
        serial=serial,
        disk_path=disk_path,
        disk_name=disk_name,
        sector_size=sector_size,
        disk_bytes=disk_bytes,
        disk_sectors=disk_sectors,
        probe_partition=probe_name,
    )


def pull_block_range(
    serial: str,
    use_su: bool,
    block_path: str,
    *,
    bs: int,
    skip: int,
    count: int,
    local_dest: Path,
) -> bytes:
    """Read exact block range via `dd` -> temp file -> `adb pull`, then clean up temp file."""
    remote_tmp = f"/data/local/tmp/pabl_gpt_dump_{uuid.uuid4().hex[:12]}.bin"
    expected_bytes = bs * count
    dd_cmd = (
        f"dd if={shlex.quote(block_path)} of={shlex.quote(remote_tmp)} "
        f"bs={bs} skip={skip} count={count} 2>/dev/null && chmod 0644 {shlex.quote(remote_tmp)}"
    )
    try:
        adb_shell(serial, dd_cmd, use_su=use_su, check=True)
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        run_adb(serial, ["pull", remote_tmp, str(local_dest)], check=True)
        data = local_dest.read_bytes()
    finally:
        adb_shell(serial, f"rm -f {shlex.quote(remote_tmp)}", use_su=use_su, check=False)

    if len(data) != expected_bytes:
        raise AdbError(
            f"Short read from {block_path} (skip={skip}, count={count}, bs={bs}): "
            f"got {len(data)} bytes, expected {expected_bytes}."
        )
    return data


def _parse_gpt_header_fields(sector_data: bytes) -> dict[str, int]:
    if len(sector_data) < gpt_tool.GPT_HEADER_SIZE:
        raise AdbError("Truncated GPT header sector.")
    fields = gpt_tool.struct.unpack(
        gpt_tool.GPT_HEADER_FMT, sector_data[: gpt_tool.GPT_HEADER_SIZE]
    )
    sig = fields[0]
    if sig != gpt_tool.GPT_SIGNATURE:
        raise AdbError(f"Missing 'EFI PART' signature (got {sig!r}).")
    return {
        "revision": fields[1],
        "header_size": fields[2],
        "header_crc32": fields[3],
        "current_lba": fields[5],
        "backup_lba": fields[6],
        "first_usable_lba": fields[7],
        "last_usable_lba": fields[8],
        "part_entry_lba": fields[10],
        "num_part_entries": fields[11],
        "part_entry_size": fields[12],
        "part_array_crc32": fields[13],
    }


def extract_lun4_gpt(
    info: AdbDeviceInfo,
    use_su: bool,
    out_dir: Path,
) -> tuple[bytes, bytes, dict[str, Any]]:
    """Dynamically read and verify both primary and backup GPT from info.disk_path."""
    sec = info.sector_size
    out_dir.mkdir(parents=True, exist_ok=True)
    main_path = out_dir / "gpt_main4.bin"
    bak_path = out_dir / "gpt_backup4.bin"
    probe_tmp = out_dir / ".gpt_probe.tmp"

    try:
        # 1. Read LBA 0 (PMBR) + LBA 1 (primary GPT header)
        head2 = pull_block_range(
            info.serial, use_su, info.disk_path, bs=sec, skip=0, count=2, local_dest=probe_tmp
        )
        main_hdr = _parse_gpt_header_fields(head2[sec : sec * 2])
        if main_hdr["current_lba"] != 1:
            raise AdbError(f"Unexpected primary GPT current_lba={main_hdr['current_lba']} (expected 1).")
        if main_hdr["part_entry_lba"] != 2:
            raise AdbError(f"Unexpected primary GPT part_entry_lba={main_hdr['part_entry_lba']} (expected 2).")

        arr_bytes = main_hdr["num_part_entries"] * main_hdr["part_entry_size"]
        arr_sectors = (arr_bytes + sec - 1) // sec
        main_sectors = 2 + arr_sectors
        if main_sectors >= info.disk_sectors:
            raise AdbError(
                f"Primary GPT sector count {main_sectors} exceeds disk size {info.disk_sectors}."
            )

        # 2. Read full primary GPT (PMBR + header + partition entry array)
        main_raw = pull_block_range(
            info.serial,
            use_su,
            info.disk_path,
            bs=sec,
            skip=0,
            count=main_sectors,
            local_dest=main_path,
        )

        # 3. Locate backup GPT header dynamically (prefer main header backup_lba, cross-check disk tail)
        bak_hdr_lba = main_hdr["backup_lba"]
        warnings: list[str] = []
        if bak_hdr_lba != info.disk_sectors - 1:
            warnings.append(
                f"Primary GPT backup_lba={bak_hdr_lba} != disk_sectors-1 ({info.disk_sectors - 1})."
            )
        if bak_hdr_lba <= main_sectors or bak_hdr_lba >= info.disk_sectors:
            raise AdbError(
                f"Primary GPT backup_lba={bak_hdr_lba} is out of bounds for disk_sectors={info.disk_sectors}."
            )

        bak_hdr_raw = pull_block_range(
            info.serial,
            use_su,
            info.disk_path,
            bs=sec,
            skip=bak_hdr_lba,
            count=1,
            local_dest=probe_tmp,
        )
        bak_hdr = _parse_gpt_header_fields(bak_hdr_raw)
        bak_arr_lba = bak_hdr["part_entry_lba"]
        bak_arr_bytes = bak_hdr["num_part_entries"] * bak_hdr["part_entry_size"]
        bak_arr_sectors = (bak_arr_bytes + sec - 1) // sec
        if bak_arr_lba + bak_arr_sectors > bak_hdr_lba + 1:
            raise AdbError(
                f"Backup GPT array [{bak_arr_lba}, +{bak_arr_sectors}] overlaps/exceeds header LBA {bak_hdr_lba}."
            )
        bak_sectors = (bak_hdr_lba - bak_arr_lba) + 1

        # 4. Read full backup GPT (partition entry array + trailing padding + backup header)
        bak_raw = pull_block_range(
            info.serial,
            use_su,
            info.disk_path,
            bs=sec,
            skip=bak_arr_lba,
            count=bak_sectors,
            local_dest=bak_path,
        )
    finally:
        if probe_tmp.exists():
            probe_tmp.unlink()

    main_gpt = gpt_tool.parse_gpt_bytes(main_raw)
    bak_gpt = gpt_tool.parse_gpt_bytes(bak_raw)
    ver_main = gpt_tool.verify_gpt(main_gpt)
    ver_bak = gpt_tool.verify_gpt(bak_gpt)
    arrays_match = main_gpt.pack_entries() == bak_gpt.pack_entries()
    if not arrays_match:
        warnings.append("Primary and backup partition entry arrays differ.")

    warnings.extend(w for w in ver_main["warnings"] if w not in warnings)
    warnings.extend(w for w in ver_bak["warnings"] if w not in warnings)

    meta: dict[str, Any] = {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "serial": info.serial,
        "disk_path": info.disk_path,
        "probe_partition": info.probe_partition,
        "sector_size": info.sector_size,
        "disk_bytes": info.disk_bytes,
        "disk_sectors": info.disk_sectors,
        "disk_guid": gpt_tool.format_guid_le(main_gpt.disk_guid),
        "layout": ver_main["layout"],
        "active_slot": ver_main["active_slot"],
        "active_slot_source": ver_main["active_slot_source"],
        "part_count": ver_main["part_count"],
        "num_part_entries": main_gpt.num_part_entries,
        "part_entry_size": main_gpt.part_entry_size,
        "first_usable_lba": main_gpt.first_usable_lba,
        "last_usable_lba": main_gpt.last_usable_lba,
        "backup_lba": main_gpt.backup_lba,
        "backup_part_entry_lba": bak_gpt.part_entry_lba,
        "primary_sectors": len(main_raw) // sec,
        "backup_sectors": len(bak_raw) // sec,
        "primary_bytes": len(main_raw),
        "backup_bytes": len(bak_raw),
        "primary_sha256": gpt_tool.sha256_bytes(main_raw),
        "backup_sha256": gpt_tool.sha256_bytes(bak_raw),
        "primary_header_crc32": f"0x{main_gpt.header_crc32:08x}",
        "backup_header_crc32": f"0x{bak_gpt.header_crc32:08x}",
        "part_array_crc32": f"0x{main_gpt.part_array_crc32:08x}",
        "arrays_match": arrays_match,
        "verify_primary_ok": ver_main["ok"],
        "verify_backup_ok": ver_bak["ok"],
        "errors": list(dict.fromkeys(ver_main["errors"] + [f"backup: {e}" for e in ver_bak["errors"]])),
        "warnings": warnings,
    }

    meta_path = out_dir / "gpt_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    return main_raw, bak_raw, meta


def apply_optional_patch(
    main_raw: bytes,
    out_dir: Path,
    mode: str,
    slot_opt: str,
    *,
    fastboot_both: bool,
) -> list[Path]:
    base_gpt = gpt_tool.parse_gpt_bytes(main_raw)
    slots = ["a", "b"] if slot_opt == "both" else [slot_opt]
    written: list[Path] = []

    for s in slots:
        work = base_gpt.clone()
        if s in ("a", "b"):
            gpt_tool.switch_active_slot(work, s)

        if mode == "noavb-rename":
            gpt_tool.apply_noavb_rename(work)
            expect_layout = "noavb-rename"
            prefix = "NoAvb_GPT"
        elif mode == "restore":
            gpt_tool.apply_noavb_restore(work)
            expect_layout = "stock"
            prefix = "Stock_GPT"
        else:
            raise ValueError(f"Unsupported patch mode: {mode}")

        work.recompute_crcs()
        main_bytes = work.serialize()
        check_main = gpt_tool.parse_gpt_bytes(main_bytes)
        expect_slot = s if s in ("a", "b") else "any"
        ver_main = gpt_tool.verify_gpt(check_main, expect_layout=expect_layout, expect_slot=expect_slot)
        if not ver_main["ok"]:
            raise RuntimeError(f"Patched primary GPT failed verification: {ver_main['errors']}")

        bak_gpt = check_main.build_backup_image()
        bak_bytes = bak_gpt.serialize()
        ver_bak = gpt_tool.verify_gpt(
            gpt_tool.parse_gpt_bytes(bak_bytes), expect_layout=expect_layout, expect_slot=expect_slot
        )
        if not ver_bak["ok"]:
            raise RuntimeError(f"Patched backup GPT failed verification: {ver_bak['errors']}")

        tag = s.upper() if s in ("a", "b") else "KEEP"
        m_out = out_dir / f"{prefix}_main4_{tag}.bin"
        b_out = out_dir / f"{prefix}_backup4_{tag}.bin"
        m_out.write_bytes(main_bytes)
        b_out.write_bytes(bak_bytes)
        written.extend([m_out, b_out])
        print(
            f"Wrote {m_out.name} (layout={ver_main['layout']}, active_slot={ver_main['active_slot']}, "
            f"sha256={gpt_tool.sha256_bytes(main_bytes)[:16]}...)"
        )
        print(
            f"Wrote {b_out.name} (kind=backup, current_lba={bak_gpt.current_lba}, "
            f"sha256={gpt_tool.sha256_bytes(bak_bytes)[:16]}...)"
        )

        if fastboot_both:
            fb_bytes = gpt_tool.build_fastboot_both_bytes(check_main)
            fb_pair = gpt_tool.parse_gpt_both_bytes(fb_bytes)
            if fb_pair is None:
                raise RuntimeError("Failed to parse generated fastboot_both image.")
            fb_ver = gpt_tool.verify_gpt_both(
                fb_pair[0], fb_pair[1], expect_layout=expect_layout, expect_slot=expect_slot
            )
            if not fb_ver["ok"]:
                raise RuntimeError(f"Patched fastboot_both failed verification: {fb_ver['errors']}")
            fb_name = (
                f"Fastboot_GPT_both4_{tag}.bin"
                if s in ("a", "b")
                else f"{prefix}_fastboot_both4_KEEP.bin"
            )
            fb_out = out_dir / fb_name
            fb_out.write_bytes(fb_bytes)
            written.append(fb_out)
            print(
                f"Wrote {fb_out.name} (kind=fastboot-both, size={len(fb_bytes)}B, "
                f"sha256={gpt_tool.sha256_bytes(fb_bytes)[:16]}...)"
            )

    return written


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only LUN4 primary/backup GPT extractor (with optional patch/restore) over rooted ADB."
    )
    parser.add_argument("-s", "--serial", default=None, help="ADB device serial (optional if only one device connected)")
    parser.add_argument(
        "--disk",
        default=None,
        help="Optional explicit whole-disk path (e.g. /dev/block/sde); auto-detected via by-name by default",
    )
    parser.add_argument(
        "-o",
        "--out-dir",
        required=True,
        help="Output directory for gpt_main4.bin, gpt_backup4.bin, gpt_meta.json (and optional patched images)",
    )
    parser.add_argument(
        "--patch",
        choices=("none", "noavb-rename", "restore"),
        default="none",
        help="Optionally generate patched/restored GPT images alongside the raw dump (default: none)",
    )
    parser.add_argument(
        "--slot",
        choices=("keep", "a", "b", "both"),
        default="keep",
        help="Target active slot when --patch is enabled (default: keep)",
    )
    parser.add_argument(
        "--fastboot-both",
        action="store_true",
        help="Also emit compacted Fastboot_GPT_both4 images when --patch is enabled",
    )
    parser.add_argument("--json", action="store_true", help="Print extracted metadata JSON to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out_dir = Path(args.out_dir)

    try:
        serial = resolve_adb_serial(args.serial)
        use_su = detect_root_mode(serial)
        dev = discover_lun4_device(serial, use_su, disk_override=args.disk)
        main_raw, _bak_raw, meta = extract_lun4_gpt(dev, use_su, out_dir)
    except AdbError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(meta, indent=2))
    else:
        print(
            f"Extracted LUN4 GPT from {dev.serial}:{dev.disk_path} "
            f"(probe={dev.probe_partition}, sector={dev.sector_size}B, "
            f"disk_sectors={dev.disk_sectors}, {dev.disk_bytes // (1024 * 1024)} MiB)"
        )
        print(
            f"Layout={meta['layout']} | active_slot={meta['active_slot']} ({meta['active_slot_source']}) | "
            f"parts={meta['part_count']}/{meta['num_part_entries']}"
        )
        print(
            f"Primary: {out_dir / 'gpt_main4.bin'} ({meta['primary_bytes']}B, "
            f"ok={meta['verify_primary_ok']}, sha256={meta['primary_sha256'][:16]}...)"
        )
        print(
            f"Backup:  {out_dir / 'gpt_backup4.bin'} ({meta['backup_bytes']}B, "
            f"lba={meta['backup_lba']}, ok={meta['verify_backup_ok']}, sha256={meta['backup_sha256'][:16]}...)"
        )
        print(f"Meta:    {out_dir / 'gpt_meta.json'} | arrays_match={meta['arrays_match']}")
        for w in meta["warnings"]:
            print(f"WARN: {w}")
        for e in meta["errors"]:
            print(f"ERROR: {e}")

    if not meta["verify_primary_ok"] or not meta["verify_backup_ok"] or not meta["arrays_match"]:
        print("ERROR: Extracted GPT failed integrity checks; aborting optional patch.", file=sys.stderr)
        return 2

    if args.patch != "none":
        apply_optional_patch(
            main_raw,
            out_dir,
            args.patch,
            args.slot,
            fastboot_both=args.fastboot_both,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
