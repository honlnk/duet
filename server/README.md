# duet-langgraph

Duet「AI 陪玩小屋」的后端：Python 3.12 + FastAPI + LangGraph。负责规则与对局、角色记忆、房间实时通道、语音与生图、指挥家 Agent，以及前端构建产物的托管。

## 运行

```bash
cd server
uv sync
uv run duet-langgraph              # 生产入口（先构建前端：仓库根 pnpm build）
uv run uvicorn duet_langgraph.main:app --port 23892   # 开发模式（仅 API/WebSocket）
```

数据目录优先级：`DATA_DIR` 环境变量 → 源码开发用仓库 `data/` → 安装形态（uvx/pip/Docker）用 `~/.duet`。四类服务凭证通过页面「服务设置」写入 `providers.json`，不读环境变量。

主要环境变量：`PORT`（23892）、`DATA_DIR`、`DUET_ENV`、`DUET_STATIC_DIR`、`REQUEST_TIMEOUT_MS`（30000）。

## 架构

```mermaid
flowchart TB
    WS["/ws/room/{gameId}"] --> Room["房间流水线"]
    Room --> Engine["规则引擎"]
    Room --> Memory["角色记忆"]
    Room --> Speaker["发言生成"]
    Room --> TTS["语音合成"]
    Room --> ASR["语音识别"]
    Room --> Conductor["指挥家 Agent"]
    Conductor --> Tools["工具表：39 个"]
    Tools --> DB["对局库"]
    Engine --> DB
    Memory --> DB
```

- **规则引擎**（`engine/`）：规则包模型与校验、阶段状态机、额度与行动权、接管、裁决、事件与快照恢复；内置两套四对四辩论规则，并自动生成指挥家使用的编写指南。
- **房间流水线**（`ws/room.py`）：单一 WebSocket 通道。生成当前行动者发言 → 截断暂存 → 展示开始时提交（扣额度、写事件与记忆）→ 展示结束后推进；展示期间只预生成下一条。断线 15 秒自动暂停，回来拿快照续播；服务重启把运行中对局转暂停。
- **角色记忆**（`memory/`）：每个角色独立消息历史（自己发言为 assistant，他人为带名字前缀的 user），按事件可见范围写入；容量接近窗口上限时按角色单独压缩成第一人称摘要，摘要写入 `role_memories`，重启时结合事件流重建。
- **指挥家**（`ws/conductor_tools.py` + `agent/`）：LangGraph Agent 循环，39 个工具覆盖玩法/对局/角色/服务查询/主持/编排/生图。写入类工具声明调用依据，按 `direct / ask / always` 权限直接执行或生成统一确认卡片；用户同意后按卡片记录的原始工具与参数执行，不同意则记录意见不执行。每个工具声明适用范围（场外/局内），局内工具在对局未开始或已结束后统一拒绝。同一时刻只有一个后台任务在跑：用户消息与已同意的工具执行都转交后台，忙碌期间新指令得到「稍等」提示、工具确认卡暂不执行；工作对话过长时自动压缩成摘要落库。
- **语音**（`ai/tts.py`、`ai/asr.py`）：豆包合成 3.0/2.0 与流式识别 2.0；合成按句推送 `audio_chunk/audio_sync`，失败退回文字展示。
- **生图**（`ai/image.py`）：火山方舟 Seedream；生成结果写入素材库并随对局快照下发。
- **存储**（`store/`）：SQLite（WAL）保存对局、事件流、角色摘要、待确认、编排指示与指挥家工作对话；`providers.json` 与 `library.json` 保存服务连接和资产库。

## 房间协议

下行：`snapshot`、`event`、`game_update`、`display_command`、`next_ready`、`conductor_event`、`error`、`audio_chunk`、`audio_sync`、`asr_partial`、`asr_final`、`game_changed`。

上行：`start`、`pause`、`resume`、`takeover`、`release`、`submit_speech`、`assign_next`、`pick_next`、`display_started`、`display_progress`、`display_ended`、`conductor_chat`、`resolve_pending`、`audio_sync`、`asr_start`、`asr_audio`、`asr_stop`。

