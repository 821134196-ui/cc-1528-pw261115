"""maint-orch: 小型维护编排工具（健康模拟器 + 编排器 + 对照演示）。

纯 Python 标准库实现。入口：
    python3 -m maint.cli demo      # 一键跑完整对照演示
    python3 -m maint.cli serve ... # 只启动健康模拟器
    python3 -m maint.cli run ...   # 用 spec 对模拟器执行一次编排
    python3 -m maint.cli puzzle    # 贪心死锁构造的纯数值复现
"""

__version__ = "1.0.0"
