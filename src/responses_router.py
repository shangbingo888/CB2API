"""
Responses API Router - 让新版 Codex CLI (wire_api="responses") 可以直连本代理。

新版 OpenAI SDK / Codex (>=0.130) 只发送 Responses API 协议，请求路径为
  {base_url}/chat/completions/responses   （Codex 实际使用的路径）
  {base_url}/responses                    （标准 Responses 路径）
请求体是 Responses 格式（input 数组 + instructions，而非 messages），
返回的是 Responses 格式的 SSE 事件（response.output_text.delta 等，而非 choices[].delta）。

本模块在入口处把 Responses 请求转换为 Chat Completions 请求转发给 CodeBuddy，
再把 CodeBuddy 返回的 Chat Completions SSE 反向转换为 Responses SSE。
"""
import json
import time
import uuid
import logging
from typing import Dict, Any, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Depends, Request, Header
from fastapi.responses import StreamingResponse

from .auth import authenticate
from .codebuddy_api_client import codebuddy_api_client
from .usage_stats_manager import usage_stats_manager
from .codebuddy_router import (
    CredentialManager,
    RequestProcessor,
    get_http_client,
    get_codebuddy_api_url,
    OpenAICompatibilityConverter,
    StreamResponseAggregator,
    parse_sse_line,
    SSE_HEADERS,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# --------------------------------------------------------------------------
# 请求转换：Responses API 请求体 -> Chat Completions 请求体
# --------------------------------------------------------------------------

def _content_to_text(content: Any) -> str:
    """把 Responses API 的 content（str 或 part 列表）折叠为纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("input_text", "output_text", "text"):
                    parts.append(part.get("text", ""))
                elif ptype == "input_image":
                    parts.append("[image]")
                elif ptype == "image_url":
                    parts.append(part.get("image_url", ""))
                else:
                    parts.append(json.dumps(part, ensure_ascii=False))
            else:
                parts.append(str(part))
        return "".join(parts)
    return str(content)


def _convert_tools(tools: Any) -> List[Dict[str, Any]]:
    """Responses 的 function tool（平铺字段）-> Chat Completions 的 function tool（嵌套 function）。"""
    if not tools:
        return []
    converted = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        t = dict(tool)
        if t.get("type") == "function":
            converted.append({
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description"),
                    "parameters": t.get("parameters"),
                },
            })
        else:
            converted.append(t)
    return converted


def _convert_tool_choice(tool_choice: Any) -> Any:
    """Responses 的 tool_choice（{type, name}）-> Chat Completions 的 tool_choice（{type, function:{name}}）。"""
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        return {"type": "function", "function": {"name": tool_choice.get("name", "")}}
    return tool_choice


def _input_to_messages(input_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Responses 的 input 数组 -> Chat Completions 的 messages 数组。"""
    messages: List[Dict[str, Any]] = []
    for item in input_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        role = item.get("role")

        if item_type == "message" or (item_type is None and role):
            # CodeBuddy 不接受 developer 角色，会返回 content_filter；转为 system
            if role == "developer":
                role = "system"
            messages.append({"role": role or "user", "content": _content_to_text(item.get("content"))})
        elif item_type == "function_call":
            call_id = item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:16]}"
            name = item.get("name", "")
            arguments = item.get("arguments", "")
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments, ensure_ascii=False)
            tc = {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": str(arguments)},
            }
            # 附加到上一条 assistant 消息（同一回合的多个工具调用）
            if messages and messages[-1].get("role") == "assistant":
                messages[-1].setdefault("tool_calls", []).append(tc)
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [tc]})
        elif item_type == "function_call_output":
            output = item.get("output", "")
            if isinstance(output, dict):
                output = json.dumps(output, ensure_ascii=False)
            messages.append({
                "role": "tool",
                "tool_call_id": item.get("call_id", ""),
                "content": str(output),
            })
    return messages


