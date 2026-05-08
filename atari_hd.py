#!/usr/bin/env python3
"""atari_hd.py - build Atari ST hard disk images for the SidecarTridge
Multi-device drives emulator.

Produces a hard disk image in one of three on-disk layouts:
  1) AHDI     - native Atari (no MBR); AHDI partition table at sector 0.
                Up to 4 partitions (primary slots only; no XGM chain in v1).
  2) PPDRIVER - PPera TOS&DOS hybrid; DOS MBR + dual BPB per partition
                (DOS at firstLBA, TOS at firstLBA+1) with OEM "PPGDODBC".
                Up to 4 partitions (MBR primary slots only).
  3) HDDRIVER - HDDRIVER TOS&DOS hybrid; DOS MBR (slots 0,1) + AHDI overlap
                markers (slots 2,3) + dual BPB per partition. Up to 2
                partitions (the overlap trick uses the same bytes MBR
                slots 2/3 would occupy).

The FAT16 filesystem is produced by a pure-Python writer (no external
binaries). The script also assembles the partition table, the hybrid
BPBs, and the outer image bytes.

Inspired by Hatari's tools/atari-hd-image.sh but rewritten in Python and
extended with the hybrid layouts used by real Atari hard disk drivers.

Usage: interactive. Run with no arguments.
"""

import argparse
import hashlib
import os
import struct
import sys
import tempfile
from dataclasses import dataclass, field
from typing import List, Optional

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

SECTOR_SIZE = 512
MIB = 1024 * 1024

# Layout ids
FORMAT_AHDI = "AHDI"
FORMAT_PPDRIVER = "PPDRIVER"
FORMAT_HDDRIVER = "HDDRIVER"

# Limits
MIN_IMAGE_MB = 2              # absolute floor; mkfs.vfat refuses smaller
# FAT16 theoretical ceiling with 32 KB clusters; only reachable on
# Falcon TOS 4.x (which supports bps=16384/32768). On ST/STE/Mega ST/TT
# (TOS 1.04 - 3.x) the practical ceiling is the hybrid cap below.
MAX_PARTITION_MB = 2048
MIN_PARTITION_MB = 2

# AHDI partition-size caps imposed by the TOS kernel's BGM handling. These
# are only enforced on the AHDI path (the hybrid formats use their own
# caps below). "Strict" = TOS < 1.04 (520ST / 1040ST / Mega ST running the
# original TOS). Permissive = TOS 1.04 and later.
#
# The permissive cap was historically quoted as 512 MB (= 65536 logical
# sectors x 8192 bps) but TOS reads NSECTS as 16-bit unsigned, so the
# real ceiling is 65535 sectors -> 511.99 MB rounded down to 511. Real
# AHDI partitions of exactly 512 MB don't build in our pipeline (they
# trip the Hatari sector-doubling rule into bps=16384, which TOS
# 1.04 - 3.x doesn't support). Validated against the Atari Compendium
# notebook; see CLAUDE.md and HYBRID_MAX_PARTITION_MB below.
AHDI_MAX_PARTITION_MB_STRICT = 256   # TOS < 1.04 BGM cap
AHDI_MAX_PARTITION_MB = 511          # TOS 1.04+ BGM cap (was 512; off by one)

# GEM partition cap. AHDI 3.0 / Atari Compendium: ident=GEM strictly
# implies bps=512; ident=BGM strictly implies bps>512. The cap is the
# largest size that choose_logical_sector_size keeps at bps=512:
# clusters at spc=2 must stay <= 32765, so sec_512 <= 65530, i.e.
# <= 31.99 MB rounded down to 31. The literature commonly quotes
# "32 MB GEM" but a 32 MB partition lands at bps=1024 by the Hatari
# doubling rule, which makes it a BGM (mismatching the GEM ident).
# Mixing ident=GEM with bps>512 is malformed; AHDI / SCSI Tools and
# similar legacy drivers may corrupt past the first 32 MB of physical
# sectors. Validated against the Atari Compendium notebook (see
# CLAUDE.md).
AHDI_GEM_MAX_MB_STRICT = 16          # TOS < 1.04 GEM cap
AHDI_GEM_MAX_MB = 31                 # TOS 1.04+ GEM cap (was 32; off by one)

# Tighter cap on the AHDI BOOT (slot 0) partition when bootable mode
# is enabled: ICD's continuation IPL fails to recognize disks whose
# boot partition exceeds ~16 MB (validated empirically -- see
# diagnostic images diag_A_31mb_single.img + diag_D_512mb_match.img,
# both of which have a 31 MB GEM boot and refuse to boot, while
# diag_B_15mb_multi.img with a 15 MB GEM boot works fine). All real
# ICDFMT-formatted reference disks we've inspected use 14-15 MB
# boot partitions; ICD's own tooling avoids the boundary too. We
# don't know exactly which IPL field overflows, but 15 MB is safe
# and matches every working reference. Only enforced when
# ahdi_driver_path is set on the plan.
AHDI_BOOTABLE_BOOT_MAX_MB = 15

# Caps for the PPDRIVER / HDDRIVER dual-BPB hybrid layout. Both ends
# come from the TOS-side BPB, NOT the DOS view:
#   - MAX: TOS reads the partition's total-sectors-16 field (NSECTS) as
#     a 16-bit unsigned value (max 65535). At the maximum supported TOS
#     logical sector size of 8192 bytes (TOS 1.04 - 3.x; Falcon TOS 4.x
#     could go to 16384/32768 but isn't a target here), that's
#     65535 x 8192 = 511.99 MB, rounded down to 511 MB.
#   - MIN: the hybrid synthesis requires tos_bps >= 1024 (ratio >= 2).
#     The Hatari sector-doubling rule first reaches ratio=2 at
#     ~32 MB; below that, choose_logical_sector_size leaves bps=512
#     and synthesize_tos_bpb_from_dos512 rejects the plan.
# Validated against the Atari Compendium notebook; see CLAUDE.md.
HYBRID_MAX_PARTITION_MB = 511
HYBRID_MIN_PARTITION_MB = 32

# Hybrid (PPDRIVER / HDDRIVER) PRIMARY-slot cap. Empirical real-world
# constraint: real PPDRIVER and real HDDRIVER on Atari hardware fail
# to read primary partitions whose TOS BPB carries bps>4096. Logicals
# in the extended chain are unaffected (real reference images put
# 480 MB FAT16 logicals at bps=8192 and they work). The cause is
# inside the driver / IPL boot path, not in TOS itself.
#
# The math: choose_logical_sector_size keeps bps=4096 only while
# clusters_at_spc=2 <= 32765, i.e. sec_512 <= 524240, i.e. partition
# size <= 255 MB. At 256 MB exactly the doubling rule jumps to
# bps=8192, which is invalid for the primary slot.
#
# Derived from a side-by-side TOS-BPB comparison of a real PPDRIVER
# 1 GB raw dump (sole primary at 232 MB, bps=4096; 480 MB logical at
# bps=8192) against a 511 MB primary built by this tool that failed
# to read on real hardware. The same constraint applies to HDDRIVER
# (same hybrid TOS+DOS BPB structure; same driver class).
HYBRID_PRIMARY_MAX_MB = 255

# mkfs behavior: sectors per cluster fixed at 2 (matches Hatari's script and
# real HDDRIVER/PPDRIVER images we've seen on disk).
SECTORS_PER_CLUSTER = 2

# AHDI partition-table offsets inside sector 0
AHDI_SLOT0_OFFSET = 0x01C6
AHDI_SLOT1_OFFSET = 0x01D2
AHDI_SLOT2_OFFSET = 0x01DE
AHDI_SLOT3_OFFSET = 0x01EA
AHDI_ENTRY_SIZE = 12
AHDI_FLAG_EXISTENT = 0x01
AHDI_FLAG_BOOTABLE = 0x80
# AHDI 3.0 'hd_siz' field: total disk size in 512-byte sectors,
# 4 bytes big-endian. Documented but optional; modern drivers
# (HDDRIVER, ICD Pro) ignore it. We populate it on pure-AHDI images
# for byte-level fidelity with real AHDI tooling. NOT applicable to
# the hybrid layouts (PPDRIVER / HDDRIVER) -- the MBR partition
# table at 0x1BE..0x1FD overlaps these bytes.
AHDI_HD_SIZ_OFFSET = 0x01C2
# AHDI bad-sector-list pointer (BE u32). We always write 0 (no BSL).
AHDI_BSL_PTR_OFFSET = 0x01FA
# AHDI bootable sigword (last 2 bytes of sector 0). Patched so the
# 256-BE-word-sum of the whole sector mod 0x10000 == AHDI_BOOT_CHECKSUM.
AHDI_SIGWORD_OFFSET = 0x01FE
AHDI_BOOT_CHECKSUM = 0x1234

# ICD boot-sector asset: ICD Pro 6.5.5's real sector 0 (IPL bytes
# verbatim), extracted from a known-good ICD-formatted SD card. The
# IPL is partition-table-aware (it reads slot 0's firstLBA, mounts
# the FAT16 there, loads N consecutive sectors from cluster 2). Our
# bootable-AHDI writer patches in this image's hd_siz / partition
# table / sigword and leaves the IPL bytes untouched.
ICD_BOOT_SECTOR_ASSET = "assets/icd_boot_sector.bin"
ICD_BOOT_DRIVER_FILENAME = b"ICDBOOT "    # 8-byte FAT16 short-name
ICD_BOOT_DRIVER_EXT = b"SYS"               # 3-byte extension

# ICD's BPB-with-continuation-IPL template: extracted verbatim from
# the boot partition's first sector of TEST16MB_1PART_ORIGINAL.img
# (a real Atari-formatted bootable disk). The cold-boot flow is:
#   sector 0 IPL  ->  loads sector at slot-0 firstLBA  ->
#   continuation IPL inside the BPB walks the FAT16 root for the
#   8.3 name "ICDBOOT SYS" and loads its cluster chain.
# Without this asset, the boot partition's BPB is a vanilla
# MSWIN4.1 sector and the sector-0 IPL jumps into garbage --
# image looks correct on disk but never registers a HD driver.
ICD_BPB_TEMPLATE_ASSET = "assets/icd_bpb.bin"

# PPDRIVER boot-blob asset: 15 sectors (LBA 0..14) extracted from a
# real PPDRIVER 1GB reference image. Holds:
#   LBA 0       — MBR + IPL (sums to $1234, MBR sig 0x55AA preserved)
#   LBA 1       — secondary IPL (68000 BRA)
#   LBA 2..14   — bundled .PRG-format PPDRIVER driver
# LBA 15..62 (cylinder-alignment slack) stay zero; the existing
# sparse `truncate` covers that. Unlike ICD's recipe, no FAT-side
# work is needed -- the driver lives entirely in the pre-partition
# gap.
PP_BOOT_BLOB_ASSET = "assets/pp_boot_blob.bin"
PP_BOOT_BLOB_SECTORS = 15

# PPDRIVER's boot checksum adjustment word lives at byte offset
# 0x1BC..0x1BD of sector 0 (just before the MBR partition table).
# This is different from AHDI which puts the adjustment at
# 0x1FE..0x1FF (the AHDI sigword); PPDRIVER keeps 0x55AA at 0x1FE
# because it's a real MBR + bootable hybrid. Confirmed against
# 1GB-RAWDUMP.img.
MBR_BOOT_ADJUST_WORD_OFFSET = 0x01BC

# MBR partition-table offsets
MBR_P0_OFFSET = 0x01BE
MBR_SIGNATURE_OFFSET = 510
# Disk signature (Windows NT-style 4-byte ID). Real PPDRIVER images
# stamp a random value here; HDDRIVER leaves it at zero. We seed
# PPDRIVER's deterministically from plan inputs (same hash-of-inputs
# approach as the FAT16 volume_id) so output stays reproducible.
MBR_DISK_SIGNATURE_OFFSET = 0x01B8
MBR_SIGNATURE = bytes((0x55, 0xAA))

# BPB field offsets inside a boot sector (Hatari/DOS convention)
BPB_OEM_OFFSET = 3
BPB_OEM_LENGTH = 8
BPB_BYTES_PER_SEC_OFFSET = 11
BPB_SEC_PER_CLUS_OFFSET = 13
BPB_RESERVED_OFFSET = 14
BPB_FAT_COUNT_OFFSET = 16
BPB_ROOT_ENTRIES_OFFSET = 17
BPB_TOTAL_SEC16_OFFSET = 19
BPB_SEC_PER_FAT_OFFSET = 22

# CHS geometry baked into MBR partition entries. CHS is vestigial on
# MBR partition entries' CHS fields. AHDI disks are LBA-only and
# real Atari drivers ignore CHS; these constants only affect the
# MBR writer used by PPDRIVER / HDDRIVER hybrid output.
#
# Switched from 16 x 32 (Hatari atari-hd-image.sh convention) to the
# 255 x 63 PC standard so byte-output matches real PPDRIVER reference
# images (e.g. /Volumes/SIDECART/1GB-RAWDUMP.img where MBR P0 chs_end
# = 0x93 0x36 0x1d -> head=147, requiring 255-head geometry). LBA 63
# becomes the first valid post-MBR cylinder-aligned LBA, which is
# also where real PPDRIVER puts its first partition. Validated
# against the Atari Compendium notebook; see CLAUDE.md.
CHS_HEADS = 255
CHS_SECTORS_PER_TRACK = 63

# Sector size warning threshold (any size <= this goes through silently)
SECTOR_SIZE_WARN_THRESHOLD = 8192

# Per-format maximum partition count. TOS drive letters are C:..P: (14),
# which is the ceiling for every format once the extended chain is in play.
MAX_PARTITIONS = {
    FORMAT_AHDI: 14,       # up to 4 primary, rest via XGM chain
    FORMAT_PPDRIVER: 14,   # up to 4 primary, rest via MBR extended chain
    FORMAT_HDDRIVER: 14,   # 1 primary max, rest via MBR extended chain
}

# Per-format maximum of PRIMARY entries. Primary partitions occupy the
# first N root-sector slots directly. When the user wants more than a
# format's primary cap, the LAST available slot becomes an extended-chain
# link (XGM for AHDI, MBR extended container for PPERA/HDDRIVE) and the
# remaining partitions live as logicals inside that chain.
MAX_PRIMARY_PARTITIONS = {
    FORMAT_AHDI: 4,        # 4 AHDI root slots; slot 3 becomes XGM when N>4
    FORMAT_PPDRIVER: 4,    # full MBR primary use (each primary <= 255 MB);
                           # extended chain kicks in at N >= 5
    FORMAT_HDDRIVER: 1,    # HDDRIVER convention: one primary + AHDI marker
}

# Default image size (in MB) suggested to the user at the "Total image
# size" prompt. AHDI typically hosts smaller hobbyist disks; the hybrid
# TOS&DOS layouts are usually sized for real-world, multi-partition Atari
# drives so they default to 2 GB.
DEFAULT_IMAGE_MB = {
    FORMAT_AHDI: 256,
    FORMAT_PPDRIVER: 2048,
    FORMAT_HDDRIVER: 2048,
}

# MBR partition type bytes.
#
# FAT16 type: PPDRIVER and HDDRIVER both emit 0x06 (FAT16B / "BIGDOS";
# >= 32 MB) for their primary FAT16 partitions. Sub-32 MB partitions
# would conventionally be 0x04 (FAT16A); we don't generate those
# because the hybrid min cap is 32 MB. AHDI is unaffected (no MBR).
MBR_TYPE_FAT16 = 0x06
# MBR partition types we accept as FAT16-family primaries when loading
# an image. 0x04 = FAT16A (legacy < 32 MB), 0x06 = FAT16B (>= 32 MB,
# what this tool writes), 0x0E = FAT16 with LBA addressing. Other tools
# (mkdosfs, acsi2stm, ICD) emit any of these; recognising all three lets
# us load their output even though we only emit 0x06 ourselves.
MBR_FAT16_TYPES = (0x04, 0x06, 0x0E)
#
# Extended-container type: PPDRIVER uses 0x0F (Win95 LBA-addressable
# extended) to force LBA addressing on large disks. HDDRIVER uses
# 0x05 (CHS extended FAT16B). Real PPDRIVER and HDDRIVER images
# byte-mismatch on this single field; we honor each driver's choice.
# Validated against the Atari Compendium notebook; see CLAUDE.md.
MBR_TYPE_EXTENDED_LBA = 0x0F
MBR_TYPE_EXTENDED_CHS = 0x05
# Back-compat alias used by existing callers / tests; defaults to the
# LBA variant which is what build_ebr_sector also defaults to.
MBR_TYPE_EXTENDED = MBR_TYPE_EXTENDED_LBA
# Extended-container types the loader / walker recognises (either LBA
# or CHS) so we can read both PPDRIVER and HDDRIVER images.
MBR_EXTENDED_TYPES = (MBR_TYPE_EXTENDED_LBA, MBR_TYPE_EXTENDED_CHS)


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------

def mb_to_sectors_512(mb: int) -> int:
    return (mb * MIB) // SECTOR_SIZE


