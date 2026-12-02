"""进程内运行时：配置、数据库、小米客户端、文件服务器、会话管理。"""

from __future__ import annotations

import asyncio
import logging

from .config import CONFIG, Config
from .core.fileserver import FileStreamServer
from .core.session import SessionManager, detect_host
from .db import Database
from .security import Signer
from .settings import SettingsError, SettingsStore
from .sources.airplay import AirPlayManager
from .sources.dlna import DlnaManager
from .xiaomi.client import XiaomiClient
from .xiaomi.qr import QRManager

log = logging.getLogger("miair")


class Runtime:
    def __init__(self) -> None:
        self.cfg: Config = CONFIG
        self.db: Database | None = None
        self.settings: SettingsStore | None = None
        self.signer: Signer | None = None
        self.xiaomi: XiaomiClient | None = None
        self.server: FileStreamServer | None = None
        self.sessions: SessionManager | None = None
        self.airplay: AirPlayManager | None = None
        self.dlna: DlnaManager | None = None
        self.qr = QRManager()
        self.public_host = ""
        self._restore_task: asyncio.Task | None = None

    @property
    def stream_base(self) -> str:
        return f"http://{self.public_host}:{self.cfg.stream_port}"

    async def startup(self) -> None:
        cfg = self.cfg
        cfg.ensure_dirs()
        self.db = Database(cfg.db_path)

        # 网页「设置」里存的值优先于环境变量：启动时先把它盖回 cfg，
        # 后面所有逻辑（端口以外）读 cfg 就自然拿到上次保存的值。
        self.settings = SettingsStore(self.db, cfg)
        self.settings.load()

        error = cfg.admin_error(has_users=bool(self.db.count_users()))
        if error:
            # 宁可起不来，也不要留一个「默认口令」的后台在局域网里
            raise RuntimeError(error)
        created = self.db.ensure_admin(cfg.admin_user, cfg.admin_password)
        if created:
            log.warning("已创建管理员账号 %s（密码来自 MIAIR_ADMIN_PASSWORD，"
                        "登录后建议在网页「账号安全」里改一次）", cfg.admin_user)
        else:
            log.info("管理员账号已存在，忽略 MIAIR_ADMIN_* 环境变量（改密码请用网页）")
        self.signer = Signer(cfg.secret())

        self.xiaomi = XiaomiClient(cfg.data_dir)
        await self.xiaomi.start()

        self.public_host = cfg.public_host or detect_host()
        self.server = FileStreamServer("0.0.0.0", cfg.stream_port)
        await self.server.start()
        self.sessions = SessionManager(cfg, self.server, self.stream_base)
        self.airplay = AirPlayManager(cfg, self.sessions, self.xiaomi)
        log.info("对外访问用的本机地址: %s", self.stream_base)
        self._warn_public_host()

        if cfg.dlna_enabled:
            self.dlna = DlnaManager(cfg, self.db, self.xiaomi, self.sessions, self.public_host)
            await self.dlna.start()
        else:
            log.info("DLNA 已关闭（MIAIR_DLNA=0 或网页设置里关掉了总开关）")

        self._restore_task = asyncio.create_task(self._restore_login())

    def _warn_public_host(self) -> None:
        """public_host 写错的代价是「能连上但没声音」，所以在启动时就喊出来。

        典型错法：bridge 网络下自动探测到 172.x 容器内网地址，音箱根本访问不到。
        """
        host = self.public_host
        if host in ("", "127.0.0.1", "localhost"):
            log.error("MIAIR_PUBLIC_HOST 是回环地址（%s），音箱无法访问段文件。"
                      "请写成本机局域网 IP，例如 192.168.1.10", host or "空")
            return
        if host.startswith("172.") or host.startswith("10.88."):
            log.warning("MIAIR_PUBLIC_HOST=%s 看着像 Docker 内网地址，音箱很可能访问不到。"
                        "容器请用 host 网络，或把 MIAIR_PUBLIC_HOST 写死成宿主局域网 IP", host)
        log.info("段文件地址形如 %s/s/<token>/<分段>.mp3 —— 音箱与 DLNA 控制点"
                 "必须能直连这个端口（本机防火墙要放行）", self.stream_base)

    async def _restore_login(self) -> None:
        try:
            ok = await self.xiaomi.login_from_token()
            if ok:
                log.info("小米账号登录态已恢复")
                await self.autostart_airplay()
            else:
                log.info("未恢复小米登录态：%s（可在网页「小米账号」里重新扫码）",
                         self.xiaomi.last_error or "未知原因")
        except Exception as exc:
            log.warning("恢复登录态失败: %s", exc)

    async def autostart_airplay(self) -> None:
        """把「上次开着」的 AirPlay 接收器重新拉起来。

        开关状态存在数据库里，重启后应该接着生效 —— 否则每次升级镜像都要
        手动把每台音箱点一遍。单台失败只记日志，不影响其它音箱。
        """
        if not self.airplay or not self.cfg.airplay_enabled or not self.xiaomi.logged_in:
            return
        for sp in self.db.list_speakers():
            if not sp.get("airplay_enabled", 1):
                continue
            try:
                await self.airplay.enable(sp)
                log.info("已恢复 AirPlay 接收器: %s", sp["name"])
            except Exception as exc:
                log.warning("恢复 AirPlay 接收器失败（%s）: %s", sp["name"], exc)

    # ------------------------------------------------ 网页设置
    async def apply_settings(self, changed: list[str]) -> None:
        """把刚保存的设置落到运行中的服务上。

        能热改的当场生效；要重启的（对外地址、端口）只记一笔，
        由设置页显示「重启后生效」，不去动正在跑的监听端口。
        """
        if not changed:
            return
        keys = set(changed)

        # DLNA 总开关：起停整个管理器（HTTP + SSDP 一起）
        if "dlna_enabled" in keys:
            if self.cfg.dlna_enabled:
                if self.dlna is None:
                    self.dlna = DlnaManager(self.cfg, self.db, self.xiaomi,
                                            self.sessions, self.public_host)
                    await self.dlna.start()
                    log.info("DLNA 已按设置在运行中启动")
                elif not self.dlna.started:
                    # 之前关过：对象还在，但 HTTP / SSDP 都停了，得重新 start
                    await self.dlna.start()
                    log.info("DLNA 已按设置在运行中重新启动")
            elif self.dlna is not None and self.dlna.started:
                await self.dlna.stop()
                log.info("DLNA 已按设置在运行中关闭")

        # 改名（含 DLNA 后缀）：设备描述里的 friendly_name 是构造时算的，得重建
        if "dlna_name_suffix" in keys and self.dlna and self.dlna.started:
            await self.dlna.refresh(rebuild=True)

        # AirPlay 总开关只影响「还能不能开新的」，已开着的顺手关掉
        if "airplay_enabled" in keys and self.airplay:
            if not self.cfg.airplay_enabled:
                await self.airplay.close_all()
                log.info("AirPlay 总开关已关闭，所有接收器已停止")
            elif self.xiaomi and self.xiaomi.logged_in:
                # 重新打开时把「单台开着」的那些拉起来，否则得逐台去点开关
                for row in self.db.list_speakers():
                    if not row.get("airplay_enabled", 1):
                        continue
                    try:
                        await self.airplay.enable(row)
                    except Exception as exc:
                        log.warning("[%s] AirPlay 重启失败: %s", row.get("name"), exc)

        if "public_host" in keys:
            log.warning("对外地址已改为 %s，重启容器后生效", self.cfg.public_host or "（自动探测）")

    async def shutdown(self) -> None:
        if self._restore_task:
            self._restore_task.cancel()
        if self.airplay:
            await self.airplay.close_all()
        if self.dlna:
            await self.dlna.stop()
        if self.sessions:
            await self.sessions.close_all()
        if self.server:
            await self.server.stop()
        if self.xiaomi:
            await self.xiaomi.close()
        await self.qr.close_all()