### 快照关键字段

`snapshot` 与 `game_update` 携带完整状态，前端对接主要看这几个（均为最近新增）：

| 字段 | 说明 |
|---|---|
| `cast` | **对局阵容**（F-25）：建局时固化的角色快照数组，每项 `{roleId, characterId, personaName, publicDuty, style, voices, portrait, connectionId, temporary}`。之后角色库怎么改都不影响本局；`temporary=true` 表示指挥家当场创建的临时角色。主标签（谁在说话）仍以 `roles` 的规则角色名为准，人设名与立绘从 `cast` 取。 |
| `castMaterials` | `{roleId: 立绘素材ID}` 的映射，方便按角色取图。 |
| `pendingChoice` | **待选状态**（F-04）：上一位发言结束后没有现成的下一位选择时出现，`null` 表示不在待选。结构 `{by, candidates, remainingSec}`——`by` 是应指定下一位的角色（上一位发言者），`candidates` 是合法候选角色 ID 列表，`remainingSec` 是剩余倒计时（秒）。倒计时走完服务端自动按规则代选。 |
| `conductorBusy` | **指挥家忙碌状态**（F-14）：布尔值。忙碌期间前端应禁用指挥家输入框与工具确认卡的「同意」按钮；收到的工具确认卡会执行失败并提示稍候。任务完成后状态自动恢复。 |
| `displaying.userSpeech` | 快照里当前展示是否为用户发言的纯文字回显（见下）。 |

### 展示指令的两种形态（F-02）

`display_command` 有两种来源，用 `committed` / `userSpeech` 两个布尔标记区分：

| 标记 | 含义 | 页面行为 |
|---|---|---|
| `committed: false, userSpeech: false` | AI 发言，**尚未提交**（提交点在展示开始上报） | 正常合成/播放；上报 `display_started` 才真正提交进事件流 |
| `committed: true, userSpeech: true` | **用户刚提交的发言**，纯文字回显 | 只做文字展示，不合成语音；`display_started` 上报**不会**再次提交；页面长时间不上报 `display_ended` 时，服务端 5 秒后自动结束展示并推进 |

判定「这条展示是否已提交」以标记为准，不要用角色是否相同来猜——回显还在台上时，下一位的暂存可能已经预生成，甚至是同一个角色。

### 展示编号与句子位置（F-01）

每条展示（AI 发言、用户发言回显都算）开始时，服务端给它一个递增编号，并记下每句的位置；两者随展示指令和快照一起下发：

| 字段 | 出现在 | 说明 |
|---|---|---|
| `displaySeq` | `display_command`、快照的 `displaying` | 本局内递增的整数。页面记住正在展示的编号：状态更新里的编号没变，就不要重新开始展示；只有连接建立后的第一份快照、编号变了、重连，这三种情况才完整地开始展示。 |
| `sentences` | `display_command`、快照的 `displaying` | 每句在 `text` 里的起止位置 `[[start, end], ...]`，左闭右开，**按 UTF-16 代码单元计**（与 JavaScript 字符串下标一致，`text.slice(start, end)` 就是这一句）。与语音合成用同一段切法，句子序号和 `audio_chunk.sentence`、`display_progress.sentenceIndex`、`audio_sync.sentence` 一一对应；页面不要自己切句。 |

切法：遇到 `。！？；!?;…` 断句并保留标点；结尾没有句末标点的一段并入上一句；超过 200 字没有标点的整段按 200 字硬切；句子首尾的空白不计入位置。

### 待选与点选（F-04）

自由辩论等场景下，当值角色没有指定下一位时进入待选：快照出现 `pendingChoice`，窗口 15 秒（服务端计时，客户端从 `remainingSec` 读取并自行渲染，无独立滴答消息）。任何连接可上行 `{"type": "pick_next", "roleId": "..."}` 点选：合法立即流转；非法角色报错、选人条不关闭；倒计时归零服务端按规则代选。接管/交还在待选期间立即触发规则代选，断线重连按剩余时间恢复计时。

