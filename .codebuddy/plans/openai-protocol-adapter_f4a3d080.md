---
name: openai-protocol-adapter
overview: 在不改动路由前缀（仍为 /codebuddy/v1）的前提下，把 codebuddy_router 内部从“裸 request.json() + 手工校验”改造为规范的 Pydantic OpenAI 请求/响应 schema，补全 temperature/top_p/n/stop/tools 等全参数，并新增标准 embeddings 端点；复用现有 OpenAICompatibilityConverter、StreamResponseAggregator、CredentialManager 与 convert_openai_to_codebuddy_messages 逻辑，确保现有调用兼容。
todos:
  - id: extend-schemas
    content: 扩展 models.py 为完整 OpenAI schema（chat+embeddings），用 [skill:fastapi-patterns] 指导
    status: completed
  - id: refactor-chat
    content: 用 Pydantic 请求体改造 chat_completions，保留自定义 Header 与 prepare_payload
    status: completed
    dependencies:
      - extend-schemas
  - id: type-models-output
    content: 用 ModelList/ChatCompletionResponse 定型 models 与 chat 非流式响应
    status: completed
    dependencies:
      - extend-schemas
  - id: add-embeddings
    content: 新增 /codebuddy/v1/embeddings 路由，OpenAI schema + 501 后端不支持处理，用 [skill:api-design]
    status: completed
    dependencies:
      - extend-schemas
  - id: update-readme
    content: 更新 README，说明规范化与 embeddings 后端限制
    status: completed
    dependencies:
      - refactor-chat
      - type-models-output
      - add-embeddings
---

## 用户需求

改造现有项目 `http://127.0.0.1:8001/codebuddy/v1` 接口的内部实现，使其严格符合 OpenAI 接口协议规范。路径保持不变（`/codebuddy/v1/...`），重点是将“手工解析 JSON + 手工 dict 出参”重构为“规范的 Pydantic 请求/响应 schema”，并补全 OpenAI 全量参数，同时新增 embeddings 端点。

## 产品概述

在不改变对外路由前缀、不重写已有转换/流式/凭证逻辑的前提下，让 `/codebuddy/v1/chat/completions`、`/codebuddy/v1/models` 以及新增的 `/codebuddy/v1/embeddings` 三大端点具备标准的 OpenAI 请求校验与响应结构。OpenAI 官方 SDK（设置 `base_url=http://127.0.0.1:8001/codebuddy/v1`）传入 `model`/`messages`/`temperature`/`top_p`/`n`/`stop`/`tools` 等参数时能被正确接收、校验并安全透传。

## 核心功能

- 规范的请求模型：基于 Pydantic 定义完整 OpenAI `ChatCompletionRequest`（含 system/user/assistant 角色消息、model、stream、temperature、top_p、n、max_tokens、stop、presence_penalty、frequency_penalty、logit_bias、user、response_format、tools、tool_choice、logprobs、seed 等），未知字段安全透传（extra=allow）。
- 规范的响应模型：非流式 chat 响应、models 列表使用 Pydantic 模型定型；流式 SSE 沿用现有转换逻辑但补充 OpenAI 流式 chunk schema 定义。
- 保留现有行为：自定义 Header（X-Conversation-ID 等）、`prepare_payload` 强制 stream=true、注入系统消息、关键词替换、tool 角色转换、CodeBuddy 凭证轮换等全部兼容不变。
- 新增 embeddings 端点：实现 OpenAI 规范的请求/响应 schema 与路由骨架；因 CodeBuddy 后端仅提供 `/v2/chat/completions`、无 embeddings 能力，默认返回标准 OpenAI 风格 501 错误并在 README 标注限制。

## 技术栈

- 后端框架：FastAPI（现有）
- 数据校验：Pydantic v2（现有，扩展 `src/models.py`）
- 异步 HTTP：httpx + 现有 `CodeBuddyStreamService` / `OpenAICompatibilityConverter` / `StreamResponseAggregator` / `CredentialManager`（全部复用，不重写）

## 实现思路

核心是“替换解析层、保留转换层”：将 `chat_completions` 从 `await request.json()` + 手工 `validate_request` 改为依赖注入 `ChatCompletionRequest` 请求体，由 Pydantic 完成校验与字段定型；用 `body.model_dump(exclude_none=True)`（配合 `extra="allow"`）产出仍包含全部下游字段的 payload，直接喂给现有 `RequestProcessor.prepare_payload`，从而零改动复用后续流程。非流式返回用 `ChatCompletionResponse(**aggregator.finalize())` 定型，流式保持 `StreamingResponse` 不变。embeddings 路由复用同一套认证与错误处理，但后端无对应能力，故返回标准 501。

关键技术决策与权衡：

