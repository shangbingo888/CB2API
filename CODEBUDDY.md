# CODEBUDDY.md This file provides guidance to CodeBuddy when working with code in this repository.

## 常用命令

**安装依赖**（Linux/macOS）：
```bash
python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt
```
Windows 下使用 `start.bat`，它会创建虚拟环境、安装依赖并启动服务。需要 Python 3.8+。

**运行服务**：
```bash
source venv/bin/activate && python web.py
```
通过 Hypercorn 运行，监听 `CODEBUDDY_HOST:CODEBUDDY_PORT`（默认 `127.0.0.1:8001`）。管理界面在 `/`，健康检查在 `/health`。

**使用 Docker 运行**：
```bash
docker compose up -d --build   # 构建并启动
docker compose logs -f         # 跟踪日志
docker compose down            # 停止
```

**Lint / 类型检查**：本仓库未配置任何 linter 或 formatter。唯一可用的依赖级检查是安装 requirements；执行 `pip install -r requirements.txt` 以确保锁定版本（fastapi、hypercorn、httpx、pydantic、PyJWT）都已就位。

**测试**：当前没有项目测试，也没有配置测试运行器。若要新增，请把测试放在 `tests/` 目录下并用 `pytest` 运行（`pytest` 尚未作为依赖）。可手动请求 `/codebuddy/v1/chat/completions` 来验证行为（参见 README 示例）。

**快速冒烟测试**：
```bash
curl -X POST http://127.0.0.1:8001/codebuddy/v1/chat/completions \
  -H "Authorization: Bearer $CODEBUDDY_PASSWORD" -H "Content-Type: application/json" \
  -d '{"model":"auto-chat","messages":[{"role":"user","content":"hi"}]}'
```

## 开发流程

### 修改 (Modify)
修改代码后需**手动重启**服务（`python web.py` 无热重载）。例外：通过 Web 管理界面或 `POST /api/settings` 修改的运行期配置会写入 `config/config.json` 并热加载，**无需重启**；但 router 挂载、依赖、`.env` 等结构性变更仍需重启（`.env` 在 `config.py` 的 `load_config()` 中于 import 时仅读取一次）。

### 验证 (Verify)
- **健康检查**：`curl http://127.0.0.1:8001/health`
- **非流式验证**：在冒烟测试 body 中加 `"stream":false`，应返回聚合后的单个 OpenAI JSON（而非 SSE 流）。
- **凭证状态**：`GET /codebuddy/v1/credentials`（带 Bearer）查看过期时间与轮换情况。
- **排错**：在 `.env` 设 `CODEBUDDY_LOG_LEVEL=DEBUG` 并重启，观察消息转换、工具调用聚合、凭证轮换等关键日志。
- 本仓库无测试运行器；行为验证以手动 curl 为主（见 README 客户端示例）。

### 部署 Docker (Deploy Docker)
修改代码后构建并后台启动：`docker compose up -d --build`
跟踪日志：`docker compose logs -f`
重启服务：`docker compose restart`
停止并移除：`docker compose down`
容器配置见 `docker-compose.yml` / `Dockerfile` / `entrypoint.sh`；容器内监听 `CODEBUDDY_PORT`（默认 8001），宿主机映射 `0.0.0.0:8001`。

## 架构

CodeBuddy2API 是一个 FastAPI 反向代理，把 CodeBuddy 官方（仅支持流式）的 API 包装成 OpenAI 兼容的接口（`/v1/chat/completions`、`/v1/models`）。整体基于异步实现（Hypercorn + `httpx.AsyncClient`），定位在 OpenAI 兼容客户端与 CodeBuddy 后端之间。

### 请求生命周期（核心路径）
1. `web.py` 创建 FastAPI 应用，并挂载四个带前缀的 router：`frontend_router`（无前缀，在 `/` 提供管理界面 HTML）、`codebuddy_auth_router`（`/codebuddy`）、`codebuddy_router`（`/codebuddy`）、`settings_router`（`/api`）。`lifespan` 调用 `lifecycle_manager.startup()/shutdown()` 来初始化/关闭共享的 HTTP 客户端连接池。

2. `src/codebuddy_router.py` 负责对应的 OpenAI 兼容端点。`chat_completions` 是核心：它解析原始 JSON 请求体（`request.json()` —— 注意它**没有**使用 `src/models.py` 里的 Pydantic 模型，那些模型看起来是遗留/未使用的），随后依次执行 `RequestProcessor.validate_request` → `CredentialManager.get_valid_credential` → `codebuddy_api_client.generate_codebuddy_headers` → `RequestProcessor.prepare_payload` → 分发给 `CodeBuddyStreamService`。

