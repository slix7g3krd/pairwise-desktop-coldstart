# pairwise-desktop-coldstart

## 领域

应用开发

## 主题

桌面端冷启动性能

## 说明

启动按骨架、插件按需、实例按单例。

## 目录

- `desktop/__init__.py`
- `desktop/coldstart.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_coldstart.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
