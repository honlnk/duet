# @honlnk/duet

AI 陪玩小屋：和一群 AI 角色按规则玩语言游戏。可以接管角色亲自下场，也可以让「指挥家」创建玩法、组织角色、主持现场并管理对局。

## 运行

```bash
npx @honlnk/duet
```

启动后自动打开浏览器（默认 `http://127.0.0.1:23892`）。

**唯一前置：[uv](https://docs.astral.sh/uv/)**（`brew install uv` 或 `curl -LsSf https://astral.sh/uv/install.sh | sh`）。本包内嵌 Python 后端（wheel，含前端页面产物），由 uv 准备 Python ≥3.12 运行环境——无需预装 Python；首次运行下载依赖后缓存，二次启动很快。

## 首次配置

打开页面右上角「服务设置」，按类别添加连接并设为默认：

- **文字模型**：辩手发言、主持、裁决与指挥家 Agent；
- **语音合成**：角色配音（豆包语音合成 3.0/2.0，未配置时按文字展示）；
- **语音识别**：麦克风输入（豆包流式识别 2.0）；
- **生图**：指挥家生成角色立绘与背景（火山方舟 Seedream）。

表单内可测试连接、试听音色。密钥只存在后端数据目录的 `providers.json`，不会进入前端或日志。

## 常用环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | `23892` | 服务端口 |
| `DATA_DIR` | `~/.duet` | 数据目录（providers / 资产库 / 对局库 / 素材） |
| `REQUEST_TIMEOUT_MS` | `30000` | 单次模型请求超时（毫秒） |

## 其他安装方式

- Docker：`git clone` 本仓库后 `docker compose up -d --build`
- 源码：`pnpm install` + `cd server && uv sync`，仓库根 `pnpm dev`

详见 [项目 README](https://github.com/honlnk/duet)。

## 版本说明

- **v3.x**：产品为「AI 陪玩小屋」，首个完整游戏是四对四辩论赛；内置四类服务配置、角色独立记忆、文字/语音接管、指挥家 Agent、编排指示与生图。
- v2 的通用多角色聊天室数据不迁移；服务连接文件与资产库可按格式继续使用。
- v1 用户可继续用 `npx @honlnk/duet@1` 运行旧版。
