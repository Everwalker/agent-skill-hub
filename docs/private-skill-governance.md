# 私有自动技能的去重、别名和纠错

- **去重**：自动学习准备新增名称时，先用已经通过内容检查的候选简介在当前用户的 OpenViking 私有技能库搜索。不传原始经验，不把检索分数当结论。只接受本地现行版本与 Git 标签一致的托管技能，且步骤顺序、适用条件、排除条件和验收一致；另一次模型判断也须明确确认。相似但有新做法或有冲突的经验不会因此被丢弃。
- **别名合并**：`python3 skillctl alias learned-ALTERNATE learned-CANONICAL` 把未发布、未排队的备用名称指向现有私有托管技能；自动学习以后解析备用名称时更新主技能。用 `python3 skillctl resolve-skill learned-ALTERNATE` 查看主名称。别名保存在对应运行库的本地 SQLite 中，不会变成远端重复技能包，也不会静默归并或删除两个已发布技能。迁移运行库时需保留它的状态目录。
- **纠错**：用 `python3 skillctl correct VERIFIED.json --base-version 1.0.0` 提交完整的新做法，不是追加一条补丁。输入沿用经验 JSON 格式（scope 为 private，result 为 verified，证据 ID 不得复用）。用 `python3 skillctl drain --help` 查看回放入口。只有已提交的独立用例证明候选优于无技能和旧版、全量用例都通过才可发布；只有对比锚定的版本仍是当前版本时才可替换。需要验证纠错的新案例时，应先独立冻结相应的合成验收用例。旧 Git 标签保留；入队本身不会安装、同步或写入 OpenViking。
