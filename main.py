# -*- coding: utf-8 -*-
"""astrbot_plugin_recall 撤回插件。

功能：
- 指令撤回机器人自己刚发的消息，仅管理员及以上可用；
- 支持引用某条消息后撤回那一条；
- preset 模式：管理员自然语言要求撤回时由代码直接执行；
- llm 模式：让模型自行判断并输出撤回标记；
- 普通用户的撤回请求静默忽略，不回应、不承认有此能力；
- probe 子指令探测协议端支持的撤回相关接口。

跨插件联动均为软依赖，缺失时自动降级。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star

PLUGIN_NAME = "astrbot_plugin_recall"

# 与权限核心共用的事件标记键（表示该事件已被某个指令处理器接管）
_CMD_MARKED_EXTRA_KEY = "core_auth_cmd_handled"

BUILTIN_SUPER_ADMINS: set = set()

ROLE_NORMAL = 0

ROLE_ADMIN = 1

RECALL_SENT_MAX = 30                   # 每个会话最多记多少条自己发过的消息

DEFAULT_RECALL_WINDOW_SECONDS = 110.0  # 只撤回这个时间窗内的（QQ 群撤回上限约 120s）

DEFAULT_RECALL_MAX_COUNT = 3           # 一次最多撤几条

# 撤回失败与成功的统一文案，可在配置页覆盖。
DEFAULT_RECALL_FAILED_REPLY = "撤不回了，超时了"
DEFAULT_RECALL_SUCCESS_REPLY = "撤回了"

RECALL_ASK_RE = re.compile(r"撤回|收回|撤销|删掉那条|把那条删|别留着|那句不算|当我没说")

RECALL_SIGNAL_RE = re.compile(r"^\s*[\[【]\s*撤回\s*[:：]?\s*(\d{0,2})\s*[\]】]\s*$")

def normalize_for_match(text: str) -> str:
    """
    把文本压成"用于配对"的形式（纯函数，便于测试）：
    去掉所有空白与零宽字符、全角标点/字母数字统一成半角。
    撤回时要拿它把"本地记录的发出去的文本"和"群历史里的文本"对上。
    """
    raw = str(text or "")
    raw = re.sub(r"[\s\u200b-\u200f\u2060\ufeff]+", "", raw)
    # 全角 -> 半角（标点与 ASCII 可见字符），避免"Ａ"和"A"、"！"和"!"配不上
    cjk_punct = {
        "。": ".", "，": ",", "、": ",", "；": ";", "：": ":",
        "？": "?", "！": "!", "（": "(", "）": ")", "“": '"', "”": '"',
        "‘": "'", "’": "'", "【": "[", "】": "]", "《": "<", "》": ">",
    }
    out_chars = []
    for ch in raw:
        if ch in cjk_punct:
            out_chars.append(cjk_punct[ch])
            continue
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:      # 全角 ！ 到 ～ -> 半角
            out_chars.append(chr(code - 0xFEE0))
        elif code == 0x3000:               # 全角空格
            continue
        else:
            out_chars.append(ch)
    return "".join(out_chars)

def _onebot_time(message: dict) -> float:
    """取 OneBot 消息的时间戳（秒），取不到返回 0。"""
    stamp = message.get("time") or message.get("timestamp") or 0
    try:
        return float(stamp)
    except (TypeError, ValueError):
        return 0.0

def _raw_text_of_onebot_message(message: dict) -> str:
    """
    从 OneBot 的 message dict 里取出纯文本（纯函数，便于测试）。
    兼容 message 是"段数组"和 raw_message 是字符串两种形状。
    """
    if not isinstance(message, dict):
        return ""
    segments = message.get("message")
    if isinstance(segments, list):
        parts = []
        for seg in segments:
            if isinstance(seg, dict) and seg.get("type") == "text":
                data = seg.get("data") or {}
                parts.append(str(data.get("text") or ""))
        if parts:
            return "".join(parts)
    return str(message.get("raw_message") or "")

def pick_own_messages(
    history: List[dict],
    self_id: str,
    since_ts: float = 0.0,
    limit: int = DEFAULT_RECALL_MAX_COUNT,
) -> List[dict]:
    """
    从群历史里挑出"自己发的、且在时间窗内"的消息（纯函数，便于测试）。
    按时间**倒序**返回最近的 limit 条；缺时间戳的不过滤时间。
    """
    mine: List[dict] = []
    for item in history or []:
        if not isinstance(item, dict):
            continue
        sender = item.get("sender") or {}
        uid = str(sender.get("user_id") or item.get("user_id") or "")
        if not uid or uid != str(self_id):
            continue
        stamp = _onebot_time(item)
        if since_ts and stamp and stamp < since_ts:
            continue
        mine.append(item)
    mine.sort(key=_onebot_time, reverse=True)
    try:
        cap = max(1, int(limit))
    except (TypeError, ValueError):
        cap = DEFAULT_RECALL_MAX_COUNT
    return mine[:cap]

def match_sent_record(
    candidates: List[dict], records: List[dict], self_id: str = ""
) -> List[dict]:
    """
    把"群历史里自己的消息"和"本地发送记录"配对（纯函数，便于测试）。

    records 元素：{"ts": float, "text": str, "recalled": bool}
    candidates 元素：OneBot 的 message dict（含 message_id / time）
    配对规则：文本归一化后**前缀相同**（历史里可能被平台截断）或互为子串，
             且至少 4 个字（太短容易撞车）。
    self_id 非空时**额外**过滤掉不是自己发的候选（纵深防御：
    "绝不撤别人的消息"是硬要求，不能只靠调用顺序保证）。
    返回配对成功的记录（每条带 message_id）。
    """
    out: List[dict] = []
    used: set = set()
    for rec in records or []:
        if not isinstance(rec, dict) or rec.get("recalled"):
            continue
        want = normalize_for_match(rec.get("text"))
        if not want:
            continue
        for cand in candidates or []:
            mid = str(cand.get("message_id") or "")
            if not mid or mid in used:
                continue
            if self_id:
                sender = str(((cand.get("sender") or {}).get("user_id")) or "")
                if sender and sender != str(self_id):
                    continue
            got = normalize_for_match(_raw_text_of_onebot_message(cand))
            if not got:
                continue
            head = min(24, len(want), len(got))
            if head < 4:
                continue        # 太短（一两个字）不算配对，避免"别人发的"撞上"我发的第一条"
            if got.startswith(want[:head]) or want.startswith(got[:head]):
                used.add(mid)
                paired = dict(rec)
                paired["message_id"] = mid
                out.append(paired)
                break
    return out

def _norm_qq(value: Any) -> str:
    """把任意形态的 QQ 号归一化为纯数字字符串。"""
    if value is None:
        return ""
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text

def _uid_of(event: AstrMessageEvent) -> str:
    """提取消息发送者 id，只使用官方可靠来源：get_sender_id 与消息对象的 sender。

    无法确定时返回空字符串，绝不从 session_id 尾部猜测（群聊里那是群号）。
    """
    # 1) 官方接口
    try:
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            uid = getter()
            if uid not in (None, ""):
                return _norm_qq(uid)
    except Exception:
        pass

    # 2) 官方消息对象 sender
    try:
        sender = getattr(getattr(event, "message_obj", None), "sender", None)
        if sender is not None:
            if isinstance(sender, dict):
                for key in ("user_id", "qq", "userId", "uid"):
                    text = _norm_qq(sender.get(key, ""))
                    if text:
                        return text
            else:
                for attr in ("user_id", "qq", "userId", "uid"):
                    try:
                        text = _norm_qq(getattr(sender, attr, ""))
                        if text:
                            return text
                    except Exception:
                        continue
    except Exception:
        pass

    # 3) 明确的空值：宁可不判定，也不要用群号/会话号冒充发送者
    return ""

def _self_id_of(event: AstrMessageEvent) -> str:
    """提取机器人自身 id（官方接口优先）。"""
    try:
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            value = getter()
            if value not in (None, ""):
                return _norm_qq(value)
    except Exception:
        pass
    try:
        return _norm_qq(getattr(getattr(event, "message_obj", None), "self_id", ""))
    except Exception:
        return ""

def _group_id_of(event: AstrMessageEvent) -> str:
    """提取群号（私聊为空）——仅用于日志/区分场景，绝不作为发送者身份。"""
    try:
        getter = getattr(event, "get_group_id", None)
        if callable(getter):
            value = getter()
            if value not in (None, ""):
                return _norm_qq(value)
    except Exception:
        pass
    try:
        return _norm_qq(getattr(getattr(event, "message_obj", None), "group_id", ""))
    except Exception:
        return ""


class RecallPlugin(Star):
    """撤回自己发的消息（仅管理员）。"""

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config
        # 撤回功能：记下"自己刚发出去的消息文本"，撤回时用它反查 message_id
        self._recall_sent: Dict[str, List[dict]] = {}
        global _ACTIVE_PLUGIN
        _ACTIVE_PLUGIN = self
        logger.info(f"[{PLUGIN_NAME}] 撤回插件已加载。")

    # ---------------- 配置读取 ----------------
    def _conf(self, key: str, default: Any) -> Any:
        cfg = self.config
        if cfg is None:
            return default
        for getter in (lambda: cfg.get(key), lambda: cfg[key], lambda: getattr(cfg, key)):
            try:
                value = getter()
                if value is not None:
                    return value
            except Exception:  # noqa: BLE001
                continue
        return default

    # ---------------- 临时内容块 ----------------
    def _make_text_part(self, text: str):
        """构造注入用的内容块：优先用官方 TextPart，失败则退化为 dict。"""
        part = None
        try:
            from astrbot.core.agent.message import TextPart  # type: ignore

            part = TextPart(text=text)
        except Exception:  # noqa: BLE001
            part = {"type": "text", "text": text}
        if bool(self._conf("wake_context_mark_temp", True)):
            try:
                marker = getattr(part, "mark_as_temp", None)
                if callable(marker):
                    marked = marker()
                    if marked is not None:
                        part = marked
            except Exception:  # noqa: BLE001
                pass
        return part

    # ---------------- 跨插件适配（权限核心） ----------------
    def _get_core(self):
        """运行时获取权限核心插件实例（懒加载，避免插件加载顺序问题）。"""
        # 优先走 AstrBot 官方插件注册中心
        try:
            _getter = getattr(self.context, "get_registered_star", None)
            if callable(_getter):
                _md = _getter("astrbot_plugin_core_auth")
                if _md is not None:
                    _inst = getattr(_md, "star_cls", None)
                    if _inst is not None:
                        return _inst
        except Exception:  # noqa: BLE001
            pass
        try:
            from astrbot_plugin_core_auth.main import get_core_plugin as _core_hook  # type: ignore

            return _core_hook()
        except Exception:  # noqa: BLE001
            return None

    def _is_astrbot_admin(self, event: AstrMessageEvent) -> bool:
        """
        是否 AstrBot 后台管理员（与原权限核心的判定口径一致）：
        只认后台 admins_id，不看 QQ 群角色。权限核心缺失时仅内置超管算管理员。
        """
        core = self._get_core()
        if core is not None:
            try:
                return bool(core._is_astrbot_admin(event))
            except Exception:  # noqa: BLE001
                pass
        uid = _uid_of(event)
        return bool(uid) and uid in BUILTIN_SUPER_ADMINS

    def _admin_ok(self, event: AstrMessageEvent) -> bool:
        """正式指令的门禁：插件角色（管理员及以上）或后台管理员均可。"""
        core = self._get_core()
        if core is not None:
            try:
                return int(core._effective_role(event)) >= ROLE_ADMIN
            except Exception:  # noqa: BLE001
                pass
        uid = _uid_of(event)
        return bool(uid) and uid in BUILTIN_SUPER_ADMINS

    # ---------------- 指令标记（与权限核心共用同一个 event extra） ----------------
    def _mark_cmd(self, event: AstrMessageEvent) -> None:
        try:
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                setter(_CMD_MARKED_EXTRA_KEY, True)
        except Exception:  # noqa: BLE001
            pass

    def _is_cmd_marked(self, event: AstrMessageEvent) -> bool:
        try:
            getter = getattr(event, "get_extra", None)
            if callable(getter):
                return bool(getter(_CMD_MARKED_EXTRA_KEY, False))
        except Exception:  # noqa: BLE001
            pass
        return False

    # 使用独立顶层指令，不注册 admin 指令组，避免与其他插件的同名指令组互相掐断。
    # 别名不放「撤回」裸词，避免与其他插件的同名顶层指令互相遮蔽；
    # 老写法「admin 撤回」由下方纯文本兜底识别。
    @filter.command("recall", alias={"收回", "撤销"})
    async def cmd_recall(self, event: AstrMessageEvent, arg: str = ""):
        """
        撤回机器人自己刚发的消息（管理员及以上）。
        用法：/recall [条数]     默认 1 条（也兼容 /admin recall）
              （也可以引用某条我发的消息再发 /recall，只撤那一条）
        只撤**自己发的**、且**在平台时限内**的消息；别人发的一律不碰。
        """
        self._mark_cmd(event)
        if not self._admin_ok(event):
            yield event.plain_result("权限不足：仅管理员可撤回机器人自己的消息。")
            event.stop_event()
            return
        yield event.plain_result(await self._admin_recall(event, arg))

    def _recall_conf(self, key: str):
        defaults = {
            "recall_enabled": True,
            "recall_window_seconds": DEFAULT_RECALL_WINDOW_SECONDS,
            "recall_max_count": DEFAULT_RECALL_MAX_COUNT,
            "recall_mode": "preset",          # preset=预设语言触发 / llm=让模型自行判断
            "recall_preset_reply": "撤回了",
            "recall_success_reply": DEFAULT_RECALL_SUCCESS_REPLY,
            "recall_failed_reply": DEFAULT_RECALL_FAILED_REPLY,
            "recall_llm_prompt": (
                "用户可能希望你撤回某条刚发出去的消息。如果你认为确实该撤回，"
                "只输出 [撤回:N]，N 是要撤的条数，1~3，只撤你自己刚发的、且还在时限内的；"
                "如果不该撤回，就正常回复，不要输出这个标记。"
            ),
            "recall_reply_after": True,       # 撤回后是否回一句
        }
        try:
            return self._conf(key, defaults[key])
        except KeyError:
            return self._conf(key, False)

    async def _probe_onebot_actions(self, event: AstrMessageEvent) -> str:
        """探测当前协议端支持哪些撤回相关的 action。

        群历史接口是部分协议端的扩展而非 OneBot v11 标准，撤回能力取决于它，
        因此提供这个探测入口。
        """
        client = getattr(event, "bot", None)
        if client is None:
            return "拿不到协议客户端，当前平台可能不是 aiocqhttp。"
        lines = ["撤回相关能力探测："]
        for action in ("get_version_info", "get_status"):
            try:
                info = await client.api.call_action(action)
                if isinstance(info, dict):
                    data = info.get("data") if isinstance(info.get("data"), dict) else {}
                    name = info.get("app_name") or info.get("impl") or data.get("app_name") or action
                    ver = info.get("app_version") or info.get("version") or data.get("app_version") or ""
                    lines.append(f"  实现：{str(name)} {str(ver)}".rstrip())
                break
            except Exception as exc:  # noqa: BLE001
                lines.append(f"  {action} 不可用（{type(exc).__name__}）")
        group_id = _group_id_of(event)
        self_id = _self_id_of(event)
        if not group_id:
            lines.append("  （当前不在群里，只能在群里探测群历史接口）")
            return "\n".join(lines)
        ok_hist = False
        probes = [
            ("get_group_msg_history", {
                "group_id": int(group_id), "count": 1,
                "message_seq": 0, "reverseOrder": True,
            }),
            ("get_group_msg_history（不带 reverseOrder）", {
                "group_id": int(group_id), "count": 1, "message_seq": 0,
            }),
        ]
        for name, payload in probes:
            try:
                result = await client.api.call_action(
                    "get_group_msg_history", **payload
                )
                got = len((result or {}).get("messages") or [])
                lines.append(f"  ✅ {name}：可用（返回 {got} 条）")
                ok_hist = True
            except Exception as exc:  # noqa: BLE001
                lines.append(f"  ❌ {name}：{str(exc)[:70]}")
        # delete_msg 不能乱试（会误删），只报告结论
        lines.append(
            "  delete_msg（撤回）："
            + ("✅ 群历史可用，撤回功能可以工作" if ok_hist
               else "⚠️ 群历史接口不可用 → 撤回无法定位「我发过的消息」的 id，"
                    "请把上面几行发给插件作者")
        )
        return "\n".join(lines)

    def _track_sent_text(self, umo: str, text: str) -> None:
        """把"刚发出去的一条"记下来（用于之后反查 message_id）。"""
        if not umo or not str(text or "").strip():
            return
        try:
            limit = max(1, int(self._recall_conf("recall_max_count")) * 10)
        except (TypeError, ValueError):
            limit = RECALL_SENT_MAX
        limit = max(RECALL_SENT_MAX, limit)
        bucket = self._recall_sent.setdefault(umo, [])
        bucket.append({
            "ts": time.time(),
            "text": str(text)[:200],
            "recalled": False,
        })
        if len(bucket) > limit:
            del bucket[: len(bucket) - limit]

    async def _fetch_own_recent(self, event: AstrMessageEvent, count: int) -> List[dict]:
        """
        拉群历史里"自己发的最近 count 条"。
        用 OneBot 的 get_group_msg_history（AstrBot 不给插件 bot 消息的 id，只能这样反查）。
        """
        group_id = _group_id_of(event)
        if not group_id:
            return []
        try:
            client = getattr(event, "bot", None)
            if client is None:
                return []
            payloads = {
                "group_id": int(group_id),
                "message_seq": 0,
                "count": max(10, int(count) * 5),
                "reverseOrder": True,
            }
            result = await client.api.call_action("get_group_msg_history", **payloads)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 拉取群历史失败：{exc}")
            return []
        messages = (result or {}).get("messages") or []
        try:
            window = float(self._recall_conf("recall_window_seconds"))
        except (TypeError, ValueError):
            window = DEFAULT_RECALL_WINDOW_SECONDS
        since = time.time() - max(5.0, window)
        self_id = _self_id_of(event)
        own = pick_own_messages(messages, self_id, since_ts=since, limit=count)
        if own:
            return own
        # 兜底：群历史 sender 字段形状不一致时，退化为按本地记录配对，仍要求 self_id 匹配。
        umo = getattr(event, "unified_msg_origin", "") or ""
        records = [r for r in self._recall_sent.get(umo, []) if not r.get("recalled")]
        if not records:
            return []
        paired = match_sent_record(messages, records[-count:], self_id=self_id)
        return [
            {"message_id": p.get("message_id"), "sender": {"user_id": self_id},
             "time": p.get("ts"), "raw_message": p.get("text")}
            for p in paired
            if p.get("message_id")
        ]

    async def _recall_own_messages(
        self, event: AstrMessageEvent, count: int
    ) -> tuple:
        """
        撤回自己刚发的 count 条。返回 (成功条数, 说明文本)。
        只撤**自己发的**、且**在时间窗内**的；别人发的绝不碰。
        """
        umo = getattr(event, "unified_msg_origin", "") or ""
        try:
            cap = int(self._recall_conf("recall_max_count"))
        except (TypeError, ValueError):
            cap = DEFAULT_RECALL_MAX_COUNT
        want = max(1, min(int(count or 1), max(1, cap)))
        candidates = await self._fetch_own_recent(event, want)
        if not candidates:
            # 找不到候选：已被撤回、超出时限或协议端无记录，统一回超时文案。
            logger.info(
                f"[{PLUGIN_NAME}] 没有可撤回的候选"
            )
            return 0, self._recall_failed_text()
        client = getattr(event, "bot", None)
        if client is None:
            return 0, self._recall_failed_text()
        done = 0
        failed = 0
        for item in candidates[:want]:
            mid = item.get("message_id")
            if not mid:
                continue
            try:
                await client.delete_msg(message_id=int(mid))
                done += 1
                # 本地记录同步标记
                for rec in reversed(self._recall_sent.get(umo, [])):
                    if normalize_for_match(rec.get("text")) == normalize_for_match(
                        _raw_text_of_onebot_message(item)
                    ):
                        rec["recalled"] = True
                        break
                logger.info(f"[{PLUGIN_NAME}] 已撤回自己发的消息 id={mid}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.warning(f"[{PLUGIN_NAME}] 撤回 id={mid} 失败：{exc}")
        # 真实原因只写日志，不摊给用户。
        if done and not failed:
            return done, self._recall_ok_text(done)
        if failed:
            return done, self._recall_failed_text()
        return 0, self._recall_failed_text()

    # ---------------- 撤回结果文案（可配） ----------------
    def _recall_ok_text(self, done: int) -> str:
        """成功时回的话。{count} 会替换成条数；条数为 1 时也可以只写一句。"""
        try:
            count = max(1, int(done))
        except (TypeError, ValueError):
            count = 1
        raw = str(self._recall_conf("recall_success_reply") or "").strip()
        if not raw:
            raw = "撤回了"
        try:
            return raw.format(count=count) if "{count}" in raw else raw
        except Exception:  # noqa: BLE001
            return raw

    def _recall_failed_text(self) -> str:
        """失败时统一回的话，不解释机制，可在配置页覆盖。"""
        raw = str(self._recall_conf("recall_failed_reply") or "").strip()
        return raw or DEFAULT_RECALL_FAILED_REPLY

    async def _admin_recall(self, event: AstrMessageEvent, arg: str = "") -> str:
        """撤回机器人自己刚发的消息，返回要回给用户的文案。

        需要成功条数时用 _admin_recall_detail。
        """
        done, note = await self._admin_recall_detail(event, arg)
        return note

    async def _admin_recall_detail(
        self, event: AstrMessageEvent, arg: str = ""
    ) -> tuple:
        """同 _admin_recall，但返回 (成功条数, 说明文本)。"""
        if not bool(self._recall_conf("recall_enabled")):
            return 0, "撤回功能已关闭（recall_enabled=false）。"
        # 能力探测：/admin recall probe（排查"协议端支不支持"用）
        if str(arg or "").strip().lower() in ("probe", "探测", "检测"):
            return 0, await self._probe_onebot_actions(event)
        # 引用了某条消息 -> 撤那条（但必须是自己发的）
        reply_id = ""
        try:
            for comp in (getattr(event, "message_obj", None).message or []):
                if comp.__class__.__name__ == "Reply":
                    reply_id = str(getattr(comp, "id", "") or "")
                    break
        except Exception:  # noqa: BLE001
            reply_id = ""
        raw = re.findall(r"\d+", str(arg or ""))
        count = int(raw[0]) if raw else 1
        if reply_id:
            self_id = _self_id_of(event)
            if not self_id:
                # 拿不到自身 id 就不删，避免归属校验失效导致误删别人的消息。
                logger.warning(
                    f"[{PLUGIN_NAME}] 拿不到机器人自身 id，放弃引用撤回"
                )
                return 0, self._recall_failed_text()
            try:
                client = getattr(event, "bot", None)
                info = await client.api.call_action(
                    "get_msg", message_id=int(reply_id)
                )
                sender = str(((info or {}).get("sender") or {}).get("user_id") or "")
            except Exception:  # noqa: BLE001
                sender = ""
            if not sender:
                # 查不到发送者，无从判断归属，不删。
                logger.warning(
                    f"[{PLUGIN_NAME}] 查不到被引用消息的发送者（id={reply_id}），放弃撤回"
                )
                return 0, self._recall_failed_text()
            if sender != self_id:
                return 0, "那条不是我发的，不撤"
            try:
                client = getattr(event, "bot", None)
                await client.delete_msg(message_id=int(reply_id))
                return 1, self._recall_ok_text(1)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 引用撤回失败：{exc}")
                return 0, self._recall_failed_text()
        return await self._recall_own_messages(event, count)

    async def _recall_note(self, event: AstrMessageEvent) -> str:
        """
        管理员要求撤回时，给模型注入一段"要不要撤、怎么撤"的说明。
        preset 模式：直接由代码撤（不经过模型），这里返回空。
        llm 模式：让模型自己判断，输出 [撤回:N] 标记。
        """
        if not bool(self._recall_conf("recall_enabled")):
            return ""
        if str(self._recall_conf("recall_mode") or "preset").lower() != "llm":
            return ""
        text = str(getattr(event, "message_str", "") or "")
        if not RECALL_ASK_RE.search(text):
            return ""
        if not self._is_astrbot_admin(event):
            return ""
        recent = [r for r in self._recall_sent.get(
            getattr(event, "unified_msg_origin", "") or "", []) if not r.get("recalled")]
        if not recent:
            return ""
        last = " / ".join(str(r.get("text") or "")[:40] for r in recent[-3:])
        prompt = str(self._recall_conf("recall_llm_prompt") or "").strip()
        return (
            f"（用户要求撤回。你最近发过：{last}。\n{prompt}）"
        )

    if hasattr(filter, "on_decorating_result"):

        @filter.on_decorating_result()
        async def _on_decorating_result_recall_guard(self, event: AstrMessageEvent):
            """普通用户提撤回请求时不回应，当作没这条能力，避免被反复试探。"""
            try:
                if not bool(self._recall_conf("recall_enabled")):
                    return
                text = str(getattr(event, "message_str", "") or "")
                if not RECALL_ASK_RE.search(text):
                    return
                if self._is_astrbot_admin(event):
                    return                      # 管理员走正常流程
                # 普通用户：既不撤、也不答
                chain = getattr(event.get_result() if hasattr(event, "get_result") else None,
                                "chain", None) or []
                if chain:
                    logger.info(
                        f"[{PLUGIN_NAME}] 普通用户的撤回请求已静默忽略（不回应该请求）"
                    )
                    try:
                        event.get_result().chain = []
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 撤回守卫跳过：{exc}")

    if hasattr(filter, "on_llm_request"):

        @filter.on_llm_request()
        async def _on_llm_request_recall_preset(self, event: AstrMessageEvent, req):
            """preset 模式：管理员要求撤回时由代码直接执行，不经过模型，再把结果提示给模型。"""
            try:
                if str(self._recall_conf("recall_mode") or "preset").lower() != "preset":
                    return
                if not bool(self._recall_conf("recall_enabled")):
                    return
                text = str(getattr(event, "message_str", "") or "")
                if not RECALL_ASK_RE.search(text):
                    return
                if not self._is_astrbot_admin(event):
                    return
                done, note = await self._admin_recall_detail(event, "")
                logger.info(f"[{PLUGIN_NAME}] preset 模式撤回：{note}（{done} 条）")
                # 把结果告诉模型，让它用自己的口吻回一句（而不是插件硬回）。
                # 只有真撤成功才提示"已执行"；失败时给的是统一的超时文案，
                # 模型照着说一句就收尾，不再纠缠。
                parts = getattr(req, "extra_user_content_parts", None)
                if done:
                    hint = f"（系统已执行撤回：{note}。换句话正常回应一下，别再提撤回。）"
                else:
                    hint = f"（撤回没成：{note}。就这么回，别解释原因、别道歉。）"
                if parts is None:
                    current = str(getattr(req, "system_prompt", "") or "")
                    setattr(req, "system_prompt", f"{current}\n\n{hint}".strip())
                else:
                    parts.append(self._make_text_part(hint))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] preset 撤回失败：{exc}")

    if hasattr(filter, "on_llm_request"):

        @filter.on_llm_request()
        async def _on_llm_request_recall(self, event: AstrMessageEvent, req):
            """llm 模式：注入撤回说明，让模型自己判断是否输出撤回标记。"""
            try:
                note = await self._recall_note(event)
                if not note:
                    return
                parts = getattr(req, "extra_user_content_parts", None)
                if parts is None:
                    current = str(getattr(req, "system_prompt", "") or "")
                    setattr(req, "system_prompt", f"{current}\n\n{note}".strip() if current else note)
                else:
                    parts.append(self._make_text_part(note))
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 撤回注入跳过：{exc}")

    if hasattr(filter, "on_llm_response"):

        @filter.on_llm_response()
        async def _on_llm_response_recall(self, event: AstrMessageEvent, resp):
            """llm 模式：解析模型输出的撤回标记并执行，动作始终在插件控制下。"""
            try:
                if str(self._recall_conf("recall_mode") or "preset").lower() != "llm":
                    return
                text = str(getattr(resp, "completion_text", "") or "")
                match = RECALL_SIGNAL_RE.match(text.strip())
                if not match:
                    return
                if not self._is_astrbot_admin(event):
                    return
                count = int(match.group(1) or 1) or 1
                done, note = await self._recall_own_messages(event, count)
                logger.info(f"[{PLUGIN_NAME}] LLM 决定撤回 {count} 条 -> 实际 {done} 条")
                # 把标记从正文里去掉，并按配置决定回不回一句
                cleaned = RECALL_SIGNAL_RE.sub("", text).strip()
                if cleaned:
                    resp.completion_text = cleaned
                elif bool(self._recall_conf("recall_reply_after")):
                    resp.completion_text = str(
                        self._recall_conf("recall_preset_reply") or "撤回了"
                    )
                else:
                    resp.completion_text = ""
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 撤回信号处理失败：{exc}")

    # ================= 纯文本兜底：不依赖唤醒前缀也能识别"管理员 撤回" =================
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _recall_text_fallback(self, event: AstrMessageEvent):
        """纯文本兜底：识别「管理员 撤回 / admin recall」形式并执行。

        已被正规指令接管则跳过；非管理员静默吞掉；自然语言交给 LLM 阶段钩子。
        """
        try:
            if not bool(self._conf("recall_enabled", True)):
                return
            if self._is_cmd_marked(event):
                return
            text = str(getattr(event, "message_str", "") or "").strip()
            if not text:
                return
            raw = re.sub(r"^\[?At:\d+\]?\s*", "", text)
            raw = re.sub(r"^@\S+\s*", "", raw)
            raw = raw.lstrip("/／!！.。~～ \t")
            m = re.match(
                r"^(?:admin|管理员)[\s:：,，]*(?:recall|撤回|收回|撤销)"
                r"(?:[\s:：,，]+(.+))?$",
                raw,
                flags=re.IGNORECASE,
            )
            if not m:
                return
            # 标记给其它插件的兜底解析器（权限核心不再识别 recall 子词）
            self._mark_cmd(event)
            if not self._admin_ok(event):
                # 普通用户：既不撤也不答（与撤回守卫口径一致）
                event.stop_event()
                return
            arg = (m.group(1) or "").strip()
            note = await self._admin_recall(event, arg)
            yield event.plain_result(note)
            event.stop_event()
            logger.info(f"[{PLUGIN_NAME}] 兜底解析器处理了撤回指令：{arg}".strip())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 撤回兜底解析跳过：{exc}")

    async def terminate(self):
        global _ACTIVE_PLUGIN
        if _ACTIVE_PLUGIN is self:
            _ACTIVE_PLUGIN = None
        logger.info(f"[{PLUGIN_NAME}] 撤回插件已卸载。")


# ---------------------------------------------------------------------------
# 模块级访问点
# ---------------------------------------------------------------------------
_ACTIVE_PLUGIN: Optional["RecallPlugin"] = None


def get_recall_plugin() -> Optional["RecallPlugin"]:
    return _ACTIVE_PLUGIN

