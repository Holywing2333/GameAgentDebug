# 0.13.0 自主行为学习、规划与消融

在项目或评测入口启用 `--guided-repair --reflection-policy interaction-review`，同时配置有原生交互能力的适配器。命令行缺省策略仍是 `evidence`。内置 Godot 适配器支持本页的路线语法。UE 的图编辑和只读检查仍可用，本版未为 UE 增加同等的玩家路线执行器。没有合适的适配器时，运行回执中的启用列表为空。

新版本的[连续探索与证据复核](continuous-play.md)给出了目标提案、数值逆推、跨场景执行和统计解释。

## 从已读资源到可执行目标

1. 自动探测保留已读文件的路径集合，短摘录轮换时路径仍可用于查找场景。适配器对照可见场景清单和实例引用，排除各候选共有的依赖，必要时从已识别的组件查找承载它的场景。选择只决定先探测哪里。模型或开发者显式指定的重放不改道。
2. 当原生读数揭示启动差异时，调度器在当前调用限额内为独立探测、隔离试改及复测保留余量。手工提交的路线、对照片段和自主计划分别留痕。发现差异并不能直接确认缺陷。
3. 战略角色可收到下一次启动对应的 `goal_scope` 和 `goal_choices`。选择有公开条款依据的观测项与期望值。在规划前核对作用域、地址及已知类型。点号写法必须唯一对应到字段，无法对齐的建议记录拒绝原因。没有有效目标时仍可根据条款推断或继续探测。
4. 复盘时先查 `survey_scope` 和 `linked_scene_scope`，再按 `goal_binding`、`autonomous_plan`、`autonomous_observation` 检查从目标到实测的链路。离线统计中的 `scene_selections` 计算选择事件，`goal_bindings` 计算接受的提案，`targeted_plans` 计算带目标的计划，`inverse_subgoals` 计算实际产生的逆推子目标。四项均不能代替行为验收。

## 0.10.2 的时间对照

在一次自主试探中，按键结束时场景可能已经改变。此时原对象的状态可能无法读取。以下步骤使用现有原生调用额度，不增加角色调用上限。

1. 对末段持续至少两秒的输入或等待，控制器可从当前状态选择最多四个监测地址。优先保留阶段目标、进入前后较稳定的数值和已读赋值语句中的上游读数。只解析已声明的自动加载对象上的属性或字面量字典键，绝不执行源码表达式。
2. 有实测前缀的长按跨场景后，若尚未完成目标且仍有预算，可把末次长按换成等时等待。比较前缀的实际输入、进入读数、时钟频率和总帧数。在共同可测的时间范围内记录首次变化的差异，遇到缺测或切场时截断。单次对照只提示需要复查的因素。
3. 当世界模型预测执行该操作后会切场并失去局部变量，且等时对照发现了更早的差异时，规划器可在同一进入状态选择较短的输入，尝试在变化后复测。复测实际读数才可进入状态图。采样时机、预测值和监测摘要均不能代替公开验收条件。
4. 在 `exploration.json` 的 `autonomous.contrasts` 中查看对照是否匹配、首变读数以及建议的复测时长。`effects` 控制等时对照，`prediction` 控制以切场预测安排提前采样，`grounding` 控制上游地址线索。仍依赖 `planner`、`controller`、`skills` 和 `memory` 的配合。关闭其中一项后，应分别比较所选输入、监测地址和读数。

[计时测试](../lab/test_gameplay_temporal.py)检查输入、时间和读数不匹配的情形。[合成装置](../lab/test_gameplay_control_feedback.py)覆盖长按自然结束及提前切场两条流程。

## 0.10.1 的回放与证据交接

