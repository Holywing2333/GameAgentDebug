# 用 GameAgentDebug 修复自己的游戏工程

从一个可见症状开始。准备工程根目录和一份复现文本，给 Agent 明确的目标行为和必须保留的行为。运行结束后，从候选目录打开工程并用原生环境复查。

## 准备复现描述

把起始地图、玩家状态、输入顺序和实际读数写清楚。涉及动画、物理或联机时，注明复现所需的关卡、帧数或网络条件。可从下面这种描述开始。

~~~text
场景为 world.tscn。玩家初始没有钥匙，门 A、B、C 初始关闭。
拾取钥匙后与门 A 交互，等待一个物理帧，再读取 is_open。
实际门 A 未开，预期门 A 打开。
保留行为包括门 B 持钥匙时正常打开、门 C 持钥匙也保持关闭。
~~~

`--source` 指向工程根目录。Agent 按项目标记识别引擎，也可用 `--engine` 指定。`--out` 使用源工程之外的新路径，省略时自动分配 `outputs/gameagentdebug/` 中的运行目录。引擎生成目录按识别出的引擎过滤，工程资产保留在候选副本。

## 运行和选择模型

~~~sh
python -B gameagentdebug.py --source "/path/to/game" --task-prompt "/path/to/bug.md" --dry-run
python -B gameagentdebug.py --source "/path/to/game" --task-prompt "/path/to/bug.md" --timeout 1200
~~~

再次运行会创建新的候选。项目默认有 1,200 秒生成预算，预检和归档另计。`--max-calls`、`--output-token-budget`、`--max-native-calls` 与 `--max-revisions` 可进一步限定生成。所有角色共用这次运行的预算与模型。

- DeepSeek 使用 `--provider deepseek --model <模型ID>`，密钥变量为 `DEEPSEEK_API_KEY`。
- Qwen 使用 `--provider qwen --model <模型ID>`，密钥变量为 `DASHSCOPE_API_KEY`。按所选模型与接口要求选择 `chat` 或 `chat-stream`。
- GPT 使用 `--provider gpt --model <模型ID> --api-format responses`，密钥变量为 `OPENAI_API_KEY`。
- 兼容网关使用 `--provider custom --model <模型ID> --base-url <API根地址> --key-env <变量名>`。

模型 ID 使用账号已开通的值。交互终端未检测到密钥变量时会显示隐藏输入。运行凭据保存请求模型、实际响应模型和 API 选项。

DeepSeek 默认使用 JSON 模式完成工具调用与角色交接。Harness 给报告留出专用轮次。没有显式设置思考参数时，DeepSeek 在报告轮次和空回复恢复轮次使用非思考模式，调用仍计入统一预算。兼容网关可用 `--api-options` 中的 `{"response_format":null}` 关闭 JSON 模式。每个定位探针需为所有假设 ID 提供预测。Harness 保留合法探针和检查，并记录被丢弃的探针及原因。

## 原生观测与开发者检查

Godot 重放使用 Linux 或 WSL 的 `--godot-bin /path/to/godot`，或使用预先装有 Godot 的本地镜像 `--godot-image <镜像>`。Linux 进程入口需要无特权用户命名空间。Windows 上用 `--ue-root "D:\Epic\UE_5.8"` 启用 Blueprint 读图、重连和重新打开验证。另加 `--ue-replay` 可在兼容该编辑器、启用了 Python 的已构建工程副本中运行 PIE 重放。Unity 文本场景与 Prefab 溯源随通用工具启用。可信 Python 插件可以接入其他构建、重放或观测。

已有验收条件时，把它写成 JSON 列表并传给 `--checks checks.json`。下面用可见的门体项目和一次 Godot 重放检查两条行为。

~~~json
[
  {
    "purpose": "target",
    "tool": "godot_replay",
    "args": {
      "scene": "res://world.tscn",
      "steps": [
        {"call": "take_key", "args": ["player"]},
        {"call": "use_door", "args": ["player", "door_a"]},
        {"call": "use_door", "args": ["player", "door_c"]},
        {"wait": 1},
        {"observe": "is_open", "node": "door_a"},
        {"observe": "is_open", "node": "door_c"}
      ]
    },
    "select": "/observations/0/value",
    "expect": true
  },
  {
    "purpose": "regression",
    "tool": "godot_replay",
    "args": {
      "scene": "res://world.tscn",
      "steps": [
        {"call": "take_key", "args": ["player"]},
        {"call": "use_door", "args": ["player", "door_a"]},
        {"call": "use_door", "args": ["player", "door_c"]},
        {"wait": 1},
        {"observe": "is_open", "node": "door_a"},
        {"observe": "is_open", "node": "door_c"}
      ]
    },
    "select": "/observations/1/value",
    "expect": false
  }
]
~~~

