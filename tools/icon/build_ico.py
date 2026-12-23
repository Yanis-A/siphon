"""Draw Siphon.ico from the three SVGs beside this file.

    python tools/icon/build_ico.py path/to/chrome     (needs Pillow)

The glass bubble passes over the arrow. Full strength it washes the arrow out
at taskbar sizes, so the reflection on it weakens as the icon gets smaller.
siphon/web/icon.svg is medium.svg, .github/logo.svg is large.svg.
"""
import io
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
SIZES = {16: "small", 20: "small", 24: "small", 30: "medium", 32: "medium", 40: "medium", 48: "medium",
         64: "large", 128: "large", 256: "large"}

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    x, imgs = 0, ""
    for size, name in SIZES.items():
        imgs += (f'<img src="{(HERE / (name + ".svg")).as_uri()}" width="{size}" height="{size}" '
                 f'style="position:absolute;top:0;left:{x}px">')
        x += size + 4
    page, shot = Path(tmp, "sheet.html"), Path(tmp, "sheet.png")
    page.write_text(imgs, encoding="utf-8")
    subprocess.run([sys.argv[1], "--headless=new", "--disable-gpu", f"--user-data-dir={tmp}/profile", "--no-first-run",
                    "--force-device-scale-factor=1", "--default-background-color=00000000", "--window-size=800,300",
                    f"--screenshot={shot}", page.as_uri()], check=True, capture_output=True, timeout=60)
    sheet = Image.open(shot).convert("RGBA")

x, blobs = 0, []
for size in SIZES:
    buf = io.BytesIO()
    sheet.crop((x, 0, x + size, size)).save(buf, "PNG", optimize=True)
    blobs.append(buf.getvalue())
    x += size + 4
offset, head = 6 + 16 * len(blobs), struct.pack("<HHH", 0, 1, len(blobs))
for size, blob in zip(SIZES, blobs):
    head += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(blob), offset)
    offset += len(blob)
(HERE.parent.parent / "Siphon.ico").write_bytes(head + b"".join(blobs))
