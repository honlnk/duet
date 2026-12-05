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
    Conductor --> Tools["工具表：27 个"]
    Tools --> DB["对局库"]
    Engine --> DB
    Memory --> DB
```

- **规则引擎**（`engine/`）：规则包模型与校验、阶段状态机、额度与行动权、接管、裁决、事件与快照恢复；内置两套四对四辩论规则，并自动生成指挥家使用的编写指南。
- **房间流水线**（`ws/room.py`）：单一 WebSocket 通道。生成当前行动者发言 → 截断暂存 → 展示开始时提交（扣额度、写事件与记忆）→ 展示结束后推进；展示期间只预生成下一条。断线 15 秒自动暂停，回来拿快照续播；服务重启把运行中对局转暂停。
- **角色记忆**（`memory/`）：每个角色独立消息历史（自己发言为 assistant，他人为带名字前缀的 user），按事件可见范围写入；容量接近窗口上限时按角色单独压缩成第一人称摘要，摘要写入 `role_memories`，重启时结合事件流重建。
- **指挥家**（`ws/conductor_tools.py` + `agent/`）：LangGraph Agent 循环，27 个工具覆盖玩法/对局/角色/服务查询/主持/编排/生图。写入类工具声明调用依据，按 `direct / ask / always` 权限直接执行或生成统一确认卡片；用户同意后按卡片记录的原始工具与参数执行，不同意则记录意见不执行。
- **语音**（`ai/tts.py`、`ai/asr.py`）：豆包合成 3.0/2.0 与流式识别 2.0；合成按句推送 `audio_chunk/audio_sync`，失败退回文字展示。
- **生图**（`ai/image.py`）：火山方舟 Seedream；生成结果写入素材库并随对局快照下发。
- **存储**（`store/`）：SQLite（WAL）保存对局、事件流、角色摘要、待确认、编排指示与指挥家工作对话；`providers.json` 与 `library.json` 保存服务连接和资产库。

## 房间协议

下行：`snapshot`、`event`、`game_update`、`display_command`、`next_ready`、`conductor_event`、`error`、`audio_chunk`、`audio_sync`、`asr_partial`、`asr_final`、`game_changed`。

上行：`start`、`pause`、`resume`、`takeover`、`release`、`submit_speech`、`assign_next`、`display_started`、`display_progress`、`display_ended`、`conductor_chat`、`resolve_pending`、`audio_sync`、`asr_start`、`asr_audio`、`asr_stop`。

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