3. `RequestProcessor.prepare_payload` 强制 `stream: true`（CodeBuddy 只支持 SSE），当消息少于 2 条时注入一条系统消息，并对系统内容做关键词替换。

4. `CodeBuddyStreamService.handle_stream_response` 透传 SSE 流，并通过 `OpenAICompatibilityConverter` 转换每个数据块（例如 `tooluse_*` → `call_*`）。`handle_non_stream_response` 消费同一个 SSE 流，用 `StreamResponseAggregator` 把它聚合成单个 OpenAI JSON 响应（以 id 为键聚合分块到达的 tool_calls，以兼容分块传输）。`SSEConnectionManager` 在网络/超时错误时加入重试与退避（默认 3 次重试）。

### 配置分层（重要陷阱）
`config.py` 按以下优先级解析配置（从高到低）：内存中的热更新设置（来自 UI）→ `config/config.json` → 环境变量 / `.env` → 硬编码默认值。关键在于 `config.json` 会**覆盖**环境变量。`load_config()` 在 import 时执行。来自 UI 的热更新会调用 `update_settings()` 并写入 `config/config.json`。很多模块采用延迟读取配置（例如 `get_codebuddy_api_endpoint()`），正是为了规避循环导入。

### 两套不同的认证概念
- **服务访问认证**（`src/auth.py`）：每个受保护端点都使用 `Depends(authenticate)`，它通过 `HTTPBearer` 把传入的 Bearer token 与 `CODEBUDDY_PASSWORD` 比对。不匹配则返回 403。这保护的是**你的**代理服务。

- **CodeBuddy 凭证认证**（`src/codebuddy_token_manager.py` + `src/codebuddy_auth_router.py`）：即下游 CodeBuddy 的 `Bearer` token。`CodeBuddyTokenManager` 是单例，扫描 `CODEBUDDY_CREDS_DIR` 下的 `*.json` 文件，跟踪过期时间（`created_at` + `expires_in`，预留 5 分钟缓冲），支持按 `CODEBUDDY_ROTATION_COUNT` 轮询轮换（设为 0 关闭）、手动选择，并把状态持久化到 `manager_state.json`。`codebuddy_auth_router.py` 实现了设备式（device-style）流程：`GET /auth/start` 请求 CodeBuddy 的 `/v2/plugin/auth/state` 获取登录 URL+state；`POST /auth/poll` 轮询 `/v2/plugin/auth/token`；成功后 `save_codebuddy_token` 解码 JWT 取出用户信息，并通过 token manager 保存凭证文件。

### 出站请求整形
`src/codebuddy_api_client.py`（`CodeBuddyAPIClient` 单例）负责构造出站请求。`generate_codebuddy_headers` 伪造 CLI 风格的请求头（stainless-*、`X-Conversation-ID`、`X-IDE-Type: CLI`）并适配端点域名。`convert_openai_to_codebuddy_messages` 把 OpenAI 消息转换为 CodeBuddy 格式：将 `tool` 角色转换为 `user`，规范化 `tool_use`/`tool_result` 内容块并补全合法的 `toolUseId`，同时丢弃包含 API 错误文本的 assistant 消息，以规避 CodeBuddy 的"渠道检测"（错误 11128）。

### 辅助模块
- `src/keyword_replacer.py`：在系统提示中把竞品品牌名（Claude/Anthropic → CodeBuddy/Tencent）改写，以规避检测。
- `src/usage_stats_manager.py`：线程安全的单例，把每个模型/每个凭证的调用次数持久化到 `config/usage_stats.json`；由 `settings_router` 在 `/api/stats` 暴露。
- `src/settings_router.py`：`GET/POST /api/settings`（读取 / 保存并热加载配置，带中文 UI 标签）以及统计相关端点。
- `src/frontend_router.py`：在 `/` 和 `/admin` 提供 `frontend/admin.html`。

### 安全提示
`CODEBUDDY_SSL_VERIFY` 默认值为 `false`（`SecurityConfig.get_ssl_verify`），因此出站 HTTPS 校验默认是关闭的——仅适合本地开发。该代理还会把凭证以明文 JSON 形式存储在 `CODEBUDDY_CREDS_DIR` 中（已被 git 忽略）。
