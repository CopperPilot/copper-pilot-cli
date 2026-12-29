"""The CLI stays clear of Pillow's ImageMath (GHSA-rr9w-vmjp-9cg9).

CI ignores that advisory because no fixed Pillow exists. The exception is only
safe while nothing here can reach ImageMath. Delete this file with the exception.
"""

import re
import subprocess
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "copper_pilot_cli"

# Fresh interpreter: other tests may already have loaded Pillow modules.
_LOAD_EVERYTHING = """
import importlib, io, pkgutil, sys
import copper_pilot_cli
from PIL import Image

for module in pkgutil.walk_packages(copper_pilot_cli.__path__, "copper_pilot_cli."):
    if not module.name.endswith("__main__"):
        importlib.import_module(module.name)
Image.init()  # every image format plugin
for name in ("PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF"):
    data = io.BytesIO()
    Image.new("RGB", (4, 4)).save(data, name)
    Image.open(io.BytesIO(data.getvalue())).load()
print(sorted(name for name in sys.modules if "imagemath" in name.lower().replace("_", "")))
"""


def test_cli_source_does_not_use_imagemath() -> None:
    users = [
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if re.search(r"image_?math", path.read_text(encoding="utf-8"), re.IGNORECASE)
    ]
    assert users == []


def test_opening_images_does_not_load_imagemath() -> None:
    result = subprocess.run(  # noqa: S603 - fixed command
        [sys.executable, "-c", _LOAD_EVERYTHING],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[]"
