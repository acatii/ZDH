"""Leonardo R3 串口后端：把 InputCommand 翻译成固定精简 ASCII 协议。

协议（每条以 \\n 结尾）：
    D:<key>            按下
    U:<key>            松开
    P:<key>:<ms>       定长脉冲（10~1500ms，超界自动夹取）
    R                  全释放
    H                  心跳保活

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

_FORBIDDEN_KEY_CHARS = {":", "\n", "\r", " ", "\t"}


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
    ) -> None:
        super().__init__()
        if max_reconnect_attempts < 0:
            raise ValueError(f"最大重连次数不得为负：{max_reconnect_attempts}")
        if reconnect_interval_sec < 0:
            raise ValueError(f"重连间隔不得为负：{reconnect_interval_sec}")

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
            if line.startswith("E:"):
                logger.warning("控制板回报异常：%s", line)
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
