"""受控渲染子进程：测试并发、强制终止和进程协议。"""

import json
import sys
import time
from pathlib import Path

from PIL import Image

task = json.load(sys.stdin)
directory = Path(task["output_dir"])
stem = Path(task["output_png_path"]).stem
started = directory / f"{stem.removeprefix('temp_')}.started"
finished = directory / f"{stem.removeprefix('temp_')}.finished"
payload = json.loads(task["json_str"])
if payload.get("action") == "crash":
    sys.stderr.write("controlled worker crash")
    raise SystemExit(7)
if payload.get("action") == "invalid":
    sys.stdout.write("not json")
    raise SystemExit(0)
png = Path(task["output_png_path"])
webp = directory / f"{stem}.webp"
started.write_text(str(time.monotonic()), encoding="utf-8")
png.write_bytes(b"partial png")
webp.write_bytes(b"partial webp")
(directory / f"{stem}_part1.webp").write_bytes(b"partial slice")
release = payload.get("release")
if release:
    while not Path(release).exists():
        time.sleep(0.01)
else:
    time.sleep(payload.get("delay", 0.05))
Image.new("RGB", (16, 16), "white").save(png)
Image.new("RGB", (16, 16), "white").save(webp)
finished.write_text(str(time.monotonic()), encoding="utf-8")
json.dump([str(webp)], sys.stdout)
