"""阶段0冻结的共享虚构样例（唯一维护者：主控M）。

供会话B（虚构对象输入）与会话C（同类型虚构 Bundle）导入使用：
    from tests.unit.delivery_samples import fictional_compile_inputs, fictional_bundle

纪律（执行单 §6/§7/§14.3）：
- 全部为虚构演示内容，不含真实 IRTON 正文、真实邮箱、真实图片或凭据；
- 虚构"账号申请"主题含两个子节（信息汇总与申请邮件要求、模板获取），必须同
  unit；一张图带"有来源冲突"标注；另含一个无图主题；
- 样例只描述契约形态，不代替 B/C 各自的边界测试数据。
"""
from __future__ import annotations

import hashlib

from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    ApprovalRef,
    BatchRange,
    BundleAsset,
    BundleUnit,
    CompileInputs,
    ConsistencyStatus,
    KnowledgeBundle,
    ModelBatchInput,
    ObjectRef,
    PublishTarget,
    UnitPart,
    UnitRemoteState,
    UnitPublishStatus,
    asset_url_token,
    compute_business_hash,
)
from brflow.models.assets import Asset, AssetOrigin
from brflow.models.enums import ReviewState, ObjectType
from brflow.models.objects import ObjectVersion, SourceRef

# 1x1 透明 PNG（虚构占位图，非任何真实截图）
FAKE_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000d49444154789c626001000000ffff030000060005"
    "57bfabd40000000049454e44ae426082"
)
FAKE_PNG_SHA256 = hashlib.sha256(FAKE_PNG_BYTES).hexdigest()

DEMO_TARGET = PublishTarget(base_url="https://ragflow.example.invalid", dataset_id="demo-dataset-0000")


def _source(document_id: str, para: int) -> SourceRef:
    return SourceRef(
        document_id=document_id,
        locator={"type": "docx_paragraph", "paragraph_index": para, "heading_path": ["演示手册"]},
        excerpt_hash=hashlib.sha256(f"{document_id}:{para}".encode()).hexdigest(),
    )


def fictional_compile_inputs() -> CompileInputs:
    """虚构对象输入（B 用）：账号申请完整 section + 无图附录，均有批准记录。"""
    sec_account = ObjectVersion(
        object_id="sec_demo_001", version=1, otype=ObjectType.SECTION,
        title="1.1 账号申请（虚构演示）",
        body=(
            "一、统一收集用户信息并申请账户（虚构演示正文）："
            "操作者填写演示申请表并发送申请邮件，按演示模板抄送，可与中心同时申请。\n"
            "二、中心和用户新增用模板获取（虚构演示正文）："
            "从演示系统的下载路径获取模板，上线邮件中提供另一获取方式。\n"
        ),
        image_refs=["image_01"],
        applicability={},
        source_refs=[_source("doc_demo", 3)],
        access_labels=["general"],
        review_state=ReviewState.APPROVED,
        created_in_task="task_demo_001",
    )
    sec_appendix = ObjectVersion(
        object_id="sec_demo_002", version=1, otype=ObjectType.SECTION,
        title="附录A 模板下载地址（虚构演示）",
        body=("演示模板统一存放于演示系统下载页（无图主题，虚构正文）。\n"
              "下载地址：https://demo.example.invalid/manual（源文原文含 URL，必须保留）"),
        image_refs=[],
        applicability={},
        source_refs=[_source("doc_demo", 9)],
        access_labels=["general"],
        review_state=ReviewState.APPROVED,
        created_in_task="task_demo_001",
    )
    asset = Asset(
        asset_id="image_01", kind="image", rel_path="assets/demo/image_01.png",
        sha256=FAKE_PNG_SHA256, byte_size=len(FAKE_PNG_BYTES), origin=AssetOrigin.REAL,
        source_ref={"section_id": "sec_demo_001", "caption": "（虚构图注）演示系统模板下载页"},
        access_labels=["general"],
    )
    return CompileInputs(
        task_id="task_demo_001",
        actor="M",
        objects=[sec_account, sec_appendix],
        flow_relations=[],
        assets=[asset],
        assets_root="C:\\brflow-demo\\data\\assets",
        asset_consistency={"image_01": ConsistencyStatus.SOURCE_CONFLICT},
        approvals=[
            ApprovalRef(object_id="sec_demo_001", version=1, record_hash="demo-hash-a",
                        decided_by="reviewer-demo-1", decided_at="2026-10-29T18:00:00+08:00"),
            ApprovalRef(object_id="sec_demo_002", version=1, record_hash="demo-hash-b",
                        decided_by="reviewer-demo-1", decided_at="2026-10-29T18:00:00+08:00"),
        ],
        unit_overrides=[],
        max_unit_chars=20000,
        source_sha256=hashlib.sha256(b"fictional-demo-docx").hexdigest(),
    )


