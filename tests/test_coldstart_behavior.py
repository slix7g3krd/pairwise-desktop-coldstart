"""六项修复的行为回归：每一项都在默认场景与未修复对照场景下各跑一遍。"""

import json

import pytest

import desktop.coldstart as mod


# ---------------------------------------------------------------------------
# 1. 启动按骨架先显
# ---------------------------------------------------------------------------


class TestSkeletonFirst:
    def test_skeleton_is_visible_at_launch(self):
        result = mod.cds_skeleton_first(1)
        assert result["shown_at_ms"] == 0
        assert result["first_interactive_at_ms"] == 0
        assert result["blank_ms"] == 0
        assert result["legacy_blank_ms"] == 8000

    def test_content_ready_closes_skeleton(self):
        result = mod.cds_skeleton_first({"content_ready_ms": 600})
        assert result["close_at_ms"] == 600
        assert result["close_reason"] == "content_ready"
        assert result["closed_on_content_ready"]

    def test_legacy_blank_behaviour_is_detected_as_broken(self):
        result = mod.cds_skeleton_first({"skeleton_shown_at_ms": 8000})
        assert result["blank_ms"] == 8000
        assert not mod.validate_coldstart({"skeleton_shown_at_ms": 8000})["valid"]

    def test_slow_content_keeps_skeleton_until_timeout(self):
        result = mod.cds_skeleton_first(
            {"skeleton": {"content_ready_at_ms": 9000, "hard_timeout_ms": 3000}}
        )
        assert result["close_at_ms"] == 3000
        assert result["close_reason"] == "timeout"
        assert result["timed_out"]

    def test_missing_content_still_has_skeleton(self):
        result = mod.cds_skeleton_first({"skeleton": {"content_ready_at_ms": None}})
        assert result["content_ready_at_ms"] is None
        assert result["close_reason"] == "timeout"

    def test_min_visible_defers_close(self):
        result = mod.cds_skeleton_first({"skeleton": {"content_ready_at_ms": 100, "min_visible_ms": 400}})
        assert result["close_at_ms"] == 400

    def test_content_ready_event_overrides_config(self):
        result = mod.cds_skeleton_first(
            {"events": [{"type": "content_ready", "at_ms": 250}]}
        )
        assert result["content_ready_at_ms"] == 250


# ---------------------------------------------------------------------------
# 2. 插件按需加载
# ---------------------------------------------------------------------------


class TestPluginOnDemand:
    def test_unused_plugins_are_not_loaded_at_startup(self):
        result = mod.cds_plugin_ondemand(1)
        assert result["unused_ids"]
        assert result["unused_loaded_at_startup"] == []
        assert result["startup_ids"] and result["lazy_ids"]

    def test_startup_is_cheaper_than_loading_everything(self):
        result = mod.cds_plugin_ondemand(1)
        assert result["startup_ms"] < result["legacy_startup_ms"]
        assert result["saved_ms"] > 0

    def test_startup_required_plugin_is_eager(self):
        result = mod.cds_plugin_ondemand(
            {"manifests": [{"id": "core", "startup_required": True, "used_sessions": 0}]}
        )
        assert result["startup_ids"] == ["core"]

    def test_hot_plugin_is_eager_by_usage(self):
        result = mod.cds_plugin_ondemand(
            {"manifests": [{"id": "hot", "used_sessions": 5}, {"id": "cold", "used_sessions": 0}]}
        )
        assert result["startup_ids"] == ["hot"]
        assert result["lazy_ids"] == ["cold"]

    def test_triggered_plugin_loads_on_demand(self):
        result = mod.cds_plugin_ondemand({"plugins": {"triggered_ids": ["pdf.preview"]}})
        lazy = {item["id"]: item for item in result["deferred"]}
        assert lazy["pdf.preview"]["triggered"]
        assert lazy["pdf.preview"]["load_at_ms"] is not None
        assert "pdf.preview" in result["deferred_loaded_ids"]

    def test_activation_event_triggers_lazy_load(self):
        result = mod.cds_plugin_ondemand(
            {"events": [{"type": "plugin_activate", "at_ms": 2200, "id": "cloud.sync"}]}
        )
        lazy = {item["id"]: item for item in result["deferred"]}
        assert lazy["cloud.sync"]["load_at_ms"] == 2200

    def test_explicit_overrides_win(self):
        result = mod.cds_plugin_ondemand(
            {
                "plugins": {
                    "manifest": None,
                    "manifests": [{"id": "a", "startup_required": True}, {"id": "b"}],
                    "lazy_ids": ["a"],
                    "eager_ids": ["b"],
                }
            }
        )
        assert result["startup_ids"] == ["b"]
        assert result["lazy_ids"] == ["a"]

    def test_all_plugins_eager_is_flagged(self):
        manifests = [{"id": f"p{i}", "startup_required": True} for i in range(6)]
        result = mod.cds_plugin_ondemand({"manifests": manifests})
        assert result["all_plugins_eager"]
        assert result["startup_ms"] == result["legacy_startup_ms"]


