import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import pack_miaomiao_assets as packer


def _make_minimal_rgb_png(width: int, height: int, rgb=(0xFF, 0xF7, 0xEC)) -> bytes:
    """Create a valid non-interlaced 8-bit RGB PNG using only stdlib zlib/struct."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    idat = zlib.compress(raw, level=1)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class PackMiaoMiaoAssetsTests(unittest.TestCase):
    def test_emoji_mappings_cover_all_21_standard_plus_listening_and_music(self):
        standard_21 = {
            "neutral", "happy", "laughing", "funny", "sad", "angry", "crying",
            "loving", "embarrassed", "surprised", "shocked", "thinking",
            "winking", "cool", "relaxed", "delicious", "kissy", "confident",
            "sleepy", "silly", "confused",
        }
        mapped_names = [name for name, _ in packer.EMOJI_MAPPINGS]
        self.assertEqual(len(mapped_names), 23)
        self.assertEqual(len(set(mapped_names)), 23)
        self.assertEqual(set(mapped_names), standard_21 | {"listening", "music"})

        mapped_files = {fname for _, fname in packer.EMOJI_MAPPINGS}
        expected_files = {f"{s}.png" for s in packer.SOURCE_SPRITE_NAMES}
        self.assertEqual(mapped_files, expected_files)

    def test_mmap_assets_pack_unpack_and_validate_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            png_bytes = _make_minimal_rgb_png(220, 176)
            files = {
                "font_noto_sans_common_20_4.bin": b"FONT" * 64,
                "srmodels.bin": b"SRMD" * 32,
            }
            for sprite in packer.SOURCE_SPRITE_NAMES:
                files[f"{sprite}.png"] = png_bytes

            index = packer.build_index_json(
                srmodels_name="srmodels.bin",
                text_font_name="font_noto_sans_common_20_4.bin",
                text_font_meta={"charset": "common", "size": 20, "bpp": 4, "bundle": "noto-v1"},
            )
            files["index.json"] = (json.dumps(index, indent=4) + "\n").encode("utf-8")

            packed = packer.pack_mmap_assets(files)
            out_bin = tmp_path / "miaomiao-assets.bin"
            out_bin.write_bytes(packed)

            stored_files, checksum, data_len = struct.unpack_from("<III", packed, 0)
            self.assertEqual(stored_files, 13)
            self.assertEqual(data_len, len(packed) - 12)
            self.assertEqual(checksum, sum(packed[12:]) & 0xFFFF)

            summary = packer.validate_miaomiao_assets_bin(out_bin)
            self.assertEqual(summary["stored_files"], 13)
            self.assertEqual(summary["emoji_count"], 23)
            self.assertLess(summary["mmu_pages"], 36)

            unpacked = packer.unpack_mmap_assets(packed)
            self.assertEqual(set(unpacked.keys()), set(files.keys()))
            parsed_index = json.loads(unpacked["index.json"].decode("utf-8"))
            self.assertEqual(parsed_index["skin"]["light"]["background_color"], "#FFF7EC")
            self.assertEqual(parsed_index["skin"]["light"]["text_color"], "#5C4033")
            self.assertEqual(parsed_index["skin"]["dark"]["background_color"], "#FFF7EC")
            self.assertEqual(parsed_index["skin"]["dark"]["text_color"], "#5C4033")

    def test_checksum_corruption_is_rejected(self):
        packed = bytearray(packer.pack_mmap_assets({"index.json": b"{}"}))
        packed[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            packer.unpack_mmap_assets(bytes(packed))

    @unittest.skipUnless(packer.Image is not None, "Pillow not installed")
    def test_end_to_end_pillow_crop_and_pack_from_base_assets(self):
        Image = packer.Image
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "src"
            src_dir.mkdir()
            bg = packer.parse_hex_color(packer.DEFAULT_BG_COLOR)
            for idx, sprite in enumerate(packer.SOURCE_SPRITE_NAMES):
                im = Image.new("RGB", (1024, 768), bg)
                # Draw a small colored patch safely inside the unified crop box
                for y in range(300, 500):
                    for x in range(420, 600):
                        im.putpixel((x, y), (200 - idx * 10, 120 + idx * 5, 90))
                im.save(src_dir / f"{sprite}.png", format="PNG")

            base_index = {
                "version": 1,
                "srmodels": "srmodels.bin",
                "text_font": "font_noto_sans_common_20_4.bin",
                "text_font_meta": {"charset": "common", "size": 20, "bpp": 4, "bundle": "noto-v1"},
            }
            base_bin = tmp_path / "base.bin"
            base_bin.write_bytes(
                packer.pack_mmap_assets(
                    {
                        "srmodels.bin": b"WN9_HIMIAOMIAO_DATA",
                        "font_noto_sans_common_20_4.bin": b"NOTO_COMMON_20_4",
                        "index.json": json.dumps(base_index).encode("utf-8"),
                    }
                )
            )

            out_bin = tmp_path / "xiaozhi-cores3-miaomiao-assets.bin"
            summary = packer.build_miaomiao_assets(
                source_dir=src_dir,
                output_path=out_bin,
                base_assets_path=base_bin,
            )
            self.assertEqual(summary["stored_files"], 13)
            self.assertEqual(summary["emoji_count"], 23)
            self.assertEqual(summary["srmodels_bytes"], len(b"WN9_HIMIAOMIAO_DATA"))
            self.assertEqual(summary["text_font_bytes"], len(b"NOTO_COMMON_20_4"))
            for sprite in packer.SOURCE_SPRITE_NAMES:
                st = summary["png_stats"][f"{sprite}.png"]
                self.assertEqual((st["width"], st["height"]), (220, 176))
                self.assertEqual((st["bit_depth"], st["color_type"], st["interlace"]), (8, 2, 0))


if __name__ == "__main__":
    unittest.main()
