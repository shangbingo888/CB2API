"""
Data models for CodeBuddy2API - OpenAI compatible Pydantic v2 schemas
"""
from typing import List, Optional, Dict, Any, Union
from pydantic import BaseModel, ConfigDict


# --------------------------------------------------------------------------
# Chat completions
# --------------------------------------------------------------------------
class FunctionCall(BaseModel):
    name: str
    arguments: str


class ToolCall(BaseModel):
    id: str
    type: str = "function"
    function: FunctionCall


class ContentPartText(BaseModel):
    type: str = "text"
    text: str


class ContentPartImage(BaseModel):
    type: str = "image_url"
    image_url: Dict[str, Any]


class Message(BaseModel):
    """OpenAI chat message. extra='allow' keeps unknown fields for passthrough."""
    model_config = ConfigDict(extra="allow")

    role: str
    content: Optional[Any] = None
    name: Optional[str] = None
    tool_call_id: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None


class ToolFunction(BaseModel):
    name: str
    description: Optional[str] = None
    parameters: Optional[Dict[str, Any]] = None


class Tool(BaseModel):
    type: str = "function"
    function: ToolFunction


class ResponseFormat(BaseModel):
    type: str = "text"
    json_schema: Optional[Dict[str, Any]] = None


class ChatCompletionRequest(BaseModel):
    """OpenAI chat completion request. Unknown fields are preserved (extra='allow')
    so they can be passed through to the CodeBuddy backend untouched."""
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
    response_format: Optional[ResponseFormat] = None
    tools: Optional[List[Tool]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    logprobs: Optional[bool] = None
    top_logprobs: Optional[int] = None
    seed: Optional[int] = None


class ChatCompletionMessage(BaseModel):
    role: str = "assistant"
    content: Optional[Any] = None
    tool_calls: Optional[List[ToolCall]] = None


class ChatCompletionChoice(BaseModel):
    index: int
    message: ChatCompletionMessage
    finish_reason: Optional[str] = None
    logprobs: Optional[Any] = None


class CompletionUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: List[ChatCompletionChoice]
    usage: Optional[CompletionUsage] = None
    system_fingerprint: Optional[str] = None


# --------------------------------------------------------------------------
# Streaming chunks (reference schema; SSE strings are still emitted as-is)
# --------------------------------------------------------------------------
class ChatCompletionStreamChoiceDelta(BaseModel):
    role: Optional[str] = None
    content: Optional[Any] = None
    tool_calls: Optional[List[ToolCall]] = None


class ChatCompletionStreamChoice(BaseModel):
    index: int
    delta: ChatCompletionStreamChoiceDelta
    finish_reason: Optional[str] = None


class ChatCompletionStreamResponse(BaseModel):
    id: str
    object: str = "chat.completion.chunk"
    created: int
    model: str
    choices: List[ChatCompletionStreamChoice]


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------
class Model(BaseModel):
    id: str
    object: str = "model"
    created: int = 0
    owned_by: str = "codebuddy"


class ModelList(BaseModel):
    object: str = "list"
    data: List[Model]


# --------------------------------------------------------------------------
# Embeddings (backend unsupported - schema only, endpoint returns 501)
# --------------------------------------------------------------------------
class EmbeddingObject(BaseModel):
    object: str = "embedding"
    index: int
    embedding: List[float]


class EmbeddingUsage(BaseModel):
    prompt_tokens: int
    total_tokens: int


class EmbeddingRequest(BaseModel):
    model: str
    input: Union[str, List[str], List[int], List[List[int]]]
    encoding_format: Optional[str] = "float"
    dimensions: Optional[int] = None
    user: Optional[str] = None


class EmbeddingResponse(BaseModel):
    object: str = "list"
    data: List[EmbeddingObject]
    model: str
    usage: EmbeddingUsage
