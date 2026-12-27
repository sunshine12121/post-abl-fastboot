#!/usr/bin/env python3
"""Safe one-click Android direct-flash scaffold for PABL-FB over rooted ADB.

DRY-RUN BY DEFAULT. Requires the user to supply:
  - --uefi <pabl_uefi_v4.img>   (BootImg v4 UEFI image)
  - --boot <matching_boot.img>  (compatible boot image)
  - --abl  <usable_abl.elf>     (verified usable ABL image)
and optionally:
  - --xbl <xbl.elf> / --xbl-config <xbl_config.elf>

Actual writes to device partitions and LUN4 GPT are strictly gated behind
BOTH --apply AND --confirm-serial <SERIAL>.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import struct
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dump_lun4_gpt as dlg  # noqa: E402
import gpt_tool  # noqa: E402

ANDROID_BOOT_MAGIC = b"ANDROID!"
ELF_MAGIC = b"\x7fELF"


@dataclass
class PartitionTarget:
    role: str
    part_name: str
    image_path: Path
    image_size: int
    image_sha256: str
    block_path: str
    part_bytes: int


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def validate_local_image(path: Path, role: str, expected_kind: str, allow_raw: bool) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"Missing {role} image: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"Empty {role} image: {path}")
    with path.open("rb") as f:
        head = f.read(64)

    info: dict[str, Any] = {
        "path": str(path),
        "role": role,
        "size": size,
        "sha256": sha256_file(path),
        "format": "raw",
    }
    if expected_kind == "bootimg":
        if head[:8] == ANDROID_BOOT_MAGIC:
            hdr_ver = struct.unpack_from("<I", head, 40)[0] if len(head) >= 44 else -1
            info["format"] = f"android_bootimg_v{hdr_ver}"
            if role == "uefi" and hdr_ver != 4 and not allow_raw:
                raise ValueError(
                    f"{role} image {path} is BootImg v{hdr_ver}, expected v4 (pass --allow-raw-images to override)."
                )
        elif not allow_raw:
            raise ValueError(
                f"{role} image {path} does not start with ANDROID! magic (pass --allow-raw-images to override)."
            )
    elif expected_kind == "elf":
        if head[:4] == ELF_MAGIC:
            info["format"] = "elf"
        elif not allow_raw:
            raise ValueError(
                f"{role} image {path} does not start with ELF magic (pass --allow-raw-images to override)."
            )
    return info


def resolve_partition_block(serial: str, use_su: bool, part_name: str) -> tuple[str, int]:
    link = f"/dev/block/by-name/{part_name}"
    cmd = (
        f"p=$(readlink -f {shlex.quote(link)} 2>/dev/null) || exit 2; "
        f"test -b \"$p\" || exit 3; "
        f"sz=$(blockdev --getsize64 \"$p\" 2>/dev/null) || exit 4; "
        f'printf "%s\\n%s\\n" "$p" "$sz"'
    )
    out = dlg.adb_shell(serial, cmd, use_su=use_su, check=False).strip().splitlines()
    if len(out) < 2 or not out[0].startswith("/dev/block/") or not out[1].isdigit():
        raise dlg.AdbError(f"Could not resolve block device or size for partition '{part_name}'.")
    return out[0], int(out[1], 10)


def readback_sha256(serial: str, use_su: bool, block_path: str, byte_count: int, *, bs: int = 4096) -> str:
    if byte_count % bs == 0:
        cmd = (
            f"dd if={shlex.quote(block_path)} bs={bs} count={byte_count // bs} 2>/dev/null "
            f"| sha256sum | cut -d' ' -f1"
        )
    else:
        cmd = (
            f"head -c {byte_count} {shlex.quote(block_path)} 2>/dev/null "
            f"| sha256sum | cut -d' ' -f1"
        )
    out = dlg.adb_shell(serial, cmd, use_su=use_su, check=True).strip()
    if len(out) != 64:
        raise dlg.AdbError(f"Unexpected sha256sum output for {block_path}: {out!r}")
    return out.lower()


def write_block_file_verified(
    serial: str,
    use_su: bool,
    local_file: Path,
    block_path: str,
    *,
    bs: int = 4096,
    seek_sectors: int = 0,
    expected_sha256: str,
) -> None:
    remote_tmp = f"/data/local/tmp/pabl_flash_{uuid.uuid4().hex[:12]}.bin"
    size = local_file.stat().st_size
    try:
        dlg.run_adb(serial, ["push", str(local_file), remote_tmp], check=True)
        dd_cmd = (
            f"dd if={shlex.quote(remote_tmp)} of={shlex.quote(block_path)} "
            f"bs={bs} seek={seek_sectors} conv=fsync 2>/dev/null && sync"
        )
        dlg.adb_shell(serial, dd_cmd, use_su=use_su, check=True)
    finally:
        dlg.adb_shell(serial, f"rm -f {shlex.quote(remote_tmp)}", use_su=use_su, check=False)

    if seek_sectors == 0:
        got = readback_sha256(serial, use_su, block_path, size, bs=bs)
    else:
        if size % bs != 0:
            raise dlg.AdbError(f"Unaligned write size {size} for bs={bs} at seek={seek_sectors}.")
        cmd = (
            f"dd if={shlex.quote(block_path)} bs={bs} skip={seek_sectors} count={size // bs} 2>/dev/null "
            f"| sha256sum | cut -d' ' -f1"
        )
        got = dlg.adb_shell(serial, cmd, use_su=use_su, check=True).strip().lower()

    if got != expected_sha256.lower():
        raise dlg.AdbError(
            f"Readback SHA256 mismatch on {block_path} (seek={seek_sectors}): "
            f"got {got}, expected {expected_sha256}."
        )


def backup_partition(
    serial: str,
    use_su: bool,
    part_name: str,
    block_path: str,
    part_bytes: int,
    backup_dir: Path,
) -> dict[str, Any]:
    dest = backup_dir / f"{part_name}.bin"
    remote_tmp = f"/data/local/tmp/pabl_bak_{part_name}_{uuid.uuid4().hex[:8]}.bin"
    cmd = (
        f"dd if={shlex.quote(block_path)} of={shlex.quote(remote_tmp)} bs=4096 2>/dev/null "
        f"&& chmod 0644 {shlex.quote(remote_tmp)}"
    )
    try:
        dlg.adb_shell(serial, cmd, use_su=use_su, check=True)
        dlg.run_adb(serial, ["pull", remote_tmp, str(dest)], check=True)
    finally:
        dlg.adb_shell(serial, f"rm -f {shlex.quote(remote_tmp)}", use_su=use_su, check=False)

    actual = dest.stat().st_size
    if actual != part_bytes:
        raise dlg.AdbError(
            f"Backup size mismatch for {part_name}: pulled {actual} bytes, partition is {part_bytes} bytes."
        )
    return {
        "part_name": part_name,
        "block_path": block_path,
        "file": str(dest),
        "bytes": actual,
        "sha256": sha256_file(dest),
    }


def build_target_gpt(
    main_raw: bytes,
    gpt_mode: str,
    target_slot: str,
    live_slot: str,
) -> tuple[bytes, bytes, dict[str, Any]]:
    work = gpt_tool.parse_gpt_bytes(main_raw)
    if target_slot != live_slot:
        gpt_tool.switch_active_slot(work, target_slot)

    if gpt_mode == "noavb-rename":
        renamed = gpt_tool.apply_noavb_rename(work)
        expect_layout = "noavb-rename"
    elif gpt_mode == "restore":
        renamed = gpt_tool.apply_noavb_restore(work)
        expect_layout = "stock"
    elif gpt_mode == "keep":
        renamed = []
        expect_layout = "any"
    else:
        raise ValueError(f"Unsupported --gpt-mode '{gpt_mode}'.")

    work.recompute_crcs()
    out_main = work.serialize()
    parsed_main = gpt_tool.parse_gpt_bytes(out_main)
    ver_main = gpt_tool.verify_gpt(parsed_main, expect_layout=expect_layout, expect_slot=target_slot)
    if not ver_main["ok"]:
        raise RuntimeError(f"Target primary GPT verification failed: {ver_main['errors']}")

    bak_gpt = parsed_main.build_backup_image()
    out_bak = bak_gpt.serialize()
    ver_bak = gpt_tool.verify_gpt(
        gpt_tool.parse_gpt_bytes(out_bak), expect_layout=expect_layout, expect_slot=target_slot
    )
    if not ver_bak["ok"]:
        raise RuntimeError(f"Target backup GPT verification failed: {ver_bak['errors']}")

    info = {
        "gpt_mode": gpt_mode,
        "layout": ver_main["layout"],
        "active_slot": ver_main["active_slot"],
        "renamed": renamed,
        "primary_sha256": gpt_tool.sha256_bytes(out_main),
        "backup_sha256": gpt_tool.sha256_bytes(out_bak),
        "backup_part_entry_lba": bak_gpt.part_entry_lba,
        "backup_header_lba": bak_gpt.current_lba,
        "changed": out_main != main_raw,
    }
    return out_main, out_bak, info


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safe Android direct-flash scaffold for PABL-FB over rooted ADB "
            "(dry-run by default; requires --apply --confirm-serial <SERIAL> to write)."
        )
    )
    parser.add_argument("-s", "--serial", default=None, help="ADB device serial (optional if only one device connected)")
    parser.add_argument("--disk", default=None, help="Optional explicit LUN4 whole-disk path (e.g. /dev/block/sde)")
    parser.add_argument("--uefi", required=True, help="Path to PABL-FB UEFI image (BootImg v4)")
    parser.add_argument("--boot", required=True, help="Path to matching boot image")
    parser.add_argument("--abl", required=True, help="Path to verified usable ABL image")
    parser.add_argument("--xbl", default=None, help="Optional path to verified XBL image")
    parser.add_argument("--xbl-config", default=None, help="Optional path to verified xbl_config image")
    parser.add_argument(
        "--slot",
        choices=("keep", "a", "b"),
        default="keep",
        help="Target slot to flash (default: keep current active slot)",
    )
    parser.add_argument(
        "--gpt-mode",
        choices=("noavb-rename", "restore", "keep"),
        default="noavb-rename",
        help="LUN4 GPT transformation to apply (default: noavb-rename)",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="Directory to store read-only GPT dump and pre-flash backups (default: ./pabl_android_backup_<timestamp>)",
    )
    parser.add_argument(
        "--allow-raw-images",
        action="store_true",
        help="Bypass BootImg/ELF magic checks (use only for testing or special raw images)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write partitions and LUN4 GPT (requires --confirm-serial)",
    )
    parser.add_argument(
        "--confirm-serial",
        default=None,
        help="Must match the resolved ADB device serial when --apply is specified",
    )
    parser.add_argument("--json", action="store_true", help="Emit flash plan JSON to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = Path(args.backup_dir) if args.backup_dir else Path(f"pabl_android_backup_{ts}")

    # 1. Validate local input images before connecting to device
    try:
        local_imgs: list[tuple[str, dict[str, Any]]] = [
            ("uefi", validate_local_image(Path(args.uefi), "uefi", "bootimg", args.allow_raw_images)),
            ("boot", validate_local_image(Path(args.boot), "boot", "bootimg", args.allow_raw_images)),
            ("abl", validate_local_image(Path(args.abl), "abl", "elf", args.allow_raw_images)),
        ]
        if args.xbl:
            local_imgs.append(
                ("xbl", validate_local_image(Path(args.xbl), "xbl", "elf", args.allow_raw_images))
            )
        if args.xbl_config:
            local_imgs.append(
                (
                    "xbl_config",
                    validate_local_image(Path(args.xbl_config), "xbl_config", "elf", args.allow_raw_images),
                )
            )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # 2. Connect, verify root, and read live LUN4 GPT (read-only)
    try:
        serial = dlg.resolve_adb_serial(args.serial)
        use_su = dlg.detect_root_mode(serial)
        dev = dlg.discover_lun4_device(serial, use_su, disk_override=args.disk)
        gpt_dir = backup_dir / "gpt_live"
        main_raw, _bak_raw, meta = dlg.extract_lun4_gpt(dev, use_su, gpt_dir)
    except dlg.AdbError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if not meta["verify_primary_ok"] or not meta["verify_backup_ok"] or not meta["arrays_match"]:
        print(
            "ERROR: Live LUN4 GPT failed integrity verification; refusing to build flash plan.",
            file=sys.stderr,
        )
        return 2

    live_slot = meta["active_slot"]
    if live_slot not in ("a", "b"):
        print(f"ERROR: Unsupported live active slot '{live_slot}'.", file=sys.stderr)
        return 2
    target_slot = live_slot if args.slot == "keep" else args.slot

    # 3. Resolve target partition block devices & verify sizes
    targets: list[PartitionTarget] = []
    try:
        for role, info in local_imgs:
            part_name = f"{role}_{target_slot}"
            bpath, pbytes = resolve_partition_block(serial, use_su, part_name)
            if info["size"] > pbytes:
                raise dlg.AdbError(
                    f"Image {info['path']} ({info['size']}B) exceeds partition {part_name} ({pbytes}B)."
                )
            targets.append(
                PartitionTarget(
                    role=role,
                    part_name=part_name,
                    image_path=Path(info["path"]),
                    image_size=info["size"],
                    image_sha256=info["sha256"],
                    block_path=bpath,
                    part_bytes=pbytes,
                )
            )
    except dlg.AdbError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # 4. Build and verify target GPT images offline
    try:
        new_main, new_bak, gpt_plan = build_target_gpt(main_raw, args.gpt_mode, target_slot, live_slot)
    except (RuntimeError, ValueError, SystemExit) as exc:
        print(f"ERROR: Failed to construct target GPT: {exc}", file=sys.stderr)
        return 2

    staged_dir = backup_dir / "gpt_staged"
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged_main = staged_dir / "gpt_main4_target.bin"
    staged_bak = staged_dir / "gpt_backup4_target.bin"
    staged_main.write_bytes(new_main)
    staged_bak.write_bytes(new_bak)

    plan_summary: dict[str, Any] = {
        "mode": "apply" if args.apply else "dry-run",
        "serial": serial,
        "disk_path": dev.disk_path,
        "sector_size": dev.sector_size,
        "disk_sectors": dev.disk_sectors,
        "live_layout": meta["layout"],
        "live_slot": live_slot,
        "target_slot": target_slot,
        "slot_switch": target_slot != live_slot,
        "backup_dir": str(backup_dir),
        "gpt_plan": gpt_plan,
        "partitions": [
            {
                "role": t.role,
                "part_name": t.part_name,
                "block_path": t.block_path,
                "part_bytes": t.part_bytes,
                "image_path": str(t.image_path),
                "image_size": t.image_size,
                "image_sha256": t.image_sha256,
            }
            for t in targets
        ],
    }

    if args.json and not args.apply:
        print(json.dumps(plan_summary, indent=2))
        return 0

    print(f"=== PABL-FB Android Direct-Flash Plan ({plan_summary['mode'].upper()}) ===")
    print(f"Device:      {serial} ({dev.disk_path}, sector={dev.sector_size}B, sectors={dev.disk_sectors})")
    print(f"Backup dir:  {backup_dir}")
    print(f"Slot:        live={live_slot} -> target={target_slot}" + (" [SWITCH]" if target_slot != live_slot else ""))
    print(
        f"GPT:         {meta['layout']} -> {gpt_plan['layout']} "
        f"(mode={args.gpt_mode}, changed={gpt_plan['changed']}, renamed={gpt_plan['renamed'] or 'none'})"
    )
    print("Partitions to write:")
    for t in targets:
        print(
            f"  - {t.part_name:<14s} ({t.block_path}, cap={t.part_bytes}B) "
            f"<- {t.image_path.name} ({t.image_size}B, sha256={t.image_sha256[:16]}...)"
        )
    if target_slot != live_slot:
        print(
            "WARNING: Switching active slot on UFS requires updating UFS Boot LUN "
            f"(Slot A -> LUN 1 / xbl_a, Slot B -> LUN 2 / xbl_b) to match target slot '{target_slot}'."
        )

    if not args.apply:
        print("\nDRY-RUN ONLY: No partitions or GPT sectors were modified on device.")
        print(f"To execute writes, re-run with: --apply --confirm-serial {serial}")
        return 0

    # 5. Strict safety gate before any device write
    if args.confirm_serial != serial:
        print(
            f"ERROR: --apply requires --confirm-serial {serial} (got {args.confirm_serial!r}).",
            file=sys.stderr,
        )
        return 1

    # 6. Pre-flash full partition backups
    part_bak_dir = backup_dir / "partitions_live"
    part_bak_dir.mkdir(parents=True, exist_ok=True)
    backup_records: list[dict[str, Any]] = []
    try:
        print("\nBacking up target partitions before writing...")
        for t in targets:
            rec = backup_partition(serial, use_su, t.part_name, t.block_path, t.part_bytes, part_bak_dir)
            backup_records.append(rec)
            print(f"  Backed up {t.part_name} -> {rec['file']} (sha256={rec['sha256'][:16]}...)")

        (backup_dir / "flash_backup_meta.json").write_text(
            json.dumps(
                {"plan": plan_summary, "partition_backups": backup_records},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # 7. Write partitions with fsync + readback verification
        print("\nWriting partitions...")
        for t in targets:
            write_block_file_verified(
                serial,
                use_su,
                t.image_path,
                t.block_path,
                bs=dev.sector_size,
                seek_sectors=0,
                expected_sha256=t.image_sha256,
            )
            print(f"  Verified {t.part_name} ({t.block_path})")

        # 8. Write LUN4 GPT (backup first, then primary) if changed
        if gpt_plan["changed"]:
            print("\nWriting updated LUN4 GPT (backup first, then primary)...")
            write_block_file_verified(
                serial,
                use_su,
                staged_bak,
                dev.disk_path,
                bs=dev.sector_size,
                seek_sectors=gpt_plan["backup_part_entry_lba"],
                expected_sha256=gpt_plan["backup_sha256"],
            )
            print(f"  Verified backup GPT at LBA {gpt_plan['backup_part_entry_lba']}")
            write_block_file_verified(
                serial,
                use_su,
                staged_main,
                dev.disk_path,
                bs=dev.sector_size,
                seek_sectors=0,
                expected_sha256=gpt_plan["primary_sha256"],
            )
            print("  Verified primary GPT at LBA 0")
        else:
            print("\nLUN4 GPT unchanged; skipped GPT write.")
    except dlg.AdbError as exc:
        print(f"ERROR: Flash aborted: {exc}", file=sys.stderr)
        print(f"Backups remain in: {backup_dir}", file=sys.stderr)
        return 1

    print("\nDONE: All writes verified via readback SHA256. Reboot to apply updated partition table/slot.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
