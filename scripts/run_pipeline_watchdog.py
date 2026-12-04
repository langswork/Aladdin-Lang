"""带超时转储的流水线启动器:超时后打印所有线程堆栈再退出。

用途:万一流水线再次挂住,直接拿到卡死位置的完整堆栈。
超时秒数由环境变量 PIPELINE_WATCHDOG_SECONDS 控制。

用法:PIPELINE_WATCHDOG_SECONDS=1500 uv run python logs/run_pipeline_watchdog.py --skip-fetch
"""

import faulthandler
import os
import sys

# 直接 `uv run python scripts/xxx.py` 时 sys.path[0] 是 scripts/,不是仓库根目录,
# 这里补上,免得每次都要手动设 PYTHONPATH。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

faulthandler.dump_traceback_later(
    int(os.environ.get("PIPELINE_WATCHDOG_SECONDS", "1500")), exit=True)

from mini_aladdin.pipeline import main  # noqa: E402

main()