- 自动从实测值生成的非整数前提按很小的数值区间复测，半宽为绝对值与 1 中的较大者乘以 10⁻¹⁴，用于覆盖引擎 JSON 序列化误差。显式条件、战略目标和验收标准仍按原值比较。没有有效对齐读数时分别记录输入派发数与未测得事件。
- 二维趋近时，如果单步位移突然显著大于先前步幅，控制器会释放方向键并重新采样。实测到趋近结束、位置突变或场景变化后，可尝试方向控制以外的公开输入。在相同状态且观察到短按产生非位置变化后，可按公开时长尝试持续输入。`arrivals` 和 `extensions` 记录这些线索。位移突变本身不证明进入下一阶段，计时仍需独立起点。
- 历史对话保留近期工具结果，合并活动版本中同一文件的重复行，精简较旧的目录清单。行为关联中保留实际读到的赋值表达式。角色可看到与观测类型不兼容的目标。
- 原生回放保留脚本错误及位置。若同一输入在原工程上可执行、编辑后出现明确的项目脚本编译错误，支持回退的修复流程可撤销该候选，余量允许时重新修复。[错误回退测试](../lab/test_gameplay_candidate_errors.py)覆盖与运行超时、一般错误和缺测的区别。

[本地位移与交互测试](../lab/test_gameplay_control_feedback.py)使用合成装置，检验移动、操作切换和按实测结果延长输入。控制反馈依赖 `skills`、`controller` 和 `planner`。关闭 `memory` 仍保留同次运行的连续操作。

## 没有预设路线时如何行动

[五层协作](gameplay-agent-architecture.md)将战略、规划、控制、观测和推理分开。以下六个环节都在修改工程之前工作。它们只使用本次运行的公开要求、可见工程、已经读取的源码和实际回放。

1. **自主调度**　诊断和流程复核角色可用 [play_goals](../lab/gameplay_agent/strategy.py) 传入最多六个有公开行号的有序目标，例如 `[{"line":1,"observe":".:powered","expect":true},{"line":2,"observe":"Panel:level","expect":{"min":2}}]`。无需指定按键。复核可修订目标。缺少目标时，尝试从公开肯定句辨认唯一字段和值，否则探索尚未尝试的操作。角色提出的字段和期望均按假设处理。
2. **实测路径搜索**　[行为图](../lab/gameplay_agent/path_search.py)按工具、项目和启动场景隔离。边包含起止状态、动作、观测编号、分支频率与开销。每条边的权重为该操作的平均调度开销除以到达相应后继的频率。每次开销为 1 加按帧换算的计划秒数。优先搜索实测路径，保留代价和深度的不同组合。可把分次观测的片段接成候选路线。每次都从起点重新执行。仅凭相同的可见字段无法排除隐藏状态的差别。
3. **条件与效果归纳**　[对照学习](../lab/gameplay_agent/dynamics.py)比较同一操作在可见起点仅一项不同的情形。结果一次改变、一次实测未改变时，才提出可检验的前提。缺读不算反例，矛盾观测可撤销结论。规划器按目标、产生效果的操作及其前提向前追溯，再选择可以执行的操作。
4. **轻量级世界模型**　相似状态的后继按独立回放投票。同一条回放中反复读数共用一票。来自不同起点和不同回放的稳定数值增量可外推。模型记录候选操作的支持、分歧和累积置信度。在没有实测解时，规划器可沿有支持的预测展开，未知动作只放在探测末端。预测先于本次更新，模拟的状态不会写回实测图。
5. **长流程控制**　[操作库](../lab/gameplay_agent/skills.py)对照公开控制表、工程声明和实际动作表选取输入，共用前缀的缩写须唯一匹配，支持短按、长按、按公开时长等待或保持输入、二维趋近和成组重放。按下与释放跨越检查点时，不将中间按键单独归因。一次规划通常不超过七项操作，受引擎帧数、步骤、样本和总预算约束。控制器从头重放已确认的阶段，先为前提检查保留采样额度。条件不符则停止后续动作，实测偏离会触发重新选路。
6. **关联源码与行为**　[源码关联](../lab/gameplay_agent/behavior_links.py)在本轮有效的源码和属性归属记录中查找输入判断、简单布尔前提、写入位置与部分读取依赖。按当前可见的前提和实测变化调整操作优先级。复现和修复角色可追溯观测编号、文件与行号。同名推测、分支条件和赋值位置仍需独立核对。

