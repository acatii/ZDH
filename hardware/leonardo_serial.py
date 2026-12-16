"""Leonardo R3 串口后端：把 InputCommand 翻译成固定精简 ASCII 协议。

协议（每条以 \\n 结尾）：
    D:<key>            按下
    U:<key>            松开
    P:<key>:<ms>       定长脉冲（10~1500ms，超界自动夹取）
    R                  全释放
    H                  心跳保活
    V                  版本查询（固件回 V:<major>.<minor>.<patch>）

固件握手：连接与重连后自动发送 V 查询并按间隔重发（Leonardo 开串口会复位，
首批查询可能落在 bootloader 窗口被丢弃）。回话解析为 pending/ok/outdated/
unversioned/invalid；不满足最低版本时按 firmware_policy 处理：
    warn  中文告警并降级为兼容模式（旧固件仍支持 D/U/P/R/H，功能不受影响）
    block 中文报错并硬锁输入（全释放后拒绝普通输出，升级固件重启程序才能恢复）
握手全程不阻塞：查询由后台读线程按时间戳推进，主循环零等待。

任何写入失败都会置 is_down=True 并抛 SerialLinkDown，绝不静默吞错。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from core.contracts import InputCommand
from hardware.backend import InputBackend

logger = logging.getLogger(__name__)

try:
    import serial
except ImportError:  # pragma: no cover - 无 pyserial 时仍可注入 mock 串口做测试
    serial = None  # type: ignore[assignment]

PULSE_MIN_MS = 10
PULSE_MAX_MS = 1500
READER_POLL_INTERVAL_SEC = 0.02
READER_JOIN_TIMEOUT_SEC = 0.3

# ---------------- 固件版本握手 ----------------

FIRMWARE_QUERY = "V"
FIRMWARE_MIN_VERSION: tuple[int, int, int] = (1, 1, 0)
FIRMWARE_PROBE_INTERVAL_SEC = 1.0
FIRMWARE_PROBE_MAX_ATTEMPTS = 8
FIRMWARE_PROBE_TIMEOUT_SEC = 8.0

FIRMWARE_STATUS_PENDING = "pending"
FIRMWARE_STATUS_OK = "ok"
FIRMWARE_STATUS_OUTDATED = "outdated"
FIRMWARE_STATUS_UNVERSIONED = "unversioned"
FIRMWARE_STATUS_INVALID = "invalid"

FIRMWARE_POLICY_WARN = "warn"
FIRMWARE_POLICY_BLOCK = "block"
FIRMWARE_POLICIES = (FIRMWARE_POLICY_WARN, FIRMWARE_POLICY_BLOCK)

_FORBIDDEN_KEY_CHARS = {":", "\n", "\r", " ", "\t"}


def parse_firmware_version(line: str) -> tuple[int, int, int] | None:
    """把固件回话解析成版本元组；格式非法返回 None（绝不猜版本）。

    接受 "V:1.1.0"（也容忍 "v1.1"、"1"、前后空白）；最多 3 段十进制数字。
    """
    text = str(line).strip()
    if not text:
        return None
    if text[:2] in ("V:", "v:"):
        text = text[2:]
    elif text[:1] in ("V", "v"):
        text = text[1:]
    text = text.strip()
    if not text:
        return None
    parts = text.split(".")
    if len(parts) > 3 or any(not part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    numbers += [0] * (3 - len(numbers))
    return numbers[0], numbers[1], numbers[2]


def format_firmware_version(version: tuple[int, int, int]) -> str:
    """版本元组转 "major.minor.patch" 文本。"""
    return ".".join(str(int(part)) for part in version)



class SerialLinkDown(RuntimeError):
    """串口写入失败或链路已断开，供看门狗与主控感知。"""


class LeonardoSerialBackend(InputBackend):
    """通过 Leonardo R3 的 USB CDC 串口下发 HID 指令。"""

    def __init__(
        self,
        port: str,
        baudrate: int = 115200,
        timeout: float = 0.05,
        serial_port: Any | None = None,
        max_reconnect_attempts: int = 10,
        reconnect_interval_sec: float = 0.5,
        reconnect_fn: Callable[[], Any] | None = None,
        on_physical_estop: Callable[[str], None] | None = None,
        firmware_policy: str = FIRMWARE_POLICY_WARN,
        min_firmware_version: tuple[int, int, int] = FIRMWARE_MIN_VERSION,
        firmware_probe_interval_sec: float = FIRMWARE_PROBE_INTERVAL_SEC,
        firmware_probe_max_attempts: int = FIRMWARE_PROBE_MAX_ATTEMPTS,
        firmware_probe_timeout_sec: float = FIRMWARE_PROBE_TIMEOUT_SEC,
    ) -> None:
        super().__init__()
        if max_reconnect_attempts < 0:
            raise ValueError(f"最大重连次数不得为负：{max_reconnect_attempts}")
        if reconnect_interval_sec < 0:
            raise ValueError(f"重连间隔不得为负：{reconnect_interval_sec}")
        if firmware_policy not in FIRMWARE_POLICIES:
            raise ValueError(
                f"未知固件策略：{firmware_policy!r}，可选 {FIRMWARE_POLICIES}"
            )
        if firmware_probe_interval_sec < 0 or firmware_probe_timeout_sec < 0:
            raise ValueError("固件查询间隔与超时不得为负")
        if firmware_probe_max_attempts < 1:
            raise ValueError(f"固件查询次数必须 >= 1：{firmware_probe_max_attempts}")

        self._port = port
        self._is_down = False
        self._max_attempts = int(max_reconnect_attempts)
        self._reconnect_interval = float(reconnect_interval_sec)
        self._on_physical_estop = on_physical_estop
        self._reconnect_attempts = 0
        self._last_reconnect_at = float("-inf")
        self._reconnect_in_cooldown = False
        self._closed = False
        self._reader_stop = threading.Event()
        self._reader_thread: threading.Thread | None = None

        self._firmware_policy = firmware_policy
        self._min_firmware_version = tuple(int(part) for part in min_firmware_version)
        self._firmware_probe_interval = float(firmware_probe_interval_sec)
        self._firmware_probe_max_attempts = int(firmware_probe_max_attempts)
        self._firmware_probe_timeout = float(firmware_probe_timeout_sec)
        self._firmware_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._firmware_status = FIRMWARE_STATUS_PENDING
        self._firmware_version: str | None = None
        self._firmware_probe_started_at: float | None = None
        self._firmware_probe_attempts = 0
        self._firmware_next_probe_at = 0.0

        if reconnect_fn is not None:
            self._reconnect_fn: Callable[[], Any] | None = reconnect_fn
        elif serial_port is None and serial is not None:
            # 仅「未注入串口」时才默认自动重连，注入句柄的既有用法保持旧行为
            def _open_default() -> Any:
                assert serial is not None
                return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)

            self._reconnect_fn = _open_default
        else:
            self._reconnect_fn = None

        if serial_port is None:
            if serial is None:
                raise RuntimeError("未安装 pyserial，无法打开真实串口；可注入 serial_port 后使用")
            serial_port = serial.Serial(port=port, baudrate=baudrate, timeout=timeout)
        self._serial = serial_port
        self._begin_firmware_handshake()
        self._start_reader()

    @property
    def is_down(self) -> bool:
        """链路是否已断开（看门狗据此决定是否升级保护）。"""
        return self._is_down

    @property
    def can_reconnect(self) -> bool:
        """是否具备自动重连能力（注入的伪串口默认不具备）。"""
        return self._reconnect_fn is not None and not self._closed

    @property
    def reconnect_exhausted(self) -> bool:
        """连续重连次数是否已达上限。"""
        return self._reconnect_attempts >= self._max_attempts

    @property
    def reconnect_in_cooldown(self) -> bool:
        """上一次未重连是否因为端口冷却（节流间隔未到）。"""
        return self._reconnect_in_cooldown

    # ---------------- 固件版本握手 ----------------

    @property
    def firmware_policy(self) -> str:
        """固件不匹配时的处理策略：warn（降级告警）或 block（阻断输出）。"""
        return self._firmware_policy

    @property
    def min_firmware_version(self) -> tuple[int, int, int]:
        """最低可接受固件版本。"""
        return self._min_firmware_version

    @property
    def firmware_version(self) -> str | None:
        """控制板上报的固件版本文本；尚未握手完成时为 None。"""
        with self._firmware_lock:
            return self._firmware_version

    @property
    def firmware_status(self) -> str:
        """握手状态：pending / ok / outdated / unversioned / invalid（惰性判超时）。"""
        self._resolve_firmware_timeout()
        with self._firmware_lock:
            return self._firmware_status

    @property
    def firmware_compatible(self) -> bool:
        """固件版本是否已达最低要求（未完成握手时视为 False）。"""
        return self.firmware_status == FIRMWARE_STATUS_OK

    def _begin_firmware_handshake(self) -> None:
        """重置握手状态并立刻发出第一帧 V 查询（不等待回话）。"""
        now = time.monotonic()
        with self._firmware_lock:
            self._firmware_status = FIRMWARE_STATUS_PENDING
            self._firmware_version = None
            self._firmware_probe_started_at = now
            self._firmware_probe_attempts = 1
            self._firmware_next_probe_at = now + self._firmware_probe_interval
        self._write_firmware_query()

    def _write_firmware_query(self) -> None:
        try:
            self._write_line(FIRMWARE_QUERY)
        except SerialLinkDown:
            logger.warning("固件版本查询写入失败，串口链路不可用：%s", self._port)
        except ValueError:  # pragma: no cover - V 是固定合法指令，仅防御性兜底
            logger.warning("固件版本查询指令非法，已跳过：%s", self._port)

    def _service_firmware_probe(self, now: float | None = None) -> None:
        """后台读线程按时间戳推进握手：按间隔重发查询，超时判定为未知版本。"""
        timestamp = time.monotonic() if now is None else float(now)
        should_query = False
        with self._firmware_lock:
            if self._firmware_status != FIRMWARE_STATUS_PENDING:
                return
            started = self._firmware_probe_started_at
            timed_out = (
                started is not None
                and timestamp - started >= self._firmware_probe_timeout
            )
            if (
                not timed_out
                and self._firmware_probe_attempts < self._firmware_probe_max_attempts
                and timestamp >= self._firmware_next_probe_at
            ):
                self._firmware_probe_attempts += 1
                self._firmware_next_probe_at = timestamp + self._firmware_probe_interval
                should_query = True
        if timed_out:
            self._resolve_firmware_timeout(timestamp)
        elif should_query:
            self._write_firmware_query()

    def _resolve_firmware_timeout(self, now: float | None = None) -> None:
        """握手超时（含旧固件无 V 支持）：标记 unversioned 并按策略处理。"""
        timestamp = time.monotonic() if now is None else float(now)
        with self._firmware_lock:
            if self._firmware_status != FIRMWARE_STATUS_PENDING:
                return
            started = self._firmware_probe_started_at
            if started is None or timestamp - started < self._firmware_probe_timeout:
                return
            self._firmware_status = FIRMWARE_STATUS_UNVERSIONED
            attempts = self._firmware_probe_attempts
        self._handle_firmware_verdict(
            FIRMWARE_STATUS_UNVERSIONED,
            f"已发送 {attempts} 次 V 查询仍未收到版本回话（可能是旧固件或回话被丢弃）",
        )

    def _note_firmware_reply(self, line: str) -> None:
        """解析 V: 回话并落定握手结论。"""
        with self._firmware_lock:
            if self._firmware_status != FIRMWARE_STATUS_PENDING:
                return
        parsed = parse_firmware_version(line)
        if parsed is None:
            with self._firmware_lock:
                self._firmware_status = FIRMWARE_STATUS_INVALID
            self._handle_firmware_verdict(
                FIRMWARE_STATUS_INVALID, f"控制板版本回话无法解析：{line!r}"
            )
            return
        version_text = format_firmware_version(parsed)
        with self._firmware_lock:
            self._firmware_version = version_text
        if parsed < self._min_firmware_version:
            with self._firmware_lock:
                self._firmware_status = FIRMWARE_STATUS_OUTDATED
            self._handle_firmware_verdict(
                FIRMWARE_STATUS_OUTDATED,
                f"控制板固件 v{version_text} 低于最低要求 "
                f"v{format_firmware_version(self._min_firmware_version)}",
            )
            return
        with self._firmware_lock:
            self._firmware_status = FIRMWARE_STATUS_OK
        logger.info(
            "固件握手成功：控制板 v%s（最低要求 v%s）",
            version_text,
            format_firmware_version(self._min_firmware_version),
        )

    def _note_legacy_unknown(self, line: str) -> None:
        """旧固件收到未知指令会回 E:unknown；握手期内即视为「无版本固件」。"""
        if line != "E:unknown":
            return
        with self._firmware_lock:
            if self._firmware_status != FIRMWARE_STATUS_PENDING:
                return
            self._firmware_status = FIRMWARE_STATUS_UNVERSIONED
        self._handle_firmware_verdict(
            FIRMWARE_STATUS_UNVERSIONED,
            "控制板不认识 V 查询（旧固件，未提供版本号）",
        )

    def _handle_firmware_verdict(self, status: str, detail: str) -> None:
        """按策略对不匹配固件告警或阻断；调用方不得持有任何锁。"""
        if status == FIRMWARE_STATUS_OK:
            return
        logger.warning(
            "⚠️ 固件版本校验未通过（%s）：%s；当前策略=%s",
            status,
            detail,
            self._firmware_policy,
        )
        if self._firmware_policy == FIRMWARE_POLICY_BLOCK:
            logger.error(
                "固件策略为 block：已全释放并硬锁输入，必须升级固件后重启程序"
                "（刷机步骤见 docs/firmware_flashing.md）"
            )
            self.lock(f"固件版本不兼容：{detail}")
            return
        logger.warning(
            "固件策略为 warn：已降级为兼容模式（D/U/P/R/H 基础协议仍可用），"
            "请按 docs/firmware_flashing.md 升级固件后重启程序"
        )

    def try_reconnect(self, now: float | None = None) -> bool:
        """按间隔节流地尝试重连；成功后先发一次全释放并恢复读线程。"""
        if self._reconnect_fn is None or self._closed or self.reconnect_exhausted:
            self._reconnect_in_cooldown = False
            return False
        timestamp = time.monotonic() if now is None else float(now)
        if timestamp - self._last_reconnect_at < self._reconnect_interval:
            self._reconnect_in_cooldown = True
            return False
        self._reconnect_in_cooldown = False
        self._last_reconnect_at = timestamp
        self._reconnect_attempts += 1

        try:
            handle = self._reconnect_fn()
        except Exception:
            logger.error(
                "串口重连失败（第 %d/%d 次）：%s",
                self._reconnect_attempts,
                self._max_attempts,
                self._port,
            )
            return False

        with self._lock:
            old_handle = self._serial
            self._serial = handle
            try:
                old_handle.close()
            except Exception:
                logger.debug("旧串口句柄关闭失败：%s", self._port)
            self._is_down = False
            self._held_keys.clear()
            self._reconnect_attempts = 0
            try:
                self._write_line("R")
            except SerialLinkDown:
                logger.error("重连后全释放发送失败，链路仍不可用：%s", self._port)
                return False
            # 新句柄固件版本未知：重新握手（只发一帧 V，剩下的由读线程按间隔推进）
            self._begin_firmware_handshake()
            self._start_reader()
        logger.info("串口重连成功：%s，已发送全释放", self._port)
        return True

    def close(self) -> None:
        """先停后台读线程，再全释放并关串口；链路已断时也要保证串口被关闭。"""
        self._reader_stop.set()
        thread = self._reader_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=READER_JOIN_TIMEOUT_SEC)
        with self._lock:
            try:
                self.release_all()
            except SerialLinkDown:
                logger.error("关闭串口前全释放失败，链路已断开：%s", self._port)
            finally:
                try:
                    self._serial.close()
                except Exception:
                    logger.exception("串口关闭失败：%s", self._port)
                self._is_down = True
                self._closed = True

    # ---------------- 后台读回话 ----------------

    def _start_reader(self) -> None:
        if not callable(getattr(self._serial, "readline", None)):
            logger.debug("当前串口句柄不支持 readline，跳过后台读线程：%s", self._port)
            return
        if self._reader_thread is not None and self._reader_thread.is_alive():
            return
        self._reader_stop.clear()
        self._reader_thread = threading.Thread(
            target=self._read_loop,
            name=f"leonardo-reader-{self._port}",
            daemon=True,
        )
        self._reader_thread.start()

    def _read_loop(self) -> None:
        while not self._reader_stop.is_set():
            # 握手重发与超时判定都在读线程内按时间戳推进，主循环零等待
            self._service_firmware_probe()
            handle = self._serial
            if not callable(getattr(handle, "readline", None)):
                time.sleep(READER_POLL_INTERVAL_SEC)
                continue
            try:
                pending = int(getattr(handle, "in_waiting", 0) or 0)
            except Exception:
                pending = 0
            if pending <= 0:
                time.sleep(READER_POLL_INTERVAL_SEC)
                continue
            try:
                raw = handle.readline()
            except Exception:
                if self._reader_stop.is_set():
                    return
                time.sleep(READER_POLL_INTERVAL_SEC)
                continue
            line = self._decode_line(raw)
            if not line:
                continue
            if line.startswith("V:"):
                self._note_firmware_reply(line)
                continue
            if line.startswith("E:"):
                logger.warning("控制板回报异常：%s", line)
                self._note_legacy_unknown(line)
            else:
                logger.info("控制板回话：%s", line)
            if line == "E:physical_estop":
                self._notify_physical_estop(line)

    @staticmethod
    def _decode_line(raw: Any) -> str:
        if isinstance(raw, (bytes, bytearray)):
            return raw.decode("ascii", errors="replace").strip()
        if isinstance(raw, str):
            return raw.strip()
        return ""

    def _notify_physical_estop(self, line: str) -> None:
        callback = self._on_physical_estop
        if callback is None:
            return
        try:
            callback(line)
        except Exception:  # 回调属外部边界，失败只上报不得打断读线程
            logger.exception("物理急停回调异常")

    def _write_line(self, line: str) -> None:
        if self._is_down:
            raise SerialLinkDown(f"串口链路已断开：{self._port}")
        try:
            # 主线程与读线程（固件查询重发）都可能写串口，用独立写锁保证整行不被撕裂
            with self._write_lock:
                self._serial.write((line + "\n").encode("ascii"))
                self._serial.flush()
        except Exception as exc:
            self._is_down = True
            self._held_keys.clear()
            try:
                self._serial.close()
            except Exception:
                logger.debug("断开后关闭串口句柄失败：%s", self._port)
            logger.error("串口链路断开：%s", self._port)
            logger.error("串口写入失败：port=%s line=%r", self._port, line)
            raise SerialLinkDown(f"串口写入失败：port={self._port} line={line!r}") from exc

    @staticmethod
    def _checked_key(key: str) -> str:
        """键名不得为空，也不得含协议分隔符，防止串口协议被污染。"""
        if not key:
            raise ValueError("键名不得为空")
        if any(ch in _FORBIDDEN_KEY_CHARS for ch in key):
            raise ValueError(f"键名含非法字符：{key!r}")
        return key

    @staticmethod
    def _clamp_pulse(duration_ms: int) -> int:
        if duration_ms < PULSE_MIN_MS or duration_ms > PULSE_MAX_MS:
            logger.warning("脉冲时长越界，已夹取：%dms -> [%d, %d]", duration_ms, PULSE_MIN_MS, PULSE_MAX_MS)
        return max(PULSE_MIN_MS, min(PULSE_MAX_MS, duration_ms))

    def _raw_key_down(self, key: str) -> None:
        self._write_line(f"D:{self._checked_key(key)}")

    def _raw_key_up(self, key: str) -> None:
        self._write_line(f"U:{self._checked_key(key)}")

    def _raw_pulse(self, key: str, duration_ms: int) -> None:
        safe_key = self._checked_key(key)
        self._write_line(f"P:{safe_key}:{self._clamp_pulse(int(duration_ms))}")

    def _raw_release_all(self) -> None:
        self._write_line("R")

    def _raw_heartbeat(self) -> None:
        self._write_line("H")
