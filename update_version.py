#!/usr/bin/env python3
"""
Standardized ESP32 Firmware Auto-Versioning & Post-Compile Bundle Manager
=========================================================================
Unified script for both ESP-IDF (CMake) and PlatformIO (SCons) projects.

Standardized output inside <PROJECT_ROOT>/FIRMWARE/:
  - firmware.bin         (renamed from <project>.bin / firmware.bin)
  - version.txt          (integer build counter, e.g. 262)
  - bootloader.bin       (copied from build/bootloader/bootloader.bin or build/bootloader.bin)
  - partition-table.bin  (copied/renamed from partition-table.bin or partitions.bin)
  - storage.bin          (optional: copied/renamed from storage.bin / littlefs.bin / spiffs.bin)
  - last-changes.txt     (reverse-chronological commit log with YYYY-MM-DD HH:MM:SS at line start)
  - platform-info.txt    (JSON metadata with chip, RAM, flash speed, offsets, sizes & MD5 for Online FlashTool)

Usage:
  1) ESP-IDF (CMake):
     - Pre-build target:  python update_version.py --pre
     - Post-build target: python update_version.py --post --build-dir "${CMAKE_BINARY_DIR}" --project-name "${CMAKE_PROJECT_NAME}"
  2) PlatformIO (platformio.ini):
     - extra_scripts = pre:update_version.py
       (Automatically runs pre-build bump + registers post-build bundle action!)
  3) Manual initialization / metadata refresh (no counter bump):
     - python update_version.py --sync-meta [--build-dir <path>] [--project-name <name>]
"""

import argparse
import csv
import datetime
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

# ==============================================================================
# PROJECT-SPECIFIC METADATA BLOCK (Edit only these values per project)
# ==============================================================================
PROJECT_CONFIG = {
    "project_id": "idry",
    "name": "iDry",
    "summary": "Smart grow & dry-box controller with Servo, MQTT & VPD Auto",
    "github_url": "https://github.com/VR-addicted/iDry",
    "idf_dir": ".",
    "header_rel_path": "src/version.h",
    "legacy_build_num_file": ".build_number",
    "legacy_version_json": "",
    "legacy_app_bin_in_firmware": "",
    "major": 1,
    "minor": 0,
    "patch": 0,
    "version_style": "major.build",
    "initial_build": 200,
    "chip_id": "ESP32-S3",
    "short_chip": "ESP32-S3",
    "arch": "ESP32-S3 Dual-Core @ 240 MHz • 16MB QIO Flash + 8MB OPI PSRAM • e-Ink / TFT",
    "cpu_arch": "Xtensa LX7 Dual-Core",
    "cpu_freq_mhz": 240,
    "ram_requirement": "512 KB SRAM + 8MB OPI PSRAM (YD-ESP32-S3 N16R8)",
    "imu": "BME280 / SHT31 Dual-Climate + TSL2561 Lux",
    "bridge": "WiFi WebUI + MQTT + ESP-NOW v5 Master/Slave Mesh",
    "default_baud": 921600
}


# ==============================================================================
# STANDARDIZED ENGINE (Identical across all projects — DO NOT FORK)
# ==============================================================================
CHIP_MAP_FROM_TARGET = {
    "esp32": "ESP32",
    "esp32s2": "ESP32-S2",
    "esp32s3": "ESP32-S3",
    "esp32c2": "ESP32-C2",
    "esp32c3": "ESP32-C3",
    "esp32c5": "ESP32-C5",
    "esp32c6": "ESP32-C6",
    "esp32h2": "ESP32-H2",
    "esp32p4": "ESP32-P4",
}

DEFAULT_BOOTLOADER_OFFSET = {
    "ESP32": "0x1000",
    "ESP32-S2": "0x1000",
    "ESP32-P4": "0x2000",
    "ESP32-C5": "0x2000",
    "ESP32-S3": "0x0",
    "ESP32-C2": "0x0",
    "ESP32-C3": "0x0",
    "ESP32-C6": "0x0",
    "ESP32-H2": "0x0",
}

PART_SUBTYPE_NAMES = {
    (0x00, 0x00): "factory",
    (0x00, 0x10): "ota_0",
    (0x00, 0x11): "ota_1",
    (0x01, 0x00): "ota",
    (0x01, 0x01): "phy",
    (0x01, 0x02): "nvs",
    (0x01, 0x03): "coredump",
    (0x01, 0x81): "fat",
    (0x01, 0x82): "spiffs",
    (0x01, 0x83): "littlefs",
}


