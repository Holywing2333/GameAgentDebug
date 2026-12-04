# 跨引擎玩法缺陷定位与修复 Agent 系统架构

## 1. 设计目标

系统接收一份可见的游戏工程和任务描述，交付可以由原版评测器独立评分的候选。在缺陷修复题中，定位需要回答两个问题。哪条动作到状态变化的链路失效？错误写在脚本、共享资源、场景实例还是图连接？这两类证据共同决定该编辑哪个工件，以及修复后应保留哪些相邻行为。CEGame 和 SWE-Game 的构建、补全、移植题沿用交付链路，作为扩展场景。

## 2. 组件和数据流

~~~mermaid
flowchart LR
    Input["公开题包或自有项目"] --> Stage["任务适配和候选副本"]
    Stage --> H["外层 harness"]
    H --> D["定位角色"]
    D --> E["差分探针与修复前读数"]
    E --> R["修复角色"]
    R --> C["候选落盘与修复后重放"]
    C --> F["按实测结果选择复修或复核"]
    F -->|"目标仍失败"| R
    F -->|"可逆写入造成已通过检查退化"| X["恢复上一候选的写入文件"]
    X -->|"预算允许"| R
    X -->|"到达最后一轮"| V
    F -->|"通过或需独立复核"| V["复核角色"]
    V -->|"有具体问题且预算允许"| R
    V --> O["生成归档"]
    H --> T["工作区和引擎工具"]
    T --> G["候选版本下的玩法证据图"]
    G --> F
    H --> API["模型 API 适配"]
    O --> P["原版评分器"]
    P --> S["同题评分提取与比较"]
    B["基线的原版报告"] --> S
~~~

