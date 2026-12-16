// Leonardo R3 HID 桥固件：ASCII 行协议 + 非阻塞脉冲队列 + 400ms 心跳看门狗
// 协议（每条以 \n 结尾）：
//   D:<key>        按下     U:<key>    松开
//   P:<key>:<ms>   定长脉冲  R          全释放
//   H              心跳保活
//   V              版本查询（回 V:<major>.<minor>.<patch>，协议向后兼容）
// 严禁使用 delay()：所有定时一律靠 millis() 时间戳推进，保证串口解析不阻塞。
// 旧版主机不认识 V: 回话，只会当成普通回话打印，因此保持向后兼容。

// 键名支持：单字符（ASCII）、常用键名（方向键/修饰键/编辑键/F1~F12/小键盘）
//          以及 #HH（任意标准 HID usage 码，例如 #4A=Home、#E0=左 Ctrl）

#include <Keyboard.h>
#include <Mouse.h>

// 固件版本：与主机 hardware/leonardo_serial.py 的 FIRMWARE_MIN_VERSION 对应。
// 升级协议或修复固件缺陷时递增；主机低于最低版本会告警或按策略阻断。
// 1.2.0：键名表扩充到全键盘，并新增 #HH 原始 HID 码写法。
// 1.2.1：物理急停加 30ms 去抖，滤掉上电/插拔/手碰引脚造成的瞬时误报。
const char FW_VERSION[] = "1.2.1";

const unsigned long SERIAL_BAUD = 115200;
const unsigned long HOST_TIMEOUT_MS = 400;   // 主机静默超时：超过则自动全释放
const uint8_t MAX_PULSES = 8;                // 最多 8 个并行脉冲
const size_t LINE_MAX = 32;                  // 单行上限，防缓冲溢出
const unsigned long PULSE_MIN_MS = 10;
const unsigned long PULSE_MAX_MS = 1500;
const uint8_t ESTOP_PIN = 2;                 // 物理急停按钮：INPUT_PULLUP，低电平触发
// 去抖窗口：D2 必须连续低电平这么久才判定为急停。30ms 远小于验收要求的 100ms 响应，
// 但足以滤掉上电瞬间、插拔 USB、手碰引脚产生的单一抖动读数。
const unsigned long ESTOP_DEBOUNCE_MS = 30;

struct Pulse {
  bool active;
  uint8_t code;
  unsigned long releaseAtMs;
};

Pulse pulses[MAX_PULSES];

unsigned long lastHostMsgMs = 0;
bool hostTimeoutLatched = false;
bool estopLatched = false;
bool estopLowSeen = false;              // 去抖用：是否已看到低电平起点
unsigned long estopLowSinceMs = 0;      // 去抖用：低电平起始时间戳

char lineBuf[LINE_MAX];
size_t lineLen = 0;