def _read_version() -> str:
    """Return atari-hd's version string from version.txt, located
    next to this file. Returns 'unknown' when the file is absent or
    unreadable so partial / unbundled checkouts don't crash on the
    --version flag and the TUI header line."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "version.txt")
    try:
        with open(path, "r", encoding="utf-8") as f:
            v = f.read().strip()
    except OSError:
        return "unknown"
    return v or "unknown"


def choose_logical_sector_size(partition_sectors_512: int) -> int:
    """Mirror Hatari's atari-hd-image.sh doubling rule: start at 512 bytes
    per logical sector with 2 sectors per cluster, double the logical sector
    size until cluster_count <= 32765.

    Returns a value from {512, 1024, 2048, 4096, 8192, 16384}."""
    clusters = partition_sectors_512 // SECTORS_PER_CLUSTER
    bps = 512
    while clusters > 32765:
        clusters //= 2
        bps *= 2
    return bps


def lba_to_chs(lba: int) -> tuple:
    """Convert an LBA to a (cylinder, head, sector) triple clamped to the
    classic MBR CHS range. Matches Hatari's atari-hd-image.sh."""
    max_lba = 1024 * CHS_HEADS * CHS_SECTORS_PER_TRACK
    if lba >= max_lba:
        return (1023, CHS_HEADS - 1, CHS_SECTORS_PER_TRACK)
    c = lba // (CHS_HEADS * CHS_SECTORS_PER_TRACK)
    h = (lba // CHS_SECTORS_PER_TRACK) % CHS_HEADS
    s = (lba % CHS_SECTORS_PER_TRACK) + 1
    return (c, h, s)


def pack_chs(c: int, h: int, s: int) -> bytes:
    return bytes((h & 0xFF, (s & 0x3F) | ((c >> 2) & 0xC0), c & 0xFF))


# --------------------------------------------------------------------------
# Partition-table writers
# --------------------------------------------------------------------------

def write_ahdi_entry(buf: bytearray, offset: int, flag: int, ident: bytes,
                     start_lba: int, size_sectors: int) -> None:
    """Write a 12-byte AHDI entry at `offset` inside `buf`.
       ident is exactly 3 bytes (e.g. b'GEM', b'BGM', b'XGM')."""
    if len(ident) != 3:
        raise ValueError("AHDI id must be 3 bytes")
    buf[offset] = flag & 0xFF
    buf[offset + 1:offset + 4] = ident
    buf[offset + 4:offset + 8] = start_lba.to_bytes(4, "big")
    buf[offset + 8:offset + 12] = size_sectors.to_bytes(4, "big")


def write_mbr_entry(buf: bytearray, offset: int, boot: int, part_type: int,
                    start_lba: int, sector_count: int,
                    rel_start_lba: Optional[int] = None) -> None:
    """Write a 16-byte MBR partition entry at `offset` inside `buf`.

    `start_lba` is the absolute LBA, used to compute the CHS fields.
    `rel_start_lba` is the value written into the start-LBA bytes at offset+8;
    it defaults to `start_lba`. Extended-chain EBR entries use
    rel_start_lba=relative-to-ebr / rel-to-container while CHS still comes
    from the absolute LBA — which matches what Linux fdisk / Windows write."""
    if rel_start_lba is None:
        rel_start_lba = start_lba
    c0, h0, s0 = lba_to_chs(start_lba)
    c1, h1, s1 = lba_to_chs(start_lba + sector_count - 1)
    buf[offset] = boot & 0xFF
    buf[offset + 1:offset + 4] = pack_chs(c0, h0, s0)
    buf[offset + 4] = part_type & 0xFF
    buf[offset + 5:offset + 8] = pack_chs(c1, h1, s1)
    buf[offset + 8:offset + 12] = rel_start_lba.to_bytes(4, "little")
    buf[offset + 12:offset + 16] = sector_count.to_bytes(4, "little")


def build_ebr_sector(logical_abs_start: int, logical_size: int,
                     ebr_abs_lba: int, ext_base_abs_lba: int,
                     next_ebr_abs_lba: Optional[int],
                     next_chain_size: int,
                     extended_type: int = MBR_TYPE_EXTENDED_LBA) -> bytes:
    """Build a 512-byte Extended Boot Record.

    EBR layout:
      - slot 0 at 0x1BE: the logical partition living behind THIS EBR.
        Its start-LBA field is RELATIVE to this EBR's own absolute LBA.
      - slot 1 at 0x1CE: pointer to the NEXT EBR in the chain, if any.
        Its start-LBA field is RELATIVE to the extended container's base
        (= the absolute LBA of the first EBR).
      - slots 2/3 left empty.
      - 0x55AA signature at byte 510.

    `extended_type` controls slot 1's type byte for the next-EBR link.
    PPDRIVER uses 0x0F (LBA); HDDRIVER uses 0x05 (CHS). Default 0x0F
    matches PPDRIVER and the test fixtures from epic-002.

    If `next_ebr_abs_lba` is None this is the last EBR in the chain and
    slot 1 is left zero.
    """
    buf = bytearray(SECTOR_SIZE)
    # Slot 0: the logical partition right behind this EBR.
    write_mbr_entry(buf, MBR_P0_OFFSET, boot=0x00, part_type=MBR_TYPE_FAT16,
                    start_lba=logical_abs_start, sector_count=logical_size,
                    rel_start_lba=logical_abs_start - ebr_abs_lba)
    # Slot 1: link to the next EBR, if the chain continues.
    if next_ebr_abs_lba is not None:
        write_mbr_entry(buf, MBR_P0_OFFSET + 16, boot=0x00,
                        part_type=extended_type,
                        start_lba=next_ebr_abs_lba,
                        sector_count=next_chain_size,
                        rel_start_lba=next_ebr_abs_lba - ext_base_abs_lba)
    buf[MBR_SIGNATURE_OFFSET:MBR_SIGNATURE_OFFSET + 2] = MBR_SIGNATURE
    return bytes(buf)


def xgm_container_bounds(plan: "ImagePlan") -> tuple:
    """(start_lba, size_sectors) for the AHDI XGM chain region: from the
    first sub-descriptor's LBA through the end of the last logical."""
    if not plan.has_extended:
        raise ValueError("plan has no XGM chain")
    first_logical = plan.partitions[plan.primary_count]
    last_logical = plan.partitions[-1]
    start = first_logical.ebr_lba
    end = last_logical.start_lba + last_logical.size_sectors
    return start, end - start


def build_root_sector_ahdi(plan: "ImagePlan") -> bytes:
    """Pure AHDI root sector: no MBR signature. Slots 0..primary_count-1
    hold direct partitions. When the plan has an XGM chain, the next slot
    (slot 3 in the N>4 case) becomes the XGM link pointing at the first
    sub-descriptor; its start/size describe the whole chain region.

    AHDI IDs: 'GEM' for partitions ≤16 MB, 'BGM' otherwise."""
    buf = bytearray(SECTOR_SIZE)
    ahdi_offsets = [AHDI_SLOT0_OFFSET, AHDI_SLOT1_OFFSET,
                    AHDI_SLOT2_OFFSET, AHDI_SLOT3_OFFSET]

    for i in range(plan.primary_count):
        part = plan.partitions[i]
        flag = AHDI_FLAG_EXISTENT | (AHDI_FLAG_BOOTABLE if i == 0 else 0)
        write_ahdi_entry(buf, ahdi_offsets[i], flag,
                         ahdi_partition_id(part.size_mb),
                         part.start_lba, part.size_sectors)

    if plan.has_extended:
        xgm_start, xgm_size = xgm_container_bounds(plan)
        write_ahdi_entry(buf, ahdi_offsets[plan.primary_count],
                         AHDI_FLAG_EXISTENT, b"XGM",
                         xgm_start, xgm_size)

    # AHDI 3.0 'hd_siz' field: total disk sectors in 4 bytes big-endian.
    # Optional / informational; modern drivers ignore it but we write
    # it for byte-level fidelity with real AHDI tooling.
    buf[AHDI_HD_SIZ_OFFSET:AHDI_HD_SIZ_OFFSET + 4] = (
        plan.image_sectors).to_bytes(4, "big")

    # NOTE: intentionally no 0x55AA signature (this is a pure-AHDI image).
    return bytes(buf)


def _be_word_sum(buf: bytes) -> int:
    """16-bit big-endian word sum of `buf`, mod 0x10000. AHDI ROM checks
    sector 0's word-sum equals AHDI_BOOT_CHECKSUM ($1234) as the
    "this disk is bootable" gate."""
    s = 0
    for i in range(0, len(buf), 2):
        s = (s + ((buf[i] << 8) | buf[i + 1])) & 0xFFFF
    return s


def patch_icd_boot_sector(plan: "ImagePlan") -> bytes:
    """Build a bootable AHDI sector 0 by loading ICD's real IPL from
    `assets/icd_boot_sector.bin` and overwriting only the geometry-
    dependent fields (hd_siz, partition table, BSL pointer, sigword).
    The IPL bytes (0x000..0x1C1) stay verbatim.

    The ICD IPL reads slot 0's firstLBA from the patched table, mounts
    the FAT16 at firstLBA, and loads consecutive sectors starting at
    cluster 2 (= the boot partition's data-area start). The on-disk
    invariant the IPL relies on -- ICDBOOT.SYS at cluster 2 -- is
    enforced by install_icdboot_sys() in the same build pipeline.
    """
    asset_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              ICD_BOOT_SECTOR_ASSET)
    with open(asset_path, "rb") as f:
        sector = bytearray(f.read())
    if len(sector) != SECTOR_SIZE:
        raise RuntimeError(
            f"ICD boot-sector asset is {len(sector)} bytes, expected "
            f"{SECTOR_SIZE} (path: {asset_path})")

    # 1. hd_siz @ 0x1C2..0x1C5 (BE u32) -- total disk sectors.
    sector[AHDI_HD_SIZ_OFFSET:AHDI_HD_SIZ_OFFSET + 4] = (
        plan.image_sectors).to_bytes(4, "big")

    # 2. AHDI partition slots @ 0x1C6..0x1F5: zero out then re-emit our
    # actual table (mirrors build_root_sector_ahdi's logic).
    ahdi_offsets = (AHDI_SLOT0_OFFSET, AHDI_SLOT1_OFFSET,
                    AHDI_SLOT2_OFFSET, AHDI_SLOT3_OFFSET)
    for off in ahdi_offsets:
        sector[off:off + AHDI_ENTRY_SIZE] = b"\x00" * AHDI_ENTRY_SIZE

    for i in range(plan.primary_count):
        part = plan.partitions[i]
        flag = AHDI_FLAG_EXISTENT | (AHDI_FLAG_BOOTABLE if i == 0 else 0)
        write_ahdi_entry(sector, ahdi_offsets[i], flag,
                         ahdi_partition_id(part.size_mb),
                         part.start_lba, part.size_sectors)

    if plan.has_extended:
        xgm_start, xgm_size = xgm_container_bounds(plan)
        write_ahdi_entry(sector, ahdi_offsets[plan.primary_count],
                         AHDI_FLAG_EXISTENT, b"XGM",
                         xgm_start, xgm_size)

    # 3. BSL pointer @ 0x1FA..0x1FD (BE u32) -- zero (we don't track
    # bad sectors).
    sector[AHDI_BSL_PTR_OFFSET:AHDI_BSL_PTR_OFFSET + 4] = b"\x00" * 4

    # 4. Sigword @ 0x1FE..0x1FF: chosen so the whole-sector word-sum
    # mod 0x10000 == AHDI_BOOT_CHECKSUM ($1234). Zero it first so the
    # partial sum is clean, then store the residual.
    sector[AHDI_SIGWORD_OFFSET:AHDI_SIGWORD_OFFSET + 2] = b"\x00\x00"
    needed = (AHDI_BOOT_CHECKSUM - _be_word_sum(sector)) & 0xFFFF
    sector[AHDI_SIGWORD_OFFSET] = (needed >> 8) & 0xFF
    sector[AHDI_SIGWORD_OFFSET + 1] = needed & 0xFF

    # Sanity: the patched sector now sums to AHDI_BOOT_CHECKSUM exactly.
    final_sum = _be_word_sum(sector)
    if final_sum != AHDI_BOOT_CHECKSUM:
        raise RuntimeError(
            f"patch_icd_boot_sector: sigword math broken "
            f"(got {final_sum:#06x}, want {AHDI_BOOT_CHECKSUM:#06x})")
    return bytes(sector)


def install_icdboot_sys(plan: "ImagePlan", driver_bytes: bytes,
                         progress=None) -> None:
    """Place `driver_bytes` at FAT cluster 2 of plan.partitions[0]
    (the boot partition) and update both FAT copies and the root
    directory so the file is reachable by the FAT16 conventions.

    Must run AFTER format_fat16 has written the empty filesystem to
    the boot partition (i.e. after build_image's Step 2). Mutates
    the image file in place.
    """
    def _emit(msg):
        if progress is not None:
            progress(msg)

    if not plan.partitions:
        raise RuntimeError("install_icdboot_sys: plan has no partitions")
    part = plan.partitions[0]

    # Read the partition's BPB (which format_fat16 just wrote) to get
    # the geometry we'll use for placement. We don't trust constants
    # here -- the geometry depends on partition size.
    bpb = read_sector(plan.image_path, part.start_lba)
    bps   = int.from_bytes(bpb[BPB_BYTES_PER_SEC_OFFSET:
                                BPB_BYTES_PER_SEC_OFFSET + 2], "little")
    spc   = bpb[BPB_SEC_PER_CLUS_OFFSET]
    resv  = int.from_bytes(bpb[BPB_RESERVED_OFFSET:
                                BPB_RESERVED_OFFSET + 2], "little")
    nfats = bpb[BPB_FAT_COUNT_OFFSET]
    nroot = int.from_bytes(bpb[BPB_ROOT_ENTRIES_OFFSET:
                                BPB_ROOT_ENTRIES_OFFSET + 2], "little")
    spfat = int.from_bytes(bpb[BPB_SEC_PER_FAT_OFFSET:
                                BPB_SEC_PER_FAT_OFFSET + 2], "little")
    if bps == 0 or spc == 0 or nfats == 0 or spfat == 0:
        raise RuntimeError(
            f"install_icdboot_sys: invalid BPB at LBA {part.start_lba} "
            f"(bps={bps} spc={spc} nfats={nfats} spfat={spfat})")

    fat_lba   = part.start_lba + resv
    root_lba  = fat_lba + nfats * spfat
    root_secs = (nroot * 32 + bps - 1) // bps
    data_lba  = root_lba + root_secs

    cluster_size = bps * spc
    n_clusters = (len(driver_bytes) + cluster_size - 1) // cluster_size
    if n_clusters < 1:
        raise RuntimeError("install_icdboot_sys: driver is empty")
    # Cluster 2 is the first data cluster; we use clusters 2..(1+n).
    last_cluster = 1 + n_clusters

    # Sanity: the partition has to be big enough to hold the driver.
    needed_data_bytes = n_clusters * cluster_size
    avail_data_bytes = (part.start_lba + part.size_sectors -
                         data_lba) * SECTOR_SIZE
    if needed_data_bytes > avail_data_bytes:
        raise RuntimeError(
            f"install_icdboot_sys: driver ({len(driver_bytes)} B / "
            f"{n_clusters} clusters) doesn't fit in boot partition's "
            f"data area ({avail_data_bytes} B available)")

    _emit(f"Installing ICDBOOT.SYS at cluster 2 "
          f"({n_clusters} clusters, {len(driver_bytes)} bytes)...")

    # Step 1: write the driver bytes at cluster 2 (zero-padded to the
    # last cluster boundary so we don't leave garbage in the tail).
    pad_bytes = needed_data_bytes - len(driver_bytes)
    with open(plan.image_path, "r+b") as f:
        f.seek(data_lba * SECTOR_SIZE)
        f.write(driver_bytes)
        if pad_bytes:
            f.write(b"\x00" * pad_bytes)

    # Step 2: patch FAT1 and FAT2 with the contiguous chain
    # 2 -> 3 -> ... -> last_cluster -> 0xFFFF.
    fat_size_bytes = spfat * bps
    new_fat = bytearray(fat_size_bytes)
    # Read the existing FAT1 first (so we preserve whatever
    # format_fat16 wrote for entries 0/1: media descriptor + EOC).
    with open(plan.image_path, "rb") as f:
        f.seek(fat_lba * SECTOR_SIZE)
        new_fat[:] = f.read(fat_size_bytes)

    for k in range(n_clusters - 1):
        c = 2 + k
        new_fat[c * 2:c * 2 + 2] = (c + 1).to_bytes(2, "little")
    new_fat[last_cluster * 2:last_cluster * 2 + 2] = b"\xff\xff"

    with open(plan.image_path, "r+b") as f:
        for fat_idx in range(nfats):
            f.seek((fat_lba + fat_idx * spfat) * SECTOR_SIZE)
            f.write(new_fat)

    # Step 3: write the root-directory entry at offset 0 of the root
    # area. 32 bytes total: name (8) + ext (3) + attr (1) + reserved
    # block (10, all zeros for our purposes) + cluster-low (2 at
    # offset 26) + size (4 at offset 28).
    entry = bytearray(32)
    entry[0:8]   = ICD_BOOT_DRIVER_FILENAME       # b"ICDBOOT "
    entry[8:11]  = ICD_BOOT_DRIVER_EXT             # b"SYS"
    # attr=0x20 (archive bit set) matches what real Atari ICDFMT
    # writes (TEST16MB_1PART_ORIGINAL.img reference). Earlier
    # revisions of this writer used 0x00 to match sd_card_icdpro.img,
    # but that image likely never cold-booted on its own (we
    # never confirmed it independently of an AUTO-loaded driver).
    entry[11]    = 0x20
    # offsets 12..25: NTRes, time/date fields. All zero matches the
    # reference image (ICD's ICDFMT writes them zero too).
    entry[26:28] = (2).to_bytes(2, "little")       # start cluster low
    entry[28:32] = len(driver_bytes).to_bytes(4, "little")

    with open(plan.image_path, "r+b") as f:
        f.seek(root_lba * SECTOR_SIZE)
        f.write(entry)


def stamp_icd_bpb_continuation(plan: "ImagePlan") -> None:
    """For AHDI bootable mode: replace the boot partition's first
    sector with ICD's BPB-plus-continuation-IPL template
    (assets/icd_bpb.bin). Without this, the sector-0 IPL jumps into
    a vanilla MSWIN4.1 BPB and lands in 68000-illegal bytes; the
    image looks structurally correct but never registers a HD
    driver on cold boot.

    Splice rules:
      - Bytes 0..0x0A (BRA + OEM)               -> from asset
        (the `60 2c` BRA.S is what makes the rest of the sector
        bootable code rather than a passive BPB header).
      - Bytes 0x0B..0x17 (standard FAT16 BPB header: bps, spc,
        resv, nfats, nroot, tot16, media, spfat) -> kept from
        whatever format_fat16 just wrote (so the IPL reads OUR
        partition's actual geometry at runtime).
      - Bytes 0x18..0x1FF (extended BPB fields hijacked into IPL
        code + filename literal "ICDBOOT SYS") -> from asset.

    Must run AFTER format_fat16 + install_icdboot_sys (which both
    read the standard BPB header to compute LBAs). The order
    install_icdboot_sys -> stamp_icd_bpb_continuation also
    matters for write safety: the install step computes data_lba
    from BPB fields, so the BPB must still have our format_fat16
    output when it runs.
    """
    asset_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              ICD_BPB_TEMPLATE_ASSET)
    with open(asset_path, "rb") as f:
        asset = f.read()
    if len(asset) != SECTOR_SIZE:
        raise RuntimeError(
            f"ICD BPB asset is {len(asset)} bytes, expected "
            f"{SECTOR_SIZE} (path: {asset_path})")

    if not plan.partitions:
        raise RuntimeError("stamp_icd_bpb_continuation: no partitions")
    part = plan.partitions[0]
    current = read_sector(plan.image_path, part.start_lba)

    new_bpb = bytearray(asset)
    # Preserve our partition's BPB header geometry (bps, spc, resv,
    # nfats, tot16, media, spfat) -- bytes 0x0B..0x17 -- but keep
    # the asset's nroot=256 at 0x11..0x12. Real ICDFMT-formatted
    # disks always emit nroot=256 for the boot partition (verified
    # against TEST16MB_1PART_ORIGINAL.img + sd_card_icdpro.img); if
    # ICD's continuation IPL has any hardcoded geometry, nroot is
    # the most likely candidate. The change shifts root_lba +
    # data_lba by 16 sectors but install_icdboot_sys reads the
    # patched BPB to compute cluster-2 LBA, so the FAT writer
    # places ICDBOOT.SYS at the correct (smaller) data_lba.
    new_bpb[0x0B:0x11] = current[0x0B:0x11]   # bps, spc, resv, nfats
    new_bpb[0x13:0x18] = current[0x13:0x18]   # tot16, media, spfat

    write_sector(plan.image_path, part.start_lba, bytes(new_bpb))


def build_xgm_descriptor_sector(logical_abs_start: int, logical_size: int,
                                logical_ident: bytes,
                                desc_abs_lba: int, xgm_base_abs_lba: int,
                                next_desc_abs_lba: Optional[int],
                                next_chain_size: int) -> bytes:
    """Build a 512-byte AHDI XGM sub-descriptor sector.

    Layout (mirrors the ICD / Atari native convention we reverse-
    engineered from working images):
      - AHDI slot 0 at 0x1C6: the logical partition behind this descriptor.
        Its start is RELATIVE to this descriptor's own absolute LBA (so
        it's typically just '1' -- the partition sits one sector after
        the descriptor).
      - AHDI slot 1 at 0x1D2: link to the next XGM sub-descriptor. Its
        start is RELATIVE to the XGM chain base (the absolute LBA of the
        first sub-descriptor). Omit when the chain ends.
      - Slots 2, 3 left empty.
      - No MBR signature.
    """
    buf = bytearray(SECTOR_SIZE)
    # Slot 0: logical partition.
    rel_start = logical_abs_start - desc_abs_lba
    write_ahdi_entry(buf, AHDI_SLOT0_OFFSET,
                     AHDI_FLAG_EXISTENT, logical_ident,
                     rel_start, logical_size)
    # Slot 1: link to next descriptor (if any).
    if next_desc_abs_lba is not None:
        write_ahdi_entry(buf, AHDI_SLOT1_OFFSET,
                         AHDI_FLAG_EXISTENT, b"XGM",
                         next_desc_abs_lba - xgm_base_abs_lba,
                         next_chain_size)
    return bytes(buf)


def extended_container_size(partitions: List["Partition"]) -> int:
    """Total physical sectors spanned by partitions[1:] together with their
    preceding EBR sectors. = sum(partition sizes) + N-1 EBR sectors."""
    if len(partitions) < 2:
        return 0
    last = partitions[-1]
    first_ebr = partitions[1].ebr_lba
    return (last.start_lba + last.size_sectors) - first_ebr


def extended_container_bounds(plan: "ImagePlan") -> tuple:
    """(start_lba, size_sectors) for the MBR extended container spanning
    every logical partition in `plan`. Undefined when plan.has_extended is
    False."""
    if not plan.has_extended:
        raise ValueError("plan has no extended container")
    first_logical = plan.partitions[plan.primary_count]
    last_logical = plan.partitions[-1]
    start = first_logical.ebr_lba
    end = last_logical.start_lba + last_logical.size_sectors
    return start, end - start


def build_root_sector_ppdriver(plan: "ImagePlan") -> bytes:
    """PPera TOS&DOS root sector.

    The first partition occupies MBR slot 0 as a FAT16B primary; any
    additional partitions live in the LBA-extended chain (MBR slot 1
    holds the type-0x0F container, the EBRs sit inside it). Older
    revisions of this tool put up to 4 primaries here, but multi-
    primary PPDRIVER images fail on real Atari hardware once a slot
    crosses ~256 MB -- the documented PPTOSDOS convention is single-
    primary + extended, which is what real PPDRIVER setup tools
    produce. The dual BPB per partition lives inside the partition
    itself, not here."""
    buf = bytearray(SECTOR_SIZE)

    for i in range(plan.primary_count):
        part = plan.partitions[i]
        # Real PPDRIVER leaves the MBR boot flag at 0x00 on the
        # primary slot -- PPDRIVER's IPL handles boot via the AHDI
        # convention, not the DOS-style boot bit. Verified against
        # 1GB-RAWDUMP.img (real PPDRIVER reference: P0 byte at 0x1BE
        # is 0x00). Setting 0x80 here would diverge from real-tool
        # output and may confuse PPDRIVER's runtime detection.
        write_mbr_entry(buf, MBR_P0_OFFSET + i * 16,
                        boot=0x00, part_type=MBR_TYPE_FAT16,
                        start_lba=part.start_lba,
                        sector_count=part.size_sectors)

    if plan.has_extended:
        ext_start, ext_size = extended_container_bounds(plan)
        # PPDRIVER uses LBA-addressable extended (0x0F) to force LBA
        # semantics on large disks; matches what real PPTOSDOS images
        # ship with.
        write_mbr_entry(buf, MBR_P0_OFFSET + plan.primary_count * 16,
                        boot=0x00, part_type=MBR_TYPE_EXTENDED_LBA,
                        start_lba=ext_start, sector_count=ext_size)

    # PPDRIVER stamps a 4-byte disk signature at MBR offset 0x1B8.
    # Real PPDRIVER images use a random value; we seed deterministically
    # from plan inputs so output is byte-stable across runs. HDDRIVER
    # leaves this field at zero (matched by build_root_sector_hddriver).
    buf[MBR_DISK_SIGNATURE_OFFSET:MBR_DISK_SIGNATURE_OFFSET + 4] = (
        _ppdriver_disk_signature(plan))

    buf[MBR_SIGNATURE_OFFSET:MBR_SIGNATURE_OFFSET + 2] = MBR_SIGNATURE
    return bytes(buf)