1. **extra="allow"**：OpenAI 客户端会传入本代理不认识但 CodeBuddy 可能需要的字段，用 `extra="allow"` 保证既不因未知字段报错、又能原样透传；避免“白名单丢字段”导致的兼容回退。
2. **不移除 `prepare_payload`/`convert_openai_to_codebuddy_messages`**：用户明确要求复用并兼容现有调用逻辑，强行重写会引入回归风险。
3. **移除 `RequestProcessor.validate_request`**：其职责被 Pydantic 完全覆盖，属冗余代码；按“外科式修改”原则删除，避免死代码。
4. **embeddings 默认 501**：经核实 `config.py` 与 `codebuddy_api_client.py` 均无 embeddings 端点/模型；为避免伪造能力，采用“规范 schema + 明确 501”而非硬接不存在的后端，符合 YAGNI。

## 实现注意

- 务必保留 `chat_completions` 的四个自定义 Header 参数（X-Conversation-ID / X-Conversation-Request-ID / X-Conversation-Message-ID / X-Request-ID），它们是现有调用契约的一部分。
- `prepare_payload` 强制 `stream:true` 并注入系统消息、做关键词替换的逻辑逐字保留；仅把入参从“原始 dict”换成“Pydantic dump dict”。
- 非流式用 `ChatCompletionResponse` 校验 aggregator 输出，可顺带捕获字段缺失；流式 SSE 字符串保持原样以免破坏已对接的客户端（仅补充 `ChatCompletionStreamResponse` schema 用于文档/校验参考）。
- embeddings 路由的错误返回须为 OpenAI 风格 `{"error":{"message":..., "type":"not_supported"}}` 且 HTTP 501，便于客户端识别。
- 性能：Pydantic 校验开销可忽略；流式与非流式热路径不变，无新增 N+1/重复遍历。

## 架构设计

保持现有单体 router 结构，仅更换“入口解析”与“出口定型”两处的类型，中间转换/流式/凭证链路完全复用。无新增架构模式。

```mermaid
flowchart LR
    Client[OpenAI SDK] -->|POST /codebuddy/v1/chat/completions| Router[codebuddy_router.chat_completions]
    Router -->|Pydantic ChatCompletionRequest 校验| Dump[model_dump extra=allow]
    Dump --> Prep[RequestProcessor.prepare_payload 复用]
    Prep --> Svc[CodeBuddyStreamService 复用]
    Svc --> Conv[OpenAICompatibilityConverter 复用]
    Conv --> Out[ChatCompletionResponse 定型 / SSE 透传]
    Client -->|GET /codebuddy/v1/models| Router
    Router -->|ModelList 定型| Out
    Client -->|POST /codebuddy/v1/embeddings| Emb[create_embeddings]
    Emb -->|OpenAI schema 校验| Err[501 后端不支持]
```

## 目录结构与文件

```
src/
├── models.py                # [MODIFY] 扩展为完整 OpenAI schema：ChatCompletionRequest（全参数+extra allow）、
│                           #          ChatCompletionResponse、ChatCompletionStreamResponse、Model/ModelList，
│                           #          新增 EmbeddingRequest/EmbeddingResponse/EmbeddingObject/EmbeddingUsage。
└── codebuddy_router.py     # [MODIFY] chat_completions 改用 Pydantic 请求体 DI + 返回 ChatCompletionResponse；
                            #          删除冗余 validate_request；list_v1_models 返回 ModelList；
                            #          新增 create_embeddings 路由（OpenAI schema + 501 处理）；
                            #          保留自定义 Header、prepare_payload、流式/凭证逻辑。
README.md                   # [MODIFY] 说明接口已规范化为 OpenAI 协议、embeddings 后端不支持的限制。
```

## 关键代码结构

```python
# src/models.py —— 请求体（extra=allow 保证未知字段透传）
class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str
    messages: List[Message]
    stream: bool = False
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    n: Optional[int] = None
    max_tokens: Optional[int] = None
    stop: Optional[Union[str, List[str]]] = None
    presence_penalty: Optional[float] = None
    frequency_penalty: Optional[float] = None
    logit_bias: Optional[Dict[str, float]] = None
    user: Optional[str] = None
    response_format: Optional[Dict[str, Any]] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    logprobs: Optional[bool] = None
    top_logprobs: Optional[int] = None
    seed: Optional[int] = None

# src/models.py —— embeddings（后端暂不支持，仅规范 schema）
class EmbeddingRequest(BaseModel):
    model: str
    input: Union[str, List[str], List[int], List[List[int]]]
    encoding_format: Optional[str] = "float"

class EmbeddingResponse(BaseModel):
    object: str = "list"
    data: List[EmbeddingObject]
    model: str
    usage: EmbeddingUsage
```

## Agent Extensions

### Skill

- **fastapi-patterns**
- 用途：指导 Pydantic v2 请求/响应 schema 设计、请求体依赖注入（Depends/Body）与 `response_model` 定型的正确用法。
- 预期成果：生成符合 OpenAI 规范且 `extra="allow"` 的 schema，并无回归地接入 `codebuddy_router`，保证未知字段安全透传。
- **api-design**
- 用途：指导 OpenAI 兼容 REST 端点结构与错误响应信封（标准 `{"error": {...}}`）设计。
- 预期成果：embeddings 路由的 501 返回采用标准 OpenAI 错误结构，整体端点风格与生产级 API 一致。