- **启动与归档。** [生成入口](../lab/run_gameplay_agent.py)组装组件，创建唯一运行目录，记录任务元数据、代码、输入和候选摘要。 [基准适配](../lab/gameplay_agent/benchmarks.py)读取各基准的可见交接文件。SWE-Game 整理游戏工程和模式附件，CEGame 交付引擎要求的项目或 Roblox ZIP 与 Place，CraftBench 收集允许范围内发生变化的 overlay。自有项目沿用同一候选副本。
- **编排层。** [Harness](../lab/gameplay_agent/harness.py)控制阶段、共享预算、工具授权、复测及复修次数。[角色契约](../lab/gameplay_agent/roles.py)提供三个阶段的指令。默认每个角色独立持有对话历史，通过任务、结构化交接和工具读数协作。定位与复核只读。开启单角色组后，三个阶段使用同一对话历史。
- **反思层。** [反思策略](../lab/gameplay_agent/reflection.py)把一次保存后的修复视为一个可评估的候选分支。它比较相同检查的读数，给下一角色派发具体子目标，并通过工作区的写入日志恢复可逆的退化分支。
- **证据图。** [图索引](../lab/gameplay_agent/evidence_graph.py)把已读取的原生数据连接到失败检查。修复、复核角色可以使用小范围图查询，反思分支回退时同步恢复对应证据版本。
- **观测和编辑。** [工作区](../lab/gameplay_agent/workspace.py)负责路径校验、受限读写、精确文本替换和打包。[静态探针](../lab/gameplay_agent/static_probes.py)抽取脚本、场景、资源及引用证据。Godot 无头重放和 UE 蓝图工具使用各自原生运行时；可见工程是工具的输入，日志留在当前运行目录。
- **推理传输。** [供应商适配](../lab/gameplay_agent/providers.py)将同一种角色消息映射到 Chat Completions、Chat SSE 或 Responses，记录实际模型与供应商返回的 token 用量。所有角色使用当前运行配置指定的模型。密钥来自进程环境或本地隐藏输入。
- **评分层。** [同题比较](../lab/gameplay_agent_results.py)读取原版报告，检查报告中的身份与协议。SWE-Game 核对模式、游戏、案例和提交路径。CEGame 核对样本版本和评分器版本。CraftBench 核对任务、UE 版本、基底以及候选 overlay 哈希。原版评分器和证据复核独立运行。正式对照还需按[手册第 6 节](../lab/三基准分段实验运行手册.md#6-对照与消融的共同口径)核对底层模型、预算、引擎与输入。

## 3. 创新点与可检验假设

### 3.1 用可区分的观测选择下一条探针

定位角色提出候选原因，为每条探针预先给出各原因下的预期读数。每轮从尚未执行的探针中选出能区分最多现存候选原因对的一条。设探针 p 对原因 h 的预期读数为 s(p,h)，选择依据是现存原因集合中满足 s(p,h₁) ≠ s(p,h₂) 的无序对数量。保留可重放的选择顺序、实际读数和每轮剩余原因。证据缺失或出现多种可能匹配时保留候选。结构化工具输出可用 JSON Pointer 选定读数，区分布尔值、数字和文本。

可检验假设是同样的探针预算下，自适应选择比固定顺序更常保留正确原因并缩小剩余集合。对照组用 `--probe-policy fixed`，另设 `off` 测量移除差分探针的效果。可记录首个有效定位所需探针数、真实原因命中率、残余候选数和耗时。

### 3.2 将玩法症状映射到持久化编辑位置

相同症状可能由不同层写出的同一个有效值导致。[属性溯源](../lab/gameplay_agent/ownership.py)为 Godot 返回实例覆盖、场景模板和脚本默认值的来源，为 Unity 文本资产解析本地 fileID、Prefab 覆盖和 GUID 指向的来源。每个标量编辑锚点绑定当时的文件哈希、对象、属性和位置。写入前检查版本，写入后读回实际资产。[UE 蓝图工具](../lab/gameplay_agent/blueprint.py)使用引擎导出的节点和引脚，用独立编辑器进程重开并校验变更后的边，再替换候选中的资产。

例如门 A 无法开启时，门 B 的行为可区分一部分共享默认值与实例覆盖的解释。若读数支持实例覆盖，修正 A 自己的属性，再复测 B 和受保护的门 C。正式消融使用 `--no-ownership`，比较错误写入的资产、修改范围、修复率和邻近行为的保留率。

### 3.3 在写入前冻结目标与回归判据

Harness 在修复前记录目标行为和相邻回归行为的初始读数，在候选上按同样的工具与参数重测。检查值包括匹配、实测不匹配和无法测量。实测不匹配或复核角色指出问题会在预算允许时触发复修。门体夹具覆盖一条失败目标和两条原本成立的行为，使只修了目标却伤及邻门的候选可被检出。

用 `--no-review` 评估独立复核，用 `--single` 比较共享一个角色上下文的编排。以官方修复分、实际回归数和预算消耗为主要观测；现有脚本驱动的工程验收说明链路可测，正式收益由锁题、同预算实验检验。

### 3.4 由实测结果驱动反思与回退

ReAcTree 用子目标组织智能体，并通过顺序和回退节点选择执行路径。这里将子目标落到游戏工程的一次候选修复上。冻结检查相当于候选分支的判据，文件恢复为下一个复修子目标建立已知的起点。 [ReAcTree 论文](https://arxiv.org/abs/2511.02424) · [作者实现](https://github.com/Choi-JaeWoo/ReAcTree)

1. **保护已经通过的行为。** 若上一保留候选某项检查通过，本轮重放实测失败，优先处理这项退化。工作区仅备份本轮第一次尝试写入的各个文件，包含文本与原生资产。单目的地写入可撤销时，恢复上一候选，再把失败观测和写入路径交给修复角色。新建文件随该分支撤销。会写入多个未声明文件的扩展使本轮关闭自动恢复，依然保留读数用于复修。
2. **按未满足的检查复修。** 目标仍失败时，将具体目标判据送入下一轮。只剩已存在的回归不匹配时，聚焦该回归。已有明确失败且预算够用时直接复修，最终候选仍进入独立复核。返回读取错误、缺失字段或环境未测量时，保留未知状态并交给复核。复修与复核的短交接用零起始的检查索引引用 `diagnosis.checks`，每条长回放参数只在定义中携带一次。
3. **同一候选共享一次原生读数。** 同一批冻结检查中，如果工具和实参完全一致，多条断言可从一次重放读取不同的 JSON 字段。候选被编辑后重新执行检查。自动恢复后，使用此前已验证的对应候选读数。这样把原生重放成本和复核调用保留给确实需要重新观察或判断的位置。

门体对照中，第一次候选用共享规则打开了目标门，也误开了应保持锁定的邻门。反思层记录退化读数，恢复共享脚本，然后复修到故障门自己的场景实例。消融可将 `--reflection-policy` 切成 `linear`，恢复 v0.1 的每轮修复、检查、复核顺序。用同题的官方修复分与回归保留证据核验质量，再比较实际模型调用、原生探针调用、token 与耗时。

## 4. 插件接口

通过 `--plugin /path/to/local_extension.py` 为一次运行注册扩展。插件由实验者维护，在宿主 Python 中加载。模块在每次运行开始时组装，每个插件文件的摘要写入凭据。

- **角色**在 `modules.roles` 中替换 `diagnose`、`repair`、`review`。保留各阶段报告字段，定位返回 `hypotheses`、`probes`、`checks`，复核返回布尔值 `revise`。
- **工具**以 `Tool(description, writable, handler, native=False, single_destination=False)` 注册在 `modules.tools`。处理函数接收 `(workspace, args, remaining_seconds)` 并返回文本。写工具用 `args.path` 接收目的路径并通过工作区写入。确认候选侧变化限于该文件及新建的父目录后，可声明 `single_destination=True` 参与恢复。原生调用计入共享预算。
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

- Godot 原生重放需要本地容器镜像或 Linux 用户命名空间和 Godot ELF。UE 蓝图工具需要 Windows 上的 UE 5.8 CLI Editor，能够在最小临时项目中加载的资产才适用。Unity 当前的原生资产支持集中在文本序列化溯源；Roblox 和 Defold 通过通用文本、资源和打包工具交付，原生评分继续使用各轨官方工具链。
- 原生工具、角色报告和 `diagnosis_and_repair.json` 中的检查是生成期证据。`reflection.attempts` 记录分支、各项检查是否匹配和是否恢复，`selected_revision` 指向实际归档候选，空值表示恢复到初始输入。`events.jsonl` 留有每次尝试的完整检查结果和路由事件。`usage.json` 记录预算、用量、共享读数次数、延后复核数和恢复次数。原版分数、缺测和基线差值由独立的评分与比较步骤记录。
- `agent_git.commit` 标识生成时的检出提交。`source_dirty` 表示参与哈希的源码相对于 Git 的状态；本地改动和无 Git 环境均应以 `agent_files` 的摘要追溯实际字节。正式实验建议从已提交版本运行并固定扩展和引擎版本。
- [测试入口](../lab/test_gameplay_harness.py)用本地模型响应验证结构化交接、受限写入和复修。[原生 Godot 测试](../lab/test_gameplay_godot.py)验证目标门恢复和邻门保留。[基准契约测试](../lab/test_gameplay_benchmarks.py)覆盖交付、实得零分、缺测及配对拒绝情形。
- [反思配对测试](../lab/test_gameplay_reflection.py)使用同一份故障输入与同一组冻结检查。线性与证据路由组分别接受脚本响应驱动，定位比较中的模型和引擎调用数，并核对最后落盘的候选与邻门回归读数。

在 WSL 的 Godot 4.5.1 门体配对中，两组得到相同的目标与回归读数，落盘的修复文件字节一致。线性组模型调用 8 次、原生重放 9 次，证据路由组模型调用 6 次、原生重放 3 次。模型响应来自受控脚本，调用差异用于验证编排开销。正式模型与跨基准的效果仍需配对实验。

## 6. 玩法证据图

### 从症状追到可编辑位置

证据图随工具读数增量建立。冻结检查可指向一次重放中的某个读数，读数再连向场景实例的状态、持久化声明和候选编辑位置。每条关系关联 `events.jsonl` 中的原始观测。图查询沿有类型的边在有限深度内回溯，给出小组候选和证据路径。原始代码片段和工具读数仍可复查。

- **Godot。** 重放记录动作、步骤和状态值。`trace_property` 把属性连到场景覆盖、模板和脚本声明。对已读 GDScript，索引能识别特定属性出现在简单的 `if` 条件中并直接守卫某个赋值的结构。这样的边提供审查位置，运行行为由重放判定。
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
- 插件可在 `modules.graph_extractors` 以工具名注册 `Extractor(kind, extract, runtime=False)`。回调接收 `(workspace, args, output, batch)`，用 `batch.node` 和 `batch.link` 录入事实，通过 `batch.depends_on` 登记依赖。原生观测记录同一候选内的路径、对象、属性、步号和值。使用 `runtime=True` 让写入后重新取得读数。 [适配实现](../lab/gameplay_agent/graph_sources.py)
- 实验以对象属性或蓝图引脚级责任点计算 Top‑1／Top‑3，并同时看原版修复分、回归保留率、输入 token 和端到端耗时。图构建与查询的开销计入生成时间。

三个受控的 Godot 门体故障分别以原生重放和属性溯源提供同一份可见证据，真实责任位置的排名依次为 1、1、2。另一个原生用例从图中取得恢复后的实例锚点，修复目标门且保住两条邻门回归。它们验证了定位和复修链路，跨题收益需要正式配对实验。 [证据图测试](../lab/test_gameplay_evidence_graph.py)
