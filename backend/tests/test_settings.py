"""设置层与「每台音箱开关」的自测：不联网、不开端口、不碰真机。

覆盖：
  · SettingsStore：默认值来自 cfg、校验（布尔/数字/枚举/未知项）、覆盖写回 cfg
  · restart_needed：只有「重启后生效」的项才置位
  · 恢复默认：清掉 kv 并把 cfg 还原
  · 老库补列：没有 airplay_enabled / dlna_enabled 的 speakers 表能平滑升级
  · DLNA：refresh 按每台开关注册，关掉的那台不进 SSDP 设备表并收到 byebye
  · DLNA：改名/改后缀后 friendly_name 重建

    python tests/test_settings.py
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Database  # noqa: E402
from app.settings import FIELDS, SettingsError, SettingsStore  # noqa: E402
from app.sources.dlna.manager import DlnaManager  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  <- {detail}" if detail and not cond else ""))


# ---------------------------------------------------------------- 桩

class FakeDb:
    def __init__(self) -> None:
        self.kv: dict[str, object] = {}

    def get(self, key, default=None):
        return self.kv.get(key, default)

    def put(self, key, value) -> None:
        self.kv[key] = value

    def delete(self, key) -> None:
        self.kv.pop(key, None)


def make_cfg(**over) -> SimpleNamespace:
    base = dict(
        public_host="", airplay_enabled=True, dlna_enabled=True, dlna_name_suffix="",
        chunk_seconds=20, first_chunk_seconds=3, mp3_bitrate="160k",
        pause_native=True, pause_silence_sec=2.0, pause_max_sec=1800,
        interrupt_resume=True, interrupt_wait_sec=5.0, interrupt_retries=6,
        dlna_port=8200, dlna_ssdp_port=1900,
    )
    base.update(over)
    return SimpleNamespace(**base)


def speaker(sid: str, name: str, **over) -> dict:
    row = {"id": sid, "device_id": "d" + sid, "name": name, "hardware": "L15A",
           "play_api": "music", "chunk_seconds": 20,
           "airplay_enabled": 1, "dlna_enabled": 1}
    row.update(over)
    return row


class FakeSsdp:
    def __init__(self) -> None:
        self.devices: list[dict] = []
        self.byebye = 0
        self.alive = 0
        self.byebye_udns: list[str] = []

    def set_devices(self, devices) -> None:
        self.devices = list(devices)

    def notify(self, alive: bool = True) -> None:
        if alive:
            self.alive += 1
        else:
            self.byebye += 1
            self.byebye_udns.extend(d["udn"] for d in self.devices)

    def notify_devices(self, devices, alive: bool = True) -> None:
        saved = self.devices
        try:
            self.devices = list(devices)
            self.notify(alive=alive)
        finally:
            self.devices = saved


class FakeDbSpeakers:
    def __init__(self, rows) -> None:
        self.rows = rows

    def list_speakers(self):
        return list(self.rows)


class FakeSessions:
    async def get_or_create(self, *a, **k):  # pragma: no cover - 本测试不播放
        raise AssertionError("不应创建会话")


# ---------------------------------------------------------------- [1] 设置层

def test_settings_store() -> None:
    print("[1] 设置层：默认值 / 校验 / 写回 cfg")
    cfg = make_cfg(public_host="192.168.23.250")
    db = FakeDb()
    st = SettingsStore(db, cfg)
    st.load()
    check("默认值取自 cfg", st.values["public_host"] == "192.168.23.250")
    check("默认每段 20s", st.values["chunk_seconds"] == 20)

    changed = st.update({"chunk_seconds": 30, "interrupt_resume": False})
    check("改两项都算 changed", set(changed) == {"chunk_seconds", "interrupt_resume"}, str(changed))
    check("cfg.chunk_seconds 已变", cfg.chunk_seconds == 30)
    check("cfg.interrupt_resume 已变", cfg.interrupt_resume is False)
    check("值写进了 kv", db.get("settings")["chunk_seconds"] == 30)
    check("不需要重启", st.restart_needed is False)

    check("重复保存同一值 → 没有 changed", st.update({"chunk_seconds": 30}) == [])

    for bad, why in [
        ({"chunk_seconds": 999}, "越界"),
        ({"chunk_seconds": "abc"}, "非数字"),
        ({"mp3_bitrate": "1M"}, "枚举"),
        ({"interrupt_resume": "也许"}, "非布尔"),
        ({"public_host": "http://1.2.3.4:8091/x"}, "地址带端口"),
        ({"nope": 1}, "未知项"),
        ({}, "空对象"),
    ]:
        try:
            st.update(bad)
            check(f"拒绝非法值（{why}）", False, "居然通过了")
        except SettingsError:
            check(f"拒绝非法值（{why}）", True)

    check("非法值没有污染 cfg", cfg.chunk_seconds == 30)

    st.update({"public_host": "192.168.1.10"})
    check("改对外地址 → 标记需要重启", st.restart_needed is True)
    check("cfg.public_host 同步", cfg.public_host == "192.168.1.10")

    st.update({"dlna_name_suffix": "(DLNA)"})
    check("DLNA 后缀自动补空格", st.values["dlna_name_suffix"] == " (DLNA)",
          repr(st.values["dlna_name_suffix"]))
    st.update({"dlna_name_suffix": " (DLNA)"})
    check("已带空格不重复补", st.values["dlna_name_suffix"] == " (DLNA)",
          repr(st.values["dlna_name_suffix"]))

    # 新进程重新加载，能读回上次保存的值
    cfg2 = make_cfg()
    st2 = SettingsStore(FakeDb(), cfg2)
    st2.load()
    check("新实例默认值不受影响", st2.values["chunk_seconds"] == 20)

    cfg3 = make_cfg()
    st3 = SettingsStore(db, cfg3)
    st3.load()
    check("有 kv 时启动即覆盖 cfg", cfg3.chunk_seconds == 30 and cfg3.public_host == "192.168.1.10")
    check("重启标记不跨进程保留", st3.restart_needed is False)

    changed = st.reset()
    check("恢复默认返回改动项", "chunk_seconds" in changed, str(changed))
    check("恢复后 cfg 回默认", cfg.chunk_seconds == 20 and cfg.interrupt_resume is True)
    check("kv 已删除", db.get("settings") is None)

    # 脏数据：库里存了非法值时不要拖垮启动
    bad_db = FakeDb()
    bad_db.put("settings", {"chunk_seconds": 999, "unknown": 1, "mp3_bitrate": "160k"})
    cfg4 = make_cfg()
    st4 = SettingsStore(bad_db, cfg4)
    st4.load()
    check("非法存量值被忽略", cfg4.chunk_seconds == 20 and cfg4.mp3_bitrate == "160k")

    check("字段表里 key 唯一", len({f["key"] for f in FIELDS}) == len(FIELDS))


# ---------------------------------------------------------------- [2] 老库补列

def test_db_migration() -> None:
    print("[2] 老库补列：没有开关列的 speakers 表")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "old.db"
        conn = sqlite3.connect(str(path))
        conn.executescript("""
            CREATE TABLE speakers (
                id TEXT PRIMARY KEY, device_id TEXT NOT NULL, name TEXT NOT NULL,
                hardware TEXT DEFAULT '', play_api TEXT DEFAULT 'music',
                chunk_seconds INTEGER DEFAULT 20, created_at INTEGER NOT NULL
            );
            INSERT INTO speakers(id, device_id, name, created_at)
            VALUES('s1', 'd1', '客厅', 1);
        """)
        conn.commit()
        conn.close()

        db = Database(path)
        row = db.get_speaker("s1")
        check("补上 airplay_enabled 且默认开", row["airplay_enabled"] == 1, str(row))
        check("补上 dlna_enabled 且默认开", row["dlna_enabled"] == 1, str(row))

        db.update_speaker("s1", dlna_enabled=0)
        check("关掉 DLNA 能落库", db.get_speaker("s1")["dlna_enabled"] == 0)

        db2 = Database(path)  # 再开一次不应重复 ALTER 报错
        check("重复打开不报错", db2.get_speaker("s1")["dlna_enabled"] == 0)

        db2.add_speaker("s2", "d2", "书房", "X08C")
        check("新音箱默认两个开关都开",
              db2.get_speaker("s2")["airplay_enabled"] == 1 and db2.get_speaker("s2")["dlna_enabled"] == 1)
        db.close()
        db2.close()


# ---------------------------------------------------------------- [3] DLNA 开关

async def test_dlna_per_speaker() -> None:
    print("[3] DLNA：按每台开关注册 / 关闭时 byebye / 改名重建")
    cfg = SimpleNamespace(dlna_name_suffix="", dlna_port=8200, dlna_ssdp_port=1900)
    rows = [speaker("a", "客厅"), speaker("b", "卧室", dlna_enabled=0)]
    m = DlnaManager(cfg, FakeDbSpeakers(rows), object(), FakeSessions(), "192.168.23.250")
    m.ssdp = FakeSsdp()
    m.started = True

    await m.refresh()
    check("只注册开着的那台", set(m.renderers) == {"a"}, str(set(m.renderers)))
    check("SSDP 设备表也只有一台", len(m.ssdp.devices) == 1)
    check("设备名与音箱一致", m.ssdp.devices[0]["name"] == "客厅")
    check("关掉的那台没有 summary", m.summary("b") is None)
    check("开着的那台有描述地址",
          m.summary("a")["desc_url"].endswith("/dlna/a/desc.xml"), m.summary("a")["desc_url"])

    rows[1]["dlna_enabled"] = 1
    await m.refresh()
    check("打开后立刻出现", set(m.renderers) == {"a", "b"})

    rows[1]["dlna_enabled"] = 0
    before = m.ssdp.byebye
    udn_b = m.renderers["b"].udn
    await m.refresh()
    check("关闭后从设备表移除", len(m.ssdp.devices) == 1 and "b" not in m.renderers)
    check("关闭时发了 byebye", m.ssdp.byebye > before, f"{before} -> {m.ssdp.byebye}")
    check("byebye 连发三次（防 UDP 丢包）", m.ssdp.byebye - before == 3,
          str(m.ssdp.byebye - before))
    check("下线设备被记住（可一键重发）",
          [d["udn"] for d in m.retired] == [udn_b], str(m.retired))
    check("byebye 喊的是下线那台", m.ssdp.byebye_udns[-3:] == [udn_b] * 3,
          str(m.ssdp.byebye_udns[-3:]))

    r = await m.byebye_all()
    check("清空旧设备只针对已下线的", r["retired"] == 1 and r["alive"] == 1, str(r))
    check("不会把在线的也 byebye 掉", udn_b in m.ssdp.byebye_udns
          and m.renderers["a"].udn not in m.ssdp.byebye_udns,
          str(m.ssdp.byebye_udns))

    m.retired.clear()                        # 模拟容器重启：名单丢了
    r = await m.byebye_all()
    check("重启后也能按 UDN 重算补喊下线",
          r["retired"] == 1 and m.ssdp.byebye_udns[-3:] == [udn_b] * 3, str(r))

    rows[0]["name"] = "客厅新名"
    await m.refresh(rebuild=True)
    check("改名后 friendly_name 重建", m.renderers["a"].friendly_name == "客厅新名",
          m.renderers["a"].friendly_name)
    udn_plain = m.renderers["a"].udn
    check("UDN 保持不变（控制点认这个）", udn_plain.startswith("uuid:"), udn_plain)

    cfg.dlna_name_suffix = " (DLNA)"
    await m.refresh(rebuild=True)
    check("改后缀也生效", m.renderers["a"].friendly_name == "客厅新名 (DLNA)",
          m.renderers["a"].friendly_name)
    check("填后缀换新 UDN：控制点才会重新读描述，不和 AirPlay 并成一台",
          m.renderers["a"].udn != udn_plain,
          f"{udn_plain} -> {m.renderers['a'].udn}")
    check("换 UDN 时把旧 UDN 下线", m.ssdp.byebye_udns[-3:] == [udn_plain] * 3,
          str(m.ssdp.byebye_udns[-3:]))

    cfg.dlna_name_suffix = "DLNA"          # 环境变量里手写的、没带空格
    await m.refresh(rebuild=True)
    check("没带空格的后缀自动补空格", m.renderers["a"].friendly_name == "客厅新名 DLNA",
          m.renderers["a"].friendly_name)

    cfg.dlna_name_suffix = ""
    await m.refresh(rebuild=True)
    check("清空后缀回到基准 UDN、与 AirPlay 同名", m.renderers["a"].udn == udn_plain
          and m.renderers["a"].friendly_name == "客厅新名", m.renderers["a"].udn)

    # 停止状态下的 refresh 应该什么都不做（总开关关着）
    m.started = False
    rows[0]["dlna_enabled"] = 0
    await m.refresh()
    check("管理器停止时 refresh 不炸", True)


def main() -> int:
    test_settings_store()
    test_db_migration()
    asyncio.run(test_dlna_per_speaker())
    print("\n" + "=" * 42)
    if FAIL:
        print(f"失败 {len(FAIL)} 项 / 共 {len(PASS) + len(FAIL)} 项")
        for name in FAIL:
            print("  · " + name)
        return 1
    print(f"全部通过（{len(PASS)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
