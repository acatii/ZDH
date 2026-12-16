// Leonardo R3 HID 桥固件：ASCII 行协议 + 非阻塞脉冲队列 + 400ms 心跳看门狗
// 协议（每条以 \n 结尾）：
//   D:<key>        按下     U:<key>    松开
//   P:<key>:<ms>   定长脉冲  R          全释放
//   H              心跳保活
//   V              版本查询（回 V:<major>.<minor>.<patch>，协议向后兼容）
// 严禁使用 delay()：所有定时一律靠 millis() 时间戳推进，保证串口解析不阻塞。
// 旧版主机不认识 V: 回话，只会当成普通回话打印，因此保持向后兼容。

#include <Keyboard.h>
#include <Mouse.h>

// 固件版本：与主机 hardware/leonardo_serial.py 的 FIRMWARE_MIN_VERSION 对应。
// 升级协议或修复固件缺陷时递增；主机低于最低版本会告警或按策略阻断。
const char FW_VERSION[] = "1.1.0";

const unsigned long SERIAL_BAUD = 115200;
const unsigned long HOST_TIMEOUT_MS = 400;   // 主机静默超时：超过则自动全释放
const uint8_t MAX_PULSES = 8;                // 最多 8 个并行脉冲
const size_t LINE_MAX = 32;                  // 单行上限，防缓冲溢出
const unsigned long PULSE_MIN_MS = 10;
const unsigned long PULSE_MAX_MS = 1500;
const uint8_t ESTOP_PIN = 2;                 // 物理急停按钮：INPUT_PULLUP，低电平触发

struct Pulse {
  bool active;
  uint8_t code;
  unsigned long releaseAtMs;
};

Pulse pulses[MAX_PULSES];

unsigned long lastHostMsgMs = 0;
bool hostTimeoutLatched = false;
bool estopLatched = false;

char lineBuf[LINE_MAX];
size_t lineLen = 0;

// 键名 -> HID 键码；单个可见字符直接用其 ASCII 码
uint8_t resolveKey(const char *name) {
  size_t len = strlen(name);
  if (len == 1) {
    unsigned char c = (unsigned char)name[0];
    if (c >= 0x20 && c <= 0x7E) {
      return (uint8_t)c;
    }
    return 0;
  }
  if (strcmp(name, "left") == 0)  return KEY_LEFT_ARROW;
  if (strcmp(name, "right") == 0) return KEY_RIGHT_ARROW;
  if (strcmp(name, "up") == 0)    return KEY_UP_ARROW;
  if (strcmp(name, "down") == 0)  return KEY_DOWN_ARROW;
  if (strcmp(name, "space") == 0) return ' ';
  if (strcmp(name, "enter") == 0) return KEY_RETURN;
  if (strcmp(name, "esc") == 0)   return KEY_ESC;
  if (strcmp(name, "tab") == 0)   return KEY_TAB;
  if (strcmp(name, "shift") == 0) return KEY_LEFT_SHIFT;
  if (strcmp(name, "ctrl") == 0)  return KEY_LEFT_CTRL;
  if (strcmp(name, "alt") == 0)   return KEY_LEFT_ALT;
  return 0;  // 未知键名
}

void releaseEverything() {
  Keyboard.releaseAll();
  for (uint8_t i = 0; i < MAX_PULSES; i++) {
    pulses[i].active = false;
  }
  Mouse.release(MOUSE_LEFT);
  Mouse.release(MOUSE_RIGHT);
  Mouse.release(MOUSE_MIDDLE);
}

void handleDown(const char *name) {
  uint8_t code = resolveKey(name);
  if (code == 0) {
    Serial.println(F("E:key"));
    return;
  }
  Keyboard.press(code);
}

void handleUp(const char *name) {
  uint8_t code = resolveKey(name);
  if (code == 0) {
    Serial.println(F("E:key"));
    return;
  }
  Keyboard.release(code);
}

