#!/usr/bin/env python3
"""
Reusable updater, patcher, rebuilder, and verifier for Xiaomi Mi Router 4C
KeeneticOS firmware (ported from official Keenetic KN-2212 images using
Project Athens' Xiaomi_4C_5.2_Beta_5.bin as the hardware port reference).

Pure Python 3 stdlib — requires host tools: unsquashfs, mksquashfs (with xattr),
readelf, nm, and optionally node (for JS syntax check).
"""

import argparse
import glob
import hashlib
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_REF_URL = (
    "https://osvault.project-athens.com/osvault/Xiaomi%204C/Xiaomi_4C_5.2_Beta_5.bin"
)
DEFAULT_REF_MD5 = "1f2847ed084d027e9c1b2a2bbe44c148"
OSVAULT_INDEX = "https://osvault.keenetic.net/KN-2212/"

TLV_OFFSET = 0x160000
ROOTFS_OFFSET = 0x180000
FW_PAYLOAD_SIZE = 0xD00000  # 13 MiB payload (fits Xiaomi 4C 16 MiB SPI NOR)
ROOTFS_MAX_SIZE = FW_PAYLOAD_SIZE - ROOTFS_OFFSET  # 0xB80000 = 12,058,624 bytes
MODEL_ID = 0x802212

# Exact components stripped by Project Athens for 16 MB flash / no-USB hardware
REMOVED_COMPONENTS = {
    "cloudcontrol",
    "easyconfig",
    "lang-tr",
    "lang-uk",
    "ndmp",
    "ndns",
    "ntce",
    "sstp-server",
    "usb",
    "usblte",
}

# Exact file/dir removals (versioned libraries & dated legal dirs use glob patterns)
REMOVED_PATHS = [
    "etc/ntce.json",
    "flash/default-config.UsbLte0",
    "flash/default-config.extender.UsbLte0",
    "lib/libndmAcme.so",
    "lib/libndmCloud.so",
    "lib/libndmCloudControl.so",
    "lib/libndmCloudNdmp.so",
    "lib/libndmEasyConfig.so",
    "lib/libndmNdns.so",
    "lib/libndmNtce.so",
    "lib/libndmPostConfig.so",
    "lib/libndmPostConfigExtraSegments.so",
    "lib/libndmSstpServer.so",
    "lib/libndmUsb.so",
    "lib/libndmUsbLte.so",
    "sbin/fbfdloader",
    "sbin/ltefw",
    "sbin/qdloader",
    "usr/bin/ntced",
    "usr/lib/accel-ppp/libsstp.so",
    "usr/sbin/ssl_wrapper",
    "usr/share/htdocs_/assets/language/locale.tr.json",
    "usr/share/htdocs_/assets/language/locale.uk.json",
    "usr/share/htdocs_/wizards/assets/language/locale.tr.json",
    "usr/share/htdocs_/wizards/assets/language/locale.uk.json",
    "usr/share/packages/accel-ppp-sstp",
    "usr/share/packages/ssl_wrapper",
]

REMOVED_GLOBS = [
    "lib/modules/*/cdc-acm.ko",
    "lib/modules/*/cdc-wdm.ko",
    "lib/modules/*/cdc_ether.ko",
    "lib/modules/*/cdc_ncm.ko",
    "lib/modules/*/cdrom.ko",
    "lib/modules/*/ehci-hcd.ko",
    "lib/modules/*/ehci-platform.ko",
    "lib/modules/*/huawei_cdc_ncm.ko",
    "lib/modules/*/nls_base.ko",
    "lib/modules/*/nnfm.ko",
    "lib/modules/*/ohci-hcd.ko",
    "lib/modules/*/ohci-platform.ko",
    "lib/modules/*/option.ko",
    "lib/modules/*/rndis_host.ko",
    "lib/modules/*/scsi_mod.ko",
    "lib/modules/*/sd_mod.ko",
    "lib/modules/*/sg.ko",
    "lib/modules/*/sr_mod.ko",
    "lib/modules/*/usb-common.ko",
    "lib/modules/*/usb-storage.ko",
    "lib/modules/*/usb_wwan.ko",
    "lib/modules/*/usbcore.ko",
    "lib/modules/*/usbextras.ko",
    "lib/modules/*/usbnet.ko",
    "lib/modules/*/usbserial.ko",
    "usr/lib/libipoque_pace2.so*",
    "usr/lib/plugin-custom-service-classifier.so*",
    "usr/share/dpn/*/*/tr",
    "usr/share/dpn/*/*/uk",
    "usr/share/eula/*/tr",
    "usr/share/eula/*/uk",
]

# Position-independent 76-byte phr.ko .text block (LEDs + reset button GPIO setup)
PHR_OLD_BLOCK = bytes.fromhex(
    "17000524800007245c0205a2a5ff0524400007ae440007aec90065a0"
    "a7ff0524d40065a0a9ff0524ed0065a0acff0524d60065a026000524"
    "01000424ff0065a02e000524010006249c0604ae"
)
PHR_NEW_BLOCK = bytes.fromhex(
    "17000524800007245c0205a28b000524400007ae440007aec90065a0"
    "aa000524d40065a0a9000524ed0065a0ac000524d60065a026000524"
    "01000424ff0065a023000524010006249c0604ae"
)

# Config/web files copied verbatim from reference Xiaomi 4C port
REF_COPY_FILES = [
    "etc/modules.autoload",
    "flash/default-config",
    "flash/default-config.extender",
    "usr/share/htdocs_/assets/ndmConstants.json",
    "usr/share/htdocs_/assets/ndmConstants.js",
    "usr/share/htdocs_/ndmLanguages.json",
    "usr/share/sign-ca-certificates/4096-KNT-root-ca.crt",
]