def _load_pp_boot_blob() -> bytes:
    """Load the bundled PPDRIVER boot-blob asset. 15 sectors of real
    PPDRIVER bytes (LBA 0..14 of a known-good reference image), so
    we don't have to re-implement the IPL or the .PRG-format driver
    -- we ship Putnik's bytes verbatim and only patch the partition
    table + disk signature on the way out."""
    asset_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              PP_BOOT_BLOB_ASSET)
    with open(asset_path, "rb") as f:
        blob = f.read()
    expected = PP_BOOT_BLOB_SECTORS * SECTOR_SIZE
    if len(blob) != expected:
        raise RuntimeError(
            f"PPDRIVER boot-blob asset is {len(blob)} bytes, expected "
            f"{expected} ({PP_BOOT_BLOB_SECTORS} sectors); path: "
            f"{asset_path}")
    return blob


def patch_pp_boot_sector(plan: "ImagePlan") -> bytes:
    """Build a bootable PPDRIVER sector 0 by loading the bundled boot
    blob and overwriting only the partition-specific fields:

      0x1B8..0x1BB  disk signature  (deterministic from plan inputs)
      0x1BC..0x1BD  $1234 adjust word (computed last)
      0x1BE..0x1FD  MBR partition table (slot 0 = primary, slot 1 =
                    optional extended container)
      0x1FE..0x1FF  MBR signature 0x55AA (already in the asset)

    The IPL bytes 0x000..0x1B7 stay verbatim. PPDRIVER's IPL reads
    its own MBR table to find the boot partition, then chains into
    the secondary IPL at LBA 1 and the .PRG-format driver at LBA 2 --
    none of which depend on partition-table content beyond the
    standard MBR layout we're patching in.
    """
    blob = _load_pp_boot_blob()
    sector = bytearray(blob[:SECTOR_SIZE])

    # 1. Disk signature (matches what build_root_sector_ppdriver writes
    # for non-bootable PPDRIVER -- same plan -> same signature).
    sector[MBR_DISK_SIGNATURE_OFFSET:MBR_DISK_SIGNATURE_OFFSET + 4] = (
        _ppdriver_disk_signature(plan))

    # 2. MBR partition table: zero out then re-emit our actual entries.
    # Mirrors build_root_sector_ppdriver's logic exactly so bootable
    # vs. non-bootable PPDRIVER images agree on the table layout.
    for i in range(4):
        off = MBR_P0_OFFSET + i * 16
        sector[off:off + 16] = b"\x00" * 16

    for i in range(plan.primary_count):
        part = plan.partitions[i]
        write_mbr_entry(sector, MBR_P0_OFFSET + i * 16,
                        boot=0x00, part_type=MBR_TYPE_FAT16,
                        start_lba=part.start_lba,
                        sector_count=part.size_sectors)

    if plan.has_extended:
        ext_start, ext_size = extended_container_bounds(plan)
        write_mbr_entry(sector, MBR_P0_OFFSET + plan.primary_count * 16,
                        boot=0x00, part_type=MBR_TYPE_EXTENDED_LBA,
                        start_lba=ext_start, sector_count=ext_size)

    # 3. MBR signature (preserved from asset; assert just in case
    # someone's blob was corrupted).
    if (sector[MBR_SIGNATURE_OFFSET:MBR_SIGNATURE_OFFSET + 2]
            != MBR_SIGNATURE):
        raise RuntimeError(
            "PPDRIVER boot-blob asset is missing the 0x55AA MBR "
            "signature at offset 0x1FE -- corrupted asset?")

    # 4. $1234 adjust word at 0x1BC..0x1BD. Zero it first, sum the
    # rest of the sector, then write the residual.
    sector[MBR_BOOT_ADJUST_WORD_OFFSET:
           MBR_BOOT_ADJUST_WORD_OFFSET + 2] = b"\x00\x00"
    needed = (AHDI_BOOT_CHECKSUM - _be_word_sum(sector)) & 0xFFFF
    sector[MBR_BOOT_ADJUST_WORD_OFFSET] = (needed >> 8) & 0xFF
    sector[MBR_BOOT_ADJUST_WORD_OFFSET + 1] = needed & 0xFF

    final_sum = _be_word_sum(sector)
    if final_sum != AHDI_BOOT_CHECKSUM:
        raise RuntimeError(
            f"patch_pp_boot_sector: adjust-word math broken "
            f"(got {final_sum:#06x}, want {AHDI_BOOT_CHECKSUM:#06x})")
    return bytes(sector)


def install_pp_driver_blob(plan: "ImagePlan") -> None:
    """Write the PPDRIVER pre-partition driver bytes (LBA 1..14)
    verbatim from the asset to the image. Sector 0 is patched and
    written separately by patch_pp_boot_sector + write_sector. The
    LBA 1..14 region is partition-table-agnostic -- it's a self-
    contained 68000 IPL stub plus a .PRG-format driver -- so we
    don't have to patch anything on the way through.

    LBA 15..62 (cylinder-alignment slack) stay zero from the
    initial sparse `truncate`; no write needed.
    """
    blob = _load_pp_boot_blob()
    payload = blob[SECTOR_SIZE:]  # skip sector 0; it's handled separately
    expected = (PP_BOOT_BLOB_SECTORS - 1) * SECTOR_SIZE
    if len(payload) != expected:
        raise RuntimeError(
            f"PPDRIVER blob payload is {len(payload)} bytes, expected "
            f"{expected}")
    with open(plan.image_path, "r+b") as f:
        f.seek(1 * SECTOR_SIZE)  # LBA 1
        f.write(payload)


def _ppdriver_disk_signature(plan: "ImagePlan") -> bytes:
    """Deterministic 4-byte disk signature for PPDRIVER images. Same
    rationale as _fat16_seed_volume_id: same inputs -> same bytes,
    no wall-clock seeding, no host randomness. Inputs cover the
    image-shape choices that uniquely identify the plan."""
    seed = (
        os.path.basename(os.fspath(plan.image_path)).encode("utf-8",
                                                              errors="replace")
        + struct.pack("<II", plan.image_sectors & 0xFFFFFFFF,
                       len(plan.partitions))
    )
    digest = hashlib.sha256(seed).digest()
    return digest[:4]


def build_root_sector_hddriver(plan: "ImagePlan") -> bytes:
    """HDDRIVER TOS&DOS root sector.

    HDDRIVER convention: ONE primary (MBR P0) plus, when needed, an MBR
    extended container (next slot). AHDI slot 2 holds the TOS-view overlap
    marker for the primary partition -- one AHDI marker is all the
    emulator's detector needs to classify the image as HDDRIVER.

    The Atari Compendium describes HDDRIVER's hybrid trick as: place AHDI
    partition info into MBR slot 2 with an MBR `part_type` of 0 so PC OSes
    skip it, while the AHDI driver is told to look at 0x1DE specifically.
    We achieve the type-0 byte *implicitly*: the AHDI entry's start-LBA
    is stored big-endian at offset 0x1E2, which is exactly where MBR slot
    2's `part_type` byte lives. For LBAs below 16 M (8 GiB at 512 B per
    sector) the BE high byte is 0, so PC OSes correctly see no partition
    in slot 2. Above that range the implicit type byte starts taking
    non-zero values; not a concern within this tool's <= 2 GB envelope,
    but worth knowing if the plan ever grows."""
    buf = bytearray(SECTOR_SIZE)

    # The one primary partition (always present).
    p0 = plan.partitions[0]
    write_mbr_entry(buf, MBR_P0_OFFSET, boot=0x80, part_type=MBR_TYPE_FAT16,
                    start_lba=p0.start_lba, sector_count=p0.size_sectors)

    if plan.has_extended:
        ext_start, ext_size = extended_container_bounds(plan)
        # HDDRIVER uses CHS-extended FAT16B (0x05) for its container,
        # not the LBA variant -- matches the byte HDDRIVER itself
        # writes. NOTE: per the Atari Compendium, HDDRIVER's TOS&DOS
        # hybrid mode supports only ONE TOS-mountable partition per
        # drive (the primary in MBR P0; the AHDI overlap at 0x1DE
        # points only at it). Logical partitions in this EBR chain
        # are DOS-readable but **not** TOS-mountable; they live for
        # PC-side use of the same image.
        write_mbr_entry(buf, MBR_P0_OFFSET + 16,
                        boot=0x00, part_type=MBR_TYPE_EXTENDED_CHS,
                        start_lba=ext_start, sector_count=ext_size)

    # AHDI slot 2 marker (TOS view of the primary partition). Written AFTER
    # the MBR entries so the overlap bytes at 0x1DE win.
    write_ahdi_entry(buf, AHDI_SLOT2_OFFSET,
                     AHDI_FLAG_EXISTENT | AHDI_FLAG_BOOTABLE,
                     ahdi_partition_id(p0.size_mb),
                     p0.start_lba + 1,
                     p0.size_sectors - 1)

    buf[MBR_SIGNATURE_OFFSET:MBR_SIGNATURE_OFFSET + 2] = MBR_SIGNATURE
    return bytes(buf)


# --------------------------------------------------------------------------
# TOS BPB synthesis (for PPDRIVER / HDDRIVER hybrid images)
# --------------------------------------------------------------------------

def synthesize_tos_bpb_from_dos512(dos_bpb: bytes, tos_bps: int,
                                   oem: Optional[bytes] = None) -> bytes:
    """Build a TOS companion BPB given the real PPDRIVER / HDDRIVER dual-BPB
    layout.

    The DOS BPB is produced by format_fat16() with bps=512, spc=2*ratio,
    and res=ratio+1 -- 512-byte logical sectors so macOS msdosfs can mount
    it. The TOS companion uses `tos_bps` (>=1024) with the same physical
    cluster size, same physical FAT size, same root entries, and res=1 --
    so both views land on the same physical FAT/root/data LBAs.

    Constraints enforced (raise ValueError otherwise):
      - DOS res == ratio + 1       (where ratio = tos_bps / 512)
      - DOS spc == 2 * ratio       (so cluster_size is the same in bytes)
      - DOS spfat % ratio == 0     (so TOS spfat is a clean integer)
    """
    if len(dos_bpb) != SECTOR_SIZE:
        raise ValueError("DOS BPB must be a 512-byte boot sector")
    if tos_bps < 1024 or (tos_bps & (tos_bps - 1)) != 0:
        raise ValueError("tos_bps must be a power of two >= 1024")

    ratio = tos_bps // SECTOR_SIZE
    dos_bps = int.from_bytes(dos_bpb[BPB_BYTES_PER_SEC_OFFSET:
                                     BPB_BYTES_PER_SEC_OFFSET + 2], "little")
    dos_spc = dos_bpb[BPB_SEC_PER_CLUS_OFFSET]
    dos_res = int.from_bytes(dos_bpb[BPB_RESERVED_OFFSET:
                                     BPB_RESERVED_OFFSET + 2], "little")
    dos_fats = dos_bpb[BPB_FAT_COUNT_OFFSET]
    dos_root = int.from_bytes(dos_bpb[BPB_ROOT_ENTRIES_OFFSET:
                                      BPB_ROOT_ENTRIES_OFFSET + 2], "little")
    dos_tot16 = int.from_bytes(dos_bpb[BPB_TOTAL_SEC16_OFFSET:
                                       BPB_TOTAL_SEC16_OFFSET + 2], "little")
    dos_spfat = int.from_bytes(dos_bpb[BPB_SEC_PER_FAT_OFFSET:
                                       BPB_SEC_PER_FAT_OFFSET + 2], "little")
    dos_tot32 = int.from_bytes(dos_bpb[32:36], "little")
    dos_total = dos_tot16 if dos_tot16 != 0 else dos_tot32

    if dos_bps != SECTOR_SIZE:
        raise ValueError(f"dual-BPB expected DOS bps=512, got {dos_bps}")
    if dos_res != ratio + 1:
        raise ValueError(
            f"dual-BPB expected DOS reserved={ratio + 1}, got {dos_res}")
    if dos_spc != 2 * ratio:
        raise ValueError(
            f"dual-BPB expected DOS spc={2 * ratio}, got {dos_spc}")
    if (dos_spfat % ratio) != 0:
        raise ValueError(
            f"DOS spfat={dos_spfat} does not divide evenly by ratio={ratio}")

    tos_spc = 2
    tos_res = 1
    tos_spfat = dos_spfat // ratio
    # TOS view's "logical sector 0" is at firstLBA + 1 (the TOS BPB
    # itself); the DOS BPB at firstLBA is OUTSIDE the TOS view. So the
    # TOS-visible region is (dos_total - 1) DOS sectors, i.e.
    # floor((dos_total - 1) / ratio) TOS sectors. Real PPDRIVER's
    # 1GB-RAWDUMP P1/P2 (ratio=8, dos_total=475136) carry tot16=59391
    # which matches floor((475136-1)/8) = 59391, NOT 475136/8 = 59392.
    # The earlier convention here used the simpler dos_total/ratio,
    # which over-counted by 1 TOS sector and let the Atari driver
    # address clusters past the partition end -- writes after enough
    # data accumulated landed in the next partition's territory and
    # corrupted both filesystems. Hardware-validated fix.
    tos_total = (dos_total - 1) // ratio

    # Build a fresh 512-byte TOS BPB. Start from the DOS one so OEM/jmp/etc
    # come through, then overwrite the numeric fields.
    tos = bytearray(dos_bpb)
    tos[BPB_BYTES_PER_SEC_OFFSET:BPB_BYTES_PER_SEC_OFFSET + 2] = \
        tos_bps.to_bytes(2, "little")
    tos[BPB_SEC_PER_CLUS_OFFSET] = tos_spc
    tos[BPB_RESERVED_OFFSET:BPB_RESERVED_OFFSET + 2] = \
        tos_res.to_bytes(2, "little")
    tos[BPB_FAT_COUNT_OFFSET] = dos_fats
    tos[BPB_ROOT_ENTRIES_OFFSET:BPB_ROOT_ENTRIES_OFFSET + 2] = \
        dos_root.to_bytes(2, "little")
    # tot16 holds the TOS-side total (in TOS sectors). tot32 carries
    # the DOS-side total (in 512-byte sectors). Real PPDRIVER images
    # populate BOTH fields in the TOS BPB (verified against the
    # 1GB-RAWDUMP reference: P1/P2 have tot16=59391, tot32=475136 with
    # ratio=8; P3 has tot16=61439, tot32=983024 with ratio=16). Earlier
    # versions of this writer zeroed tot32 when tot16 fit -- the
    # user's hardware PPDRIVER appears to read both and our zero
    # tot32 confused its bounds-checking on deep writes. Populating
    # both is the clean compromise and matches real PPDRIVER bytes.
    tos[BPB_TOTAL_SEC16_OFFSET:BPB_TOTAL_SEC16_OFFSET + 2] = \
        (tos_total & 0xFFFF).to_bytes(2, "little") if tos_total < 0x10000 \
        else (0).to_bytes(2, "little")
    tos[32:36] = dos_total.to_bytes(4, "little")
    tos[BPB_SEC_PER_FAT_OFFSET:BPB_SEC_PER_FAT_OFFSET + 2] = \
        tos_spfat.to_bytes(2, "little")

    if oem is not None:
        if len(oem) > BPB_OEM_LENGTH:
            raise ValueError("OEM string must be <= 8 bytes")
        oem_bytes = oem.ljust(BPB_OEM_LENGTH, b" ")
        tos[BPB_OEM_OFFSET:BPB_OEM_OFFSET + BPB_OEM_LENGTH] = oem_bytes

    return bytes(tos)


def overwrite_oem(bpb: bytes, oem: bytes) -> bytes:
    if len(bpb) != SECTOR_SIZE:
        raise ValueError("boot sector must be 512 bytes")
    if len(oem) > BPB_OEM_LENGTH:
        raise ValueError("OEM string must be <= 8 bytes")
    out = bytearray(bpb)
    out[BPB_OEM_OFFSET:BPB_OEM_OFFSET + BPB_OEM_LENGTH] = oem.ljust(
        BPB_OEM_LENGTH, b" ")
    return bytes(out)


# --------------------------------------------------------------------------
# Pure-Python FAT16 formatter
# --------------------------------------------------------------------------
#
# Produces a freshly formatted FAT16 image using only the Python standard
# library, replacing the dependency on `mkfs.vfat` / `mkdosfs`. See
# epics/epic-001-pure-python-fat16/ for design notes.

# FAT16 cluster-count limits. The FAT12/FAT16/FAT32 boundary is encoded
# entirely in the cluster count (Microsoft FATGEN103.DOC, "Determination
# of FAT type when mounting the volume").
FAT16_MIN_CLUSTERS = 4085
FAT16_MAX_CLUSTERS = 65524

# Logical sector sizes the writer accepts.
FAT16_VALID_SECTOR_SIZES = (512, 1024, 2048, 4096, 8192)

# Fixed structural choices that match mkfs.vfat -F 16 defaults.
FAT16_ROOT_ENTRIES = 512
FAT16_DIR_ENTRY_BYTES = 32
FAT16_NUM_FATS = 2
FAT16_MEDIA_DESCRIPTOR = 0xF8
FAT16_SECTORS_PER_TRACK = 32
FAT16_NUM_HEADS = 64
FAT16_OEM_NAME = b"MSWIN4.1"
FAT16_FS_TYPE = b"FAT16   "
FAT16_BOOT_SIGNATURE = bytes((0x55, 0xAA))
FAT16_EXTENDED_BOOT_SIG = 0x29
FAT16_DRIVE_NUMBER = 0x80
FAT16_VOLUME_LABEL_ATTR = 0x08

# Boot-code stub fill. Real PPDRIVER PPTOSDOS images zero this region
# (verified by byte-level diff of /Volumes/SIDECART/1GB-RAWDUMP.img
# against ours); using 0xF4 (HLT) here was an arbitrary historical
# choice that confused real-driver detection of the PPDRIVER format
# on the user's hardware. Switching to 0x00 universally so all output
# matches real PPDRIVER's "minimal BPB + zero pad + 0x55AA" layout in
# this region. AHDI / HDDRIVER are unaffected -- neither boots x86
# code from this region; the byte-parity harness already masks it.
FAT16_BOOT_CODE_FILL = 0x00

# Boot-sector field offsets not covered by the BPB_* constants above.
FAT16_BS_MEDIA_OFFSET = 0x15
FAT16_BS_SPT_OFFSET = 0x18
FAT16_BS_HEADS_OFFSET = 0x1A
FAT16_BS_HIDDEN_OFFSET = 0x1C
FAT16_BS_TOTAL32_OFFSET = 0x20
FAT16_BS_DRIVE_OFFSET = 0x24
FAT16_BS_RESERVED1_OFFSET = 0x25
FAT16_BS_BOOTSIG_OFFSET = 0x26
FAT16_BS_VOLID_OFFSET = 0x27
FAT16_BS_LABEL_OFFSET = 0x2B
FAT16_BS_FSTYPE_OFFSET = 0x36
FAT16_BS_BOOTCODE_OFFSET = 0x3E
FAT16_BS_SIGNATURE_OFFSET = 0x1FE


def _fat16_normalize_label(label: str) -> bytes:
    """Encode a volume label per FAT16 short-name rules: ASCII upper-case,
    11 bytes, space-padded. Raises RuntimeError if the input is not
    representable."""
    try:
        upper = label.upper().encode("ascii")
    except UnicodeEncodeError:
        raise RuntimeError(f"volume label is not ASCII: {label!r}")
    if len(upper) > 11:
        raise RuntimeError(f"volume label too long: {label!r} (max 11 chars)")
    forbidden = set(b'*?<>|":+,./;=[]\\\x7f')
    for b in upper:
        if b < 0x20 or b in forbidden:
            raise RuntimeError(
                f"volume label contains illegal byte 0x{b:02X}: {label!r}")
    return upper


def _fat16_seed_volume_id(label: bytes, partition_sectors_512: int,
                          sector_size: int, sectors_per_cluster: int,
                          reserved_sectors: int) -> int:
    """Deterministic 32-bit volume serial seeded from the formatter inputs.
    Same inputs always produce the same output -- no wall-clock reads, no
    OS-dependent randomness. Story 008 of epic-002 is the canary for this
    contract."""
    seed = label.ljust(11, b" ") + struct.pack(
        "<IIII",
        partition_sectors_512 & 0xFFFFFFFF,
        sector_size,
        sectors_per_cluster,
        reserved_sectors,
    )
    digest = hashlib.sha256(seed).digest()
    return struct.unpack_from("<I", digest, 0)[0]


