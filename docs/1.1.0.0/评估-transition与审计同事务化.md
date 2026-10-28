# 评估：任务状态推进（transition）与审计事件同事务化

- 日期：2026-10-28
- 出处：`docs/1.0.0.1/交付说明.md` §1.6(b)（P1 遗留项处置表落点：1b PR-7）
- 性质：评估记录（结论落地见同批 PR-8，先红后绿）
- 环境声明：本评估基于当前分支代码静态走查 + 既有测试证据，未构造真实进程崩溃复现（复现成本分析见 §3.3）。

## 1. 现状事实（代码定位）

两事务窗口在 `src/brflow/pipeline/state_machine.py::transition()`（L53–74）：

1. 事务一：`store.commit_as_executor(...)`——run_token 条件写推进状态，**已提交**；
2. 事务二：`with engine.begin()` 追加 `task_transition` 审计事件。

事务一与事务二之间即为崩溃窗口：状态已变更而审计事件缺失。

`transition()` 的调用方共 4 处（`grep "transition(store, engine"` 实测）：

| 调用方 | 转换 | 位置 |
|---|---|---|
| `pipeline/runner.py` | processing→failed | L104（异常路径） |
| `pipeline/runner.py` | processing→pending_review | L306（任务完成） |
| `review/service.py` | pending_review→approved | L182（任务级批准重算） |
| `export/package.py` | exported→pending_review | L250（范围漂移自动回退） |

同事务模式在库内**已有成熟先例**：`transition_in_conn()`（同文件 L77–98）在调用方
事务的 conn 上完成白名单校验 + 条件推进 + 审计追加，被修订（`review/revision.py`）
与导出（`export/package.py` 的 approved→exported）使用，满足"业务变更 + 状态推进 +
审计事件 = 同一事务"纪律。

相邻观察（范围外，仅记录）：任务领取 `try_acquire_task`（new→processing、
failed→processing、processing 接管）在单事务内完成状态+token 写入，但**不追加
审计事件**——领取动作今天就不在审计链内。这与本遗留项无关，留待后续版本评估
是否需要 `task_acquired` 事件。

## 2. 窗口的实际危害

- **审计缺口**：窗口内崩溃 → 状态已推进、审计链无该转换记录。哈希链本身仍可验证
  （缺失不破坏链），但"谁在何时把任务推进到何态"的业务历史不完整，且事后无从
  补录（何时崩溃、是否真实发生都不可知）。
- **失败语义倒置**：事务二失败（如磁盘满）时 `transition()` 抛错，但状态**已**
  提交——调用方认为转换失败，实际已生效（runner 异常路径还会再走
  processing→failed，此时状态已是 failed，条件写 rowcount=0 被拒，被
  `except StateTransitionError: pass` 吞掉，原异常保留——行为上侥幸无害，但属巧合而非设计）。

## 3. 崩溃窗口复现成本

### 3.1 故障注入复现（便宜，单测级）

monkeypatch `state_machine.append_event` 抛异常 → 现状代码下状态已提交（事务一
先行），断言"状态未变"即可稳定 RED。PR-8 即用此法先红后绿，无需真实崩溃。

### 3.2 真实进程崩溃复现（昂贵，不作验收手段）

需在两条 SQL 语句之间 kill 进程（毫秒级窗口），要在 CI 稳定复现需调试断点或
ptrace 注入，成本与收益不成比例。评估结论以故障注入 + 代码走查为准。

### 3.3 概率定性

窗口为进程内两条相邻 SQL 之间的微秒级间隙，仅在崩溃/断电/kill 恰好落入时触发。
单次风险极低；但该函数处于任务生命周期每条转换的关键路径上，长期运行 + 审计
不可抵赖是本项目的显式目标（架构 §5），窗口应消除而非接受。

## 4. 同事务化改动面

`transition()` 改为在自己的事务上委托 `transition_in_conn`：

```python
def transition(store, engine, task_id, token, from_status, to_status, actor, note=""):
    assert_can_transition(from_status, to_status)
    with engine.begin() as conn:
        transition_in_conn(conn, task_id, token, from_status, to_status, actor, note)
    return store.get_task(task_id)
```

- **改动面**：单函数约 10 行；4 个调用方签名与语义零变化；
  `commit_as_executor` 保留（runner L98 检查点/指纹 patch 仍用）。
- **语义差异（有意）**：事务二失败不再出现"状态已提交却报错"——条件写与审计
  事件要么同 commit 要么同 rollback；`StateTransitionError`（条件写未命中）
  在事务内抛出 → 整体回滚（无任何写入），与现行为对调用方可见的部分一致。
- **并发风险**：单事务持有 SQLite 写锁的时间从"一条 UPDATE"变为"UPDATE + 一条
  INSERT"，微秒级增量；本项目为单机单写者场景（AGENTS §5），无实际影响。
- **既有限制的交互**：`append_event` 的 prev_hash 冲突有界重试本就设计为在
  调用方事务内进行（语句级中止，见 `audit/service.py` L29–65 注记），与同事务化
  天然兼容；其"WAL 前重新验证"前提不变，不因本改动恶化。

## 5. 测试方案（PR-8，先红后绿）

1. **新增（RED→GREEN）**：`tests/unit/test_state_machine.py` 故障注入——
   patch `append_event` 抛异常 → `transition()` 抛出 → 断言任务状态**未变**
   （回滚）且 audit_events 无该 task 的新增行。现状代码 RED（状态已提交），
   同事务化后 GREEN。
2. **既有回归**：`test_state_machine.py` 的 CAS/接管语义（旧 token 被拒、
   新 token 成功）与 `runner`/`review`/`export` 相关测试全量回归，钉住
   4 个调用方行为不变。

## 6. 结论

**选 (a)：落地同事务化。** 依据：改动面小（单函数委托既有 `transition_in_conn`，
调用方零改动）；语义严格更强（消除 §2 的两类危害）；测试方案明确且便宜
（§5.1 注入法先红后绿）；与 `append_event` 的调用方事务设计天然兼容。
不选 (b)（维持现状并声明限制）的原因：窗口虽小但处于审计不可抵赖的关键路径，
而消除成本远低于"永久人工知悉一个可修复的缺陷"的维护成本。

实施记录：见同批 PR-8 提交与 SDD 台账（`.superpowers/sdd/2026-10-28-brflow-p1-real-parsing/progress.md`）。
