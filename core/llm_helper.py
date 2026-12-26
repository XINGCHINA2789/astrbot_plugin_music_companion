"""后台 LLM 调用封装（深度兼容以太 Aether Sandbox Hook 与 Antigravity ACP）。

核心兼容设计：
1. 优先走用户单独配置的轻量模型槽位（pick_provider_id / judge_provider_id / copy_provider_id），
   不占用昂贵的 ACP 主聊天模型；
2. 即使落回默认模型（可能是 agy_acp），开启 aether_acp_stateless_bg 时强制无状态隔离：
   - 不传主聊天 session_id、不传历史 contexts、不注入 func_tool、不挂主对话 abort_signal；
   - 后台结构化选歌/评分请求带清晰 JSON 后台标记，自然命中 Aether 的
     `_evaluate_gate_bypass -> bypass_background_utility`，绝不误入 tool_tunnel
     或污染 `_ACP_SYNTHETIC_REPLAY_CACHE`；
3. 自动清洗 `<think>...</think>` 与 Markdown 代码围栏，超限/异常严格 fail-open。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from . import TAG
from .config import MusicCompanionConfig

logger = logging.getLogger(TAG)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.IGNORECASE | re.DOTALL)


def clean_llm_text(raw: str) -> str:
    """剥离思考标签与首尾多余空白。"""
    text = _THINK_BLOCK_RE.sub("", str(raw or "")).strip()
    return text


def extract_json_object(raw: str) -> dict[str, Any] | None:
    """从模型输出中健壮提取首个 JSON 对象（兼容思考块与代码块围栏）。"""
    cleaned = clean_llm_text(raw)
    if not cleaned:
        return None
    m = _CODE_FENCE_RE.search(cleaned)
    candidate = m.group(1).strip() if m else cleaned
    for text in (candidate, cleaned):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(text[start : end + 1])
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
    return None


def _extract_response_text(resp: Any) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    for attr in ("completion_text", "text", "content"):
        val = getattr(resp, attr, None)
        if isinstance(val, str) and val.strip():
            return val
    return str(resp)


async def resolve_host_persona_prompt(context: Any) -> str:
    """在独立模式（无 PC）下尽量读取 AstrBot 宿主默认人格提示词（严格 fail-open）。"""
    if context is None:
        return ""
    pm = getattr(context, "persona_manager", None)
    if pm is None:
        return ""
    for method_name in ("get_default_persona_v3", "get_default_persona"):
        fn = getattr(pm, method_name, None)
        if not callable(fn):
            continue
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, dict):
                prompt = str(res.get("prompt") or res.get("system_prompt") or "").strip()
                if prompt:
                    return prompt[:1600]
            else:
                prompt = str(
                    getattr(res, "system_prompt", "") or getattr(res, "prompt", "") or ""
                ).strip()
                if prompt:
                    return prompt[:1600]
        except Exception:
            continue
    return ""


async def invoke_stateless_llm(
    context: Any,
    config: MusicCompanionConfig,
    *,
    prompt: str,
    system_prompt: str = "",
    provider_id: str = "",
    expect_json: bool = False,
) -> str | None:
    """无状态调用后台 LLM（严格隔离主会话、兼容以太 Hook 与 ACP 缓存、fail-open）。"""
    if context is None:
        return None

    eff_sys = system_prompt.strip()
    if expect_json and config.aether_acp_stateless_bg:
        # 明确后台结构化 JSON 任务语义，确保 Aether 识别为 background utility 走直通
        bg_guard = (
            "[Background Utility Task: Structured JSON Classification/Scoring] "
            "仅返回严格 JSON 对象，不要输出多余解释。"
        )
        eff_sys = f"{bg_guard}\n{eff_sys}".strip()

    timeout_s = float(max(5, int(config.llm_timeout_s)))

    # 路径 1：优先走 AstrBot 标准 context.llm_generate（支持按 chat_provider_id 指定独立槽位）
    llm_gen = getattr(context, "llm_generate", None)
    if callable(llm_gen):
        eff_pid = provider_id.strip()
        if not eff_pid:
            get_prov = getattr(context, "get_using_provider", None)
            if callable(get_prov):
                try:
                    prov = get_prov()
                    if prov is not None:
                        meta = getattr(prov, "meta", None)
                        if callable(meta):
                            eff_pid = str(getattr(meta(), "id", "") or "").strip()
                        if not eff_pid:
                            eff_pid = str(
                                getattr(prov, "provider_id", "") or getattr(prov, "id", "") or ""
                            ).strip()
                except Exception:
                    eff_pid = ""
        if eff_pid:
            try:
                resp = await asyncio.wait_for(
                    llm_gen(
                        chat_provider_id=eff_pid,
                        prompt=prompt,
                        system_prompt=eff_sys,
                        contexts=[],
                    ),
                    timeout=timeout_s,
                )
                text = clean_llm_text(_extract_response_text(resp))
                if text:
                    return text
            except Exception as exc:
                logger.debug("%s llm_generate(%s) 失败，尝试回退：%s", TAG, eff_pid, exc)

    # 路径 2：直接按 provider.text_chat 无状态调用（显式 session_id=None, contexts=[], func_tool=None）
    prov = None
    if provider_id.strip():
        by_id = getattr(context, "get_provider_by_id", None)
        if callable(by_id):
            try:
                prov = by_id(provider_id.strip())
            except Exception:
                prov = None
    if prov is None:
        get_prov = getattr(context, "get_using_provider", None)
        if callable(get_prov):
            try:
                prov = get_prov()
            except Exception:
                prov = None
    if prov is None or not callable(getattr(prov, "text_chat", None)):
        return None

    try:
        resp = await asyncio.wait_for(
            prov.text_chat(
                prompt=prompt,
                session_id=None,
                contexts=[],
                system_prompt=eff_sys,
                func_tool=None,
            ),
            timeout=timeout_s,
        )
        text = clean_llm_text(_extract_response_text(resp))
        return text or None
    except Exception as exc:
        logger.debug("%s 后台无状态 text_chat 调用失败（fail-open）：%s", TAG, exc)
        return None
