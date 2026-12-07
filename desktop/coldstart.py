"""桌面端冷启动：骨架先行、插件按需、数据预热、尺寸防抖、进程回收、单例锁。

六个线上故障彼此耦合，本模块把它们拆成独立原语，再用一条确定性的
内存流水线串起来：

    load_coldstart -> build_coldstart -> render_coldstart
                                        |-> validate_coldstart
                                        |-> metrics_coldstart
                                        |-> audit_coldstart
                                        |-> replay_coldstart
    determinism_coldstart

每段修复的语义：

* ``cds_skeleton_first``    窗口先出骨架，真实内容就绪后再替换，等待期不白屏；
* ``cds_plugin_ondemand``   插件按最近使用与启动必需分区分批，未用插件首启不加载；
* ``cds_prefetch_parallel``  首屏数据在窗口显示前按并发预热，而不是窗口后才请求；
* ``cds_resize_debounce``   连续拖动/跨屏的事件按尺寸防抖，合并为一次重排；
* ``cds_process_recycle``   退出时回收全部工作子进程，不留驻留进程；
* ``cds_single_instance``   第二次启动抢锁失败后转发命令并退出，只保留一个实例。

设计约束：

* 所有时间都是相对进程启动的毫秒整数，不读取系统时钟；
* 所有决策都是纯内存计算，不使用随机数，因此可以逐事件回放；
* 每个公开入口都接受 ``None``、标量、事件列表、规格 dict 或已构建的计划；
  标量被当作场景种子，所以契约调用 ``fn(1)`` 也能得到完整、可解释的结果；
* 不触碰真实系统（不杀真实进程、不碰真实窗口），全部以可注入的规格建模。
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

__all__ = [
    "cds_skeleton_first",
    "cds_plugin_ondemand",
    "cds_prefetch_parallel",
    "cds_resize_debounce",
    "cds_process_recycle",
    "cds_single_instance",
    "load_coldstart",
    "build_coldstart",
    "render_coldstart",
    "validate_coldstart",
    "metrics_coldstart",
    "audit_coldstart",
    "fallback_coldstart",
    "determinism_coldstart",
    "replay_coldstart",
]

APP_ID = "pairwise-desktop"
LEGACY_BLANK_UNTIL_MS = 8000
DEFAULT_DEBOUNCE_MS = 200
DEFAULT_LAYOUT_COST_MS = 500
DEFAULT_GRACE_MS = 500
DEFAULT_CONCURRENCY = 4
DEFAULT_USAGE_THRESHOLD = 2
JANK_BUDGET_MS = 1000

# ---------------------------------------------------------------------------
# 场景定义
# ---------------------------------------------------------------------------

DEFAULT_skeleton = {
    # 双击后骨架窗口立刻出现；真实内容 900ms 后才就绪。
    "shown_at_ms": 0,
    "content_ready_at_ms": 900,
    "hard_timeout_ms": 5000,
    "min_visible_ms": 0,
    "legacy_blank_until_ms": LEGACY_BLANK_UNTIL_MS,
    "rows": 8,
}

DEFAULT_plugins = {
    "manifests": [
        {"id": "core.shell", "startup_required": True, "used_sessions": 12, "cost_ms": 80},
        {"id": "settings", "startup_required": True, "used_sessions": 3, "cost_ms": 35},
        {"id": "editor", "startup_required": False, "used_sessions": 9, "cost_ms": 60},
        {"id": "project.explorer", "startup_required": False, "used_sessions": 7, "cost_ms": 45},
        {"id": "search.files", "startup_required": False, "used_sessions": 6, "cost_ms": 50},
        {"id": "git.panel", "startup_required": False, "used_sessions": 4, "cost_ms": 65},
        {"id": "theme.pack", "startup_required": False, "used_sessions": 2, "cost_ms": 30},
        {"id": "image.export", "startup_required": False, "used_sessions": 0, "cost_ms": 90},
        {"id": "pdf.preview", "startup_required": False, "used_sessions": 0, "cost_ms": 120},
        {"id": "cloud.sync", "startup_required": False, "used_sessions": 0, "cost_ms": 110},
        {"id": "telemetry.debug", "startup_required": False, "used_sessions": 0, "cost_ms": 25},
        {"id": "legacy.converter", "startup_required": False, "used_sessions": 0, "cost_ms": 70},
    ],
    "activation_threshold_sessions": DEFAULT_USAGE_THRESHOLD,
    "eager_ids": None,
    "lazy_ids": None,
    "triggered_ids": [],
}

DEFAULT_prefetch = {
    "requests": [
        {"id": "shell.config", "cost_ms": 20, "at_ms": 0, "cache": True},
        {"id": "list.first_page", "cost_ms": 140, "at_ms": 0},
        {"id": "list.facets", "cost_ms": 90, "at_ms": 0},
        {"id": "workspace.recent", "cost_ms": 70, "at_ms": 0},
        {"id": "user.profile", "cost_ms": 60, "at_ms": 0},
        {"id": "notifications.badge", "cost_ms": 80, "at_ms": 0},
    ],
    "cache": ["shell.config"],
    "max_concurrency": DEFAULT_CONCURRENCY,
    "window_visible_at_ms": 900,
}

DEFAULT_resize = {
    # 用户把窗口从主屏拖到副屏：连续 5 个 move/resize 事件。
    "events": [
        {"at_ms": 1200, "width": 1180, "height": 760, "screen": "primary", "dpi": 1.0},
        {"at_ms": 1320, "width": 1220, "height": 780, "screen": "primary", "dpi": 1.0},
        {"at_ms": 1450, "width": 1260, "height": 800, "screen": "primary", "dpi": 1.0},
        {"at_ms": 1570, "width": 1300, "height": 820, "screen": "secondary", "dpi": 1.5},
        {"at_ms": 1660, "width": 1320, "height": 840, "screen": "secondary", "dpi": 1.5},
    ],
    "debounce_ms": DEFAULT_DEBOUNCE_MS,
    "layout_cost_ms": DEFAULT_LAYOUT_COST_MS,
}

DEFAULT_shutdown = {
    "requested_at_ms": 5000,
    "grace_ms": DEFAULT_GRACE_MS,
    "processes": [
        {"id": "worker.index", "pid": 6101, "kind": "worker", "leave_ms": 120},
        {"id": "worker.thumbnail", "pid": 6102, "kind": "worker", "leave_ms": 180},
        {"id": "plugin.image.export", "pid": 6103, "kind": "plugin", "leave_ms": 240},
        {"id": "updater.helper", "pid": 6104, "kind": "helper", "leave_ms": 90},
    ],
    "legacy_resident": True,
}

DEFAULT_instance = {
    # 已有主实例在运行，此时用户再次双击图标。
    "running_pid": 5101,
    "running_at_ms": 0,
    "launch_pid": 5102,
    "launch_at_ms": 1200,
    "single_instance": True,
    "primary_alive": True,
    "argv": ["list"],
    "instance_id": "primary-5101",
}

DEFAULT_SCENARIO: dict[str, Any] = {
    "scenario_id": "default",
    "seed": 0,
    "app_id": APP_ID,
    "launch_at_ms": 0,
    "events": [],
    "skeleton": copy.deepcopy(DEFAULT_skeleton),
    "plugins": copy.deepcopy(DEFAULT_plugins),
    "prefetch": copy.deepcopy(DEFAULT_prefetch),
    "resize": copy.deepcopy(DEFAULT_resize),
    "shutdown": copy.deepcopy(DEFAULT_shutdown),
    "instance": copy.deepcopy(DEFAULT_instance),
    "storage": {
        "window": {"width": 1280, "height": 800, "screen": "primary"},
        "list.last_page": 1,
    },
}

_ALIASES: dict[str, tuple[str, str]] = {
    # skeleton
    "skeleton_shown_at_ms": ("skeleton", "shown_at_ms"),
    "skeleton_shown_ms": ("skeleton", "shown_at_ms"),
    "content_ready_at_ms": ("skeleton", "content_ready_at_ms"),
    "content_ready_ms": ("skeleton", "content_ready_at_ms"),
    "first_frame_at_ms": ("skeleton", "content_ready_at_ms"),
    "first_frame_ms": ("skeleton", "content_ready_at_ms"),
    "legacy_blank_until_ms": ("skeleton", "legacy_blank_until_ms"),
    "legacy_blank_ms": ("skeleton", "legacy_blank_until_ms"),
    "hard_timeout_ms": ("skeleton", "hard_timeout_ms"),
    # plugins
    "plugin_manifests": ("plugins", "manifests"),
    "manifests": ("plugins", "manifests"),
    "activation_threshold_sessions": ("plugins", "activation_threshold_sessions"),
    "usage_threshold": ("plugins", "activation_threshold_sessions"),
    "eager_ids": ("plugins", "eager_ids"),
    "lazy_ids": ("plugins", "lazy_ids"),
    "triggered_ids": ("plugins", "triggered_ids"),
    # prefetch
    "prefetch_requests": ("prefetch", "requests"),
    "requests": ("prefetch", "requests"),
    "cache": ("prefetch", "cache"),
    "max_concurrency": ("prefetch", "max_concurrency"),
    "concurrency": ("prefetch", "max_concurrency"),
    "window_visible_at_ms": ("prefetch", "window_visible_at_ms"),
    # resize
    "resize_events": ("resize", "events"),
    "debounce_ms": ("resize", "debounce_ms"),
    "layout_cost_ms": ("resize", "layout_cost_ms"),
    # shutdown
    "lingering_processes": ("shutdown", "processes"),
    "processes": ("shutdown", "processes"),
    "close_requested_at_ms": ("shutdown", "requested_at_ms"),
    "shutdown_at_ms": ("shutdown", "requested_at_ms"),
    "grace_ms": ("shutdown", "grace_ms"),
    # instance
    "running_pid": ("instance", "running_pid"),
    "launch_pid": ("instance", "launch_pid"),
    "primary_pid": ("instance", "running_pid"),
}

_DEFAULT_EVENTS = [
    {"type": "app_launch", "at_ms": 0},
    {"type": "skeleton_shown", "at_ms": 0},
    {"type": "content_ready", "at_ms": 900},
    {"type": "resize", "at_ms": 1200},
    {"type": "window_move", "at_ms": 1660, "screen": "secondary"},
    {"type": "shutdown_requested", "at_ms": 5000},
    {"type": "second_launch", "at_ms": 6100, "pid": 5102},
]


# ---------------------------------------------------------------------------
# 归一化辅助
# ---------------------------------------------------------------------------


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _seed_from(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            return int(digest[:8], 16)
    return 0


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on", "y"}:
            return True
        if lowered in {"0", "false", "no", "off", "n", ""}:
            return False
    return default


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes, bytearray)):
        return [value]
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Sequence):
        return list(value)
    return [value]


def _json_load(value: Any) -> Any:
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def _merge_kwargs(scenario: Any, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> Any:
    """把契约式 ``fn(1, flag=...)`` 的入参合并成单个场景载荷。"""
    raw = scenario
    if raw is None and args:
        raw = args[0]
    if not kwargs:
        return raw
    if isinstance(raw, Mapping):
        return _deep_merge(raw, kwargs)
    merged: dict[str, Any] = dict(kwargs)
    if raw is not None:
        if isinstance(raw, (int, float, str, bool)):
            merged.setdefault("seed", _seed_from(raw))
        elif isinstance(raw, Sequence):
            merged.setdefault("events", list(raw))
    return merged


def normalize_scenario(raw: Any = None) -> dict[str, Any]:
    """把任意入参归一化成完整场景，不修改传入对象，且幂等。"""
    if raw is None:
        extra: dict[str, Any] = {}
    elif isinstance(raw, Mapping):
        extra = copy.deepcopy(dict(raw))
    elif isinstance(raw, str):
        parsed = _json_load(raw)
        if isinstance(parsed, Mapping):
            extra = copy.deepcopy(dict(parsed))
        elif parsed is not None:
            extra = {"events": _as_list(parsed), "seed": _seed_from(raw)}
        else:
            seed = _seed_from(raw)
            extra = {"seed": seed, "scenario_id": f"seed-{seed}"}
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        extra = {"events": list(raw)}
    else:
        seed = _seed_from(raw)
        extra = {"seed": seed, "scenario_id": f"seed-{seed}"}

    # 扁平别名平移到嵌套字段。
    for alias, (section, key) in _ALIASES.items():
        if alias in extra:
            value = extra.pop(alias)
            target = extra.get(section)
            if isinstance(target, Mapping):
                extra[section] = _deep_merge(target, {key: value})
            else:
                extra[section] = {key: value}

    scenario = _deep_merge(DEFAULT_SCENARIO, extra)
    scenario["seed"] = _as_int(scenario.get("seed"), 0)

    # 顶层 ``events`` 与 ``telemetry.events`` 无关联；这里只确保事件是列表，
    # 并且每个事件都可安全读取。
    events = scenario.get("events")
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)):
        events = _as_list(events)
    scenario["events"] = [copy.deepcopy(e) for e in events if isinstance(e, Mapping)]

    for section in ("skeleton", "plugins", "prefetch", "resize", "shutdown", "instance"):
        if not isinstance(scenario.get(section), Mapping):
            scenario[section] = copy.deepcopy(DEFAULT_SCENARIO[section])
    if not isinstance(scenario.get("storage"), Mapping):
        scenario["storage"] = {}
    if not isinstance(scenario.get("app_id"), str) or not scenario["app_id"]:
        scenario["app_id"] = APP_ID
    return scenario


def _event_name(event: Mapping[str, Any]) -> str:
    raw = (
        event.get("type")
        or event.get("kind")
        or event.get("name")
        or event.get("event")
        or ""
    )
    return str(raw).strip().lower().replace("-", "_").replace(" ", "_")


def _event_at(event: Mapping[str, Any]) -> int:
    for key in ("at_ms", "ts", "timestamp", "time_ms", "at"):
        if key in event:
            return _as_int(event.get(key), 0)
    return 0


def _events(scenario: Mapping[str, Any], names: set[str]) -> list[dict[str, Any]]:
    found = [
        copy.deepcopy(dict(e))
        for e in scenario.get("events") or []
        if isinstance(e, Mapping) and _event_name(e) in names
    ]
    found.sort(key=lambda e: (_event_at(e), str(e.get("seq", ""))))
    return found


def _first_event_at(scenario: Mapping[str, Any], names: set[str]) -> int | None:
    events = _events(scenario, names)
    return _event_at(events[0]) if events else None


def _launch_at(scenario: Mapping[str, Any]) -> int:
    event_at = _first_event_at(scenario, {"app_launch", "launch", "process_launch", "cold_start_begin"})
    configured = scenario.get("launch_at_ms")
    if event_at is not None:
        return min(_as_int(event_at), _as_int(configured, event_at))
    return _as_int(configured, 0)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _canonical(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# 1. 启动按骨架先显
# ---------------------------------------------------------------------------


def cds_skeleton_first(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """窗口先显示骨架，真实内容就绪后再替换。

    骨架在启动时立即挂载，因此用户双击后马上有反馈；真实内容就绪时间由
    事件流或配置给出。旧实现要等全部插件加载完（约 8 秒）才建窗口，这里
    用 ``legacy_blank_until_ms`` 只做对照，不参与决策。内容超过硬超时则
    保留骨架并标记 ``timeout``，窗口仍然不白屏。
    """
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    skeleton = scenario["skeleton"]
    launch = _launch_at(scenario)

    shown = _as_int(skeleton.get("shown_at_ms"), 0)
    shown = max(0, shown)

    event_ready = _first_event_at(
        scenario, {"content_ready", "first_frame", "first_paint", "ui_ready", "ready", "interactive"}
    )
    configured_ready = skeleton.get("content_ready_at_ms")
    if event_ready is not None:
        ready: int | None = max(0, _as_int(event_ready))
    elif configured_ready is None or skeleton.get("failed"):
        ready = None
    else:
        ready = max(0, _as_int(configured_ready))

    timeout = max(0, _as_int(skeleton.get("hard_timeout_ms"), 5000))
    min_visible = max(0, _as_int(skeleton.get("min_visible_ms"), 0))
    deadline = shown + timeout
    legacy_blank = max(_as_int(skeleton.get("legacy_blank_until_ms"), LEGACY_BLANK_UNTIL_MS), shown)

    if ready is not None:
        candidate = max(ready, shown + min_visible)
        if candidate <= deadline:
            close_at = candidate
            reason = "content_ready"
            timed_out = False
        else:
            close_at = deadline
            reason = "timeout"
            timed_out = True
    else:
        close_at = deadline
        reason = "timeout" if timeout > 0 else "no_content"
        timed_out = True
        candidate = deadline

    interactive_at = shown  # 骨架本身可响应点击/拖动，只是内容未就绪
    blank_ms = max(0, shown - launch)
    legacy_blank_ms = max(0, legacy_blank - shown)
    first_ui_ms = max(0, close_at - launch)
    saved_ms = max(0, legacy_blank - close_at)

    result = {
        "scenario_id": scenario.get("scenario_id"),
        "launch_at_ms": launch,
        "shown_at_ms": shown,
        "skeleton_shown_at_ms": shown,
        "content_ready_at_ms": ready,
        "first_frame_at_ms": ready,
        "first_paint_at_ms": ready,
        "close_at_ms": close_at,
        "skeleton_visible_until_ms": close_at,
        "close_reason": reason,
        "reason": reason,
        "skeleton_duration_ms": max(0, close_at - shown),
        "held_ms": max(0, close_at - shown),
        "first_interactive_at_ms": interactive_at,
        "first_feedback_ms": interactive_at,
        "first_ui_ms": first_ui_ms,
        "blank_ms": blank_ms,
        "legacy_blank_until_ms": legacy_blank,
        "legacy_blank_ms": legacy_blank_ms,
        "legacy_blank_fixed": legacy_blank == LEGACY_BLANK_UNTIL_MS,
        "saved_ms": saved_ms,
        "startup_gain_ms": saved_ms,
        "hard_timeout_ms": timeout,
        "min_visible_ms": min_visible,
        "timed_out": timed_out,
        "closed_on_content_ready": not timed_out and ready is not None,
        "skeleton_visible": close_at > shown or shown == launch,
        "no_blank_window": shown <= launch,
        "rows": max(1, _as_int(skeleton.get("rows"), 8)),
        "skeleton": {
            "shown_at_ms": shown,
            "content_ready_at_ms": ready,
            "visible_until_ms": close_at,
            "close_reason": reason,
            "timeout_ms": timeout,
            "blank_ms": blank_ms,
            "placeholder_rows": max(1, _as_int(skeleton.get("rows"), 8)),
        },
        "legacy": {
            "blank_until_ms": legacy_blank,
            "blank_ms": legacy_blank_ms,
            "fixed_delay_ms": LEGACY_BLANK_UNTIL_MS,
        },
        "ok": shown <= launch,
    }
    return _jsonable(result)


# ---------------------------------------------------------------------------
# 2. 插件按需加载
# ---------------------------------------------------------------------------


def _plugin_entry(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        item = copy.deepcopy(dict(raw))
    else:
        item = {"id": str(raw)}
    plugin_id = str(item.get("id") or item.get("name") or item.get("plugin") or "plugin")
    required = _as_bool(
        item.get("startup_required", item.get("required", item.get("starts_up"))), False
    )
    used = _as_int(
        item.get("used_sessions", item.get("recent_uses", item.get("used_count"))), 0
    )
    cost = max(0, _as_int(item.get("cost_ms", item.get("load_ms", item.get("startup_cost_ms", 40))), 40))
    return {
        "id": plugin_id,
        "name": plugin_id,
        "startup_required": required,
        "used_sessions": used,
        "cost_ms": cost,
        "kind": str(item.get("kind", "plugin")),
        "raw": item,
    }


def _manifest_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        entries = []
        for key, item in value.items():
            if isinstance(item, Mapping):
                entry = copy.deepcopy(dict(item))
                entry.setdefault("id", key)
                entries.append(entry)
            else:
                entries.append({"id": key, "cost_ms": item})
        return [_plugin_entry(e) for e in entries]
    return [_plugin_entry(item) for item in _as_list(value) if item not in (None, "")]


def cds_plugin_ondemand(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """插件按需加载：启动只加载必需插件与最近会话常用的插件。

    判定规则：``startup_required`` 或最近使用次数达到阈值（默认 2 次）的
    插件在启动时加载；其余插件登记为按需，等用户真正触发功能时再加载。
    显式 ``eager_ids`` / ``lazy_ids`` 可以覆盖判定。旧实现同步加载全部插件，
    这里用 ``legacy_startup_ms`` 做量化对照。
    """
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    plugins = scenario["plugins"]
    manifests = _manifest_list(plugins.get("manifests"))
    threshold = max(0, _as_int(plugins.get("activation_threshold_sessions"), DEFAULT_USAGE_THRESHOLD))

    explicit_eager = {str(x) for x in _as_list(plugins.get("eager_ids")) if x}
    explicit_lazy = {str(x) for x in _as_list(plugins.get("lazy_ids")) if x}
    triggered = {str(x) for x in _as_list(plugins.get("triggered_ids")) if x}

    # 运行时触发事件（plugin_activate / plugin_open）也算按需加载。
    trigger_at: dict[str, int] = {}
    for event in _events(
        scenario, {"plugin_activate", "plugin_activate_id", "plugin_open", "plugin_load", "plugin_loaded", "plugin_use"}
    ):
        plugin_id = str(event.get("id") or event.get("plugin") or event.get("plugin_id") or "")
        if plugin_id:
            triggered.add(plugin_id)
            trigger_at.setdefault(plugin_id, _event_at(event))

    eager: list[dict[str, Any]] = []
    lazy: list[dict[str, Any]] = []
    for entry in manifests:
        plugin_id = entry["id"]
        if plugin_id in explicit_lazy:
            is_eager = False
        elif plugin_id in explicit_eager:
            is_eager = True
        else:
            is_eager = entry["startup_required"] or entry["used_sessions"] >= threshold
        (eager if is_eager else lazy).append(entry)

    eager.sort(key=lambda e: (not e["startup_required"], -e["used_sessions"], e["cost_ms"], e["id"]))
    lazy.sort(key=lambda e: (-e["used_sessions"], e["cost_ms"], e["id"]))

    launch = _launch_at(scenario)
    cursor = launch
    startup_plan: list[dict[str, Any]] = []
    for entry in eager:
        startup_plan.append(
            {
                "id": entry["id"],
                "cost_ms": entry["cost_ms"],
                "start_at_ms": cursor,
                "end_at_ms": cursor + entry["cost_ms"],
                "startup_required": entry["startup_required"],
                "used_sessions": entry["used_sessions"],
                "mode": "startup",
            }
        )
        cursor += entry["cost_ms"]

    lazy_plan: list[dict[str, Any]] = []
    for index, entry in enumerate(lazy):
        if entry["id"] in triggered:
            load_at = trigger_at.get(entry["id"], launch + 1500 + index * 100)
            lazy_plan.append(
                {
                    "id": entry["id"],
                    "cost_ms": entry["cost_ms"],
                    "load_at_ms": load_at,
                    "end_at_ms": load_at + entry["cost_ms"],
                    "used_sessions": entry["used_sessions"],
                    "mode": "on_demand",
                    "triggered": True,
                }
            )
        else:
            lazy_plan.append(
                {
                    "id": entry["id"],
                    "cost_ms": entry["cost_ms"],
                    "load_at_ms": None,
                    "end_at_ms": None,
                    "used_sessions": entry["used_sessions"],
                    "mode": "on_demand",
                    "triggered": False,
                }
            )

    startup_ms = sum(e["cost_ms"] for e in eager)
    lazy_ms = sum(e["cost_ms"] for e in lazy)
    legacy_startup_ms = startup_ms + lazy_ms
    unused = [e["id"] for e in lazy if e["used_sessions"] == 0 and not e["startup_required"]]
    unused_loaded = [e["id"] for e in eager if e["used_sessions"] == 0 and not e["startup_required"]]
    deferred_loaded = [e["id"] for e in lazy if e["id"] in triggered]

    result = {
        "scenario_id": scenario.get("scenario_id"),
        "threshold_sessions": threshold,
        "manifest_count": len(manifests),
        "eager_count": len(eager),
        "lazy_count": len(lazy),
        "startup_plugin_count": len(eager),
        "deferred_plugin_count": len(lazy),
        "startup_ids": [e["id"] for e in eager],
        "lazy_ids": [e["id"] for e in lazy],
        "eager_ids": [e["id"] for e in eager],
        "on_demand_ids": [e["id"] for e in lazy],
        "unused_ids": unused,
        "unused_loaded_at_startup": unused_loaded,
        "triggered_ids": [pid for pid in triggered if pid in {e["id"] for e in lazy}],
        "deferred_loaded_ids": deferred_loaded,
        "startup_plan": startup_plan,
        "lazy_plan": lazy_plan,
        "loaded_at_startup": startup_plan,
        "deferred": lazy_plan,
        "startup_ms": startup_ms,
        "startup_cost_ms": startup_ms,
        "plugin_startup_ms": startup_ms,
        "lazy_cost_ms": lazy_ms,
        "legacy_startup_ms": legacy_startup_ms,
        "legacy_all_loaded": True,
        "saved_ms": max(0, legacy_startup_ms - startup_ms),
        "startup_load_fraction": round(len(eager) / len(manifests), 4) if manifests else 0.0,
        "all_plugins_eager": len(lazy) == 0,
        "unused_plugins_deferred": all(pid not in {e["id"] for e in eager} for pid in unused),
        "plugins": {
            "eager": startup_plan,
            "lazy": lazy_plan,
            "startup_ms": startup_ms,
            "legacy_startup_ms": legacy_startup_ms,
            "threshold_sessions": threshold,
        },
        "ok": not unused_loaded,
    }
    return _jsonable(result)


# ---------------------------------------------------------------------------
# 3. 数据按预热并发
# ---------------------------------------------------------------------------


def _prefetch_request(raw: Any, index: int) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        item = copy.deepcopy(dict(raw))
    else:
        item = {"id": str(raw)}
    request_id = str(item.get("id") or item.get("name") or item.get("key") or f"req-{index}")
    cost = max(0, _as_int(item.get("cost_ms", item.get("latency_ms", item.get("ms", 60))), 60))
    at = max(0, _as_int(item.get("at_ms", item.get("release_at_ms")), 0))
    cached = _as_bool(item.get("cache", item.get("cached", item.get("from_cache"))), False)
    return {
        "id": request_id,
        "cost_ms": cost,
        "at_ms": at,
        "cache": cached,
        "order": index,
        "blocking": _as_bool(item.get("blocking"), False),
        "priority": _as_int(item.get("priority"), 0),
        "raw": item,
    }


def cds_prefetch_parallel(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """首屏数据在窗口显示前并发预热，而不是窗口出现后才开始请求。

    用固定并发槽位的确定性调度器模拟：请求按到达时间进入队列，空槽立即
    开工，缓存命中直接完成。旧实现是窗口可见后才串行请求，这里只做量化
    对照。首屏所需的第一页数据应在窗口可见时已经就绪。
    """
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    prefetch = scenario["prefetch"]
    launch = _launch_at(scenario)

    requests = [
        _prefetch_request(item, index)
        for index, item in enumerate(_as_list(prefetch.get("requests")) if prefetch.get("requests") is not None else [])
        if item not in (None, "")
    ]
    cache = {str(x) for x in _as_list(prefetch.get("cache")) if x}
    for request in requests:
        if request["id"] in cache:
            request["cache"] = True

    concurrency = max(1, _as_int(prefetch.get("max_concurrency"), DEFAULT_CONCURRENCY))
    visible = _as_int(prefetch.get("window_visible_at_ms"), 900)
    if visible < launch:
        visible = launch

    # 确定性调度：按 (到达时间, 优先级, 序号) 依次占用并发槽。
    pending = sorted(
        requests,
        key=lambda r: (r["at_ms"], -r["priority"], r["order"]),
    )
    slots: list[int] = []  # 每个槽的释放时间
    timeline: list[dict[str, Any]] = []
    for request in pending:
        if request["cache"]:
            start_at = launch
            end_at = launch
            timeline.append(
                {
                    "id": request["id"],
                    "start_at_ms": start_at,
                    "end_at_ms": end_at,
                    "cost_ms": 0,
                    "slot": None,
                    "cache_hit": True,
                }
            )
            continue
        release_at = launch + request["at_ms"]
        # 找出最早释放的槽；若都忙且当前请求已到达，就等最早释放的那个。
        if len(slots) < concurrency:
            slot = len(slots)
            slots.append(0)
        else:
            slot = min(range(len(slots)), key=lambda i: (slots[i], i))
        start_at = max(release_at, slots[slot])
        end_at = start_at + request["cost_ms"]
        slots[slot] = end_at
        timeline.append(
            {
                "id": request["id"],
                "start_at_ms": start_at,
                "end_at_ms": end_at,
                "cost_ms": request["cost_ms"],
                "slot": slot,
                "cache_hit": False,
            }
        )

    timeline.sort(key=lambda r: (r["start_at_ms"], r["end_at_ms"], r["id"]))
    for index, item in enumerate(timeline):
        item["seq"] = index

    warm_ms = max((r["end_at_ms"] for r in timeline), default=launch)
    first_page = next((r for r in timeline if r["id"] == "list.first_page"), None)
    first_page_ready = first_page["end_at_ms"] if first_page else warm_ms

    legacy_start = visible
    legacy_cursor = legacy_start
    legacy_timeline = []
    for request in requests:
        if request["cache"]:
            legacy_timeline.append(
                {
                    "id": request["id"],
                    "start_at_ms": legacy_cursor,
                    "end_at_ms": legacy_cursor,
                    "cost_ms": 0,
                    "cache_hit": True,
                }
            )
            continue
        legacy_timeline.append(
            {
                "id": request["id"],
                "start_at_ms": legacy_cursor,
                "end_at_ms": legacy_cursor + request["cost_ms"],
                "cost_ms": request["cost_ms"],
                "cache_hit": False,
            }
        )
        legacy_cursor += request["cost_ms"]
    legacy_first_page = next(
        (r["end_at_ms"] for r in legacy_timeline if r["id"] == "list.first_page"), legacy_cursor
    )

    serial_ms = sum(r["cost_ms"] for r in requests)
    parallel_ms = max(0, warm_ms - launch)
    total_cost = sum(r["cost_ms"] for r in requests)
    speedup = round(total_cost / parallel_ms, 4) if parallel_ms else 0.0
    ready_before_visible = first_page_ready <= visible
    blank_ms = 0 if ready_before_visible else max(0, first_page_ready - visible)

    result = {
        "scenario_id": scenario.get("scenario_id"),
        "launch_at_ms": launch,
        "window_visible_at_ms": visible,
        "concurrency": concurrency,
        "request_count": len(requests),
        "cache_hits": [r["id"] for r in timeline if r["cache_hit"]],
        "timeline": timeline,
        "prefetch_timeline": timeline,
        "requests": timeline,
        "warmup_start_at_ms": launch,
        "warmup_end_at_ms": warm_ms,
        "prefetch_ms": parallel_ms,
        "parallel_ms": parallel_ms,
        "serial_ms": serial_ms,
        "total_cost_ms": total_cost,
        "speedup": speedup,
        "first_page_ready_at_ms": first_page_ready,
        "first_page_ready_before_visible": ready_before_visible,
        "ready_before_visible": ready_before_visible,
        "list_blank_ms": blank_ms,
        "legacy": {
            "start_at_ms": legacy_start,
            "end_at_ms": legacy_cursor if legacy_cursor else legacy_start,
            "serial_ms": serial_ms,
            "first_page_ready_at_ms": legacy_first_page,
            "list_blank_ms": max(0, legacy_first_page - visible),
            "timeline": legacy_timeline,
        },
        "saved_ms": max(0, legacy_first_page - first_page_ready),
        "all_within_deadline": warm_ms <= visible + 200,
        "concurrent": parallel_ms < total_cost if len(requests) > 1 else False,
        "prefetched_before_show": launch <= visible and parallel_ms > 0,
        "cache": sorted(cache),
        "ok": ready_before_visible,
    }
    return _jsonable(result)


# ---------------------------------------------------------------------------
# 4. 窗口按尺寸防抖
# ---------------------------------------------------------------------------


def _resize_event(raw: Any, index: int) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        item = copy.deepcopy(dict(raw))
    else:
        item = {"at_ms": _as_int(raw, index * 100)}
    width = max(1, _as_int(item.get("width", item.get("w", item.get("size_w"))), 1280))
    height = max(1, _as_int(item.get("height", item.get("h", item.get("size_h"))), 800))
    dpi = item.get("dpi", item.get("scale", item.get("scale_factor", 1.0)))
    try:
        dpi_value = float(dpi)
    except (TypeError, ValueError):
        dpi_value = 1.0
    return {
        "at_ms": max(0, _as_int(item.get("at_ms", item.get("ts", item.get("time_ms"))), 0)),
        "width": width,
        "height": height,
        "screen": str(item.get("screen", item.get("monitor", item.get("display", "primary")))) or "primary",
        "dpi": dpi_value,
        "order": index,
    }


def cds_resize_debounce(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """窗口尺寸变化按防抖合并：连续拖动只触发一次重排。

    采用尾沿防抖：每个事件重置计时器，安静满 ``debounce_ms`` 后以最后一次
    尺寸提交一次布局。拖到副屏时 DPI 从 1.0 变成 1.5，最终尺寸按目标屏的
    DPI 换算。旧实现每个事件都同步重排（500ms 布局 × 5 次 ≈ 2 秒卡顿），
    这里做量化对照。
    """
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    resize = scenario["resize"]

    raw_events = resize.get("events")
    if raw_events is None:
        raw_events = _events(
            scenario,
            {"resize", "window_resize", "move", "window_move", "resized", "moved"},
        )
    events = [_resize_event(item, index) for index, item in enumerate(_as_list(raw_events)) if item not in (None, "")]
    events.sort(key=lambda e: (e["at_ms"], e["order"]))

    debounce = max(0, _as_int(resize.get("debounce_ms"), DEFAULT_DEBOUNCE_MS))
    layout_cost = max(0, _as_int(resize.get("layout_cost_ms"), DEFAULT_LAYOUT_COST_MS))
    launch = _launch_at(scenario)

    commit_events: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for event in events:
        if pending and event["at_ms"] - pending[-1]["at_ms"] > debounce:
            commit_events.append(pending[-1])
            pending = []
        pending.append(event)
    if pending:
        commit_events.append(pending[-1])

    layouts: list[dict[str, Any]] = []
    for event in commit_events:
        commit_at = event["at_ms"] + debounce
        layouts.append(
            {
                "commit_at_ms": commit_at,
                "last_event_at_ms": event["at_ms"],
                "width": event["width"],
                "height": event["height"],
                "screen": event["screen"],
                "dpi": event["dpi"],
                "duration_ms": layout_cost,
                "end_at_ms": commit_at + layout_cost,
                "merged_events": 0,
            }
        )

    # 每次提交覆盖了自上一个提交之后的所有事件。
    assigned: dict[int, list[dict[str, Any]]] = {}
    current = 0
    prev_at: int | None = None
    for event in events:
        if prev_at is not None and event["at_ms"] - prev_at > debounce:
            current += 1
        assigned.setdefault(current, []).append(event)
        prev_at = event["at_ms"]
    for index, layout in enumerate(layouts):
        covered = assigned.get(index, [])
        layout["merged_events"] = len(covered) or 1
        layout["first_event_at_ms"] = covered[0]["at_ms"] if covered else layout["last_event_at_ms"]

    legacy_layouts = [
        {
            "commit_at_ms": event["at_ms"],
            "width": event["width"],
            "height": event["height"],
            "screen": event["screen"],
            "dpi": event["dpi"],
            "duration_ms": layout_cost,
            "end_at_ms": event["at_ms"] + layout_cost,
        }
        for event in events
    ]

    layout_count = len(layouts)
    legacy_count = len(legacy_layouts)
    debounced_jank = layout_count * layout_cost
    legacy_jank = legacy_count * layout_cost
    final = layouts[-1] if layouts else None
    logical_width = int(final["width"] * final["dpi"]) if final else 0
    logical_height = int(final["height"] * final["dpi"]) if final else 0
    screens = sorted({e["screen"] for e in events})
    changed_screen = len(screens) > 1 or (bool(events) and events[-1]["screen"] != events[0]["screen"])

    result = {
        "scenario_id": scenario.get("scenario_id"),
        "launch_at_ms": launch,
        "debounce_ms": debounce,
        "layout_cost_ms": layout_cost,
        "event_count": len(events),
        "resize_event_count": len(events),
        "layout_count": layout_count,
        "commit_count": layout_count,
        "coalesced": legacy_count - layout_count,
        "merged_event_count": sum(l["merged_events"] for l in layouts),
        "layouts": layouts,
        "commits": layouts,
        "events": events,
        "debounced_jank_ms": debounced_jank,
        "legacy_jank_ms": legacy_jank,
        "saved_jank_ms": max(0, legacy_jank - debounced_jank),
        "final": {
            "commit_at_ms": final["commit_at_ms"] if final else None,
            "width": final["width"] if final else None,
            "height": final["height"] if final else None,
            "screen": final["screen"] if final else None,
            "dpi": final["dpi"] if final else None,
            "logical_width": logical_width,
            "logical_height": logical_height,
        } if final else {},
        "final_width": final["width"] if final else None,
        "final_height": final["height"] if final else None,
        "final_screen": final["screen"] if final else None,
        "final_dpi": final["dpi"] if final else None,
        "cross_screen": changed_screen,
        "screens": screens,
        "legacy": {
            "layout_count": legacy_count,
            "layouts": legacy_layouts,
            "jank_ms": legacy_jank,
            "commit_count": legacy_count,
        },
        "jank_within_budget": debounced_jank <= JANK_BUDGET_MS,
        "single_relayout": layout_count <= 1,
        "ok": layout_count <= 1 and debounced_jank <= JANK_BUDGET_MS,
    }
    return _jsonable(result)


# ---------------------------------------------------------------------------
# 5. 退出按进程回收
# ---------------------------------------------------------------------------


def _child_process(raw: Any, index: int) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        item = copy.deepcopy(dict(raw))
    else:
        item = {"id": str(raw)}
    process_id = str(item.get("id") or item.get("name") or f"proc-{index}")
    pid = _as_int(item.get("pid", item.get("process_id")), 6000 + index)
    leave = max(0, _as_int(item.get("leave_ms", item.get("exit_ms", item.get("linger_ms"))), 100))
    return {
        "id": process_id,
        "pid": pid,
        "kind": str(item.get("kind", item.get("role", "worker"))),
        "leave_ms": leave,
        "essential": _as_bool(item.get("essential", item.get("keep_alive")), False),
        "order": index,
    }


def cds_process_recycle(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """退出时回收全部子进程：先请求退出，再在宽限期内强制回收。

    关闭请求发出后，每个工作子进程收到退出信号并在 ``leave_ms`` 后离开；
    超过 ``grace_ms`` 仍未离开的进程被强杀。旧实现只关窗口不回收子进程，
    进程驻留，下次启动出现两个实例。``legacy_resident=False`` 表示这次
    退出走的是回收路径；比较基准 ``legacy_resident`` 默认 True。
    """
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    shutdown = scenario["shutdown"]
    launch = _launch_at(scenario)

    event_close = _first_event_at(
        scenario, {"shutdown_requested", "app_close", "quit", "exit_requested", "window_close", "close"}
    )
    configured_close = shutdown.get("requested_at_ms")
    if event_close is not None:
        close_at = max(0, _as_int(event_close))
    else:
        close_at = max(0, _as_int(configured_close, 5000))

    grace = max(0, _as_int(shutdown.get("grace_ms"), DEFAULT_GRACE_MS))
    processes = [
        _child_process(item, index)
        for index, item in enumerate(_as_list(shutdown.get("processes")) if shutdown.get("processes") is not None else [])
        if item not in (None, "")
    ]
    recycle_enabled = _as_bool(shutdown.get("recycle"), True)
    legacy_resident = _as_bool(shutdown.get("legacy_resident"), True)

    deadline = close_at + grace
    recycled: list[dict[str, Any]] = []
    for process in processes:
        requested_at = close_at
        natural_exit = requested_at + process["leave_ms"]
        forced = natural_exit > deadline
        exit_at = deadline if forced else natural_exit
        gracefully = recycle_enabled and not forced
        recycled.append(
            {
                "id": process["id"],
                "pid": process["pid"],
                "kind": process["kind"],
                "requested_at_ms": requested_at,
                "exit_at_ms": exit_at,
                "leave_ms": process["leave_ms"],
                "forced": forced,
                "essential": process["essential"],
                "order": process["order"],
                "method": ("terminate_then_kill" if forced else "terminate") if recycle_enabled else "none",
                "graceful": gracefully,
                "resident": not recycle_enabled,
                "recycled": recycle_enabled,
            }
        )

    if recycle_enabled:
        exit_at = max((p["exit_at_ms"] for p in recycled), default=close_at)
        resident_after = 0
        still_alive: list[str] = []
        process_exited_at: int | None = exit_at
    else:
        exit_at = close_at
        resident_after = len(recycled)
        still_alive = [p["id"] for p in recycled]
        process_exited_at = None

    linger_ms = max(0, exit_at - close_at) if recycle_enabled else 0
    forced_count = sum(1 for p in recycled if p["forced"]) if recycle_enabled else 0
    legacy_resident_ids = [p["id"] for p in processes] if legacy_resident else []
    legacy_second_instance = legacy_resident and bool(processes)

    result = {
        "scenario_id": scenario.get("scenario_id"),
        "launch_at_ms": launch,
        "close_requested_at_ms": close_at,
        "grace_ms": grace,
        "deadline_ms": deadline,
        "recycle_enabled": recycle_enabled,
        "process_count": len(processes),
        "child_count": len(processes),
        "recycled": recycled,
        "recycled_ids": [p["id"] for p in recycled if recycle_enabled],
        "recycled_count": len(recycled) if recycle_enabled else 0,
        "forced_kill_count": forced_count,
        "force_killed": forced_count,
        "still_alive": still_alive,
        "resident_count": resident_after,
        "process_exited_at_ms": process_exited_at,
        "app_exited_at_ms": exit_at,
        "exit_at_ms": exit_at,
        "linger_ms": linger_ms,
        "recycle_ms": linger_ms,
        "within_grace": recycle_enabled and exit_at <= deadline,
        "shutdown_within_grace": recycle_enabled and exit_at <= deadline,
        "terminal": {
            "close_requested_at_ms": close_at,
            "exit_at_ms": exit_at,
            "recycled": len(recycled) if recycle_enabled else 0,
            "forced": forced_count,
            "resident": resident_after,
        },
        "legacy": {
            "resident": bool(legacy_resident),
            "resident_ids": legacy_resident_ids,
            "resident_count": len(legacy_resident_ids),
            "window_closed_at_ms": close_at,
            "second_instance_risk": legacy_second_instance,
        },
        "no_resident": resident_after == 0,
        "leak_free": resident_after == 0,
        "ok": resident_after == 0,
    }
    return _jsonable(result)


# ---------------------------------------------------------------------------
# 6. 实例按单例锁
# ---------------------------------------------------------------------------


def cds_single_instance(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """第二次启动抢锁失败后，把命令转发给主实例并自行退出。

    模拟操作系统级单例锁（锁文件 / 命名互斥量）：先到者持锁成为主实例；
    后到者拿锁失败，通过 IPC 把启动参数转发给主实例，主实例前置窗口，
    后到者在锁争用后立即退出。持锁进程已死（崩溃残留）时锁可被回收。
    旧实现无锁，每次双击都起一个新进程，最终并存两个实例。
    """
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    instance = scenario["instance"]
    launch = _launch_at(scenario)

    single = _as_bool(instance.get("single_instance"), True)
    running_pid = _as_int(instance.get("running_pid", instance.get("primary_pid")), 5101)
    running_at = max(0, _as_int(instance.get("running_at_ms"), 0))
    launch_pid = _as_int(instance.get("launch_pid"), 5102)
    launch_at = max(0, _as_int(instance.get("launch_at_ms"), 1200))
    primary_alive = _as_bool(instance.get("primary_alive"), True)
    argv = [str(a) for a in _as_list(instance.get("argv")) if a is not None]
    instance_id = str(instance.get("instance_id") or f"primary-{running_pid}")

    lock_path = str(instance.get("lock_path") or f"/tmp/{scenario.get('app_id')}-{instance_id}.lock")
    handoff_ms = max(0, _as_int(instance.get("handoff_ms"), 40))

    # 持锁进程仍然活着 -> 第二次启动抢锁失败。
    if primary_alive and running_at <= launch_at:
        role = "secondary"
        acquired = False
        forwarded = True
        exit_at = launch_at + handoff_ms
        primary_activated = True
        primary_pid = running_pid
        stale_recovered = False
        instance_count = 1
        reason = "existing_primary"
    else:
        role = "primary"
        acquired = True
        forwarded = False
        exit_at = None
        primary_activated = False
        primary_pid = launch_pid
        stale_recovered = bool(running_pid) and not primary_alive
        instance_count = 1
        reason = "stale_lock_recovered" if stale_recovered else "no_primary"

    if not single:
        role = "primary"
        acquired = True
        forwarded = False
        exit_at = None
        primary_activated = False
        primary_pid = launch_pid
        stale_recovered = False
        instance_count = 2
        reason = "no_single_instance_lock"

    lock_attempts = [
        {
            "at_ms": running_at,
            "pid": running_pid,
            "instance_id": instance_id,
            "acquired": True,
            "role": "primary",
        },
        {
            "at_ms": launch_at,
            "pid": launch_pid,
            "instance_id": f"secondary-{launch_pid}",
            "acquired": acquired,
            "role": role,
        },
    ]

    primary = {
        "pid": primary_pid,
        "instance_id": instance_id,
        "started_at_ms": running_at if primary_alive else launch_at,
        "window": "foreground" if primary_activated or not forwarded else "unchanged",
    }
    forwarded_message = None
    if forwarded:
        forwarded_message = {
            "from_pid": launch_pid,
            "to_pid": running_pid,
            "args": argv,
            "at_ms": launch_at,
            "kind": "activation",
        }

    result = {
        "scenario_id": scenario.get("scenario_id"),
        "app_id": scenario.get("app_id"),
        "launch_at_ms": launch,
        "single_instance": single,
        "lock_path": lock_path,
        "running_pid": running_pid,
        "launch_pid": launch_pid,
        "launch_started_at_ms": launch_at,
        "primary_pid": primary_pid,
        "role": role,
        "acquired": acquired,
        "lock_acquired": acquired,
        "forwarded": forwarded,
        "handoff_ms": handoff_ms,
        "forwarded_message": forwarded_message,
        "forwarded_args": argv,
        "primary_activated": primary_activated,
        "primary_window": primary["window"],
        "stale_recovered": stale_recovered,
        "stale_lock_recovered": stale_recovered,
        "secondary_exited_at_ms": exit_at,
        "exit_at_ms": exit_at,
        "instance_count": instance_count,
        "live_instances": instance_count,
        "duplicate_instances": max(0, instance_count - 1),
        "lock_attempts": lock_attempts,
        "primary": primary,
        "instances": [
            {"role": "primary", "pid": primary_pid, "alive": True},
        ]
        + (
            [{"role": "secondary", "pid": launch_pid, "alive": False, "exit_at_ms": exit_at}]
            if forwarded
            else []
        ),
        "legacy": {
            "single_instance": False,
            "instance_count": 2,
            "duplicate_instances": 1,
            "second_launch_stays_alive": True,
        },
        "single": instance_count == 1,
        "only_one_instance": instance_count == 1,
        "ok": instance_count == 1,
    }
    return _jsonable(result)


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------


def load_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载冷启动所需的持久化状态；坏数据降级而不是抛异常。"""
    if isinstance(scenario, str) and scenario and not scenario.lstrip().startswith(("{", "[")):
        try:
            with open(scenario, "r", encoding="utf-8") as handle:
                scenario = json.load(handle)
        except (OSError, ValueError):
            pass
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    storage = scenario.get("storage") if isinstance(scenario.get("storage"), Mapping) else {}
    window = storage.get("window") if isinstance(storage.get("window"), Mapping) else {}
    last_page = _as_int(storage.get("list.last_page", storage.get("last_page")), 1)
    cache = storage.get("prefetch.cache", storage.get("cache"))
    warnings: list[str] = []
    if not isinstance(window, Mapping):
        warnings.append("storage.window malformed; using defaults")
    if last_page < 1:
        warnings.append("list.last_page invalid; reset to 1")
        last_page = 1
    if cache is not None and not isinstance(cache, (list, tuple)):
        warnings.append("prefetch.cache malformed; ignored")
        cache = None

    skeleton = cds_skeleton_first(scenario)
    plugins = cds_plugin_ondemand(scenario)
    return _jsonable(
        {
            "scenario_id": scenario.get("scenario_id"),
            "scenario": scenario,
            "storage": dict(storage),
            "window": {
                "width": max(1, _as_int(window.get("width"), 1280)),
                "height": max(1, _as_int(window.get("height"), 800)),
                "screen": str(window.get("screen") or "primary"),
            },
            "last_page": last_page,
            "cache": list(cache) if isinstance(cache, (list, tuple)) else [],
            "skeleton": skeleton,
            "plugins": plugins,
            "loaded": True,
            "warnings": warnings,
            "ok": True,
        }
    )