def responses_request_to_chat_payload(body: Dict[str, Any]) -> Dict[str, Any]:
    """把 Responses API 请求体转换为 CodeBuddy 可用的 Chat Completions 请求体。"""
    messages = _input_to_messages(body.get("input", []))

    instructions = body.get("instructions")
    if instructions:
        system_text = str(instructions)
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] = str(messages[0].get("content", "")) + "\n\n" + system_text
        else:
            messages.insert(0, {"role": "system", "content": system_text})

    payload: Dict[str, Any] = {
        "model": body.get("model", "auto-chat"),
        "messages": messages,
    }
    # 透传 Chat Completions 通用参数
    for key in ("temperature", "top_p", "stop", "presence_penalty", "frequency_penalty",
                "logit_bias", "user", "seed", "n"):
        if body.get(key) is not None:
            payload[key] = body[key]
    # Responses 用 max_output_tokens，映射为 Chat 的 max_tokens
    if body.get("max_output_tokens") is not None:
        payload["max_tokens"] = body["max_output_tokens"]
    tools = _convert_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
    if body.get("tool_choice") is not None:
        payload["tool_choice"] = _convert_tool_choice(body["tool_choice"])
    return payload


# --------------------------------------------------------------------------
# 流式响应转换：Chat Completions SSE -> Responses SSE
# --------------------------------------------------------------------------