def _fat16_compute_spfat(partition_sectors_512: int, sector_size: int,
                         sectors_per_cluster: int,
                         reserved_sectors: int) -> int:
    """Compute sectors-per-FAT for an arbitrary (sector_size, spc, res)
    tuple, mirroring dosfstools' fixed-point iteration. For sector_size=512
    the output matches predict_mkfs_spfat(); the latter is the source of
    truth for the dual-BPB hybrid layout. Raises RuntimeError if the
    layout cannot be produced."""
    ratio = sector_size // SECTOR_SIZE
    partition_total_logical = partition_sectors_512 // ratio
    root_dir_bytes = FAT16_ROOT_ENTRIES * FAT16_DIR_ENTRY_BYTES
    root_dir_sectors = (root_dir_bytes + sector_size - 1) // sector_size
    spfat = 1
    for _ in range(64):
        overhead = (reserved_sectors
                    + FAT16_NUM_FATS * spfat
                    + root_dir_sectors)
        if overhead >= partition_total_logical:
            raise RuntimeError(
                f"FAT16 layout: reserved+FATs+root ({overhead}) exceeds "
                f"partition ({partition_total_logical} logical sectors)")
        data_logical = partition_total_logical - overhead
        clusters = data_logical // sectors_per_cluster
        # The "+2" reserves FAT[0] (media descriptor) and FAT[1] (EOF);
        # see predict_mkfs_spfat() for the rationale.
        fat_bytes = (clusters + 2) * 2
        spfat_needed = (fat_bytes + sector_size - 1) // sector_size
        if spfat_needed == spfat:
            return spfat
        spfat = spfat_needed
    raise RuntimeError("FAT16 spfat iteration failed to converge")


def _fat16_validate_and_compute_spfat(partition_sectors_512: int,
                                      sector_size: int,
                                      sectors_per_cluster: int,
                                      reserved_sectors: int) -> int:
    """Validate every FAT16 invariant the writer needs; return spfat."""
    if sector_size not in FAT16_VALID_SECTOR_SIZES:
        raise RuntimeError(
            f"sector_size {sector_size} not in {FAT16_VALID_SECTOR_SIZES}")
    if (sectors_per_cluster < 1 or sectors_per_cluster > 128
            or (sectors_per_cluster & (sectors_per_cluster - 1)) != 0):
        raise RuntimeError(
            f"sectors_per_cluster {sectors_per_cluster} must be a power of "
            "two between 1 and 128")
    if reserved_sectors < 1:
        raise RuntimeError(
            f"reserved_sectors {reserved_sectors} must be >= 1")
    if partition_sectors_512 < 1:
        raise RuntimeError(
            f"partition_sectors_512 {partition_sectors_512} must be > 0")
    ratio = sector_size // SECTOR_SIZE
    if partition_sectors_512 % ratio != 0:
        raise RuntimeError(
            f"partition_sectors_512 {partition_sectors_512} not divisible "
            f"by ratio {ratio} (sector_size={sector_size})")

    spfat = _fat16_compute_spfat(partition_sectors_512, sector_size,
                                 sectors_per_cluster, reserved_sectors)

    # Cluster-count check confirms we're in the FAT16 range. Has to come
    # after the iteration so it sees the final spfat.
    partition_total_logical = partition_sectors_512 // ratio
    root_dir_bytes = FAT16_ROOT_ENTRIES * FAT16_DIR_ENTRY_BYTES
    root_dir_sectors = (root_dir_bytes + sector_size - 1) // sector_size
    overhead = reserved_sectors + FAT16_NUM_FATS * spfat + root_dir_sectors
    data_logical = partition_total_logical - overhead
    clusters = data_logical // sectors_per_cluster
    if clusters < FAT16_MIN_CLUSTERS:
        raise RuntimeError(
            f"FAT16 requires >= {FAT16_MIN_CLUSTERS} clusters; got "
            f"{clusters} -- partition too small or sectors_per_cluster "
            "too large")
    if clusters > FAT16_MAX_CLUSTERS:
        raise RuntimeError(
            f"FAT16 supports at most {FAT16_MAX_CLUSTERS} clusters; got "
            f"{clusters} -- increase sectors_per_cluster")
    return spfat


def _fat16_build_boot_sector(sector_size: int, sectors_per_cluster: int,
                             reserved_sectors: int, spfat: int,
                             total_sectors_logical: int, label: bytes,
                             volume_id: int,
                             strip_ebpb: bool = False) -> bytes:
    """Assemble the 512-byte FAT16 boot sector. When sector_size > 512 the
    rest of logical sector 0 is zero-filled separately by the caller.

    `strip_ebpb=True` zeroes the EBPB tail (bytes 24..62: spt, heads,
    drive_number, boot_sig, volume_id, volume_label, fs_type) so the
    output matches real PPDRIVER's minimal-BPB layout. mkfs.vfat-style
    images keep the full EBPB (default False); hybrid images
    (PPDRIVER / HDDRIVER) need the strip because real PPDRIVER's
    setup tool produces a stripped BPB and the user's driver detects
    the format by inspecting that region. The volume label is still
    available via the FAT16 root-directory volume-label entry, which
    is unaffected by this strip."""
    bs = bytearray(SECTOR_SIZE)
    bs[0:3] = b"\xEB\x3C\x90"  # jmp 0x3E ; nop
    bs[BPB_OEM_OFFSET:BPB_OEM_OFFSET + BPB_OEM_LENGTH] = FAT16_OEM_NAME

    struct.pack_into("<H", bs, BPB_BYTES_PER_SEC_OFFSET, sector_size)
    bs[BPB_SEC_PER_CLUS_OFFSET] = sectors_per_cluster
    struct.pack_into("<H", bs, BPB_RESERVED_OFFSET, reserved_sectors)
    bs[BPB_FAT_COUNT_OFFSET] = FAT16_NUM_FATS
    struct.pack_into("<H", bs, BPB_ROOT_ENTRIES_OFFSET, FAT16_ROOT_ENTRIES)
    if total_sectors_logical < 0x10000:
        struct.pack_into("<H", bs, BPB_TOTAL_SEC16_OFFSET,
                         total_sectors_logical)
        # FAT16_BS_TOTAL32_OFFSET stays at 0
    else:
        struct.pack_into("<H", bs, BPB_TOTAL_SEC16_OFFSET, 0)
        struct.pack_into("<I", bs, FAT16_BS_TOTAL32_OFFSET,
                         total_sectors_logical)
    bs[FAT16_BS_MEDIA_OFFSET] = FAT16_MEDIA_DESCRIPTOR
    struct.pack_into("<H", bs, BPB_SEC_PER_FAT_OFFSET, spfat)

    if not strip_ebpb:
        struct.pack_into("<H", bs, FAT16_BS_SPT_OFFSET,
                         FAT16_SECTORS_PER_TRACK)
        struct.pack_into("<H", bs, FAT16_BS_HEADS_OFFSET, FAT16_NUM_HEADS)
        # FAT16_BS_HIDDEN_OFFSET stays at 0; partition offset lives in the
        # caller's partition table, not in this BPB.

        bs[FAT16_BS_DRIVE_OFFSET] = FAT16_DRIVE_NUMBER
        bs[FAT16_BS_RESERVED1_OFFSET] = 0
        bs[FAT16_BS_BOOTSIG_OFFSET] = FAT16_EXTENDED_BOOT_SIG
        struct.pack_into("<I", bs, FAT16_BS_VOLID_OFFSET,
                         volume_id & 0xFFFFFFFF)
        bs[FAT16_BS_LABEL_OFFSET:FAT16_BS_LABEL_OFFSET + 11] = \
            label.ljust(11, b" ")
        bs[FAT16_BS_FSTYPE_OFFSET:FAT16_BS_FSTYPE_OFFSET + 8] = FAT16_FS_TYPE
    # When strip_ebpb is True, bytes 24..62 stay at their bytearray
    # default (zero) -- matching real PPDRIVER exactly.

    bs[FAT16_BS_BOOTCODE_OFFSET:FAT16_BS_SIGNATURE_OFFSET] = \
        bytes((FAT16_BOOT_CODE_FILL,)) * \
        (FAT16_BS_SIGNATURE_OFFSET - FAT16_BS_BOOTCODE_OFFSET)
    bs[FAT16_BS_SIGNATURE_OFFSET:FAT16_BS_SIGNATURE_OFFSET + 2] = \
        FAT16_BOOT_SIGNATURE
    return bytes(bs)


def _fat16_volume_label_dir_entry(label: bytes) -> bytes:
    """The single 32-byte root-dir entry for the volume label. Date/time
    fields are zeroed for reproducibility (mkfs.vfat populates them from
    the wall clock; the byte-parity harness in story 003 will mask them)."""
    entry = bytearray(FAT16_DIR_ENTRY_BYTES)
    entry[0:11] = label.ljust(11, b" ")
    entry[11] = FAT16_VOLUME_LABEL_ATTR
    return bytes(entry)


def _fat16_write_zeros(f, n_bytes: int) -> None:
    """Stream n_bytes of zeros to f in 1 MiB chunks."""
    if n_bytes <= 0:
        return
    chunk_size = 1024 * 1024
    chunk = b"\x00" * min(n_bytes, chunk_size)
    while n_bytes >= len(chunk):
        f.write(chunk)
        n_bytes -= len(chunk)
    if n_bytes > 0:
        f.write(b"\x00" * n_bytes)


def format_fat16(out_path: str,
                 partition_sectors_512: int,
                 sector_size: int,
                 sectors_per_cluster: int,
                 reserved_sectors: int,
                 label: str,
                 disable_fat_align: bool,
                 strip_ebpb: bool = False) -> None:
    """Write a freshly formatted, empty FAT16 image to `out_path`.

    Reproduces the on-disk layout that mkfs.vfat -F 16 produces for the
    same inputs (modulo volume serial and creation timestamp; both are
    seeded deterministically from inputs to keep the output byte-stable
    across hosts and runs).

    Total file size is exactly partition_sectors_512 * 512 bytes.

    `disable_fat_align` is currently a no-op: this writer always honors
    `reserved_sectors` literally, which is what the dual-BPB hybrid layout
    requires (DOS_res = ratio + 1). The parameter is kept for forward
    compatibility -- a future single-BPB image type may want a different
    alignment policy; today, both branches behave identically.
    """
    _ = disable_fat_align  # see docstring; both branches behave identically

    label_bytes = _fat16_normalize_label(label)
    spfat = _fat16_validate_and_compute_spfat(
        partition_sectors_512, sector_size,
        sectors_per_cluster, reserved_sectors)

    ratio = sector_size // SECTOR_SIZE
    total_sectors_logical = partition_sectors_512 // ratio
    root_dir_bytes = FAT16_ROOT_ENTRIES * FAT16_DIR_ENTRY_BYTES
    root_dir_sectors = (root_dir_bytes + sector_size - 1) // sector_size
    volume_id = _fat16_seed_volume_id(
        label_bytes, partition_sectors_512, sector_size,
        sectors_per_cluster, reserved_sectors)

    boot_sector = _fat16_build_boot_sector(
        sector_size=sector_size,
        sectors_per_cluster=sectors_per_cluster,
        reserved_sectors=reserved_sectors,
        spfat=spfat,
        total_sectors_logical=total_sectors_logical,
        label=label_bytes,
        volume_id=volume_id,
        strip_ebpb=strip_ebpb,
    )

    # First sector of each FAT: F8 FF FF FF (FAT[0]=media descriptor,
    # FAT[1]=end-of-chain), remainder zero. Both FAT copies are identical.
    fat_first_buf = bytearray(sector_size)
    fat_first_buf[0:4] = bytes((FAT16_MEDIA_DESCRIPTOR, 0xFF, 0xFF, 0xFF))
    fat_first_sector = bytes(fat_first_buf)

    # First sector of the root directory: just the volume-label entry,
    # rest zero. Subsequent root-dir sectors are all zero.
    root_first_buf = bytearray(sector_size)
    root_first_buf[0:FAT16_DIR_ENTRY_BYTES] = \
        _fat16_volume_label_dir_entry(label_bytes)
    root_first_sector = bytes(root_first_buf)

    out_path_str = os.fspath(out_path)
    with open(out_path_str, "wb") as f:
        # Sector 0: 512-byte boot sector. If the logical sector is larger
        # than 512 bytes, zero-pad the rest of logical sector 0.
        f.write(boot_sector)
        if sector_size > SECTOR_SIZE:
            _fat16_write_zeros(f, sector_size - SECTOR_SIZE)

        # Reserved area: zero-fill sectors 1 .. reserved_sectors - 1.
        _fat16_write_zeros(f, (reserved_sectors - 1) * sector_size)

        # FATs: spfat sectors each, two byte-identical copies.
        for _ in range(FAT16_NUM_FATS):
            f.write(fat_first_sector)
            _fat16_write_zeros(f, (spfat - 1) * sector_size)

        # Root directory: root_dir_sectors sectors total.
        f.write(root_first_sector)
        _fat16_write_zeros(f, (root_dir_sectors - 1) * sector_size)

        # Data area: zero-fill the remainder of the partition.
        overhead_logical = (
            1                            # sector 0 (boot + reserved start)
            + (reserved_sectors - 1)     # rest of reserved
            + FAT16_NUM_FATS * spfat
            + root_dir_sectors)
        data_logical = total_sectors_logical - overhead_logical
        if data_logical < 0:
            raise RuntimeError(
                f"FAT16 layout overflow: overhead {overhead_logical} "
                f"exceeds total {total_sectors_logical}")
        _fat16_write_zeros(f, data_logical * sector_size)


def run_mkfs(out_path: str,
             partition_sectors_512: int, sector_size: int,
             sectors_per_cluster: int, reserved_sectors: int,
             label: str, disable_fat_align: bool,
             strip_ebpb: bool = False) -> None:
    """Thin wrapper around format_fat16(). Kept as a separate entry point
    so future callers can interpose logging / retries / metrics without
    touching every call site."""
    format_fat16(
        out_path=out_path,
        partition_sectors_512=partition_sectors_512,
        sector_size=sector_size,
        sectors_per_cluster=sectors_per_cluster,
        reserved_sectors=reserved_sectors,
        label=label,
        disable_fat_align=disable_fat_align,
        strip_ebpb=strip_ebpb,
    )


