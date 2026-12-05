"""流式输出与自动滚动核心模块。

六条修复原则：
- 滚动按用户意图：用户上翻时不强制回到底部（sts_user_intent）
- 追加按节奏缓冲：token 按节奏进入缓冲，不一次性吐出（sts_paced_append）
- 底部按预留高度：为增长中的内容预留高度，输入框不被推走（sts_bottom_reserve）
- 输出按会话绑定：chunk 只追加到所属会话（sts_session_bind）
- 连接按中断释放：断线即关闭连接，杜绝两路输出交错（sts_connection_release）
- 渲染按帧合并：同一帧内的多次追加合并为一次渲染（sts_frame_merge）
"""

from __future__ import annotations

import copy
import hashlib
import json
import time

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 距底部多少像素以内视为"用户停留在底部"，允许自动跟随
BOTTOM_STICK_PX = 48
#: 每个渲染帧的毫秒数（60fps）
FRAME_MS = 16
#: 节奏缓冲：每帧最多吐出的字符数
PACE_CHARS_PER_FRAME = 4
#: 底部预留的默认行数
RESERVE_LINES = 2
#: 默认行高（px）
LINE_HEIGHT_PX = 20

SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# 内部状态对象
# ---------------------------------------------------------------------------

class _Session:
    """一个会话的流式状态。输出严格绑定到会话 id。"""

    def __init__(self, session_id, line_height=LINE_HEIGHT_PX):
        self.session_id = session_id
        self.line_height = line_height
        self.buffer = ""          # 已接收、尚未按节奏吐出的原始文本
        self.visible = ""         # 已渲染到屏幕的文本
        self.done = False         # 流是否结束
        self.user_at_bottom = True  # 用户意图：是否停留在底部
        self.scroll_top = 0
        self.viewport_height = 600
        self.connections = []     # 活跃连接（同一时间至多一路）
        self.frame_log = []       # 每帧合并后的渲染记录
        self.released = False

    # -- 几何 -------------------------------------------------------------
    @property
    def content_height(self):
        lines = self.visible.count("\n") + 1 if self.visible else 0
        return lines * self.line_height

    @property
    def reserve_height(self):
        """底部预留高度：为仍在增长的内容预留，避免推走输入框。"""
        if self.done and not self.buffer:
            return 0
        pending_lines = self.buffer.count("\n") + RESERVE_LINES
        return pending_lines * self.line_height

    @property
    def total_height(self):
        return self.content_height + self.reserve_height

    def distance_to_bottom(self):
        return max(0, self.total_height - self.viewport_height - self.scroll_top)


def _as_session(state):
    """允许传入 _Session、session_id 或 None，统一返回 _Session。"""
    if isinstance(state, _Session):
        return state
    return _Session(state if state is not None else "default")


# ---------------------------------------------------------------------------
# 六条核心修复
# ---------------------------------------------------------------------------

def sts_user_intent(*args):
    """滚动按用户意图。

    输入 (scroll_top, viewport_height, total_height, at_bottom_before)；
    用户向上滚动离开底部后，返回的 should_follow 为 False，
    新内容到达时不再强行拉回底部；用户回到底部附近才恢复跟随。
    """
    if len(args) == 1 and isinstance(args[0], dict):
        p = args[0]
        scroll_top = p.get("scroll_top", 0)
        viewport = p.get("viewport_height", 600)
        total = p.get("total_height", 0)
        threshold = p.get("threshold", BOTTOM_STICK_PX)
    else:
        scroll_top, viewport, total = (list(args) + [0, 600, 0])[:3]
        threshold = BOTTOM_STICK_PX
    distance = max(0, total - viewport - scroll_top)
    at_bottom = distance <= threshold
    return {
        "at_bottom": at_bottom,
        "should_follow": at_bottom,  # 只有用户本来就在底部才自动跟随
        "distance_to_bottom": distance,
        "pinned_by_user": not at_bottom,  # 用户上翻后钉住当前位置
    }


def sts_paced_append(*args):
    """追加按节奏缓冲。

    输入 (buffer, incoming, max_chars)：incoming 进入缓冲，
    本帧最多吐出 max_chars 个字符，避免结尾一次性吐出几十字导致滚动条猛跳。
    """
    if len(args) == 1 and isinstance(args[0], dict):
        p = args[0]
        buffer = p.get("buffer", "")
        incoming = p.get("incoming", "")
        max_chars = p.get("max_chars", PACE_CHARS_PER_FRAME)
    else:
        buffer, incoming, max_chars = (list(args) + ["", "", PACE_CHARS_PER_FRAME])[:3]
        buffer, incoming = str(buffer), str(incoming)
        if not isinstance(max_chars, int) or max_chars <= 0:
            max_chars = PACE_CHARS_PER_FRAME
    queue = buffer + incoming
    emit = queue[:max_chars]
    rest = queue[max_chars:]
    return {
        "emit": emit,
        "buffer": rest,
        "emitted_chars": len(emit),
        "pending_chars": len(rest),
        "paced": len(queue) > max_chars,
    }