class ResponsesSSEEncoder:
    """把 CodeBuddy 返回的 Chat Completions 增量块转换为 Responses API 流式事件。"""

    def __init__(self, request_body: Dict[str, Any]):
        self.response_id = "resp_" + uuid.uuid4().hex[:24]
        self.model = request_body.get("model", "auto-chat")
        self.created_at = int(time.time())
        self.seq = 0
        self.output_items: List[Dict[str, Any]] = []
        self.current: Optional[Dict[str, Any]] = None
        self.current_index = -1
        self.usage: Optional[Dict[str, Any]] = None

    # -- 内部工具 --

    def _bump_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _normalized_usage(self) -> Dict[str, Any]:
        """把 CodeBuddy 的 usage 规范为 Responses API 要求的完整结构。

        Codex 的 ResponseCompleted 要求 usage 必须含 input_tokens/output_tokens/total_tokens；
        若 CodeBuddy 流里没有 usage 块（self.usage 为 None）或字段缺失，补齐为 0，避免
        "failed to parse ResponseCompleted: missing field `input_tokens`"。
        """
        u = self.usage or {}
        return {
            "input_tokens": u.get("prompt_tokens") or 0,
            "output_tokens": u.get("completion_tokens") or 0,
            "total_tokens": u.get("total_tokens") or 0,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }

    def _response_snapshot(self, status: str = "in_progress") -> Dict[str, Any]:
        output = list(self.output_items)
        if self.current and self.current.get("added"):
            output.append(self.current["item"])
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "error": None,
            "incomplete_details": None,
            "model": self.model,
            "output": output,
            "parallel_tool_calls": True,
            "usage": self._normalized_usage(),
        }

    def _event(self, etype: str, extra: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "type": etype,
            "sequence_number": self._bump_seq(),
            "response": self._response_snapshot(),
            **extra,
        }

    # -- 事件序列 --

    def initial_events(self) -> List[Dict[str, Any]]:
        self.seq = 0
        return [
            {"type": "response.created", "sequence_number": 0, "response": self._response_snapshot("in_progress")},
            {"type": "response.in_progress", "sequence_number": 1, "response": self._response_snapshot("in_progress")},
        ]

    def _start_message(self) -> List[Dict[str, Any]]:
        self.current_index += 1
        item_id = "msg_" + uuid.uuid4().hex[:24]
        self.current = {
            "kind": "message",
            "item_id": item_id,
            "output_index": self.current_index,
            "text": "",
            "added": True,
            "item": {"type": "message", "id": item_id, "status": "in_progress", "role": "assistant", "content": []},
        }
        return [
            self._event("response.output_item.added", {"output_index": self.current_index, "item": self.current["item"]}),
            self._event("response.content_part.added", {
                "item_id": item_id,
                "output_index": self.current_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            }),
        ]

    def _start_function_call(self, call_id: str, name: str) -> List[Dict[str, Any]]:
        self.current_index += 1
        self.current = {
            "kind": "function_call",
            "call_id": call_id,
            "item_id": call_id,
            "output_index": self.current_index,
            "name": name,
            "args": "",
            "added": True,
            "item": {
                "type": "function_call",
                "id": call_id,
                "call_id": call_id,
                "name": name,
                "arguments": "",
                "status": "in_progress",
            },
        }
        return [self._event("response.output_item.added", {"output_index": self.current_index, "item": self.current["item"]})]

    def _close_current(self) -> List[Dict[str, Any]]:
        if not self.current:
            return []
        events: List[Dict[str, Any]] = []
        cur = self.current
        if cur["kind"] == "message":
            text = cur["text"]
            item_id = cur["item_id"]
            idx = cur["output_index"]
            events.append(self._event("response.output_text.done", {
                "item_id": item_id, "output_index": idx, "content_index": 0, "text": text,
            }))
            events.append(self._event("response.content_part.done", {
                "item_id": item_id, "output_index": idx, "content_index": 0,
                "part": {"type": "output_text", "text": text, "annotations": []},
            }))
            item = {
                "type": "message", "id": item_id, "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
            events.append(self._event("response.output_item.done", {"output_index": idx, "item": item}))
        else:
            args = cur["args"]
            name = cur["name"]
            item_id = cur["item_id"]
            idx = cur["output_index"]
            events.append(self._event("response.function_call_arguments.done", {
                "item_id": item_id, "output_index": idx, "arguments": args,
            }))
            item = {
                "type": "function_call", "id": item_id, "call_id": item_id,
                "name": name, "arguments": args, "status": "completed",
            }
            events.append(self._event("response.output_item.done", {"output_index": idx, "item": item}))
        self.output_items.append(item)
        self.current = None
        return events

    # -- 对外接口 --

    def feed_chunk(self, chunk: Dict[str, Any]) -> List[Dict[str, Any]]:
        """处理一个已转换为 OpenAI 格式的 chat completion 增量块，返回 Responses 事件。"""
        events: List[Dict[str, Any]] = []
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if not choices:
            return events
        choice = choices[0]
        delta = choice.get("delta") or {}
        content = delta.get("content")
        tool_calls = delta.get("tool_calls")
        finish_reason = choice.get("finish_reason")

        if content:
            if self.current is None or self.current["kind"] != "message":
                events += self._close_current()
                events += self._start_message()
            cur = self.current
            if cur is not None:  # _start_message() 之后必然已初始化
                cur["text"] += content
                cur["item"]["content"] = [{"type": "output_text", "text": cur["text"], "annotations": []}]
                events.append(self._event("response.output_text.delta", {
                    "item_id": cur["item_id"],
                    "output_index": cur["output_index"],
                    "content_index": 0,
                    "delta": content,
                }))

        if tool_calls:
            for tc in tool_calls:
                tc_id = tc.get("id")
                func = tc.get("function") or {}
                name = func.get("name") or ""
                args = func.get("arguments") or ""
                if tc_id:
                    if not (self.current and self.current["kind"] == "function_call"
                            and self.current["call_id"] == tc_id):
                        events += self._close_current()
                        events += self._start_function_call(tc_id, name)
                if self.current and self.current["kind"] == "function_call":
                    if name and not self.current["name"]:
                        self.current["name"] = name
                        self.current["item"]["name"] = name
                    if args:
                        self.current["args"] += args
                        self.current["item"]["arguments"] = self.current["args"]
                        events.append(self._event("response.function_call_arguments.delta", {
                            "item_id": self.current["item_id"],
                            "output_index": self.current["output_index"],
                            "delta": args,
                        }))

        if finish_reason:
            events += self._close_current()
        return events

    def finish(self) -> List[Dict[str, Any]]:
        """流结束时的收尾事件。"""
        events = self._close_current()
        events.append({
            "type": "response.completed",
            "sequence_number": self._bump_seq(),
            "response": self._response_snapshot("completed"),
        })
        return events

    def failed(self, message: str) -> List[Dict[str, Any]]:
        events = self._close_current()
        snapshot = self._response_snapshot("failed")
        snapshot["error"] = {"code": "server_error", "message": message, "param": None, "type": "server_error"}
        events.append({
            "type": "response.failed",
            "sequence_number": self._bump_seq(),
            "response": snapshot,
        })
        return events


# --------------------------------------------------------------------------
# 非流式响应转换：Chat Completions 聚合结果 -> Responses JSON
# --------------------------------------------------------------------------

def chat_completion_to_responses(aggregated: Dict[str, Any], request_body: Dict[str, Any]) -> Dict[str, Any]:
    """把 Chat Completions 聚合结果转换为 Responses API 的非流式 JSON。"""
    choices = aggregated.get("choices") or []
    message = (choices[0].get("message") or {}) if choices else {}
    content = message.get("content") or ""
    tool_calls = message.get("tool_calls") or []
    usage = aggregated.get("usage") or {}

    output: List[Dict[str, Any]] = []
    if content:
        output.append({
            "type": "message",
            "id": "msg_" + uuid.uuid4().hex[:24],
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": content, "annotations": []}],
        })
    for tc in tool_calls:
        output.append({
            "type": "function_call",
            "id": tc.get("id"),
            "call_id": tc.get("id"),
            "name": tc.get("function", {}).get("name", ""),
            "arguments": tc.get("function", {}).get("arguments", ""),
            "status": "completed",
        })
    return {
        "id": "resp_" + uuid.uuid4().hex[:24],
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "model": aggregated.get("model") or request_body.get("model", "auto-chat"),
        "output": output,
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": {"effort": None, "summary": None},
        "store": False,
        "temperature": request_body.get("temperature"),
        "text": {"format": {"type": "text"}},
        "tool_choice": request_body.get("tool_choice", "auto"),
        "tools": _convert_tools(request_body.get("tools")),
        "top_p": request_body.get("top_p"),
        "truncation": "disabled",
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        "user": request_body.get("user"),
        "metadata": {},
    }


# --------------------------------------------------------------------------
# 处理函数
# --------------------------------------------------------------------------

def _format_sse_event(event: Dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _handle_codebuddy_error(status_code: int, error_msg: str) -> None:
    logger.error(f"CodeBuddy API错误: {status_code} - {error_msg}")
    if status_code == 401:
        raise HTTPException(status_code=401, detail="CodeBuddy API authentication failed")
    elif status_code == 429:
        raise HTTPException(status_code=429, detail="CodeBuddy API rate limit exceeded")
    elif status_code >= 500:
        raise HTTPException(status_code=502, detail="CodeBuddy API server error")
    else:
        raise HTTPException(status_code=status_code, detail=f"CodeBuddy API error: {error_msg}")


async def handle_responses_stream(payload: Dict[str, Any], headers: Dict[str, str],
                                  request_body: Dict[str, Any]) -> StreamingResponse:
    """流式处理：CodeBuddy Chat Completions SSE -> Responses SSE 事件。"""
    client = await get_http_client()
    encoder = ResponsesSSEEncoder(request_body)

    async def generate():
        for ev in encoder.initial_events():
            yield _format_sse_event(ev)
        try:
            async with client.stream("POST", get_codebuddy_api_url(), json=payload, headers=headers) as response:
                if response.status_code != 200:
                    error_text = (await response.aread()).decode("utf-8", errors="ignore")
                    for ev in encoder.failed(f"CodeBuddy API error: {response.status_code} - {error_text}"):
                        yield _format_sse_event(ev)
                    return

                buffer = ""
                tool_call_index_map = {}
                done = False
                async for chunk in response.aiter_text(chunk_size=8192):
                    if not chunk:
                        continue
                    buffer += chunk
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        if not line.strip() or line.startswith(":"):
                            continue
                        if "[DONE]" in line:
                            done = True
                            break
                        chunk_data = parse_sse_line(line)
                        if chunk_data:
                            converted = OpenAICompatibilityConverter.convert_sse_chunk_to_openai_format(
                                chunk_data, tool_call_index_map
                            )
                            for ev in encoder.feed_chunk(converted):
                                yield _format_sse_event(ev)
                    if done:
                        break

                if buffer.strip():
                    chunk_data = parse_sse_line(buffer.strip())
                    if chunk_data:
                        converted = OpenAICompatibilityConverter.convert_sse_chunk_to_openai_format(
                            chunk_data, tool_call_index_map
                        )
                        for ev in encoder.feed_chunk(converted):
                            yield _format_sse_event(ev)

                for ev in encoder.finish():
                    yield _format_sse_event(ev)
        except Exception as e:
            logger.error(f"Responses 流式处理异常: {e}")
            for ev in encoder.failed(f"Stream error: {str(e)}"):
                yield _format_sse_event(ev)

    return StreamingResponse(generate(), media_type="text/event-stream", headers=SSE_HEADERS)


async def handle_responses_non_stream(payload: Dict[str, Any], headers: Dict[str, str],
                                      request_body: Dict[str, Any]) -> Dict[str, Any]:
    """非流式处理：聚合 CodeBuddy SSE 后转换为 Responses JSON。"""
    try:
        client = await get_http_client()
        response = await client.post(get_codebuddy_api_url(), json=payload, headers=headers)

        if response.status_code != 200:
            _handle_codebuddy_error(response.status_code, response.text)

        aggregator = StreamResponseAggregator()
        buffer = ""
        async for chunk in response.aiter_text():
            if not chunk:
                continue
            buffer += chunk
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                obj = parse_sse_line(line)
                if obj:
                    aggregator.process_chunk(obj)

        if buffer.strip():
            obj = parse_sse_line(buffer.strip())
            if obj:
                aggregator.process_chunk(obj)

        return chat_completion_to_responses(aggregator.finalize(), request_body)

    except httpx.TimeoutException:
        logger.error("CodeBuddy API 超时")
        raise HTTPException(status_code=504, detail="CodeBuddy API timeout")
    except httpx.NetworkError as e:
        logger.error(f"网络错误: {e}")
        raise HTTPException(status_code=502, detail=f"Network error: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Responses 非流式请求异常: {e}")
        raise HTTPException(status_code=500, detail=f"Request error: {str(e)}")


# --------------------------------------------------------------------------
# API Endpoints
# --------------------------------------------------------------------------

@router.post("/v1/chat/completions/responses")
@router.post("/v1/responses")
async def responses_completions(
    request: Request,
    x_conversation_id: Optional[str] = Header(None, alias="X-Conversation-ID"),
    x_conversation_request_id: Optional[str] = Header(None, alias="X-Conversation-Request-ID"),
    x_conversation_message_id: Optional[str] = Header(None, alias="X-Conversation-Message-ID"),
    x_request_id: Optional[str] = Header(None, alias="X-Request-ID"),
    _token: str = Depends(authenticate)
):
    """Responses API 端点 - 供新版 Codex CLI (wire_api=responses) 使用"""
    try:
        try:
            request_body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid JSON request body: {str(e)}")
        if not isinstance(request_body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        if not isinstance(request_body.get("input"), list):
            raise HTTPException(status_code=400, detail="'input' field is required and must be an array")

        credential = CredentialManager.get_valid_credential()

        headers = codebuddy_api_client.generate_codebuddy_headers(
            bearer_token=credential.get('bearer_token') or '',
            user_id=credential.get('user_id') or '',
            conversation_id=x_conversation_id,
            conversation_request_id=x_conversation_request_id,
            conversation_message_id=x_conversation_message_id,
            request_id=x_request_id
        )

        payload = responses_request_to_chat_payload(request_body)
        payload = RequestProcessor.prepare_payload(payload)

        messages = payload.get("messages") or []
        if not messages or all(msg.get("role") == "system" for msg in messages):
            raise HTTPException(status_code=400, detail="input must contain at least one user message")

        usage_stats_manager.record_model_usage(payload.get("model", "unknown"))

        if request_body.get("stream", False):
            return await handle_responses_stream(payload, headers, request_body)
        return await handle_responses_non_stream(payload, headers, request_body)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Responses API 错误: {e}")
        raise HTTPException(status_code=500, detail=f"内部服务器错误: {str(e)}")