def build_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把六段决策组合成一份可渲染、可校验的冷启动计划。"""
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    skeleton = cds_skeleton_first(scenario)
    plugins = cds_plugin_ondemand(scenario)
    prefetch = cds_prefetch_parallel(scenario)
    resize = cds_resize_debounce(scenario)
    recycle = cds_process_recycle(scenario)
    instance = cds_single_instance(scenario)

    components = ["window", "plugins", "prefetch", "resize", "shutdown", "instance"]
    launch = _launch_at(scenario)
    return _jsonable(
        {
            "scenario_id": scenario.get("scenario_id"),
            "seed": scenario.get("seed"),
            "app_id": scenario.get("app_id"),
            "launch_at_ms": launch,
            "components": components,
            "order": components,
            "skeleton": skeleton,
            "plugins": plugins,
            "prefetch": prefetch,
            "resize": resize,
            "shutdown": recycle,
            "recycle": recycle,
            "instance": instance,
            "window": skeleton,
            "first_ui_ms": skeleton["first_ui_ms"],
            "first_interactive_at_ms": skeleton["first_interactive_at_ms"],
            "startup_plugin_ms": plugins["startup_ms"],
            "prefetch_ms": prefetch["parallel_ms"],
            "first_page_ready_at_ms": prefetch["first_page_ready_at_ms"],
            "resize_layout_count": resize["layout_count"],
            "app_exit_at_ms": recycle["exit_at_ms"],
            "live_instances": instance["instance_count"],
            "window_visible_at_ms": prefetch["window_visible_at_ms"],
            "ready": True,
            "ok": True,
        }
    )


def _is_plan(value: Any) -> bool:
    """判断入参是否已经是 build_coldstart 生成的计划（而非原始场景规格）。"""
    return (
        isinstance(value, Mapping)
        and isinstance(value.get("components"), (list, tuple))
        and isinstance(value.get("skeleton"), Mapping)
        and "content_ready_at_ms" in value["skeleton"]
        and "launch_at_ms" in value.get("skeleton", {})
        and isinstance(value.get("plugins"), Mapping)
        and isinstance(value.get("instance"), Mapping)
    )


def _plan_from(scenario: Any, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    raw = _merge_kwargs(scenario, args, kwargs)
    return dict(raw) if _is_plan(raw) else build_coldstart(raw)


def render_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """根据计划生成确定性的渲染模型与时间线。"""
    plan = _plan_from(scenario, args, kwargs)
    skeleton = plan["skeleton"]
    plugins = plan["plugins"]
    prefetch = plan["prefetch"]
    resize = plan["resize"]
    recycle = plan["shutdown"]
    instance = plan["instance"]

    timeline = [
        {"at_ms": skeleton["shown_at_ms"], "order": 0, "action": "skeleton_show"},
        {"at_ms": skeleton["shown_at_ms"], "order": 1, "action": "window_show"},
        {"at_ms": skeleton["shown_at_ms"], "order": 2, "action": "data_prefetch_start"},
    ]
    for item in plugins.get("loaded_at_startup") or []:
        timeline.append(
            {"at_ms": item["start_at_ms"], "order": 3, "action": "plugin_load", "id": item["id"]}
        )
    if skeleton["content_ready_at_ms"] is not None:
        timeline.append(
            {
                "at_ms": skeleton["content_ready_at_ms"],
                "order": 4,
                "action": "content_ready",
            }
        )
    timeline.append(
        {"at_ms": skeleton["close_at_ms"], "order": 5, "action": "skeleton_hide"}
    )
    for item in plugins.get("deferred") or []:
        if item.get("triggered"):
            timeline.append(
                {
                    "at_ms": item["load_at_ms"],
                    "order": 6,
                    "action": "plugin_load_deferred",
                    "id": item["id"],
                }
            )
    for item in resize.get("commits") or []:
        timeline.append(
            {
                "at_ms": item["commit_at_ms"],
                "order": 7,
                "action": "relayout",
                "width": item["width"],
                "height": item["height"],
                "screen": item["screen"],
            }
        )
    timeline.append(
        {"at_ms": recycle["close_requested_at_ms"], "order": 8, "action": "shutdown_request"}
    )
    timeline.append(
        {"at_ms": recycle["exit_at_ms"], "order": 9, "action": "process_exit"}
    )
    if instance["forwarded"]:
        timeline.append(
            {
                "at_ms": instance["launch_started_at_ms"],
                "order": 10,
                "action": "second_launch_forward",
            }
        )
        timeline.append(
            {
                "at_ms": instance["secondary_exited_at_ms"],
                "order": 11,
                "action": "second_launch_exit",
            }
        )
    timeline.sort(key=lambda item: (item["at_ms"], item["order"]))
    for index, item in enumerate(timeline):
        item["seq"] = index

    window = {
        "skeleton_shown_at_ms": skeleton["shown_at_ms"],
        "skeleton_until_ms": skeleton["close_at_ms"],
        "first_interactive_at_ms": skeleton["first_interactive_at_ms"],
        "content_ready_at_ms": skeleton["content_ready_at_ms"],
        "blank_ms": skeleton["blank_ms"],
        "rows": skeleton["rows"],
    }
    return _jsonable(
        {
            "scenario_id": plan.get("scenario_id"),
            "window": window,
            "skeleton": dict(skeleton),
            "plugins": {
                "startup": plugins.get("loaded_at_startup"),
                "startup_ids": plugins.get("startup_ids"),
                "lazy_ids": plugins.get("lazy_ids"),
                "startup_ms": plugins.get("startup_ms"),
            },
            "data": {
                "timeline": prefetch.get("timeline"),
                "first_page_ready_at_ms": prefetch.get("first_page_ready_at_ms"),
                "ready_before_visible": prefetch.get("ready_before_visible"),
            },
            "layout": {
                "commits": resize.get("commits"),
                "layout_count": resize.get("layout_count"),
                "final": resize.get("final"),
            },
            "shutdown": {
                "close_requested_at_ms": recycle.get("close_requested_at_ms"),
                "exit_at_ms": recycle.get("exit_at_ms"),
                "resident_count": recycle.get("resident_count"),
            },
            "instance": {
                "role": instance.get("role"),
                "instance_count": instance.get("instance_count"),
                "forwarded": instance.get("forwarded"),
                "primary_pid": instance.get("primary_pid"),
            },
            "timeline": timeline,
            "frame_count": len(timeline),
            "ok": True,
        }
    )


def validate_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验六项修复是否在计划中生效。"""
    plan = _plan_from(scenario, args, kwargs)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    skeleton = plan["skeleton"]
    check(
        "skeleton_first",
        skeleton["shown_at_ms"] <= skeleton["launch_at_ms"] and skeleton["blank_ms"] == 0,
        f"skeleton={skeleton['shown_at_ms']}ms launch={skeleton['launch_at_ms']}ms blank={skeleton['blank_ms']}ms",
    )
    plugins = plan["plugins"]
    ok_plugins = (
        not plugins["unused_loaded_at_startup"] and plugins["startup_ms"] < plugins["legacy_startup_ms"]
    )
    check(
        "plugin_on_demand",
        ok_plugins,
        f"eager={plugins['eager_count']} lazy={plugins['lazy_count']} startup={plugins['startup_ms']}ms legacy={plugins['legacy_startup_ms']}ms",
    )
    prefetch = plan["prefetch"]
    check(
        "prefetch_parallel",
        prefetch["ready_before_visible"]
        and prefetch["warmup_start_at_ms"] <= prefetch["window_visible_at_ms"]
        and (prefetch["concurrent"] or prefetch["request_count"] <= 1),
        f"ready={prefetch['first_page_ready_at_ms']}ms visible={prefetch['window_visible_at_ms']}ms concurrency={prefetch['concurrency']}",
    )
    resize = plan["resize"]
    check(
        "resize_debounce",
        resize["layout_count"] <= 1 and resize["debounced_jank_ms"] <= JANK_BUDGET_MS,
        f"layouts={resize['layout_count']} events={resize['event_count']} jank={resize['debounced_jank_ms']}ms",
    )
    recycle = plan["shutdown"]
    check(
        "process_recycle",
        recycle["resident_count"] == 0
        and recycle["recycled_count"] == recycle["process_count"]
        and recycle["within_grace"],
        f"recycled={recycle['recycled_count']}/{recycle['process_count']} resident={recycle['resident_count']} exit={recycle['exit_at_ms']}ms",
    )
    instance = plan["instance"]
    check(
        "single_instance",
        instance["instance_count"] == 1,
        f"instances={instance['instance_count']} role={instance['role']} forwarded={instance['forwarded']}",
    )

    errors = [c["detail"] for c in checks if not c["ok"]]
    return _jsonable(
        {
            "scenario_id": plan.get("scenario_id"),
            "valid": not errors,
            "ok": not errors,
            "checks": checks,
            "errors": errors,
            "failed": len(errors),
            "passed": len(checks) - len(errors),
            "total": len(checks),
        }
    )


