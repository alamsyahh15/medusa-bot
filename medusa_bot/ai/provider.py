import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp

from ..config import AI_API_KEY, AI_BASE_URL, AI_HTTP_TIMEOUT_SECONDS, get_ai_global_config


@dataclass
class ToolCallRequest:
    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    raw_turn: Any = None


def _to_gemini_tools(tool_defs: list[dict]) -> list[dict]:
    declarations = []
    for td in tool_defs:
        declarations.append(
            {
                "name": td["name"],
                "description": td["description"],
                "parameters": td.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return [{"functionDeclarations": declarations}]


def _to_openai_tools(tool_defs: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": td["name"],
                "description": td["description"],
                "parameters": td.get("parameters") or {"type": "object", "properties": {}},
            },
        }
        for td in tool_defs
    ]


class LLMClient:
    """
    Provider-agnostic async LLM client over aiohttp (zero extra pip dependencies).
    Defaults to Google Gemini API (generativelanguage.googleapis.com/v1beta) with Gemini 3.5 thinkingLevel=MINIMAL.
    """

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def generate(
        self,
        system_prompt: str,
        messages: list[dict],
        tool_defs: list[dict],
        extra_turns: Optional[list[Any]] = None,
    ) -> LLMResponse:
        cfg = get_ai_global_config()
        provider = str(cfg.get("provider") or "gemini").lower()
        model_name = str(cfg.get("model_name") or "gemini-3.5-flash-lite").strip()

        if provider == "openai_compatible":
            return await self._call_openai_compatible(
                model_name=model_name,
                system_prompt=system_prompt,
                messages=messages,
                tool_defs=tool_defs,
                extra_turns=extra_turns or [],
            )
        return await self._call_gemini(
            model_name=model_name,
            system_prompt=system_prompt,
            messages=messages,
            tool_defs=tool_defs,
            extra_turns=extra_turns or [],
        )

    async def _post_json_with_retry(self, url: str, headers: dict, payload: dict) -> dict:
        timeout = aiohttp.ClientTimeout(total=AI_HTTP_TIMEOUT_SECONDS)
        last_error: Optional[Exception] = None
        for attempt in range(2):
            try:
                async with self.session.post(url, headers=headers, json=payload, timeout=timeout) as resp:
                    if resp.status in (429, 500, 502, 503, 504) and attempt == 0:
                        await asyncio.sleep(1.2)
                        continue
                    body_text = await resp.text()
                    if resp.status >= 400:
                        compact_body = " ".join(body_text.split())[:400]
                        raise RuntimeError(f"LLM HTTP {resp.status} ({url}): {compact_body}")
                    return json.loads(body_text)
            except Exception as e:
                last_error = e
                if attempt == 0:
                    await asyncio.sleep(0.8)
                    continue
                raise
        raise RuntimeError(f"LLM call failed: {last_error}")

    async def _call_gemini(
        self,
        model_name: str,
        system_prompt: str,
        messages: list[dict],
        tool_defs: list[dict],
        extra_turns: list[Any],
    ) -> LLMResponse:
        base = AI_BASE_URL or "https://generativelanguage.googleapis.com/v1beta"
        url = f"{base}/models/{model_name}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": AI_API_KEY,
        }

        contents = []
        for msg in messages:
            role = "model" if msg.get("role") == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": str(msg.get("content") or "")}]})

        for turn in extra_turns:
            if isinstance(turn, dict) and "role" in turn and "parts" in turn:
                contents.append(turn)

        max_out_tokens = max(80, min(400, int(os.getenv("AI_MAX_OUTPUT_TOKENS", "160") or 160)))
        generation_config: dict[str, Any] = {
            "temperature": 0.25,
            "maxOutputTokens": max_out_tokens,
        }
        model_lower = model_name.lower()
        if model_lower.startswith(("gemini-3", "gemini-4")):
            thinking_level = os.getenv("AI_THINKING_LEVEL", "MINIMAL").strip().upper() or "MINIMAL"
            generation_config["thinkingConfig"] = {
                "thinkingLevel": thinking_level,
                "includeThoughts": False,
            }
        elif model_lower.startswith("gemini-2.5"):
            generation_config["thinkingConfig"] = {
                "thinkingBudget": 0,
                "includeThoughts": False,
            }

        payload: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": generation_config,
        }
        if tool_defs:
            payload["tools"] = _to_gemini_tools(tool_defs)

        data = await self._post_json_with_retry(url, headers, payload)
        candidates = data.get("candidates") or []
        content_obj = (candidates[0].get("content") or {}) if candidates else {}
        parts = content_obj.get("parts") or []

        text_chunks = []
        tool_calls: list[ToolCallRequest] = []
        for idx, part in enumerate(parts):
            if isinstance(part, dict):
                if part.get("thought"):
                    continue
                if "text" in part and part["text"]:
                    text_chunks.append(str(part["text"]))
                elif "functionCall" in part and isinstance(part["functionCall"], dict):
                    fc = part["functionCall"]
                    tool_calls.append(
                        ToolCallRequest(
                            call_id=f"gemini_call_{idx}_{fc.get('name', 'tool')}",
                            name=str(fc.get("name") or ""),
                            arguments=fc.get("args") if isinstance(fc.get("args"), dict) else {},
                        )
                    )

        usage = data.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        cached_tokens = int(usage.get("cachedContentTokenCount") or 0)
        completion_tokens = int(usage.get("candidatesTokenCount") or 0) + int(
            usage.get("thoughtsTokenCount") or 0
        )
        return LLMResponse(
            text="\n".join(text_chunks).strip(),
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            cached_tokens=min(prompt_tokens, max(0, cached_tokens)),
            completion_tokens=completion_tokens,
            raw_turn={"role": "model", "parts": parts} if parts else None,
        )

    async def _call_openai_compatible(
        self,
        model_name: str,
        system_prompt: str,
        messages: list[dict],
        tool_defs: list[dict],
        extra_turns: list[Any],
    ) -> LLMResponse:
        base = AI_BASE_URL or "https://api.openai.com/v1"
        url = f"{base}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {AI_API_KEY}",
        }

        oa_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            oa_messages.append(
                {
                    "role": "assistant" if msg.get("role") == "assistant" else "user",
                    "content": str(msg.get("content") or ""),
                }
            )
        for turn in extra_turns:
            if isinstance(turn, dict):
                oa_messages.append(turn)

        max_out_tokens = max(80, min(400, int(os.getenv("AI_MAX_OUTPUT_TOKENS", "160") or 160)))
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": oa_messages,
            "temperature": 0.25,
            "max_tokens": max_out_tokens,
        }
        if tool_defs:
            payload["tools"] = _to_openai_tools(tool_defs)
            payload["tool_choice"] = "auto"

        data = await self._post_json_with_retry(url, headers, payload)
        choices = data.get("choices") or []
        msg_obj = (choices[0].get("message") or {}) if choices else {}

        text = str(msg_obj.get("content") or "").strip()
        tool_calls: list[ToolCallRequest] = []
        for tc in msg_obj.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                parsed_args = {}
            tool_calls.append(
                ToolCallRequest(
                    call_id=str(tc.get("id") or fn.get("name") or "call"),
                    name=str(fn.get("name") or ""),
                    arguments=parsed_args if isinstance(parsed_args, dict) else {},
                )
            )

        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        prompt_details = usage.get("prompt_tokens_details") or {}
        cached_tokens = int(
            prompt_details.get("cached_tokens")
            or usage.get("prompt_cache_hit_tokens")
            or 0
        )
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            cached_tokens=min(prompt_tokens, max(0, cached_tokens)),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            raw_turn=msg_obj if msg_obj else None,
        )


def build_tool_result_turns(
    provider: str,
    assistant_raw_turn: Any,
    tool_results: list[tuple[ToolCallRequest, dict]],
) -> list[dict]:
    if provider == "openai_compatible":
        turns = []
        if isinstance(assistant_raw_turn, dict):
            turns.append(assistant_raw_turn)
        for call, result in tool_results:
            turns.append(
                {
                    "role": "tool",
                    "tool_call_id": call.call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
        return turns

    turns = []
    if isinstance(assistant_raw_turn, dict):
        turns.append(assistant_raw_turn)
    response_parts = [
        {
            "functionResponse": {
                "name": call.name,
                "response": {"result": result},
            }
        }
        for call, result in tool_results
    ]
    turns.append({"role": "user", "parts": response_parts})
    return turns