# ---------------------------------------------------------------------------
# Discovery & Download
# ---------------------------------------------------------------------------
def http_get_text(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "xiaomi4c-builder/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def download_file(url: str, dest: Path, expected_md5: Optional[str] = None) -> None:
    if dest.exists() and expected_md5:
        if file_md5(dest) == expected_md5:
            print(f"[dl] Using cached {dest.name} (MD5 verified)")
            return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"[dl] Downloading {url} -> {dest}")
    req = urllib.request.Request(url, headers={"User-Agent": "xiaomi4c-builder/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)
    if expected_md5:
        got = file_md5(tmp)
        if got != expected_md5:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"MD5 mismatch for {url}: got {got}, expected {expected_md5}")
    tmp.replace(dest)


def file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_keenetic_version(ver: str) -> Tuple[int, int, str, int, int, int]:
    """Parse e.g. '5.02.C.2.0-1' -> (5, 2, 'C', 2, 0, 1)."""
    m = re.match(r"^(\d+)\.(\d+)\.([A-Z])\.(\d+)\.(\d+)-(\d+)$", ver)
    if not m:
        raise ValueError(f"Unrecognized KeeneticOS version: {ver!r}")
    return (
        int(m.group(1)),
        int(m.group(2)),
        m.group(3),
        int(m.group(4)),
        int(m.group(5)),
        int(m.group(6)),
    )


def discover_latest_kn2212(channel: str = "stable") -> Tuple[str, str, str]:
    """Find latest KN-2212 firmware on osvault.keenetic.net for channel.
    Returns (url, version_str, label)."""
    root_html = http_get_text(OSVAULT_INDEX)
    branches = sorted(
        {m.group(1) for m in re.finditer(r'href="/KN-2212/(\d+\.\d+)/"', root_html)},
        key=lambda b: tuple(int(x) for x in b.split(".")),
        reverse=True,
    )
    if not branches:
        raise RuntimeError(f"No branches found at {OSVAULT_INDEX}")

    # Prefer exact versioned filenames like KN-2212_stable_5.2.2_5.02.C.2.0-1.bin
    pat = re.compile(
        rf'href="(/KN-2212/\d+\.\d+/KN-2212_{re.escape(channel)}_'
        r'(?:([^"_]+)_)?(\d+\.\d+\.[A-Z]\.\d+\.\d+-\d+)\.bin)"'
    )
    for branch in branches:
        b_html = http_get_text(f"{OSVAULT_INDEX}{branch}/")
        candidates = []
        for m in pat.finditer(b_html):
            rel_href, label, ver = m.group(1), m.group(2), m.group(3)
            candidates.append((parse_keenetic_version(ver), bool(label), rel_href, ver, label or ver))
        if candidates:
            candidates.sort(reverse=True)
            _, _, rel_href, ver, label = candidates[0]
            return f"https://osvault.keenetic.net{rel_href}", ver, label
    raise RuntimeError(f"No KN-2212 '{channel}' firmware found across branches {branches}")


# ---------------------------------------------------------------------------
# Binary Parsing & Patching Helpers
# ---------------------------------------------------------------------------
def slice_firmware(fw_bytes: bytes) -> Dict:
    if len(fw_bytes) < 0x180000 + 60:
        raise RuntimeError(f"Firmware too small: {len(fw_bytes)} bytes")
    if fw_bytes[-60:-56] != b"ZNBG":
        raise RuntimeError("Missing ZNBG trailer in firmware image")
    model_id, = struct.unpack("<I", fw_bytes[-56:-52])
    if model_id != MODEL_ID:
        raise RuntimeError(f"Unexpected ZNBG model ID: {model_id:#x} (expected {MODEL_ID:#x})")
    znbg_name = fw_bytes[-52:-4].rstrip(b"\x00").decode("ascii", errors="replace")

    ih_magic, _hcrc, _time, ih_size = struct.unpack(">IIII", fw_bytes[:16])
    if ih_magic != 0x27051956:
        raise RuntimeError(f"Invalid uImage magic: {ih_magic:#x}")

    sq_off = fw_bytes.find(b"hsqs", 0x100000)
    if sq_off == -1:
        raise RuntimeError("Could not locate SquashFS ('hsqs') superblock")
    sq_bytes_used = struct.unpack("<Q", fw_bytes[sq_off + 40 : sq_off + 48])[0]
    sq_end = len(fw_bytes) - 60
    if sq_off + sq_bytes_used > sq_end:
        raise RuntimeError("SquashFS extends past ZNBG trailer")

    return {
        "uimg_hdr": fw_bytes[:64],
        "ih_size": ih_size,
        "kcomp": fw_bytes[64 : 64 + ih_size],
        "sq_off": sq_off,
        "sq_bytes": fw_bytes[sq_off:sq_end],
        "sq_bytes_used": sq_bytes_used,
        "znbg_name": znbg_name,
    }


def patch_kernel(raw: bytearray) -> List[int]:
    """Apply the 4 verified Xiaomi 4C kernel patches. Returns list of patched offsets."""
    patched: List[int] = []

    def patch_unique(name: str, anchor: bytes, expect_off: int, expect: bytes, repl: bytes) -> None:
        pos = raw.find(anchor)
        if pos == -1:
            raise RuntimeError(f"Kernel anchor not found for '{name}' (upstream kernel changed?)")
        if raw.find(anchor, pos + 1) != -1:
            raise RuntimeError(f"Kernel anchor not unique for '{name}'")
        off = pos + expect_off
        if raw[off : off + len(expect)] != expect:
            raise RuntimeError(
                f"Kernel mismatch for '{name}' @ {off:#x}: "
                f"{raw[off:off+len(expect)].hex()} != {expect.hex()}"
            )
        for i, (old_b, new_b) in enumerate(zip(expect, repl)):
            if old_b != new_b:
                patched.append(off + i)
        raw[off : off + len(repl)] = repl
        print(f"[kernel] Patched {name} @ {off:#x}")

    # 1. mtd_partition "D-State" -> offset 0x00f50000, size 0x00020000, flags 0
    patch_unique(
        "D-State mtd_partition",
        bytes.fromhex("000010dc3a8000000000000000000100"),
        16,
        bytes.fromhex("000018dc3a8000000000000000000100"),
        bytes.fromhex("000018dc3a800000f500000002000000"),
    )
    # 2. mtd_partition "Config_2" -> offset 0x00f70000, size 0x00040000, flags 0
    patch_unique(
        "Config_2 mtd_partition",
        bytes.fromhex("000048dc3a8000000000000000000100"),
        16,
        bytes.fromhex("000054dc3a8000000000000000000100"),
        bytes.fromhex("000054dc3a800000f700000004000000"),
    )
    # 3. RAM size clamp: lui $a1, 0x0800 -> lui $a1, 0x0400 (128 MB -> 64 MB)
    patch_unique(
        "RAM clamp (128M->64M)",
        bytes.fromhex("ff023c2110a200010063242b104300030040141c00bf8f"),
        23,
        bytes.fromhex("0008053c"),
        bytes.fromhex("0004053c"),
    )
    # 4. Board/modem flag: sw $v0, 0x2150($v1) -> sw $zero, 0x2150($v1)
    patch_unique(
        "sw $v0->$zero, 0x2150($v1)",
        bytes.fromhex("00102b100400010002241400bf8f4380033c1000b08f"),
        22,
        bytes.fromhex("502162ac"),
        bytes.fromhex("502160ac"),
    )
    return sorted(patched)


def build_uimage(raw_kernel: bytes, orig_hdr: bytes) -> bytes:
    ih_magic, _hcrc, ih_time, _sz, ih_load, ih_ep, _dcrc, ih_os, ih_arch, ih_type, ih_comp = (
        struct.unpack(">IIIIIIIBBBB", orig_hdr[:32])
    )
    ih_name = orig_hdr[32:64]
    filters = [
        {
            "id": lzma.FILTER_LZMA1,
            "dict_size": 8 * 1024 * 1024,
            "lc": 3,
            "lp": 0,
            "pb": 2,
            "mode": lzma.MODE_NORMAL,
            "nice_len": 273,
            "mf": lzma.MF_BT4,
            "depth": 0,
        }
    ]
    comp = lzma.compress(raw_kernel, format=lzma.FORMAT_ALONE, filters=filters)
    if comp[:5] != b"\x5d\x00\x00\x80\x00":
        raise RuntimeError(f"Unexpected LZMA props: {comp[:5].hex()}")
    comp = comp[:5] + struct.pack("<Q", len(raw_kernel)) + comp[13:]
    if lzma.decompress(comp) != raw_kernel:
        raise RuntimeError("Kernel LZMA round-trip failed")

    dcrc = zlib.crc32(comp) & 0xFFFFFFFF
    hdr_zero = struct.pack(
        ">IIIIIIIBBBB",
        ih_magic, 0, ih_time, len(comp), ih_load, ih_ep, dcrc,
        ih_os, ih_arch, ih_type, ih_comp,
    ) + ih_name
    hcrc = zlib.crc32(hdr_zero) & 0xFFFFFFFF
    uimg = hdr_zero[:4] + struct.pack(">I", hcrc) + hdr_zero[8:] + comp
    if len(uimg) > TLV_OFFSET:
        raise RuntimeError(f"Rebuilt uImage ({len(uimg)} B) exceeds TLV offset ({TLV_OFFSET} B)")
    return uimg


def build_tlv(version_str: str, components_csv: str) -> bytes:
    def entry(t1: int, t2: int, val: bytes) -> bytes:
        pad = (8 - (len(val) % 8)) % 8
        return struct.pack(">HHI", t1, t2, len(val)) + val + (b"\x00" * pad)

    body = b"".join([
        entry(1, 5, struct.pack(">I", ROOTFS_OFFSET - TLV_OFFSET)),
        entry(1, 6, struct.pack(">I", FW_PAYLOAD_SIZE)),
        entry(1, 7, struct.pack(">I", 0x000000FF)),
        entry(0, 3, b"0x12228000"),
        entry(0, 1, b"KN-2212"),
        entry(0, 4, b"Custom Rebuild"),
        entry(0, 5, b"Xiaomi 4C (KN-2212)"),
        entry(0, 8, b"KN"),
        entry(0, 13, b"Custom Rebuild"),
        entry(0, 14, b"unofficial"),
        entry(0, 15, b"Xiaomi 4C"),
        entry(0, 16, b"https://support.keenetic.com"),
        entry(0, 17, version_str.encode("ascii")),
        entry(0, 18, components_csv.encode("ascii")),
    ])
    hdr_zero = b"TLV.NDM." + b"\x00\x00\x00\x00" + struct.pack(">I", len(body))
    crc = zlib.crc32(hdr_zero + body) & 0xFFFFFFFF
    tlv = b"TLV.NDM." + struct.pack(">II", crc, len(body)) + body
    if len(tlv) > (ROOTFS_OFFSET - TLV_OFFSET):
        raise RuntimeError(f"TLV block too large: {len(tlv)}")
    return tlv


def elf_section_info(path: Path, sec_name: str) -> Tuple[int, int]:
    rr = subprocess.run(["readelf", "-S", "-W", str(path)], capture_output=True, text=True, check=True)
    for line in rr.stdout.splitlines():
        line = line.strip()
        if not line.startswith("[") or line.startswith("[Nr]"):
            continue
        parts = line.split("]", 1)[1].split()
        if parts[0] == sec_name:
            return int(parts[3], 16), int(parts[4], 16)
    raise RuntimeError(f"Section {sec_name} not found in {path}")


def check_rtsoc_compat(rtsoc_path: Path, raw_kernel: bytes) -> str:
    """Verify vermagic and all undefined symbols of rtsoc_eth.ko exist in target kernel."""
    km = re.search(rb"Linux version ([^ \x00]+)", raw_kernel)
    if not km:
        raise RuntimeError("Could not detect Linux version string in target kernel")
    kver = km.group(1).decode("ascii")

    rm = subprocess.run(
        ["readelf", "-p", ".modinfo", str(rtsoc_path)],
        capture_output=True, text=True, check=True,
    )
    vm_match = re.search(r"vermagic=(\S+)", rm.stdout)
    if not vm_match:
        raise RuntimeError("Could not read vermagic from rtsoc_eth.ko")
    if vm_match.group(1) != kver:
        raise RuntimeError(
            f"Kernel version mismatch! target={kver!r}, rtsoc_eth.ko vermagic={vm_match.group(1)!r}"
        )

    rn = subprocess.run(["nm", "-u", str(rtsoc_path)], capture_output=True, text=True, check=True)
    syms = [l.split()[-1] for l in rn.stdout.splitlines() if l.strip()]
    missing = [s for s in syms if (b"\x00" + s.encode("ascii") + b"\x00") not in raw_kernel]
    if missing:
        raise RuntimeError(f"rtsoc_eth.ko has missing kernel symbols in target {kver}: {missing}")
    print(f"[ko] rtsoc_eth.ko verified against {kver}: {len(syms)} undef syms, 0 missing")
    return kver


def patch_phr_ko(phr_path: Path) -> List[int]:
    """Patch Xiaomi 4C LEDs & reset button GPIOs using position-independent .text anchor."""
    sec_off, sec_sz = elf_section_info(phr_path, ".text")
    data = bytearray(phr_path.read_bytes())
    text = bytes(data[sec_off : sec_off + sec_sz])
    pos = text.find(PHR_OLD_BLOCK)
    if pos == -1:
        raise RuntimeError("phr.ko GPIO patch signature not found (upstream phr.ko changed?)")
    if text.find(PHR_OLD_BLOCK, pos + 1) != -1:
        raise RuntimeError("phr.ko GPIO patch signature not unique")
    abs_pos = sec_off + pos
    diffs = [
        abs_pos + i
        for i, (a, b) in enumerate(zip(PHR_OLD_BLOCK, PHR_NEW_BLOCK))
        if a != b
    ]
    data[abs_pos : abs_pos + len(PHR_NEW_BLOCK)] = PHR_NEW_BLOCK
    phr_path.write_bytes(data)
    print(f"[ko] Patched phr.ko ({len(diffs)} bytes) @ .text+{pos:#x}")
    return diffs


def patch_main_js(stage: Path) -> Path:
    """Locate usr/share/htdocs_/main-*.js dynamically and blank 3 update/notes RPC constants."""
    cands = sorted((stage / "usr/share/htdocs_").glob("main-*.js"))
    if not cands:
        raise RuntimeError("No usr/share/htdocs_/main-*.js bundle found")
    # Pick the bundle containing the RPC constants
    target = None
    for p in cands:
        txt = p.read_text(encoding="utf-8")
        if '"components.list"' in txt and '"components.list-sandboxes"' in txt:
            target = p
            break
    if target is None:
        raise RuntimeError(f"Could not locate main bundle with RPC constants among {cands}")

    txt = target.read_text(encoding="utf-8")
    for rpc in ["components.list", "components.list-sandboxes", "webhelp.release-notes"]:
        # Match minified variable assignment (e.g. Ope="components.list") without touching arrays
        pat = re.compile(rf'([A-Za-z_$][\w$]*=)"{re.escape(rpc)}"')
        matches = list(pat.finditer(txt))
        if len(matches) != 1:
            raise RuntimeError(
                f"Expected 1 assignment for '{rpc}' in {target.name}, got {len(matches)}"
            )
        txt = pat.sub(r'\1""', txt, count=1)
    target.write_text(txt, encoding="utf-8")
    print(f"[js] Blanked 3 RPC constants in {target.name}")
    return target


def extract_sqfs(sq_path: Path, out_dir: Path, unsquashfs: str) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    # -no-xattrs prevents duplicate xattr FATAL ERROR in mksquashfs on xattr-capable
    # filesystems (e.g. ext4 on GitHub ubuntu-latest); xattrs are re-applied cleanly
    # from the source SquashFS via dump_pf_text() + mksquashfs -pf.
    # Ignore non-zero return caused by non-root mknod (restored via pseudo-file).
    subprocess.run(
        [unsquashfs, "-f", "-no-xattrs", "-no-progress", "-d", str(out_dir), str(sq_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def dump_pf_text(sq_path: Path, tmp_pf: Path, unsquashfs: str) -> List[str]:
    subprocess.run(
        [unsquashfs, "-no-progress", "-pf", str(tmp_pf), str(sq_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    raw = tmp_pf.read_bytes()
    pos = raw.find(b"\n#\n")
    if pos == -1:
        raise RuntimeError(f"Failed to find pseudo-file text boundary in {tmp_pf}")
    return raw[:pos].decode("utf-8").splitlines()


def parse_lln(sq_path: Path, unsquashfs: str) -> Tuple[Dict, Dict, Dict]:
    r = subprocess.run([unsquashfs, "-lln", str(sq_path)], capture_output=True, text=True, check=True)
    devs, dirs, others = {}, {}, {}
    for line in r.stdout.splitlines():
        if not line:
            continue
        toks = line.split()
        if len(toks) < 6:
            continue
        if line[0] in ("c", "b"):
            majmin = toks[2] if ("," in toks[2] and not toks[2].endswith(",")) else toks[2] + toks[3]
            devs[toks[-1]] = (toks[0], toks[1], majmin)
        elif line[0] == "d":
            dirs[toks[-1]] = (toks[0], toks[1])
        else:
            path = toks[toks.index("->") - 1] if (line[0] == "l" and "->" in toks) else toks[-1]
            others[path] = (toks[0], toks[1])
    return devs, dirs, others


# ---------------------------------------------------------------------------
# Main Build & Verification
# ---------------------------------------------------------------------------
def build_and_verify(
    target_bin: Path,
    ref_bin: Path,
    out_dir: Path,
    block_size: int,
    unsquashfs: str,
    mksquashfs: str,
) -> Dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="x4c_build_") as td:
        tmp = Path(td)
        target_bytes = target_bin.read_bytes()
        ref_bytes = ref_bin.read_bytes()
        t_info = slice_firmware(target_bytes)
        r_info = slice_firmware(ref_bytes)

        # Write sliced squashfs archives
        t_sq = tmp / "target.sqfs"
        r_sq = tmp / "ref.sqfs"
        t_sq.write_bytes(t_info["sq_bytes"])
        r_sq.write_bytes(r_info["sq_bytes"])

        # 1. Patch kernel
        raw_k = bytearray(lzma.decompress(t_info["kcomp"]))
        raw_k_orig = bytes(raw_k)
        k_patch_offs = patch_kernel(raw_k)
        uimg = build_uimage(bytes(raw_k), t_info["uimg_hdr"])
        print(f"[kernel] Rebuilt uImage: {len(uimg)} B ({TLV_OFFSET - len(uimg)} B headroom)")

        # 2. Extract both rootfs trees
        stage = tmp / "stage_root"
        ref_root = tmp / "ref_root"
        extract_sqfs(t_sq, stage, unsquashfs)
        extract_sqfs(r_sq, ref_root, unsquashfs)

        # 3. Verify rtsoc_eth.ko compatibility against target kernel BEFORE patching
        rtsoc_matches = sorted(ref_root.glob("lib/modules/*/rtsoc_eth.ko"))
        if len(rtsoc_matches) != 1:
            raise RuntimeError(f"Expected 1 rtsoc_eth.ko in reference image, found {rtsoc_matches}")
        rtsoc_src = rtsoc_matches[0]
        kver = check_rtsoc_compat(rtsoc_src, raw_k_orig)

        # 4. Read dynamic version metadata from target etc/components.xml
        comp_path = stage / "etc/components.xml"
        tree = ET.parse(comp_path)
        root = tree.getroot()
        version_str = root.attrib["version"]
        sandbox = root.attrib.get("sandbox", "stable")
        title = root.findtext("title") or version_str
        print(f"[meta] Target KeeneticOS: {title} ({version_str}, sandbox={sandbox}, kernel={kver})")

        # 5. Remove unused files/dirs
        removed_count = 0
        candidates = list(REMOVED_PATHS)
        for pattern in REMOVED_GLOBS:
            for match in glob.glob(str(stage / pattern)):
                candidates.append(os.path.relpath(match, stage))
        for rel in sorted(set(candidates), key=lambda s: -len(s)):
            p = stage / rel
            if p.is_symlink() or p.is_file():
                p.unlink()
                removed_count += 1
            elif p.is_dir():
                shutil.rmtree(p)
                removed_count += 1
        print(f"[rootfs] Removed {removed_count} unused files/dirs")

        # 6. Copy /athn/dual_image/* from reference
        shutil.copytree(ref_root / "athn", stage / "athn")

        # 7. Patch lib/libndmCorePack.so (/proc/dual_image/ -> /athn/dual_image/)
        lib_path = stage / "lib/libndmCorePack.so"
        lib_raw = lib_path.read_bytes()
        di_cnt = lib_raw.count(b"/proc/dual_image/")
        if di_cnt != 5:
            raise RuntimeError(f"Expected 5 /proc/dual_image/ paths in libndmCorePack.so, got {di_cnt}")
        lib_path.write_bytes(lib_raw.replace(b"/proc/dual_image/", b"/athn/dual_image/"))
        print(f"[rootfs] Patched {di_cnt} /proc/dual_image/ paths in lib/libndmCorePack.so")

        # 8. Patch phr.ko & install reference 3-port rtsoc_eth.ko
        phr_path = stage / f"lib/modules/{kver}/phr.ko"
        phr_orig = phr_path.read_bytes()
        phr_diffs = patch_phr_ko(phr_path)
        shutil.copy2(rtsoc_src, stage / f"lib/modules/{kver}/rtsoc_eth.ko")

        # 9. Copy hardware/port config & root CA files
        for rel in REF_COPY_FILES:
            shutil.copy2(ref_root / rel, stage / rel)

        # 10. Update etc/components.xml (drop removed components, preserve target metadata)
        kept_names = []
        for comp in list(root.findall("component")):
            nm = comp.findtext("name")
            if nm in REMOVED_COMPONENTS:
                root.remove(comp)
            else:
                kept_names.append(nm)
        # Validate no kept component depends on a removed one
        for comp in root.findall("component"):
            deps = [d.strip() for d in (comp.findtext("depend") or "").split(",") if d.strip()]
            bad = [d for d in deps if d in REMOVED_COMPONENTS]
            if bad:
                print(f"[warn] Component '{comp.findtext('name')}' references removed depend(s): {bad}")
        tree.write(comp_path, encoding="utf-8", xml_declaration=True)
        # Normalize XML declaration to double quotes matching Keenetic
        xml_txt = comp_path.read_text(encoding="utf-8")
        if xml_txt.startswith("<?xml version='1.0' encoding='utf-8'?>"):
            comp_path.write_text(
                xml_txt.replace("<?xml version='1.0' encoding='utf-8'?>", '<?xml version="1.0" encoding="utf-8"?>', 1),
                encoding="utf-8",
            )
        components_csv = ",".join(sorted(kept_names))
        print(f"[rootfs] Updated etc/components.xml ({len(kept_names)} components kept)")

        # 11. Patch main-*.js dynamically
        patched_js = patch_main_js(stage)
        main_js_rel = str(patched_js.relative_to(stage))

        # 12. Update locale.{en,ru}.json and EULA disclaimers
        notice_en = (
            f"Unofficial custom rebuild of KeeneticOS {title} ({version_str}) for Xiaomi Router 4C "
            "based on Project Athens' Xiaomi 4C port and official KN-2212 firmware. "
            "Provided as-is without warranty or official Keenetic support."
        )
        notice_ru = (
            f"Неофициальная пересборка KeeneticOS {title} ({version_str}) для Xiaomi Router 4C "
            "на базе порта Project Athens и официальной прошивки KN-2212. "
            "Предоставляется «как есть», без гарантий и официальной поддержки Keenetic."
        )
        for lang, notice, upd_text in [
            ("en", notice_en, f"Unofficial {title} rebuild for Xiaomi 4C"),
            ("ru", notice_ru, f"Неофициальная сборка {title} для Xiaomi 4C"),
        ]:
            lp = stage / f"usr/share/htdocs_/assets/language/locale.{lang}.json"
            loc = json.loads(lp.read_text(encoding="utf-8"))
            loc["dashboard"]["card_system"]["auto-update"]["controller-operated"] = "custom rebuild"
            loc["dashboard"]["card_system"]["auto-update"]["label"] = "\u00a0"
            loc["dashboard"]["card_system"]["up-to-date"] = upd_text
            loc["dashboard"]["card_system"]["update-channel"]["label"] = "Xiaomi 4C"
            loc["system"]["components"]["auto-update"]["off"] = "custom rebuild"
            loc["system"]["components"]["auto-update"]["on"] = "custom rebuild"
            for ch, val in loc["system"]["components"]["sandboxes"].items():
                if isinstance(val, dict):
                    if "description-text" in val:
                        val["description-text"] = notice
                    if "option-text" in val:
                        val["option-text"] = f"{title} (KN-2212)"
            lp.write_text(json.dumps(loc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

        for eula_dir in sorted((stage / "usr/share/eula").glob("*")):
            if not eula_dir.is_dir():
                continue
            if (eula_dir / "en/README.md").exists():
                (eula_dir / "en/README.md").write_text(
                    f"# Unofficial KeeneticOS {title} Rebuild for Xiaomi Router 4C\n\n"
                    f"Based on `Xiaomi_4C_5.2_Beta_5.bin` (Project Athens) and official `KN-2212` `{version_str}`.\n"
                    "Provided as-is without warranty or official Keenetic support.\n"
                    "Do NOT install official KeeneticOS updates directly.\n"
                    "Unsigned image: flash via Breed (`Upgrade -> Generic -> Firmware`).\n",
                    encoding="utf-8",
                )
            if (eula_dir / "ru/README.md").exists():
                (eula_dir / "ru/README.md").write_text(
                    f"# Неофициальная пересборка KeeneticOS {title} для Xiaomi Router 4C\n\n"
                    f"Основана на `Xiaomi_4C_5.2_Beta_5.bin` (Project Athens) и официальной `KN-2212` `{version_str}`.\n"
                    "Предоставляется «как есть», без гарантий и официальной поддержки Keenetic.\n"
                    "Не устанавливайте официальные обновления KeeneticOS напрямую.\n"
                    "Образ не подписан: прошивайте через Breed (`Upgrade -> Generic -> Firmware`).\n",
                    encoding="utf-8",
                )

        # 13. Build clean text pseudo-file (devices + user.package xattrs)
        pf_lines = dump_pf_text(t_sq, tmp / "target.pf", unsquashfs)
        mksq_pf_lines = []
        dev_count = 0
        xattr_count = 0
        for line in pf_lines:
            if not line or line.startswith("#"):
                continue
            parts = line.split(" ")
            path, kind = parts[0], parts[1]
            if kind in ("C", "B"):
                mode, uid, gid, maj, minr = parts[3], parts[4], parts[5], parts[6], parts[7]
                mksq_pf_lines.append(f"{path} {kind.lower()} {mode} {uid} {gid} {maj} {minr}")
                dev_count += 1
            elif kind == "x":
                if os.path.lexists(stage / path):
                    mksq_pf_lines.append(f"{path} x {' '.join(parts[2:])}")
                    xattr_count += 1
        mksq_pf = tmp / "mksq.pf"
        mksq_pf.write_text("\n".join(mksq_pf_lines) + "\n", encoding="utf-8")
        print(f"[pf] {dev_count} dev nodes, {xattr_count} xattrs")

        # 14. Pack SquashFS
        sq_out = tmp / "out.sqfs"
        res = subprocess.run(
            [
                mksquashfs, str(stage), str(sq_out),
                "-comp", "xz",
                "-b", str(block_size),
                "-all-root",
                "-nopad",
                "-pf", str(mksq_pf),
                "-no-progress",
            ],
            capture_output=True, text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"mksquashfs failed ({res.returncode}):\n{res.stderr}")
        sq_bytes = sq_out.read_bytes()
        headroom = ROOTFS_MAX_SIZE - len(sq_bytes)
        print(
            f"[sqfs] bs={block_size}, size={len(sq_bytes)} B ({len(sq_bytes)/1048576:.3f} MiB), "
            f"headroom={headroom} B ({headroom/1024:.1f} KiB)"
        )
        if headroom < 0:
            raise RuntimeError(
                f"SquashFS exceeds 0xB80000 by {-headroom} bytes! Try --block-size 1048576."
            )

        # 15. Assemble image
        tlv = build_tlv(version_str, components_csv)
        znbg_name = f"KN-2212 {version_str}".encode("ascii")
        if len(znbg_name) > 48:
            raise RuntimeError(f"ZNBG name too long: {znbg_name!r}")
        img = bytearray()
        img += uimg + (b"\xff" * (TLV_OFFSET - len(uimg)))
        img += tlv + (b"\xff" * ((ROOTFS_OFFSET - TLV_OFFSET) - len(tlv)))
        img += sq_bytes + (b"\x00" * (ROOTFS_MAX_SIZE - len(sq_bytes)))
        assert len(img) == FW_PAYLOAD_SIZE
        inv_crc = (zlib.crc32(img) ^ 0xFFFFFFFF) & 0xFFFFFFFF
        img += b"ZNBG" + struct.pack("<I", MODEL_ID) + znbg_name.ljust(48, b"\x00") + struct.pack("<I", inv_crc)
        assert len(img) == 0xD0003C

        safe_title = re.sub(r"[^A-Za-z0-9._-]+", "_", title)
        out_bin = out_dir / f"Xiaomi_4C_{safe_title}_{version_str}.bin"
        out_bin.write_bytes(img)

        # 16. Round-trip verification
        print("[verify] Running full round-trip verification...")
        v_bytes = out_bin.read_bytes()
        assert len(v_bytes) == 0xD0003C
        # uImage
        v_magic, v_hcrc, _vt, v_sz, _vl, _ve, v_dcrc = struct.unpack(">IIIIIII", v_bytes[:28])
        assert v_magic == 0x27051956
        assert (zlib.crc32(v_bytes[:4] + b"\x00\x00\x00\x00" + v_bytes[8:64]) & 0xFFFFFFFF) == v_hcrc
        assert (zlib.crc32(v_bytes[64 : 64 + v_sz]) & 0xFFFFFFFF) == v_dcrc
        assert lzma.decompress(v_bytes[64 : 64 + v_sz]) == bytes(raw_k)
        # TLV
        assert v_bytes[TLV_OFFSET : TLV_OFFSET + 8] == b"TLV.NDM."
        tcrc, tlen = struct.unpack(">II", v_bytes[TLV_OFFSET + 8 : TLV_OFFSET + 16])
        tblk = v_bytes[TLV_OFFSET : TLV_OFFSET + 16 + tlen]
        assert (zlib.crc32(tblk[:8] + b"\x00\x00\x00\x00" + tblk[12:]) & 0xFFFFFFFF) == tcrc
        # SquashFS
        v_sq = tmp / "verify.sqfs"
        v_sq.write_bytes(v_bytes[ROOTFS_OFFSET:FW_PAYLOAD_SIZE])
        rs = subprocess.run([unsquashfs, "-s", str(v_sq)], capture_output=True, text=True, check=True)
        if rs.stderr.strip():
            raise RuntimeError(f"unsquashfs -s warning: {rs.stderr}")
        d_off, dr_off, o_off = parse_lln(t_sq, unsquashfs)
        d_new, dr_new, o_new = parse_lln(v_sq, unsquashfs)
        assert d_off == d_new, "Device node mismatch!"
        assert all(dr_off[k] == dr_new[k] for k in set(dr_off) & set(dr_new)), "Dir mode mismatch!"
        assert all(o_off[k] == o_new[k] for k in set(o_off) & set(o_new)), "File/symlink mode mismatch!"

        pf_new = dump_pf_text(v_sq, tmp / "verify.pf", unsquashfs)
        x_old = {l for l in pf_lines if " x " in l}
        x_new = {l for l in pf_new if " x " in l}
        assert len(x_new - x_old) == 0, "Unexpected extra xattrs!"

        v_root = tmp / "verify_root"
        extract_sqfs(v_sq, v_root, unsquashfs)
        # No leftover /proc/dual_image in executables/libs
        for sub in ["bin", "sbin", "usr/bin", "usr/sbin", "lib", "usr/lib"]:
            base = v_root / sub
            if not base.exists():
                continue
            for p in base.rglob("*"):
                if p.is_file() and not p.is_symlink():
                    if b"/proc/dual_image" in p.read_bytes():
                        raise RuntimeError(f"Leftover /proc/dual_image reference in {p}")
        assert (v_root / "lib/libndmCorePack.so").read_bytes().count(b"/athn/dual_image/") == 5
        assert len((v_root / f"lib/modules/{kver}/phr.ko").read_bytes()) == len(phr_orig)
        assert (v_root / f"lib/modules/{kver}/rtsoc_eth.ko").read_bytes() == rtsoc_src.read_bytes()
        ET.parse(v_root / "etc/components.xml")
        for lg in ("en", "ru"):
            json.loads((v_root / f"usr/share/htdocs_/assets/language/locale.{lg}.json").read_text(encoding="utf-8"))
        if shutil.which("node"):
            subprocess.run(["node", "--check", str(v_root / main_js_rel)], check=True)
        # ZNBG trailer
        tr = v_bytes[FW_PAYLOAD_SIZE:]
        assert tr[:4] == b"ZNBG"
        assert struct.unpack("<I", tr[56:60])[0] == ((zlib.crc32(v_bytes[:FW_PAYLOAD_SIZE]) ^ 0xFFFFFFFF) & 0xFFFFFFFF)

        md5 = file_md5(out_bin)
        sha256 = file_sha256(out_bin)
        (out_dir / f"{out_bin.name}.md5").write_text(f"{md5}  {out_bin.name}\n", encoding="ascii")
        (out_dir / f"{out_bin.name}.sha256").write_text(f"{sha256}  {out_bin.name}\n", encoding="ascii")

        meta = {
            "output_file": out_bin.name,
            "version": version_str,
            "title": title,
            "sandbox": sandbox,
            "kernel": kver,
            "size_bytes": len(v_bytes),
            "md5": md5,
            "sha256": sha256,
            "uimage_bytes": len(uimg),
            "uimage_headroom": TLV_OFFSET - len(uimg),
            "kernel_diff_bytes": len(k_patch_offs),
            "phr_diff_bytes": len(phr_diffs),
            "squashfs_block_size": block_size,
            "squashfs_bytes": len(sq_bytes),
            "squashfs_headroom": headroom,
            "components_kept": len(kept_names),
            "files_removed": removed_count,
            "dev_nodes_verified": len(d_new),
            "xattrs_preserved": len(x_new),
            "main_js_patched": main_js_rel,
            "znbg_name": znbg_name.decode("ascii"),
            "znbg_inv_crc32": f"{inv_crc:#x}",
        }
        (out_dir / "build-info.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        print(f"[ok] Built & verified {out_bin} (MD5 {md5})")
        return meta


def main() -> int:
    ap = argparse.ArgumentParser(description="Rebuild Xiaomi 4C KeeneticOS firmware from KN-2212")
    ap.add_argument("--channel", choices=["stable", "preview", "draft"], default="stable")
    ap.add_argument("--target-url", default="", help="Official KN-2212 .bin URL (optional; auto-discovers if omitted)")
    ap.add_argument("--target-file", default="", help="Local KN-2212 .bin path (skips download)")
    ap.add_argument("--ref-url", default=DEFAULT_REF_URL)
    ap.add_argument("--ref-file", default="", help="Local Xiaomi_4C_5.2_Beta_5.bin path")
    ap.add_argument("--ref-md5", default=DEFAULT_REF_MD5)
    ap.add_argument("--cache-dir", default=".cache/fw")
    ap.add_argument("--out-dir", default="dist")
    ap.add_argument("--block-size", type=int, default=524288, choices=[262144, 524288, 1048576])
    ap.add_argument("--unsquashfs", default="unsquashfs")
    ap.add_argument("--mksquashfs", default="mksquashfs")
    ap.add_argument("--check-only", action="store_true", help="Only discover latest KN-2212 version and print JSON")
    ap.add_argument("--github-output", default="", help="Write key=value outputs for GitHub Actions")
    args = ap.parse_args()

    cache = Path(args.cache_dir)
    if args.target_file:
        target_bin = Path(args.target_file)
        t_url, t_ver, t_label = str(target_bin), "", ""
    elif args.target_url:
        t_url = args.target_url
        m = re.search(r"(\d+\.\d+\.[A-Z]\.\d+\.\d+-\d+)", t_url)
        t_ver = m.group(1) if m else "unknown"
        t_label = t_ver
        target_bin = cache / Path(t_url).name
    else:
        t_url, t_ver, t_label = discover_latest_kn2212(args.channel)
        target_bin = cache / Path(t_url).name

    if args.check_only:
        info = {"url": t_url, "version": t_ver, "label": t_label, "tag": f"kn2212-{t_ver}"}
        print(json.dumps(info, indent=2))
        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as f:
                for k, v in info.items():
                    f.write(f"{k}={v}\n")
        return 0

    if not args.target_file:
        download_file(t_url, target_bin)
    if args.ref_file:
        ref_bin = Path(args.ref_file)
    else:
        ref_bin = cache / "Xiaomi_4C_5.2_Beta_5.bin"
        download_file(args.ref_url, ref_bin, expected_md5=args.ref_md5 or None)

    meta = build_and_verify(
        target_bin=target_bin,
        ref_bin=ref_bin,
        out_dir=Path(args.out_dir),
        block_size=args.block_size,
        unsquashfs=args.unsquashfs,
        mksquashfs=args.mksquashfs,
    )
    meta["source_url"] = t_url
    meta["tag"] = f"kn2212-{meta['version']}"
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as f:
            for k, v in meta.items():
                f.write(f"{k}={v}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
