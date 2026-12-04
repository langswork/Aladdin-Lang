"""给数据源的网络调用加超时。

背景(2026-09-17 实测):akshare 底层的 requests 调用不带超时,数据源某次不回包时
整个流水线线程永久阻塞在 socket 上。那次手动运行挂了 60 分钟,期间:

  - jobs 的运行锁一直没释放,15:45 的定时评分被静默跳过(当天没出评分);
  - 那个线程还占着 SQLite 连接,/risk 页面写快照时报 database is locked(整页 500)。

为什么不用 socket.setdefaulttimeout:requests 显式传 timeout=None 会绕过全局默认值,
而且全局设置会一并作用到同进程里 uvicorn 的监听套接字上。守护线程 + join(timeout)
是唯一对调用方有保证的做法:超时后调用方直接走降级分支。

超时后残留的线程无法强杀(仍阻塞在 socket 上),但 daemon=True 保证它不会
阻塞进程退出 —— 这一点很关键,否则服务重启会被卡住。
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)

# 各接口的默认超时(秒)。正常一次日线拉取约 0.5 秒,留 60 倍余量已经足够;
# 给太大反而让"某个源整体挂掉"这种故障拖上几小时(53 只 × 主备两源 × 2 次重试)。
QUOTE_TIMEOUT = 30.0
BENCHMARK_TIMEOUT = 45.0  # 指数是全量历史下载,比个股慢
NEWS_TIMEOUT = 25.0
POLICY_TIMEOUT = 45.0     # 新闻联播单日全文
FINANCIAL_TIMEOUT = 45.0
REPORT_TIMEOUT = 25.0
ASTOCK_TIMEOUT = 30.0   # 东财盘后数据(龙虎榜/资金流/研报),单次返回行数多


class FetchTimeout(TimeoutError):
    """数据源调用超时。"""


def call_with_timeout(fn, *args, timeout: float = 60.0, what: str = "", **kwargs):
    """在守护线程里执行 fn,超过 timeout 秒抛 FetchTimeout。

    成功返回 fn 的返回值;fn 抛异常则原样抛回,调用方现有的
    try/except 降级逻辑不受影响。
    """
    box: dict = {}

    def _target():
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001 - 原样抛回调用方,不在这里吞
            box["error"] = e

    label = what or getattr(fn, "__name__", "call")
    t = threading.Thread(target=_target, daemon=True, name=f"net:{label}")
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise FetchTimeout(f"{label} 超过 {timeout:.0f}s 无响应,放弃本次调用")
    if "error" in box:
        raise box["error"]
    return box.get("value")