[调度器](../lab/gameplay_agent/autonomy.py)在复现阶段第一次询问模型前工作，要求至少两个阶段回合和可用的场景、时钟与操作。诊断缺少明确场景时，可尝试公开主场景。首次复现和按需补充复现通常各至多三次自主回放。有目标且出现阶段进展或预测到可行路径时，动态预算允许各最多五次，仍受总额约束。场景调查另外计入原生调用，每次决策都先扣除需要保留的复测余量。该循环不新增模型调用。预算不足时可能没有自主回放。

当搜索只确定到一个未知操作、缺少源码提示且已有可复查的状态时，本地控制器可在同一启动中附带至多三个不同的备选短按。每次都单独采样，仅在所监测的状态仍与起点相符时试下一个操作。一旦读数改变或缺失，后续按键被截停。记录中 `actions` 是计划，`executed` 是实测完成的操作，二者可以不同。切换状态后可重新尝试先前无效的按键。可见字段相同仍可能存在隐藏状态差异。

写入前封存本轮探索记录。即使全部子目标都已达到，复现角色仍须按公开依据另行绑定实测检查。候选工程上必须重新取得读数。参见[三步合成装置和独立结果检查](../lab/test_gameplay_autonomous_native.py)及[无预设目标的对照](../lab/test_gameplay_autonomy.py)。

## 角色主动提交路线时如何执行

复现角色从公开要求和本轮看到的工程内容提出目标、前提和候选动作。可以继续提交普通 `steps`。也可以在复现阶段单独提交 `route`，由本地控制器编译成实际的 `steps`。下面假设公开第 1 行要求“进入活动状态后持续 36 秒，信标应点亮”。字段名、动作和时限均取自合成测试工程。

~~~json
{
  "tool": "godot_replay",
  "args": {
    "scene": "res://station.tscn",
    "route": {
      "line": 1,
      "goal": "light",
      "milestones": {
        "light": {
          "requires": ["enter"], "observe": "beacon", "expect": true,
          "options": [[{"wait": "interval"}]]
        },
        "enter": {
          "requires": ["arm"], "observe": "active", "expect": true,
          "try": ["ring", "link"], "frames": 4
        },
        "arm": {"observe": "armed", "expect": true, "try": ["set"], "frames": 2}
      }
    }
  }
}
~~~

1. [依赖规划](../lab/gameplay_agent/route_plan.py)从 `goal` 逆向查找可达的前提，按依赖顺序生成操作。每个目标可有多个前提，列出的前提都需要按顺序取得实测证据。分支的不同动作写在各自的 `options` 中。循环和缺失依赖会在执行前报错。每次最多 10 个目标，每个目标最多 6 个备选方案，每个方案 1 至 16 个控制步骤，仍受原生总步数和帧数限制。
2. [转移记录](../lab/gameplay_agent/transition_memory.py)只使用本次求解的修改前回放。校准、脚本调用、未经核对的输入和其他项目均不能提供可复用路线。每个前缀来自同一次执行，从启动开始，到实际样本为止。优先取前提满足数更多、重复更稳定、物理步数更少的前缀。稳定度等于产生相同轨迹的次数除以该前缀尝试次数加一，重复失败也可以很稳定。
3. [本地控制](../lab/gameplay_agent/route_control.py)从初始场景重放，逐个核验前提。`try` 列出可替换的单键，`try: "public"` 按公开控制表与工程声明的交集选取最多六个键。复杂操作用 `options`，可包含按下、释放、组合输入、条件等待和方向控制。首个里程碑前需要实际按键和物理推进。重复尝试时优先选择相同前缀下未试过的操作。
4. [原生执行器](../lab/gameplay_agent/godot_probe.gd)在每个非末端目标的标量观测后检查 `proceed_if`。前提不满足时保留原始读数，后继动作不执行，跳过的样本保留索引并返回错误。若无法读到前提，先检查观测地址。若读到了相反结果且有备选动作，控制器可重试。一次路线请求至多启动三次原生回放，每次都计入原有额度，并预留检查开销。没有额外的模型轮次。
5. [语义核查](../lab/gameplay_agent/semantic_review.py)比对同一条款的独立结果、动作摘要和场景实例。复现角色仍需另行绑定实测检查。触发条件达成、目标读数不符合要求、相同输入下恢复、相同策略下更换了输入，分别记录。来源图中的声明和同名赋值只是排查线索。缺少可信行为检查时保留诊断结论。
6. [角色交接](../lab/gameplay_agent/exploration.py)在同一方案内看实测进度，跨方案再看公开信号、时域、重复性和预测偏差。后续角色得到观测编号、最早未达目标和核查建议。修复前的记录不能充当修改后的读数。候选或回退后的复核沿用现有实时证据图与文件版本控制。