// 键名 -> HID 键码。三种写法都支持：
//   1) 单个可见字符：直接用 ASCII 码（a-z/0-9/符号，Shift 组合由 Keyboard 库自动处理）
//   2) 下表的常用键名：方向键、修饰键、编辑键、F1~F12、小键盘
//   3) #HH：标准 HID usage 码（十六进制两位），表里没列出的键也能用，例如
//      #4A=Home  #3A=F1  #59=小键盘 1  #E0=左 Ctrl
uint8_t resolveKey(const char *name) {
  size_t len = strlen(name);

  if (len >= 3 && len <= 4 && name[0] == '#') {
    char *end = NULL;
    long usage = strtol(name + 1, &end, 16);
    if (end == NULL || *end != '\0') return 0;
    if (usage >= 0xE0 && usage <= 0xE7) {
      return (uint8_t)(0x80 + (usage - 0xE0));  // 修饰键：Keyboard 库用 0x80~0x87 表示
    }
    if (usage >= 0x04 && usage <= 0x77) {
      return (uint8_t)(136 + usage);            // 普通键：Keyboard 库用 code-136 作 HID usage
    }
    return 0;
  }

  if (len == 1) {
    unsigned char c = (unsigned char)name[0];
    if (c >= 0x20 && c <= 0x7E) {
      return (uint8_t)c;
    }
    return 0;
  }

  // 方向键
  if (strcmp(name, "left") == 0)  return KEY_LEFT_ARROW;
  if (strcmp(name, "right") == 0) return KEY_RIGHT_ARROW;
  if (strcmp(name, "up") == 0)    return KEY_UP_ARROW;
  if (strcmp(name, "down") == 0)  return KEY_DOWN_ARROW;
  // 基础键
  if (strcmp(name, "space") == 0) return ' ';
  if (strcmp(name, "enter") == 0) return KEY_RETURN;
  if (strcmp(name, "esc") == 0)   return KEY_ESC;
  if (strcmp(name, "tab") == 0)   return KEY_TAB;
  if (strcmp(name, "backspace") == 0) return KEY_BACKSPACE;
  if (strcmp(name, "capslock") == 0)  return KEY_CAPS_LOCK;
  if (strcmp(name, "menu") == 0)      return KEY_MENU;
  // 修饰键（左/右可分别指定）
  if (strcmp(name, "shift") == 0)      return KEY_LEFT_SHIFT;
  if (strcmp(name, "ctrl") == 0)       return KEY_LEFT_CTRL;
  if (strcmp(name, "alt") == 0)        return KEY_LEFT_ALT;
  if (strcmp(name, "win") == 0)        return KEY_LEFT_GUI;
  if (strcmp(name, "lshift") == 0)     return KEY_LEFT_SHIFT;
  if (strcmp(name, "rshift") == 0)     return KEY_RIGHT_SHIFT;
  if (strcmp(name, "lctrl") == 0)      return KEY_LEFT_CTRL;
  if (strcmp(name, "rctrl") == 0)      return KEY_RIGHT_CTRL;
  if (strcmp(name, "lalt") == 0)       return KEY_LEFT_ALT;
  if (strcmp(name, "ralt") == 0)       return KEY_RIGHT_ALT;
  if (strcmp(name, "lwin") == 0)       return KEY_LEFT_GUI;
  if (strcmp(name, "rwin") == 0)       return KEY_RIGHT_GUI;
  // 编辑键
  if (strcmp(name, "insert") == 0)    return KEY_INSERT;
  if (strcmp(name, "delete") == 0)    return KEY_DELETE;
  if (strcmp(name, "home") == 0)      return KEY_HOME;
  if (strcmp(name, "end") == 0)       return KEY_END;
  if (strcmp(name, "pageup") == 0)    return KEY_PAGE_UP;
  if (strcmp(name, "pagedown") == 0)  return KEY_PAGE_DOWN;
  if (strcmp(name, "printscreen") == 0) return KEY_PRINT_SCREEN;
  if (strcmp(name, "scrolllock") == 0)  return KEY_SCROLL_LOCK;
  if (strcmp(name, "pause") == 0)       return KEY_PAUSE;
  // 功能键
  if (strcmp(name, "f1") == 0)  return KEY_F1;
  if (strcmp(name, "f2") == 0)  return KEY_F2;
  if (strcmp(name, "f3") == 0)  return KEY_F3;
  if (strcmp(name, "f4") == 0)  return KEY_F4;
  if (strcmp(name, "f5") == 0)  return KEY_F5;
  if (strcmp(name, "f6") == 0)  return KEY_F6;
  if (strcmp(name, "f7") == 0)  return KEY_F7;
  if (strcmp(name, "f8") == 0)  return KEY_F8;
  if (strcmp(name, "f9") == 0)  return KEY_F9;
  if (strcmp(name, "f10") == 0) return KEY_F10;
  if (strcmp(name, "f11") == 0) return KEY_F11;
  if (strcmp(name, "f12") == 0) return KEY_F12;
  // 小键盘
  if (strcmp(name, "numlock") == 0)    return KEY_NUM_LOCK;
  if (strcmp(name, "kp0") == 0) return KEY_KP_0;
  if (strcmp(name, "kp1") == 0) return KEY_KP_1;
  if (strcmp(name, "kp2") == 0) return KEY_KP_2;
  if (strcmp(name, "kp3") == 0) return KEY_KP_3;
  if (strcmp(name, "kp4") == 0) return KEY_KP_4;
  if (strcmp(name, "kp5") == 0) return KEY_KP_5;
  if (strcmp(name, "kp6") == 0) return KEY_KP_6;
  if (strcmp(name, "kp7") == 0) return KEY_KP_7;
  if (strcmp(name, "kp8") == 0) return KEY_KP_8;
  if (strcmp(name, "kp9") == 0) return KEY_KP_9;
  if (strcmp(name, "kpdot") == 0)      return KEY_KP_DOT;
  if (strcmp(name, "kpenter") == 0)    return KEY_KP_ENTER;
  if (strcmp(name, "kpplus") == 0)     return KEY_KP_PLUS;
  if (strcmp(name, "kpminus") == 0)    return KEY_KP_MINUS;
  if (strcmp(name, "kpmultiply") == 0) return KEY_KP_ASTERISK;
  if (strcmp(name, "kpdivide") == 0)   return KEY_KP_SLASH;
  // 游戏逻辑别名：跳跃（游戏内默认绑定 Alt，改绑请改这一行）
  if (strcmp(name, "jump") == 0)  return KEY_LEFT_ALT;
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
  Serial.println(FW_VERSION);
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
  unsigned long now = millis();

  // 物理急停：D2 连续低电平超过 ESTOP_DEBOUNCE_MS 才判定，避免上电/插拔抖动误触发。
  // 判定成立后立即全松手并丢弃输入，引脚恢复高电平前拒绝新指令。
  if (digitalRead(ESTOP_PIN) == LOW) {
    if (!estopLowSeen) {
      estopLowSeen = true;
      estopLowSinceMs = now;
    }
    if ((long)(now - estopLowSinceMs) >= (long)ESTOP_DEBOUNCE_MS) {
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
  } else {
    estopLowSeen = false;
    estopLatched = false;
  }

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