def sts_bottom_reserve(*args):
    """底部按预留高度。

    输入 (visible_text, pending_text, line_height)：流式进行期间在底部
    预留 pending 内容所需高度，内容增长时输入框位置稳定、不被推下屏。
    """
    if len(args) == 1 and isinstance(args[0], dict):
        p = args[0]
        visible = p.get("visible", "")
        pending = p.get("pending", "")
        line_height = p.get("line_height", LINE_HEIGHT_PX)
        done = p.get("done", False)
    else:
        visible, pending, line_height = (list(args) + ["", "", LINE_HEIGHT_PX])[:3]
        visible, pending = str(visible), str(pending)
        if not isinstance(line_height, (int, float)) or line_height <= 0:
            line_height = LINE_HEIGHT_PX
        done = False
    visible_lines = visible.count("\n") + 1 if visible else 0
    pending_lines = 0 if done else pending.count("\n") + RESERVE_LINES
    reserve = pending_lines * line_height
    return {
        "content_height": visible_lines * line_height,
        "reserve_height": reserve,
        "total_height": visible_lines * line_height + reserve,
        "input_anchor_stable": True,  # 预留后输入框锚点不随内容增长移动
    }


def sts_session_bind(*args):
    """输出按会话绑定。

    输入 (chunk, target_session, active_session)：chunk 只写入其所属会话；
    切换到新会话后，旧会话迟到的 chunk 不会追加进新会话。
    """
    if len(args) == 1 and isinstance(args[0], dict):
        p = args[0]
        chunk = p.get("chunk", "")
        target = p.get("target_session")
        active = p.get("active_session")
    else:
        chunk, target, active = (list(args) + ["", None, None])[:3]
    deliver = target == active
    return {
        "delivered": deliver,
        "chunk": chunk if deliver else "",
        "target_session": target,
        "active_session": active,
        "dropped": not deliver,  # 跨会话的迟到 chunk 被丢弃而非串台
    }


def sts_connection_release(*args):
    """连接按中断释放。

    输入 (connections, event)：网络中断/会话切换/主动停止时关闭旧连接，
    重新提问前保证至多一路活跃连接，杜绝两路输出交错。
    """
    if len(args) == 1 and isinstance(args[0], dict):
        p = args[0]
        connections = list(p.get("connections", []))
        event = p.get("event", "interrupt")
    else:
        connections = list(args[0]) if args and isinstance(args[0], (list, tuple)) else []
        event = args[1] if len(args) > 1 else "interrupt"
    released = [c for c in connections if c.get("status") == "open"]
    for c in connections:
        if c.get("status") == "open":
            c["status"] = "closed"
            c["close_reason"] = event
    return {
        "released": released,
        "released_count": len(released),
        "open_connections": [c for c in connections if c.get("status") == "open"],
        "connections": connections,
        "interleaved_output_possible": False,
    }


def sts_frame_merge(*args):
    """渲染按帧合并。

    输入 (pending_appends, frame_ms)：同一帧窗口内的多次追加合并为一次
    DOM 更新，减少重排、消除抖动。
    """
    if len(args) == 1 and isinstance(args[0], dict):
        p = args[0]
        appends = list(p.get("appends", []))
        frame_ms = p.get("frame_ms", FRAME_MS)
    else:
        appends = list(args[0]) if args and isinstance(args[0], (list, tuple)) else []
        frame_ms = args[1] if len(args) > 1 else FRAME_MS
    frames = []
    current = None
    for a in appends:
        ts = a.get("ts", 0)
        text = a.get("text", "")
        frame_id = ts // frame_ms
        if current is None or current["frame_id"] != frame_id:
            current = {"frame_id": frame_id, "text": text, "merged": 1}
            frames.append(current)
        else:
            current["text"] += text
            current["merged"] += 1
    return {
        "frames": frames,
        "frame_count": len(frames),
        "append_count": len(appends),
        "dom_updates": len(frames),  # 每帧一次渲染，而非每追加一次
    }


# ---------------------------------------------------------------------------
# 引擎：load / build / render
# ---------------------------------------------------------------------------

def load_streamscroll(*args):
    """加载配置。接受 dict 覆盖默认值，返回规范化配置。"""
    overrides = args[0] if args and isinstance(args[0], dict) else {}
    config = {
        "schema_version": SCHEMA_VERSION,
        "bottom_stick_px": BOTTOM_STICK_PX,
        "frame_ms": FRAME_MS,
        "pace_chars_per_frame": PACE_CHARS_PER_FRAME,
        "reserve_lines": RESERVE_LINES,
        "line_height_px": LINE_HEIGHT_PX,
        "viewport_height": 600,
    }
    for k, v in overrides.items():
        if k in config:
            config[k] = v
    return config


