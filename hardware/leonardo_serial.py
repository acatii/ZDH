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
    ) -> None:
        super().__init__()
        self._port = port
        self._is_down = False
        if serial_port is None:
            if serial is None:
                raise RuntimeError("未安装 pyserial，无法打开真实串口；可注入 serial_port 后使用")
            serial_port = serial.Serial(port=port, baudrate=baudrate, timeout=timeout)
        self._serial = serial_port

    @property
    def is_down(self) -> bool:
        """链路是否已断开（看门狗据此决定是否升级保护）。"""
        return self._is_down

    def close(self) -> None:
        """先全释放再关串口；链路已断时也要保证串口被关闭。"""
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

    def _write_line(self, line: str) -> None:
        if self._is_down:
            raise SerialLinkDown(f"串口链路已断开：{self._port}")
        try:
            self._serial.write((line + "\n").encode("ascii"))
            self._serial.flush()
        except Exception as exc:
            self._is_down = True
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
