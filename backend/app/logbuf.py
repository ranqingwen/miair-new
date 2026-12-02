"""最近日志的内存副本。

网页上要能直接看到「刚才那次播放到底发生了什么」，否则每次都要
docker logs / 1Panel 日志翻半天。只留最近 800 行，重启即清空 ——
真要长期留存还是看容器的日志驱动。
"""

from __future__ import annotations

import logging
from collections import deque

CAPACITY = 800


class RingHandler(logging.Handler):
    def __init__(self, capacity: int = CAPACITY) -> None:
        super().__init__()
        self.records: deque[str] = deque(maxlen=capacity)
        self.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(self.format(record))
        except Exception:  # pragma: no cover - 格式化失败不能影响业务日志
            pass


RING = RingHandler()


def install() -> None:
    """挂到根 logger 和 uvicorn.error 上。

    故意不挂 uvicorn.access：每 2 秒轮询一次接口，访问日志会把真正
    有用的几行（谁在拉流、哪个音箱失败）冲出屏幕。
    uvicorn 默认给这些 logger 设了 propagate=False，只挂根上会漏掉启动日志。
    """
    for name in ("", "uvicorn.error"):
        logger = logging.getLogger(name)
        if RING not in logger.handlers:
            logger.addHandler(RING)


def tail(limit: int = 200, level: str = "") -> list[str]:
    items = list(RING.records)
    if level:
        needle = f" {level.upper():<7} "
        items = [line for line in items if needle in line]
    if limit > 0:
        items = items[-limit:]
    return items