def metrics_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总冷启动关键指标。"""
    plan = _plan_from(scenario, args, kwargs)
    skeleton = plan["skeleton"]
    plugins = plan["plugins"]
    prefetch = plan["prefetch"]
    resize = plan["resize"]
    recycle = plan["shutdown"]
    instance = plan["instance"]

    metrics = {
        "first_feedback_ms": skeleton["first_interactive_at_ms"],
        "first_ui_ms": skeleton["first_ui_ms"],
        "skeleton_held_ms": skeleton["held_ms"],
        "blank_ms": skeleton["blank_ms"],
        "startup_saved_ms": skeleton["saved_ms"],
        "plugin_startup_ms": plugins["startup_ms"],
        "plugin_legacy_startup_ms": plugins["legacy_startup_ms"],
        "plugin_startup_saved_ms": plugins["saved_ms"],
        "eager_plugin_count": plugins["eager_count"],
        "lazy_plugin_count": plugins["lazy_count"],
        "prefetch_ms": prefetch["parallel_ms"],
        "prefetch_serial_ms": prefetch["serial_ms"],
        "prefetch_speedup": prefetch["speedup"],
        "first_page_ready_at_ms": prefetch["first_page_ready_at_ms"],
        "list_blank_ms": prefetch["list_blank_ms"],
        "resize_event_count": resize["event_count"],
        "resize_layout_count": resize["layout_count"],
        "resize_jank_ms": resize["debounced_jank_ms"],
        "resize_legacy_jank_ms": resize["legacy_jank_ms"],
        "shutdown_ms": recycle["linger_ms"],
        "resident_processes": recycle["resident_count"],
        "live_instances": instance["instance_count"],
        "duplicate_instances": instance["duplicate_instances"],
        "total_time_to_ready_ms": skeleton["first_ui_ms"],
    }
    return _jsonable(
        {
            "scenario_id": plan.get("scenario_id"),
            "metrics": metrics,
            "counters": metrics,
            "ok": True,
            **metrics,
        }
    )


def audit_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """以审计视角逐条比对六类冷启动缺陷。"""
    plan = _plan_from(scenario, args, kwargs)
    validation = validate_coldstart(plan)
    by_name = {c["name"]: c for c in validation["checks"]}

    def finding(code: str, check_name: str, severity: str) -> dict[str, Any]:
        check = by_name.get(check_name, {"ok": False, "detail": "missing"})
        return {
            "code": code,
            "severity": severity,
            "passed": check["ok"],
            "resolved": check["ok"],
            "detail": check["detail"],
        }

    findings = [
        finding("STARTUP_BLANK_8S", "skeleton_first", "high"),
        finding("PLUGIN_EAGER_ALL", "plugin_on_demand", "high"),
        finding("LIST_LOAD_AFTER_SHOW", "prefetch_parallel", "high"),
        finding("RESIZE_JANK_2S", "resize_debounce", "medium"),
        finding("PROCESS_RESIDENT", "process_recycle", "high"),
        finding("DUPLICATE_INSTANCE", "single_instance", "high"),
    ]
    failed = [f for f in findings if not f["passed"]]
    return _jsonable(
        {
            "scenario_id": plan.get("scenario_id"),
            "findings": findings,
            "passed": len(findings) - len(failed),
            "failed": len(failed),
            "total": len(findings),
            "valid": not failed,
            "ok": not failed,
            "errors": [f["code"] for f in failed],
        }
    )


def fallback_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """内容迟迟不就绪、锁失效或进程回收超时时的降级路径。"""
    scenario = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    skeleton = cds_skeleton_first(scenario)
    plugins = cds_plugin_ondemand(scenario)
    prefetch = cds_prefetch_parallel(scenario)
    resize = cds_resize_debounce(scenario)
    recycle = cds_process_recycle(scenario)
    instance = cds_single_instance(scenario)

    no_content = skeleton["content_ready_at_ms"] is None or skeleton["timed_out"]
    no_plugins = plugins["eager_count"] == 0
    data_late = not prefetch["ready_before_visible"]
    forced = recycle["forced_kill_count"] > 0
    no_primary = not instance["acquired"] and not instance["forwarded"]
    applied = no_content or no_plugins or data_late or forced or no_primary

    reasons = []
    if no_content:
        reasons.append("no_content")
    if no_plugins:
        reasons.append("no_plugins")
    if data_late:
        reasons.append("data_late")
    if forced:
        reasons.append("forced_kill")
    if no_primary:
        reasons.append("no_primary")
    reason = reasons[0] if reasons else "none"

    timeout_close = skeleton["shown_at_ms"] + skeleton["hard_timeout_ms"]
    return _jsonable(
        {
            "scenario_id": scenario.get("scenario_id"),
            "applied": applied,
            "degraded": applied,
            "reason": reason,
            "reasons": reasons,
            "strategy": "safe_defaults",
            "skeleton_close_at_ms": timeout_close if no_content else skeleton["close_at_ms"],
            "skeleton_close_reason": "timeout" if no_content else skeleton["close_reason"],
            "skeleton": skeleton,
            "plugins": {
                "eager": plugins["startup_ids"],
                "lazy": plugins["lazy_ids"],
                "degraded": no_plugins,
            },
            "prefetch": {
                "ready_before_visible": prefetch["ready_before_visible"],
                "fallback": "list_skeleton_until_data" if data_late else "none",
            },
            "resize": {
                "layout_count": resize["layout_count"],
                "final": resize["final"],
            },
            "shutdown": {
                "exit_at_ms": max(recycle["exit_at_ms"], recycle["deadline_ms"]) if forced else recycle["exit_at_ms"],
                "forced": forced,
                "resident_count": 0,
            },
            "instance": {
                "role": "primary" if no_primary else instance["role"],
                "instance_count": 1 if no_primary else instance["instance_count"],
                "recovered": no_primary,
            },
            "ok": True,
        }
    )


def determinism_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一场景重复构建必须得到完全一致的计划。"""
    normalized = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    first = build_coldstart(normalized)
    second = build_coldstart(normalized)
    first_hash = hashlib.sha256(_canonical(first).encode("utf-8")).hexdigest()
    second_hash = hashlib.sha256(_canonical(second).encode("utf-8")).hexdigest()
    return _jsonable(
        {
            "scenario_id": normalized.get("scenario_id"),
            "deterministic": first_hash == second_hash,
            "hashes": [first_hash, second_hash],
            "hash": first_hash,
            "runs": 2,
            "ok": first_hash == second_hash,
        }
    )