# ---------------------------------------------------------------------------
# 3. 数据按预热并发
# ---------------------------------------------------------------------------


class TestPrefetchParallel:
    def test_data_is_ready_before_window_shows(self):
        result = mod.cds_prefetch_parallel(1)
        assert result["ready_before_visible"]
        assert result["list_blank_ms"] == 0

    def test_prefetch_parallel_faster_than_serial(self):
        result = mod.cds_prefetch_parallel(1)
        assert result["parallel_ms"] < result["serial_ms"]
        assert result["concurrent"]

    def test_cache_hit_costs_nothing(self):
        result = mod.cds_prefetch_parallel(1)
        cached = [r for r in result["timeline"] if r["cache_hit"]]
        assert cached and all(r["cost_ms"] == 0 for r in cached)
        assert "shell.config" in result["cache_hits"]

    def test_concurrency_is_respected(self):
        result = mod.cds_prefetch_parallel(
            {
                "requests": [{"id": f"r{i}", "cost_ms": 100} for i in range(6)],
                "max_concurrency": 2,
            }
        )
        assert all(r["slot"] < 2 for r in result["timeline"])
        assert len([r for r in result["timeline"] if r["start_at_ms"] == 0]) <= 2
        # 2 个槽 × 3 批 × 100ms
        assert result["parallel_ms"] == 300

    def test_loading_after_window_show_is_detected(self):
        result = mod.cds_prefetch_parallel(
            {
                "requests": [{"id": "list.first_page", "cost_ms": 300}],
                "window_visible_at_ms": 0,
            }
        )
        assert not result["ready_before_visible"]
        assert result["list_blank_ms"] == 300

    def test_legacy_serial_baseline_present(self):
        result = mod.cds_prefetch_parallel(1)
        assert result["legacy"]["serial_ms"] == result["serial_ms"]
        assert result["legacy"]["list_blank_ms"] > 0


# ---------------------------------------------------------------------------
# 4. 窗口按尺寸防抖
# ---------------------------------------------------------------------------


class TestResizeDebounce:
    def test_burst_coalesces_into_one_relayout(self):
        result = mod.cds_resize_debounce(1)
        assert result["event_count"] == 5
        assert result["layout_count"] == 1
        assert result["coalesced"] == 4
        assert result["debounced_jank_ms"] == 500

    def test_legacy_jank_baseline_is_two_seconds(self):
        result = mod.cds_resize_debounce(1)
        assert result["legacy_jank_ms"] == 2500
        assert result["debounced_jank_ms"] == 500
        assert result["saved_jank_ms"] == 2000

    def test_final_size_and_dpi_come_from_last_event(self):
        result = mod.cds_resize_debounce(1)
        assert result["final_width"] == 1320
        assert result["final_screen"] == "secondary"
        assert result["final_dpi"] == 1.5
        assert result["final"]["logical_width"] == 1980

    def test_cross_screen_drag_is_detected(self):
        assert mod.cds_resize_debounce(1)["cross_screen"]

    def test_isolated_events_each_commit(self):
        events = [{"at_ms": 0}, {"at_ms": 900}, {"at_ms": 1800}]
        result = mod.cds_resize_debounce({"resize": {"events": events, "debounce_ms": 200}})
        assert result["layout_count"] == 3
        assert not result["single_relayout"]

    def test_zero_debounce_keeps_legacy_jank(self):
        events = [{"at_ms": t} for t in (0, 400, 800, 1200, 1600)]
        result = mod.cds_resize_debounce({"resize": {"events": events, "debounce_ms": 0}})
        assert result["layout_count"] == 5
        assert result["debounced_jank_ms"] == result["legacy_jank_ms"]