`"interval"` 仅在有前序目标、公开行给出持续时长下限且项目时钟可用时换算名义帧数。暂停、提前结束和时间缩放仍可能使实测时间不足。条件目标只记录采样时刻是否成立，证明状态连续维持还需要相应的独立观测。多次回放的时长不能相加。

## 二维趋近的适用范围

内置 Godot 操作库把[二维趋近](../lab/gameplay_agent/approach.py)作为可选操作，与其他动作一起规划。缺少操作库但支持原有趋近回调的适配器，仍可在首次复现遇阻且没有路线请求时，用规划器和控制器共同发起一次恢复探测。两条路径都要为候选复测预留原生调用。

1. 查找公开控制说明与工程声明、运行时动作表都包含的同前缀四向键。公开说明可以含普通文本或行内代码。用同一工程、同一启动场景下的一次单键实测位移筛选角色。存在多个同向移动对象、场景已切换或没有实测位移时跳过该观测。
2. 在公开文本中查找移动动词及目的地词，与可见地标的节点名匹配。先看条款和词的位置，再看初始距离。当前实现依赖英语移动短语、方向后缀和可识别节点名。只能尝试直线接近，命名不匹配、遮挡、绕行或复杂交互可能使其失效。
3. 从头启动，通过输入映射和方向反馈移动。`@steer_gap` 记录本次方向控制期间两轴绝对距离中较大者的最小值。`after_steering` 提供回放末尾可读取的场景对象与属性。场景变化和几何距离只能提出下一次测量，不能证明已经触发机制、启动计时或修复缺陷。复现角色仍须提交从启动开始的真实行为检查。

旧回调路径中的 `approach_proposed`、`approach_deferred`、`approach_unmeasured` 与 `approach_observed` 区分提议、暂缓、未测到和已观测。`diagnostic_approaches` 只数有路线观测的自动探测，计入 `observed_routes`，不计入 `proposed_routes_reached`。操作库路径另查 `autonomous_plan` 中的 `approach:` 动作。关闭探索交接仍允许复现角色看到自己的探测结果。

重放可复用前缀时，同一物理时刻的成组读数按样本槽位匹配，原字段顺序不表示因果先后。保留原分组，再在后续输入之前按计划逐项重读。控制器开启时，任何一项复测不符都会截停后继动作。旧读数不能替代重读。超出执行上限时回到不复用前缀的路线。

## 学习和判定边界

[条件预测模型](../lab/gameplay_agent/transition_model.py)在同一版本内以先前观测状态和请求步骤为条件，统计后继状态频率。先对整次新回放做预测，再更新计数。设之前有 n 条可比记录，当前后继状态的历史频率为 p，偏差为 1 − p。将它相对前一次可比偏差的正增量乘以 n/(n+1)，取整次最大值作为探索排序的辅助项。首次遇到的条件没有预测分。项目中常见的错误行为也可能很好预测，预测分不进入验收。

当实际控制名难以转写时，可在 `basis` 中将 `action` 换成当前观测的 `action_id`。它取自该观测的 `action_choices`。显式索引会被转换为实测动作原名，仍会核对采样时间和公开依据。系统不猜测缺失的动作，也不把路径条件自动升为验收检查。

## 如何做单项消融

在完全相同的运行命令后追加 `--without-exploration 名称`，可重复传入。完整配置不追加选项。实际启用列表以 `experiment.json` 为准。

