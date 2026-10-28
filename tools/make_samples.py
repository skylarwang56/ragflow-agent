"""生成虚构样例资料（examples/p1/）：脚本与产物同入库，产物哈希可复现核对。

用法：python tools/make_samples.py
纪律（AGENTS.md §2）：内容全部虚构并显式标注"虚构"；不读取任何真实业务资料。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import docxkit  # noqa: E402


def main() -> int:
    out_dir = ROOT / "examples" / "p1"
    out_dir.mkdir(parents=True, exist_ok=True)
    manual = docxkit.build_manual(out_dir / "fictional_manual.docx")
    no_heading = docxkit.build_no_heading(out_dir / "fictional_no_heading.docx")
    for p in (manual, no_heading):
        print(f"已生成：{p}（{p.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