# ---------------------------------------------------------------------------
# 5. 退出按进程回收
# ---------------------------------------------------------------------------


class TestProcessRecycle:
    def test_all_children_are_recycled(self):
        result = mod.cds_process_recycle(1)
        assert result["recycled_count"] == result["process_count"]
        assert result["resident_count"] == 0
        assert result["leak_free"]

    def test_exit_happens_within_grace(self):
        result = mod.cds_process_recycle(1)
        assert result["within_grace"]
        assert result["exit_at_ms"] <= result["deadline_ms"]

    def test_slow_child_is_force_killed(self):
        result = mod.cds_process_recycle({"shutdown": {"grace_ms": 50}})
        assert result["forced_kill_count"] == result["process_count"]
        assert result["exit_at_ms"] == result["deadline_ms"]
        assert all(p["method"] == "terminate_then_kill" for p in result["recycled"])

    def test_resident_process_is_detected(self):
        result = mod.cds_process_recycle({"shutdown": {"recycle": False}})
        assert result["resident_count"] == result["process_count"]
        assert not result["ok"]
        assert result["legacy"]["second_instance_risk"]

    def test_shutdown_event_overrides_config(self):
        result = mod.cds_process_recycle(
            {"events": [{"type": "shutdown_requested", "at_ms": 1000}]}
        )
        assert result["close_requested_at_ms"] == 1000


# ---------------------------------------------------------------------------
# 6. 实例按单例锁
# ---------------------------------------------------------------------------


class TestSingleInstance:
    def test_second_launch_forwards_and_exits(self):
        result = mod.cds_single_instance(1)
        assert result["role"] == "secondary"
        assert result["forwarded"]
        assert result["primary_pid"] == 5101
        assert result["secondary_exited_at_ms"] == 1240
        assert result["instance_count"] == 1

    def test_forwarded_message_carries_arguments(self):
        result = mod.cds_single_instance({"instance": {"argv": ["--open", "a.txt"]}})
        message = result["forwarded_message"]
        assert message["args"] == ["--open", "a.txt"]
        assert message["to_pid"] == 5101

    def test_primary_window_is_activated(self):
        assert mod.cds_single_instance(1)["primary_activated"]

    def test_no_primary_means_this_is_primary(self):
        result = mod.cds_single_instance({"instance": {"primary_alive": False}})
        assert result["role"] == "primary"
        assert result["stale_recovered"]

    def test_duplicate_instances_detected_without_lock(self):
        result = mod.cds_single_instance({"instance": {"single_instance": False}})
        assert result["instance_count"] == 2
        assert result["duplicate_instances"] == 1
        assert not result["ok"]


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------