| 名称 | 关闭后的行为 |
|---|---|
| `memory` | 关闭实测转移图与显式路线的图搜索。自主控制仍可按当前任务的已测前缀重新执行，仍可学习局部条件及预测。 |
| `planner` | 自主调度限于单步，不逆推依赖或使用已达前缀。显式路线由复现角色给出线性目标序列。 |
| `controller` | 单次执行所选前缀和首选后续操作，不在规划的里程碑截停或自动换方案。原有步骤内的 when、until 仍有效。 |
| `prediction` | 不学习原有条件频率或按偏差排序。关闭自主模块的后继预测和多步推演，条件对照可独立启用。 |
| `semantics` | 关闭新增的交叉核查和归因，保留原有行为依据与开发者检查。 |
| `handoff` | 关闭新增的跨角色探索摘要、优先回放选择和动作编号。检查自带的语义结果由 semantics 控制。 |
| `autonomy` | 关闭自主调度，保留角色请求的普通步骤和显式路线。 |
| `search` | 仍可记录实测边，但不沿实测边搜索。已达阶段的前缀和预测仍可独立使用。 |
| `effects` | 不做条件对照和产生目标效果的操作归纳。仍可计算相似状态预测。 |
| `skills` | 自主操作仅保留短按。普通回放工具的原有能力不变。 |
| `grounding` | 不用源码判断和写入位置调整自主选路，也不生成相应行为关联。既有证据索引仍可用。 |
| `scene_scope` | 关闭基于资源引用的场景选择及关联的差异探测预算预留。保留基础场景发现和显式重放。 |
| `goal_binding` | 关闭场景字段目录交接和类型绑定。仍核对公开条款引用与基本目标格式。 |
| `affordances` | 沿用至多 16 个原有公开控制名，关闭缩写展开和位移测点切换。 |
| `inverse` | 关闭自主规划的条件逆推和数值前驱推导。保留正向预测与显式路线。 |
| `continuity` | 不按阶段操作提案自动串接输入。原生回放工具仍可使用。 |
| `adaptive_budget` | 关闭根据探索进展追加试探及动态预留。也不在有独立试改依据时降低未达目标的自选输入复测优先级。冻结检查始终保留。 |
| `contrast_budget` | 关闭按可比场景估算原生测量和隔离试改成本。保留普通场景余量和已知检查用量。 |
| `relative_goals` | 不从公开规则中的计数方向和实测初值推导待测目标。 |
| `actionability` | 不把启动调查中的配置值与可由输入改变的目标分开筛选。实际变化仍须重新测量。 |
| `goal_recovery` | 不前置观测目录，也不跨诊断报告重试保留目标。 |
| `milestones` | 不自动展开重复结局、探索性测点或条件链。普通逆推与角色提案仍可用。 |
| `history` | 不锁定进行中的启动范围，也不要求初始读数与首个阶段形成对照。重复事件仍须有离开证据。 |
| `sequences` | 不在首个操作的效果得到确认后续接由公开按键说明推导的操作。显式 `via` 不变。 |
| `duration` | 不从两种实测时长估算分段长按。显式输入仍可执行。 |
| `paired_replay` | 不优先交接自主阶段见证，也不为首次无绑定目标的候选另留一次复测。冻结检查的预算不变。 |
| `public_goals` | 停用依据操作说明、触发条件和现场字段提出的局部实验。保留角色显式目标及原有终局推导。 |
| `prefix_replay` | 停用自主任务的跨次实测前缀复用。同一次启动仍可执行多个经核验的阶段。 |
| `early_probe` | 停用首次诊断前的自主输入，保留目标选项和后续复现。 |
| `all` | 关闭以上二十九项。仍运行当前代码，历史版本的精确复现应使用原提交。 |

`--no-evidence-graph` 另外关闭共享证据索引并联动关闭 `memory` 和 `grounding`。关闭自主调度后，依赖该调度的组件也就没有触发机会。单独比较角色组织时，保持同样的开关、工具及总预算，另用 `--single`。

### 分开检查记忆和连续控制

0.13.0 将同次连续操作与实测转移图拆开。[选择开关](../lab/gameplay_agent/exploration.py)后，检查[自主决策](../lab/gameplay_agent/autonomy.py)中的前缀、控制和阶段操作。下表比较相同初始状态下的首个编译输入。两个装置的名称和指定时长均不同。检查只生成计划，不请求模型或启动引擎。