def fictional_bundle() -> KnowledgeBundle:
    """同类型虚构 Bundle（C 用）：两子节同 unit + 冲突图 + 无图主题。"""
    units = [
        BundleUnit(
            unit_id="unit_demo_account_application",
            title="1.1 账号申请（虚构演示）",
            object_refs=[ObjectRef(object_id="sec_demo_001", version=1, otype="section")],
            parts=[
                UnitPart(
                    position=1, title="统一收集用户信息并申请账户（虚构演示）",
                    body="操作者填写演示申请表并发送申请邮件，按演示模板抄送，可与中心同时申请。",
                    asset_refs=[],
                    applicability={},
                    source_refs=[_source("doc_demo", 3)],
                ),
                UnitPart(
                    position=2, title="中心和用户新增用模板获取（虚构演示）",
                    body="从演示系统的下载路径获取模板，上线邮件中提供另一获取方式。",
                    asset_refs=["image_01"],
                    applicability={},
                    source_refs=[_source("doc_demo", 4)],
                ),
            ],
            body_text=(
                "# 1.1 账号申请（虚构演示）\n\n"
                "## 统一收集用户信息并申请账户（虚构演示）\n"
                "操作者填写演示申请表并发送申请邮件，按演示模板抄送，可与中心同时申请。\n\n"
                "## 中心和用户新增用模板获取（虚构演示）\n"
                "从演示系统的下载路径获取模板，上线邮件中提供另一获取方式。\n\n"
                f"![（虚构图注）演示系统模板下载页]({asset_url_token('image_01')})\n\n"
                "⚠ 图文警示：原图显示内容与原文图注存在来源冲突，已经人工选择带警示保留。"
            ),
            applicability={},
            access_labels=["general"],
            warnings=["原图显示内容与原文图注存在来源冲突（source_conflict，人工保留警示）"],
            source_refs=[_source("doc_demo", 3)],
            asset_refs=["image_01"],
        ),
        BundleUnit(
            unit_id="unit_demo_appendix_download",
            title="附录A 模板下载地址（虚构演示）",
            object_refs=[ObjectRef(object_id="sec_demo_002", version=1, otype="section")],
            parts=[
                UnitPart(
                    position=1, title="附录A 模板下载地址（虚构演示）",
                    body=("演示模板统一存放于演示系统下载页（无图主题，虚构正文）。\n"
                          "下载地址：https://demo.example.invalid/manual（源文原文含 URL，必须保留）"),
                    asset_refs=[],
                    applicability={},
                    source_refs=[_source("doc_demo", 9)],
                ),
            ],
            body_text=(
                "# 附录A 模板下载地址（虚构演示）\n\n"
                "演示模板统一存放于演示系统下载页（无图主题，虚构正文）。\n"
                "下载地址：https://demo.example.invalid/manual（源文原文含 URL，必须保留）"
            ),
            applicability={},
            access_labels=["general"],
            warnings=[],
            source_refs=[_source("doc_demo", 9)],
            asset_refs=[],
        ),
    ]
    assets = [
        BundleAsset(
            asset_id="image_01", rel_path="demo/image_01.png",
            sha256=FAKE_PNG_SHA256, byte_size=len(FAKE_PNG_BYTES), kind="image",
            source_caption="（虚构图注）演示系统模板下载页",
            consistency=ConsistencyStatus.SOURCE_CONFLICT, access_labels=["general"],
        ),
    ]
    return KnowledgeBundle(
        compiler_strategy_version="demo-strategy-v1",
        task_id="task_demo_001",
        source_sha256=hashlib.sha256(b"fictional-demo-docx").hexdigest(),
        units=units,
        assets=assets,
        approvals=[
            ApprovalRef(object_id="sec_demo_001", version=1, record_hash="demo-hash-a",
                        decided_by="reviewer-demo-1", decided_at="2026-10-29T18:00:00+08:00"),
            ApprovalRef(object_id="sec_demo_002", version=1, record_hash="demo-hash-b",
                        decided_by="reviewer-demo-1", decided_at="2026-10-29T18:00:00+08:00"),
        ],
    )


