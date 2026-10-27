"""Skill 草案与交付文档自检（计划 Task 20 Step 3）。

校验范围：SKILL.md frontmatter 格式（对照本机 OpenCode 已安装技能实核的约定：
`---` 包裹、`name` 与目录同名、`description` 单行）+ 硬性确认规则存在 +
"未安装"声明；交付文档存在性（使用说明/复用清单/待确认/交付说明/命令参考）。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_skill_frontmatter_and_rules():
    text = (ROOT / "skills" / "brflow" / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---")
    front = text.split("---")[1]
    assert "name: brflow" in front
    assert "description:" in front
    # description 为单行（对照本机已安装技能：agent-reach 用折叠块，brainstorming/
    # frontend-design 用单行；本草案取单行约定）
    desc_line = next(ln for ln in front.splitlines() if ln.startswith("description:"))
    assert len(desc_line) - len("description: ") <= 1024
    assert "不得自行批准" in text
    assert "未安装" in text


def test_commands_reference_exists_and_matches_skill():
    skill = (ROOT / "skills" / "brflow" / "SKILL.md").read_text(encoding="utf-8")
    ref = (ROOT / "skills" / "brflow" / "references" / "commands.md").read_text(encoding="utf-8")
    # Skill 的常用命令一节引用命令参考
    assert "references/commands.md" in skill
    # 命令参考覆盖九组命令（与 CLI 实际子命令一致）
    for cmd in ("init", "import-docs", "task", "review", "draft", "flow",
                "export", "query", "audit", "migrate-db", "doctor", "publish"):
        assert cmd in ref, cmd


def test_usage_doc_exists():
    assert (ROOT / "docs" / "brflow-使用说明.md").exists()
    assert (ROOT / "docs" / "brflow-复用清单.md").exists()
    assert (ROOT / "docs" / "业务数据与规程待确认.md").exists()
    usage = (ROOT / "docs" / "brflow-使用说明.md").read_text(encoding="utf-8")
    # 本版本为模拟链路的显式声明
    assert "SIMULATED" in usage
    assert "模拟" in usage
    # 交付说明（遗留与边界）存在——自 1.0.0.1 起版本化文档放 docs/<版本号>/
    assert (ROOT / "docs" / "1.0.0.1" / "交付说明.md").exists()