| 条件 | 指定 465 帧 | 指定 1,920 帧 |
| --- | --- | --- |
| 完整或只关闭源码关联 | 465 | 1,920 |
| 只关闭状态记忆 | 465 | 1,920 |
| 只关闭连续控制 | 10 | 10 |
| 0.13.0 无图配置 | 465 | 1,920 |
| 在无图配置上再关闭前缀重放 | 465 | 1,920 |

可在仓库根目录运行下列本地 Python 代码。该例检验候选操作是否进入首个计划，不评价操作执行后的结果。

~~~python
from dataclasses import replace
import sys
sys.path.insert(0, "lab")
from gameplay_agent import autonomy, behavior, exploration, skills


def first_press(flags, names, frames):
    launch = dict(project="example", scene="res://meter.tscn")
    book = skills.SkillBook("observe", launch, names, 60, [".:cycles"], compound=True)
    book.launch_samples[".:cycles"] = 0
    rules = behavior.Contract.extract("Cycles must increase.\n# Controls\n" + " ".join(names))
    goal = dict(observe=".:cycles", line=1, expect=dict(min=frames, max=frames + 40),
                via=[dict(input=[names[-1]], frames=frames)])
    actor = autonomy.AutonomousPlay(flags, rules, None, book, [goal], lambda *args, **kw: None)
    plan, trial = actor.decide()
    assert plan["target"] == {".:cycles": goal["expect"]}
    return next(step["frames"] for step in trial.spec["args"]["steps"] if "input" in step)


full = exploration.Features.select()
off = exploration.Features.select(evidence_graph=False)
variants = [full, replace(full, grounding=False), replace(full, memory=False),
            replace(full, continuity=False), off, replace(off, prefix_replay=False)]
for names, frames in [(["paint", "blend", "mix"], 465), (["add", "store", "deliver"], 1920)]:
    assert [first_press(v, names, frames) for v in variants] == [frames, frames, frames, 10, frames, frames]
~~~

### 如何判断逆推是否影响决策

`goal_binding.accepted` 记录角色提案，`effective` 另列实际任务和来源。核对 `autonomous_plan` 的候选和 `autonomous_observation` 的实测结果。摘要的 `inverse_choices` 统计实际派发的逆推候选，`inverse_matches` 要求满足前提且目标由不满足转为满足。`control_contrasts` 单列已知按键无效后的替代输入。仅凭候选出现无法证明决策改变。对同一启动记录、目标和预算单独关闭 `inverse`，比较实际按键、次序、帧数与读数。

### 生成和核对配置

[离线对照工具](../lab/exploration_ablation.py)不调用模型、原生引擎或裁判。直接运行可打印三十一种配置的参数，含完整组、二十九个单项关闭组和全关组。传入同一任务同一轮的运行目录可核对支持自主调度的适配器、输入、代码摘要、模型、工具和预算，报告缺失组。支持成组的 `--dry-run` 回执。正式运行和预检分开输入。

~~~sh
python -B lab/exploration_ablation.py
python -B lab/exploration_ablation.py path/to/full path/to/without_memory
python -B -m unittest discover -s lab -p 'test_gameplay_exploration.py'
~~~

对照时先查 `autonomous_attempts`、`autonomous_steps`、`multi_step_plans` 和 `mixed_trace_plans`，另查 `conditional_probes` 和 `stopped_probes` 核对条件探测。再核对 `learned_guards`、`linked_effects`、`forecast_plans` 与 `forecast_support`。关联记录含字段缺失、未变和改变三类，预测支持只表示存在可比读数。`exploration.json` 中的 `autonomous` 保存最后一个启动范围，`other_launches` 保存其余范围。日志中的 `autonomous_plan` 与 `autonomous_observation` 分别表示规划及实际测量。

`events.jsonl` 保留实际原生调用、分支和检查事件。`exploration.json` 含前缀、计划、预测、检查及运行摘要，可能含私有工程信息。对照时检查 `prior_predictions`、`reused_prefixes`、`local_retries` 等实际触发量。启用模块但没有适用机会时，不能据此判断模块无效。按任务报告达到前提的比例、首次有效违约的成本、修复与回归、总耗时及用量。规划终点由智能体提出，只有独立评分才能给出正式修复成绩。