void startPulse(const char *name, unsigned long durationMs) {
  uint8_t code = resolveKey(name);
  if (code == 0) {
    Serial.println(F("E:key"));
    return;
  }
  if (durationMs < PULSE_MIN_MS) durationMs = PULSE_MIN_MS;
  if (durationMs > PULSE_MAX_MS) durationMs = PULSE_MAX_MS;

  unsigned long releaseAt = millis() + durationMs;
  int8_t freeIdx = -1;
  for (uint8_t i = 0; i < MAX_PULSES; i++) {
    if (pulses[i].active && pulses[i].code == code) {
      pulses[i].releaseAtMs = releaseAt;  // 同键脉冲续期，不重复占槽
      return;
    }
    if (!pulses[i].active && freeIdx < 0) {
      freeIdx = i;
    }
  }
  if (freeIdx < 0) {
    // 队列已满：不排队、不允许卡键，立即释放并报告
    Keyboard.release(code);
    Serial.println(F("E:pulse_full"));
    return;
  }
  Keyboard.press(code);
  pulses[freeIdx].active = true;
  pulses[freeIdx].code = code;
  pulses[freeIdx].releaseAtMs = releaseAt;
}

// 非阻塞脉冲到期处理：逐个检查时间戳，到期即松开
void servicePulses(unsigned long now) {
  for (uint8_t i = 0; i < MAX_PULSES; i++) {
    if (!pulses[i].active) continue;
    if ((long)(now - pulses[i].releaseAtMs) >= 0) {
      Keyboard.release(pulses[i].code);
      pulses[i].active = false;
    }
  }
}

// 版本上报：主机发 V（或开机握手）时回一行 V:<major>.<minor>.<patch>
void reportVersion() {
  Serial.print(F("V:"));
  Serial.println(F(FW_VERSION));
}

void handleLine(char *line) {
  if (line[0] == '\0') return;

  if (strcmp(line, "R") == 0) {
    releaseEverything();
    Serial.println(F("OK:R"));
    return;
  }
  if (strcmp(line, "H") == 0) {
    return;  // 心跳已在上层刷新 lastHostMsgMs
  }
  if (strcmp(line, "V") == 0) {
    reportVersion();
    return;
  }
  if (line[0] == 'D' && line[1] == ':') {
    handleDown(line + 2);
    return;
  }
  if (line[0] == 'U' && line[1] == ':') {
    handleUp(line + 2);
    return;
  }
  if (line[0] == 'P' && line[1] == ':') {
    char *keyName = line + 2;
    char *sep = strchr(keyName, ':');
    if (sep == NULL) {
      Serial.println(F("E:proto"));
      return;
    }
    *sep = '\0';
    unsigned long durationMs = strtoul(sep + 1, NULL, 10);
    startPulse(keyName, durationMs);
    return;
  }
  Serial.println(F("E:unknown"));
}

void setup() {
  Serial.begin(SERIAL_BAUD);
  pinMode(ESTOP_PIN, INPUT_PULLUP);  // 未接按钮时内部上拉，悬空不会误触发
  Keyboard.begin();
  Mouse.begin();
  for (uint8_t i = 0; i < MAX_PULSES; i++) {
    pulses[i].active = false;
    pulses[i].code = 0;
    pulses[i].releaseAtMs = 0;
  }
  lastHostMsgMs = millis();
}

void loop() {
  // 物理急停：低电平立即全松手并丢弃输入，引脚恢复高电平前拒绝新指令
  if (digitalRead(ESTOP_PIN) == LOW) {
    releaseEverything();
    if (!estopLatched) {
      estopLatched = true;
      Serial.println(F("E:physical_estop"));
    }
    while (Serial.available() > 0) {
      Serial.read();
    }
    lineLen = 0;
    return;
  }
  estopLatched = false;

  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      lineBuf[lineLen] = '\0';
      if (lineLen > 0) {
        lastHostMsgMs = millis();  // 任意有效指令都算主机存活
        handleLine(lineBuf);
      }
      lineLen = 0;
    } else if (c == '\r') {
      // 忽略 CRLF 中的 CR
    } else if (lineLen < LINE_MAX - 1) {
      lineBuf[lineLen++] = c;
    } else {
      lineLen = 0;  // 超长行直接丢弃并报告，绝不越界
      Serial.println(F("E:overflow"));
    }
  }

  unsigned long now = millis();
  servicePulses(now);

  // 心跳看门狗：主机超过 400ms 无消息则全释放，防止 Python 崩溃后卡键
  // 此处不打印任何调试信息：主机疑似已死时写串口可能阻塞，安全动作必须先完成
  if ((long)(now - lastHostMsgMs) > (long)HOST_TIMEOUT_MS) {
    if (!hostTimeoutLatched) {
      releaseEverything();
      hostTimeoutLatched = true;
    }
  } else {
    hostTimeoutLatched = false;
  }
}