class TestPipeline:
    def test_default_scenario_is_fully_valid(self):
        validation = mod.validate_coldstart(1)
        assert validation["valid"]
        assert validation["passed"] == 6

    def test_audit_maps_six_defects(self):
        audit = mod.audit_coldstart(1)
        assert audit["ok"]
        codes = {f["code"] for f in audit["findings"]}
        assert codes == {
            "STARTUP_BLANK_8S",
            "PLUGIN_EAGER_ALL",
            "LIST_LOAD_AFTER_SHOW",
            "RESIZE_JANK_2S",
            "PROCESS_RESIDENT",
            "DUPLICATE_INSTANCE",
        }

    def test_broken_scenario_fails_every_check(self):
        broken = {
            "skeleton": {"shown_at_ms": 8000, "content_ready_at_ms": 8000},
            "plugins": {"manifests": [{"id": f"p{i}", "startup_required": True, "cost_ms": 50} for i in range(6)]},
            "prefetch": {"requests": [{"id": "list.first_page", "cost_ms": 300}], "window_visible_at_ms": 0},
            "resize": {
                "events": [{"at_ms": t} for t in (0, 400, 800, 1200, 1600)],
                "debounce_ms": 0,
            },
            "shutdown": {"processes": [{"id": "w", "pid": 1, "leave_ms": 900}], "grace_ms": 100, "recycle": False},
            "instance": {"single_instance": False},
        }
        validation = mod.validate_coldstart(broken)
        assert not validation["valid"]
        assert validation["failed"] == 6
        audit = mod.audit_coldstart(broken)
        assert not audit["ok"]
        assert len(audit["errors"]) == 6

    def test_metrics_expose_the_six_fixes(self):
        metrics = mod.metrics_coldstart(1)["metrics"]
        assert metrics["first_feedback_ms"] == 0
        assert metrics["list_blank_ms"] == 0
        assert metrics["resize_layout_count"] == 1
        assert metrics["resident_processes"] == 0
        assert metrics["live_instances"] == 1
        assert metrics["plugin_startup_ms"] < metrics["plugin_legacy_startup_ms"]

    def test_render_timeline_is_sorted(self):
        rendered = mod.render_coldstart(1)
        timeline = rendered["timeline"]
        assert timeline == sorted(timeline, key=lambda item: (item["at_ms"], item["order"]))
        assert rendered["frame_count"] == len(timeline)
        actions = {item["action"] for item in timeline}
        assert {"skeleton_show", "content_ready", "skeleton_hide"} <= actions

    def test_load_degrades_on_bad_storage(self):
        loaded = mod.load_coldstart({"storage": {"list.last_page": -1, "prefetch.cache": "bad"}})
        assert loaded["last_page"] == 1
        assert loaded["warnings"]

    def test_fallback_never_crashes_and_reports_reason(self):
        fallback = mod.fallback_coldstart({"skeleton": {"content_ready_at_ms": None}})
        assert fallback["applied"]
        assert fallback["reason"] == "no_content"
        assert fallback["skeleton_close_reason"] == "timeout"
        assert mod.fallback_coldstart(1)["applied"] is False

    def test_determinism_across_runs(self):
        result = mod.determinism_coldstart(1)
        assert result["deterministic"]
        assert result["hashes"][0] == result["hashes"][1]
        assert mod.determinism_coldstart(1)["hash"] == result["hash"]

    def test_plan_passthrough_is_stable(self):
        plan = mod.build_coldstart(1)
        assert mod.render_coldstart(plan)["frame_count"] == mod.render_coldstart(1)["frame_count"]
        assert mod.validate_coldstart(plan)["valid"]

    def test_replay_rebuilds_state(self):
        replayed = mod.replay_coldstart(1)
        assert replayed["replayed_events"] > 0
        state = replayed["final_state"]
        assert state["live_instances"] == 1
        assert state["recycled_pids"]
        assert state["shut_down"]

    def test_replay_of_explicit_events(self):
        events = [
            {"type": "app_launch", "at_ms": 0},
            {"type": "skeleton_shown", "at_ms": 0},
            {"type": "content_ready", "at_ms": 900},
            {"type": "plugin_load", "at_ms": 950, "id": "editor"},
            {"type": "shutdown_requested", "at_ms": 1800},
        ]
        replayed = mod.replay_coldstart(events)
        assert replayed["replayed_events"] == 5
        assert replayed["final_state"]["plugins_loaded"] == ["editor"]
        assert replayed["final_state"]["shut_down"]


# ---------------------------------------------------------------------------
# 契约：脏输入与 JSON 可序列化
# ---------------------------------------------------------------------------


DIRTY_INPUTS = [
    None,
    0,
    -3,
    3.7,
    True,
    "x",
    '{"seed": 5}',
    [],
    {},
    [1, 2],
    object(),
    b"abc",
    {
        "events": [None, {}, {"type": 1}],
        "plugins": {"manifests": None},
        "resize": {"events": "oops"},
        "shutdown": {"processes": 5},
        "prefetch": {"requests": {"a": 1}},
    },
]

ENTRY_POINTS = [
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


@pytest.mark.parametrize("fn_name", ENTRY_POINTS)
@pytest.mark.parametrize("dirty", DIRTY_INPUTS, ids=lambda _: "dirty")
def test_no_crash_on_dirty_input(fn_name, dirty):
    result = getattr(mod, fn_name)(dirty)
    assert result is not None


@pytest.mark.parametrize("fn_name", ENTRY_POINTS)
def test_output_is_json_serializable(fn_name):
    result = getattr(mod, fn_name)(1)
    json.dumps(result, ensure_ascii=False)