def bundle_business_sha_matches(bundle: KnowledgeBundle) -> bool:
    return bundle.business_sha256 == compute_business_hash(bundle.units, bundle.assets)


def fictional_unit_remote_state(unit_id: str) -> UnitRemoteState:
    """C 故障路径测试用：一个未完成的 unit 远端状态样例。"""
    return UnitRemoteState(unit_id=unit_id, status=UnitPublishStatus.PENDING)


def mismatched_authorization_bundle() -> KnowledgeBundle:
    """构造与样例 bundle 哈希不一致的 bundle，用于授权不匹配拒绝测试。"""
    b = fictional_bundle()
    tampered = b.model_dump(mode="json")
    tampered["units"][0]["title"] += "（内容已变更）"
    # 经 model_validate 重建会重跑 model_validator，重算 business_sha256，
    # 使其与原 bundle 的授权必然不匹配
    rebuilt = KnowledgeBundle.model_validate(tampered)
    if rebuilt.business_sha256 == b.business_sha256:
        raise ContractError("样例篡改未改变业务哈希，测试样例失效")
    return rebuilt


# ---------------------------------------------------------------------------
# P2 阶段0共享虚构样例（2026-11-02 冻结；唯一维护者：主控M）
#
# 供 A（长文分批）/ B（图文检查）/ C（单文档布局）独立取用，彼此不等待：
# - 长文生成器确定性可复现（批次输入指纹可恢复）；
# - 全部为虚构演示内容，不含真实业务正文、图片或凭据。
# ---------------------------------------------------------------------------

_P2_SENTENCES = [
    "操作者在演示系统中打开虚构功能页面并核对当前显示的演示数据。",
    "系统按演示规则提示操作者确认虚构的申请信息，示例内容不含任何真实主体。",
    "操作者从演示下载页获取示例模板并按页面说明完成本地演练。",
    "演示流程在虚构条件下转入下一步，操作者核对示例回执后继续。",
    "如演示环境不可用，操作者按页面提示联系虚构演示管理员并停止操作。",
    "操作者核对示例列表字段与图注描述一致后，在演示系统中提交记录。",
    "演示系统记录操作时间与操作者示例编号，用于虚构场景的追溯演练。",
    "本段为确定性生成的虚构演示正文，用于长文分批与恢复测试，不含业务含义。",
]


def fictional_p2_longtext_sections(target_chars: int, *, section_chars: int = 400) -> list[dict]:
    """确定性长文分节生成器（纯函数，不落盘、不调用模型）。

    返回分节列表：每节含 ``heading_path``（两层级标题路径）、``blocks``
    （段落文本列表，块序即来源块序）与 ``text``（节内拼接正文）。
    同参数输出逐字符相同，可作批次输入指纹的稳定依据。
    """
    if target_chars <= 0:
        raise ValueError("target_chars 必须为正")
    sections: list[dict] = []
    block = 0
    total = 0
    idx = 0
    while total < target_chars:
        idx += 1
        chapter_no = (idx - 1) // 4 + 1
        heading_path = [f"第{chapter_no}章（虚构演示）",
                        f"{chapter_no}.{(idx - 1) % 4 + 1} 虚构小节{idx:03d}"]
        blocks: list[str] = []
        section_len = 0
        while section_len < section_chars and total < target_chars:
            s = _P2_SENTENCES[block % len(_P2_SENTENCES)]
            para = f"（虚构演示·块{block:04d}）{s}"
            blocks.append(para)
            section_len += len(para)
            total += len(para)
            block += 1
        sections.append({"heading_path": heading_path, "blocks": blocks,
                         "text": "\n".join(blocks)})
    return sections


