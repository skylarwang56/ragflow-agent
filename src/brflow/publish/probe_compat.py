"""C→M RAGFlow 在线兼容性探针（仅虚构资料；由主控 M 手动执行）。

入库位置：``src/brflow/publish/probe_compat.py``（会话C提出，待 M 追认或另行指定）。
兼容壳 ``.review-work/parallel-delivery/probe_c_ragflow_compat.py`` 仅转导出本模块，
协作评审工具仍可从旧路径加载；请勿在壳中新增逻辑。

核验目标（执行单 §14.6/§15 中"未经在线实测"两项）：
  ① 公共文本 chunk 新增路径 + 受控容器在检索中可见；
  ② 完整主题（已核验图链 + 溯源块）写入图片载体 + 载体隔离后的检索召回。

执行副本纪律：
  - plan 阶段一次性生成图片并持久化【图片文件 + Bundle 快照 + 完整 PublishPlan】；
  - apply 阶段加载同一执行副本：校验批准绑定、精确目标（base_url/dataset_id 完全
    一致）、Bundle 业务哈希与图片字节哈希，**不重新生成图片**；任何不一致即拒绝退出。
  - ``main`` 在**任何网络请求（含客户端构造）之前**完成上述全部校验——校验拒绝
    rc=2 且零请求（独立回归与永久测试均断言）。
  - 报告由 run_probe 独立核验远端正文/图片/召回；任一检查或重复执行失败，
    整体 finished=false（退出码 1）。

用法（PowerShell；密钥只经环境变量，勿写入任何文件/日志）：
  $env:BRFLOW_RAGFLOW_API_KEY = "<受控提供>"
  python -m brflow.publish.probe_compat ^
      --base-url https://<ragflow-host> --dataset-id <dataset_id> --phase plan
  # 人工审阅 plan-*.json 后，明确批准（batch_id 一致）才执行写路径：
  python -m brflow.publish.probe_compat ^
      --base-url https://<ragflow-host> --dataset-id <dataset_id> --phase apply ^
      --plan-file <plan输出的json> --approve-batch <其中的batch_id>

边界（AGENTS.md §2/§6/§12）：
- 资料为代码内虚构 Bundle（tests.unit.delivery_samples 衍生，惰性导入），
  不读取任何本机业务资料；图片为脚本生成的虚构文字图；
- 仅写本题命名空间远端对象（BRFLOW_ASSET_*/BRFLOW_KB_*），不删除、不改旧内容；
- 环境变量只在 main 入口读取一次（M 执行侧受控通道；错误消息由 RagFlowClient 脱敏）；
- gate 为放行桩：本探针只核验 RAGFlow 接口兼容性；批准状态与权限核验由 M 的
  StorePublicationGate 在真实链路执行，不在本探针范围内（见 C.md 局限）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from brflow.adapters.ragflow import RagFlowClient
from brflow.knowledge.contracts import (
    BatchAuthorization,
    KnowledgeBundle,
    PublishPlan,
    PublishTarget,
)
from brflow.publish import FileBatchStore, RagFlowPublishService
from brflow.publish.naming import carrier_document_name, container_document_name
from brflow.publish.probe import run_probe

FAKE_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000002000154a24f6b0000000049454e44ae426082"
)

__all__ = [
    "FAKE_PNG", "EnvKeyCredentials", "ProbeGate", "main",
    "make_image_bytes", "bundle_with_image", "phase_plan", "phase_apply",
]


class EnvKeyCredentials:
    """API Key 只经调用方/env 传入；错误消息由 RagFlowClient 统一脱敏。"""

    def __init__(self, key: str):
        self._key = key

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}


class ProbeGate:
    """放行桩（仅探针）：批准/权限核验由 M 的 StorePublicationGate 另行执行。"""

    def verify_publishable(self, bundle, operator) -> None:
        print("[gate] 探针放行桩：跳过批准/权限核验（M 在真实链路另行执行）")


class _CopyRejected(Exception):
    """执行副本校验拒绝（main/phase_apply 统一转为 rc=2，零网络）。"""


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_image_bytes(out_path: Path) -> tuple[bytes, str]:
    """优先生成含虚构文字的 PNG（OCR 可识别）；PIL 不可用时退回 1×1 占位并警告。"""
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (640, 360), "white")
        draw = ImageDraw.Draw(img)
        draw.text((24, 40), "BR flow probe", fill="black")
        draw.text((24, 80), "fictional demo image 01", fill="black")
        draw.text((24, 120), "ABC-123 / 2026-10-30", fill="black")
        draw.rectangle([24, 160, 616, 336], outline="black")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, format="PNG")
        return out_path.read_bytes(), "PIL 生成虚构文字图"
    except Exception as exc:  # noqa: BLE001 - 环境差异均如实降级并警告
        return FAKE_PNG, f"PIL 不可用（{exc}），退回 1×1 占位图：OCR 可能不产出 image chunk"


def bundle_with_image(png_bytes: bytes) -> KnowledgeBundle:
    """虚构 Bundle 换用探针图片字节（经 model_validate 重算业务哈希，v3 合规）。"""
    data = _fictional_bundle().model_dump(mode="json")
    sha = hashlib.sha256(png_bytes).hexdigest()
    data["assets"][0]["sha256"] = sha
    data["assets"][0]["byte_size"] = len(png_bytes)
    return KnowledgeBundle.model_validate(data)


def _fictional_bundle():
    from tests.unit.delivery_samples import fictional_bundle  # 惰性：共享冻结虚构样例

    return fictional_bundle()


def _asset_resolver(assets_dir: Path):
    def resolve(asset):
        return (assets_dir / asset.rel_path).read_bytes()

    return resolve


# ------------------------------------------------------------------ 执行副本校验
def _load_validated_copy(args, target: PublishTarget, plan_file: Path) -> dict:
    """加载并校验 plan 持久化的执行副本（零网络；任一不符抛 _CopyRejected）。

    校验顺序固定：批准绑定 → 精确目标 → Bundle 快照与业务哈希 → 图片文件与字节
    哈希。前两项只依赖计划文件的少量字段，缺 Bundle/图片不影响其独立拒绝。
    """
    try:
        plan_data = json.loads(plan_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _CopyRejected(f"计划文件不可读或不是 JSON：{exc}") from exc
    if not isinstance(plan_data, dict):
        raise _CopyRejected("计划文件形状不符合预期（应为 JSON 对象）")
    # ① 批准绑定：--approve-batch 必须与计划 batch_id 完全一致
    if args.approve_batch != plan_data.get("batch_id"):
        raise _CopyRejected(
            f"--approve-batch（{args.approve_batch}）与计划 batch_id"
            f"（{plan_data.get('batch_id')}）不一致：批准绑定展示的计划")
    # ② 精确目标：命令行目标必须与计划目标完全一致
    try:
        plan_target = PublishTarget.model_validate(plan_data.get("target") or {})
    except Exception as exc:  # noqa: BLE001 - 计划目标字段缺失/非法按拒绝处理
        raise _CopyRejected(f"计划目标字段缺失或非法：{exc}") from exc
    if plan_target != target:
        raise _CopyRejected(
            f"命令行目标 {target.base_url}/{target.dataset_id} 与计划目标 "
            f"{plan_target.base_url}/{plan_target.dataset_id} 不一致"
            "（批准仅适用于展示的精确目标）")
    # ③ Bundle 快照重建（model_validate 重算业务哈希）→ 与计划哈希比对
    bundle_data = plan_data.get("bundle")
    if not isinstance(bundle_data, dict):
        raise _CopyRejected("执行副本缺 Bundle 快照（bundle 字段），请重走 --phase plan")
    try:
        bundle = KnowledgeBundle.model_validate(bundle_data)
    except Exception as exc:  # noqa: BLE001
        raise _CopyRejected(f"Bundle 快照非法：{exc}") from exc
    if plan_data.get("bundle_business_sha256") != bundle.business_sha256:
        raise _CopyRejected(
            f"Bundle 快照业务哈希与计划不一致（{str(plan_data.get('bundle_business_sha256'))[:12]}…≠"
            f"{bundle.business_sha256[:12]}…；计划生成后内容已变更），请重新执行 --phase plan")
    # 完整计划字段（供信任边界 verify_apply_inputs 使用）
    try:
        plan = PublishPlan.model_validate({
            "batch_id": plan_data["batch_id"],
            "bundle_business_sha256": plan_data["bundle_business_sha256"],
            "target": plan_data["target"],
            "operator": plan_data.get("operator", "M-probe"),
            "created_at": plan_data["created_at"],
            "actions": plan_data["actions"],
            "warnings": plan_data.get("warnings", []),
        })
    except (KeyError, Exception) as exc:  # noqa: BLE001 - 计划字段不全按拒绝处理
        raise _CopyRejected(f"执行副本计划字段不全或非法：{exc}") from exc
    # ④ 图片：加载同一执行副本；apply 不重新生成图片
    image_info = plan_data.get("image") or {}
    image_path = Path(image_info.get("path") or "")
    if not image_info or not image_path.is_file():
        raise _CopyRejected(
            f"计划阶段持久化的图片文件缺失：{image_path or '（计划未记录路径）'}"
            "（apply 不重新生成图片；请重新执行 --phase plan）")
    png_bytes = image_path.read_bytes()
    png_sha = hashlib.sha256(png_bytes).hexdigest()
    if png_sha != bundle.assets[0].sha256:
        raise _CopyRejected(
            f"图片字节哈希与计划不一致（{png_sha[:12]}…≠{bundle.assets[0].sha256[:12]}…；"
            "apply 不重新生成图片），请重新执行 --phase plan")
    return {"plan_data": plan_data, "bundle": bundle, "plan": plan,
            "png_bytes": png_bytes, "image_note": image_info.get("note", ""),
            "image_path": image_path}


# ------------------------------------------------------------------ 阶段实现
def phase_plan(args, client: RagFlowClient, target: PublishTarget, plan_path: Path,
               *, transport=None) -> int:
    """只读预检 + 生成并持久化执行副本（图片/Bundle/完整计划）。"""
    # 执行副本：图片只在此生成一次，写入持久文件
    image_path = args.assets_dir / "demo" / "image_01.png"
    png_bytes, image_note = make_image_bytes(image_path)
    bundle = bundle_with_image(png_bytes)

    service = RagFlowPublishService(
        FileBatchStore(args.store_root), http_timeout=args.timeout,
        poll_interval=args.poll_interval, max_poll_attempts=args.max_poll_attempts,
        asset_resolver=_asset_resolver(args.assets_dir), transport=transport)
    plan = service.plan(bundle, target, "M-probe")

    # 只读预检：dataset 可达 + 命名空间冲突扫描（载体名绑定 bundle 业务哈希）
    dataset = client.get_dataset()
    docs, total = client.list_documents(page_size=1000)
    names = {d.get("name") for d in docs}
    carrier = carrier_document_name(bundle.assets[0], bundle=bundle)
    container = container_document_name(bundle)
    collisions = sorted(n for n in (carrier, container) if n in names)

    payload = {
        "phase": "plan（只读，未发生写路径；图片/Bundle/计划为持久化执行副本）",
        "generated_at": _utc(),
        "batch_id": plan.batch_id,
        "bundle_business_sha256": plan.bundle_business_sha256,
        "target": {"base_url": target.base_url, "dataset_id": target.dataset_id,
                   "fingerprint": target.fingerprint},
        "operator": "M-probe",
        "created_at": plan.created_at,
        "dataset_chunk_method": dataset.get("chunk_method"),
        "document_total": total,
        "namespace_collisions": collisions,
        "actions": [a.model_dump(mode="json") for a in plan.actions],
        "warnings": plan.warnings,
        "image": {"path": str(image_path), "sha256": bundle.assets[0].sha256,
                  "byte_size": bundle.assets[0].byte_size, "note": image_note},
        "bundle": bundle.model_dump(mode="json"),
    }
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {k: payload[k] for k in (
        "phase", "batch_id", "bundle_business_sha256", "target",
        "dataset_chunk_method", "document_total", "namespace_collisions",
        "actions", "warnings", "image")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n[plan] 执行副本已写入 {plan_path}（含 Bundle 快照与图片：{image_note}）")
    print("[plan] 请人工审阅 actions/warnings；明确批准后以 --phase apply --approve-batch "
          f"{plan.batch_id} 执行写路径（apply 加载此副本，不重新生成图片）")
    return 0


def phase_apply(args, client: RagFlowClient, target: PublishTarget,
                plan_file: Path, *, transport=None, validated: dict | None = None) -> int:
    """加载 plan 持久化的同一执行副本，校验通过后才进入写路径。

    ``validated``：main 已前置校验时直接传入（避免重复读盘）；直接调用本函数
    （测试/协作评审）时在函数内完成同一校验——两条入口的校验逻辑完全一致。
    """
    try:
        copy = validated if validated is not None else _load_validated_copy(args, target, plan_file)
    except _CopyRejected as exc:
        print(f"[apply] 拒绝：{exc}")
        return 2
    bundle: KnowledgeBundle = copy["bundle"]
    plan: PublishPlan = copy["plan"]

    service = RagFlowPublishService(
        FileBatchStore(args.store_root), http_timeout=args.timeout,
        poll_interval=args.poll_interval, max_poll_attempts=args.max_poll_attempts,
        asset_resolver=_asset_resolver(args.assets_dir), transport=transport)
    authz = BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=target.fingerprint, granted_by="M(probe)",
        granted_at=_utc(), note="在线兼容性探针批次授权（虚构资料，M 人工批准执行）")

    print(f"[apply] 图片（同一执行副本，未重新生成）：{copy['image_note']}")
    report = run_probe(service, plan, authz, bundle, EnvKeyCredentials(args.key),
                       ProbeGate(), transport=transport)
    report["image_note"] = copy["image_note"]
    report["plan_file"] = str(plan_file)
    report_path = Path(args.store_root) / f"probe-report-{datetime.now().strftime('%H%M%S')}.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n[apply] 报告已写入 {report_path}")
    print("[apply] 判读：finished=true 且两项 checks 在 → 接口兼容；"
          "check-1 覆盖主题写入+载体隔离召回+独立正文/图片/载体清单/召回核验，"
          "容器路径覆盖文本新增①。任一失败 finished=false。")
    return 0 if report.get("finished") and report.get("repeat_finished") else 1


# ------------------------------------------------------------------ 入口
def main(argv=None, key: str | None = None, client_factory=None) -> int:
    """探针命令行入口。

    apply 阶段的全部本地校验（批准绑定/精确目标/执行副本）在客户端构造与任何
    网络请求之前完成——校验拒绝返回 rc=2 且零请求。``client_factory`` 仅供协作
    评审注入 Spy/Transport（默认用本模块 RagFlowClient）。
    """
    parser = argparse.ArgumentParser(description="RAGFlow 在线兼容性探针（虚构资料）")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--dataset-id", required=True)
    parser.add_argument("--phase", choices=["plan", "apply"], default="plan")
    parser.add_argument("--plan-file", type=Path, default=None,
                        help="apply 阶段：plan 阶段输出的 JSON 文件")
    parser.add_argument("--approve-batch", default=None,
                        help="apply 阶段：人工批准的 batch_id（须与计划一致）")
    parser.add_argument("--store-root", type=Path,
                        default=Path(".review-work/parallel-delivery/probe-batches"))
    parser.add_argument("--assets-dir", type=Path, default=None)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--max-poll-attempts", type=int, default=15)
    args = parser.parse_args(argv)

    # 环境变量是 M 执行侧受控通道；本模块仅在入口读取，不写入任何文件/日志。
    key = key or os.environ.get("BRFLOW_RAGFLOW_API_KEY")
    if not key:
        print("[error] 未设置 BRFLOW_RAGFLOW_API_KEY（受控环境变量提供，不落盘）")
        return 2
    args.key = key
    args.assets_dir = args.assets_dir or (args.store_root / "assets")
    args.store_root.mkdir(parents=True, exist_ok=True)
    target = PublishTarget(base_url=args.base_url.rstrip("/"), dataset_id=args.dataset_id)

    # apply：全部本地校验前置——先于客户端构造与任何网络请求
    validated: dict | None = None
    if args.phase == "apply":
        if not args.plan_file or not args.approve_batch:
            print("[error] apply 阶段需要 --plan-file 与 --approve-batch")
            return 2
        try:
            validated = _load_validated_copy(args, target, args.plan_file)
        except _CopyRejected as exc:
            print(f"[apply] 拒绝：{exc}")
            return 2

    factory = client_factory or (lambda *a, **kw: RagFlowClient(*a, **kw))
    client = factory(target.base_url, EnvKeyCredentials(key),
                     dataset_id=target.dataset_id, timeout=args.timeout)
    try:
        client.get_dataset()  # 只读连通性检查（此时校验已全部通过）
    except Exception as exc:  # noqa: BLE001
        print(f"[error] 目标 dataset 不可达或凭据无效：{exc}")
        return 2

    if args.phase == "plan":
        plan_path = (args.store_root /
                     f"probe-plan-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        return phase_plan(args, client, target, plan_path)
    return phase_apply(args, client, target, args.plan_file, validated=validated)


if __name__ == "__main__":
    raise SystemExit(main())