def get_project_root() -> Path:
    if "__file__" in globals():
        return Path(__file__).resolve().parent
    return Path(os.getcwd()).resolve()


def write_file_atomic_win(dst_path: Path, data_bytes: bytes):
    """Delete first on Windows so IDEs/Git emit fresh change events, then write."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        try:
            dst_path.unlink()
        except OSError:
            pass
    dst_path.write_bytes(data_bytes)


def copy_file_clean(src_path: Path, dst_path: Path):
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if src_path.resolve() == dst_path.resolve():
        return
    if dst_path.exists():
        try:
            dst_path.unlink()
        except OSError:
            pass
    shutil.copy2(src_path, dst_path)


def compute_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def read_current_build_number(root: Path, cfg: dict) -> int:
    version_txt = root / "FIRMWARE" / "version.txt"
    if version_txt.exists():
        try:
            txt = version_txt.read_text(encoding="utf-8").strip()
            m = re.search(r"(\d+)", txt)
            if m:
                return int(m.group(1))
        except Exception:
            pass

    if cfg.get("legacy_build_num_file"):
        legacy_f = root / cfg["legacy_build_num_file"]
        if legacy_f.exists():
            try:
                return int(legacy_f.read_text(encoding="utf-8").strip())
            except Exception:
                pass

    if cfg.get("legacy_version_json"):
        vjson = root / cfg["legacy_version_json"]
        if vjson.exists():
            try:
                obj = json.loads(vjson.read_text(encoding="utf-8"))
                if "build" in obj:
                    return int(obj["build"])
            except Exception:
                pass

    return int(cfg.get("initial_build", 1))


def format_versions(build_num: int, cfg: dict) -> dict:
    major = int(cfg.get("major", 1))
    minor = int(cfg.get("minor", 0))
    patch = int(cfg.get("patch", 0))

    if cfg.get("version_style") == "semver-build":
        short_ver = f"v{major}.{minor}.{patch}"
        full_ver = f"{short_ver}-b{build_num}"
        fw_version_str = f"{major}.{minor}.{patch}-b{build_num}"
        display_ver = full_ver
    else:
        fw_version_str = f"{major}.{build_num:02d}"
        short_ver = f"v{fw_version_str}"
        full_ver = f"v{fw_version_str}"
        display_ver = full_ver

    return {
        "major": major,
        "minor": minor,
        "patch": patch,
        "build": build_num,
        "FIRMWARE_VERSION_STR": fw_version_str,
        "FW_VERSION_STR": short_ver,
        "FW_FULL_VERSION_STR": full_ver,
        "display_version": display_ver,
        "semantic": f"{major}.{minor}.{build_num}" if cfg.get("version_style") != "semver-build" else f"{major}.{minor}.{patch}+{build_num}",
    }


def write_version_files(root: Path, cfg: dict, build_num: int):
    firmware_dir = root / "FIRMWARE"
    firmware_dir.mkdir(parents=True, exist_ok=True)

    # 1. FIRMWARE/version.txt (integer counter)
    version_txt = firmware_dir / "version.txt"
    write_file_atomic_win(version_txt, f"{build_num}\n".encode("utf-8"))

    # 2. Optional legacy sync (.build_number or version.json)
    if cfg.get("legacy_build_num_file"):
        legacy_f = root / cfg["legacy_build_num_file"]
        legacy_f.write_text(f"{build_num}\n", encoding="utf-8")

    if cfg.get("legacy_version_json"):
        vjson = root / cfg["legacy_version_json"]
        data = {
            "major": int(cfg.get("major", 0)),
            "minor": int(cfg.get("minor", 1)),
            "patch": int(cfg.get("patch", 0)),
            "build": build_num,
        }
        if vjson.exists():
            try:
                old = json.loads(vjson.read_text(encoding="utf-8"))
                cfg["major"] = int(old.get("major", data["major"]))
                cfg["minor"] = int(old.get("minor", data["minor"]))
                cfg["patch"] = int(old.get("patch", data["patch"]))
                data["major"] = cfg["major"]
                data["minor"] = cfg["minor"]
                data["patch"] = cfg["patch"]
            except Exception:
                pass
        vjson.parent.mkdir(parents=True, exist_ok=True)
        vjson.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    # 3. C / C++ Version Header (visible in firmware UI & companion protocols)
    vinfo = format_versions(build_num, cfg)
    now = datetime.datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M:%S")

    header_rel = cfg.get("header_rel_path", "main/version.h")
    if header_rel:
        header_path = root / header_rel
        header_content = f"""#pragma once

