"""AirPlay 广播参数：名字、型号、端口。

控制点（Music Assistant / iPhone）显示的是「厂商 / 型号」，型号来自 shairport-sync
广播的 `am=` 字段，而那个值取编译进二进制的 config.model（默认 "ShairportSync"）。
镜像构建时打了一行补丁让它读 SHAIRPORT_MODEL，这里锁住「每台音箱报自己的型号」：

    python tests/test_airplay_args.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sources.airplay import AirPlayReceiver, _explain  # noqa: E402

PASS = FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def receiver(speaker: dict, tmp: Path) -> AirPlayReceiver:
    cfg = SimpleNamespace(data_dir=str(tmp), shairport_bin="shairport-sync")
    return AirPlayReceiver(cfg, object(), object(), speaker, 5200)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="miair-ap-"))
    (tmp / "shairport.args").unlink(missing_ok=True)

    sp = {"id": "sp1", "name": "客厅音响", "hardware": "L15A"}
    rec = receiver(sp, tmp)

    args = rec._args("/usr/bin/shairport-sync")
    check("输出走 stdout 后端", args[1:3] == ["-o", "stdout"], str(args))
    check("服务名用音箱名", args[3:5] == ["-a", "客厅音响"], str(args))
    check("端口按实例分配", args[5:7] == ["--port", "5200"], str(args))

    check("型号 = 厂商 + 硬件代号", rec.model() == "Xiaomi L15A", rec.model())
    check("型号经环境变量传给 shairport",
          rec._env().get("SHAIRPORT_MODEL") == "Xiaomi L15A", str(rec._env().get("SHAIRPORT_MODEL")))
    check("环境变量是复制出来的，没污染 os.environ", "SHAIRPORT_MODEL" not in __import__("os").environ)

    other = receiver({"id": "sp2", "name": "次卧音响", "hardware": "LX06"}, tmp)
    check("不同型号显示不同", other.model() == "Xiaomi LX06", other.model())

    bare = receiver({"id": "sp3", "name": "书房", "hardware": ""}, tmp)
    check("没硬件代号时给个通用型号", bare.model() == "Xiaomi Speaker", bare.model())

    # shairport.args 里的额外参数仍然追加在最后（用户自己加的 -w / --statistics 之类）
    (tmp / "shairport.args").write_text("-w  --statistics\n", encoding="utf-8")
    extra = rec._args("/usr/bin/shairport-sync")
    check("data/shairport.args 的额外参数照旧追加",
          extra[-2:] == ["-w", "--statistics"], str(extra))
    (tmp / "shairport.args").unlink(missing_ok=True)

    # ---- 起不来时说人话（报错以前全在 debug 级，容器日志里只看得到「输出已结束」） ----
    check("端口被占 → 指向重复实例",
          "端口" in _explain(["Fatal error: Could not bind to port 5200: Address already in use"]),
          _explain(["Could not bind to port 5200: Address already in use"]))
    check("avahi 连不上 → 指向 mDNS",
          "mDNS" in _explain(["couldn't create avahi client: Daemon not running"]),
          _explain(["couldn't create avahi client: Daemon not running"]))
    check("缺 stdout 后端 → 指向重建镜像",
          "stdout" in _explain(["Invalid output device \"stdout\""]),
          _explain(["Invalid output device \"stdout\""]))
    check("正常输出不瞎猜", _explain(["player started", "player stopped"]) == "",
          _explain(["player started", "player stopped"]))

    rec._stderr.extend(["Fatal error: Could not bind to port 5200",
                        "bind() failed: Address already in use"])
    rec._spawned_at = time.monotonic() - 0.3
    rec._note_exit(SimpleNamespace(returncode=1))
    check("退出原因写进 status（退出码 + 最后一行 + 该改什么）",
          "退出码 1" in rec.error and "端口" in rec.error, rec.error)
    check("刚起就挂，退避从 1 秒开始", rec._backoff() == 1.0, str(rec._backoff()))
    rec._restarts = 7
    check("连续失败退避封顶 60 秒（以前 10 秒，每分钟刷 6 行日志）",
          rec._backoff() == 60.0, str(rec._backoff()))

    # 稳定跑过一分钟再退出，属于正常收尾，退避计数要归零
    rec._restarts = 5
    rec._spawned_at = time.monotonic() - 61
    rec._note_exit(SimpleNamespace(returncode=0))
    check("跑满一分钟后退避清零", rec._restarts == 0, str(rec._restarts))

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 42)
    if FAIL:
        print(f"失败 {FAIL} 项 / 共 {PASS + FAIL} 项")
        return 1
    print(f"全部通过（{PASS} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