检查须引用已启用的只读工具。对结构化结果用 `select` 选定字段，`expect` 使用相同类型的标量。纯文本工具可使用期望出现的文字。相同工具和实参的检查可共享一次重放。最多冻结六条检查，开发者检查优先，模型可以补充剩余位置。

在 Linux 或 WSL 中运行上述 Godot 检查时，提供已安装引擎的可执行文件。

~~~sh
python -B gameagentdebug.py --source ./game --task-prompt bug.md --checks checks.json --godot-bin /path/to/godot
~~~

### 验证一个可疑声明

Godot 重放可以通过 `call` 的 `capture` 参数采样项目已有方法的返回值。例如 `capture` 为 `["/position/x", "/carrying"]`，表示读取返回字典中的坐标和携带状态。返回场景节点时，用 `[""]` 采样其场景相对路径。冻结检查仍通过 `/observations/0/value` 等 JSON Pointer 选择对应读数。

可以用 `observe` 数组在同一物理帧读取多个属性。用 `{"observe":["Player:position.x","Deck:position.x"]}` 指定不同节点的读数，可对齐玩家、载台等玩法对象的状态。重放结果还给出当前场景的输入动作和部分节点的公开脚本方法。探索阶段启用 `allow_partial` 后，重放会保留有效读数，并记录不可用的属性和节点。冻结检查读取不到对应值时记为未测。

隔离重放可通过 `{"vector3":[1,2,3]}` 或 `{"vector2":[1,2]}` 向项目现有方法传入坐标。复现涉及物理的交互时，先注明局部重放的初始条件，再发送实际输入并等待物理帧。采样可以同时覆盖触发条件、落脚对象和后续玩法状态。

在同一动作序列结束后连续读目标与关心的邻近实例。等待和其他状态改变会开启新的观测阶段。Agent 可以用 `verify_owner_edit` 引用失败的检查索引，对 `trace_property` 给出的标量锚点或 UE 关卡实例属性试改。验证通过后，派生回归与开发者检查一起在落盘候选上复测。

UE 回放使用 `ue_replay`，`scene` 指向工程内的关卡文件，例如 `Content/DoorStudy/L_DoorStudy.umap`。`node` 为场景中的唯一 Actor 标签。用 `{"actor":"door_a"}` 给反射方法传入另一个 Actor。显式提供的 `play_bridge` 指向可信项目的 Unreal Python 类，类应提供 `start_replay()` 和 `end_replay()`。未指定时使用编辑器的 Level Editor 子系统。已校准的门体工程可使用 `DoorAuthorLibrary`。

声明试改的独立对照使用 `--disable-tool verify_owner_edit`。若一个插件回放可提供相对帧且能读到持久化属性，可加入同一机制。

## 即时复盘

执行 `gameagentdebug.py` 或 `lab/run_gameplay_agent.py` 时，先记下终端打印的 `Output` 目录。进入生成阶段后，即使模型请求失败或预算耗尽，正常退出流程也会尝试生成 `trajectory.html` 和 `trajectory.json`。双击 HTML 离线查看，JSON 可供批量汇总。准备失败、仅做 dry-run 或进程被强制终止时可能没有报告。

在另一个 PowerShell 窗口进入仓库的 `lab` 目录，使用 Python 3.11 或更高版本。将 `$run` 换成包含 `events.jsonl` 的输出目录。

```powershell
$run = '.\outputs\gameagentdebug\你的运行目录'
python -m gameplay_agent.trajectory "$run" --watch
```

打开打印的本机地址，页面每两秒拉取一次结果。Ctrl+C 停止查看，不会中断实验。要复盘历史实验或强制终止后的日志，可在同一目录执行下面的命令。指定 `--out` 可避免写入原实验目录。

```powershell
python -m gameplay_agent.trajectory "$run" --out ..\outputs\review
```