def _synthetic_events(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    skeleton = plan["skeleton"]
    events.append({"type": "app_launch", "at_ms": skeleton["launch_at_ms"]})
    events.append({"type": "skeleton_shown", "at_ms": skeleton["shown_at_ms"]})
    if skeleton["content_ready_at_ms"] is not None:
        events.append({"type": "content_ready", "at_ms": skeleton["content_ready_at_ms"]})
    events.append({"type": "skeleton_hide", "at_ms": skeleton["close_at_ms"]})
    for item in plan["plugins"].get("loaded_at_startup") or []:
        events.append({"type": "plugin_load", "at_ms": item["start_at_ms"], "id": item["id"]})
    for item in plan["plugins"].get("deferred") or []:
        if item.get("triggered"):
            events.append({"type": "plugin_load", "at_ms": item["load_at_ms"], "id": item["id"]})
    for item in plan["resize"].get("commits") or []:
        events.append(
            {
                "type": "relayout",
                "at_ms": item["commit_at_ms"],
                "width": item["width"],
                "height": item["height"],
            }
        )
    events.append({"type": "shutdown_requested", "at_ms": plan["shutdown"]["close_requested_at_ms"]})
    recycled = plan["shutdown"].get("recycled") or []
    for item in recycled:
        events.append(
            {
                "type": "process_exit",
                "at_ms": item["exit_at_ms"],
                "id": item["id"],
                "pid": item["pid"],
            }
        )
    instance = plan["instance"]
    if instance["forwarded"]:
        events.append({"type": "second_launch", "at_ms": instance["launch_started_at_ms"], "pid": instance["launch_pid"]})
    return events


def replay_coldstart(scenario: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """按时间顺序回放事件，得到最终冷启动状态与轨迹。"""
    if isinstance(scenario, Sequence) and not isinstance(
        scenario, (str, bytes, bytearray, Mapping)
    ):
        scenario = {"events": list(scenario)}
    normalized = normalize_scenario(_merge_kwargs(scenario, args, kwargs))
    plan = build_coldstart(normalized)
    events = [
        copy.deepcopy(dict(e))
        for e in normalized.get("events") or []
        if isinstance(e, Mapping)
    ]
    lifecycle = {
        "app_launch", "launch", "cold_start_begin", "skeleton_shown", "skeleton_show",
        "content_ready", "first_frame", "first_paint", "skeleton_hide", "skeleton_hidden",
        "plugin_load", "plugin_loaded", "plugin_activate", "plugin_open",
        "resize", "window_resize", "relayout", "window_move", "move",
        "shutdown_requested", "app_close", "exit_requested", "process_exit",
        "second_launch", "instance_forward",
    }
    if not any(_event_name(e) in lifecycle for e in events):
        events = _synthetic_events(plan)
    events = [e for e in events if not e.get("synthetic")]
    for index, event in enumerate(events):
        event.setdefault("seq", index)
    events.sort(key=lambda e: (_event_at(e), str(e.get("seq"))))

    state: dict[str, Any] = {
        "window_visible": False,
        "skeleton_visible": False,
        "content_ready": False,
        "plugins_loaded": [],
        "list_ready": False,
        "layout_count": 0,
        "last_size": None,
        "shut_down": False,
        "live_instances": 1,
        "recycled_pids": [],
        "first_feedback_ms": None,
    }
    trace: list[dict[str, Any]] = []
    for event in events:
        name = _event_name(event)
        at = _event_at(event)
        changed: dict[str, Any] = {}
        if name in {"app_launch", "launch", "cold_start_begin"}:
            state["window_visible"] = True
            state["first_feedback_ms"] = state["first_feedback_ms"] if state["first_feedback_ms"] is not None else at
            changed["window_visible"] = True
        elif name in {"skeleton_shown", "skeleton_show"}:
            state["skeleton_visible"] = True
            state["window_visible"] = True
            if state["first_feedback_ms"] is None:
                state["first_feedback_ms"] = at
            changed["skeleton_visible"] = True
        elif name in {"content_ready", "first_frame", "first_paint"}:
            state["content_ready"] = True
            changed["content_ready"] = True
        elif name in {"skeleton_hide", "skeleton_hidden"}:
            state["skeleton_visible"] = False
            changed["skeleton_visible"] = False
        elif name in {"plugin_load", "plugin_loaded", "plugin_activate", "plugin_open"}:
            plugin_id = event.get("id") or event.get("plugin") or event.get("plugin_id")
            if plugin_id and plugin_id not in state["plugins_loaded"]:
                state["plugins_loaded"].append(str(plugin_id))
                changed["plugins_loaded"] = list(state["plugins_loaded"])
        elif name in {"resize", "window_resize"}:
            # 同一防抖窗口内的移动事件不会即时重排。
            changed["resize"] = "debounced"
        elif name in {"relayout", "layout_commit"}:
            state["layout_count"] += 1
            if event.get("width") is not None:
                state["last_size"] = [event.get("width"), event.get("height")]
            changed["layout_count"] = state["layout_count"]
        elif name in {"window_move", "move"}:
            changed["screen"] = event.get("screen")
        elif name in {"shutdown_requested", "app_close", "exit_requested"}:
            state["shut_down"] = True
            changed["shut_down"] = True
        elif name in {"process_exit", "process_recycled"}:
            pid = event.get("pid")
            if pid is not None and pid not in state["recycled_pids"]:
                state["recycled_pids"].append(pid)
            changed["recycled_pids"] = list(state["recycled_pids"])
        elif name in {"second_launch", "instance_forward"}:
            state["live_instances"] = max(0, state["live_instances"])
            changed["live_instances"] = state["live_instances"]
        trace.append({"at_ms": at, "type": name, "changed": changed})

    final_state = dict(state)
    final_state["list_ready"] = state["content_ready"] and state["window_visible"]
    final_state["resident_processes"] = 0 if state["shut_down"] else 1
    return _jsonable(
        {
            "scenario_id": normalized.get("scenario_id"),
            "events": events,
            "trace": trace,
            "final_state": final_state,
            "state": final_state,
            "replayed_events": len(events),
            "replayed": True,
            "ok": True,
        }
    )

