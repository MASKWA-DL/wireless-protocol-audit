# 无线网络协议实现审计与闭环修复

输入自己的 Python 或 C/C++ 源码、RFC 纯文本文件、协议名称和要核查的章节。索引 Agent 选择片段，检测 Agent 指出条款与行号，修复 Agent 只提出候选补丁。独立的修后审核 Agent 复查修改，给出置信度及人工复核事项。

项目使用 Python 3.10 及以上版本。下列命令在仓库根目录执行。使用 `--output <工作区>` 时请放在子命令之前，后续命令使用同一工作区。默认输出到 `results/project`。

## 双层经验库与规则库

### 经验管理智能体

新生成的修复候选在独立测试通过并获准入库后，自动调用 [ExperienceManager](protocol_audit/experience_manager.py)。需要人工复核的候选须等审核人批准。待审、人工拒绝、核验失败和证据不足都不生成正式经验。

1. `generate_experience` 结合当次引文、修改理由、两版实测值和正常对照，生成一条经验、验证方法和适用限制。修复智能体不再提前草拟经验。
2. 同一范围和测试目标下，首次集齐三个不同来源的已准入经验时，`extract_experience_rule` 阅读这三条经验和观测，提出整数条件及理由，或主动暂缓。该请求不提供独立判据的运算符、阈值字段或第四个来源。
3. 程序核对模型条件与独立判据、回放历史证据并检查留出来源。生效后才允许检索。模型没有批准入库、改分或直接激活规则的权限。

上述调用沿用模型环境变量，会向已配置的服务发送相关引文、测量值和摘要，可能产生费用。每个新案例通常调用一次生成工具，每个满足条件的目标另调用一次归纳工具。调用记录、经验和提案保存在本次目录的 `experience_agent_report.json`。模型不可用时保留核验归档，未生成的经验不占常驻名额。修复配置后对相应案例运行 `learn` 即可重试。已生成的经验和已确认的提案会复用。

```powershell
python -m protocol_audit memory lessons
python -m protocol_audit memory rules
python -m protocol_audit learn --run '<已获准入库的运行目录>'
python -m tools.memory_demo --agent
```

### 离线对照

在项目根目录运行 `python -m tools.memory_demo`，可离线查看规则从候选到生效、角色评分分开更新和容量置换实验。脚本在独立的 `results/drem-*/` 下生成 `report.md`、`report.json` 和 SQLite 演示库。详见[经验库实现与实验说明](docs/DREM.md)。

```powershell
python -m protocol_audit memory stats
python -m protocol_audit memory configure --experiences 100 --rules 20
python -m protocol_audit memory rules
python -m protocol_audit memory roles
python -m protocol_audit memory events
```

## 离线演示经验入库

在包含 `protocol_audit` 的目录运行 `python -m tools.evidence_demo`。演示使用虚构条款“结果必须为正”、两个整数和模拟的审计报告，无需联网、编译器或模型。三次试验的原值均为 0，对照值保持 42。候选值 3 缺少独立判据，候选值 −1 未通过断言，候选值 7 通过核验但只获得 70 分，进入人工审核队列。批准前正式经验为 0 条。每次演示使用独立的 `results/evidence-demo-*/`，最后一行打印查询该队列的命令。

## 克隆后使用

建议在项目虚拟环境中安装 Tree-sitter 和三种语言的语法包。以下命令适用于 Windows PowerShell，已有虚拟环境时可直接在其中执行安装命令。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

仓库包含源码、测试、lwIP 的 `dhcp.c` 和 RFC 2131。可先运行 `python -m unittest discover -s tests -v`，再使用下文的 `index` 命令。未准备外部材料时，依赖样本的测试会跳过。

六协议检查和 C 编译使用独立的样本目录。请在仓库的同级目录准备以下文件，或使用 `check --samples`、`lwip-test --archive` 指定对应位置。规则表记录了各文件的 SHA-256，源码归档须与所列版本及指纹一致。

```text
RFCAudit 论文样本/
  02-RFC规范/
    rfc2080.txt  rfc2131.txt  rfc2236.txt  rfc2332.txt  rfc5880.txt  rfc8966.txt
  03-开源实现参考/
    FRRouting-frr-10.7.1.zip
    lwIP-master.zip
```

