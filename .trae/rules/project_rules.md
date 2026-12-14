# 项目开发铁律（严格遵守，禁止自由发挥）

1. 架构分层铁律：严格遵循 Capture -> Perception -> Arbiter -> Executor -> Hardware 单向数据流。
   - Perception 只产数据，严禁包含寻路、打怪或按键决策。
   - Arbiter 只读 WorldSnapshot 产出 ActionIntent，严禁读取原始图像或调用键鼠接口。
   - Executor 严禁绕过 InputBackend 直接发键鼠指令。
2. 契约不可侵犯：core/contracts.py 中的 dataclass 为唯一数据契约，严禁擅自增删字段或改名；所有跨层传递的数据必须为 frozen=True 只读对象。
3. 实时性铁律：
   - 采集与视觉槽位必须使用“容量为 1 的覆盖式最新槽位”，禁止使用先进先出 Queue 积压历史帧。
   - 主控循环与看门狗严禁使用超过 20ms 的阻塞式 time.sleep，长动作必须由状态机按时间戳推进。
4. 零静默失败：禁止写 `except Exception: pass` 或在定位失败时返回猜测坐标；必须显式标记失效并触发保护。
5. 每次只允许实现当前指令指定的单个文件/模块，未要求修改的文件严禁改动，且必须附带对应的单元测试或 Mock 验证脚本。