// ============================================================================
// AUTOMATICALLY GENERATED BY update_version.py — DO NOT EDIT MANUALLY
// ============================================================================

#define FIRMWARE_BUILD_NUM    {build_num}
#define FIRMWARE_VERSION_STR  "{vinfo['FIRMWARE_VERSION_STR']}"

#ifndef BUILD_NUMBER
#define BUILD_NUMBER          {build_num}
#endif

#define FW_VERSION_MAJOR      {vinfo['major']}
#define FW_VERSION_MINOR      {vinfo['minor']}
#define FW_VERSION_PATCH      {vinfo['patch']}
#define FW_BUILD_NUMBER       {build_num}
#define FW_VERSION_STR        "{vinfo['FW_VERSION_STR']}"
#define FW_FULL_VERSION_STR   "{vinfo['FW_FULL_VERSION_STR']}"
#define FW_BUILD_DATE         "{date_str}"
#define FW_BUILD_TIME         "{time_str}"
"""
        header_path.parent.mkdir(parents=True, exist_ok=True)
        header_path.write_text(header_content, encoding="utf-8")

    return vinfo


def run_pre_build(root: Path, cfg: dict) -> int:
    current = read_current_build_number(root, cfg)
    new_build = current + 1
    vinfo = write_version_files(root, cfg, new_build)
    print(
        f"[update_version] Pre-Build: Build counter incremented -> #{new_build} "
        f"({vinfo['display_version']}) | Header: {cfg.get('header_rel_path')}"
    )
    return new_build


def query_git_commits(root: Path, limit: int = 10) -> list:
    """Return list of dicts: [{'hash': short_sha, 'date': 'YYYY-MM-DD HH:MM:SS', 'subject': msg}]"""
    try:
        res = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "log",
                f"-n{limit}",
                "--date=format:%Y-%m-%d %H:%M:%S",
                "--pretty=format:%h|%ad|%s",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        commits = []
        for raw_line in res.stdout.strip().splitlines():
            parts = raw_line.split("|", 2)
            if len(parts) == 3:
                commits.append({
                    "hash": parts[0].strip(),
                    "date": parts[1].strip(),
                    "subject": parts[2].strip(),
                })
        return commits
    except Exception:
        return []


def update_last_changes(root: Path, vinfo: dict) -> str:
    """
    Prepends the latest git commit at the top (front) of FIRMWARE/last-changes.txt
    with date & time at the start of every line so older entries move down.
    """
    firmware_dir = root / "FIRMWARE"
    firmware_dir.mkdir(parents=True, exist_ok=True)
    changes_file = firmware_dir / "last-changes.txt"
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ver_tag = vinfo["display_version"]

    existing_lines = []
    if changes_file.exists():
        existing_lines = [
            ln.strip()
            for ln in changes_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip()
        ]

    commits = query_git_commits(root, limit=15)

    if not existing_lines:
        # Seed file initially (newest commit first at line 1, older ones below)
        if commits:
            seeded = []
            for idx, c in enumerate(commits):
                if idx == 0:
                    seeded.append(f"{now_str} | {ver_tag} | {c['subject']} [{c['hash']}]")
                else:
                    seeded.append(f"{c['date']} | git | {c['subject']} [{c['hash']}]")
            changes_file.write_text("\n".join(seeded) + "\n", encoding="utf-8")
            return seeded[0]
        else:
            first_line = f"{now_str} | {ver_tag} | Standardized firmware bundle initialized (no Git commit history yet)"
            changes_file.write_text(first_line + "\n", encoding="utf-8")
            return first_line

    # File already exists -> prepend latest commit at front if new
    if commits:
        latest = commits[0]
        new_top = f"{now_str} | {ver_tag} | {latest['subject']} [{latest['hash']}]"
        top_line = existing_lines[0]
        # Avoid spamming duplicate lines when compiling multiple times on the same commit
        if f"[{latest['hash']}]" in top_line or latest["subject"] in top_line:
            existing_lines[0] = new_top
            updated = existing_lines
        else:
            updated = [new_top] + existing_lines
        changes_file.write_text("\n".join(updated) + "\n", encoding="utf-8")
        return updated[0]

    # No git repository yet: keep existing history and update top timestamp/version
    top_line = f"{now_str} | {ver_tag} | Local firmware build #{vinfo['build']} (no Git repository attached)"
    if "Local firmware build" in existing_lines[0] or "Standardized firmware bundle initialized" in existing_lines[0]:
        existing_lines[0] = top_line
        updated = existing_lines
    else:
        updated = [top_line] + existing_lines
    changes_file.write_text("\n".join(updated) + "\n", encoding="utf-8")
    return updated[0]


def decode_partition_table_bin(part_bin: Path) -> list:
    if not part_bin.exists():
        return []
    raw = part_bin.read_bytes()
    entries = []
    for offset_idx in range(0, len(raw), 32):
        chunk = raw[offset_idx : offset_idx + 32]
        if len(chunk) < 32 or chunk[:2] != b"\xaa\x50":
            break
        _, ptype, subtype, p_offset, p_size = struct.unpack("<2sBBII", chunk[:12])
        name = chunk[12:28].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
        type_str = "app" if ptype == 0x00 else "data"
        sub_str = PART_SUBTYPE_NAMES.get((ptype, subtype), f"0x{subtype:02x}")
        entries.append({
            "name": name,
            "type": type_str,
            "subtype": sub_str,
            "offset": f"0x{p_offset:x}",
            "offsetInt": p_offset,
            "sizeBytes": p_size,
            "sizeKB": max(1, round(p_size / 1024)),
        })
    return entries


def parse_size_value(raw_val: str) -> int:
    s = raw_val.strip().upper()
    if not s:
        return 0
    if s.startswith("0X"):
        return int(s, 16)
    if s.endswith("K"):
        return int(float(s[:-1]) * 1024)
    if s.endswith("M"):
        return int(float(s[:-1]) * 1024 * 1024)
    return int(s)


def parse_partitions_csv(csv_path: Path, part_table_offset: int = 0x8000) -> list:
    if not csv_path.exists():
        return []
    entries = []
    cursor = part_table_offset + 0x1000
    for raw_line in csv_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 5:
            continue
        name, ptype, subtype, off_str, size_str = cols[:5]
        size_b = parse_size_value(size_str)
        if off_str:
            off_b = parse_size_value(off_str)
        else:
            align = 0x10000 if ptype.lower() in ("app", "0", "0x00") else 0x1000
            if cursor % align != 0:
                cursor = ((cursor // align) + 1) * align
            off_b = cursor
        cursor = off_b + size_b
        entries.append({
            "name": name,
            "type": ptype,
            "subtype": subtype,
            "offset": f"0x{off_b:x}",
            "offsetInt": off_b,
            "sizeBytes": size_b,
            "sizeKB": max(1, round(size_b / 1024)) if size_b else 0,
        })
    return entries


def detect_sdk_and_pio_settings(root: Path, cfg: dict, build_dir: Path = None) -> dict:
    idf_base = root / cfg.get("idf_dir", ".")
    sdkconfig_path = idf_base / "sdkconfig"
    pio_path = root / "platformio.ini"

    info = {
        "framework": "esp-idf" if (idf_base / "CMakeLists.txt").exists() else "platformio",
        "chipId": cfg.get("chip_id", "ESP32-S3"),
        "shortChip": cfg.get("short_chip", cfg.get("chip_id", "ESP32-S3")),
        "flashSize": "16MB",
        "flashMode": "dio",
        "flashFreq": "80m",
        "partitionTableOffset": "0x8000",
        "customPartitionTable": False,
        "psramRequired": False,
        "psramMode": "none",
        "psramSpeedMhz": 0,
        "bootloaderOffset": None,
        "appOffset": None,
    }

    if sdkconfig_path.exists():
        sdk_txt = sdkconfig_path.read_text(encoding="utf-8", errors="replace")
        m_target = re.search(r'^CONFIG_IDF_TARGET="([^"]+)"', sdk_txt, re.M)
        if m_target:
            mapped = CHIP_MAP_FROM_TARGET.get(m_target.group(1).lower())
            if mapped:
                info["chipId"] = mapped
        m_fsize = re.search(r'^CONFIG_ESPTOOLPY_FLASHSIZE="([^"]+)"', sdk_txt, re.M)
        if m_fsize:
            info["flashSize"] = m_fsize.group(1)
        m_fmode = re.search(r'^CONFIG_ESPTOOLPY_FLASHMODE_([A-Z0-9]+)=y', sdk_txt, re.M)
        if m_fmode:
            info["flashMode"] = m_fmode.group(1).lower()
        m_ffreq = re.search(r'^CONFIG_ESPTOOLPY_FLASHFREQ="([^"]+)"', sdk_txt, re.M)
        if m_ffreq:
            info["flashFreq"] = m_ffreq.group(1)
        m_poff = re.search(r'^CONFIG_PARTITION_TABLE_OFFSET=(0x[0-9a-fA-F]+)', sdk_txt, re.M)
        if m_poff:
            info["partitionTableOffset"] = m_poff.group(1).lower()
        if re.search(r'^CONFIG_PARTITION_TABLE_CUSTOM=y', sdk_txt, re.M):
            info["customPartitionTable"] = True
        if re.search(r'^CONFIG_SPIRAM=y', sdk_txt, re.M):
            info["psramRequired"] = True
            if re.search(r'^CONFIG_SPIRAM_MODE_HEX=y', sdk_txt, re.M):
                info["psramMode"] = "HEX"
            elif re.search(r'^CONFIG_SPIRAM_MODE_OCT=y', sdk_txt, re.M):
                info["psramMode"] = "OPI"
            else:
                info["psramMode"] = "QUAD"
            m_pspd = re.search(r'^CONFIG_SPIRAM_SPEED=(\d+)', sdk_txt, re.M)
            if m_pspd:
                info["psramSpeedMhz"] = int(m_pspd.group(1))

    elif pio_path.exists():
        info["framework"] = "platformio-arduino"
        pio_txt = pio_path.read_text(encoding="utf-8", errors="replace")
        m_fsize = re.search(r'^\s*board_upload\.flash_size\s*=\s*(\S+)', pio_txt, re.M)
        if m_fsize:
            info["flashSize"] = m_fsize.group(1)
        if re.search(r'^\s*board_build\.partitions\s*=', pio_txt, re.M):
            info["customPartitionTable"] = True
        if "BOARD_HAS_PSRAM" in pio_txt:
            info["psramRequired"] = True
            info["psramMode"] = "OPI" if "opi" in pio_txt.lower() else "QUAD"
            info["psramSpeedMhz"] = 80
        if "qio" in pio_txt.lower():
            info["flashMode"] = "qio"

    if build_dir and (build_dir / "flasher_args.json").exists():
        try:
            fargs = json.loads((build_dir / "flasher_args.json").read_text(encoding="utf-8"))
            fset = fargs.get("flash_settings", {})
            info["flashMode"] = fset.get("flash_mode", info["flashMode"])
            info["flashSize"] = fset.get("flash_size", info["flashSize"])
            info["flashFreq"] = fset.get("flash_freq", info["flashFreq"])
            if "bootloader" in fargs and "offset" in fargs["bootloader"]:
                info["bootloaderOffset"] = fargs["bootloader"]["offset"].lower()
            if "app" in fargs and "offset" in fargs["app"]:
                info["appOffset"] = fargs["app"]["offset"].lower()
            if "partition-table" in fargs and "offset" in fargs["partition-table"]:
                info["partitionTableOffset"] = fargs["partition-table"]["offset"].lower()
        except Exception:
            pass

    if not info["bootloaderOffset"]:
        info["bootloaderOffset"] = DEFAULT_BOOTLOADER_OFFSET.get(info["chipId"], "0x0")

    return info


def locate_and_copy_artifacts(root: Path, cfg: dict, build_dir: Path = None, project_name: str = "") -> dict:
    firmware_dir = root / "FIRMWARE"
    firmware_dir.mkdir(parents=True, exist_ok=True)
    copied = {}

    if build_dir and build_dir.exists():
        # 1. Main firmware binary -> FIRMWARE/firmware.bin
        app_candidates = []
        if project_name:
            app_candidates.append(build_dir / f"{project_name}.bin")
        app_candidates.append(build_dir / "firmware.bin")

        # Fallback: scan top-level .bin in build_dir via flasher_args.json
        if (build_dir / "flasher_args.json").exists():
            try:
                fargs = json.loads((build_dir / "flasher_args.json").read_text(encoding="utf-8"))
                app_rel = fargs.get("app", {}).get("file")
                if app_rel:
                    app_candidates.insert(0, build_dir / app_rel)
            except Exception:
                pass

        for cand in app_candidates:
            if cand.exists() and cand.is_file():
                copy_file_clean(cand, firmware_dir / "firmware.bin")
                copied["firmware.bin"] = str(cand)
                break

        # 2. Bootloader -> FIRMWARE/bootloader.bin
        for cand in [build_dir / "bootloader" / "bootloader.bin", build_dir / "bootloader.bin"]:
            if cand.exists():
                copy_file_clean(cand, firmware_dir / "bootloader.bin")
                copied["bootloader.bin"] = str(cand)
                break

        # 3. Partition table -> FIRMWARE/partition-table.bin (renames partitions.bin -> partition-table.bin!)
        for cand in [
            build_dir / "partition_table" / "partition-table.bin",
            build_dir / "partition-table.bin",
            build_dir / "partitions.bin",
        ]:
            if cand.exists():
                copy_file_clean(cand, firmware_dir / "partition-table.bin")
                copied["partition-table.bin"] = str(cand)
                break

        # 4. Storage filesystem -> FIRMWARE/storage.bin (renames littlefs.bin / spiffs.bin -> storage.bin!)
        for cand in [
            build_dir / "storage.bin",
            build_dir / "littlefs.bin",
            build_dir / "spiffs.bin",
        ]:
            if cand.exists():
                copy_file_clean(cand, firmware_dir / "storage.bin")
                copied["storage.bin"] = str(cand)
                break

    # Migration convenience if FIRMWARE/ had a legacy app .bin or partitions.bin before first new build
    if not (firmware_dir / "firmware.bin").exists() and cfg.get("legacy_app_bin_in_firmware"):
        legacy_bin = firmware_dir / cfg["legacy_app_bin_in_firmware"]
        if legacy_bin.exists():
            copy_file_clean(legacy_bin, firmware_dir / "firmware.bin")
            copied["firmware.bin"] = str(legacy_bin)

    if not (firmware_dir / "partition-table.bin").exists() and (firmware_dir / "partitions.bin").exists():
        copy_file_clean(firmware_dir / "partitions.bin", firmware_dir / "partition-table.bin")
        copied["partition-table.bin"] = str(firmware_dir / "partitions.bin")

    return copied


def build_platform_info(root: Path, cfg: dict, vinfo: dict, last_change: str, build_dir: Path = None) -> dict:
    firmware_dir = root / "FIRMWARE"
    idf_base = root / cfg.get("idf_dir", ".")
    hw_env = detect_sdk_and_pio_settings(root, cfg, build_dir)

    # Decode partition map (binary partition-table.bin preferred, fallback to partitions.csv)
    part_map = decode_partition_table_bin(firmware_dir / "partition-table.bin")
    if not part_map:
        for csv_cand in [idf_base / "partitions.csv", root / "partitions.csv"]:
            if csv_cand.exists():
                part_map = parse_partitions_csv(csv_cand, int(hw_env["partitionTableOffset"], 16))
                break

    # Default single-app partition fallback (e.g. standard ESP-IDF partitions_singleapp.csv)
    if not part_map:
        part_map = [
            {"name": "nvs", "type": "data", "subtype": "nvs", "offset": "0x9000", "offsetInt": 0x9000, "sizeBytes": 0x6000, "sizeKB": 24},
            {"name": "phy_init", "type": "data", "subtype": "phy", "offset": "0xf000", "offsetInt": 0xF000, "sizeBytes": 0x1000, "sizeKB": 4},
            {"name": "factory", "type": "app", "subtype": "factory", "offset": "0x10000", "offsetInt": 0x10000, "sizeBytes": 0x100000, "sizeKB": 1024},
        ]

    # Determine offsets for firmware.bin & storage.bin from actual partition map
    app_offset = hw_env["appOffset"]
    if not app_offset:
        for p in part_map:
            if p["type"] == "app" or p["subtype"] in ("ota_0", "factory") or p["name"] in ("ota_0", "app0", "factory"):
                app_offset = p["offset"]
                break
    app_offset = app_offset or "0x10000"

    storage_offset = None
    for p in part_map:
        if p["name"] in ("storage", "spiffs", "littlefs") or p["subtype"] in ("littlefs", "spiffs", "fat", "0x83", "0x82"):
            storage_offset = p["offset"]
            break

    keep_offsets = [p["offset"] for p in part_map if p["name"] == "nvs" or p["subtype"] == "nvs"]

    def inspect_artifact(fname: str, offset: str):
        fpath = firmware_dir / fname
        if fpath.exists() and offset:
            sz = fpath.stat().st_size
            return {
                "name": fname,
                "path": f"FIRMWARE/{fname}",
                "offset": offset,
                "sizeBytes": sz,
                "sizeKB": max(1, round(sz / 1024)),
                "present": True,
                "md5": compute_md5(fpath),
            }
        return {
            "name": fname,
            "path": f"FIRMWARE/{fname}",
            "offset": offset or "n/a",
            "sizeBytes": 0,
            "sizeKB": 0,
            "present": False,
            "md5": "",
        }

    files_meta = {
        "bootloader": inspect_artifact("bootloader.bin", hw_env["bootloaderOffset"]),
        "partitionTable": inspect_artifact("partition-table.bin", hw_env["partitionTableOffset"]),
        "firmware": inspect_artifact("firmware.bin", app_offset),
        "storage": inspect_artifact("storage.bin", storage_offset),
    }

    flash_partitions = []
    for key in ("bootloader", "partitionTable", "firmware", "storage"):
        item = files_meta[key]
        if item["present"] and item["offset"] != "n/a":
            flash_partitions.append({
                "name": item["name"],
                "offset": item["offset"],
                "sizeKB": item["sizeKB"],
            })

    # If build hasn't been executed yet so binaries aren't present yet, provide expected layout
    if not flash_partitions:
        flash_partitions = [
            {"name": "bootloader.bin", "offset": hw_env["bootloaderOffset"], "sizeKB": 24},
            {"name": "partition-table.bin", "offset": hw_env["partitionTableOffset"], "sizeKB": 4},
            {"name": "firmware.bin", "offset": app_offset, "sizeKB": 1024},
        ]
        if storage_offset:
            st_kb = next((p["sizeKB"] for p in part_map if p["offset"] == storage_offset), 1024)
            flash_partitions.append({"name": "storage.bin", "offset": storage_offset, "sizeKB": st_kb})

    total_kb = sum(p["sizeKB"] for p in flash_partitions)
    size_formatted = f"{total_kb / 1024:.2f} MB" if total_kb >= 1024 else f"{total_kb} KB"

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    clean_part_map = [
        {
            "name": p["name"],
            "type": p["type"],
            "subtype": p["subtype"],
            "offset": p["offset"],
            "sizeKB": p["sizeKB"],
        }
        for p in part_map
    ]

    platform_payload = {
        "schema": "pbwz-platform-info-v1",
        "projectId": cfg["project_id"],
        "name": cfg["name"],
        "summary": str(cfg.get("summary", ""))[:90],
        "githubUrl": cfg.get("github_url", ""),
        "framework": hw_env["framework"],
        "buildNumber": vinfo["build"],
        "version": vinfo["display_version"],
        "versionSemantic": vinfo["semantic"],
        "updatedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "buildDate": datetime.datetime.now().strftime("%Y-%m-%d"),
        "lastChange": last_change,
        "hardware": {
            "chipId": hw_env["chipId"],
            "shortChip": cfg.get("short_chip", hw_env["chipId"]),
            "arch": cfg.get("arch", hw_env["chipId"]),
            "cpuArch": cfg.get("cpu_arch", ""),
            "cpuFreqMhz": int(cfg.get("cpu_freq_mhz", 240)),
            "ramRequirement": cfg.get("ram_requirement", ""),
            "psramRequired": hw_env["psramRequired"],
            "psramMode": hw_env["psramMode"],
            "psramSpeedMhz": hw_env["psramSpeedMhz"],
            "imu": cfg.get("imu", "N/A"),
            "bridge": cfg.get("bridge", "USB-UART"),
        },
        "flash": {
            "defaultBaud": int(cfg.get("default_baud", 921600)),
            "flashSize": hw_env["flashSize"],
            "flashMode": hw_env["flashMode"],
            "flashFreq": hw_env["flashFreq"],
            "bootloaderOffset": hw_env["bootloaderOffset"],
            "partitionTableOffset": hw_env["partitionTableOffset"],
            "appOffset": app_offset,
            "storageOffset": storage_offset,
            "customPartitionTable": hw_env["customPartitionTable"],
            "keepUserDataOffsets": keep_offsets,
            "totalBundleSizeKB": total_kb,
            "totalBundleSizeFormatted": size_formatted,
            "files": files_meta,
            "partitions": flash_partitions,
            "partitionTableMap": clean_part_map,
        },
    }

    platform_file = firmware_dir / "platform-info.txt"
    write_file_atomic_win(
        platform_file,
        (json.dumps(platform_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return platform_payload


def run_post_build(root: Path, cfg: dict, build_dir: Path = None, project_name: str = ""):
    build_num = read_current_build_number(root, cfg)
    vinfo = write_version_files(root, cfg, build_num)
    copied = locate_and_copy_artifacts(root, cfg, build_dir, project_name)
    last_change = update_last_changes(root, vinfo)
    pinfo = build_platform_info(root, cfg, vinfo, last_change, build_dir)

    print("\n" + "=" * 74)
    print(f" [FIRMWARE BUNDLE] {cfg['name']} — {vinfo['display_version']} (Build #{build_num})")
    print(f" Target Chip : {pinfo['hardware']['chipId']} | Flash: {pinfo['flash']['flashSize']} ({pinfo['flash']['flashMode'].upper()} @ {pinfo['flash']['flashFreq']}) | Baud: {pinfo['flash']['defaultBaud']}")
    if copied:
        for dst_name, src_origin in copied.items():
            print(f" Copied      : FIRMWARE/{dst_name:<20s} <- {Path(src_origin).name}")
    else:
        print(" Copied      : (metadata sync only — no new build binaries copied)")
    print(f" Changelog   : {last_change}")
    print(" Generated   : FIRMWARE/version.txt, FIRMWARE/last-changes.txt, FIRMWARE/platform-info.txt")
    print("=" * 74 + "\n")


# ==============================================================================
# PLATFORMIO (SCONS) AUTO-HOOK VS. STANDALONE / CMAKE CLI ENTRYPOINT
# ==============================================================================
def _try_register_platformio():
    try:
        from SCons.Script import Import  # type: ignore

        Import("env")
        env_obj = globals().get("env") or locals().get("env")
        if env_obj is None:
            return False

        root = Path(env_obj.subst("$PROJECT_DIR")).resolve()
        new_build = run_pre_build(root, PROJECT_CONFIG)
        env_obj.Append(
            CPPDEFINES=[
                ("BUILD_NUMBER", new_build),
                ("FIRMWARE_BUILD_NUM", new_build),
            ]
        )

        def _pio_post_action(source, target, env):
            bdir = Path(env.subst("$BUILD_DIR")).resolve()
            pname = env.subst("${PROGNAME}")
            run_post_build(root, PROJECT_CONFIG, bdir, pname)

        env_obj.AddPostAction("$BUILD_DIR/${PROGNAME}.bin", _pio_post_action)
        env_obj.AddPostAction("$BUILD_DIR/littlefs.bin", _pio_post_action)
        env_obj.AddPostAction("$BUILD_DIR/spiffs.bin", _pio_post_action)
        return True
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description="Standardized ESP32 Firmware Auto-Versioning & Bundle Script")
    parser.add_argument("--pre", action="store_true", help="Pre-build: increment FIRMWARE/version.txt & generate C/C++ version header")
    parser.add_argument("--post", action="store_true", help="Post-build: copy/rename binaries to FIRMWARE/, update last-changes.txt & platform-info.txt")
    parser.add_argument("--sync-meta", action="store_true", help="Initialize/refresh FIRMWARE metadata & headers without incrementing build counter")
    parser.add_argument("--build-dir", type=str, default="", help="Path to build directory containing compiled .bin artifacts")
    parser.add_argument("--project-name", type=str, default="", help="CMake / PlatformIO project binary stem name")
    args = parser.parse_args()

    root = get_project_root()
    bdir = Path(args.build_dir).resolve() if args.build_dir else (root / PROJECT_CONFIG.get("idf_dir", ".") / "build")

    if args.pre:
        run_pre_build(root, PROJECT_CONFIG)
    if args.post or args.sync_meta:
        run_post_build(root, PROJECT_CONFIG, bdir, args.project_name)
    if not (args.pre or args.post or args.sync_meta):
        # Default backward-compatible behavior if invoked with no args: run pre-build bump
        run_pre_build(root, PROJECT_CONFIG)


if __name__ == "__main__":
    main()
else:
    _try_register_platformio()