def _p2_batch_input(batch_id: str, document_id: str, start: int, end: int,
                    heading_path: list[str]) -> ModelBatchInput:
    import hashlib as _hashlib

    digest = _hashlib.sha256(
        f"p2-demo|{document_id}|{batch_id}|{start}-{end}".encode()).hexdigest()
    return ModelBatchInput(
        batch_id=batch_id, task_id="task_demo_001", document_id=document_id,
        ranges=[BatchRange(start_block=start, end_block=end, heading_path=heading_path)],
        strategy_version="p2-longtext-v1", prompt_version="p2-prompt-v1",
        model_identifier="qwen3.8-max-0902", input_sha256=digest)


def fictional_p2_batch_manifest() -> dict:
    """三批次清单样例（长文→多批的最小演示）。

    范围 0-29 / 30-59 / 60-89 按闭区间语义相邻：next.start == prev.end + 1，
    无漏块无重叠（批次清单覆盖检查的冻结边界）。
    """
    doc_id = "doc_demo_long_001"
    batches = [
        _p2_batch_input("batch_demo_0001", doc_id, 0, 29,
                        ["第1章（虚构演示）", "1.1 虚构小节001"]),
        _p2_batch_input("batch_demo_0002", doc_id, 30, 59,
                        ["第2章（虚构演示）", "2.2 虚构小节006"]),
        _p2_batch_input("batch_demo_0003", doc_id, 60, 89,
                        ["第3章（虚构演示）", "3.3 虚构小节011"]),
    ]
    return {"document_id": doc_id, "task_id": "task_demo_001",
            "strategy_version": "p2-longtext-v1", "prompt_version": "p2-prompt-v1",
            "source_sha256": hashlib.sha256(b"fictional-p2-long-docx").hexdigest(),
            "batches": batches}


def fictional_cross_batch_flow() -> dict:
    """跨批流程 + 复用步骤样例（L06/P04 语义）。

    流程 A 的 4 个步骤分落两批（s1-s2 在批1，s3-s4 在批2）；步骤 s2 同时被
    流程 B 复用，但两处适用条件不同——必须保留差异转人工，不得自动合并。
    """

    def _draft(key: str, otype: str, title: str, body: str, **extra) -> dict:
        d = {"key": key, "otype": otype, "title": title, "body": body,
             "image_refs": [], "applicability": {}, "access_labels": ["general"],
             "source": {"locator": {"type": "docx_paragraph", "paragraph_index": 0},
                        "excerpt_hash": hashlib.sha256(key.encode()).hexdigest()[:16]}}
        d.update(extra)
        return d

    drafts = [
        _draft("flow_a", "process", "演示流程A（虚构）", "演示流程A的总述（虚构正文）。",
               relations=[{"step_key": "s1", "position": 1},
                          {"step_key": "s2", "position": 2},
                          {"step_key": "s3", "position": 3},
                          {"step_key": "s4", "position": 4}]),
        _draft("s1", "step", "步骤1：发起演示申请（虚构）", "操作者发起演示申请（虚构正文）。"),
        _draft("s2", "step", "步骤2：核对演示材料（虚构）", "操作者核对演示材料（虚构正文）。",
               applicability={"env": "demo-a", "role": "operator"}),
        _draft("s3", "step", "步骤3：提交演示记录（虚构）", "操作者提交演示记录（虚构正文）。"),
        _draft("s4", "step", "步骤4：确认演示回执（虚构）", "操作者确认演示回执（虚构正文）。"),
        _draft("flow_b", "process", "演示流程B（虚构）", "演示流程B复用核对步骤（虚构正文）。",
               relations=[{"step_key": "s2", "position": 1}]),
    ]
    return {
        "document_id": "doc_demo_long_001",
        "batch_plan": {"batch_count": 2,
                       "batch_1_blocks": [0, 29], "batch_2_blocks": [30, 59],
                       "strategy_version": "p2-longtext-v1"},
        "drafts": drafts,
        "relations_shared_step": [
            {"flow_key": "flow_a", "step_key": "s2", "position": 2,
             "conditions": {"env": "demo-a"}},
            {"flow_key": "flow_b", "step_key": "s2", "position": 1,
             "conditions": {"env": "demo-b"}},
        ],
    }


