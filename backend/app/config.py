"""运行配置：全部来自环境变量，docker compose 里改。"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


ADMIN_USER_RE = re.compile(r"^[A-Za-z0-9_.@-]{2,32}$")
ADMIN_PASSWORD_MIN = 8


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: Path(_str("MIAIR_DATA", "/data")))
    port: int = field(default_factory=lambda: _int("MIAIR_PORT", 8090))
    stream_port: int = field(default_factory=lambda: _int("MIAIR_STREAM_PORT", 8091))

    # 首次启动创建的管理员。故意不给默认值：账号密码必须由编排（.env / compose）指定，
    # 免得出现「admin + 默认口令」这种一扫就中的初始账号。
    # 账号建好以后这两项就可以从 .env 删掉，改账号密码请走网页「账号安全」。
    admin_user: str = field(default_factory=lambda: _str("MIAIR_ADMIN_USER", ""))
    admin_password: str = field(default_factory=lambda: _str("MIAIR_ADMIN_PASSWORD", ""))

    # 音箱能访问到的本机地址，留空则自动探测出口网卡
    public_host: str = field(default_factory=lambda: _str("MIAIR_PUBLIC_HOST", ""))

    # 输出层：分段时长、首个短段、码率
    chunk_seconds: int = field(default_factory=lambda: _int("MIAIR_CHUNK_SECONDS", 20))
    first_chunk_seconds: int = field(default_factory=lambda: _int("MIAIR_FIRST_CHUNK_SECONDS", 3))
    mp3_bitrate: str = field(default_factory=lambda: _str("MIAIR_MP3_BITRATE", "160k"))
    max_storage_mb: int = field(default_factory=lambda: _int("MIAIR_MAX_STORAGE_MB", 512))

    # AirPlay 接收：shairport-sync 可执行文件，留空则关闭
    shairport_bin: str = field(default_factory=lambda: _str("MIAIR_SHAIRPORT_BIN", "shairport-sync"))
    airplay_enabled: bool = field(default_factory=lambda: _str("MIAIR_AIRPLAY", "1") not in ("0", "false", "no"))

    # DLNA DMR：SSDP 发现 + SOAP AVTransport。两个端口都要让控制点（手机/电脑）能访问。
    dlna_enabled: bool = field(default_factory=lambda: _str("MIAIR_DLNA", "1") not in ("0", "false", "no"))
    dlna_port: int = field(default_factory=lambda: _int("MIAIR_DLNA_PORT", 8200))
    dlna_ssdp_port: int = field(default_factory=lambda: _int("MIAIR_DLNA_SSDP_PORT", 1900))
    # 设备在控制点里显示的名字后缀，留空则与音箱同名
    dlna_name_suffix: str = field(default_factory=lambda: _str("MIAIR_DLNA_NAME_SUFFIX", ""))

    # 暂停判定：播放器暂停后 AirPlay 端不再送真实音频（要么断流，要么送全静音），
    # 连续这么多个「秒」没有声音就认为暂停，并让音箱停住。0 = 关闭自动暂停。
    pause_silence_sec: float = field(default_factory=lambda: _float("MIAIR_PAUSE_SILENCE_SEC", 2.0))
    # 完全断流（一个字节都不来）的判定阈值。比静音更确定，所以判得更早；
    # 只在原生暂停可用时按这个值走，误判的代价只是「停一下再原样接着放」。
    pause_idle_sec: float = field(default_factory=lambda: _float("MIAIR_PAUSE_IDLE_SEC", 0.8))
    # 恢复播放时往回退一点，抵消音箱端缓冲带来的定位误差（重听一点，比丢一段好）
    pause_rewind_sec: float = field(default_factory=lambda: _float("MIAIR_PAUSE_REWIND_SEC", 1.0))
    # 优先用音箱自己的暂停（player_play_operation pause）：位置由它记住，恢复时原样接上，
    # 不用重新下载、也不用裁剪重推。只有它不认这条指令时才退回「停止 + 重推」。
    pause_native: bool = field(default_factory=lambda: _str("MIAIR_PAUSE_NATIVE", "1") not in ("0", "false", "no"))
    # 暂停超过这么久就放掉音箱（位置仍然记着，恢复时重推）。0 = 一直挂着等。
    pause_max_sec: float = field(default_factory=lambda: _float("MIAIR_PAUSE_MAX_SEC", 1800))

    # ---------------- 被打断后自动续播 ----------------
    # 小爱播报天气/整点报时/闹钟会抢走播放器，我们的歌就断了。打开后：
    # 轮询音箱状态发现「它没在放了」→ 记住位置 → 等它说完 → 从断点重新推一段接上。
    interrupt_resume: bool = field(
        default_factory=lambda: _str("MIAIR_INTERRUPT_RESUME", "1") not in ("0", "false", "no"))
    # 轮询间隔（秒）。太密会打到小米云（有频率限制），1~2 秒够用。
    interrupt_poll_sec: float = field(default_factory=lambda: _float("MIAIR_INTERRUPT_POLL_SEC", 1.5))
    # 连续几次都读到「没在播」才动手，躲开切段瞬间的中间态。
    interrupt_confirm: int = field(default_factory=lambda: int(_float("MIAIR_INTERRUPT_CONFIRM", 2)))
    # 判定被打断后先等多久（按「它正在说话」估），再尝试续上。太短会撞在播报中间。
    interrupt_wait_sec: float = field(default_factory=lambda: _float("MIAIR_INTERRUPT_WAIT_SEC", 5.0))
    # 续不上就隔这么久再试，最多试这么多次（播报可能几十秒）。
    interrupt_retry_gap: float = field(default_factory=lambda: _float("MIAIR_INTERRUPT_RETRY_GAP", 5.0))
    interrupt_retries: int = field(default_factory=lambda: int(_float("MIAIR_INTERRUPT_RETRIES", 6)))
    # 续播成功后这段时间内不再判定，避免「刚接上又被读成没在播」来回抖。
    interrupt_cooldown: float = field(default_factory=lambda: _float("MIAIR_INTERRUPT_COOLDOWN", 8.0))
    # 中断等待的上限：小爱一直占着播放器（比如它自己在放歌）就别再试了
    interrupt_max_wait: float = field(default_factory=lambda: _float("MIAIR_INTERRUPT_MAX_WAIT", 180.0))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "miair.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def secret_path(self) -> Path:
        return self.data_dir / "secret"

    def secret(self) -> bytes:
        env = _str("MIAIR_SECRET")
        if env:
            return env.encode()
        if self.secret_path.exists():
            return self.secret_path.read_bytes().strip()
        key = secrets.token_urlsafe(48).encode()
        self.secret_path.parent.mkdir(parents=True, exist_ok=True)
        self.secret_path.write_bytes(key)
        try:
            self.secret_path.chmod(0o600)
        except OSError:
            pass
        return key

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "tmp").mkdir(parents=True, exist_ok=True)

    def admin_error(self, has_users: bool) -> str | None:
        """首次启动前的自检：没有管理员就必须由环境变量给出。

        已经有账号时直接放行 —— 环境变量只在「建库那一次」起作用，
        之后改账号密码走网页，改 .env 不会覆盖，也不会把你自己锁在外面。
        """
        if has_users:
            return None
        missing = [name for name, val in
                   (("MIAIR_ADMIN_USER", self.admin_user),
                    ("MIAIR_ADMIN_PASSWORD", self.admin_password)) if not val]
        if missing:
            return (
                "还没有管理员账号，必须先设置：" + " / ".join(missing) + "\n"
                "  在 .env 里填好，再 docker compose up -d（或直接给容器加环境变量）。\n"
                "  例如：\n"
                "    MIAIR_ADMIN_USER=yourname\n"
                "    MIAIR_ADMIN_PASSWORD=换成你自己的密码\n"
                "  账号建好以后这两项可以从 .env 删掉；之后改账号密码请用网页「账号安全」。"
            )
        if not ADMIN_USER_RE.match(self.admin_user):
            return ("MIAIR_ADMIN_USER 只能用 2~32 位字母、数字、下划线、点、横线或 @，"
                    f"当前是 {self.admin_user!r}")
        if len(self.admin_password) < ADMIN_PASSWORD_MIN:
            return f"MIAIR_ADMIN_PASSWORD 至少 {ADMIN_PASSWORD_MIN} 位，当前只有 {len(self.admin_password)} 位"
        return None


CONFIG = Config()