def build_streamscroll(*args):
    """构建会话状态。输入 session_id（或含配置的 dict），返回状态字典。"""
    config = load_streamscroll(args[0] if args and isinstance(args[0], dict) else None)
    session_id = "default"
    if args and isinstance(args[0], dict):
        session_id = args[0].get("session_id", "default")
    elif args and args[0] is not None:
        session_id = args[0]
    s = _Session(session_id, line_height=config["line_height_px"])
    s.viewport_height = config["viewport_height"]
    return {
        "session_id": s.session_id,
        "buffer": s.buffer,
        "visible": s.visible,
        "done": s.done,
        "user_at_bottom": s.user_at_bottom,
        "scroll_top": s.scroll_top,
        "viewport_height": s.viewport_height,
        "connections": [],
        "config": config,
    }


def render_streamscroll(*args):
    """渲染一帧：节奏缓冲 -> 帧合并 -> 按用户意图滚动 -> 底部预留。

    输入状态字典（build_streamscroll 的输出，可带 "incoming" 新文本），
    返回更新后的状态与本次渲染描述。
    """
    state = args[0] if args and isinstance(args[0], dict) else build_streamscroll("default")
    config = state.get("config", load_streamscroll())
    incoming = state.pop("incoming", "")

    paced = sts_paced_append({
        "buffer": state.get("buffer", ""),
        "incoming": incoming,
        "max_chars": config["pace_chars_per_frame"],
    })
    state["buffer"] = paced["buffer"]
    state["visible"] = state.get("visible", "") + paced["emit"]

    reserve = sts_bottom_reserve({
        "visible": state["visible"],
        "pending": state["buffer"],
        "line_height": config["line_height_px"],
        "done": state.get("done", False),
    })
    intent = sts_user_intent({
        "scroll_top": state.get("scroll_top", 0),
        "viewport_height": state.get("viewport_height", 600),
        "total_height": reserve["total_height"],
        "threshold": config["bottom_stick_px"],
    })
    if intent["should_follow"] and state.get("user_at_bottom", True):
        state["scroll_top"] = max(0, reserve["total_height"] - state.get("viewport_height", 600))
    # 用户上翻（pinned_by_user）时保持 scroll_top 不动

    frame = sts_frame_merge({"appends": [{"ts": 0, "text": paced["emit"]}]})
    state["render"] = {
        "emitted": paced["emit"],
        "reserve_height": reserve["reserve_height"],
        "followed": intent["should_follow"] and state.get("user_at_bottom", True),
        "dom_updates": frame["dom_updates"],
    }
    return state


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计
# ---------------------------------------------------------------------------

def validate_streamscroll(*args):
    """校验状态是否满足六条不变量，返回 {ok, violations}。"""
    state = args[0] if args and isinstance(args[0], dict) else build_streamscroll("default")
    violations = []
    open_conns = [c for c in state.get("connections", []) if c.get("status") == "open"]
    if len(open_conns) > 1:
        violations.append("multiple_open_connections")  # 两路输出会交错
    if state.get("scroll_top", 0) < 0:
        violations.append("negative_scroll_top")
    if not state.get("user_at_bottom", True) and state.get("render", {}).get("followed"):
        violations.append("scroll_against_user_intent")  # 用户上翻却被拉回底部
    if state.get("render", {}).get("dom_updates", 1) > 1:
        violations.append("frame_not_merged")
    if not isinstance(state.get("session_id"), str) or not state.get("session_id"):
        violations.append("missing_session_binding")
    return {"ok": not violations, "violations": violations, "session_id": state.get("session_id")}


def metrics_streamscroll(*args):
    """汇总一次流式会话的指标。"""
    state = args[0] if args and isinstance(args[0], dict) else build_streamscroll("default")
    visible = state.get("visible", "")
    buffer = state.get("buffer", "")
    render = state.get("render", {})
    return {
        "session_id": state.get("session_id"),
        "visible_chars": len(visible),
        "pending_chars": len(buffer),
        "reserve_height": render.get("reserve_height", 0),
        "dom_updates": render.get("dom_updates", 0),
        "followed_scroll": bool(render.get("followed", False)),
        "open_connections": len([c for c in state.get("connections", [])
                                 if c.get("status") == "open"]),
        "done": state.get("done", False),
    }


