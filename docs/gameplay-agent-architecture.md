# GameAgentDebug 系统架构

## 1. 设计目标

输入是游戏工程、复现描述和可选的开发者检查。输出是能够重新打开的候选工程，以及实际文件变更和验证记录。定位需要回答两个问题。哪条动作到状态变化的链路失效？错误写在脚本、共享资源、场景实例还是图连接？这两类证据共同决定应编辑哪个位置，以及修复后应保留哪些相邻行为。

## 2. 组件职责与协作

[多智能体架构图](../README.md#多智能体架构)概览了三种角色、外层 Harness、共用证据层和可替换的引擎及模型适配。

- **定位 Agent** 从复现动作与状态变化提出候选原因，读取实例、脚本和资源，给出用于区分原因的探针以及补充检查。
- **修复 Agent** 接收前置读数和当前子目标，从证据图展开编辑候选，调用受限写入工具修改副本并读回。
- **复核 Agent** 独立审阅保留候选和回归读数，有具体问题时提出复修。角色默认各自保有对话历史，通过结构化报告交接。 [角色契约](../lab/gameplay_agent/roles.py)
- **外层 Harness** 准备候选、挂载工具、设定共享预算并执行冻结检查。它按读取或写入性质限制角色能力，维护文件与证据的版本关联。 [执行编排](../lab/gameplay_agent/harness.py) · [公开入口](../gameagentdebug.py)
- **证据与工具层** 把源码、运行读数、序列化属性与引脚归到当前候选。文件权限和原生操作在工具层检查。 [图索引](../lab/gameplay_agent/evidence_graph.py) · [工作区](../lab/gameplay_agent/workspace.py) · [静态探针](../lab/gameplay_agent/static_probes.py)
- **模型适配层** 将统一的角色消息映射到 Chat Completions、Chat SSE 或 Responses，并记录实际模型与返回用量。 [供应商适配](../lab/gameplay_agent/providers.py)

### 修复流程

~~~mermaid
%%{init: {"flowchart": {"nodeSpacing": 28, "rankSpacing": 30}}}%%
flowchart TB
    START(["工程副本与复现信息"]) --> BASE["定位 Agent 读取修复前基线"]
    BASE --> WITNESS{"有失败的原生目标读数？"}
    WITNESS -->|可重放且待复现| RERUN["写入前追加短诊断"]
    WITNESS -->|已测或按现有判据继续| FREEZE["冻结目标和回归检查"]
    RERUN --> FREEZE
    FREEZE --> FIX["修复 Agent 提出编辑位置<br/>Harness 预留复修预算"]
    FIX --> TRIAL{"单声明试改？"}
    TRIAL -->|先验证再写入| BRANCH["隔离试改 · 对齐重放<br/>通过后保存单资产"]
    TRIAL -->|直接编辑| REPLAY["同条件复测与读回"]
    BRANCH --> REPLAY
    REPLAY --> DECIDE{"本轮检查结果"}
    DECIDE -->|可回退的退化| RESTORE["恢复文件与证据图"]
    DECIDE -->|其他已测失败| RETRY
    RESTORE --> RETRY{"预算允许复修？"}
    RETRY -->|派发子目标| FIX
    RETRY -->|本轮结束| REVIEW["复核 Agent 审阅候选"]
    DECIDE -->|无持久化改动| REVIEW
    DECIDE -->|其他结果| REVIEW
    REVIEW -->|需复修且有预算| FIX
    REVIEW -->|结束| OUTPUT(["候选工程 · 文件变更 · 复测证据"])

    classDef neutral fill:#eef2f6,stroke:#8d9db0,color:#25364b
    classDef role fill:#e7f1ff,stroke:#6186b7,color:#193255
    classDef measure fill:#e4f2ee,stroke:#558e80,color:#153d35
    classDef recover fill:#fff0dc,stroke:#b48046,color:#503413
    class START,WITNESS,TRIAL,DECIDE,RETRY,OUTPUT neutral
    class FIX,REVIEW role
    class BASE,RERUN,FREEZE,BRANCH,REPLAY measure
    class RESTORE recover
~~~

项目可以随任务提供同一组验收判据。Harness 将开发者检查放在前面，使用模型提议补足剩余检查位置，并在授权编辑前读取基线。复修以真实失败或复核意见为依据。缺失的读数保留未测状态。默认启用最终复核，也可用 `--no-review` 做对照。 [检查配置](project-guide.md#原生观测与开发者检查)

阶段末尾有专用的报告轮次。DeepSeek 的思考参数未显式配置时，模型适配层可在报告或输出恢复轮次切换到非思考模式。Harness 记账后才发送请求。诊断已取得读数而报告缺失时，Harness 可交接带观测编号的短摘录，交由后续阶段复现或修复。没有读数的诊断失败直接结束生成。 [输出处理](../lab/gameplay_agent/harness.py)

## 3. 创新点与可检验假设

### 3.1 用可区分的观测选择下一条探针

定位角色提出候选原因，为每条探针预先给出各原因下的预期读数。每轮从尚未执行的探针中选出能区分最多现存候选原因对的一条。设探针 p 对原因 h 的预期读数为 s(p,h)，选择依据是现存原因集合中满足 s(p,h₁) ≠ s(p,h₂) 的无序对数量。保留可重放的选择顺序、实际读数和每轮剩余原因。证据缺失或出现多种可能匹配时保留候选。结构化工具输出可用 JSON Pointer 选定读数，区分布尔值、数字和文本。

可检验假设是同样的探针预算下，自适应选择比固定顺序更常保留正确原因并缩小剩余集合。对照组用 `--probe-policy fixed`，另设 `off` 测量移除差分探针的效果。可记录首个有效定位所需探针数、真实原因命中率、残余候选数和耗时。

### 3.2 将玩法症状映射到持久化编辑位置

相同症状可能由不同层写出的同一个有效值导致。[属性溯源](../lab/gameplay_agent/ownership.py)为 Godot 返回实例覆盖、场景模板和脚本默认值的来源，为 Unity 文本资产解析本地 fileID、Prefab 覆盖和 GUID 指向的来源。每个标量编辑锚点绑定当时的文件哈希、对象、属性和位置。写入前检查版本，写入后读回实际资产。[UE 蓝图工具](../lab/gameplay_agent/blueprint.py)使用引擎导出的节点和引脚，用独立编辑器进程重开并校验变更后的边，再替换候选中的资产。

例如门 A 无法开启时，门 B 的行为可区分一部分共享默认值与实例覆盖的解释。若读数支持实例覆盖，修正 A 自己的属性，再复测 B 和受保护的门 C。正式消融使用 `--no-ownership`，比较错误写入的资产、修改范围、修复率和邻近行为的保留率。

### 3.3 在写入前冻结目标与回归判据

Harness 在修复前记录目标行为和相邻回归行为的初始读数，在候选上按同样的工具与参数重测。原生工具可用且初始目标尚未复现时，可以在首次写入前尝试修订检查方案。已验证修复要求至少一项冻结目标从实测失败变为通过，同时通过全部回归检查。门体夹具覆盖一条失败目标和两条原本成立的行为，使只修了目标却伤及邻门的候选可被检出。

用 `--no-review` 评估独立复核，用 `--single` 比较共享一个角色上下文的编排。对照可分别观察修复目标、邻近行为、修改范围和预算消耗。

### 3.4 由实测结果驱动反思与回退

ReAcTree 用子目标组织智能体，并通过顺序和回退节点选择执行路径。这里将子目标落到游戏工程的一次候选修复上。冻结检查相当于候选分支的判据，文件恢复为下一个复修子目标建立已知的起点。 [ReAcTree 论文](https://arxiv.org/abs/2511.02424) · [作者实现](https://github.com/Choi-JaeWoo/ReAcTree)

1. **保护已经通过的行为。** 若上一保留候选某项检查通过，本轮重放实测失败，优先处理这项退化。工作区仅备份本轮第一次尝试写入的各个文件，包含文本与原生资产。单目的地写入可撤销时，恢复上一候选，再把失败观测和写入路径交给修复角色。新建文件随该分支撤销。会写入多个未声明文件的扩展使本轮关闭自动恢复，依然保留读数用于复修。
2. **按未满足的检查复修。** Harness 在首轮修复前预留第二轮的调用额度。目标仍失败时，将具体目标判据送入下一轮。若候选没有持久化变更，复修接收待落盘的子目标与复核意见。已有明确失败且预算够用时，可直接复修。复修与复核的短交接用零起始索引引用 `diagnosis.checks`，相同的检查实参或读数共用一份记录。
3. **同一候选共享一次原生读数。** 同一批冻结检查中，如果工具和实参完全一致，多条断言可从一次重放读取不同的 JSON 字段。候选被编辑后重新执行检查。自动恢复后，使用此前已验证的对应候选读数。这样把原生重放成本和复核调用保留给确实需要重新观察或判断的位置。

门体对照中，第一次候选用共享规则打开了目标门，也误开了应保持锁定的邻门。反思层记录退化读数，恢复共享脚本，然后复修到故障门自己的场景实例。消融可将 `--reflection-policy` 切成 `linear`，以每轮修复、检查、复核的顺序作为对照。两组共用目标与回归判据，并比较实际模型调用、原生探针调用、token 与耗时。

### 3.5 用对齐重放检验声明级修复

每个原生观测携带在回放计划中的步骤、前一个动作或等待步骤，以及相对于进入回放时的引擎帧。两条观测只有阶段和帧均对应才参与实例差分。无法对齐时，查询返回 `incomparable_pairs`。对候选前后的状态差分也使用同一坐标。

`verify_owner_edit` 从一条冻结且实测失败的玩法检查出发，在隔离副本试改一个已声明的资产位置。Godot 用属性覆盖顺序预测哪些已观测对象会接收该值，Unreal 用关卡 Actor 的唯一标签定位该实例。试改按相同输入重放，检验目标及此前通过的同组检查，并为同相位、已观测的非目标实例补充回归判据。只有比较对齐、目标通过且这些判据均成立时，才原子写入经检验的单文件。最终 Harness 再从保存后的候选复测，并在回归时恢复文件、证据图与对应的派生判据。 [试改和写入](../lab/gameplay_agent/owner_trial.py) · [回退测试](../lab/test_gameplay_owner_trial.py)

在 Godot 4.5.1 与 Unreal 5.8.4 的同一三门玩法契约中，固定模型回复都将目标门从失败修到通过。冻结检查保住门 B，派生检查保住门 C。对照组使用同一个预先选定的写入位置和五次原生调用预算。两组各修改一个场景资产，最终三个门的读数相同。启用试改时，Godot 的原生调用由 2 次增至 4 次，Unreal 由 3 次增至 5 次，两边都多冻结并复测了一条邻门检查。影响预测当前覆盖回放已观测的实例和受支持的声明类型。

### 3.6 独立复现与候选选择

MAGIS 将定位、实施和质量复核分交不同角色，以审核结果驱动下一轮修改。SWE-Search 把测试轨迹交给价值评估角色，再比较有实测依据的候选。GameAgentDebug 将这两种协作方式用于游戏引擎重放。 [MAGIS，NeurIPS 2024](https://proceedings.neurips.cc/paper_files/paper/2024/hash/5d1f02132ef51602adf07000ca5b6138-Abstract-Conference.html) · [SWE-Search，ICLR 2025](https://proceedings.iclr.cc/paper_files/paper/2025/hash/a1e6783e4d739196cad3336f12d402bf-Abstract-Conference.html)

启用 `replay-review` 后，若原始工程尚未测到失败的玩法目标，独立复现角色先用只读工具定位场景和交互入口。它以观测编号和样本索引提交目标与回归检查。Harness 从本次运行的原生重放记录还原确切参数，并在含有触发步骤时校验目标读数的取样位置。原始工程的读数可直接作为基线，保存候选后则重新执行同一检查。只有测得目标失败时才接纳这一组复现检查。

对 Godot 场景，重放可以在同一物理帧采样多个玩法对象，并返回加载场景中可用的输入动作和部分公开脚本方法。复现失败时，Harness 将有界的失败指令、实际报错和最近一次有效重放交给修复角色。目标仍保持未测，修复角色可以依据已加载场景的交互入口修正重放。

冻结检查校验期望值与原生读数的类型。位置、距离和角度可以使用包含边界的数值区间。读数与期望的类型无法比较时，检查保留未测状态。资产试修使用同一判断规则，完整保留修复前后的取样坐标。

### 3.7 玩家输入驱动的复现

`interaction-review` 适用于输入触发的玩法缺陷。引擎适配器提供动作序列的预检、输入后的有效样本索引，以及可选的工程控制信息。定位角色交接可能的资产与脚本，复现角色交接实际执行的输入及其结果，修复和复核角色使用同一组冻结检查。若只有静态读数、等待后的运动读数或输入前读数，交互目标保持未测。场景设置之后需要重新执行输入，才可验证后续结果。

公开需求过长时，输入适配器按 Markdown 章节提取验收条件、推进过程和适用范围，并保留原文行号供各角色核对。候选保存后，如果原工程已经执行过输入但未能建立冻结目标检查，Harness 可重新运行该探索序列。比较使用同一解析场景、同一动作阶段与可比的读数类型。复核角色收到前后观测事件及读数差异，利用它们确认已到达的交互和仍需验证的流程。探索比较与官方评分分别保留各自的测量凭据。

公开任务明确描述关卡推进或结局时，`interaction-review` 可在原工程上安排只读的流程核查。该角色独立追踪后续交互的触发条件，修复角色接收它实际读取的资产和观测编号。Harness 将核查纳入既有调用预算，并校对报告引用是否属于该角色的实际操作。局部复现与后续流程共用同一证据图。

Godot 适配器从当前工程读取场景与 InputMap 动作，并从原生重放返回动作步骤和物理帧号。一个检查可验证交互的终点，同一重放的其他样本可验证中间状态及附近的回归行为。缺少输入证据接口的引擎继续使用通用重放复核，运行记录可查到该能力的可用状态。

当复现角色只提出被动读数，且公开故障描述能唯一对应工程的一项动作时，适配器可以执行一次短时校准，返回实际响应的角色地址和运动读数。Harness 为原始交互验证与候选复测保留预算，并把校准与故障重放分别记录。冻结目标检查需要绑定复现角色对所报告交互的实测结果。

Godot 重放可用 `until` 在有界帧数内检测着地、越过阈值或机关打开。两次运行以同一动作段的条件终点对齐，同时保留碰到条件或到达截止时的实际帧号及读数。资产溯源可以为 Godot 文本场景的向量和空间变换生成版本绑定锚点。修复角色用锚点修改一处序列化声明，Harness 再重放目标和邻近行为。

复修时若新版缺少上一保留候选已通过的冻结检查读数，并且写入可回退，Harness 恢复上一候选和相应证据图。各角色共用模型调用、令牌、原生工具与时间预算。`--single` 让同一角色继续使用这些工具和取样规则，可用于控制工具差异的对照。

## 4. 插件接口

通过 `--plugin /path/to/local_extension.py` 为一次运行注册扩展。插件由实验者维护，在宿主 Python 中加载。模块在每次运行开始时组装，每个插件文件的摘要写入凭据。

- **角色**在 `modules.roles` 中替换 `diagnose`、`reproduce`、`progression`、`repair` 和 `review`。定位报告给出假设与探针，复现报告引用实测样本，流程核查报告引用本角色的观测编号，复核报告给出布尔值 `revise`。
- **工具**以 `Tool(description, writable, handler, native=False, single_destination=False)` 注册在 `modules.tools`。处理函数接收 `(workspace, args, remaining_seconds)` 并返回文本。写工具用 `args.path` 接收目的路径并通过工作区写入。确认候选侧变化限于该文件及新建的父目录后，可声明 `single_destination=True` 参与恢复。原生调用计入共享预算。
- **声明试改**通过 `modules.replay_tools` 注册符合步骤、对象、属性、相对帧和值约定的原生重放工具。将一次只改一个声明的受信编辑器注册进 `modules.trial_editors`，其影响回调接收 `(workspace, scene, edit_args, observed_peers)`。Harness 单独验证试改的文件范围与实际行为。
- **策略**在 `modules.policies` 中注册接受 `(plan, *, limit, observe)` 的函数。函数用只读 `observe` 获得 `(ok, output)`，返回 `remaining` 与 `trace`。下面注册一个沿用固定序执行的策略以验证装载和阶段交接。

~~~python
from gameplay_agent.evidence import probe


def ordered_probes(plan, *, limit, observe):
    return probe(plan, policy="fixed", limit=limit, observe=observe)


def register(modules):
    modules.policies["ordered"] = ordered_probes
~~~

在入口传入 `--plugin /path/to/local_extension.py --probe-policy ordered` 即可选择该策略。完整组和消融组应使用各自的新输出目录。`experiment.json` 保存生效的工具清单、预算、插件摘要及开关。

反思策略注册在 `modules.reflection_policies`，使用 `--reflection-policy` 选择。`ReflectionPolicy.choose` 接收上一保留候选和本轮候选的冻结检查行，返回含子目标、检查索引、恢复请求和复核延后建议的 `Route`。下面两个策略分别移除文件恢复和共享观测，可在保持证据路由的条件下检查各自贡献。

~~~python
from dataclasses import replace


def register(modules):
    evidence = modules.reflection_policies["evidence"]
    modules.reflection_policies["without_restore"] = replace(evidence, restore_passing=False)
    modules.reflection_policies["without_check_sharing"] = replace(evidence, share_observations=False)
~~~

## 5. 实现边界与诊断记录

- Godot 原生重放需要本地容器镜像或 Linux 用户命名空间和 Godot ELF。UE 蓝图工具需要 Windows 上的 UE 5.8 CLI Editor。UE 玩法重放需启用 `--ue-replay`，并提供可信的已构建工程。可用的 Level Editor 子系统或项目提供的 PIE 入口负责启动运行世界。Unity 当前支持文本序列化溯源。Roblox 和 Defold 可接入通用源码与资源工具。
- 原生工具、角色报告和 `diagnosis_and_repair.json` 中的检查是生成期证据。`reflection.attempts` 记录分支、各项检查是否匹配和是否恢复，`selected_revision` 指向实际归档候选，空值表示恢复到初始输入。`events.jsonl` 留有每次尝试的完整检查结果和路由事件。`usage.json` 记录预算、用量、共享读数次数、延后复核数和恢复次数。原版分数、缺测和基线差值由独立的评分与比较步骤记录。
- `agent_git.commit` 标识生成时的检出提交。`source_dirty` 表示参与哈希的源码相对于 Git 的状态；本地改动和无 Git 环境均应以 `agent_files` 的摘要追溯实际字节。正式实验建议从已提交版本运行并固定扩展和引擎版本。
- [项目入口测试](../lab/test_gameplay_project.py)验证开发者判据、工具参数复用、源工程隔离和实际文件清单。[Harness 测试](../lab/test_gameplay_harness.py)验证结构化交接、受限写入和复修。[原生 Godot 测试](../lab/test_gameplay_godot.py)覆盖目标门恢复和邻门保留。
- [反思配对测试](../lab/test_gameplay_reflection.py)使用同一份故障输入与同一组冻结检查。线性与证据路由组分别接受脚本响应驱动，定位比较中的模型和引擎调用数，并核对最后落盘的候选与邻门回归读数。

在 WSL 的 Godot 4.5.1 门体配对中，两组得到相同的目标与回归读数，落盘的修复文件字节一致。线性组模型调用 8 次、原生重放 9 次，证据路由组模型调用 6 次、原生重放 3 次。模型响应来自受控脚本，调用差异用于验证编排开销。正式模型与跨基准的效果仍需配对实验。

## 6. 玩法证据图

### 从症状追到可编辑位置

证据图随工具读数增量建立。冻结检查可指向一次重放中的某个读数，读数再连向场景实例的状态、持久化声明和候选编辑位置。每条关系关联 `events.jsonl` 中的原始观测。图查询沿有类型的边在有限深度内回溯，给出小组候选和证据路径。原始代码片段和工具读数仍可复查。

角色交接会附带诊断报告中涉及的资产读数，保留实际路径、行号和观测编号。文件被编辑后，对应的旧读数从当前证据图失效；审计记录仍可用于回溯。

- **Godot。** 重放记录动作、步骤、相对物理帧和状态值，并可采样脚本方法返回的标量或场景节点。节点引用把运行时读数连接到被引用实例，再经 `trace_property` 追溯场景覆盖、模板和脚本声明。角色交接同时保留单帧读数和跨帧序列，跨帧序列摘要包括起始和末尾读数。对已读 GDScript，索引也能识别直接守卫赋值的简单条件。行为仍由重放读数核验。
- **Unity。** 文本场景、Prefab 与资产用路径、实例 fileID 和源组件 fileID 标识。GUID 关联和覆盖顺序来自序列化溯源。
- **UE。** `bp_graph` 读出的资产、图、节点、引脚方向、默认值和连线可以回溯到原生引脚。检查支持用 JSON Pointer 直接指向这次读取中的某个端点。
- **通用工程。** 可见文件中的行位置进入索引。引擎读数缺失时，工具可返回已看到的文本位置和可用的状态线索。Roblox、Defold 等可以通过同一 API 加入各自的原生观测适配。

同次重放中，若一个检查失败、另一个检查达到同类预期，查询可标出两个实例之间出现差异的共同属性。在已经定位出差异值、但尚未读到持久化声明时，查询返回该未溯源属性，供 Agent 下一次用 `trace_property` 读取。传入冻结 `check_index`、`observation_id` 或已观测资产 `path` 可选定查询起点。查询只读索引，原生工具继续使用统一预算。

### 版本、回退与上下文

每个写入尝试递增证据版本，移除尚需重测的运行值及受影响的结构事实。属性溯源记录沿途读取的依赖文件。无法声明写入范围的扩展使索引重新积累观测。修复后重放使用现存候选的文件，反思层可把同一条回放中目标对象最早观测到的状态差分交给下一个子目标。

回退以文件写入日志恢复成功为前提。图恢复与文件一致的索引快照，退化分支的读数单独交接为历史证据，清除写入所需的锚点和版本字段。修复角色从当前图取得可用锚点，继续用原编辑工具做版本检查。`reflection.attempts` 记录实测和保留的证据版本，`evidence_graph.json` 保存最终候选的活动图。

角色交接通过索引引用重复的探针参数。角色对话保留最近一条工具回复，较早的长回复可压缩成短摘录与证据事件 ID。`usage.json.evidence_graph` 中的 `shared_argument_chars` 和 `compacted_result_chars` 统计减少的字符。实验中的输入 token 以供应商账单或返回用量计。

### 接入与消融

- 默认启用图。`--no-evidence-graph` 关闭索引、查图和图相关上下文整理。配合 `--reflection-policy linear` 可对照早期线性编排。
- `--graph-exclude-source runtime` 和 `--graph-exclude-source ownership` 可分别去掉图里的运行观测或资产溯源，原工具仍在。内置来源还有 `blueprint` 和 `source`。同组比较使用相同题包、模型、原生工具和预算。
- `--disable-tool verify_owner_edit` 用于同条件比较直接编辑与声明试改。记录首选声明命中、共享资产误改、相邻实例验收、原生调用和用时，同时保留相同的初始目标与开发者检查。
- 插件可在 `modules.graph_extractors` 以工具名注册 `Extractor(kind, extract, runtime=False)`。回调接收 `(workspace, args, output, batch)`，用 `batch.node` 和 `batch.link` 录入事实，通过 `batch.depends_on` 登记依赖。原生观测记录同一候选内的路径、对象、属性、步号和值。使用 `runtime=True` 让写入后重新取得读数。 [适配实现](../lab/gameplay_agent/graph_sources.py)
- 对照以对象属性或蓝图引脚级责任点计算 Top‑1／Top‑3，并同时看目标修复率、回归保留率、输入 token 和端到端耗时。图构建与查询的开销计入生成时间。

三个受控的 Godot 门体故障分别以原生重放和属性溯源提供同一份可见证据，真实责任位置的排名依次为 1、1、2。另一个原生用例从图中取得恢复后的实例锚点，修复目标门且保住两条邻门回归。它们验证了定位和复修链路，跨题收益需要正式配对实验。 [证据图测试](../lab/test_gameplay_evidence_graph.py)

## 7. 可选评测适配

独立评测使用同一套角色与 Harness，只替换题包准备、交付格式和报告读取。已有评测手册保留各自的锁版入口、评分协议和配对规则。 [评测适配手册](../lab/三基准分段实验运行手册.md#7-自研多智能体-agent-的接入与消融)