材料来源包括 [RFC Editor](https://www.rfc-editor.org/)、[FRRouting 10.7.1](https://github.com/FRRouting/frr/releases/tag/frr-10.7.1)、[lwIP 对应提交](https://github.com/lwip-tcpip/lwip/tree/777e6d40d510a3de4357a268532f6b5bcc039037) 和 [公开案例清单](https://github.com/zmw12306/RFCAudit/blob/main/BugList.pdf)。模型配置、编译器、运行结果和 SQLite 经验库均由本地环境提供。

## 六种协议的批量检查

在项目目录执行下列命令。第一条只读取本地材料，第二条还会编译并执行两套 lwIP 离线测试，第三条只处理指定协议。

```powershell
python -m protocol_audit check
python -m protocol_audit check --runtime
python -m protocol_audit check --protocol BFD
```

程序从 [规则与案例编号表](protocol_audit/protocols.json) 读取规则，核对六份 RFC、两个固定版本的源码归档及其指纹。材料默认位于上一级的 `RFCAudit 论文样本`，可用 `--samples` 另行指定。每次运行保存在 `results/project/benchmarks/run-*/`。运行后查看输出目录中的 `report.md`。

| 协议 | RFC | 公开编号 | 本地检查 |
| --- | --- | --- | --- |
| Babel | 8966 | 1–10 | 端口、Hello 和 Update 类型 |
| BFD | 5880 | 11–24 | 版本与 Init、Up 状态编码 |
| RIPng | 2080 | 25–26 | 端口、请求和响应类型 |
| NHRP | 2332 | 27–36 | 版本、解析请求和响应类型 |
| DHCPv4 | 2131 | 37–40 | 操作码、端口，另有 15 项 ACK 计时检查 |
| IGMP | 2236 | 41–47 | 消息类型，另有两个接口的初始成员状态检查与 8 项运行检查 |

**检查范围**。19 项常量检查只识别头文件中唯一的整数字面量声明，不展开宏表达式或推断条件编译结果。引文、声明行号、预期值、实测值及指纹保存在 `report.json`。要核对本地源码树，在单个协议后加 `--checkout '<实现仓库根目录>'`，此模式不会执行源码。FRRouting 四个协议目前未接入本机拓扑测试。

**导入外部测试**。各项目可把已有测试结果导出为 JUnit XML。使用 `--suite` 统计各协议的通过、跳过和失败数。可以在同一命令中重复该参数。

```powershell
python -m protocol_audit check --suite 'BFD=./bfd.xml' --suite 'Babel=./babel.xml'
```

### 按公开案例比较两版报告

每个输出目录都有一份 `case_map.json`，已填写公开编号与协议。可取其中部分记录或使用整份文件。测试方确认某项测试与指定案例的对应关系后，在映射中填写以下信息。

| 字段 | 取值 |
| --- | --- |
| `id`、`protocol` | 固定的公开编号和所属协议，不能跨协议重复计数 |
| `baseline_junit` | 原版报告路径，按映射文件所在目录解析相对路径 |
| `candidate_junit` | 候选版报告路径。只有原版证据时保留 `null` |
| `targets` | 该案例对应的测试 ID 字符串数组，ID 格式为 `classname::name`，无类名时使用 `name` |

```powershell
python -m protocol_audit check --evidence '.\case_map.json'
python -m protocol_audit check --protocol IGMP --evidence '.\case_map.json' --require-coverage
```

未关联用例时保留两个 `null` 和空数组。相同原版报告中的一个目标不能重复记到多个案例。每个目标均须从原版失败变成候选通过，且整套报告必须满足下文的对照标准。常量一致、普通测试通过、只有原版结果、缺失或跳过均不计入双报告通过数。

`check` 只统计证据。外部 JUnit 不能独立证明源码版本、测试执行过程或案例归属，只有 `verify` 另行核对修改前后文件和审计证据后才会写入经验库。默认允许证据尚未齐全，返回 `coverage_incomplete`。开启 `--require-coverage` 后，选定范围内任一案例未通过报告比对，进程就会非零退出。

## 1. 检查输入与运行基线

```powershell
python -m protocol_audit index --source '.\inputs\lwip\dhcp.c' --rfc '.\inputs\rfc\rfc2131.txt' --section 4.4.5 --protocol DHCPv4
python -m protocol_audit lwip-test
python -m protocol_audit lwip-test --protocol IGMP
```

`index` 读取 UTF-8 源码与 RFC，生成 `source_index.json` 和 `submission.json`。`lwip-test` 直接编译原版 C 代码，两个命令均不调用模型。每次基线写入独立的 `lwip-tests/ack-*/` 或 `lwip-tests/membership-*/`，包含 `build_report.json`、`compiler.log`、`baseline.log` 和 `baseline.xml`。

### 源码如何分段

`index` 和 `review` 共用 Tree-sitter 具体语法树（CST）切分 Python、C 和 C++ 源码。函数、类、结构体及模板优先完整保留，紧邻的文档注释和 Python 装饰器随定义一起保留。全局声明等其余代码也会进入索引。Python 的 AST 继续提供函数名和调用信息。

每个片段最多 14,000 个字符。超出时优先沿语句和代码块边界分段，找不到合适边界时才按行分段。单行本身超过上限时会提示文件和行号。源码不会被重新格式化。

在 `source_index.json` 中查看每个文件的 `language`、`segmentation` 和 `segments`。片段以原文件顺序保存，`start` 和 `end` 都是从 1 开始的原文行号，包含结束行。

| segmentation | 含义 |
|---|---|
| `cst` | 使用完整语法树 |
| `cst_partial` | 语法树含解析错误，例如 C 宏未展开，仍使用可识别的边界 |
| `lines` | 解析器不可用或无法生成可用的树，回退到原来的 76 行窗口、60 行步长，并记录 `fallback_reason` |

- 默认从 本地 `lwIP-master.zip` 读取头文件和 10 个配套 C 文件，锁定提交 `777e6d40d510a3de4357a268532f6b5bcc039037`。可以用 `--archive` 指定同一 ZIP 的其他位置。程序检查 ZIP 的 SHA-256，并将项目内 `dhcp.c` 与归档原文逐字节比较。测试其他受信任的本地版本时，用 `--source <dhcp.c 路径>` 明确选择。
- 测试调用真实 `dhcp_handle_ack`，从已解码选项检查 1、8、24 小时租期的默认和显式 T1、T2，以及租期本身。共 15 项，未接入网络。每个测试 ID 为 `DhcpAck.<租期>::<字段>`。默认值依据 [RFC 2131 第 4.4.5 节](https://www.rfc-editor.org/rfc/rfc2131.html#section-4.4.5)。
- 编译时可用系统 `cc`、Clang、GCC 或 Zig，也可用下面的命令安装项目本地编译器。首次编译需要生成运行库缓存。

```powershell
python -m pip install --no-deps --target .\results\toolchain ziglang==0.13.0
```

## 2. 模型审计和候选修复

模型服务需支持 [Chat Completions 的函数工具调用](https://developers.openai.com/api/docs/guides/function-calling)。本机回环服务允许 HTTP 和空密钥，远程服务需 HTTPS 及密钥。地址可用 API 根地址或完整的 `/chat/completions` 端点。通过环境变量配置服务及凭证。

```powershell
$env:OPENAI_BASE_URL = 'https://api.openai.com/v1'
$env:OPENAI_MODEL = '填写服务商提供的模型ID'
$env:OPENAI_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'API Key' -AsSecureString)).Password
```

运行审计。程序会将指定的小节和选中的源码片段发给配置的模型服务。检测请求还会附带一段根据同范围历史缺陷整理的审计线索摘要；生成摘要时只使用已经准入的案例，并排除本次提交的源文件。修复请求可附带同一适用范围的经验摘要、已生效规则、上次补丁与失败断言。每次成功生成候选会多发一次修后审核请求，只包含本次补丁、修改前后的同文件上下文（每版约 14,000 字符以内）、修改位置、协议名和 RFC 条款。小文件可能完整发送。

```powershell
python -m protocol_audit review --source '.\inputs\lwip\dhcp.c' --rfc '.\inputs\rfc\rfc2131.txt' --section 4.4.5 --protocol DHCPv4
```

每次运行写入 `results/project/reviews/` 下的独立目录。默认审阅 3 个相关源码片段，可用 `--windows` 调整。审计报告记录已审阅和索引的片段数量，结论对应审阅到的范围。

- `audit_report.json` 记录引用的 RFC 语句、文件、行号和模型判断。`detection_memory` 保存交给检测阶段的历史缺陷线索摘要，`detection_history` 保存生成摘要所用的历史缺陷记录。无法对齐原文或源码位置的发现标成证据不足。
- `repair_report.json` 记录候选方案、修后审核分数、匹配到的经验与规则及实际采用情况。有可局部修改的发现时，输出 `candidate.patch` 和 `candidate/` 下的候选文件，状态为 `pending_verification`。
- `agent_trace.json` 记录选段、检测、修复和修后审核调用。获准入库后，经验管理调用单独记录在 `experience_agent_report.json`。

检测 Agent 读取同协议、同章节、同 RFC 正文指纹的历史缺陷线索。程序先从常驻案例中筛选并排除本次提交的源文件，再将这些缺陷整理成摘要；摘要只作检查线索，不替代本次代码和 RFC 原文证据。修复 Agent 读取同一适用范围、规范原文相互包含的经验摘要和已生效规则，并按照历史反馈排序；默认最多取 3 条。用 `--top-k 0` 关闭新检索，或用 `--top-k 1` 至 `--top-k 10` 指定上限。证据复核 Agent 不读取历史经验或规则，只检查本次证据字段是否完整。

### 从已完成的审计继续修复

`review --audit-only` 只生成审计证据。若修复调用中断，已有 `audit_report.json` 的目录也能继续使用。终端输出 `finding_indices`，对应审计报告中从 1 开始的序号。省略 `--finding` 时优先选取不超过 12 行的可修复发现。

```powershell
python -m protocol_audit repair --run '<审计目录>' --finding '<发现编号>'
```

修复 Agent 只替换引用范围，保留原始文件和已有报告。替换代码上限为 24 行、4,096 个字符。候选文件未经行为验证时保持 `pending_verification`。证据不足、改动过大、语法检查失败或重复提交已失败的候选时，查看 `repair_report.json` 的 `reason`。只有 Python 候选在暂存前进行语法检查，C/C++ 需要编译验证。

## 3. 无标准补丁时的核验与入库

核验器检查候选是否满足预先规定的行为要求，无需知道修复后的源码应该如何编写。测试方应在查看候选前确定规范判据、目标用例与正常对照。经验管理智能体在核验与入库审核完成后工作，不参与判定。

| 结果 | 解释 | 对经验库的影响 |
| --- | --- | --- |
| `verified` | 原版违反指定属性，候选满足该属性，回归与文件核对通过 | 免审或人工批准后才进入正式经验库、规则归纳与反馈 |
| `inconclusive` | 缺少目标判据、实测值、可比报告或正常对照，或存在执行错误 | 仅留痕，不更新评分，补齐证据后可再次核验 |
| `rejected` | 在可比较的报告中候选断言失败，或候选实测值违反已对齐的判据 | 保留失败证据，不加入正式库，若采用历史经验则记失败 |

文件变动、非法输入及构建异常仍作为操作错误单独报告。一次通过仅覆盖所列用例与约束。系统无法证明外部测试由谁执行、判据是否已在修复前确定，或自然语言到判据的翻译是否正确。实验报告应说明这些信任假设。

每次核验输出 `verification_report.json`，并在 `repair_report.json` 中生成 `experience_card`。卡片记录协议、章节、问题类型、引文、目标、两版实测值、未满足项、判定原因与适用范围。SQLite 的 `decisions` 按证据指纹去重，保留各轮历史。只有已核验的正式经验进入检索。排序仍使用（成功复用案例数 + 1）/（有明确反馈的复用案例数 + 2），同一经验与案例组合以最后一次明确反馈为准。旧版经验保留供查阅，需重新审阅核验后才能参与新版检索。

### 修复置信度与人工审核

`review`、`repair`、`revise` 成功生成候选后立即触发 [修后审核 Agent](protocol_audit/patch_review.py)。它沿用已配置的模型，单独请求，不读取经验库或规则库，也不接收历史检验清单和修复理由。它检查修改后的语法、所引 RFC 的符合性和周边代码的合理性，包括接口、调用方和原有行为。每项给出通过、存疑或不通过及理由，再由同一个 Agent 给出 0–100 的总体判断。它不执行代码，也不能声称检查了不可见的其他文件。程序仍保留 Python 解析和补丁范围等基础检查。

`patch_review.json` 保存三项判断、评分解释和上下文是否截断。`repair_report.json` 的 `confidence` 保存原始分数、文件与原版和候选行号、规范引文及 `human_checks` 人工清单。低于 80 分、任一项存疑或不通过、模型要求复核时都进入人工流程。模型不可用或输出无效时分数为空，并附三项人工检查。分数是模型意见，未校准为正确概率。

`human-review` 可在候选刚生成时查看 `awaiting_verification` 事项。独立测试通过后，需要人工确认的进入 `pending`，此时才能提交决定。高分、三项均通过且无复核事项的候选仍须独立测试通过才能免审入库。测试失败或证据不足不能人工放行。旧报告和未生成模型补丁的离线对照保留 `evidence-v1` 计分，正常新候选使用 `patch-review-v1`。

可选的 `--review-agent` 仍只复核核验材料是否齐全，与自动执行的修后审核分开记录。

机器判定 `status` 和入库审核 `human_review.state` 分开保存。机器结果为 `verified` 时仍需查看审核状态。待审 `pending` 和人工拒绝 `declined` 均不会新增正式经验、生成规则或更新复用分数，核验命令退出码为 1。通过 `approved` 或免审 `not_required` 表示允许入库。历史查询 `library --status verified` 保留全部机器通过记录，包括待审、拒绝的记录。

```powershell
# 查询队列。使用独立工作区时，在每条命令的子命令前加 --output '<工作区>'
python -m protocol_audit human-review
python -m protocol_audit human-review --run '<队列中的审计目录>'

# 核对候选、原始规范、测试范围和补丁后，选择一项记录真实决定
python -m protocol_audit human-review --run '<审计目录>' --decision approved --reviewer '<姓名>' --reason '<通过依据>'
python -m protocol_audit human-review --run '<审计目录>' --decision declined --reviewer '<姓名>' --reason '<拒绝理由>'
```

人工审核由本地命令记录，不会自动通知他人。SQLite 保存审核人、理由和时间，审核人姓名由操作人填写，未接入身份认证。提交决定时重新核对原始文件、候选文件、补丁及报告快照。每份证据仅能决定一次，更换候选或已通过的核验证据需要新建审计。人工批准仅允许经验归档，不会修改原始源码。旧版已归档结果保留原样。

### lwIP 计时和成员状态测试

默认运行 DHCPv4 租约测试。IGMP 使用 `--protocol IGMP`，对应 RFC 2236 第 6 节与 `igmp.c`。两套测试均不收发网络报文。

先确认基线报告中有失败的目标用例。检查 `candidate.patch` 和候选源码后，在可信或隔离的构建环境中执行以下命令。该命令会编译并运行本地 C 代码，临时构建目录不提供进程隔离。

```powershell
python -m protocol_audit lwip-test --run '<候选所在的运行目录>' --target-test '<基线失败用例 ID>'
```

命令核对原始版本、补丁和候选后重跑基线。若目标未在原版失败，停止验证，不执行候选或写入经验。若目标失败，再用相同编译参数和测试编译候选，记录两份 JUnit、构建日志和指纹，自动执行验收。输出保存在该运行目录的 `lwip-tests/` 下。

内置测试会自动把整数观测值写进 JUnit，并提供对应判据。DHCPv4 只把默认 T1、T2 的 6 项固定参考值用于规范判定，IGMP 只把两个接口的 `idle_member` 作为规范目标。其余项可作回归对照，单独作为目标时证据不足。DHCPv4 的精确等值适用于这里的确定性测试场景，不能用于判定所有允许随机偏移的实现。

### 其他项目测试

由受信任的项目测试工具在原版与候选版上分别运行同一套用例，输出两份 JUnit XML。选取原版确实失败的 `classname::name`。外部报告的来源和执行环境由测试方负责。

例如虚构规范 `rfc99999:1.2` 要求值为正。测试方独立编写 `criteria.json`，目标 ID 与 JUnit 对应。支持整数比较 `eq`、`gt`、`ge`、`lt`、`le`，不执行用户提供的表达式。引文必须出自相应章节，且与所选审计引文相同或互相包含，比较时忽略空白差异。

```json
{
  "rule_id": "rfc99999:1.2",
  "rfc_quote": "The limit must be positive.",
  "targets": {"limit": {"op": "gt", "value": 0}}
}
```

两版报告的目标用例都应提供 `observed` 整数属性。以下是候选报告示例。原版报告目标观测值为 0，带有 `<failure/>`，对照保持通过。

```xml
<testsuite>
  <testcase name="limit">
    <properties><property name="observed" value="7"/></properties>
  </testcase>
  <testcase name="control"/>
</testsuite>
```

尚无测试时可执行 `python -m protocol_audit verify --run '<候选所在的运行目录>'` 登记为待核验。仅提交普通 JUnit 时，即使全部回归通过也不能进入正式库。证据齐全时执行以下命令。

```powershell
python -m protocol_audit verify --run '<候选所在的运行目录>' --tested-file '<参测候选文件>' --baseline-junit '.\baseline.xml' --candidate-junit '.\candidate.xml' --target-test 'limit' --criteria '.\criteria.json'
```

两版的用例 ID 集合须一致，不能新增跳过。`verify` 和 `lwip-test` 可重复使用 `--target-test` 指定多个目标。所有目标都必须从 `failure` 变为通过，原版无执行错误且至少有一个通过的正常对照，全部正常对照继续通过，候选无失败或错误。结果写入 `verification_report.json`。新候选通过测试后，是否需要人工审核取决于修后审核 Agent 的评分、三项结论及复核清单。

### 检验 Agent 检查当前证据完整性

完成一次核验后，可用已有的模型配置复核证据是否齐全。下面的命令只读该案例已有的核验记录和当前证据字段，不检索经验库或规则库，另存一份意见。使用自定义工作区时，仍需在子命令前指定相同的 `--output`。

```powershell
python -m protocol_audit review-evidence --run '<已有 verification_report.json 的审计目录>'
```

也可在原来的 `verify` 或带 `--run` 的 `lwip-test` 命令末尾加 `--review-agent`。省略此选项时核验保持离线。显式启用时只把测试目标及本次证据字段是否可用的布尔值发给已配置的模型服务。源码、补丁、修复摘要、历史经验与规则、具体实测值、测试日志与最终结论不进入该请求。

报告位于审计目录中的 `review_agent_report.json`，包含当前证据字段的可用情况、模型返回的 `completeness` 和 `reason`，不包含历史经验、规则或记忆引用。

模型返回的 `complete`、`incomplete`、`uncertain` 仅描述证据完整性。即使测试明确失败，证据也可能齐全。模型意见不会改写独立判定、入库或评分。模型不可用时联动命令保留原核验退出码和结果，单独运行 `review-evidence` 会返回退出码 2。

### 失败重试与查询

`revise` 用于 `rejected` 或旧版 `verification_failed`，读取匹配的失败报告、补丁和最多 3 条候选失败摘要，再生成独立候选。新一轮沿用同一组测试。构建环境失败或报告损坏时，先解决构建或报告问题。

```powershell
python -m protocol_audit revise --run '<验证失败的运行目录>'
python -m protocol_audit library --count
python -m protocol_audit library
python -m protocol_audit library --status verified
python -m protocol_audit library --status inconclusive
python -m protocol_audit library --status rejected
python -m protocol_audit library --status legacy
python -m unittest discover -s tests -v
```

`library --count` 统计当前活跃的正式案例。加上 `--status` 则统计对应的历史记录，之后已补齐证据的案例也保留此前的待核验记录。正式案例总数见 `memory stats` 的 `experience.total`。

命令退出码 0 表示命令完成，修复进度以 `repair_status` 为准。退出码 1 表示基线有失败或验证未通过，2 表示输入、构建、模型或存储出错。

## 输入材料来源

- `inputs/lwip/dhcp.c` 来自工作区收集的 lwIP 源码包，保留原文件头部的版权和使用条款。
- `inputs/rfc/rfc2131.txt` 为 RFC 2131 原文，供本地读取指定条款。[RFC 2131](https://www.rfc-editor.org/rfc/rfc2131)
