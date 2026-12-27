"""PC（Private Companion）与 MC（Memory Companion）零侵入伴侣桥接层。

对标 video_watch/companion/bridge.py 的核心设计：
- 零硬依赖反射发现 PC（UnifiedCompanionExtensionAPI）与 MC（record_persona_life），
  未安装任何伴侣插件时 100% 静默降级为普通用户独立模式；
- 主动联系双轨投递：
  - Path 1A（有 PC）：核验 proactive.contact 授权 → 提交推歌主动意图，由 PC 主对话链
    自然复用主会话与 ACP 缓存生成角色推荐语；支持 wait_for_companion_delivery
    零孤儿确认后再附发无加密母带文件/音乐卡片！
  - Path 1B（无 PC / force_standalone）：自动调用无状态 LLM + AstrBot 默认人格写推荐语，
    通过 context.send_message 推送至已登记目标会话 UMO；
- 记忆与活动闭环（带幂等 external_event_id + 每日写入上限）：
  - W2：PC application.memory_push（PUSH_PERSONA_LIFE）→ 自动桥接进 MC memories；
  - W3：PC application.role_life（RoleActivity ACTIVE → COMPLETED）；
  - 独立兜底：无 PC 但装了 MC 时直连 memory_companion.record_persona_life。
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import importlib
import inspect
import logging
import sys
from dataclasses import dataclass, field
from typing import Any

from . import PLUGIN_NAME, SOURCE_LABELS, TAG
from .config import MusicCompanionConfig, is_unlimited_cap
from .llm_helper import invoke_stateless_llm, resolve_host_persona_prompt
from .store import MusicCompanionStore, SongCandidate

logger = logging.getLogger(TAG)

_PC_MODULE_CANDIDATES = (
    "data.plugins.astrbot_plugin_private_companion.main",
    "astrbot_plugin_private_companion.main",
)


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


@dataclass(slots=True)
class ProactiveTextResult:
    """角色主动文案投递结果（用于零孤儿顺序控制后续文件/卡片发送）。"""

    accepted: bool
    channel: str
    reason: str
    confirmed_umos: list[str] = field(default_factory=list)
    rendered_text: str = ""


@dataclass(slots=True)
class MemoryWriteResult:
    """PC W2/W3 与 MC 记忆写入结果。"""

    ok: bool = False
    w2_pushed: bool = False
    w3_recorded: bool = False
    mc_direct_pushed: bool = False
    status: str = ""
    external_event_id: str = ""


class MusicCompanionBridge:
    """PC 与 MC 零侵入桥接器（支持未安装伴侣插件时的全自动通用降级）。"""

    def __init__(
        self,
        context: Any,
        config: MusicCompanionConfig,
        store: MusicCompanionStore,
        *,
        pc_api_override: Any = None,
        mc_bridge_override: Any = None,
    ) -> None:
        self._context = context
        self.config = config
        self._store = store
        self._pc_api_override = pc_api_override
        self._mc_bridge_override = mc_bridge_override

    # ──────────── 零硬依赖反射发现 ────────────
    def discover_pc_api(self) -> Any | None:
        """发现运行中的 private_companion UnifiedCompanionExtensionAPI。"""
        if self.config.companion_mode == "force_standalone":
            return None
        if self._pc_api_override is not None:
            return self._pc_api_override

        ctx = self._context
        if ctx is not None:
            getter = getattr(ctx, "get_registered_star", None)
            if callable(getter):
                for name in ("astrbot_plugin_private_companion", "private_companion"):
                    try:
                        meta = getter(name)
                    except Exception:
                        continue
                    star = getattr(meta, "star_cls", None) if meta is not None else None
                    api = self._extract_pc_api_from_obj(star)
                    if api is not None:
                        return api

            list_stars = getattr(ctx, "get_all_stars", None)
            if callable(list_stars):
                try:
                    for meta in list_stars() or ():
                        star = getattr(meta, "star_cls", None)
                        api = self._extract_pc_api_from_obj(star)
                        if api is not None:
                            return api
                except Exception:
                    pass

        for mod_name in _PC_MODULE_CANDIDATES:
            mod = sys.modules.get(mod_name)
            if mod is not None:
                api = self._extract_pc_api_from_obj(mod)
                if api is not None:
                    return api
        return None

    @staticmethod
    def _extract_pc_api_from_obj(obj: Any) -> Any | None:
        if obj is None:
            return None
        for attr in ("extension_api", "companion_extension_api", "unified_extension_api", "_extension_api"):
            cand = getattr(obj, attr, None)
            if cand is not None and callable(getattr(cand, "mobile_target_context", None)):
                return cand
        getter = getattr(obj, "get_extension_api", None)
        if callable(getter):
            try:
                cand = getter()
                if cand is not None and callable(getattr(cand, "mobile_target_context", None)):
                    return cand
            except Exception:
                pass
        return None

    @staticmethod
    def _import_pc_v2_module(api: Any, suffix: str) -> Any | None:
        cls_mod = getattr(type(api), "__module__", "")
        prefixes: list[str] = []
        for marker in (".companion_v2.", ".astrbot_host."):
            if marker in cls_mod:
                base = cls_mod.split(marker, 1)[0]
                prefixes.append(f"{base}.companion_v2")
        prefixes.extend(
            [
                "data.plugins.astrbot_plugin_private_companion.companion_v2",
                "astrbot_plugin_private_companion.companion_v2",
            ]
        )
        for prefix in dict.fromkeys(prefixes):
            try:
                return importlib.import_module(f"{prefix}.{suffix}")
            except Exception:
                continue
        return None

    def discover_mc_bridge(self) -> Any | None:
        """发现运行中的 memory_companion（支持 record_persona_life）。"""
        if self._mc_bridge_override is not None:
            return self._mc_bridge_override
        ctx = self._context
        if ctx is None:
            return None
        getter = getattr(ctx, "get_registered_star", None)
        if callable(getter):
            for name in ("astrbot_plugin_memory_companion", "memory_companion"):
                try:
                    meta = getter(name)
                except Exception:
                    continue
                star = getattr(meta, "star_cls", None) if meta is not None else None
                for cand in (getattr(star, "memory_companion", None), star):
                    if cand is not None and callable(getattr(cand, "record_persona_life", None)):
                        return cand
        list_stars = getattr(ctx, "get_all_stars", None)
        if callable(list_stars):
            try:
                for meta in list_stars() or ():
                    star = getattr(meta, "star_cls", None)
                    for cand in (getattr(star, "memory_companion", None), star):
                        if cand is not None and callable(getattr(cand, "record_persona_life", None)):
                            return cand
            except Exception:
                pass
        return None

    def _list_pc_target_ids(self, api: Any) -> list[str]:
        """从 PC 扩展 API 提取已绑定的私聊目标 ID 列表。"""
        ids: list[str] = []
        if self.config.owner_user_ids:
            ids.extend(self.config.owner_user_ids)
        for attr in ("list_target_user_ids", "target_user_ids", "list_targets"):
            fn = getattr(api, attr, None)
            if callable(fn):
                try:
                    raw = fn()
                    for item in raw or ():
                        val = str(getattr(item, "user_id", item) or "").strip()
                        if val and val not in ids:
                            ids.append(val)
                except Exception:
                    continue
            elif isinstance(fn, (list, tuple, set)):
                for item in fn:
                    val = str(item or "").strip()
                    if val and val not in ids:
                        ids.append(val)
        return ids

    async def get_pc_role_status(self) -> dict[str, bool] | None:
        """读取 PC 角色当前状态（睡眠/忙碌/勿扰/冷却），无 PC 返回 None。"""
        api = self.discover_pc_api()
        if api is None:
            return None
        target_ids = self._list_pc_target_ids(api)
        if not target_ids:
            return None
        resolve_ctx = getattr(api, "mobile_target_context", None)
        if not callable(resolve_ctx):
            return None
        try:
            triple = resolve_ctx(target_ids[0])
        except Exception:
            return None
        if not (isinstance(triple, tuple) and len(triple) == 3):
            return None
        _session, application, target_ctx = triple

        sleeping = False
        dnd = False
        busy = False
        share_cooldown = False

        # 尽量只读探查角色状态与冷却（严格 fail-open，字段缺失按 False 处理）
        role_state_fn = getattr(application, "role_state_snapshot", None) or getattr(
            api, "role_state_snapshot", None
        )
        if callable(role_state_fn):
            try:
                snap = role_state_fn(target_ctx)
                if inspect.isawaitable(snap):
                    snap = await snap
                if isinstance(snap, dict):
                    sleeping = bool(snap.get("sleeping") or snap.get("is_sleeping"))
                    dnd = bool(snap.get("dnd") or snap.get("do_not_disturb"))
                    busy = bool(snap.get("busy") or snap.get("foreground_busy"))
                    share_cooldown = bool(snap.get("share_cooldown") or snap.get("in_cooldown"))
            except Exception:
                pass

        return {
            "sleeping": sleeping,
            "dnd": dnd,
            "busy": busy,
            "share_cooldown": share_cooldown,
        }

    # ──────────── 主动联系双轨投递（Path 1A PC / Path 1B 通用独立） ────────────
    def _build_pc_share_summary(
        self,
        song: SongCandidate,
        *,
        taste_reason: str,
        quality_label: str,
        carrier_will_follow: bool,
    ) -> str:
        src_cn = SOURCE_LABELS.get(song.source, song.source)
        bits = [f"我刚在{src_cn}听了一首歌想分享给对方：《{song.name}》- {song.artist}"]
        if song.album:
            bits.append(f"专辑《{song.album}》")
        if quality_label:
            bits.append(f"音质 {quality_label}")
        if taste_reason:
            bits.append(f"打动我的点：{taste_reason}")
        if carrier_will_follow:
            bits.append("稍后会直接把无加密音乐文件或音乐卡片发过去，请用自然口语聊几句推荐理由，无需重复粘贴裸链接。")
        else:
            url = song.canonical_url()
            if url and self.config.include_url_in_text:
                bits.append(f"歌曲链接：{url}")
        return "；".join(bits)

    async def submit_proactive_text(
        self,
        song: SongCandidate,
        *,
        taste_reason: str = "",
        quality_label: str = "",
        carrier_will_follow: bool = False,
        target_umos_override: list[str] | None = None,
    ) -> ProactiveTextResult:
        """执行主动推歌文案投递：优先走 PC 主对话链（天然复用主会话与 ACP 缓存），无 PC 降级独立模式。"""
        api = self.discover_pc_api()
        if api is not None:
            res = await self._submit_via_pc(
                api,
                song,
                taste_reason=taste_reason,
                quality_label=quality_label,
                carrier_will_follow=carrier_will_follow,
            )
            # 当 PC 已就绪且绑定了目标（非 no_pc_targets）时，严格尊重 PC 治理/冷却/送达结果，
            # 绝不偷偷降级到独立小模型抢发 OOC 气泡；仅无 PC 或未配对目标时走通用降级。
            if (
                res.accepted
                or self.config.companion_mode == "pc_only"
                or res.reason != "no_pc_targets"
            ):
                return res

        return await self._submit_via_standalone(
            song,
            taste_reason=taste_reason,
            quality_label=quality_label,
            carrier_will_follow=carrier_will_follow,
            target_umos_override=target_umos_override,
        )

    async def _submit_via_pc(
        self,
        api: Any,
        song: SongCandidate,
        *,
        taste_reason: str,
        quality_label: str,
        carrier_will_follow: bool,
    ) -> ProactiveTextResult:
        target_ids = self._list_pc_target_ids(api)
        if not target_ids:
            return ProactiveTextResult(accepted=False, channel="private_companion", reason="no_pc_targets")

        resolve_ctx = getattr(api, "mobile_target_context", None)
        if not callable(resolve_ctx):
            return ProactiveTextResult(
                accepted=False, channel="private_companion", reason="mobile_target_context_unavailable"
            )

        summary = self._build_pc_share_summary(
            song,
            taste_reason=taste_reason,
            quality_label=quality_label,
            carrier_will_follow=carrier_will_follow,
        )
        confirmed_umos: list[str] = []
        last_reason = "proactive_rejected"

        for uid in target_ids:
            try:
                triple = resolve_ctx(uid)
            except Exception:
                continue
            if not (isinstance(triple, tuple) and len(triple) == 3):
                continue
            _session, application, target_ctx = triple
            proactive = getattr(application, "proactive", None)
            if proactive is None:
                continue

            # 校验 proactive.contact 授权（若 PC 暴露了检查器）
            auth_check = getattr(proactive, "is_authorized", None)
            if callable(auth_check):
                try:
                    ok_auth = auth_check(target_ctx)
                    if inspect.isawaitable(ok_auth):
                        ok_auth = await ok_auth
                    if not ok_auth:
                        last_reason = "proactive_denied"
                        continue
                except Exception:
                    pass

            # 提交主动联系意图：
            # 1) 优先走 private_companion 7.x 真实原生 v2 契约（SourceRecord -> Opportunity -> Thought -> ContactIntent -> proactive.contact）
            # 2) 若为轻量/Mock 适配器则走 submit_external_share 兼容接口
            contact_id = ""
            accepted = False
            payload = {
                "source_plugin": PLUGIN_NAME,
                "kind": "music_recommend",
                "song": song.to_compact_dict(),
                "summary": summary,
                "taste_reason": taste_reason,
            }
            sources_port = getattr(proactive, "sources", None)
            contact_fn = getattr(proactive, "contact", None)
            simple_submit_fn = getattr(proactive, "submit_external_share", None)

            if sources_port is not None and callable(contact_fn):
                try:
                    accepted, contact_id, last_reason = await self._submit_via_pc_v2_native(
                        api=api,
                        application=application,
                        target_ctx=target_ctx,
                        song=song,
                        summary=summary,
                        payload=payload,
                        uid=uid,
                    )
                except Exception as exc:
                    logger.warning("%s PC v2 原生 proactive.contact 失败：%s", TAG, exc)
                    last_reason = f"pc_v2_contact_error:{type(exc).__name__}"
                    continue
            elif callable(simple_submit_fn):
                try:
                    res = simple_submit_fn(context=target_ctx, summary=summary, payload=payload)
                    if inspect.isawaitable(res):
                        res = await res
                    if isinstance(res, dict):
                        accepted = bool(res.get("accepted", True))
                        contact_id = str(res.get("contact_id") or "")
                        last_reason = str(res.get("reason") or ("ok" if accepted else "rejected"))
                    else:
                        accepted = bool(getattr(res, "accepted", res is not False))
                        contact_id = str(getattr(res, "contact_id", "") or "")
                        last_reason = str(getattr(res, "reason", "ok" if accepted else "rejected"))
                except Exception as exc:
                    logger.debug("%s PC proactive 提交失败：%s", TAG, exc)
                    last_reason = f"pc_submit_error:{type(exc).__name__}"
                    continue
            else:
                continue

            if not accepted:
                continue

            # 零孤儿送达等待：确认 PC 主对话文案真正发出，再附发大文件/音乐卡
            if self.config.zero_orphan_ordering and contact_id:
                wait_fn = getattr(proactive, "wait_for_delivery", None) or getattr(
                    api, "wait_for_companion_delivery", None
                )
                if callable(wait_fn):
                    try:
                        w_res = wait_fn(
                            uid,
                            contact_id,
                            timeout_s=self.config.companion_delivery_wait_s,
                        )
                        if inspect.isawaitable(w_res):
                            w_res = await w_res
                        delivered_flag = (
                            bool(w_res.get("delivered"))
                            if isinstance(w_res, dict)
                            else bool(getattr(w_res, "delivered", True))
                        )
                        if not delivered_flag:
                            last_reason = "companion_delivery_not_confirmed"
                            continue
                    except Exception:
                        pass

            # 从 target_ctx 还原 UMO 供后续载体附发
            scope = getattr(target_ctx, "scope", None)
            plat = str(getattr(scope, "platform", "") or "aiocqhttp")
            native_id = str(getattr(scope, "native_scope_id", "") or uid)
            confirmed_umos.append(f"{plat}:FriendMessage:{native_id}")

        if confirmed_umos:
            return ProactiveTextResult(
                accepted=True,
                channel="private_companion",
                reason="pc_delivered",
                confirmed_umos=confirmed_umos,
                rendered_text=summary,
            )
        return ProactiveTextResult(accepted=False, channel="private_companion", reason=last_reason)

    async def _resolve_pc_role_instruction(
        self, *, api: Any, application: Any, target_ctx: Any
    ) -> str:
        """按 private_companion 7.x 契约提取当前绑定角色的原始 role_instruction。"""
        controller = getattr(api, "controller", None)
        native_ext = getattr(controller, "native_extensions", None) if controller is not None else None
        persona_guard = getattr(native_ext, "persona_guard", None) if native_ext is not None else None
        if callable(persona_guard):
            try:
                persona = persona_guard(target_ctx.scope, getattr(target_ctx, "role_binding", None))
                if inspect.isawaitable(persona):
                    persona = await persona
                if isinstance(persona, dict):
                    prompt = str(persona.get("prompt") or "").strip()
                    if prompt:
                        return prompt
            except Exception as exc:
                logger.warning("%s PC persona_guard 提取角色指令失败（尝试兜底）：%s", TAG, exc)

        schedule = getattr(application, "contact_schedule", None)
        latest_fn = getattr(schedule, "latest_conversation", None) if schedule is not None else None
        if callable(latest_fn):
            try:
                latest = latest_fn(target_ctx)
                if inspect.isawaitable(latest):
                    latest = await latest
                raw_prompt = (
                    latest.get("role_instruction")
                    if isinstance(latest, dict)
                    else getattr(latest, "role_instruction", "")
                )
                if isinstance(raw_prompt, str) and raw_prompt.strip():
                    return raw_prompt.strip()
            except Exception as exc:
                logger.warning("%s PC contact_schedule 提取角色指令失败：%s", TAG, exc)

        fallback = await resolve_host_persona_prompt(self._context)
        return fallback or "你是一个温暖自然、热爱音乐的陪伴者。"

    async def _submit_via_pc_v2_native(
        self,
        *,
        api: Any,
        application: Any,
        target_ctx: Any,
        song: SongCandidate,
        summary: str,
        payload: dict[str, Any],
        uid: str,
    ) -> tuple[bool, str, str]:
        """对齐 private_companion 7.x 原生 SourceRecord + Opportunity + ContactIntent 契约。"""
        import json as _json

        pro_mod = self._import_pc_v2_module(api, "proactive.models")
        contact_mod = self._import_pc_v2_module(api, "proactive.contact_models")
        src_mod = self._import_pc_v2_module(api, "sources.models")
        ref_mod = self._import_pc_v2_module(api, "foundation.refs")
        gov_mod = self._import_pc_v2_module(api, "governance.models")
        exec_mod = self._import_pc_v2_module(api, "execution.models")
        contact_intent_cls = getattr(contact_mod, "ContactIntent", None) or getattr(
            pro_mod, "ContactIntent", None
        )
        gov_state_cls = getattr(src_mod, "GovernanceState", None) or getattr(
            gov_mod, "GovernanceState", None
        )
        if not (pro_mod and contact_intent_cls and src_mod and ref_mod and gov_state_cls):
            return False, "", "pc_v2_modules_unavailable"

        # 核对私聊授权（非私聊或被 PC 拒绝则跳过）
        denied_fn = getattr(application.proactive, "proactive_denied", None)
        at = datetime.datetime.now(datetime.timezone.utc)
        if callable(denied_fn):
            try:
                denied = denied_fn(target_ctx, at=at)
                if inspect.isawaitable(denied):
                    denied = await denied
                if denied:
                    return False, "", "proactive_denied"
            except TypeError:
                try:
                    denied = denied_fn(target_ctx)
                    if inspect.isawaitable(denied):
                        denied = await denied
                    if denied:
                        return False, "", "proactive_denied"
                except Exception:
                    pass
            except Exception:
                pass

        role_instruction = await self._resolve_pc_role_instruction(
            api=api, application=application, target_ctx=target_ctx
        )
        if len(role_instruction) > 65000:
            role_instruction = role_instruction[:65000]

        expires_at = at + datetime.timedelta(hours=2)
        encode_fn = getattr(exec_mod, "encode", None) if exec_mod is not None else None
        digest_fn = getattr(exec_mod, "digest", None) if exec_mod is not None else None
        payload_json = (
            encode_fn(payload)
            if callable(encode_fn)
            else _json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )
        content_hash = (
            digest_fn(payload_json)
            if callable(digest_fn)
            else hashlib.sha256(str(payload_json).encode("utf-8")).hexdigest()
        )
        ctx_key = str(getattr(target_ctx, "key", None) or uid)
        seed = _sha256_short(f"{ctx_key}:{song.song_key}:{at.isoformat()}")
        source_id = f"music-share-{seed}"

        # 兼容 PC 7.x SourceRef(owner=...) 与旧/测试桩 SourceRef(source_type=...)
        src_ref_params = inspect.signature(ref_mod.SourceRef).parameters
        src_ref_kw: dict[str, Any] = {
            "source_id": source_id,
            "scope": target_ctx.scope,
            "version": ref_mod.VersionRef(f"music-{seed}", 1),
            "issued_at": at,
            "expires_at": expires_at,
        }
        if "owner" in src_ref_params:
            src_ref_kw["owner"] = "music_companion"
        elif "source_type" in src_ref_params:
            src_ref_kw["source_type"] = "external.music_share"
        source_ref = ref_mod.SourceRef(**src_ref_kw)

        source_record = src_mod.SourceRecord(
            reference=source_ref,
            audience=target_ctx.audience,
            content_hash=content_hash,
            payload=payload_json,
            state=gov_state_cls.ACTIVE,
            governance_revision=1,
        )
        pub_res = application.proactive.sources.publish(source_record, observed_at=at)
        if inspect.isawaitable(pub_res):
            pub_res = await pub_res
        if hasattr(pub_res, "is_success") and not pub_res.is_success:
            return False, "", "source_publish_failed"

        opportunity = pro_mod.Opportunity(f"music-opp-{seed}", target_ctx.scope, at, expires_at)
        evidence = pro_mod.EvidenceSnapshot(target_ctx.scope, at, (source_ref,))
        thought = pro_mod.Thought(
            f"music-thought-{seed}",
            opportunity,
            pro_mod.ThoughtKind.CONVERSATION,
            summary,
            evidence,
            1.0,
        )
        intent = contact_intent_cls("chat", thought)

        contact_fn = application.proactive.contact
        contact_params = inspect.signature(contact_fn).parameters
        contact_kw: dict[str, Any] = {"selection_seed": opportunity.opportunity_id}
        if "role_instruction" in contact_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in contact_params.values()
        ):
            contact_kw["role_instruction"] = role_instruction
        result = await contact_fn(
            target_ctx,
            opportunity,
            (intent,),
            **contact_kw,
        )
        ok = bool(getattr(result, "is_success", getattr(result, "accepted", True)))
        val = getattr(result, "value", None)
        contact_id = str(
            getattr(result, "contact_id", "")
            or getattr(result, "task_id", "")
            or (val.get("contact_id") if isinstance(val, dict) else getattr(val, "contact_id", ""))
            or (val.get("task_id") if isinstance(val, dict) else getattr(val, "task_id", ""))
            or ""
        )
        err_obj = getattr(result, "error", None)
        reason = str(
            getattr(result, "reason", "")
            or getattr(err_obj, "code", "")
            or getattr(err_obj, "message", "")
            or ("ok" if ok else "contact_rejected")
        )
        return ok, contact_id, reason

    async def _submit_via_standalone(
        self,
        song: SongCandidate,
        *,
        taste_reason: str,
        quality_label: str,
        carrier_will_follow: bool,
        target_umos_override: list[str] | None = None,
    ) -> ProactiveTextResult:
        """普通用户无 PC 通用降级：读默认人格写自然推荐语，原生推送到目标会话。"""
        umos = list(target_umos_override or [])
        if not umos:
            umos.extend(self.config.standalone_target_umos)
            for sub in await self._store.list_subscribers():
                if sub not in umos:
                    umos.append(sub)
        if not umos:
            return ProactiveTextResult(
                accepted=False,
                channel="standalone",
                reason="no_standalone_target_umo",
            )

        # 用无状态 LLM + 宿主默认人格写一句温暖自然的推荐语（失败则回落简洁文案）
        persona = (
            await resolve_host_persona_prompt(self._context)
            if self.config.use_host_persona_in_standalone
            else ""
        )
        src_cn = SOURCE_LABELS.get(song.source, song.source)
        prompt = (
            f"你刚在{src_cn}听到一首歌：《{song.name}》- {song.artist}"
            f"{('（专辑：' + song.album + '）') if song.album else ''}。"
            f"{('听感亮点：' + taste_reason + '。') if taste_reason else ''}"
            "请用自然、真诚、简短的口吻（1~2 句话，不超过 60 字）把这首歌安利给对方，"
            "不要带任何标题、编号或链接。"
        )
        say = await invoke_stateless_llm(
            self._context,
            self.config,
            prompt=prompt,
            system_prompt=persona,
            provider_id=self.config.copy_provider_id,
            expect_json=False,
        )
        if not say:
            say = taste_reason or "刚听到这首觉得很合胃口，分享给你听听～"

        lines = [f"♪ 《{song.name}》- {song.artist}"]
        if not carrier_will_follow and self.config.include_url_in_text:
            url = song.canonical_url()
            if url:
                lines.append(url)
        lines.append(say)
        final_text = "\n".join(lines)

        send_fn = getattr(self._context, "send_message", None)
        if not callable(send_fn):
            return ProactiveTextResult(
                accepted=False, channel="standalone", reason="send_message_unavailable"
            )

        confirmed: list[str] = []
        for umo in umos:
            try:
                try:
                    from astrbot.api.event import MessageChain

                    chain = MessageChain().message(final_text)
                except ImportError:
                    chain = {"type": "text", "text": final_text}
                sent = await asyncio.wait_for(send_fn(umo, chain), timeout=60.0)
                if sent is not False:
                    confirmed.append(umo)
            except Exception as exc:
                logger.warning("%s 独立模式推送至 %s 失败：%s", TAG, umo, exc)

        return ProactiveTextResult(
            accepted=bool(confirmed),
            channel="standalone",
            reason="standalone_delivered" if confirmed else "standalone_send_failed",
            confirmed_umos=confirmed,
            rendered_text=final_text,
        )

    # ──────────── W2 / W3 与 MC 长期记忆闭环写入（对标 VW 防污染标准） ────────────
    async def record_music_activity_and_memory(
        self,
        song: SongCandidate,
        *,
        silent: bool,
        score: float,
        taste_reason: str = "",
        user_id: str = "",
        foreground: bool = False,
    ) -> MemoryWriteResult:
        """将听歌/推歌体验幂等写入 PC（W3 RoleActivity + 防污染 W2 MemoryPushPort）或 MC 兜底。

        防污染护栏（对标 video_watch Issue #23）：
        1. 客观边界：写入 MC 长期记忆的正文强制带 `[第三方听歌记录，非角色亲身经历]` 前缀，
           仅记录客观曲目元数据（平台/歌名/歌手/专辑），绝不写入含主观臆测的评语；
        2. 晋升门槛：仅评分达到 `memory_min_score`（默认 8.5）的高分精选曲目才晋升写长期记忆；
        3. 前台去重：默认 `skip_memory_in_foreground=True`，前台聊天中主动刷歌已由主对话进入
           常规记忆摘要，不再重复写入 W2 长期记忆（仅记入不污染长期记忆的 W3 近期活动轨迹）；
        4. 每日限额与低权重：默认每日最多写 2 条，权重压低至 0.38（静默）/ 0.44（分享）。
        """
        _ = taste_reason  # 主观听感评语绝不写入长期记忆，防止污染人物画像
        res = MemoryWriteResult()
        if not self.config.record_memory and not self.config.record_pc_activity:
            res.status = "disabled"
            return res

        cap = self.config.daily_memory_write_cap
        today = datetime.date.today().isoformat()
        ext_id = f"music_companion:{song.song_key}:{today}"
        res.external_event_id = ext_id

        if await self._store.has_memory_write(ext_id):
            res.ok = True
            res.status = "already_recorded"
            return res

        # 计算本轮是否允许晋升写入长期记忆（W2 / MC）
        allow_long_term = (
            self.config.record_memory
            and cap != 0
            and float(score) >= float(self.config.memory_min_score)
            and not (foreground and self.config.skip_memory_in_foreground)
        )
        memory_skip_reason = ""
        if self.config.record_memory and not allow_long_term:
            if cap == 0:
                memory_skip_reason = "cap_disabled"
            elif foreground and self.config.skip_memory_in_foreground:
                memory_skip_reason = "foreground_skipped"
            else:
                memory_skip_reason = "below_memory_min_score"

        if allow_long_term:
            usage = await self._store.get_daily_usage(today)
            if not is_unlimited_cap(cap) and usage["memory_writes"] >= cap:
                allow_long_term = False
                memory_skip_reason = "daily_cap_reached"

        if not allow_long_term and not self.config.record_pc_activity:
            res.ok = memory_skip_reason == "already_recorded"
            res.status = memory_skip_reason or "disabled"
            return res

        src_cn = SOURCE_LABELS.get(song.source, song.source)
        action_verb = "自己随手听了" if silent else "挑出来并分享了"
        description = f"{action_verb}一首{src_cn}歌曲：《{song.name}》- {song.artist}"[:160]
        album_part = f"；专辑：《{song.album}》" if song.album else ""
        url = song.canonical_url()
        url_part = f"；链接：{url}" if url else ""
        # W3 短期活动 checkpoint：仅含客观曲目元数据
        w3_checkpoint = f"平台：{src_cn}；曲目：《{song.name}》；歌手：{song.artist}{album_part}{url_part}"[:240]
        # W2 / MC 长期记忆正文：强制第三人称客观边界前缀 + 仅客观曲目元数据
        w2_content = (
            "听歌记录。以下文字仅记录听过的音乐曲目元数据，歌词内容与情感归属于音乐作品本身。 "
            f"[第三方听歌记录，非角色亲身经历] {description}。"
            f"平台：{src_cn}；曲目：《{song.name}》；歌手：{song.artist}{album_part}"
        )[:600]
        w2_importance = 0.38 if silent else 0.44

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        api = self.discover_pc_api()

        # 1. PC 在场：按需执行 W2（高分长期记忆）与 W3（短期角色活动轨迹）
        if api is not None:
            target_ids = [user_id] if user_id else self._list_pc_target_ids(api)
            resolve_ctx = getattr(api, "mobile_target_context", None)
            if target_ids and callable(resolve_ctx):
                try:
                    triple = resolve_ctx(target_ids[0])
                except Exception:
                    triple = None
                if isinstance(triple, tuple) and len(triple) == 3:
                    _session, application, target_ctx = triple
                    if allow_long_term:
                        res.w2_pushed = await self._write_pc_w2_memory(
                            api,
                            application,
                            target_ctx,
                            song,
                            w2_content,
                            w2_importance,
                            silent,
                            now_utc,
                            ext_id,
                        )
                    if self.config.record_pc_activity:
                        res.w3_recorded = await self._write_pc_w3_activity(
                            api,
                            application,
                            target_ctx,
                            song,
                            description,
                            w3_checkpoint,
                            now_utc,
                            ext_id,
                        )

        # 2. MC 独立直写兜底（无 PC 或 W2 未生效且通过晋升门槛时直接调用 memory_companion）
        if allow_long_term and not res.w2_pushed:
            res.mc_direct_pushed = await self._write_mc_direct(
                song, w2_content, w2_importance, silent, now_utc, ext_id, user_id=user_id
            )

        if res.w2_pushed or res.mc_direct_pushed:
            mem_backends = [
                name
                for ok_flag, name in (
                    (res.w2_pushed, "pc_w2"),
                    (res.w3_recorded, "pc_w3"),
                    (res.mc_direct_pushed, "mc_direct"),
                )
                if ok_flag
            ]
            await self._store.record_memory_write(ext_id, backend="+".join(mem_backends))
            res.ok = True
            res.status = "+".join(mem_backends)
        elif res.w3_recorded:
            res.ok = True
            res.status = (
                f"pc_w3_only:{memory_skip_reason}" if memory_skip_reason else "pc_w3_only"
            )
        else:
            res.ok = memory_skip_reason == "already_recorded"
            res.status = memory_skip_reason or "no_companion_backend"
        return res

    async def _write_pc_w2_memory(
        self,
        api: Any,
        application: Any,
        target_ctx: Any,
        song: SongCandidate,
        content: str,
        importance: float,
        silent: bool,
        at: datetime.datetime,
        ext_id: str,
    ) -> bool:
        mem_push_port = getattr(application, "memory_push", None)
        if mem_push_port is None:
            for child in ("journal_writer", "proactive"):
                nested = getattr(application, child, None)
                cand = getattr(nested, "memory_push", None) if nested is not None else None
                if callable(getattr(cand, "push", None)):
                    mem_push_port = cand
                    break
        if mem_push_port is None or not callable(getattr(mem_push_port, "push", None)):
            return False
        try:
            mp_mod = self._import_pc_v2_module(api, "capabilities.memory_push")
            if mp_mod is not None and hasattr(mp_mod, "MemoryPushRecord") and hasattr(mp_mod, "push_memory"):
                record_cls = getattr(mp_mod, "MemoryPushRecord")
                push_fn = getattr(mp_mod, "push_memory")
                kind_life = getattr(mp_mod, "PUSH_PERSONA_LIFE", "persona_life")
                record = record_cls(
                    memory_id=f"music-{_sha256_short(ext_id)}",
                    content=content,
                    kind=kind_life,
                    scope="unknown",
                    session_id="private_companion_v2:music_companion",
                    platform=song.source,
                    occurred_at=at.isoformat(timespec="seconds"),
                    tags=("music_companion", song.source, "persona_life", "third_party_listened"),
                    metadata=(
                        ("event_type", "music_listen"),
                        ("song_key", song.song_key),
                        ("source_plugin", PLUGIN_NAME),
                        ("external_event_id", ext_id),
                        ("detail_level", "title_only"),
                        ("experience_boundary", "third_party_listened"),
                        ("silent_listen", bool(silent)),
                    ),
                    confidence=0.85,
                    importance=importance,
                    context=target_ctx,
                    visibility="bot_self",
                )
                pushed_id = await push_fn(mem_push_port, record)
                return bool(pushed_id)
            # 简化端口回退（便于 Mock 或轻量适配器）
            pushed = mem_push_port.push(
                {
                    "memory_id": f"music-{_sha256_short(ext_id)}",
                    "content": content,
                    "kind": "persona_life",
                    "importance": importance,
                    "tags": ("music_companion", song.source, "persona_life", "third_party_listened"),
                    "external_event_id": ext_id,
                    "source_plugin": PLUGIN_NAME,
                }
            )
            if inspect.isawaitable(pushed):
                pushed = await pushed
            return bool(pushed)
        except Exception as exc:
            logger.warning("%s PC W2 记忆推送跳过：%s", TAG, exc)
            return False

    async def _write_pc_w3_activity(
        self,
        api: Any,
        application: Any,
        target_ctx: Any,
        song: SongCandidate,
        description: str,
        checkpoint: str,
        at: datetime.datetime,
        ext_id: str,
    ) -> bool:
        role_life = getattr(application, "role_life", None)
        if role_life is None:
            return False
        act_id = f"music-listen-{_sha256_short(ext_id)}"
        try:
            rw_models = self._import_pc_v2_module(api, "role_work.models")
            refs_mod = self._import_pc_v2_module(api, "foundation.refs")
            if rw_models is not None and hasattr(rw_models, "RoleActivity"):
                activity_cls = getattr(rw_models, "RoleActivity")
                state_enum = getattr(rw_models, "RoleActivityState")
                owner_cls = getattr(refs_mod, "RoleOwnerRef", None) if refs_mod is not None else None
                scope = getattr(target_ctx, "scope", None)
                role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                role_id = str(getattr(role_obj, "subject_id", "") or "")
                if scope is None or not role_id:
                    return False

                def _write_sync() -> bool:
                    # 幂等检查：同日同曲目活动已存在则跳过重建
                    if owner_cls is not None and callable(getattr(role_life, "activity", None)):
                        try:
                            owner = owner_cls(scope.installation_id, scope.bot_id, role_id)
                            if role_life.activity(act_id, owner=owner) is not None:
                                return True
                        except KeyError:
                            pass
                        except Exception:
                            pass

                    act = activity_cls(
                        activity_id=act_id,
                        role_id=role_id,
                        scope=scope,
                        started_at=at - datetime.timedelta(seconds=30),
                        state=state_enum.ACTIVE,
                        description=description,
                        checkpoint="",
                        work=None,
                    )
                    role_life.add_activity(act)
                    role_life.transition_activity(
                        act_id,
                        owner=act.owner,
                        expected_revision=1,
                        state=state_enum.COMPLETED,
                        operation_id=f"{act_id}:completed",
                        checkpoint=checkpoint[:240],
                        observed_at=at,
                    )
                    notify_fn = getattr(application, "notify", None)
                    if callable(notify_fn):
                        try:
                            notify_fn()
                        except Exception:
                            pass
                    return True

                return await asyncio.to_thread(_write_sync)

            # 简化端口回退
            add_fn = getattr(role_life, "add_activity", None)
            if callable(add_fn):
                res = add_fn(
                    {
                        "activity_id": act_id,
                        "description": description,
                        "checkpoint": checkpoint[:240],
                        "song_key": song.song_key,
                    }
                )
                if inspect.isawaitable(res):
                    res = await res
                return res is not False
            return False
        except Exception as exc:
            logger.warning("%s PC W3 活动记录跳过：%s", TAG, exc)
            return False

    async def _write_mc_direct(
        self,
        song: SongCandidate,
        content: str,
        importance: float,
        silent: bool,
        at: datetime.datetime,
        ext_id: str,
        *,
        user_id: str = "",
    ) -> bool:
        mc_bridge = self.discover_mc_bridge()
        if mc_bridge is None:
            return False
        try:
            pushed_id = await mc_bridge.record_persona_life(
                content=content[:1000],
                scope="private" if user_id else "unknown",
                visibility="bot_self",
                user_id=str(user_id or "").strip(),
                platform=song.source,
                session_id="music_companion:standalone",
                occurred_at=at.isoformat(timespec="seconds"),
                tags=["music_companion", song.source, "persona_life", "third_party_listened"],
                importance=importance,
                confidence=0.85,
                external_event_id=ext_id,
                idempotency_key=ext_id,
                source_plugin=PLUGIN_NAME,
                metadata={
                    "event_type": "music_listen",
                    "song_key": song.song_key,
                    "external_event_id": ext_id,
                    "idempotency_key": ext_id,
                    "detail_level": "title_only",
                    "experience_boundary": "third_party_listened",
                    "silent_listen": bool(silent),
                },
            )
            return bool(pushed_id)
        except Exception as exc:
            logger.warning("%s MC 独立直写跳过：%s", TAG, exc)
            return False
