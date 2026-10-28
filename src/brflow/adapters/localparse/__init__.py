"""localparse：导入期真实文件解析（确定性库操作，无模型调用）。

批次 W1 仅提供 DOCX（python-docx）；PDF/扫描件按实测能力另行开放（P1 计划批次 2 待办）。
"""
from .docx_parser import build_payload, parse_docx

__all__ = ["build_payload", "parse_docx"]
