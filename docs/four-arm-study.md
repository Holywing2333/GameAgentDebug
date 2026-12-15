# 共享证据图的四组消融对照

[四组配置](../lab/four_arm.json) · [排期与汇总](../lab/gameplay_ablation.py) · [单元测试](../lab/test_gameplay_ablation.py) · [框架与工具权限](gameplay-agent-architecture.md)

## 分组

| 组别 | 角色与反馈 | 共享证据图 | 用途 |
| --- | --- | --- | --- |
| A | 诊断、修复、复核分别保留对话 | 开启 | 完整方法 |
| B | 同一智能体连续执行各阶段，保留 A 的工程工具与阶段权限 | 开启 | 与 A 比较角色分工 |
| C | 沿用 A 的角色、工程工具和阶段权限 | 关闭 | 与 A 比较图谱相关功能 |
| D | 模型仅接收一次材料，由固定程序应用其输出 | 不适用 | 纯接口基线 |

A、B、C 使用相同的总预算和反思策略。B 启用 `--single`。C 在 A 的参数上增加 `--no-evidence-graph`，关闭证据索引、查询和依赖该图的跨角色证据交接。引擎自身的蓝图、场景关系和工程文件仍可读取。D 不接受执行反馈，与 A 的差异还包含工具与交互机会。

## 生成排期

每个环境五轮，每轮四组。默认输出六个环境共 120 个位置，按 Env1 到 Env6 排列。轮内循环调整执行次序。以下命令均离线运行。

~~~sh
python -B lab/gameplay_ablation.py --study four --plan
python -B lab/gameplay_ablation.py --study four --summary private/verified.jsonl
~~~

有可核验的既有纯接口记录时，可显式指定环境。下例将六个环境的 30 个 D 组位置标记为次序 0，在其余 90 个位置安排新生成。导入和重算时使用相同的选项。

~~~sh
python -B lab/gameplay_ablation.py --study four --plan --retain-api Env1 Env2 Env3 Env4 Env5 Env6
python -B lab/gameplay_ablation.py --study four --summary private/verified.jsonl --retain-api Env1 Env2 Env3 Env4 Env5 Env6
~~~

当前四组协议为 `gameplay-rsr-graph-v3`。历史四组台账可用 `--study four-v2` 单独重算，该版本的 C 为纯接口，D 为无图谱组。旧的三组方案仍可用 `--study three` 或省略该选项。各协议分开汇总，不能把旧协议的结果行直接拼入新台账。排期命令不调用模型，也不导入或替用户核验旧记录。

## 核验和统计

1. 采集端先核对故障对照、任务输入、模型参数、预算、工具权限、版本及提交内容。沿用同一条件下的整组纯接口记录，保留成功和失败的原始记录。将生成记录的沿用与相同提交的评分复用分开登记。
2. 沿用[三组台账的报告和轨迹字段](three-arm-study.md)。四组台账逐行填写本协议的 `protocol`、`environment`、`round`、`arm`、`mode` 与整数 `position`。布尔值 `retained` 仅在 D 组次序为 0 时为真。每个位置只接纳一个有效结论。变更框架后另建批次，重新生成同一版本的 A、B、C，保留以往批次的全部记录。不同位置的生成编号必须唯一。
3. 从运行配置及实际产物核对图谱开关。轨迹中的 `query_evidence` 成功回执与 `role_evidence` 事件可分别计入 `queries` 和 `transfers`。汇总器拒绝 C 组中带有这两类活动的完整轨迹。无查询不能单独证明图谱关闭，角色仍可能接收自动交接的证据。
4. SWE-Game 按 `resolved` 判定，CraftBench-UE 按 `overall` 判定。未交付和超过时限均为失败。评测基础设施故障记为缺测。每轮四组均有判定后才能配对，满五轮再报告该环境的成功率，六个环境等权平均。D 无修复回合。A、B、C 的执行开销仅使用配对轮次中记录完整的轨迹。
5. 比较 A 和 C 时，同时列出仅 A 成功、仅 C 成功、两者均成功和均失败的次数。每个环境一次成败对应 20 个百分点。重复运行反映同一任务的稳定性，无法替代更多独立游戏项目的验证。

~~~sh
python -B -m unittest discover -s lab -p "test_gameplay_ablation.py"
~~~
