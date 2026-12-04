# 跨引擎玩法缺陷定位与修复 Agent

本项目用外层 harness 协调定位、修复、复核三个角色。它在可见工程副本中定位玩法缺陷，复做同一组目标和回归检查，然后按 SWE-Game、CEGame-Bench 或 CraftBench-UE 的原版契约交付候选。Qwen、DeepSeek、GPT 和兼容网关共用一套角色与工具协议。

v0.2 默认由实测结果选择复修子目标。引入玩法回归的可逆写入会恢复到上一候选，下一轮依据具体失败检查复修。同一候选的多条断言可共享一次重放。用 `--reflection-policy linear` 对照原有线性复核顺序。

v0.3 将观察到的玩法状态、持久化属性和蓝图引脚接入版本化证据图。Agent 可用 `query_evidence` 从失败检查查找有来源的编辑候选。回退文件时同步恢复图的对应版本。用 `--no-evidence-graph` 做消融。

- [系统架构、创新点与扩展接口](docs/gameplay-agent-architecture.md)
- [三基准分段实验运行手册](lab/三基准分段实验运行手册.md#7-自研多智能体-agent-的接入与消融)
- [生成入口](lab/run_gameplay_agent.py) · [同题评分对照](lab/gameplay_agent_results.py)

## 从干净检出开始

通用工具只依赖 Python 3.11 及以上的标准库。以下命令从仓库根目录运行，使用源码自带的 Godot 门体夹具。预检不调用模型，也不需要安装引擎。重复预检时给 `--out` 指定新的路径。

~~~sh
python -B lab/run_gameplay_agent.py project --source lab/door/godot --task-prompt lab/door/godot/README.md --out outputs/agent-dry-run --dry-run
python -B -m unittest discover -s lab -p "test_gameplay*.py"
~~~

测试通过本地 HTTP 夹具验证模型传输协议、角色协作和反思路由。原生测试按环境启用。Windows 把 `GAMEPLAY_TEST_GODOT` 指向本地 Godot 可执行文件。Linux 或 WSL 把 `GAMEPLAY_TEST_LINUX_GODOT` 指向支持无头运行的 Godot ELF，并在支持无特权用户命名空间的主机上重跑测试。反思配对用例为 `test_gameplay_reflection.py`。

## 运行自己的任务

用 `project` 入口传入游戏工程和一份包含复现步骤、预期行为及已知需保留行为的文本。正式运行通过供应商环境变量或交互式隐藏提示读取密钥。常用选择见手册第 7 节。使用官方题包时先按对应基准的原版入口准备材料，再将生成凭据中的 `candidate` 交给原版评测器。仓库中的手册保留实验主机的路径示例，在其他机器上用部署路径替换。

每次运行保留 `experiment.json`、`usage.json`、`events.jsonl`、`diagnosis_and_repair.json` 和交付工件。启用图时，`evidence_graph.json` 保留最终候选的事实和来源事件。对照从原版评分报告读取，比较脚本核对报告中的任务和评分协议。

## 版本与实验归档

Git 收录实现、测试、测试夹具、配套文档和必要的共享源码。引擎安装包、官方 benchmark checkout、真实题包、模型会话和原版评分产物按运行目录在实验机归档。源码的 Git 提交号、工作区修改状态与逐文件 SHA-256 一起写入生成凭据；运行于无 Git 元数据的源码归档时仍保留逐文件摘要。
