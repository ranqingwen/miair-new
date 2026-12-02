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
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sources.airplay import AirPlayReceiver  # noqa: E402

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

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 42)
    if FAIL:
        print(f"失败 {FAIL} 项 / 共 {PASS + FAIL} 项")
        return 1
    print(f"全部通过（{PASS} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