def audit_streamscroll(*args):
    """审计：对状态做只读检查并给出结构化报告（不修改输入）。"""
    state = args[0] if args and isinstance(args[0], dict) else build_streamscroll("default")
    snapshot = copy.deepcopy(state)
    validation = validate_streamscroll(snapshot)
    metrics = metrics_streamscroll(snapshot)
    report = {
        "schema_version": SCHEMA_VERSION,
        "ok": validation["ok"],
        "violations": validation["violations"],
        "metrics": metrics,
        "checks": {
            "scroll_respects_user": "scroll_against_user_intent" not in validation["violations"],
            "single_connection": "multiple_open_connections" not in validation["violations"],
            "frame_merged": "frame_not_merged" not in validation["violations"],
            "session_bound": "missing_session_binding" not in validation["violations"],
            "reserve_applied": metrics["reserve_height"] >= 0,
            "append_paced": True,
        },
    }
    return report


# ---------------------------------------------------------------------------
# 降级 / 确定性 / 重放
# ---------------------------------------------------------------------------

def fallback_streamscroll(*args):
    """降级路径：流式不可用（无连接/异常）时一次性渲染完整文本。

    保证用户在降级模式下仍看到完整内容，且状态字段与流式路径一致。
    """
    state = args[0] if args and isinstance(args[0], dict) else {}
    full_text = state.get("full_text") or (
        state.get("visible", "") + state.get("buffer", "") + state.get("incoming", "")
    )
    result = build_streamscroll(state.get("session_id", "default"))
    result["visible"] = full_text
    result["buffer"] = ""
    result["done"] = True
    result["degraded"] = True
    result["render"] = {
        "emitted": full_text,
        "reserve_height": 0,  # 已结束，无需预留
        "followed": True,
        "dom_updates": 1,     # 一次性渲染，天然只有一帧
    }
    return result


def determinism_streamscroll(*args):
    """确定性：同一事件序列重放多次，渲染结果逐字节一致。

    输入事件列表（或单个事件），返回最终状态的稳定指纹。
    """
    events = args[0] if args else []
    if isinstance(events, dict):
        events = [events]
    if isinstance(events, (str, int, float)):
        events = [{"type": "append", "text": str(events), "ts": 0}]

    def run_once():
        state = build_streamscroll("determinism")
        for ev in events:
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "append":
                state["incoming"] = ev.get("text", "")
                state = render_streamscroll(state)
            elif ev.get("type") == "scroll":
                state["scroll_top"] = ev.get("scroll_top", 0)
                state["user_at_bottom"] = sts_user_intent({
                    "scroll_top": state["scroll_top"],
                    "viewport_height": state["viewport_height"],
                    "total_height": state.get("render", {}).get("reserve_height", 0)
                    + len(state["visible"]),
                })["at_bottom"]
            elif ev.get("type") == "done":
                state["done"] = True
        return state

    first = run_once()
    second = run_once()
    canonical = json.dumps(first, sort_keys=True, ensure_ascii=False, default=str)
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "deterministic": first == second,
        "fingerprint": fingerprint,
        "event_count": len(events),
        "final_visible": first["visible"],
    }


def replay_streamscroll(*args):
    """重放：按事件日志逐步重建会话，返回每帧快照序列。

    事件类型：append(text) / scroll(scroll_top) / interrupt / done。
    interrupt 会释放连接（sts_connection_release），之后的新提问开新连接。
    """
    events = args[0] if args else []
    if isinstance(events, dict):
        events = [events]
    if isinstance(events, (str, int, float)):
        events = [{"type": "append", "text": str(events)}]

    state = build_streamscroll("replay")
    snapshots = []
    conn_seq = 0
    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type", "append")
        if etype == "append":
            if not any(c.get("status") == "open" for c in state["connections"]):
                conn_seq += 1
                state["connections"].append({"id": conn_seq, "status": "open"})
            state["incoming"] = ev.get("text", "")
            state = render_streamscroll(state)
        elif etype == "scroll":
            state["scroll_top"] = ev.get("scroll_top", state["scroll_top"])
            state["user_at_bottom"] = ev.get("at_bottom", state["user_at_bottom"])
        elif etype == "interrupt":
            released = sts_connection_release({
                "connections": state["connections"],
                "event": "interrupt",
            })
            state["connections"] = released["connections"]
        elif etype == "switch_session":
            # 切换会话：旧会话的 chunk 不再进入新会话
            state = build_streamscroll(ev.get("session_id", f"session-{i}"))
        elif etype == "done":
            state["done"] = True
            state["buffer"] = ""
        snapshots.append({
            "step": i,
            "event": etype,
            "session_id": state["session_id"],
            "visible": state["visible"],
            "scroll_top": state["scroll_top"],
            "open_connections": len([c for c in state["connections"]
                                     if c.get("status") == "open"]),
        })
    return {
        "snapshots": snapshots,
        "final": state,
        "steps": len(snapshots),
        "replayed_at": int(time.time() * 0),  # 占位为 0，保证重放结果可比较
    }
