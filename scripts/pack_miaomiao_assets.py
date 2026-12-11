#!/usr/bin/env python3
"""
Pack CoreS3 "MiaoMiao" (喵喵) custom LVGL 9.5 assets.bin in ESP-IDF mmap_assets format.

Takes 10 source PNG sprites (1024x768, solid #FFF7EC background), applies a unified
crop box and LANCZOS downscale to 220x176 standard non-interlaced 8-bit RGB PNGs so
the cat stays centered with a consistent paw baseline and zero overlap with the CoreS3
320x240 top status bar (y=[0,36]) or bottom subtitle bar (y=[196,240]).

Combines those 10 PNGs with the existing verified srmodels.bin (WakeNet9 Hi 喵喵)
and font_noto_sans_common_20_4.bin, plus an index.json providing:
  - warm storybook #FFF7EC / #5C4033 light & dark skins
  - 23 emoji_collection mappings (all 21 standard Xiaozhi emotions + listening + music)
    reusing the 10 PNG files with zero flash duplication.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import struct
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from PIL import Image
except ImportError:  # pragma: no cover - optional when only validating binary format
    Image = None  # type: ignore[assignment]

MMAP_NAME_LEN = 32
MMAP_ENTRY_FMT = "<32sIIHH"
MMAP_ENTRY_SIZE = struct.calcsize(MMAP_ENTRY_FMT)
MMAP_HEADER_FMT = "<III"
MMAP_HEADER_SIZE = struct.calcsize(MMAP_HEADER_FMT)
MMAP_ITEM_MAGIC = b"ZZ"
MMU_PAGE_SIZE = 64 * 1024

DEFAULT_BG_COLOR = "#FFF7EC"
DEFAULT_TEXT_COLOR = "#5C4033"
DEFAULT_CROP_BOX = (162, 108, 862, 668)  # 700x560 (5:4), centered at x=512
DEFAULT_OUT_SIZE = (220, 176)
MAX_ASSETS_BYTES = int(2.2 * 1024 * 1024)
MAX_MMU_PAGES = 36

SOURCE_SPRITE_NAMES: Tuple[str, ...] = (
    "neutral",
    "listening",
    "happy",
    "music",
    "thinking",
    "sleepy",
    "loving",
    "laughing",
    "surprised",
    "sad",
)

# 23 emoji mappings (21 standard Xiaozhi emotions + listening + music) -> 10 PNGs
EMOJI_MAPPINGS: Tuple[Tuple[str, str], ...] = (
    ("neutral", "neutral.png"),
    ("relaxed", "neutral.png"),
    ("listening", "listening.png"),
    ("music", "music.png"),
    ("happy", "happy.png"),
    ("confident", "happy.png"),
    ("winking", "happy.png"),
    ("cool", "happy.png"),
    ("delicious", "happy.png"),
    ("laughing", "laughing.png"),
    ("funny", "laughing.png"),
    ("silly", "laughing.png"),
    ("loving", "loving.png"),
    ("kissy", "loving.png"),
    ("embarrassed", "loving.png"),
    ("thinking", "thinking.png"),
    ("confused", "thinking.png"),
    ("sleepy", "sleepy.png"),
    ("surprised", "surprised.png"),
    ("shocked", "surprised.png"),
    ("sad", "sad.png"),
    ("crying", "sad.png"),
    ("angry", "sad.png"),
)


def parse_hex_color(color: str) -> Tuple[int, int, int]:
    c = color.strip()
    if len(c) != 7 or not c.startswith("#"):
        raise ValueError(f"Invalid #RRGGBB color: {color!r}")
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def sort_key(filename: str) -> Tuple[str, str]:
    base, ext = os.path.splitext(filename)
    return (ext, base)


def compute_checksum(data: bytes) -> int:
    return sum(data) & 0xFFFF


def parse_png_ihdr(png_bytes: bytes) -> Tuple[int, int, int, int, int, int, int]:
    if len(png_bytes) < 33 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n" or png_bytes[12:16] != b"IHDR":
        raise ValueError("Invalid PNG header / IHDR chunk")
    return struct.unpack(">IIBBBBB", png_bytes[16:29])


def unpack_mmap_assets(data: bytes) -> Dict[str, bytes]:
    if len(data) < MMAP_HEADER_SIZE:
        raise ValueError(f"Assets binary too short ({len(data)} bytes)")

    stored_files, stored_checksum, stored_len = struct.unpack_from(MMAP_HEADER_FMT, data, 0)
    if stored_len != len(data) - MMAP_HEADER_SIZE:
        raise ValueError(
            f"Length mismatch: header stored_len={stored_len}, actual={len(data) - MMAP_HEADER_SIZE}"
        )

    calc_checksum = compute_checksum(data[MMAP_HEADER_SIZE:])
    if calc_checksum != stored_checksum:
        raise ValueError(
            f"Checksum mismatch: header=0x{stored_checksum:04x}, calculated=0x{calc_checksum:04x}"
        )

    table_end = MMAP_HEADER_SIZE + stored_files * MMAP_ENTRY_SIZE
    if table_end > len(data):
        raise ValueError("Asset table exceeds binary length")

    files: Dict[str, bytes] = {}
    for i in range(stored_files):
        entry_off = MMAP_HEADER_SIZE + i * MMAP_ENTRY_SIZE
        raw_name, size, offset, _w, _h = struct.unpack_from(MMAP_ENTRY_FMT, data, entry_off)
        name = raw_name.split(b"\x00", 1)[0].decode("utf-8")
        item_start = table_end + offset
        item_end = item_start + 2 + size
        if item_end > len(data):
            raise ValueError(f"Asset {name!r} payload out of bounds")
        magic = data[item_start : item_start + 2]
        if magic != MMAP_ITEM_MAGIC:
            raise ValueError(f"Asset {name!r} invalid magic {magic!r}, expected {MMAP_ITEM_MAGIC!r}")
        files[name] = data[item_start + 2 : item_end]

    return files


def pack_mmap_assets(files: Dict[str, bytes]) -> bytes:
    ordered_names = sorted(files.keys(), key=sort_key)
    merged_data = bytearray()
    table = bytearray()

    for name in ordered_names:
        name_bytes = name.encode("utf-8")
        if len(name_bytes) >= MMAP_NAME_LEN:
            raise ValueError(f"Asset filename too long (>={MMAP_NAME_LEN} bytes): {name!r}")
        payload = files[name]
        offset = len(merged_data)
        merged_data.extend(MMAP_ITEM_MAGIC)
        merged_data.extend(payload)

        fixed_name = name_bytes.ljust(MMAP_NAME_LEN, b"\x00")
        table.extend(struct.pack(MMAP_ENTRY_FMT, fixed_name, len(payload), offset, 0, 0))

    combined = bytes(table) + bytes(merged_data)
    checksum = compute_checksum(combined)
    header = struct.pack(MMAP_HEADER_FMT, len(ordered_names), checksum, len(combined))
    return header + combined


def adapt_sprite_png(
    src_path: Path,
    crop_box: Tuple[int, int, int, int],
    out_size: Tuple[int, int],
    bg_rgb: Tuple[int, int, int],
    rgba: bool = False,
    verify_border: bool = True,
) -> bytes:
    if Image is None:
        raise RuntimeError("Pillow (PIL) is required to crop/resize sprite PNGs")
    with Image.open(src_path) as im:
        rgb = im.convert("RGB")
        sw, sh = rgb.size
        left, top, right, bottom = crop_box
        if not (0 <= left < right <= sw and 0 <= top < bottom <= sh):
            raise ValueError(
                f"{src_path.name}: crop box {crop_box} out of bounds for source size {(sw, sh)}"
            )
        cropped = rgb.crop(crop_box)
        resized = cropped.resize(out_size, Image.Resampling.LANCZOS)

    if verify_border:
        pix = resized.load()
        w, h = resized.size
        for x in range(w):
            for y in (0, 1, h - 2, h - 1):
                if pix[x, y] != bg_rgb:
                    raise ValueError(
                        f"{src_path.name}: non-background pixel {pix[x, y]} at border ({x},{y}), "
                        f"expected {bg_rgb}"
                    )
        for y in range(h):
            for x in (0, 1, w - 2, w - 1):
                if pix[x, y] != bg_rgb:
                    raise ValueError(
                        f"{src_path.name}: non-background pixel {pix[x, y]} at border ({x},{y}), "
                        f"expected {bg_rgb}"
                    )

    out_im = resized.convert("RGBA") if rgba else resized
    buf = io.BytesIO()
    out_im.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()

    ihdr_w, ihdr_h, bit_depth, color_type, _comp, _flt, interlace = parse_png_ihdr(png_bytes)
    expected_ct = 6 if rgba else 2
    if (ihdr_w, ihdr_h) != out_size or bit_depth != 8 or color_type != expected_ct or interlace != 0:
        raise ValueError(
            f"{src_path.name}: unexpected PNG IHDR {(ihdr_w, ihdr_h, bit_depth, color_type, interlace)}"
        )
    return png_bytes


def build_index_json(
    srmodels_name: str,
    text_font_name: str,
    text_font_meta: Optional[dict],
    bg_color: str = DEFAULT_BG_COLOR,
    text_color: str = DEFAULT_TEXT_COLOR,
) -> dict:
    index: dict = {
        "version": 1,
        "srmodels": srmodels_name,
        "text_font": text_font_name,
    }
    if text_font_meta is not None:
        index["text_font_meta"] = text_font_meta
    index["skin"] = {
        "light": {
            "background_color": bg_color,
            "text_color": text_color,
        },
        "dark": {
            "background_color": bg_color,
            "text_color": text_color,
        },
    }
    index["emoji_collection"] = [
        {"name": emo_name, "file": filename} for emo_name, filename in EMOJI_MAPPINGS
    ]
    return index


def validate_miaomiao_assets_bin(
    bin_path: Path,
    expected_size: Tuple[int, int] = DEFAULT_OUT_SIZE,
    expected_bg_color: str = DEFAULT_BG_COLOR,
    expected_text_color: str = DEFAULT_TEXT_COLOR,
    max_bytes: int = MAX_ASSETS_BYTES,
    max_mmu_pages: int = MAX_MMU_PAGES,
) -> dict:
    raw = bin_path.read_bytes()
    total_size = len(raw)
    mmu_pages = math.ceil(total_size / MMU_PAGE_SIZE)

    if total_size >= max_bytes:
        raise ValueError(f"Assets binary too large: {total_size} bytes >= {max_bytes}")
    if mmu_pages >= max_mmu_pages:
        raise ValueError(f"MMU pages {mmu_pages} >= limit {max_mmu_pages}")

    stored_files, checksum, _stored_len = struct.unpack_from(MMAP_HEADER_FMT, raw, 0)
    files = unpack_mmap_assets(raw)

    if "index.json" not in files:
        raise ValueError("Missing index.json in packed assets")
    index = json.loads(files["index.json"].decode("utf-8"))
    if index.get("version") != 1:
        raise ValueError(f"Unexpected index.json version: {index.get('version')!r}")

    for key in ("srmodels", "text_font"):
        target = index.get(key)
        if not target or target not in files:
            raise ValueError(f"index.json {key}={target!r} not found in packed files")

    skin = index.get("skin", {})
    for mode in ("light", "dark"):
        mode_skin = skin.get(mode, {})
        if mode_skin.get("background_color") != expected_bg_color:
            raise ValueError(f"skin.{mode}.background_color mismatch: {mode_skin!r}")
        if mode_skin.get("text_color") != expected_text_color:
            raise ValueError(f"skin.{mode}.text_color mismatch: {mode_skin!r}")

    emojis = index.get("emoji_collection", [])
    if len(emojis) != len(EMOJI_MAPPINGS):
        raise ValueError(f"Expected {len(EMOJI_MAPPINGS)} emoji_collection entries, got {len(emojis)}")
    seen_names = set()
    for entry in emojis:
        emo_name = entry["name"]
        emo_file = entry["file"]
        if emo_name in seen_names:
            raise ValueError(f"Duplicate emoji name: {emo_name}")
        seen_names.add(emo_name)
        if emo_file not in files:
            raise ValueError(f"Emoji {emo_name!r} references missing file {emo_file!r}")

    expected_names = {n for n, _ in EMOJI_MAPPINGS}
    if seen_names != expected_names:
        raise ValueError(f"Emoji name set mismatch: missing={expected_names - seen_names}")

    png_stats: Dict[str, dict] = {}
    for sprite in SOURCE_SPRITE_NAMES:
        fname = f"{sprite}.png"
        if fname not in files:
            raise ValueError(f"Missing sprite PNG {fname}")
        png_bytes = files[fname]
        ihdr_w, ihdr_h, bit_depth, color_type, _c, _f, interlace = parse_png_ihdr(png_bytes)
        if (ihdr_w, ihdr_h) != expected_size:
            raise ValueError(f"{fname}: size {(ihdr_w, ihdr_h)} != expected {expected_size}")
        if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
            raise ValueError(f"{fname}: incompatible PNG format {(bit_depth, color_type, interlace)}")
        if Image is not None:
            with Image.open(io.BytesIO(png_bytes)) as decoded:
                decoded.load()
                if decoded.size != expected_size:
                    raise ValueError(
                        f"{fname}: Pillow decoded size {decoded.size} != {expected_size}"
                    )
        png_stats[fname] = {
            "bytes": len(png_bytes),
            "width": ihdr_w,
            "height": ihdr_h,
            "bit_depth": bit_depth,
            "color_type": color_type,
            "interlace": interlace,
        }

    return {
        "path": str(bin_path),
        "total_bytes": total_size,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "stored_files": stored_files,
        "checksum": f"0x{checksum:04x}",
        "mmu_pages": mmu_pages,
        "emoji_count": len(emojis),
        "png_total_bytes": sum(v["bytes"] for v in png_stats.values()),
        "png_stats": png_stats,
        "srmodels_bytes": len(files[index["srmodels"]]),
        "text_font_bytes": len(files[index["text_font"]]),
        "index_json_bytes": len(files["index.json"]),
    }


def build_miaomiao_assets(
    source_dir: Path,
    output_path: Path,
    base_assets_path: Optional[Path] = None,
    srmodels_path: Optional[Path] = None,
    text_font_path: Optional[Path] = None,
    text_font_meta: Optional[dict] = None,
    crop_box: Tuple[int, int, int, int] = DEFAULT_CROP_BOX,
    out_size: Tuple[int, int] = DEFAULT_OUT_SIZE,
    bg_color: str = DEFAULT_BG_COLOR,
    text_color: str = DEFAULT_TEXT_COLOR,
    rgba: bool = False,
    inspect_dir: Optional[Path] = None,
) -> dict:
    files: Dict[str, bytes] = {}
    srmodels_name = "srmodels.bin"
    text_font_name = "font_noto_sans_common_20_4.bin"

    if base_assets_path is not None:
        base_files = unpack_mmap_assets(base_assets_path.read_bytes())
        base_index = json.loads(base_files["index.json"].decode("utf-8"))
        srmodels_name = base_index["srmodels"]
        text_font_name = base_index["text_font"]
        if text_font_meta is None:
            text_font_meta = base_index.get("text_font_meta")
        files[srmodels_name] = base_files[srmodels_name]
        files[text_font_name] = base_files[text_font_name]
    else:
        if srmodels_path is None or text_font_path is None:
            raise ValueError("Provide either --base-assets or both --srmodels and --text-font")
        srmodels_name = srmodels_path.name
        text_font_name = text_font_path.name
        files[srmodels_name] = srmodels_path.read_bytes()
        files[text_font_name] = text_font_path.read_bytes()

    bg_rgb = parse_hex_color(bg_color)
    for sprite in SOURCE_SPRITE_NAMES:
        src_png = source_dir / f"{sprite}.png"
        if not src_png.is_file():
            raise FileNotFoundError(f"Missing required sprite PNG: {src_png}")
        files[f"{sprite}.png"] = adapt_sprite_png(
            src_png,
            crop_box=crop_box,
            out_size=out_size,
            bg_rgb=bg_rgb,
            rgba=rgba,
            verify_border=True,
        )

    index_obj = build_index_json(
        srmodels_name=srmodels_name,
        text_font_name=text_font_name,
        text_font_meta=text_font_meta,
        bg_color=bg_color,
        text_color=text_color,
    )
    files["index.json"] = (json.dumps(index_obj, indent=4, ensure_ascii=False) + "\n").encode("utf-8")

    if inspect_dir is not None:
        inspect_dir.mkdir(parents=True, exist_ok=True)
        for fname, payload in files.items():
            if fname.endswith(".png") or fname == "index.json":
                (inspect_dir / fname).write_bytes(payload)

    packed = pack_mmap_assets(files)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(packed)

    return validate_miaomiao_assets_bin(
        output_path,
        expected_size=out_size,
        expected_bg_color=bg_color,
        expected_text_color=text_color,
    )


def parse_crop(value: str) -> Tuple[int, int, int, int]:
    parts = [int(x.strip()) for x in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("Crop must be left,top,right,bottom")
    return parts[0], parts[1], parts[2], parts[3]


def parse_size(value: str) -> Tuple[int, int]:
    parts = [int(x.strip()) for x in value.lower().split("x")]
    if len(parts) != 2 or parts[0] <= 0 or parts[1] <= 0:
        raise argparse.ArgumentTypeError("Size must be WxH (e.g. 220x176)")
    return parts[0], parts[1]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pack CoreS3 MiaoMiao LVGL 9.5 assets.bin in ESP-IDF mmap_assets format."
    )
    parser.add_argument("--source-dir", type=Path, required=True, help="Directory with 10 source PNGs")
    parser.add_argument("--output", type=Path, required=True, help="Output assets .bin path")
    parser.add_argument(
        "--base-assets",
        type=Path,
        default=None,
        help="Existing assets.bin from which to copy srmodels.bin, text_font, and text_font_meta",
    )
    parser.add_argument("--srmodels", type=Path, default=None, help="Standalone srmodels.bin path")
    parser.add_argument("--text-font", type=Path, default=None, help="Standalone text font .bin path")
    parser.add_argument(
        "--crop",
        type=parse_crop,
        default=DEFAULT_CROP_BOX,
        help="Unified crop box left,top,right,bottom (default: 162,108,862,668)",
    )
    parser.add_argument(
        "--size",
        type=parse_size,
        default=DEFAULT_OUT_SIZE,
        help="Output sprite WxH (default: 220x176)",
    )
    parser.add_argument("--bg-color", default=DEFAULT_BG_COLOR, help="Skin background #RRGGBB")
    parser.add_argument("--text-color", default=DEFAULT_TEXT_COLOR, help="Skin text #RRGGBB")
    parser.add_argument("--rgba", action="store_true", help="Encode output PNGs as RGBA instead of RGB")
    parser.add_argument("--inspect-dir", type=Path, default=None, help="Optional dir to dump PNGs/index.json")

    args = parser.parse_args(argv)
    summary = build_miaomiao_assets(
        source_dir=args.source_dir,
        output_path=args.output,
        base_assets_path=args.base_assets,
        srmodels_path=args.srmodels,
        text_font_path=args.text_font,
        crop_box=args.crop,
        out_size=args.size,
        bg_color=args.bg_color,
        text_color=args.text_color,
        rgba=args.rgba,
        inspect_dir=args.inspect_dir,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