### 指挥家工具清单

39 个工具共用一张表，按 `direct / ask / always` 三级权限执行：`direct` 直接执行；`ask` 默认出确认卡片，调用参数声明「依据为用户要求」时直接执行；`always` 无条件出确认卡片，同意后才执行。适用范围列标注工具能否在对局之外使用：**局内**工具在当前对局不存在或已结束时统一拒绝（回复「该工具只在局内可用」），其余工具场外（纯聊天、建局前）也可用。

对局管理：

| 工具 | 权限 | 适用范围 | 说明 |
|---|---|---|---|
| `create_game` | direct | 场外+局内 | 用现有玩法预设创建一个待开始对局（自动切换为当前对局） |
| `create_game_from_rules` | direct | 场外+局内 | 用自定义规则包创建一个待开始对局（自动切换为当前对局） |
| `start_game` | direct | 场外+局内 | 开始一个待开始的对局（自动切换为当前对局；原进行中的对局自动暂停） |
| `pause_game` | direct | 场外+局内 | 暂停当前进行中的对局 |
| `resume_game` | direct | 场外+局内 | 继续一个已暂停的对局 |
| `end_game` | ask | 场外+局内 | 结束当前对局：待开始直接结束；进行中/暂停中须用户要求，指挥家自行提出时出确认卡片 |
| `switch_game` | direct | 场外+局内 | 切换当前对局（原进行中的对局自动暂停并说明） |
| `rematch` | direct | 场外+局内 | 用当前对局的玩法再来一局（只允许已结束的对局；继承辩题与阵容） |
| `delete_game` | ask | 场外+局内 | 删除一个已结束的对局（须用户要求；指挥家自行提出时出确认卡片） |
| `retry_failed_action` | ask | 局内 | 对局因「生成出错」暂停时，从当前行动者重新生成并恢复对局 |
| `skip_current_action` | ask | 局内 | 跳过当前行动：记为跳过（不算发言、不扣额度），行动权照常流转并评估阶段完成 |
| `switch_stage` | ask | 局内 | 切换阶段（不能回退已完成的阶段） |
| `propose_verdict` | direct | 局内 | 提出裁决（给出胜方与理由），只生成裁决确认卡片，不宣布、不结束对局 |
| `declare_result` | direct | 局内 | 宣布结果并结束对局（须裁决已被用户确认） |

规则与玩法预设：

| 工具 | 权限 | 适用范围 | 说明 |
|---|---|---|---|
| `read_guide` | direct | 场外+局内 | 读取规则包写作指南：格式版本、字段、阶段/行动/条件语法、校验要点 |
| `validate_rules` | direct | 场外+局内 | 校验规则包 |
| `list_presets` | direct | 场外+局内 | 列出玩法预设（id、名称、简介、辩题、规则版本） |
| `get_preset` | direct | 场外+局内 | 读取一个玩法预设的完整内容（含规则包 JSON 与阵容），供微调 |
| `save_preset` | always | 场外+局内 | 把规则包保存为玩法预设（总是出确认卡片，同意后才入库） |
| `update_preset` | ask | 场外+局内 | 修改玩法预设（须用户要求，指挥家自行提出时出确认卡片） |
| `delete_preset` | ask | 场外+局内 | 删除玩法预设（须用户要求，指挥家自行提出时出确认卡片） |

角色与形象：

| 工具 | 权限 | 适用范围 | 说明 |
|---|---|---|---|
| `list_characters` | direct | 场外+局内 | 列出角色库（槽位、名称、风格、公开定位、默认文字连接、素材 id），并标注当前对局的临时角色 |
| `create_temp_character` | direct | 局内 | 为当前对局创建临时角色，直接写入本局阵容（不进角色库） |
| `save_character_preset` | always | 场外+局内 | 把角色保存进角色库（总是出确认卡片，同意后才入库） |
| `update_character_preset` | ask | 场外+局内 | 修改角色库里的角色预设（须用户要求；指挥家自行提出时出确认卡片） |
| `delete_character_preset` | ask | 场外+局内 | 删除角色库里的角色预设（须用户要求；指挥家自行提出时出确认卡片） |
| `set_role_model` | ask | 局内 | 给某个对局内角色指定文字连接（换模型） |
| `set_role_voice` | ask | 局内 | 给某个对局内角色指定音色 |
| `generate_character_portrait` | ask | 局内 | 为对局内角色生成形象立绘并应用到当前对局（透明背景） |