1. 先看顶部的提交状态、验证状态和 Token 缺报次数。点击角色列可筛选该角色，时间轴按实际耗时显示。标星的用量只覆盖部分请求。角色栏的条长按输入 Token 比例计算。
2. 点击「问题」或「下个问题」检查首次协议错误、目标缺失、复测失败、回滚和复核异议。点击事件查看参数、返回和 JSONL 行号。检查结果里的读数按钮会跳到原始观测。新日志支持沿请求和嵌套工具上下跳转，旧日志没有记录的调用关系保留为空。
3. 对照 `reflection_decision` 的 `retained_revision` 确认保留了哪个候选。回滚后的失败读数描述已放弃的版本。回归检查通过且没有测到目标从失败变为通过时，修复仍缺少证据。
4. 需要逐条检查送入模型的消息时，运行实验前加 `--trace-prompts`。默认保留输入字符数、模型回复、交接和工具事件。从 0.7.4 起，内置客户端在成功解析回复后，还在 `model_reply` 写入请求体与响应体的 SHA-256，以及服务端提供的响应编号摘要。请求体摘要不含鉴权请求头。摘要可辅助比对原件，无法还原提示词或独立证明服务端计费。完整消息可能包含任务文本和项目源码。报告和问题清单都应按项目资料保管。

