# pairwise-qr-scan-focus

## 领域

应用开发

## 主题

扫码对焦与识别结果时效

## 说明

对焦按距离触发、结果按帧时间戳校验、识别按帧率降级。

## 目录

- `mobile/__init__.py`
- `mobile/qrscan.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_qrscan.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
