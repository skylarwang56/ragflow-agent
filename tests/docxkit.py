"""虚构 DOCX 构造工具（测试夹具与样例产物生成共用；内容全部虚构并显式标注）。

- make_png：Pillow 生成带中文标注的示意 PNG（字体按 Windows 常见中文字体回退）；
- build_manual：标准虚构操作手册（两个流程、五个步骤、两张配图、一个表格），
  是 W1~W4 全部测试与演示的基准输入；
- 其他构造器供边界用例（损坏文件、无标题文档）使用。

纪律：不读取任何真实业务资料；本文件仅为测试/工具代码，不入运行时依赖
（Pillow 仅 dev/工具使用，python-docx 为运行时依赖）。
"""
from __future__ import annotations

from pathlib import Path

from docx import Document

FICTIONAL_NOTICE = "本手册为虚构示例资料，仅用于功能与流程测试。"


def make_png(path: Path, label: str, size: tuple[int, int] = (480, 280)) -> Path:
    """生成带中文标注的示意 PNG（虚构演示图，非真实界面截图）。"""
    from PIL import Image, ImageDraw, ImageFont

    w, h = size
    img = Image.new("RGB", (w, h), (235, 242, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle([8, 8, w - 9, h - 9], outline=(60, 100, 160), width=3)
    font = None
    for candidate in ("msyh.ttc", "simhei.ttf", "simsun.ttc"):
        try:
            font = ImageFont.truetype(candidate, 26)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    draw.text((30, h // 2 - 40), label, fill=(30, 60, 120), font=font)
    draw.text((30, h // 2 + 10), "SIMULATED（虚构演示图）", fill=(150, 80, 40), font=font)
    img.save(path, "PNG")
    return path


def build_manual(path: Path) -> Path:
    """标准虚构手册：查询流程（3 步 + 1 图）+ 导出流程（2 步 + 1 图 + 表格）。"""
    doc = Document()
    doc.add_heading("受试者数据管理系统操作手册（虚构示例）", level=0)
    doc.add_paragraph(FICTIONAL_NOTICE)

    doc.add_heading("受试者数据查询流程（虚构）", level=1)
    doc.add_paragraph("本流程用于按条件查询受试者数据（虚构）。")
    doc.add_paragraph("步骤1 登录系统：打开登录页面，输入账号与密码完成登录（虚构）。")
    p_img1 = doc.add_paragraph("步骤2 输入查询条件：在查询页面选择项目并输入受试者编号（虚构）。")
    run1 = p_img1.add_run()
    _embed_png(run1, "查询条件输入示意（虚构）")
    doc.add_paragraph("步骤3 查看结果列表：在结果列表页核对返回的记录（虚构）。")

    doc.add_heading("数据导出流程（虚构）", level=1)
    doc.add_paragraph("本流程用于导出查询结果（虚构）。")
    p_img2 = doc.add_paragraph("步骤1 选择导出格式：在导出页面选择 XLS 或 PDF 格式（虚构）。")
    run2 = p_img2.add_run()
    _embed_png(run2, "导出格式选择示意（虚构）")
    doc.add_paragraph("步骤2 导出前复核查询条件：确认条件无误后发起导出（虚构）。")
    table = doc.add_table(rows=3, cols=2)
    table.style = "Table Grid"
    table.cell(0, 0).text = "格式"
    table.cell(0, 1).text = "说明"
    table.cell(1, 0).text = "XLS"
    table.cell(1, 1).text = "表格文件（虚构）"
    table.cell(2, 0).text = "PDF"
    table.cell(2, 1).text = "文档文件（虚构）"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def _embed_png(run, label: str) -> None:
    import io

    from PIL import Image

    buf = io.BytesIO()
    make_png(buf, label)
    buf.seek(0)
    run.add_picture(buf)


def build_no_heading(path: Path) -> Path:
    """无标题结构的文档（全部正文 → 单一隐含章节）。"""
    doc = Document()
    doc.add_paragraph("步骤1 唯一步骤：这是一个没有标题结构的虚构文档。")
    doc.add_paragraph("补充说明（虚构）。")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def corrupt_docx(path: Path) -> Path:
    """伪 DOCX：zip 魔数开头但内容截断（测损坏拒绝路径）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"PK\x03\x04" + b"\x00" * 64)
    return path


def not_zip_docx(path: Path) -> Path:
    """伪 DOCX：纯文本内容（测魔数拒绝路径）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("这不是一个 DOCX 文件", encoding="utf-8")
    return path
