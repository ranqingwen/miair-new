"""DLNA / UPnP MediaRenderer 实现。

对外只有 DlnaManager：它管 SSDP 发现、HTTP 控制端点与事件订阅，
每台音箱对应一个 DlnaRenderer（传输状态机 + ffmpeg 拉流）。
"""

from .manager import DlnaManager
from .renderer import DlnaRenderer

__all__ = ["DlnaManager", "DlnaRenderer"]