def fictional_image_text_trio() -> list[dict]:
    """图文三态对照样例（计划 §5 固定样例：冲突/一致/无法确定）。

    冲突样例即验收 Q01：正文写"模板下载"，图片显示"用户列表"——
    必须显示来源冲突及依据，不得自动替换图片或改写业务条件。
    """
    return [
        {"asset_id": "image_conflict_01",
         "caption_or_body": "（虚构图注）点击此处进入演示系统的模板下载页",
         "ocr_text": "用户列表（虚构演示界面文字）",
         "vision_description": "截图显示一个用户列表表格页面（虚构演示）",
         "expected_status": ConsistencyStatus.SOURCE_CONFLICT,
         "expected_finding": "ocr_vision_conflict"},
        {"asset_id": "image_consistent_01",
         "caption_or_body": "（虚构图注）演示系统的模板下载页",
         "ocr_text": "模板下载（虚构演示界面文字）",
         "vision_description": "截图显示模板下载页，含下载按钮（虚构演示）",
         "expected_status": ConsistencyStatus.CONFIRMED_CONSISTENT,
         "expected_finding": None},
        {"asset_id": "image_unverifiable_01",
         "caption_or_body": "（虚构图注，原文图注缺失，正文未引用此图）",
         "ocr_text": None,
         "vision_description": "截图模糊，无法识别界面内容（虚构演示）",
         "uncertainties": ["图片模糊", "缺少所在章节上下文"],
         "expected_status": ConsistencyStatus.PENDING_CONFIRM,
         "expected_finding": "missing_context"},
    ]


def fictional_png_bytes(variant: int = 0) -> bytes:
    """确定性虚构 PNG（1x1 8位灰度，像素值=variant）：不同 variant 的字节与
    sha256 互不相同，且均为合法 PNG。仅作占位演示图，非任何真实截图。"""
    import struct
    import zlib

    def _chunk(typ: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + typ + data
                + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    idat = zlib.compress(bytes([0, variant & 0xFF]))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def fictional_multi_image_source(image_count: int = 10) -> dict:
    """一源文件多图样例（P01/P03/P04）：不同原图与刻意同字节复用并存。

    生成规则（OBS-M-002 修正后）：下标 2 复用下标 0 的图片字节、下标 5 复用
    下标 3 的图片字节——两处复用均更换图注与上下文；其余各图为互不相同的
    虚构图片内容。``png_bytes`` 携带全部被引用图片的真实字节，其 sha256 与
    各条目 ``sha256``/``byte_size`` 严格对应，供消费方落盘后核验映射。
    """
    if image_count < 4:
        raise ValueError("image_count 至少为4（需同时容纳不同图片与两处刻意复用）")
    reuse_sources = {2: 0, 5: 3}  # 复用点 → 被复用图下标（同字节、不同上下文）
    images: list[dict] = []
    bytes_by_sha: dict[str, bytes] = {}
    for i in range(image_count):
        variant = reuse_sources.get(i, i)
        data = fictional_png_bytes(variant=variant % 256)
        sha = hashlib.sha256(data).hexdigest()
        bytes_by_sha.setdefault(sha, data)
        reused = i in reuse_sources
        images.append({
            "asset_id": f"image_multi_{i + 1:02d}",
            "sha256": sha,
            "byte_size": len(data),
            "section_id": f"sec_multi_{i // 2 + 1:02d}",
            "caption": (f"（虚构图注）演示界面{i + 1:02d}" if not reused else
                        f"（虚构图注）与演示界面{variant + 1:02d}同图，"
                        f"此处上下文为演示场景{i + 1:02d}"),
            "context": f"multi-image-demo-{i + 1:02d}" if not reused
                       else f"multi-image-demo-reuse-{i + 1:02d}",
        })
    return {"document_id": "doc_demo_multi_image_001",
            "images": images, "png_bytes": bytes_by_sha}
