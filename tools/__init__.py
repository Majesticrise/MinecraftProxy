"""命令行工具集合（预检 / 环境自检 / 构建脚本）。

作为常规包（而非命名空间包）存在，是为了让 mypy 把 `tools.xxx` 与
`tools/xxx.py` 视为同一个模块——否则 `main.py` 里 `from tools.doctor import ...`
与直接传 `tools/doctor.py` 给 mypy 会冲突（"Source file found twice"）。
"""