def read_sector(path: str, lba: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(lba * SECTOR_SIZE)
        data = f.read(SECTOR_SIZE)
    if len(data) != SECTOR_SIZE:
        raise RuntimeError(f"short read at LBA {lba} of {path}")
    return data


def write_sector(path: str, lba: int, data: bytes) -> None:
    if len(data) != SECTOR_SIZE:
        raise ValueError("write_sector requires exactly 512 bytes")
    with open(path, "r+b") as f:
        f.seek(lba * SECTOR_SIZE)
        f.write(data)


def copy_file_into_image(src_path: str, dst_path: str,
                         dst_offset_bytes: int) -> None:
    """Stream the contents of src_path into dst_path at byte offset
    dst_offset_bytes, preserving surrounding bytes. 64 KiB chunks."""
    chunk_size = 64 * 1024
    with open(src_path, "rb") as src, open(dst_path, "r+b") as dst:
        dst.seek(dst_offset_bytes)
        while True:
            buf = src.read(chunk_size)
            if not buf:
                break
            dst.write(buf)


# --------------------------------------------------------------------------
# Image build orchestration
# --------------------------------------------------------------------------

@dataclass
class Partition:
    name: str
    size_mb: int
    # User-controlled (or load_image-derived) layout role:
    is_extended: bool = False       # False = MBR/AHDI primary slot;
                                    # True  = lives in the extended/XGM
                                    #         chain. Slot 0 must be False.
                                    # On hybrid formats the cap follows
                                    # this flag: primary <= 255 MB
                                    # (bps<=4096); extended <= 511 MB
                                    # (bps<=8192). HDDRIVER allows at
                                    # most one primary; PPDRIVER allows
                                    # up to four. AHDI keeps GEM/BGM
                                    # caps for primaries; XGM logicals
                                    # follow BGM caps.

    # Derived during planning:
    size_sectors: int = 0           # 512-byte physical sectors
    start_lba: int = 0              # in 512-byte physical sectors
    ebr_lba: int = 0                # 0 = primary; otherwise LBA of this
                                    # partition's Extended Boot Record
                                    # (set by plan_image / load_image;
                                    # is_extended is the user-side
                                    # source of truth, ebr_lba is its
                                    # on-disk projection).

    # FAT16 BPB parameters for the DOS-side filesystem:
    dos_bps: int = 512              # bytesPerSec in DOS BPB
    dos_spc: int = 0                # sectors-per-cluster in DOS BPB
    dos_res: int = 0                # reserved-sector count in DOS BPB

    # Parameters for the synthesized TOS companion BPB (hybrid formats only;
    # ignored on AHDI).
    tos_bps: int = 0                # bytesPerSec for the TOS view


@dataclass
class ImagePlan:
    format_id: str
    image_path: str
    image_mb: int
    partitions: List[Partition] = field(default_factory=list)
    # True when the user asked for strict TOS < 1.04 compatibility. Only
    # meaningful on the AHDI path (the hybrid formats ignore it).
    strict_tos: bool = False
    # Derived:
    image_sectors: int = 0
    # Partition-table split (computed by plan_image):
    primary_count: int = 0     # partitions 0..primary_count-1 are primary
    has_extended: bool = False  # true if an MBR extended container is used
    # AHDI bootable mode: when set, the path to a user-supplied ICD
    # driver (ICDBOOT.PRG). Triggers the ICD-boot-sector patch +
    # cluster-2 driver placement. Only meaningful on FORMAT_AHDI.
    ahdi_driver_path: Optional[str] = None
    # PPDRIVER bootable mode: when True, the writer embeds the
    # bundled PPDRIVER boot blob (LBA 0..14 from a real PPDRIVER
    # reference image, shipped as assets/pp_boot_blob.bin). Only
    # meaningful on FORMAT_PPDRIVER. The user supplies no path --
    # everything needed for boot is in the bundled blob.
    ppdriver_bootable: bool = False


def format_max_partition_mb(format_id: str, strict_tos: bool) -> int:
    """Maximum allowed partition size (MB) for a given format and TOS-compat
    mode, across ALL slots.

    AHDI honors the TOS BGM cap (256/512). PPDRIVER / HDDRIVER use the
    hybrid-layout cap (511 MB) -- bounded by the TOS-side BPB's 16-bit
    NSECTS field at the max supported TOS bps (8192 on TOS 1.04 - 3.x).
    The Falcon TOS 4.x ceiling (2 GB) isn't a target here. See the
    HYBRID_MAX_PARTITION_MB constant for the rationale."""
    if format_id == FORMAT_AHDI:
        return (AHDI_MAX_PARTITION_MB_STRICT if strict_tos
                else AHDI_MAX_PARTITION_MB)
    return HYBRID_MAX_PARTITION_MB


def format_min_partition_mb(format_id: str) -> int:
    """Minimum partition size (MB) for a given format.

    AHDI single-BPB images can host any partition that produces >= 4085
    FAT16 clusters (around 4-5 MB at native bps); the v1 doesn't enforce
    a hard min on AHDI -- format_fat16 rejects too-small inputs at
    write time and the user fixes the size in the dialog.

    Hybrid formats (PPDRIVER / HDDRIVER) require ratio >= 2 in the
    synthesize step, which the Hatari sector-doubling rule first
    reaches at ~32 MB. Below that, build_image fails with a cryptic
    'tos_bps must be a power of two >= 1024'. We catch it earlier."""
    if format_id == FORMAT_AHDI:
        return MIN_PARTITION_MB  # 2 MB; format_fat16 rejects below ~4-5 MB
    return HYBRID_MIN_PARTITION_MB


def partition_cap_mb(format_id: str, strict_tos: bool,
                     partition_index: int,
                     primary_count: int = 1) -> int:
    """Per-slot partition-size cap.

    On AHDI we conservatively treat the first partition as the boot
    partition and clamp it to the GEM cap (16 MB strict / 31 MB
    permissive) for legacy-driver compatibility. This is *not* a TOS
    rule per se -- TOS itself only checks the boot flag, and modern
    drivers boot from BGM up to 511 MB -- but the original AHDI and
    early SCSI Tools required the GEM clamp, so we keep it. The cap
    also keeps slot 0 in the bps=512 region (where ident=GEM is
    correct) -- ident strictly follows bps in ahdi_partition_id(),
    so a slot-0 partition above this cap would mismatch its BPB.
    Slots 2..N can be GEM (within the same cap) or BGM (up to
    256/511).

    Hybrid (PPDRIVER / HDDRIVER): the primary slot is capped at
    HYBRID_PRIMARY_MAX_MB (255 MB). Real PPDRIVER and real HDDRIVER
    on Atari hardware fail to read primary partitions whose TOS BPB
    carries bps>4096; logicals in the extended chain are unaffected
    and use the full HYBRID_MAX cap. See HYBRID_PRIMARY_MAX_MB
    rationale in the constants block."""
    if format_id == FORMAT_AHDI and partition_index == 0:
        return AHDI_GEM_MAX_MB_STRICT if strict_tos else AHDI_GEM_MAX_MB
    if (format_id in (FORMAT_PPDRIVER, FORMAT_HDDRIVER)
            and partition_index < primary_count):
        return HYBRID_PRIMARY_MAX_MB
    return format_max_partition_mb(format_id, strict_tos)


# --------------------------------------------------------------------------
# Partition-table parsers (used by the TUI's load action and by the test
# suite). Pure struct.unpack_from; no I/O. The walker + load_image()
# below add the I/O layer.
# --------------------------------------------------------------------------

# Tuple form for iteration; the scalar AHDI_SLOT*_OFFSET / MBR_P0_OFFSET
# constants are still defined above for individual writes.
AHDI_SLOT_OFFSETS = (AHDI_SLOT0_OFFSET, AHDI_SLOT1_OFFSET,
                     AHDI_SLOT2_OFFSET, AHDI_SLOT3_OFFSET)
MBR_SLOT_OFFSETS = tuple(MBR_P0_OFFSET + i * 16 for i in range(4))


def parse_ahdi_entry(buf, offset):
    """Parse a 12-byte AHDI partition entry at `offset` in `buf`.

    Layout (big-endian for the two 32-bit fields):
        +0   flag        (1 byte; bit 0 = exists, bit 7 = bootable)
        +1   ident       (3 bytes ASCII; e.g. b"GEM" / b"BGM" / b"XGM")
        +4   start_lba   (4 bytes, big-endian)
        +8   size        (4 bytes, big-endian)
    """
    start_lba, size_sectors = struct.unpack_from(">II", buf, offset + 4)
    return {
        "flag":         buf[offset],
        "ident":        bytes(buf[offset + 1:offset + 4]),
        "start_lba":    start_lba,
        "size_sectors": size_sectors,
    }


def parse_ahdi_root(buf):
    """Parse the four AHDI slots from a root sector buffer. Empty slots
    come back with flag=0 / ident=b'\\x00\\x00\\x00'."""
    return [parse_ahdi_entry(buf, off) for off in AHDI_SLOT_OFFSETS]


def parse_mbr_entry(buf, offset):
    """Parse a 16-byte MBR partition entry at `offset` in `buf`.

    Layout (little-endian for the two 32-bit fields):
        +0   boot          (1 byte; 0x80 marks active)
        +1   chs_first     (3 bytes; pack_chs format)
        +4   part_type     (1 byte; 0x06 = FAT16, 0x0F = extended-LBA)
        +5   chs_last      (3 bytes)
        +8   rel_start_lba (4 bytes, little-endian; for EBRs this is
                            relative to the EBR sector or chain base)
        +12  sector_count  (4 bytes, little-endian)
    """
    rel_start_lba, sector_count = struct.unpack_from("<II", buf, offset + 8)
    return {
        "boot":          buf[offset],
        "chs_first":     bytes(buf[offset + 1:offset + 4]),
        "part_type":     buf[offset + 4],
        "chs_last":      bytes(buf[offset + 5:offset + 8]),
        "rel_start_lba": rel_start_lba,
        "sector_count":  sector_count,
    }


def parse_mbr_root(buf):
    """Parse the four MBR slots + the 0x55AA signature. Returns
    {'slots': [<4 dicts>], 'signature': bytes(2)}."""
    return {
        "slots":     [parse_mbr_entry(buf, off) for off in MBR_SLOT_OFFSETS],
        "signature": bytes(buf[510:512]),
    }


def parse_ebr(buf):
    """An EBR has the same on-disk layout as an MBR root sector (4 slot
    positions + signature); only slots 0 and 1 are populated in
    practice."""
    return parse_mbr_root(buf)


def parse_xgm_descriptor(buf):
    """Parse an AHDI XGM sub-descriptor: slot 0 = logical partition,
    slot 1 = next-descriptor link (or empty when chain ends)."""
    return {
        "logical": parse_ahdi_entry(buf, AHDI_SLOT_OFFSETS[0]),
        "link":    parse_ahdi_entry(buf, AHDI_SLOT_OFFSETS[1]),
    }


def parse_bpb(buf, offset):
    """Parse the BPB / extended boot record at `offset` in a FAT16
    boot-sector buffer. Returns every documented field as a plain int
    or bytes value. Multi-byte fields are little-endian."""
    base = offset
    return {
        "jump":                    bytes(buf[base + 0x00:base + 0x03]),
        "oem":                     bytes(buf[base + 0x03:base + 0x0B]),
        "bytes_per_sector":        struct.unpack_from(
                                       "<H", buf, base + 0x0B)[0],
        "sectors_per_cluster":     buf[base + 0x0D],
        "reserved_sectors":        struct.unpack_from(
                                       "<H", buf, base + 0x0E)[0],
        "num_fats":                buf[base + 0x10],
        "root_entries":            struct.unpack_from(
                                       "<H", buf, base + 0x11)[0],
        "total_sectors_16":        struct.unpack_from(
                                       "<H", buf, base + 0x13)[0],
        "media_descriptor":        buf[base + 0x15],
        "sectors_per_fat_16":      struct.unpack_from(
                                       "<H", buf, base + 0x16)[0],
        "sectors_per_track":       struct.unpack_from(
                                       "<H", buf, base + 0x18)[0],
        "num_heads":               struct.unpack_from(
                                       "<H", buf, base + 0x1A)[0],
        "hidden_sectors":          struct.unpack_from(
                                       "<I", buf, base + 0x1C)[0],
        "total_sectors_32":        struct.unpack_from(
                                       "<I", buf, base + 0x20)[0],
        "drive_number":            buf[base + 0x24],
        "extended_boot_signature": buf[base + 0x26],
        "volume_id":               struct.unpack_from(
                                       "<I", buf, base + 0x27)[0],
        "volume_label":            bytes(buf[base + 0x2B:base + 0x36]),
        "fs_type":                 bytes(buf[base + 0x36:base + 0x3E]),
        "signature":               bytes(buf[base + 0x1FE:base + 0x200]),
    }


def cap_mb_for_type(format_id: str, strict_tos: bool,
                    ident, slot_index: Optional[int] = None,
                    primary_count: int = 1) -> int:
    """Cap (MB) for a partition given its on-disk type ident.

    Used by interactive callers (the TUI dialog) where the user picks
    the type explicitly and we need the cap for *that* type, not the
    auto-pick that partition_cap_mb() implies from the slot index.

    AHDI: ident b"GEM" / "GEM" -> GEM cap; b"BGM" / "BGM" -> BGM cap;
          unknown -> BGM cap (the more permissive default).
    Hybrid formats (PPDRIVER / HDDRIVER): ident is ignored. When
          slot_index < primary_count, the hybrid PRIMARY cap (255 MB)
          applies -- real PPDRIVER and real HDDRIVER on Atari hardware
          fail to read primary partitions whose TOS BPB carries
          bps>4096. PPDRIVER allows up to 4 primaries; HDDRIVER stays
          at 1. Logical slots (slot >= primary_count, or slot_index
          unspecified) return HYBRID_MAX_PARTITION_MB (511 MB). See
          HYBRID_PRIMARY_MAX_MB rationale in the constants block.
    """
    if format_id == FORMAT_AHDI:
        if ident in (b"GEM", "GEM"):
            return AHDI_GEM_MAX_MB_STRICT if strict_tos else AHDI_GEM_MAX_MB
        return AHDI_MAX_PARTITION_MB_STRICT if strict_tos else AHDI_MAX_PARTITION_MB
    if slot_index is not None and slot_index < primary_count:
        return HYBRID_PRIMARY_MAX_MB
    return HYBRID_MAX_PARTITION_MB


# --------------------------------------------------------------------------
# Image loader: detect format, walk the partition table, recover labels
# from each partition's FAT16 BPB. Used by the TUI's L (load) action.
# --------------------------------------------------------------------------

class ImageLoadError(RuntimeError):
    """Raised when an image can't be parsed (file too small, no
    recognisable root sector, corrupt chain, etc.). The TUI surfaces
    the message verbatim in the status bar."""


# PPDRIVER (PPTOSDOS) marker stamped on every partition's BPB by
# build_image step 3. Per the Atari Compendium it is the canonical
# detection mark for "this is a PPDRIVER-managed image"; PPDRIVER
# itself uses it as a distinguishing marker so it can apply the dual-
# BPB redirection logic.
PPDRIVER_OEM = b"PPGDODBC"


def detect_format(image_path: str):
    """Return one of "AHDI" / "PPDRIVER" / "HDDRIVER" or None.

    Heuristic (validated against the Atari Compendium notebook):
      - 0x55AA at byte 510 -> MBR-style root sector. Then:
          * AHDI overlap at 0x1DE (flag bit 0 set, ident GEM/BGM)
            -> HDDRIVER's overlap trick.
          * Else, walk MBR slots for any FAT16-family primary
            (types 0x04 / 0x06 / 0x0E) whose BPB looks like a
            FAT16 BPB (sane bps + spc) -> classify as PPDRIVER.
            The PPDRIVER OEM 'PPGDODBC' is no longer required;
            mkdosfs, acsi2stm and similar foreign tools emit
            FAT16 images without that marker, and refusing to
            load them was a UX dead end. The OEM mismatch is
            surfaced by image_load_warnings() instead.
      - No 0x55AA + at least one valid AHDI slot (GEM/BGM/XGM)
        -> pure-AHDI image.
      - Anything else -> None (caller surfaces "format unknown").
    """
    with open(image_path, "rb") as f:
        sec0 = f.read(SECTOR_SIZE)
    if len(sec0) < SECTOR_SIZE:
        return None
    has_mbr_sig = bytes(sec0[510:512]) == MBR_SIGNATURE
    if has_mbr_sig:
        # Inspect the bytes at AHDI slot 2 (= MBR slot 2 area). If they
        # parse as an AHDI partition entry with flag-exists set and a
        # known ident, this is the HDDRIVER overlap.
        ahdi_at_slot2 = parse_ahdi_entry(sec0, AHDI_SLOT2_OFFSET)
        if (ahdi_at_slot2["flag"] & AHDI_FLAG_EXISTENT) and (
                ahdi_at_slot2["ident"] in (b"GEM", b"BGM")):
            return FORMAT_HDDRIVER
        if _has_any_fat16_primary(image_path, sec0):
            return FORMAT_PPDRIVER
        # MBR-signed but no FAT16-family primary with a sane BPB:
        # not anything we know how to read.
        return None
    # No MBR signature -> pure AHDI if any slot has a valid ident.
    valid = (b"GEM", b"BGM", b"XGM")
    for slot in parse_ahdi_root(sec0):
        if (slot["flag"] & AHDI_FLAG_EXISTENT) and slot["ident"] in valid:
            return FORMAT_AHDI
    return None


# bps values choose_logical_sector_size will ever pick + the Falcon
# extras we accept on read (16384 / 32768) so we don't reject
# Falcon-formatted images at detect time. The writer's narrower
# acceptance is enforced separately in format_fat16().
_BPS_ACCEPTED_FOR_LOAD = (512, 1024, 2048, 4096, 8192, 16384, 32768)


def _has_any_fat16_primary(image_path: str, sec0: bytes) -> bool:
    """Return True iff any MBR primary slot has a FAT16-family type
    (0x04 / 0x06 / 0x0E) and its BPB at start_lba parses with sane
    bps + spc. Conservative on errors: returns False so a bad read
    never produces a false-positive classification."""
    try:
        mbr = parse_mbr_root(sec0)
    except struct.error:
        return False
    for slot in mbr["slots"]:
        if slot["part_type"] not in MBR_FAT16_TYPES:
            continue
        start_lba = slot["rel_start_lba"]
        try:
            with open(image_path, "rb") as f:
                f.seek(max(start_lba, 0) * SECTOR_SIZE)
                bpb_sec = f.read(SECTOR_SIZE)
        except OSError:
            continue
        if len(bpb_sec) != SECTOR_SIZE:
            continue
        try:
            bpb = parse_bpb(bpb_sec, 0)
        except struct.error:
            continue
        if (bpb["bytes_per_sector"] in _BPS_ACCEPTED_FOR_LOAD
                and bpb["sectors_per_cluster"] > 0):
            return True
    return False


def _read_sector_at(image_path: str, lba: int, image_size: int) -> bytes:
    """Read one 512-byte sector at `lba`. Raises ImageLoadError when the
    LBA falls outside the file (defensive against corrupt chain
    pointers; we never read past the file)."""
    if lba < 0 or (lba + 1) * SECTOR_SIZE > image_size:
        raise ImageLoadError(
            f"chain pointer LBA {lba} is outside the image "
            f"({image_size} bytes)")
    with open(image_path, "rb") as f:
        f.seek(lba * SECTOR_SIZE)
        buf = f.read(SECTOR_SIZE)
    if len(buf) != SECTOR_SIZE:
        raise ImageLoadError(f"short read at LBA {lba}")
    return buf


def _label_from_bpb(image_path: str, start_lba: int,
                    image_size: int, default: str) -> str:
    """Read the FAT16 BPB at `start_lba` and return the volume label
    (uppercased, trimmed). Falls back to `default` if the BPB looks
    invalid -- we don't fail the whole load for one missing label."""
    try:
        sec = _read_sector_at(image_path, start_lba, image_size)
        bpb = parse_bpb(sec, 0)
    except (ImageLoadError, struct.error):
        return default
    if bpb["signature"] != MBR_SIGNATURE:
        # Not a recognisable BPB; use default.
        return default
    label = bpb["volume_label"].rstrip(b" \x00")
    try:
        decoded = label.decode("ascii", errors="replace").strip()
    except Exception:
        return default
    return decoded or default


def _load_ahdi(image_path: str, sec0: bytes, image_size: int):
    """Walk the AHDI root sector and any XGM chain. Returns a list of
    Partition objects. Raises ImageLoadError on chain corruption."""
    partitions = []
    chain_base = None
    chain_link = None

    for slot_idx, slot in enumerate(parse_ahdi_root(sec0)):
        if not (slot["flag"] & AHDI_FLAG_EXISTENT):
            continue
        if slot["ident"] == b"XGM":
            chain_base = slot["start_lba"]
            chain_link = slot["start_lba"]
            continue
        if slot["ident"] not in (b"GEM", b"BGM"):
            continue
        partitions.append(_partition_from_entry(
            image_path, image_size, slot, slot_index=len(partitions)))

    # Walk the XGM chain.
    visited = set()
    while chain_link is not None:
        if chain_link in visited:
            raise ImageLoadError("XGM chain has a cycle")
        visited.add(chain_link)
        desc_buf = _read_sector_at(image_path, chain_link, image_size)
        desc = parse_xgm_descriptor(desc_buf)
        logical = desc["logical"]
        if not (logical["flag"] & AHDI_FLAG_EXISTENT):
            break
        # Logical partition: start is RELATIVE to the descriptor's LBA.
        abs_start = chain_link + logical["start_lba"]
        partitions.append(_partition_from_entry(
            image_path, image_size,
            {"flag": logical["flag"], "ident": logical["ident"],
             "start_lba": abs_start,
             "size_sectors": logical["size_sectors"]},
            slot_index=len(partitions),
            ebr_lba=chain_link))
        link = desc["link"]
        if not (link["flag"] & AHDI_FLAG_EXISTENT):
            break
        chain_link = chain_base + link["start_lba"]

    return partitions


def _load_mbr(image_path: str, sec0: bytes, image_size: int,
              skip_slot2: bool):
    """Walk an MBR root sector and any EBR chain. `skip_slot2` skips
    the slot-2 entry (used for HDDRIVER, where 0x1DE holds an AHDI
    overlap rather than a real MBR partition)."""
    partitions = []
    ext_base = None
    ext_link = None

    mbr = parse_mbr_root(sec0)
    for i, slot in enumerate(mbr["slots"]):
        if skip_slot2 and i == 2:
            continue
        ptype = slot["part_type"]
        if ptype == 0:
            continue
        if ptype in MBR_EXTENDED_TYPES:
            # Either 0x0F (PPDRIVER LBA) or 0x05 (HDDRIVER CHS) is a
            # valid extended-container marker -- accept both.
            ext_base = slot["rel_start_lba"]
            ext_link = slot["rel_start_lba"]
            continue
        if ptype not in MBR_FAT16_TYPES:
            # Unknown / non-FAT16 partition type; skip.
            continue
        partitions.append(_partition_from_mbr(
            image_path, image_size,
            start_lba=slot["rel_start_lba"],
            size_sectors=slot["sector_count"],
            slot_index=len(partitions)))

    # Walk EBR chain.
    visited = set()
    while ext_link is not None:
        if ext_link in visited:
            raise ImageLoadError("EBR chain has a cycle")
        visited.add(ext_link)
        ebr_buf = _read_sector_at(image_path, ext_link, image_size)
        ebr = parse_ebr(ebr_buf)
        slot0 = ebr["slots"][0]
        if slot0["part_type"] == 0:
            break
        abs_start = ext_link + slot0["rel_start_lba"]
        partitions.append(_partition_from_mbr(
            image_path, image_size,
            start_lba=abs_start,
            size_sectors=slot0["sector_count"],
            slot_index=len(partitions),
            ebr_lba=ext_link))
        slot1 = ebr["slots"][1]
        if slot1["part_type"] not in MBR_EXTENDED_TYPES:
            break
        ext_link = ext_base + slot1["rel_start_lba"]

    return partitions


def _partition_from_entry(image_path: str, image_size: int, entry: dict,
                          slot_index: int, ebr_lba: int = 0) -> "Partition":
    """Build a Partition from an AHDI-table entry, recovering the label
    from the FAT16 BPB at start_lba. AHDI partitions live at bps =
    Hatari-doubling-rule(size_sectors); we use that convention to
    locate the BPB.

    `ebr_lba` is 0 for partitions recovered from AHDI primary slots
    (slots 0..3 of the root sector) and the absolute LBA of the XGM
    sub-descriptor sector for chain logicals -- analogous to the
    MBR-side _partition_from_mbr's ebr_lba so the rest of the tool
    can use a single field to distinguish primary from logical
    regardless of format."""
    size_sec = entry["size_sectors"]
    size_mb = (size_sec * SECTOR_SIZE) // MIB
    # Default name reflects the slot's role: primaries get "P<N+1>",
    # extended/chain logicals get "E<N+1>". Matches the TUI dialog's
    # _default_label so a partition that arrived without a BPB label
    # comes back with the same name shape it would have if the user
    # had created it freshly.
    default = f"{'E' if ebr_lba else 'P'}{slot_index + 1}"
    name = _label_from_bpb(image_path, entry["start_lba"], image_size,
                            default=default)
    p = Partition(name=name, size_mb=size_mb,
                   size_sectors=size_sec,
                   start_lba=entry["start_lba"],
                   ebr_lba=ebr_lba,
                   is_extended=(ebr_lba != 0))
    ident = entry["ident"]
    p.ahdi_ident = (ident.decode("ascii", errors="replace")
                    if isinstance(ident, (bytes, bytearray)) else ident)
    return p


def _partition_from_mbr(image_path: str, image_size: int,
                        start_lba: int, size_sectors: int,
                        slot_index: int,
                        ebr_lba: int = 0) -> "Partition":
    """Build a Partition from an MBR/EBR FAT16 entry. The DOS BPB lives
    at start_lba (bps=512 for the dual-BPB DOS view).

    `ebr_lba` is 0 for partitions recovered from MBR primary slots and
    the absolute LBA of the partition's EBR sector for chain logicals.
    Round-trip with build_image expects this distinction so the writer
    can put primaries back at MBR slots and logicals back in the
    extended chain."""
    size_mb = (size_sectors * SECTOR_SIZE) // MIB
    default = f"{'E' if ebr_lba else 'P'}{slot_index + 1}"
    name = _label_from_bpb(image_path, start_lba, image_size,
                            default=default)
    p = Partition(name=name, size_mb=size_mb,
                   size_sectors=size_sectors, start_lba=start_lba,
                   ebr_lba=ebr_lba,
                   is_extended=(ebr_lba != 0))
    return p


def _infer_strict_tos(partitions) -> bool:
    """Best-effort guess at strict_tos from partition sizes. Strict if
    slot 0 <= 16 MB and all later partitions <= 256 MB. Only meaningful
    for AHDI; the caller should still set strict_tos=False on hybrid
    formats."""
    for i, p in enumerate(partitions):
        cap = AHDI_GEM_MAX_MB_STRICT if i == 0 else AHDI_MAX_PARTITION_MB_STRICT
        if p.size_mb > cap:
            return False
    return True


def image_load_warnings(image_path: str, sec0: bytes,
                         partitions, fmt) -> list:
    """Collect non-fatal compatibility warnings about an image we just
    loaded. Each warning is a short human-readable string the TUI can
    surface in the status bar after `L = Load`. Returns an empty list
    when the image is a clean match for our writer.

    detect_format() now accepts MBR+FAT16 images regardless of OEM and
    of the specific FAT16 type byte; warnings here record the deltas
    from our canonical PPDRIVER output (OEM, type=0x06, start_lba>=1,
    bps<=8192) so the user knows what re-saving will normalise vs.
    what would produce a broken image.
    """
    warnings = []
    if fmt != FORMAT_PPDRIVER:
        return warnings
    try:
        mbr = parse_mbr_root(sec0)
    except struct.error:
        return warnings
    first_fat = None
    for slot in mbr["slots"]:
        if slot["part_type"] in MBR_FAT16_TYPES:
            first_fat = slot
            break
    if first_fat is None:
        return warnings
    if first_fat["part_type"] != MBR_TYPE_FAT16:
        warnings.append(
            f"primary uses MBR type 0x{first_fat['part_type']:02X} "
            f"(this tool writes 0x06; re-saving will normalise)")
    if first_fat["rel_start_lba"] == 0:
        warnings.append(
            "partition starts at LBA 0 (superfloppy layout); re-saving "
            "will move it to LBA 1")
    try:
        with open(image_path, "rb") as f:
            f.seek(max(first_fat["rel_start_lba"], 0) * SECTOR_SIZE)
            bpb_sec = f.read(SECTOR_SIZE)
        if len(bpb_sec) == SECTOR_SIZE:
            bpb = parse_bpb(bpb_sec, 0)
            if bpb["oem"] != PPDRIVER_OEM:
                warnings.append(
                    f"BPB OEM {bpb['oem']!r} != {PPDRIVER_OEM!r}; "
                    "re-saving overwrites it")
            if bpb["bytes_per_sector"] > 8192:
                warnings.append(
                    f"BPB bps={bpb['bytes_per_sector']} unsupported by "
                    "this writer (max 8192) - image is read-only here")
    except (OSError, struct.error):
        pass
    return warnings


def load_image(image_path: str) -> dict:
    """Parse an existing image and return a planning summary:
        {
          "format_id": "AHDI" / "PPDRIVER" / "HDDRIVER",
          "strict_tos": bool,         # AHDI-only inference
          "partitions": list[Partition],
          "strict_tos_inferred": bool, # True iff we guessed
          "warnings": list[str],      # non-fatal compatibility notes
        }
    Raises ImageLoadError on unrecognised or corrupt images."""
    try:
        image_size = os.path.getsize(image_path)
    except OSError as e:
        raise ImageLoadError(f"cannot stat image: {e}") from e
    if image_size < SECTOR_SIZE:
        raise ImageLoadError(
            f"image too small ({image_size} bytes); need at least 512")

    fmt = detect_format(image_path)
    if fmt is None:
        raise ImageLoadError(
            "no recognisable AHDI or MBR partition table at sector 0")

    sec0 = _read_sector_at(image_path, 0, image_size)
    if fmt == FORMAT_AHDI:
        partitions = _load_ahdi(image_path, sec0, image_size)
    elif fmt == FORMAT_HDDRIVER:
        partitions = _load_mbr(image_path, sec0, image_size,
                                skip_slot2=True)
    else:
        partitions = _load_mbr(image_path, sec0, image_size,
                                skip_slot2=False)

    if not partitions:
        raise ImageLoadError(
            f"recognised {fmt} root sector but no partitions found")

    strict_inferred = (fmt == FORMAT_AHDI)
    strict_tos = _infer_strict_tos(partitions) if strict_inferred else False

    extra_warnings = []
    if fmt in (FORMAT_PPDRIVER, FORMAT_HDDRIVER):
        extra_warnings.extend(_migrate_legacy_layout(partitions, fmt))

    return {
        "format_id": fmt,
        "strict_tos": strict_tos,
        "strict_tos_inferred": strict_inferred,
        "partitions": partitions,
        "warnings": (image_load_warnings(image_path, sec0, partitions, fmt)
                     + extra_warnings),
    }


def _migrate_legacy_layout(partitions, format_id) -> list:
    """In-place auto-migration of partitions loaded from images built
    with the prior N-driven layout (where 1..4 partitions on PPDRIVER
    were all primaries regardless of size). The new per-partition rule
    caps primaries at HYBRID_PRIMARY_MAX_MB; any on-disk primary above
    that ceiling can't be re-saved as a primary, so we flip its
    is_extended flag. To preserve the "primaries must come before
    extendeds" invariant, every partition that follows the first
    flipped slot is also marked extended (otherwise re-saving would
    fail validation with a "primary after extended" error).

    HDDRIVER's primary cap of 1 (slot 0 only) means slots >= 1 also
    must be extended even when their size <= 255 MB; the same loop
    catches that by treating "extra primaries" exactly like "oversize
    primaries" -- both end up forced to extended.

    Returns a list of human-readable warnings the caller can surface
    in the TUI status bar."""
    warnings = []
    seen_extended = False
    primary_count = 0
    max_primaries = MAX_PRIMARY_PARTITIONS[format_id]
    for i, p in enumerate(partitions):
        if p.is_extended:
            seen_extended = True
            continue
        oversize = p.size_mb > HYBRID_PRIMARY_MAX_MB
        too_many = primary_count >= max_primaries
        if seen_extended or oversize or too_many:
            p.is_extended = True
            seen_extended = True
            reason = ("size > 255 MB" if oversize
                      else "exceeds primary cap" if too_many
                      else "follows extended")
            warnings.append(
                f"slot {i} ({p.name!r}, {p.size_mb} MB): "
                f"auto-flipped to extended ({reason}); "
                "re-saving will move it into the extended chain")
        else:
            primary_count += 1
    return warnings


def first_partition_start_lba(format_id: str) -> int:
    """AHDI: physical LBA 1 is reserved for the Bad Sector List (BSL).
    The root sector carries `bst_st` / `bst_cnt` pointers to it; we
    don't emit a BSL on generated images (those fields stay at 0 = no
    BSL), but we still leave LBA 1 vacant so a real driver writing a
    BSL later doesn't have to relocate partition 0. The first
    partition therefore starts at LBA 2.

    Hybrid layouts cylinder-align the first partition to the
    PC/DOS 255 heads x 63 spt geometry so the MBR matches what real
    PPDRIVER / HDDRIVER setup tools produce. Empirical evidence on
    real Atari hardware: a hybrid image with first partition at LBA 1
    (the previous convention here) initially mounts and reads, but
    once enough writes accumulate to cross a cylinder boundary the
    driver's internal cylinder-arithmetic and the MBR's idea of where
    data lives drift apart and the filesystem corrupts.

      - PPDRIVER: LBA 63 (cyl=0, head=1, sec=1; first cylinder-aligned
        LBA after the MBR).
      - HDDRIVER: LBA 64 (PPDRIVER + 1; HDDRIVER's setup tool reserves
        an extra sector at LBA 63 for its PBL chain head). See
        story-006 in epic-004 for the full PBL plumbing.

    Validated against /Volumes/SIDECART/1GB-RAWDUMP.img (real PPDRIVER
    reference shows P0 at LBA 63) and the Atari Compendium notebook;
    see CLAUDE.md and epic-004 / story 003."""
    if format_id == FORMAT_AHDI:
        return 2
    if format_id == FORMAT_HDDRIVER:
        return 64
    return 63   # PPDRIVER


def hybrid_logical_pad_sectors(format_id: str) -> int:
    """Sectors between an EBR sector and the partition data that
    follows. PPDRIVER and HDDRIVER cylinder-align logicals 63 sectors
    after the EBR (1 EBR sector + 62 zero pad sectors so the data
    starts on a cylinder boundary in the 255 x 63 geometry); AHDI's
    XGM chain uses a tight 1-sector gap (the descriptor sector itself
    immediately followed by the partition data).

    Used by `plan_image` when allocating EBR / XGM-descriptor LBAs."""
    if format_id in (FORMAT_PPDRIVER, FORMAT_HDDRIVER):
        return 63
    return 1   # AHDI XGM: descriptor sector + immediate logical


def partition_layout(format_id: str, n: int) -> dict:
    """Decide how many partitions land in MBR primary slots vs. the MBR
    extended chain.

    - AHDI: up to 4 primary (AHDI-table slots); no extended support in v1.
    - PPDRIVER: up to 4 primary, plus an MBR extended container when
      N > 4 (3 primary + N-3 logical). Multi-primary is the documented
      PPTOSDOS convention; the Compendium calls out examples of real
      tooling producing 300 MB+ primaries in MBR slots beyond 0. The
      hardware-verified constraint is per-PRIMARY: each primary's TOS
      bps must stay <= 4096, i.e. each primary <= HYBRID_PRIMARY_MAX_MB
      (255 MB). The earlier "single-primary" iteration of this rule
      was based on a misdiagnosis of a 2 x 511 MB failure that turned
      out to be the bps>4096-in-primary issue, not multi-primary
      itself.
    - HDDRIVER: one primary plus an extended container. The hybrid
      AHDI overlap consumes MBR slot 2 (the 0x1DE trick), and real
      HDDRIVER setup tools always produce single-primary layouts.

    Returns {'primary_count', 'has_extended', 'logical_count'}.
    """
    if n < 1:
        raise ValueError("at least one partition is required")
    if n > MAX_PARTITIONS[format_id]:
        raise ValueError(
            f"{format_id} supports at most {MAX_PARTITIONS[format_id]} "
            f"partitions (got {n})")

    if format_id == FORMAT_AHDI:
        if n <= MAX_PRIMARY_PARTITIONS[FORMAT_AHDI]:
            return {"primary_count": n, "has_extended": False,
                    "logical_count": 0}
        # Use (cap - 1) primaries + AHDI slot 3 as the XGM chain head.
        primary = MAX_PRIMARY_PARTITIONS[FORMAT_AHDI] - 1
        return {"primary_count": primary, "has_extended": True,
                "logical_count": n - primary}

    if format_id == FORMAT_PPDRIVER:
        # PPDRIVER allows up to MAX_PRIMARY_PARTITIONS (4) primary
        # slots. Each primary is independently capped at
        # HYBRID_PRIMARY_MAX_MB (255 MB) -- bps>4096 in any primary
        # is what real-hardware testing showed breaks; the original
        # multi-primary failure was specifically two 511 MB primaries
        # at bps=8192. With the per-slot 255 MB cap landed, multi-
        # primary is back to working as PPTOSDOS originally intended.
        # When N > 4, fall back to (cap-1) primaries plus an MBR
        # extended container (3 primary + N-3 logical, up to 14 total).
        if n <= MAX_PRIMARY_PARTITIONS[FORMAT_PPDRIVER]:
            return {"primary_count": n, "has_extended": False,
                    "logical_count": 0}
        primary = MAX_PRIMARY_PARTITIONS[FORMAT_PPDRIVER] - 1
        return {"primary_count": primary, "has_extended": True,
                "logical_count": n - primary}

    if format_id == FORMAT_HDDRIVER:
        primary = MAX_PRIMARY_PARTITIONS[FORMAT_HDDRIVER]   # always 1
        if n == primary:
            return {"primary_count": primary, "has_extended": False,
                    "logical_count": 0}
        return {"primary_count": primary, "has_extended": True,
                "logical_count": n - primary}

    raise ValueError(f"unknown format {format_id!r}")


# --------------------------------------------------------------------------
# Auto-partition layout (epic-005 / story 001)
# --------------------------------------------------------------------------

AUTO_MODE_DEFAULT = "default"
AUTO_MODE_MAX = "max"


def _auto_boot_size_mb(format_id: str, bootable: bool) -> int:
    """Minimum boot-partition size for the chosen format + bootable mode.

    Picked to be the smallest value the writer accepts:
      - AHDI bootable -> 15 MB (the AHDI_BOOTABLE_BOOT_MAX_MB cap; ICD's
        continuation IPL fails on larger boot partitions anyway).
      - AHDI non-bootable -> MIN_PARTITION_MB (2 MB; format_fat16 may
        reject below ~5 MB but the helper aims at a sensible minimum
        rather than the absolute floor).
      - Hybrid (PPDRIVER / HDDRIVER) -> HYBRID_MIN_PARTITION_MB (32 MB;
        below that the dual-BPB ratio<2 rule fires)."""
    if format_id == FORMAT_AHDI:
        return AHDI_BOOTABLE_BOOT_MAX_MB if bootable else MIN_PARTITION_MB
    return HYBRID_MIN_PARTITION_MB


def _auto_data_cap_mb(format_id: str, strict_tos: bool) -> int:
    """Per-slot data-partition cap. AHDI BGM cap (256 strict / 511);
    hybrid extended cap (511). The auto helper places data slots as
    extended on hybrid formats, so the higher cap applies."""
    if format_id == FORMAT_AHDI:
        return format_max_partition_mb(format_id, strict_tos)
    return HYBRID_MAX_PARTITION_MB


def auto_partition_layout(format_id: str,
                           image_mb: int,
                           mode: str,
                           n_limit: Optional[int] = None,
                           strict_tos: bool = False,
                           bootable: bool = False) -> List["Partition"]:
    """Compute a sensible partition list for a fresh image.

    Two modes (epic-005 / story 001):

      mode="default"
        Boot at the format's minimum, remaining slots at the per-slot
        max (511 MB on AHDI / hybrid extended; 256 MB AHDI strict).
        Slot count = ceil((image_mb - boot) / data_cap), capped at
        n_limit if provided. Goal: as few partitions as possible.

      mode="max"
        Same boot; remaining space divided EQUALLY across (n_limit -
        1) data slots (or MAX_PARTITIONS[format] - 1 if no limit).
        Each slice rounded down to a whole MB. If a slice would fall
        below the format's min-partition floor, drop the slot count
        until each slice clears the floor (or slot count hits 0,
        leaving a boot-only result).

    n_limit (Option A from epic-005 spec): a single knob the user
    can pass; default natural value differs per mode (default =
    natural ceil count; max = MAX_PARTITIONS[format]). Caps the
    TOTAL partition count (boot + data); n_limit=1 produces a
    boot-only image.

    Hybrid is_extended rules (slot 0 always primary; slot 1+ default
    extended) are honored via the returned Partition.is_extended
    flags. AHDI ignores is_extended (the writer derives
    primary-vs-XGM from slot index).

    Raises ValueError on unknown mode, unknown format, image too
    small for the boot partition, or n_limit < 1.
    """
    if format_id not in (FORMAT_AHDI, FORMAT_PPDRIVER, FORMAT_HDDRIVER):
        raise ValueError(f"unknown format {format_id!r}")
    if mode not in (AUTO_MODE_DEFAULT, AUTO_MODE_MAX):
        raise ValueError(
            f"unknown auto mode {mode!r}; expected "
            f"{AUTO_MODE_DEFAULT!r} or {AUTO_MODE_MAX!r}")
    if n_limit is not None and n_limit < 1:
        raise ValueError(f"n_limit must be >= 1 (got {n_limit})")

    boot_mb = _auto_boot_size_mb(format_id, bootable)
    if image_mb < boot_mb:
        raise ValueError(
            f"image_mb {image_mb} too small for {format_id} "
            f"{'bootable ' if bootable else ''}layout "
            f"(boot partition needs >= {boot_mb} MB)")

    data_cap = _auto_data_cap_mb(format_id, strict_tos)
    min_data = format_min_partition_mb(format_id)
    max_slots = MAX_PARTITIONS[format_id]
    is_hybrid = format_id in (FORMAT_PPDRIVER, FORMAT_HDDRIVER)
    remaining_mb = image_mb - boot_mb

    if mode == AUTO_MODE_DEFAULT:
        # Pack into as few slots as possible at data_cap each. If the
        # last slot wouldn't reach the min-partition floor (hybrid 32
        # MB), drop it -- better to leave the tail unallocated than
        # fail the build.
        if remaining_mb <= 0:
            sizes = []
        else:
            n_data = (remaining_mb + data_cap - 1) // data_cap   # ceil
            n_data = min(n_data, max_slots - 1)
            if n_limit is not None:
                n_data = min(n_data, max(0, n_limit - 1))
            sizes = []
            rem = remaining_mb
            for _ in range(n_data):
                sz = min(rem, data_cap)
                if sz < min_data:
                    break
                sizes.append(sz)
                rem -= sz
    else:  # AUTO_MODE_MAX
        if n_limit is not None:
            n_data_target = max(0, n_limit - 1)
        else:
            n_data_target = max_slots - 1
        n_data_target = min(n_data_target, max_slots - 1)
        sizes = []
        if remaining_mb > 0 and n_data_target > 0:
            # Find the largest n that keeps each slice >= min_data
            # (and <= data_cap; if image is huge, fall back to
            # data_cap-sized slots leaving a tail unallocated).
            n = n_data_target
            while n > 0:
                slice_mb = remaining_mb // n
                if slice_mb > data_cap:
                    slice_mb = data_cap
                if slice_mb >= min_data:
                    break
                n -= 1
            if n > 0:
                slice_mb = min(remaining_mb // n, data_cap)
                sizes = [slice_mb] * n

    # Build the Partition list. Slot 0 is always primary; on hybrid
    # formats data slots are extended by default (matches the
    # existing TUI / prompt-mode default for hybrid slot >= 1).
    result = [Partition(name="BOOT", size_mb=boot_mb, is_extended=False)]
    for i, sz in enumerate(sizes, start=1):
        result.append(Partition(name=f"DATA{i}", size_mb=sz,
                                  is_extended=is_hybrid))
    return result


def _auto_natural_n_prompt(format_id: str, image_mb: int, mode: str,
                            strict_tos: bool, bootable: bool) -> int:
    """Default total-partition count for the auto prompts (TUI's
    ASK_AUTO_N and CLI's ask_int prompt). For 'default' mode this is
    the natural ceil count + 1 boot; for 'max' it's the format's
    MAX_PARTITIONS."""
    boot_mb = _auto_boot_size_mb(format_id, bootable)
    rem = max(0, image_mb - boot_mb)
    if mode == AUTO_MODE_DEFAULT:
        cap = _auto_data_cap_mb(format_id, strict_tos)
        if rem == 0:
            return 1
        return min(MAX_PARTITIONS[format_id],
                   1 + (rem + cap - 1) // cap)
    return MAX_PARTITIONS[format_id]


def predict_mkfs_spfat(partition_sectors_512: int, ratio: int) -> Optional[int]:
    """Predict the `spfat` value mkfs.vfat will pick for a FAT16 partition
    created with our fixed parameters (-F 16 -S 512 -s 2*ratio -R ratio+1).

    Mirrors dosfstools' inner fixed-point iteration: spfat depends on
    cluster count, which depends on spfat. The numbers below are small
    (the loop converges in 2-3 iterations in practice), so the bound is a
    safety net.

    Returns None when the partition is too small to host a valid FAT16."""
    spc = 2 * ratio
    res = ratio + 1
    root_sectors = 32  # 512 root entries * 32 bytes / 512-byte sector
    spfat = 1
    for _ in range(64):
        data = partition_sectors_512 - res - root_sectors - 2 * spfat
        if data <= 0:
            return None
        clusters = data // spc
        # dosfstools sizes the FAT for (clusters + 2) entries -- the "+2"
        # reserves FAT[0] and FAT[1] for the media descriptor and
        # end-of-chain markers. Without it the predictor lands one sector
        # short of mkfs.vfat's output at boundary sizes.
        fat_bytes = (clusters + 2) * 2
        spfat_needed = (fat_bytes + 511) // 512   # ceil to 512-byte sectors
        if spfat_needed == spfat:
            return spfat
        spfat = spfat_needed
    return None


def align_partition_for_hybrid(partition_sectors_512: int,
                               ratio: int) -> Optional[int]:
    """Round `partition_sectors_512` DOWN to the largest value <= the
    requested size where mkfs.vfat's predicted DOS `spfat` is an exact
    multiple of `ratio`. That's required so the synthesized TOS BPB has an
    integer `spfat = DOS_spfat / ratio` and both views see the same FAT
    table on disk.

    Returns None when no valid aligned size exists (shouldn't happen for
    the partition sizes we allow).
    Ratio == 1 returns the input unchanged (no TOS companion to keep in
    lockstep; AHDI path and tiny hybrid partitions both hit this)."""
    if ratio <= 1:
        return partition_sectors_512
    cluster_sectors = 2 * ratio           # 1 cluster, in 512-byte units
    current = (partition_sectors_512 // cluster_sectors) * cluster_sectors
    min_viable = cluster_sectors * 64     # ~32 KB floor; well below anything
                                          # the prompt accepts
    # Linear search in cluster-sized steps. spfat shifts by ~1 per 256-
    # cluster step, so worst-case ~256 iterations before we land on a
    # multiple of ratio. Guard with a hard cap just in case.
    for _ in range(4096):
        spfat = predict_mkfs_spfat(current, ratio)
        if spfat is not None and spfat % ratio == 0:
            return current
        current -= cluster_sectors
        if current < min_viable:
            return None
    return None


def compute_partition_geometry(format_id: str, size_sectors_512: int) -> dict:
    """For a given on-disk partition size (in physical 512-byte sectors),
    return the mkfs.vfat parameters and, for hybrid formats, the TOS
    companion's target bytesPerSec.

    AHDI: single BPB, Hatari-style logical sector (512..16384).

    PPDRIVER / HDDRIVER: DOS BPB with bps=512 so macOS msdosfs can mount,
    plus a TOS companion BPB with bps=tos_bps and matching physical
    FAT/root/data LBAs. The dual-BPB math requires DOS_res = ratio+1 and
    DOS_spc = 2*ratio, where ratio = tos_bps/512."""
    if format_id == FORMAT_AHDI:
        bps = choose_logical_sector_size(size_sectors_512)
        return {
            "dos_bps": bps,
            "dos_spc": SECTORS_PER_CLUSTER,
            "dos_res": 1,          # mkfs forces a reasonable value
            "tos_bps": 0,           # no TOS companion
            "disable_align": False,
        }

    # Hybrid: choose the TOS-side bps with the Hatari rule, then derive the
    # DOS-side parameters from it.
    tos_bps = choose_logical_sector_size(size_sectors_512)
    if tos_bps == SECTOR_SIZE:
        # For small partitions the Hatari rule keeps bps=512. The dual-BPB
        # trick collapses to a trivial case: DOS_res=2, TOS_res=1, ratio=1.
        return {
            "dos_bps": SECTOR_SIZE,
            "dos_spc": SECTORS_PER_CLUSTER,
            "dos_res": 2,
            "tos_bps": SECTOR_SIZE,
            "disable_align": True,
        }

    ratio = tos_bps // SECTOR_SIZE
    return {
        "dos_bps": SECTOR_SIZE,
        "dos_spc": 2 * ratio,       # cluster_bytes = 512*2*ratio = tos_bps*2
        "dos_res": ratio + 1,       # so (DOS_res - 1) / ratio == 1 == TOS_res
        "tos_bps": tos_bps,
        "disable_align": True,      # mkfs.vfat -a lets -R be honored literally
    }


def plan_image(format_id: str, image_path: str, image_mb: int,
               partitions: List[Partition],
               strict_tos: bool = False,
               ahdi_driver_path: Optional[str] = None,
               ppdriver_bootable: bool = False) -> ImagePlan:
    if not partitions:
        raise ValueError("at least one partition is required")
    if ahdi_driver_path and format_id != FORMAT_AHDI:
        raise ValueError(
            f"--ahdi-driver only applies to AHDI images (got {format_id})")
    if ppdriver_bootable and format_id != FORMAT_PPDRIVER:
        raise ValueError(
            f"--ppdriver-bootable only applies to PPDRIVER images "
            f"(got {format_id})")

    plan = ImagePlan(
        format_id=format_id,
        image_path=image_path,
        image_mb=image_mb,
        partitions=partitions,
        strict_tos=strict_tos,
        ahdi_driver_path=ahdi_driver_path,
        ppdriver_bootable=ppdriver_bootable,
    )
    plan.image_sectors = mb_to_sectors_512(image_mb)

    # AHDI-only: enforce per-slot caps. Slot 0 is conservatively
    # treated as the boot partition and clamped to the GEM cap (16/32
    # MB) for legacy-driver compatibility -- not a hard TOS rule but a
    # defensive default; see ahdi_partition_id() for the rationale.
    # Slots 2..N follow the BGM 256/511 MB cap. Hybrid formats have no
    # per-slot distinction.
    if format_id == FORMAT_AHDI:
        mode_label = "TOS < 1.04" if strict_tos else "TOS 1.04+"
        for i, part in enumerate(partitions):
            cap_mb = partition_cap_mb(format_id, strict_tos, i)
            if part.size_mb > cap_mb:
                kind = "boot (GEM)" if i == 0 else "BGM"
                raise ValueError(
                    f"partition {part.name!r} is {part.size_mb} MB but "
                    f"the {mode_label} {kind} cap at slot {i + 1} is "
                    f"{cap_mb} MB; lower the size or disable strict mode")
        # Tighter cap when AHDI bootable mode is on -- ICD's IPL
        # fails to recognize disks with boot partitions > ~16 MB
        # (verified empirically; see AHDI_BOOTABLE_BOOT_MAX_MB).
        if ahdi_driver_path and partitions[0].size_mb > AHDI_BOOTABLE_BOOT_MAX_MB:
            raise ValueError(
                f"AHDI bootable boot partition (slot 0, "
                f"{partitions[0].name!r}) is {partitions[0].size_mb} MB; "
                f"ICD's IPL only recognizes disks with boot partition "
                f"<= {AHDI_BOOTABLE_BOOT_MAX_MB} MB. Lower slot 0's size "
                f"or disable bootable mode (drop --ahdi-driver / clear "
                f"the TUI's B toggle).")
    else:
        # Hybrid formats (PPDRIVER / HDDRIVER) follow per-partition
        # rules driven by Partition.is_extended (set by the user via
        # the TUI dialog or carried over from load_image):
        #
        #   * Slot 0 must be a primary (is_extended=False). The first
        #     partition is the boot/primary slot and is required by
        #     both drivers.
        #   * Once a partition has is_extended=True, all subsequent
        #     partitions must also be extended (no primary may follow
        #     a logical -- standard MBR convention; the extended
        #     chain is contiguous after the primary block).
        #   * PPDRIVER allows up to MAX_PRIMARY_PARTITIONS=4 primaries;
        #     HDDRIVER allows exactly 1.
        #   * Per-partition floor HYBRID_MIN_PARTITION_MB (32 MB).
        #   * Primary cap HYBRID_PRIMARY_MAX_MB (255 MB; bps<=4096).
        #   * Extended cap HYBRID_MAX_PARTITION_MB (511 MB; bps<=8192).
        if partitions[0].is_extended:
            raise ValueError(
                f"first partition must be a primary; "
                f"{format_id} requires the first slot to be a primary "
                f"(boot) partition")
        primary_count = 0
        seen_extended = False
        for i, part in enumerate(partitions):
            if part.is_extended:
                seen_extended = True
            else:
                if seen_extended:
                    raise ValueError(
                        f"partition {part.name!r} at slot {i} is a "
                        f"primary but follows an extended partition; "
                        f"primaries must come before any extended "
                        f"partitions (single contiguous primary block)")
                primary_count += 1
        max_primaries = MAX_PRIMARY_PARTITIONS[format_id]
        if primary_count > max_primaries:
            raise ValueError(
                f"{format_id} allows at most {max_primaries} primary "
                f"partition(s); plan has {primary_count}. Mark the "
                f"surplus partition(s) as extended.")
        for i, part in enumerate(partitions):
            if part.size_mb < HYBRID_MIN_PARTITION_MB:
                raise ValueError(
                    f"partition {part.name!r} is {part.size_mb} MB but "
                    f"{format_id} requires >= {HYBRID_MIN_PARTITION_MB} "
                    f"MB per partition (hybrid layout requires logical "
                    f"sector size >= 1024)")
            if part.is_extended:
                cap_mb = HYBRID_MAX_PARTITION_MB
                kind = "extended"
            else:
                cap_mb = HYBRID_PRIMARY_MAX_MB
                kind = "primary slot (bps must stay <= 4096)"
            if part.size_mb > cap_mb:
                raise ValueError(
                    f"partition {part.name!r} is {part.size_mb} MB but "
                    f"{format_id} {kind} cap is {cap_mb} MB; lower the "
                    f"size or change its kind")

    # Decide the MBR primary vs. extended-chain split.
    #
    # On hybrid formats (PPDRIVER / HDDRIVER), the user controls this
    # per-partition via Partition.is_extended; we trust the flag here
    # (validation above already enforced "primaries are contiguous and
    # come first" so primary_count = leading partitions with
    # is_extended=False).
    #
    # On AHDI we derive the layout from the partition count -- AHDI
    # has no user-facing primary/extended toggle yet; the XGM chain
    # kicks in automatically when N > 4 (slot 3 becomes the chain
    # head). We back-fill Partition.is_extended for AHDI so the EBR-
    # assignment loop below can trust the flag uniformly.
    if format_id == FORMAT_AHDI:
        layout = partition_layout(format_id, len(partitions))
        plan.primary_count = layout["primary_count"]
        plan.has_extended = layout["has_extended"]
        for i, part in enumerate(partitions):
            part.is_extended = (i >= plan.primary_count)
    else:
        plan.primary_count = sum(1 for p in partitions if not p.is_extended)
        plan.has_extended = any(p.is_extended for p in partitions)

    # Per-format gap between an EBR / XGM-descriptor sector and the
    # partition data behind it. Hybrid formats cylinder-align logicals
    # 63 sectors after the EBR (PC 255 x 63 geometry); AHDI XGM uses a
    # tight 1-sector gap. See hybrid_logical_pad_sectors() docstring.
    logical_pad = hybrid_logical_pad_sectors(format_id)
    next_lba = first_partition_start_lba(format_id)
    for part in partitions:
        if part.is_extended:
            part.ebr_lba = next_lba
            next_lba += logical_pad
        else:
            part.ebr_lba = 0
        part.size_sectors = mb_to_sectors_512(part.size_mb)
        geom = compute_partition_geometry(format_id, part.size_sectors)

        # When ratio > 1 (hybrid TOS&DOS), the DOS spfat picked by
        # mkfs.vfat must be divisible by ratio so the synthesized TOS BPB
        # has an integer spfat. Round the partition size down to the
        # nearest cluster-aligned value that satisfies this.
        ratio = geom["tos_bps"] // SECTOR_SIZE if geom["tos_bps"] else 1
        if format_id in (FORMAT_PPDRIVER, FORMAT_HDDRIVER) and ratio > 1:
            aligned = align_partition_for_hybrid(part.size_sectors, ratio)
            if aligned is None:
                raise ValueError(
                    f"partition {part.name!r} ({part.size_mb} MB) cannot be "
                    f"aligned for ratio={ratio}; try a different size")
            if aligned != part.size_sectors:
                # Update reported size to what will actually be created.
                part.size_sectors = aligned
                part.size_mb = (aligned * SECTOR_SIZE) // MIB

        part.dos_bps = geom["dos_bps"]
        part.dos_spc = geom["dos_spc"]
        part.dos_res = geom["dos_res"]
        part.tos_bps = geom["tos_bps"]
        part.start_lba = next_lba
        next_lba = part.start_lba + part.size_sectors

    # Silently bump the image size if rounding left us short by a few
    # sectors; the overhead is well under 1 KB so it doesn't surprise users.
    tail_needed = next_lba
    if tail_needed > plan.image_sectors:
        plan.image_sectors = tail_needed

    return plan


def ahdi_partition_id(partition_mb: int) -> bytes:
    """Pick the AHDI partition ident strictly from the partition's
    logical sector size (which choose_logical_sector_size derives from
    its 512-byte sector count).

    Per AHDI 3.0 / the Atari Compendium (validated against the
    Compendium notebook -- see CLAUDE.md):
      - GEM is the small-partition ident: bps == 512.
      - BGM (Big GEM) is the large-sector ident: bps > 512.
      - Mixing the two -- ident=GEM with bps>512, or ident=BGM with
        bps=512 -- is technically malformed. Legacy drivers (original
        AHDI, SCSI Tools) may refuse to mount or corrupt data past
        the first 32 MB of physical sectors when they see ident=GEM
        but the BPB reports bps>512.

    The choose_logical_sector_size() doubling rule keeps bps=512 only
    while clusters_at_spc2 <= 32765, i.e. partition_sec_512 <= 65530
    (~31.99 MB). At 32 MB it doubles to bps=1024. So:
      - <= 31 MB: bps=512, ident=GEM
      - >= 32 MB: bps>=1024, ident=BGM

    Earlier revisions of this function accepted an `is_first` flag
    that forced b"GEM" at slot 0 regardless of size. That force is
    gone -- the GEM-on-slot-0 invariant for legacy-driver boot
    compatibility is preserved by capping slot 0 at AHDI_GEM_MAX_MB
    (31 MB permissive / 16 MB strict) via partition_cap_mb(), so any
    partition that lands at slot 0 naturally falls in the GEM region
    and ident=GEM picked here is consistent with the BPB's bps=512.
    Forcing GEM at slot 0 with size 32 MB would have produced the
    malformed combination flagged above.
    """
    sec_512 = mb_to_sectors_512(partition_mb)
    bps = choose_logical_sector_size(sec_512)
    return b"GEM" if bps == 512 else b"BGM"


def build_image(plan: ImagePlan, progress=None) -> None:
    """Materialise `plan` to disk at `plan.image_path`.

    `progress`, when not None, is invoked with a single string argument
    at each major step of the pipeline (allocation, per-partition
    format, BPB synthesis, root-sector write, extended-chain write).
    Useful for surfacing progress in interactive callers (TUI). The
    callback runs in the same thread as the writer; raising from it
    aborts the build.
    """
    def _emit(msg):
        if progress is not None:
            progress(msg)

    # Step 1: allocate the image file (sparse where possible).
    image_bytes = plan.image_sectors * SECTOR_SIZE
    _emit(f"Allocating {image_bytes // MIB} MB image...")
    try:
        with open(plan.image_path, "wb") as f:
            f.truncate(image_bytes)
    except OSError as e:
        raise RuntimeError(f"cannot create {plan.image_path}: {e}") from e

    # Step 2: for each partition, format a temp file as FAT16 and splice
    # the bytes into the main image at the partition's physical offset.
    n = len(plan.partitions)
    for i, part in enumerate(plan.partitions):
        _emit(f"Writing partition {i + 1}/{n}: {part.name} "
              f"({part.size_mb} MB)...")
        tmp_fd, tmp_path = tempfile.mkstemp(prefix="atari_hd_",
                                            suffix=".fatpart")
        os.close(tmp_fd)
        try:
            run_mkfs(
                out_path=tmp_path,
                partition_sectors_512=part.size_sectors,
                sector_size=part.dos_bps,
                sectors_per_cluster=part.dos_spc,
                reserved_sectors=part.dos_res,
                label=part.name,
                disable_fat_align=(plan.format_id != FORMAT_AHDI),
                # Hybrid formats need a stripped EBPB to match real
                # PPDRIVER / HDDRIVER bytes; AHDI keeps the standard
                # full EBPB (real HDDRIVER pure-AHDI images carry it
                # too -- e.g. /Volumes/TESTDEV/Atari4gb.vhd).
                strip_ebpb=(plan.format_id != FORMAT_AHDI),
            )
            partition_offset_bytes = part.start_lba * SECTOR_SIZE
            copy_file_into_image(tmp_path, plan.image_path,
                                 partition_offset_bytes)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # Step 3: for hybrid formats, synthesize a TOS BPB at each partition's
    # firstLBA+1 (and stamp PPDRIVER's OEM on both BPBs when applicable).
    # Sector size math is handled entirely by synthesize_tos_bpb_from_dos512;
    # the DOS BPB mkfs just wrote has bps=512, spc=2*ratio, res=ratio+1 so
    # the TOS companion's FAT/root/data LBAs align physically.
    if plan.format_id in (FORMAT_PPDRIVER, FORMAT_HDDRIVER):
        _emit("Stamping TOS BPBs...")
        oem = b"PPGDODBC" if plan.format_id == FORMAT_PPDRIVER else None
        for part in plan.partitions:
            dos_bpb = read_sector(plan.image_path, part.start_lba)
            if oem is not None:
                # PPDRIVER stamps its OEM on BOTH the DOS and TOS BPBs.
                dos_bpb = overwrite_oem(dos_bpb, oem)
                write_sector(plan.image_path, part.start_lba, dos_bpb)
            tos_bpb = synthesize_tos_bpb_from_dos512(
                dos_bpb, tos_bps=part.tos_bps, oem=oem)
            write_sector(plan.image_path, part.start_lba + 1, tos_bpb)

    # Step 3.5 (AHDI bootable only): overlay ICD's BPB-with-
    # continuation-IPL on the boot partition's first sector, then
    # write the user's ICDBOOT.PRG bytes at FAT cluster 2.
    # Order matters:
    #   (a) stamp_icd_bpb_continuation runs FIRST so the BPB ends
    #       up with ICD's nroot=256 (and the rest of the IPL code).
    #   (b) install_icdboot_sys reads that BPB to compute cluster-2
    #       LBA; with nroot=256 root_secs=16 and data_lba shifts
    #       16 sectors closer to the BPB. Driver bytes land at the
    #       correct LBA the IPL will read from.
    # Without (a), the sector-0 IPL jumps into a vanilla MSWIN4.1
    # BPB, lands in illegal 68000 bytes, and the driver never
    # registers -- symptom: image looks correct but Atari won't
    # recognize the disk on cold boot.
    if plan.format_id == FORMAT_AHDI and plan.ahdi_driver_path:
        with open(plan.ahdi_driver_path, "rb") as f:
            driver_bytes = f.read()
        if len(driver_bytes) < 2 or driver_bytes[:2] != b"\x60\x1a":
            raise RuntimeError(
                f"AHDI driver {plan.ahdi_driver_path!r} doesn't look "
                f"like an Atari .PRG (expected magic 0x601A at offset 0; "
                f"run tools/check_icd_driver.py to validate).")
        _emit("Stamping ICD BPB continuation IPL on boot partition...")
        stamp_icd_bpb_continuation(plan)
        install_icdboot_sys(plan, driver_bytes, progress=progress)

    # Step 4: write the root sector (sector 0) describing all partitions.
    _emit("Writing partition table...")
    if plan.format_id == FORMAT_AHDI:
        if plan.ahdi_driver_path:
            # Bootable AHDI: embed ICD's IPL verbatim from the asset and
            # patch in our partition table + sigword.
            root = patch_icd_boot_sector(plan)
        else:
            root = build_root_sector_ahdi(plan)
    elif plan.format_id == FORMAT_PPDRIVER:
        if plan.ppdriver_bootable:
            # Bootable PPDRIVER: embed the bundled boot blob's sector 0
            # (PPDRIVER's IPL) and patch in our partition table + disk
            # signature + $1234 adjust word at 0x1BC.
            root = patch_pp_boot_sector(plan)
        else:
            root = build_root_sector_ppdriver(plan)
    elif plan.format_id == FORMAT_HDDRIVER:
        root = build_root_sector_hddriver(plan)
    else:
        raise ValueError(f"unknown format {plan.format_id!r}")
    write_sector(plan.image_path, 0, root)

    # Step 4.5 (PPDRIVER bootable only): write the pre-partition driver
    # bytes (LBA 1..14) verbatim from the asset. Sector 0 was already
    # patched and written above; this fills in the secondary IPL + the
    # bundled .PRG driver. LBA 15..62 (cylinder-alignment slack) stay
    # zero from the initial allocation -- no write needed.
    if plan.format_id == FORMAT_PPDRIVER and plan.ppdriver_bootable:
        _emit("Writing PPDRIVER driver blob (LBA 1..14)...")
        install_pp_driver_blob(plan)

    # Step 5: write the extended-chain descriptors for logical partitions.
    # PPERA / HDDRIVE use MBR EBR chains (type 0x0F); AHDI uses its native
    # AHDI XGM chain. Each descriptor's first slot references the logical
    # partition right behind it (relative to the descriptor's own LBA);
    # the next-link slot references the next descriptor (relative to the
    # chain's base = the first descriptor's LBA).
    if plan.has_extended:
        _emit("Writing extended-chain descriptors...")
        logicals = plan.partitions[plan.primary_count:]
        chain_base = logicals[0].ebr_lba
        for i, part in enumerate(logicals):
            if i + 1 < len(logicals):
                next_part = logicals[i + 1]
                next_desc_abs = next_part.ebr_lba
                # "count" of the next-link entry: the size of the next
                # sub-region (next descriptor + its partition). Works the
                # same for MBR EBR and AHDI XGM conventions.
                next_chain_size = next_part.size_sectors + 1
            else:
                next_desc_abs = None
                next_chain_size = 0

            if plan.format_id == FORMAT_AHDI:
                # Logicals in the XGM chain are never the boot partition.
                desc = build_xgm_descriptor_sector(
                    logical_abs_start=part.start_lba,
                    logical_size=part.size_sectors,
                    logical_ident=ahdi_partition_id(part.size_mb),
                    desc_abs_lba=part.ebr_lba,
                    xgm_base_abs_lba=chain_base,
                    next_desc_abs_lba=next_desc_abs,
                    next_chain_size=next_chain_size,
                )
            else:
                # Real PPDRIVER and HDDRIVER images both use 0x05
                # (CHS-extended) for the next-EBR-link byte inside
                # an EBR, even when the OUTER container at MBR slot 1
                # is 0x0F (LBA-extended). Verified against a real
                # PPDRIVER 1 GB raw dump: outer = 0x0F, chain links
                # = 0x05 throughout. Standard DOS convention.
                ext_type = MBR_TYPE_EXTENDED_CHS
                desc = build_ebr_sector(
                    logical_abs_start=part.start_lba,
                    logical_size=part.size_sectors,
                    ebr_abs_lba=part.ebr_lba,
                    ext_base_abs_lba=chain_base,
                    next_ebr_abs_lba=next_desc_abs,
                    next_chain_size=next_chain_size,
                    extended_type=ext_type,
                )
            write_sector(plan.image_path, part.ebr_lba, desc)


# --------------------------------------------------------------------------
# Interactive prompts
# --------------------------------------------------------------------------

def ask(prompt_text: str, default: Optional[str] = None,
        allow_blank: bool = False) -> str:
    while True:
        hint = f" [{default}]" if default else ""
        raw = input(f"{prompt_text}{hint}: ").strip()
        if not raw:
            if default is not None:
                return default
            if allow_blank:
                return ""
            print("  please enter a value.")
            continue
        return raw


def ask_int(prompt_text: str, default: Optional[int] = None,
            minimum: Optional[int] = None,
            maximum: Optional[int] = None) -> int:
    while True:
        raw = ask(prompt_text, default=str(default) if default is not None
                  else None)
        try:
            value = int(raw)
        except ValueError:
            print("  not a number.")
            continue
        if minimum is not None and value < minimum:
            print(f"  must be >= {minimum}.")
            continue
        if maximum is not None and value > maximum:
            print(f"  must be <= {maximum}.")
            continue
        return value


def ask_yes_no(prompt_text: str, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        raw = input(f"{prompt_text} {hint}: ").strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print("  please answer y or n.")


def ask_explicit_yes(prompt_text: str) -> bool:
    """Require the literal string 'YES' to continue. Used for the 16384
    sector-size warning."""
    raw = input(f"{prompt_text}: ").strip()
    return raw == "YES"


def ask_tos_compat() -> bool:
    """Ask whether to enforce TOS < 1.04 strict AHDI limits. Defaults to
    No (= target TOS 1.04 or later)."""
    print()
    print("TOS < 1.04 was the original TOS shipped with early machines")
    print("(520ST, 1040ST, Mega ST). It caps AHDI partitions tighter:")
    print("   - GEM <= 16 MB   (vs 31 MB on TOS 1.04+)")
    print("   - BGM <= 256 MB  (vs 511 MB on TOS 1.04+)")
    return ask_yes_no(
        "Force compatibility with TOS < 1.04 "
        "(original 520ST / 1040ST / Mega ST)?",
        default=False)


def ask_format() -> str:
    print()
    print("Select the on-disk layout:")
    print("  1) AHDI     - native Atari (no MBR); AHDI partition table.")
    print("  2) PPDRIVER - PPera TOS&DOS hybrid (MBR + dual BPB).")
    print("  3) HDDRIVER - HDDRIVER TOS&DOS hybrid (MBR + AHDI overlap).")
    print("              [EXPERIMENTAL: not self-bootable from this tool;")
    print("               requires HDDRUTIL.APP install on first boot --")
    print("               see BOOTABLE.md.]")
    while True:
        raw = ask("Choice (1/2/3)", default="1")
        if raw == "1":
            return FORMAT_AHDI
        if raw == "2":
            return FORMAT_PPDRIVER
        if raw == "3":
            return FORMAT_HDDRIVER
        print("  enter 1, 2, or 3.")


PROMPT_IMAGE_SIZE_PRESETS = (16, 64, 128, 256, 512, 1024, 2048, 4096)
PROMPT_IMAGE_SIZE_MIN = 16
PROMPT_IMAGE_SIZE_MAX = 8192


def ask_image_size(default_mb: int = 256) -> int:
    """Prompt-mode size picker (epic-005 / story 003). 8 preset options
    + Custom (16-8192). Default highlighted in [...] is the closest
    preset to `default_mb` (or 4 = 256 MB if no match)."""
    print()
    print("Total image size:")
    half = (len(PROMPT_IMAGE_SIZE_PRESETS) + 1) // 2
    for i in range(half):
        left = f"  {i + 1}) {PROMPT_IMAGE_SIZE_PRESETS[i]:>4} MB"
        rj = i + half
        if rj < len(PROMPT_IMAGE_SIZE_PRESETS):
            right = f"    {rj + 1}) {PROMPT_IMAGE_SIZE_PRESETS[rj]:>4} MB"
        else:
            right = ""
        print(left + right)
    print(f"  9) Custom ({PROMPT_IMAGE_SIZE_MIN}-{PROMPT_IMAGE_SIZE_MAX})")
    # Pick a default index closest to the requested default_mb.
    if default_mb in PROMPT_IMAGE_SIZE_PRESETS:
        default_idx = PROMPT_IMAGE_SIZE_PRESETS.index(default_mb) + 1
    else:
        default_idx = 4   # 256 MB
    while True:
        raw = ask("Choice (1-9)", default=str(default_idx))
        if raw.isdigit() and 1 <= int(raw) <= len(PROMPT_IMAGE_SIZE_PRESETS):
            return PROMPT_IMAGE_SIZE_PRESETS[int(raw) - 1]
        if raw == "9":
            return ask_int(
                f"Custom size (MB) [{PROMPT_IMAGE_SIZE_MIN}-"
                f"{PROMPT_IMAGE_SIZE_MAX}]",
                default=default_mb,
                minimum=PROMPT_IMAGE_SIZE_MIN,
                maximum=PROMPT_IMAGE_SIZE_MAX)
        print("  enter 1-9.")


def ask_auto_mode() -> Optional[str]:
    """Prompt for auto-partition mode. Returns AUTO_MODE_DEFAULT,
    AUTO_MODE_MAX, or None to skip (= manual partitioning)."""
    print()
    while True:
        raw = ask("Auto-fill partitions? "
                  "[N=skip / D=default / M=max]", default="N")
        k = raw.strip().lower()[:1]
        if k == "n":
            return None
        if k == "d":
            return AUTO_MODE_DEFAULT
        if k == "m":
            return AUTO_MODE_MAX
        print("  enter N, D, or M.")


def ask_filename() -> str:
    while True:
        path = ask("Output image filename",
                   default="atari_hd.img")
        if os.path.exists(path):
            if ask_yes_no(f"'{path}' already exists. Overwrite?",
                          default=False):
                try:
                    os.unlink(path)
                except OSError as e:
                    print(f"  cannot remove existing file: {e}")
                    continue
                return path
            continue
        return path


def ask_partition_name(default: str = "ATARI") -> str:
    while True:
        raw = ask("Partition / volume label (<=11 ASCII chars)",
                  default=default)
        name = raw.upper()
        if len(name) > 11:
            print("  too long (max 11 characters).")
            continue
        if not all(32 <= ord(c) < 127 for c in name):
            print("  printable ASCII only.")
            continue
        return name


# --------------------------------------------------------------------------
# Pretty printers
# --------------------------------------------------------------------------

def format_partition_table_label(format_id: str) -> str:
    return {
        FORMAT_AHDI: "AHDI (native Atari, no MBR)",
        FORMAT_PPDRIVER: "MBR + PPera TOS&DOS dual BPB",
        FORMAT_HDDRIVER: ("MBR + HDDRIVER TOS&DOS dual BPB (AHDI overlap "
                           "@ 0x1DE) [EXPERIMENTAL]"),
    }[format_id]


def print_summary(plan: ImagePlan) -> None:
    print()
    print("=" * 72)
    print("IMAGE PLAN")
    print("=" * 72)
    print(f"  File       : {plan.image_path}")
    print(f"  Layout     : {format_partition_table_label(plan.format_id)}")
    if plan.format_id == FORMAT_AHDI:
        mode = "TOS < 1.04 (strict)" if plan.strict_tos else "TOS 1.04+"
        print(f"  TOS compat : {mode}")
        if plan.ahdi_driver_path:
            print(f"  Bootable   : yes (driver: "
                  f"{plan.ahdi_driver_path})")
    if plan.format_id == FORMAT_PPDRIVER and plan.ppdriver_bootable:
        print(f"  Bootable   : yes (bundled PPDRIVER boot blob)")
    print(f"  Image size : {plan.image_mb} MB "
          f"({plan.image_sectors} x 512-byte sectors)")
    print(f"  Partitions : {len(plan.partitions)}")
    print()
    header = (f"   {'#':>2}  {'name':<11}  {'size MB':>8}  "
              f"{'sectors':>10}  {'startLBA':>10}  {'DOS bps':>8}  "
              f"{'TOS bps':>8}  AHDI")
    print(header)
    print("   " + "-" * (len(header) - 3))
    for i, part in enumerate(plan.partitions, start=1):
        ahdi_tag = ahdi_partition_id(part.size_mb).decode() \
            if plan.format_id in (FORMAT_AHDI, FORMAT_HDDRIVER) else "-"
        tos_tag = str(part.tos_bps) if part.tos_bps else "-"
        print(f"   {i:>2}  {part.name:<11}  {part.size_mb:>8}  "
              f"{part.size_sectors:>10}  {part.start_lba:>10}  "
              f"{part.dos_bps:>8}  {tos_tag:>8}  {ahdi_tag}")
    print("=" * 72)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def prompt_partitions(format_id: str, image_mb: int,
                      strict_tos: bool = False) -> List[Partition]:
    """Interactively collect one or more Partition entries. Honors the
    per-format cap, the remaining-space budget, and the AHDI TOS-compat
    per-partition cap. The 16384-byte-sector warning fires per partition."""
    max_count = MAX_PARTITIONS[format_id]
    header_overhead_mb = 1   # conservative: 1 MB reserved for header/table
    available_mb = max(image_mb - header_overhead_mb, 0)
    partitions: List[Partition] = []

    while len(partitions) < max_count and available_mb >= MIN_PARTITION_MB:
        idx = len(partitions) + 1
        slot = len(partitions)    # 0-based index of the partition we're adding
        # Slot 0 on AHDI is the boot (GEM) partition with a tighter cap.
        slot_cap_mb = partition_cap_mb(format_id, strict_tos, slot)
        print()
        print(f"-- Partition {idx} / {max_count} "
              f"(remaining image space: {available_mb} MB) --")
        if format_id == FORMAT_AHDI and slot == 0:
            print(f"   (AHDI boot partition -- must be GEM, "
                  f"max {slot_cap_mb} MB)")
        # Upper bound is the lesser of remaining-space and the per-slot cap.
        partition_max_mb = min(available_mb, slot_cap_mb)
        default_size = min(128, partition_max_mb)
        size_mb = ask_int(
            f"Size (MB) [{MIN_PARTITION_MB}..{partition_max_mb}]",
            default=default_size,
            minimum=MIN_PARTITION_MB, maximum=partition_max_mb)

        size_sectors = mb_to_sectors_512(size_mb)
        atari_bps = choose_logical_sector_size(size_sectors)
        if atari_bps > SECTOR_SIZE_WARN_THRESHOLD:
            print()
            print("!! WARNING -- 16384-byte Atari-side logical sectors !!")
            print(
                "This partition will be readable on real Atari hardware with a\n"
                "driver that supports 16 KB sectors (e.g. HDDRIVER), but the\n"
                "SidecarTridge emulator has a 34 KB BCB rebind pool and CANNOT\n"
                "back 16 KB sectors. Read attempts past the first sector\n"
                "corrupt memory and typically produce 4 bus-error bombs.\n"
                "\n"
                "Type YES (capitals) to accept, anything else re-prompts.")
            if not ask_explicit_yes("Accept 16384-byte sectors for this partition"):
                print("  skipping; pick a smaller size.")
                continue
        elif atari_bps > 512 and format_id == FORMAT_AHDI:
            # AHDI is single-BPB, so the Atari-facing logical sector size is
            # ALSO the FAT filesystem's sector size -- and macOS msdosfs only
            # accepts 512-byte sectors. Flag it. (Hybrid formats dodge this
            # because their DOS view stays at 512 bytes even when the TOS
            # companion uses larger sectors.)
            print(f"  note: AHDI uses {atari_bps}-byte logical sectors here")
            print(
                "        (Hatari convention). This is required for Atari\n"
                "        compatibility above ~16 MB, but macOS cannot mount\n"
                "        such partitions -- msdosfs only supports 512-byte\n"
                "        logical sectors. Use Linux, mtools, or the emulator\n"
                "        itself to put files in. (PPDRIVER/HDDRIVER hybrid\n"
                "        layouts do NOT have this limitation.)")

        default_name = f"ATARI{idx}" if len(partitions) > 0 else "ATARI"
        name = ask_partition_name(default=default_name)

        partitions.append(Partition(name=name, size_mb=size_mb))
        available_mb -= size_mb

        if len(partitions) >= max_count:
            print(f"  partition cap for {format_id} reached ({max_count}).")
            break
        if available_mb < MIN_PARTITION_MB:
            print("  not enough space left for another partition.")
            break
        if not ask_yes_no(f"Add partition {len(partitions) + 1}?",
                          default=False):
            break

    if not partitions:
        raise RuntimeError("no partitions were defined — nothing to build")
    return partitions


def _validate_ahdi_driver(path: str) -> Optional[str]:
    """Sanity-check the user's --ahdi-driver argument before any prompt
    interaction. Returns an error message (string) on failure or None
    on success."""
    if not os.path.exists(path):
        return f"--ahdi-driver path does not exist: {path!r}"
    try:
        with open(path, "rb") as f:
            magic = f.read(2)
    except OSError as e:
        return f"--ahdi-driver path is unreadable: {path!r} ({e})"
    if magic != b"\x60\x1a":
        return (f"--ahdi-driver {path!r} doesn't start with the Atari "
                f".PRG magic 0x601A (got 0x{magic.hex()}). Run "
                f"tools/check_icd_driver.py to validate.")
    return None


def main(ahdi_driver_path: Optional[str] = None,
         ppdriver_bootable: bool = False,
         size_mb: Optional[int] = None,
         auto_mode: Optional[str] = None,
         auto_n: Optional[int] = None) -> int:
    print("SidecarTridge Atari HD image builder")

    if ahdi_driver_path and ppdriver_bootable:
        sys.stderr.write(
            "ERROR: --ahdi-driver and --ppdriver-bootable are "
            "mutually exclusive (different formats).\n")
        return 1

    if ahdi_driver_path:
        # Bootable AHDI implies the format choice; skip the prompt.
        format_id = FORMAT_AHDI
        print(f"Format     : AHDI (bootable; embedding "
              f"{os.path.basename(ahdi_driver_path)})")
    elif ppdriver_bootable:
        format_id = FORMAT_PPDRIVER
        print("Format     : PPDRIVER (bootable; embedding bundled "
              "boot blob)")

    image_path = ask_filename()

    # Epic-005 / story 003: size picker after the filename prompt.
    # --size flag pre-fills; otherwise show the 8-preset + custom menu.
    if size_mb is not None:
        if not (PROMPT_IMAGE_SIZE_MIN <= size_mb <= PROMPT_IMAGE_SIZE_MAX):
            sys.stderr.write(
                f"ERROR: --size {size_mb} outside range "
                f"{PROMPT_IMAGE_SIZE_MIN}..{PROMPT_IMAGE_SIZE_MAX}.\n")
            return 1
        image_mb = size_mb
        print(f"Image size : {image_mb} MB (from --size)")
    else:
        # Use the format's existing default-MB hint where it lands in
        # the preset list.
        if not ahdi_driver_path and not ppdriver_bootable:
            # Format not yet picked; guess at AHDI default for the
            # picker's preselection. The actual format prompt comes
            # right after.
            default_for_picker = DEFAULT_IMAGE_MB[FORMAT_AHDI]
        else:
            default_for_picker = DEFAULT_IMAGE_MB[format_id]
        image_mb = ask_image_size(default_mb=default_for_picker)

    if not ahdi_driver_path and not ppdriver_bootable:
        format_id = ask_format()

    # TOS compatibility only matters for AHDI (the hybrid formats route
    # through the DOS view which doesn't care about TOS BGM limits).
    strict_tos = ask_tos_compat() if format_id == FORMAT_AHDI else False

    # Epic-005 / story 003: auto-partition prompt after format +
    # strict-TOS. --auto skips the prompt; auto=off forces manual.
    if auto_mode is not None:
        if auto_mode == "off":
            chosen_auto = None
        elif auto_mode in (AUTO_MODE_DEFAULT, AUTO_MODE_MAX):
            chosen_auto = auto_mode
        else:
            sys.stderr.write(
                f"ERROR: --auto value {auto_mode!r} must be one of "
                f"'default', 'max', 'off'.\n")
            return 1
    else:
        chosen_auto = ask_auto_mode()

    if chosen_auto is not None:
        bootable = (ahdi_driver_path is not None
                    and format_id == FORMAT_AHDI) or (
            ppdriver_bootable and format_id == FORMAT_PPDRIVER)
        if auto_n is not None:
            n_val = auto_n
        else:
            # Compute the natural default and prompt for an override.
            natural = _auto_natural_n_prompt(
                format_id, image_mb, chosen_auto, strict_tos, bootable)
            n_val = ask_int(
                f"Number of partitions (default {natural}, 1-"
                f"{MAX_PARTITIONS[format_id]})",
                default=natural, minimum=1,
                maximum=MAX_PARTITIONS[format_id])
        try:
            partitions = auto_partition_layout(
                format_id, image_mb, chosen_auto, n_limit=n_val,
                strict_tos=strict_tos, bootable=bootable)
        except ValueError as e:
            sys.stderr.write(f"ERROR: auto-fill failed: {e}\n")
            return 1
        print(f"Auto-filled {len(partitions)} partition(s) "
              f"(mode={chosen_auto}).")
    else:
        partitions = prompt_partitions(format_id, image_mb, strict_tos)

    plan = plan_image(format_id, image_path, image_mb, partitions,
                      strict_tos=strict_tos,
                      ahdi_driver_path=ahdi_driver_path,
                      ppdriver_bootable=ppdriver_bootable)
    print_summary(plan)
    if not ask_yes_no("Proceed with image creation?", default=True):
        print("Aborted.")
        return 1

    try:
        build_image(plan)
    except Exception as e:
        sys.stderr.write(f"ERROR: {e}\n")
        if os.path.exists(plan.image_path):
            try:
                os.unlink(plan.image_path)
            except OSError:
                pass
        return 2

    print()
    print(f"Done. Wrote {plan.image_path} "
          f"({plan.image_sectors * SECTOR_SIZE // MIB} MB, "
          f"{len(plan.partitions)} partition(s)).")
    if plan.format_id == FORMAT_HDDRIVER:
        print()
        print("Note: HDDRIVER format is EXPERIMENTAL.")
        print("- Images aren't self-bootable from this tool. Run "
              "HDDRUTIL.APP")
        print("  from the HDDRIVER distribution on the target Atari to "
              "install")
        print("  the per-disk driver on first boot.")
        print("- The dual-BPB byte-fidelity claim has been verified "
              "against real")
        print("  PPDRIVER/HDDRIVER reference dumps but real-hardware "
              "boot from")
        print("  this tool's output hasn't been validated end-to-end.")
        print("See BOOTABLE.md (HDDRIVER section) for the full workflow.")
    return 0


# --------------------------------------------------------------------------
# TUI / prompt-mode launcher (epic-003 / story 009)
# --------------------------------------------------------------------------

def _parse_args(argv=None):
    """Parse the launcher's two TUI/prompt selector flags. argparse
    auto-rejects --tui --no-tui together via the mutually-exclusive
    group, so we don't have to."""
    p = argparse.ArgumentParser(
        prog="atari_hd.py",
        description=("Build Atari ST hard-disk images "
                     "(AHDI / PPDRIVER / HDDRIVER)."),
        epilog=("Default: TUI when both stdin and stdout are a "
                "terminal; otherwise the linear prompt flow."))
    p.add_argument(
        "--version", action="version",
        version=f"atari-hd {_read_version()}")
    g = p.add_mutually_exclusive_group()
    g.add_argument(
        "--tui", action="store_true",
        help=("Force the terminal UI even when stdin/stdout are not "
              "a TTY (mainly for debug)."))
    g.add_argument(
        "--no-tui", action="store_true",
        help="Force the linear prompt flow even on a TTY.")
    p.add_argument(
        "--ahdi-driver", metavar="PATH", default=None,
        help=("Make a self-bootable AHDI image. PATH must point to a "
              "user-supplied AHDI driver binary (e.g. ICDBOOT.PRG from "
              "ICD Pro 6.5.5 -- run tools/check_icd_driver.py against "
              "it first to confirm the .PRG magic and SHA-256). The "
              "driver is embedded as /ICDBOOT.SYS at FAT cluster 2 of "
              "the boot partition and ICD's IPL is stamped at sector "
              "0. Implies AHDI format. Honored in both prompt mode "
              "and TUI (the TUI starts with bootable mode pre-set)."))
    p.add_argument(
        "--ppdriver-bootable", action="store_true",
        help=("Make a self-bootable PPDRIVER image using the bundled "
              "PPDRIVER boot blob (assets/pp_boot_blob.bin -- LBA 0..14 "
              "of a real PPDRIVER reference disk). Unlike "
              "--ahdi-driver, no path is required because PPDRIVER's "
              "boot data lives entirely in the pre-partition gap, not "
              "as a file inside the FAT. Implies PPDRIVER format. "
              "Honored in both prompt mode and TUI."))
    p.add_argument(
        "--size", metavar="MB", type=int, default=None,
        help=("Pre-fill the image-size prompt. Must be in "
              f"{PROMPT_IMAGE_SIZE_MIN}..{PROMPT_IMAGE_SIZE_MAX} MB. "
              "Skips the size-picker step in prompt mode."))
    p.add_argument(
        "--auto", metavar="MODE", choices=["default", "max", "off"],
        default=None,
        help=("Auto-fill partitions. 'default' = small boot + as few "
              "max-sized data slots as possible; 'max' = boot + "
              "remaining space split equally across MAX_PARTITIONS "
              "slots; 'off' = manual partition-by-partition prompt. "
              "When provided, skips the auto-fill prompt."))
    p.add_argument(
        "--auto-n", metavar="N", type=int, default=None,
        help=("N-limit for --auto: total partition count (boot "
              "included). 'default' mode caps the natural slot count "
              "at N; 'max' mode divides remaining space across N-1 "
              "data slots. Ignored when --auto=off."))
    return p.parse_args(argv)


def _should_use_tui(args) -> bool:
    """Resolve the TUI-vs-prompt choice. Explicit flags win; otherwise
    require *both* stdin and stdout to be TTYs (the TUI has nothing to
    draw on a redirected stdout, and read_key() would spin on a
    redirected stdin)."""
    # The TUI now surfaces both bootable flags (story 012), so we no
    # longer force prompt mode when --ahdi-driver / --ppdriver-bootable
    # are supplied. Explicit flags still win; otherwise default to TUI
    # only when both stdin and stdout are TTYs.
    if args.tui:
        return True
    if args.no_tui:
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


def _run_tui(ahdi_driver_path: Optional[str] = None,
              ppdriver_bootable: bool = False) -> int:
    """Launch the TUI. Lazy-imports the tui package so prompt-mode
    invocations don't pay its startup cost.

    Optional bootable-mode kwargs forward CLI flags into the TUI's
    initial state (story 012). When provided, the TUI starts with
    bootable mode pre-set instead of forcing prompt mode.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    from tui.app import main as tui_main
    return tui_main(ahdi_driver_path=ahdi_driver_path,
                     ppdriver_bootable=ppdriver_bootable)


if __name__ == "__main__":
    args = _parse_args()
    if args.ahdi_driver and args.ppdriver_bootable:
        sys.stderr.write(
            "ERROR: --ahdi-driver and --ppdriver-bootable are mutually "
            "exclusive (different formats).\n")
        sys.exit(1)
    if args.ahdi_driver:
        err = _validate_ahdi_driver(args.ahdi_driver)
        if err:
            sys.stderr.write(f"ERROR: {err}\n")
            sys.exit(1)
    if _should_use_tui(args):
        sys.exit(_run_tui(ahdi_driver_path=args.ahdi_driver,
                           ppdriver_bootable=args.ppdriver_bootable))
    sys.exit(main(ahdi_driver_path=args.ahdi_driver,
                  ppdriver_bootable=args.ppdriver_bootable,
                  size_mb=args.size,
                  auto_mode=args.auto,
                  auto_n=args.auto_n))
