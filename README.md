# pairwise-desktop-coldstart

## 领域

应用开发

## 主题

桌面端冷启动性能

## 说明

双击后八秒才出界面、启动同步加载全部插件、首屏列表空白、拖到副屏卡顿两秒、
退出后进程驻留、再次启动出现两个实例。

`desktop/coldstart.py` 是针对六类冷启动故障的确定性仿真：每项故障对应一个
修复原语，并同时给出由旧逻辑现算的对照值（不是写死的通过断言）。所有时间
都是相对进程启动的毫秒整数，所有决策都是纯内存计算，可逐事件回放。

| 线上症状 | 修复原语 | 关键机制 |
| --- | --- | --- |
| 双击后等八秒才出现窗口，期间无反馈 | `cds_skeleton_first` | 启动即挂骨架窗口（`skeleton` 在 `launch` 时即交互），内容就绪后替换；内容超时则保留骨架并标记 `timeout`，`blank_ms` 恒为 0 |
| 启动同步加载全部插件，一半不常用 | `cds_plugin_ondemand` | 仅 `startup_required` 或最近使用达到阈值的插件在启动加载；其余登记为按需，用户触发（`triggered_ids` 或 `plugin_activate` 事件）时才加载 |
| 窗口出现后列表才开始请求，首屏空白 | `cds_prefetch_parallel` | 固定并发槽位的确定性调度器在窗口可见前预热数据；缓存命中零成本；首屏第一页应在窗口可见时就绪 |
| 拖到副屏时界面卡顿两秒 | `cds_resize_debounce` | 尾沿防抖：连续 move/resize 合并为一次重排；最终尺寸按目标屏 DPI 换算 |
| 关闭后进程仍驻留 | `cds_process_recycle` | 关闭请求后向所有子进程发退出信号，宽限期后强杀；`resident_count` 归零 |
| 再次启动出现两个实例 | `cds_single_instance` | 后到者抢锁失败后转发启动参数给主实例、主窗口前置并自行退出；持锁进程已死时锁可回收 |

九个生命周期入口串成一条流水线：

`load_coldstart -> build_coldstart -> render_coldstart`
`-> validate_coldstart / metrics_coldstart / audit_coldstart / fallback_coldstart`
`determinism_coldstart（两次构建指纹一致）、replay_coldstart（事件流重放状态）`

调用约定：15 个入口都接受契约调用 `fn(1)`，返回带 `ok` 的富字典且可
`json.dumps`；也接受扁平别名（`content_ready_ms`、`legacy_blank_ms`、
`debounce_ms`、`grace_ms`、`single_instance` 等）、嵌套场景 dict 或
`build_coldstart` 生成的计划；对 `None`、标量、字符串、列表、任意对象等
脏输入均不抛异常。

## 目录

- `desktop/__init__.py`
- `desktop/coldstart.py`：15 个入口全部实现
- `tests/test_coldstart.py`：仓库自带的 15 个参数化契约用例（未改动）
- `tests/test_coldstart_behavior.py`：六项修复 + 流水线 + 脏输入的行为回归
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：273 passed（15 契约 + 258 行为/参数化）。
