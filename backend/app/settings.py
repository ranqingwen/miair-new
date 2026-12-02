"""Web 上能改的运行参数。

分三层，别混在一起：

  · 环境变量 / 编排里的值 —— 首次启动的默认值，改一次要重启容器
  · 这里的 kv 覆盖值     —— 网页「设置」页保存到 SQLite，启动时盖掉环境变量
  · Config 对象上的字段   —— 运行期唯一真源，各处都读 cfg.xxx

为什么不直接让人改 .env：一台音箱调个分段时长、临时关掉 DLNA 都要重新
compose up，体验太差；而这些值都不是机密，放数据库里正合适。
反过来，账号密码、端口这类东西不放进这里 —— 改错了会把服务弄得连不上。
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("miair.settings")

KV_KEY = "settings"

BOOL_TRUE = {"1", "true", "yes", "on", "是", "开"}
BOOL_FALSE = {"0", "false", "no", "off", "否", "关"}

# scope: live = 下一次判断就生效；session = 新建播放会话生效；restart = 重启容器生效
FIELDS: list[dict[str, Any]] = [
    # ---------------- 网络
    {
        "key": "public_host", "group": "网络", "label": "对外地址", "type": "text",
        "scope": "restart", "placeholder": "192.168.23.250",
        "help": "音箱和控制点必须能直连这个地址。填宿主机的局域网 IP（不要填 127.0.0.1 / "
                "172.x 容器地址）；留空则自动探测出口网卡。",
    },
    # ---------------- 服务开关（全局）
    {
        "key": "airplay_enabled", "group": "服务开关", "label": "AirPlay 总开关", "type": "bool",
        "scope": "live",
        "help": "关掉后所有音箱的 AirPlay 接收器都会停止，手机上不再出现这些设备。",
    },
    {
        "key": "dlna_enabled", "group": "服务开关", "label": "DLNA 总开关", "type": "bool",
        "scope": "live",
        "help": "关掉后停止 SSDP 广播和 SOAP 控制端口，所有 DLNA 控制点都看不到设备。",
    },
    {
        "key": "dlna_name_suffix", "group": "服务开关", "label": "DLNA 名称后缀", "type": "text",
        "scope": "live", "placeholder": "例如 DLNA",
        "help": "填了就单独算一台设备：名字变成「客厅音响 DLNA」，AirPlay 那台仍叫「客厅音响」，"
                "Music Assistant 这类按名字合并的播放器就会显示成两台；留空则同名，合成一台。"
                "改动会换新 UDN，控制点会当成新设备重新识别。",
    },
    # ---------------- 输出
    {
        "key": "chunk_seconds", "group": "输出", "label": "默认每段时长（秒）", "type": "int",
        "scope": "session", "min": 5, "max": 60,
        "help": "只影响之后新添加的音箱；已有音箱在卡片「更多设置」里单独改。",
    },
    {
        "key": "first_chunk_seconds", "group": "输出", "label": "首段时长（秒）", "type": "int",
        "scope": "session", "min": 1, "max": 15,
        "help": "第一段故意做短，按下播放到出声的等待更短。",
    },
    {
        "key": "mp3_bitrate", "group": "输出", "label": "MP3 码率", "type": "select",
        "scope": "session", "options": ["96k", "128k", "160k", "192k", "256k", "320k"],
        "help": "越高越费流量和 CPU。160k 在这类小音箱上已经听不出差别。",
    },
    # ---------------- 播放 / 暂停
    {
        "key": "pause_native", "group": "播放与暂停", "label": "优先用音箱原生暂停", "type": "bool",
        "scope": "live",
        "help": "打开时用 player_play_operation pause，位置由音箱自己记住；"
                "某些型号不认这条指令，那就关掉它，改为「停止 + 从断点重推」。",
    },
    {
        "key": "pause_silence_sec", "group": "播放与暂停", "label": "静音判定秒数", "type": "float",
        "scope": "live", "min": 0, "max": 15, "step": 0.5,
        "help": "播放器按下暂停后不再送声音，连续这么多秒没声音就让音箱停住。0 = 关闭自动暂停。",
    },
    {
        "key": "pause_max_sec", "group": "播放与暂停", "label": "暂停最长挂起（秒）", "type": "int",
        "scope": "live", "min": 0, "max": 86400,
        "help": "暂停超过这么久就放掉音箱（位置仍记着），避免它一直占着播放器。0 = 一直等。",
    },
    # ---------------- 打断续播
    {
        "key": "interrupt_resume", "group": "打断续播", "label": "被打断后自动接上", "type": "bool",
        "scope": "session",
        "help": "小爱播天气、整点报时、闹钟会抢走播放器。打开后自动等它说完，再从断点续上。",
    },
    {
        "key": "interrupt_wait_sec", "group": "打断续播", "label": "等它说完（秒）", "type": "float",
        "scope": "session", "min": 1, "max": 60, "step": 0.5,
        "help": "判定被打断后先等这么久再尝试续播。播报通常 5~15 秒。",
    },
    {
        "key": "interrupt_retries", "group": "打断续播", "label": "最多重试次数", "type": "int",
        "scope": "session", "min": 0, "max": 20,
        "help": "没接上就隔几秒再试，试完这么多次还不行就放弃（等下一次播放）。",
    },
]

BY_KEY = {f["key"]: f for f in FIELDS}
GROUPS = ["网络", "服务开关", "输出", "播放与暂停", "打断续播"]


class SettingsError(ValueError):
    """给接口层直接当 400 用的校验错误。"""


def _clean(field: dict, raw: Any) -> Any:
    key = field["key"]
    t = field["type"]
    if t == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in BOOL_TRUE:
            return True
        if text in BOOL_FALSE:
            return False
        raise SettingsError(f"{field['label']}只能是开或关")
    if t in ("int", "float"):
        try:
            num = int(raw) if t == "int" else float(raw)
        except (TypeError, ValueError):
            raise SettingsError(f"{field['label']}必须是数字")
        lo, hi = field.get("min"), field.get("max")
        if lo is not None and num < lo:
            raise SettingsError(f"{field['label']}不能小于 {lo}")
        if hi is not None and num > hi:
            raise SettingsError(f"{field['label']}不能大于 {hi}")
        return num
    if t == "select":
        text = str(raw).strip()
        if text not in field["options"]:
            raise SettingsError(f"{field['label']}只能是 {' / '.join(field['options'])}")
        return text
    text = str(raw if raw is not None else "").strip()
    if len(text) > 128:
        raise SettingsError(f"{field['label']}太长了")
    if key == "dlna_name_suffix":
        # 后缀是接在音箱名后面的，统一补一个前导空格：客厅 -> 客厅 (DLNA)
        text = f" {text.strip()}" if text.strip() else ""
    if key == "public_host":
        text = text.replace("http://", "").replace("https://", "").strip("/")
        if text and ("/" in text or ":" in text):
            raise SettingsError("对外地址只写 IP 或域名，不要带端口和路径")
    return text


class SettingsStore:
    def __init__(self, db, cfg) -> None:
        self.db = db
        self.cfg = cfg
        # 构造时先把「环境变量给的值」留一份：后面 _apply 会改写 cfg，
        # 不存这一份就再也找不到默认值了（「恢复默认」会恢复成当前值）。
        self._defaults = {f["key"]: getattr(cfg, f["key"], "") for f in FIELDS}
        self.values: dict[str, Any] = {}
        self.restart_needed = False

    # ------------------------------------------------ 读
    def defaults(self) -> dict[str, Any]:
        return dict(self._defaults)

    def load(self) -> None:
        """启动时调用一次：把 kv 里的覆盖值写回 cfg。"""
        stored = self.db.get(KV_KEY) or {}
        self.values = self.defaults()
        if isinstance(stored, dict):
            for key, raw in stored.items():
                field = BY_KEY.get(key)
                if not field:
                    continue
                try:
                    self.values[key] = _clean(field, raw)
                except SettingsError as exc:
                    log.warning("忽略无效设置 %s=%r: %s", key, raw, exc)
        self._apply()

    def snapshot(self) -> dict[str, Any]:
        return dict(self.values)

    def describe(self) -> dict[str, Any]:
        return {
            "values": self.snapshot(),
            "fields": [
                {k: v for k, v in f.items() if k in
                 ("key", "group", "label", "type", "scope", "help", "min", "max",
                  "step", "options", "placeholder")}
                for f in FIELDS
            ],
            "groups": GROUPS,
            "restart_needed": self.restart_needed,
        }

    # ------------------------------------------------ 写
    def update(self, patch: dict[str, Any]) -> list[str]:
        if not isinstance(patch, dict) or not patch:
            raise SettingsError("没有要保存的项")
        unknown = [k for k in patch if k not in BY_KEY]
        if unknown:
            raise SettingsError(f"未知设置项: {', '.join(unknown)}")
        new = dict(self.values)
        changed: list[str] = []
        for key, raw in patch.items():
            field = BY_KEY[key]
            value = _clean(field, raw)
            if new.get(key) != value:
                changed.append(key)
            new[key] = value
        if not changed:
            return []
        self.values = new
        self.db.put(KV_KEY, self.values)
        self._apply()
        if any(BY_KEY[k]["scope"] == "restart" for k in changed):
            self.restart_needed = True
        log.info("设置已更新: %s", ", ".join(f"{k}={self.values[k]}" for k in changed))
        return changed

    def reset(self) -> list[str]:
        self.db.delete(KV_KEY)
        old = dict(self.values)
        self.values = self.defaults()
        self._apply()
        changed = [k for k in self.values if old.get(k) != self.values[k]]
        if changed:
            log.info("设置已恢复为环境变量默认值: %s", ", ".join(changed))
        return changed

    def _apply(self) -> None:
        for key, value in self.values.items():
            try:
                setattr(self.cfg, key, value)
            except Exception:  # pragma: no cover - dataclass 字段都是可写的
                log.debug("无法写回 cfg.%s", key)
