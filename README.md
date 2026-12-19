# GameAgentDebug

**从失败玩法追到可编辑的脚本、场景属性和蓝图连线。**

给出游戏工程和复现描述，GameAgentDebug 在工程副本里完成定位、修复与复核。它会比较修复前后的目标行为与邻近玩法，并交付候选工程、实际文件变更和可追溯的证据。适用于交互失效、状态异常、实例覆盖错误和事件接线错误等缺陷。

[快速开始](#快速开始) · [使用指南](docs/project-guide.md) · [架构与流程](docs/gameplay-agent-architecture.md) · [知识图谱消融](docs/four-arm-study.md)

**0.14.0** 在诊断前安排独立的战略角色。角色根据当前读数提出[可验证的中间目标](docs/continuous-play.md)，再由规划器选择能产生所需变化的输入。遇到连续场景，可用普通玩家输入在一个引擎进程内执行、观察和改选操作。连续控制、图记忆、练习归纳与资源补充均可[独立消融](docs/exploration.md)。运行时启用 `--guided-repair --reflection-policy interaction-review`。

本版做了本地回放、少量模型提案和原生引擎验证。长流程复现使用一段未完成目标的本地练习输入。无练习起步的可靠性仍待验证。[六项开发任务的四组正式结果](docs/four-arm-study.md)属于 0.12.4，完整框架当时通过 27/30 次。该成绩不能说明 0.14.0 的修复率。

## 快速开始

需要 Python **3.11 或更新版本**。从干净克隆运行自带门体工程的预检。预检只准备候选副本和运行凭据，无需密钥或引擎。

~~~sh
git clone --branch codex/trajectory-guided-repair https://github.com/Holywing2333/GameAgentDebug.git
cd GameAgentDebug
python -B gameagentdebug.py --source lab/door/godot --task-prompt lab/door/godot/README.md --dry-run
~~~

处理自己的缺陷时，传入工程根目录和写有复现步骤、预期行为及回归要求的文本。运行末尾打印候选位置。

~~~sh
python -B gameagentdebug.py --source "/path/to/game" --task-prompt "/path/to/bug.md" --out "/path/to/new-repair-run"
~~~

默认使用 DeepSeek，从 `DEEPSEEK_API_KEY` 或终端隐藏提示读取密钥。Qwen、GPT 和兼容网关沿用同一入口。已有可重复检查时，可用 `--checks` 固定开发者自己的目标与回归判据。 [模型、引擎与检查配置](docs/project-guide.md)

## 多智能体架构

![半中心化多智能体协作框架示意图](docs/figures/agent-roles.svg)

开发人员提交工程和复现要求。调度模块分配预算、核验工具权限并选择候选版本。诊断、修复和复核智能体根据各自收到的观测决定下一项操作，通过共享证据图交接结果。图中的工具连线表示请求和返回信息，写入前仍须经过调度模块校验。

<details>
<summary>查看角色、复修控制和适配器的实现关系</summary>

~~~mermaid
%%{init: {"flowchart": {"nodeSpacing": 20, "rankSpacing": 26}}}%%
flowchart TB
    INPUT["游戏工程 · 复现描述 · 可选检查"]
    subgraph HARNESS["外层 Harness · 候选、权限与共享预算"]
        direction TB
        subgraph TEAM["角色协作"]
            direction LR
            DIAG["定位 Agent<br/>只读"] -->|假设与检查| PLAY["复现 Agent<br/>适配器可用时"]
            PLAY -->|实测前提和故障| FIX["修复 Agent<br/>候选写入"]
            FIX -->|按需交接候选与读数| REVIEW["复核 Agent<br/>只读"]
        end
        MEMORY["共享证据图<br/>冻结检查与版本"]
        PLAY <-->|规划与重放| ROUTES["状态转移图与本地控制器<br/>预测偏差仅用于探索"]
        ROUTES -->|动作与实测状态| MEMORY
        ROUTER["反思控制<br/>复修子目标与回退"]
        subgraph ADAPTERS["可替换适配"]
            direction LR
            TOOLS["工程与引擎工具"]
            MODELS["模型 API<br/>Qwen · DeepSeek · GPT"]
        end
        TEAM <-->|观测与编辑凭据| MEMORY
        MEMORY --> ROUTER
        TEAM <-->|调用| ADAPTERS
    end
    INPUT --> HARNESS
    HARNESS --> RESULT["候选工程 · 实际变更 · 复测证据"]

    classDef neutral fill:#eef2f6,stroke:#8d9db0,color:#25364b
    classDef roles fill:#e7f1ff,stroke:#6186b7,color:#193255
    classDef knowledge fill:#e4f2ee,stroke:#558e80,color:#153d35
    class INPUT,RESULT,TOOLS,MODELS neutral
    class DIAG,PLAY,FIX,REVIEW roles
    class MEMORY,ROUTER,ROUTES knowledge
    style HARNESS fill:#f7fafc,stroke:#9bacc0,color:#25364b
    style TEAM fill:#f1f6fb,stroke:#b7c5d6,color:#25364b
    style ADAPTERS fill:#f4f7fa,stroke:#b7c5d6,color:#25364b
~~~

</details>

[查看从复现、复测到复修与回退的完整流程](docs/gameplay-agent-architecture.md#修复流程)

## 如何比较修复效果

对同一故障工程比较四种配置。A 为完整多智能体，B 保留同一套工程工具，由单智能体连续处理各阶段，C 在 A 的基础上关闭共享证据图，D 仅调用一次模型接口。对照同时涉及上下文管理、交接与编辑提示。场景和组件修改可由框架提出，经模型参与判断后在副本中试验。各组结果须按实际运行版本解释。

每个环境各组重复五次。以独立评价的修复成功率（RSR）为主要指标。另对 A、B、C 统计平均修复回合数（AE）和每回合平均执行步数（AS）。以下命令只输出排期，无需密钥或引擎。

~~~sh
python -B lab/gameplay_ablation.py --study four --plan
~~~

[四组方案及核验方法](docs/four-arm-study.md) · [四组配置](lab/four_arm.json) · [旧版三组方案](docs/three-arm-study.md) · [重放与隔离试改流程图](docs/figures/trial-replay.svg)

## 核心机制

- **按区分力选择探针。** 先记录各个假设对同一探针的不同预测，优先执行能区分最多候选原因对的探针。相同的玩法症状可以继续追到脚本条件、共享资源或局部实例。
- **让读数指向持久化编辑位置。** 证据图连接运行状态、场景对象、属性声明及原生引脚。查询只展开局部路径，每个候选都能追溯到原始读取。
- **用对齐重放验证一个声明。** 同场景、同一动作阶段和可比采样点的读数才进入差分。Agent 可先在隔离副本中试改一个声明，只有目标恢复且同相位的邻近玩法保留时，才把该资产写入正式候选。
- **用冻结检查保护正常玩法。** 引导式交互复核区分可信要求和诊断猜测。可信项退化且写入可撤销时，恢复文件和证据图。未经核实的读数变化交给复核者。
- **把长上下文变成按需检索。** 同一候选的多个检查可共享一次重放。重复回放参数用引用交接，旧工具输出保留简短摘录与证据编号。

## 引擎工具覆盖

- **Godot** 支持文本场景与脚本溯源、实例和模板属性编辑，以及在隔离环境中的原生玩法重放。
- **Unity** 支持文本序列化资产、Prefab 覆盖及 GUID／fileID 溯源。可接入项目自己的运行时探针。
- **Unreal Engine** 支持 C++ 与配置文件工具，以及 UE 5.8 上的 Blueprint 图读取、引脚重连和重开核验。可信的已构建工程可以用 `--ue-replay` 启用 PIE 重放与关卡实例属性试改。
- **其他引擎** 可使用通用源码与资源工具，并通过同一插件接口补充原生观测或编辑器能力。

## 看懂一次修复

`experiment.json` 记录候选位置、可复现输入和验证摘要，`changes.json` 给出按实际文件字节核对的变更。使用 `diagnosis_and_repair.json` 和 `evidence_graph.json` 可以追查为何修改这一处、哪些回归已复测、哪个候选被保留。启用探索时，`exploration.json` 记录修改前的状态转移、规划尝试和各阶段的语义核查。源工程保留原样。

维护和扩展见 [插件接口与验证](docs/gameplay-agent-architecture.md#4-插件接口)。独立评分与配对对照见 [评测适配手册](lab/三基准分段实验运行手册.md#7-自研多智能体-agent-的接入与消融)。
