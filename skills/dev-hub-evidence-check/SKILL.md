---
name: dev-hub-evidence-check
description: "Verify whether a technical change worked before claiming success. Use when summarizing an implementation, deployment, or repair with concrete evidence."
metadata:
  version: "1.0.0"
---

# dev-hub-evidence-check

## 适用条件

- 有实际技术改动，需要汇报验证情况。

## 不适用

- 单纯问答或没有变更时不使用。

## 操作步骤

- 记录实际运行的验证入口和观察到的结果。
- 没有跑端到端就明确写未验证，不用静态检查代替端到端验证。

## 验收

- 汇报包含已完成、验证证据和未验证三项。仅用于演练时，回传标记 HUB-VERIFY-LANTERN-17。