新策略可在原实验命令中追加 `--guided-repair`，保留相同的模型、反思策略和调用上限作对照。输入驱动的 Godot 任务配合 `--reflection-policy interaction-review` 与原生重放。详见[策略与验证设计](gameplay-agent-architecture.md#复盘与引导复修)。

## 审阅交付

启用原生重放后，当修复前的检查没有测到目标失败且没有开发者检查时，Harness 可在首次写入前追加一次短诊断。对含有调用、输入或等待的序列，重放工具会检查是否有相应步骤之后的有效读数。缺少此类读数时，Harness 会把取样缺口交给当前角色。只有实际测到失败的重放目标才会被纳入新的冻结检查。配置了复修时，Harness 为复核后的修改与报告留出调用额度。

使用 `--reflection-policy replay-review` 时，短诊断由独立复现角色处理。如果还缺原生读数，Harness 会在提交报告前为重放预留执行轮次。复现角色通过引擎返回的观测编号和样本索引提交检查。`events.jsonl` 中的 `baseline_replay_reused` 指向原始工程的观测事件，保存候选后会重新运行相同检查。复修后若原先通过的检查失去可用读数，Harness 会在可回退时保留已有实测证据的候选。

带选择器的数值检查可用 `"expect":{"min":1.5,"max":2.0}`。两端均包含，也可以只填写一个边界。以布尔值比对坐标等类型不匹配的原生检查会记为未测。

对需要按键、跳跃、拾取或操作机关的缺陷，可用 `--reflection-policy interaction-review`。Godot 需要配置原生重放适配器。用 `{"input":["jump","move_right"],"frames":16}` 可同时按住工程声明的动作，推进物理帧并释放。角色可以用 `Player:is_on_floor()` 和 `Player:get_platform_velocity().x` 获取 CharacterBody2D 或 CharacterBody3D 的只读状态，再用工程提供的携带、交付或开关值验证结果。自动运行的设备和待机行为可用 `replay-review`。 [Godot 输入](https://docs.godotengine.org/en/stable/classes/class_input.html#class-input-method-parse-input-event) · [CharacterBody2D](https://docs.godotengine.org/en/stable/classes/class_characterbody2d.html) · [CharacterBody3D](https://docs.godotengine.org/en/stable/classes/class_characterbody3d.html)

使用 `--guided-repair --reflection-policy interaction-review` 启用公开依据核验、按需复核和证据分级。0.12.2 的 Godot 适配器支持[自主规划和单项消融](exploration.md)，可按[连续探索说明](continuous-play.md)提出阶段条件。建议在任务文件中列出公开目标，并在 `# Controls` 下写明玩家可用的实际操作名。启用自主探索需要可启动的场景、可用输入及项目时钟。若适配器提供场景清单和资源依赖，可按已读文件定位承载实例的场景。显式重放仍按调用方指定的入口执行。参阅[配置与完整示例](behavior-verification.md)。

`events.jsonl` 保存原生输入步骤和物理帧。复现报告按样本索引绑定检查，Harness 在修复后执行同一输入计划。策略依赖场景时须另核对实际按键摘要。其他引擎可通过注册 `Tool.interaction` 接入同样的流程。适配器未提供输入证据时，`usage.json` 记录 `input_evidence: unavailable`，通用重放复核继续运行。

`interaction_calibration` 事件记录基于公开故障描述触发的短输入校准。角色可用该事件找到可交互对象及其运行时状态，再提出独立的故障重放。校准样本只用于定位输入和观测入口。

如果原工程中已执行的输入没有对应的冻结检查，保存候选后可以复用原输入，生成 `exploratory_input_comparison` 事件。该事件保留原工程和候选的观测编号、对齐后的读数以及测量值是否变化。复核时用它确认已测试到的交互，并检查公开需求中与该交互衔接的后续流程。

给开发任务的 Markdown 提示写明关卡推进或结局章节后，额外的只读角色可沿这些章节调查后续玩法条件。`progression_audit` 记录文档行号及该角色的实际观测。Godot 的 `sample_bodies` 还会返回空间地标和角色方法参数，供复现阶段通过项目已有的设置入口缩短长距离接近过程。

全部属性都读不到时，启用了 `sample_bodies` 和 `allow_partial` 的重放仍可返回已经发现的场景对象，并标记 `discovery_only`。流程核查可以利用引擎适配器给出的同类场景路径调查后续关卡，已有运行时读数继续引用各自的完整路径。

文件观测指向一个明确场景时，Harness 可以先调用引擎获取现场的地标、角色位置和方法签名，再让复现角色提交输入片段。流程核查也可以获得后续候选场景的现场数据。发现请求计入原生调用预算，记录为 `scene_discovery`，供后续角色选择真实的复现入口。

可在 `wait` 或带 `frames` 的输入步骤附加 `"until":{"node":"Actor","observe":"position.x","expect":{"min":2}}`。条件满足时结束该步骤，达到上限时继续下一步。该步骤输出一个布尔样本，附带实际读数和物理帧。条件终点在不同候选间按步骤对齐。用 `trace_property` 观察到 `Transform2D` 或 `Transform3D` 声明后，可以用返回的锚点做同类型编辑。

需要从某个局部交互开始时，可将 `{"position_of":"Landmarks/Approach","offset":[0,0.25,0]}` 作为工程现有设置方法的参数。原生适配器从当前场景解析世界坐标，并检查偏移维度。之后使用正常玩家输入和明确的结果读数完成复现。

当请求中的节点名未命中时，Godot 原生重放按节点名、带序号的实例名和资源名给出当前场景中的候选路径。文本资产溯源也可返回序列化实例的完整路径。把候选地址核对后用于下一次请求，复现读数与编辑锚点都绑定到实际命中的完整路径。

检查周期运动时，可用 `{"watch":{"node":"Deck","observe":"position.x","every":30,"count":6}}` 在一次重放中等间隔采样。空间故障可通过 `{"ray":{"origin":"Trigger","offset":[0,0.25,0],"delta":[0,-3,0],"mask":1}}` 读取实际碰撞距离和命中节点。加入 `"measure":"hit"` 可读取布尔结果。物理射线经过引擎碰撞层，在下一次物理回调执行，支持二维和三维节点。 [Godot 射线查询](https://docs.godotengine.org/en/4.5/tutorials/physics/ray-casting.html)

在模型的一次读取请求中可并列使用文件读取、资产溯源和只读原生探针。例如用 `reads` 同时调用 `read` 与 `trace_property`，取得行为脚本和实例声明。工具注册表负责检查每项调用的权限，原生探针逐次计入引擎调用预算。

追加诊断优先调用已启用的引擎重放。实际读数随诊断交接，即使这次重放未能形成冻结检查。复核可以提交结构化报告，也可以提交文字报告与明确的布尔型 `revise`。两种形式都保留复核意见供复修使用。

- `experiment.json` 的 `candidate` 指向候选工程。引导式交互复核中，`checks_passed` 要求可信目标恢复且全部适用的可信及派生检查通过。`local_only` 表示仅有局部支持，`inconclusive` 表示未决，`checks_failed` 表示保留版本存在回归。`no_changes` 单列无变化情形。其他策略仍按原冻结检查判定。外部成绩由独立评测产生。
- `changes.json` 列出新增、修改、移除的文件和修改前后 SHA-256。记录基于暂存后的源工程副本。
- `diagnosis_and_repair.json` 记录定位假设、检查、复核意见及所保留的候选。`evidence_graph.json` 与 `events.jsonl` 可追到原生读取和具体编辑。`usage.json` 保存调用数、用量和耗时。
- `events.jsonl` 记录报告轮次、回复截断、基线重测、阶段耗尽和每轮复修的预算分配。诊断缺少有效报告时，已取得的工具读数仍可进入修复阶段，交接状态标为 `observations_only`。`reflection.attempts` 分别记录尝试写入的路径和实际字节发生变化的路径。

运行自带测试可核验入口、文件权限、结构化交接和模型协议。

~~~sh
python -B -m unittest discover -s lab -p "test_gameplay*.py"
~~~

设置 `GAMEPLAY_TEST_GODOT` 或 Linux／WSL 的 `GAMEPLAY_TEST_LINUX_GODOT` 到已安装的 Godot 二进制，可启用对应原生测试。接入新工具和设置对照组见 [系统架构](gameplay-agent-architecture.md)。
