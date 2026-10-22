import json
import re
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path

import typst

if __package__:
    from ..utils.image import process_image_to_webp
else:
    # 按文件启动，避免子进程导入 AstrBot 的插件注册与分析模块。
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utils"))
    from image import process_image_to_webp


@dataclass
class RenderTask:
    template_path: str
    font_paths: list[str]
    json_str: str
    output_png_path: str
    output_dir: str
    timestamp: str
    query: str | None
    webp_limit: int
    split_height: int
    ppi: float


def execute_render_task(task: RenderTask) -> list[str]:
    """渲染子进程"""
    try:
        # 1. 准备参数
        sys_inputs = {
            "json_string": task.json_str,
            "timestamp": task.timestamp,
        }
        if task.query:
            sys_inputs["query_regex"] = re.escape(task.query)

        # 2. 执行 Typst 编译
        typst.compile(
            task.template_path,
            output=task.output_png_path,
            font_paths=task.font_paths,
            format="png",
            ppi=task.ppi,
            sys_inputs=sys_inputs,
        )

        # 3. 调用图片处理
        # 计算文件名 stem
        src_path = Path(task.output_png_path)
        return process_image_to_webp(
            source_path=task.output_png_path,
            output_dir=task.output_dir,
            stem_name=src_path.stem,
            webp_limit=task.webp_limit,
            split_height=task.split_height,
        )

    except Exception:
        return [f"ERROR: {traceback.format_exc()}"]


if __name__ == "__main__":
    render_task = RenderTask(**json.loads(sys.stdin.buffer.read()))
    json.dump(execute_render_task(render_task), sys.stdout, ensure_ascii=True)