场景、主持与编排：

| 工具 | 权限 | 适用范围 | 说明 |
|---|---|---|---|
| `generate_background` | ask | 场外+局内 | 生成小屋背景并应用 |
| `host_speech` | direct | 场外+局内 | 以主持人身份发言（不切换阶段） |
| `set_directive` | ask | 场外+局内 | 设置编排指示：只注入角色后续发言的临时要求，不进入长期记忆 |
| `list_directives` | direct | 场外+局内 | 列出当前对局生效中的编排指示 |
| `clear_directive` | ask | 场外+局内 | 撤销一条编排指示（须用户要求；指挥家自行提出时出确认卡片） |

状态查询：

| 工具 | 权限 | 适用范围 | 说明 |
|---|---|---|---|
| `list_games` | direct | 场外+局内 | 列出对局（id、名称、状态、胜方、是否当前） |
| `get_game` | direct | 场外+局内 | 读取对局状态摘要（阶段、行动者、每个角色的剩余额度、胜负） |
| `get_game_events` | direct | 场外+局内 | 读取对局最近事件（发言、主持、阶段、裁决等），用于了解当前局面 |
| `list_services` | direct | 场外+局内 | 列出四类服务连接选项（名称、模型、是否默认） |
| `list_voices` | direct | 场外+局内 | 列出可用音色（按合成代际分组，含 id 与名称） |

## REST 接口

| 路径 | 说明 |
|---|---|
| `GET /api/health` | 健康检查 |
| `GET /api/games` | 对局列表（名称、状态、胜方、当前标记） |
| `POST /api/games` | 从玩法预设创建待开始对局 |
| `GET /api/games/{id}` | 对局详情：快照/事件/阵营/角色/配额/统计/编排指示 |
| `GET /api/games/{id}/roles/{roleId}` | 角色可见视角：消息、关键事实、压缩摘要 |
| `DELETE /api/games/{id}` | 删除已结束对局（连带清理事件、摘要、指示） |
| `POST /api/games/{id}/rematch` | 用同玩法再来一局 |
| `GET /api/library/characters` / `presets` | 角色库与玩法预设（只读） |
| `GET /api/conductor/chats` | 指挥家工作对话历史 |
| `GET /api/materials` / `.../{id}/file` | 素材列表与文件 |
| `/api/service-connections` 族 | 四类服务连接 CRUD、测试、试听、服务选项 |
| `GET /api/voices` | 内置音色目录 |

对局控制（开始/暂停/接管/发言/确认卡）走 WebSocket，不在 HTTP。

## 开发与测试

```bash
cd server
uv run pytest                # 全量测试（临时 DATA_DIR 隔离，不接触真实数据与密钥）
uv run ruff check src tests
uv run ruff format --check src tests
```

前端在仓库根 `web/`：

```bash
pnpm --filter web dev        # vite 46738，反代 /api /ws 到 23892
pnpm build                   # 构建到 server/src/duet_langgraph/public
```

测试注入方式：替换房间模块的默认文字模型、指挥家查询、语音合成、识别与生图入口；用 TestClient 建立 WebSocket 双向断言事件序；规则引擎测试不调用模型，时序用例写成事件序断言。

## 发布

- 打 `v*` 标签（与 `pyproject.toml` 版本一致）构建 wheel 并发布 PyPI，wheel 内含前端构建产物。
- Docker：`server/Dockerfile` 三层构建（前端 → wheel → 运行层），根 `docker-compose.yml` 一键启动。
