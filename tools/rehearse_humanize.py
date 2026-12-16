"""离线加速预演：用固定虚拟步长跑「采集→裁决→执行」纯逻辑闭环并出指标。

用法（一键重跑，结果可复现）：
    python tools/rehearse_humanize.py --hours 8
    python tools/rehearse_humanize.py --hours 8 --seed 20240101 --out /tmp/zdh_rehearsal
    python tools/rehearse_humanize.py --hours 0.2 --json      # 快速冒烟

重要声明：
- 本脚本是 **离线仿真**，不读游戏画面、不连串口、不发任何真实键鼠；
- 输出里的 fps / step_ms / 日志体积等全部是「离线等效值」，不能替代 Windows
  实机数据；实机必须另跑一次并单独记录；
- 世界模型是简化的合成怪物与匀速走位，只用于回归「休息/打断/走神/误急停」等
  决策行为，不代表真实怪物 AI 与地图布局。
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

# 允许按文档直接 `python tools/rehearse_humanize.py` 运行
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbiter.arbiter import Arbiter, ArbiterContext  # noqa: E402
from arbiter.state import FatigueMode  # noqa: E402
from config.bot_config import BotConfig  # noqa: E402
from config.skill_profile import load_job_profile  # noqa: E402
from core.contracts import DetectionBox, WorldSnapshot  # noqa: E402
from core.random_source import RandomSource  # noqa: E402
from executor.executor import Executor  # noqa: E402
from runtime.blackbox import BlackboxRecorder  # noqa: E402
from spatial.memory import MapExperienceMemory  # noqa: E402
from spatial.topology import MapTopology  # noqa: E402

DT = 0.02
DEFAULT_HOURS = 8.0
DEFAULT_SEED = 20240101
DEFAULT_MAP = "maps/default_map.json"
DEFAULT_SKILLS = "config/skills/warrior.json"

WAVE_INTERVAL_SEC = 14.0
WAVE_SIZE = 2
MONSTER_SPEED = 25.0
MONSTER_ATTACK_RANGE = 35.0
HP_DRAIN_PER_SEC = 0.05
POTION_HEAL = 0.35
PLAYER_SPEED = 80.0
ATTACK_REACH = 160.0
BLACKBOX_DUMP_EVERY_SEC = 1800.0
STATS_LOG_EVERY_SEC = 60.0
PLAYER_BOX = DetectionBox("player", 100, 100, 120, 140, 0.95, "sim")
ANCHOR = (110.0, 120.0)

logger = logging.getLogger("rehearsal")


@dataclass
class _Monster:
    x: float
    y: float


@dataclass
class _World:
    """极简合成世界：玩家沿平台左右走，怪物按波次刷新并靠近。"""

    node_x_min: float
    node_x_max: float
    node_y: float
    seed: int
    x: float
    hp: float = 1.0
    mp: float = 1.0
    vx: float = 0.0
    monsters: list[_Monster] = field(default_factory=list)
    kills: int = 0
    wave_timer: float = WAVE_INTERVAL_SEC
    damage_events: int = 0
    _rng: random.Random = field(init=False)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def advance(self, dt: float, intent_type: str, target_x: float | None) -> None:
        previous_x = self.x
        if intent_type in ("navigate", "reposition", "rest") and target_x is not None:
            delta = target_x - self.x
            step = max(-PLAYER_SPEED * dt, min(PLAYER_SPEED * dt, delta))
            if abs(delta) > 1.0:
                self.x += step
        self.x = min(self.node_x_max, max(self.node_x_min, self.x))
        self.vx = (self.x - previous_x) / dt if dt > 0 else 0.0

        for monster in self.monsters:
            distance = monster.x - self.x
            if abs(distance) > MONSTER_ATTACK_RANGE:
                monster.x -= max(-MONSTER_SPEED * dt, min(MONSTER_SPEED * dt, distance))
            else:
                before = self.hp
                self.hp = max(0.0, self.hp - HP_DRAIN_PER_SEC * dt)
                if self.hp < before:
                    self.damage_events += 1

        self.wave_timer -= dt
        if self.wave_timer <= 0.0:
            self.wave_timer += WAVE_INTERVAL_SEC
            for _ in range(WAVE_SIZE):
                offset = self._rng.uniform(70.0, 210.0) * self._rng.choice((-1.0, 1.0))
                spawn_x = min(self.node_x_max, max(self.node_x_min, self.x + offset))
                self.monsters.append(_Monster(spawn_x, self.node_y))

    def resolve_intent(self, intent_type: str, target_id: str | None) -> None:
        if intent_type == "potion":
            self.hp = min(1.0, self.hp + POTION_HEAL)
            return
        if intent_type != "attack":
            return
        if not self.monsters:
            return
        nearest = min(self.monsters, key=lambda item: abs(item.x - self.x))
        if abs(nearest.x - self.x) <= ATTACK_REACH:
            self.monsters.remove(nearest)
            self.kills += 1

    def snapshot(self, now: float) -> WorldSnapshot:
        targets: list[DetectionBox] = [PLAYER_BOX]
        for monster in self.monsters:
            offset_x = monster.x - self.x
            offset_y = monster.y - self.node_y
            box_x = ANCHOR[0] + offset_x
            box_y = ANCHOR[1] - offset_y
            targets.append(
                DetectionBox(
                    "monster",
                    int(box_x - 8),
                    int(box_y - 10),
                    int(box_x + 8),
                    int(box_y + 10),
                    0.8,
                    "sim",
                )
            )
        return WorldSnapshot(
            frame_seq=int(now / DT),
            captured_at=now,
            map_id="sim",
            world_x=self.x,
            world_y=self.node_y,
            vx=self.vx,
            vy=0.0,
            loc_source="sim",
            is_blind=False,
            blind_duration=0.0,
            hp_ratio=self.hp,
            mp_ratio=self.mp,
            targets=tuple(targets),
            player_box=PLAYER_BOX,
            lie_detect_triggered=False,
            frame_stale=False,
        )


def _percentile(samples: list[float], ratio: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return ordered[index]


def run_rehearsal(
    hours: float = DEFAULT_HOURS,
    seed: int = DEFAULT_SEED,
    out_dir: str | Path | None = None,
    map_path: str | Path = DEFAULT_MAP,
    skills_path: str | Path = DEFAULT_SKILLS,
    log_level: int = logging.INFO,
) -> dict[str, float | int | str]:
    """跑一次离线等效预演，返回指标字典（同时把日志/黑匣子写到 out_dir）。"""
    if hours <= 0:
        raise ValueError(f"预演时长必须为正：{hours}")
    total_steps = max(1, int(round(float(hours) * 3600.0 / DT)))
    output = Path(out_dir) if out_dir is not None else Path(
        tempfile.mkdtemp(prefix="zdh_rehearsal_")
    )
    output.mkdir(parents=True, exist_ok=True)
    blackbox_dir = output / "blackbox"
    log_path = output / "rehearsal.log"

    topology = MapTopology.from_json_file(str(map_path))
    skills, _statuses = load_job_profile(skills_path)
    spawn = next((node for node in topology.nodes if node.spawn), topology.nodes[0])

    config = BotConfig.standard("sim", skills)
    context = ArbiterContext(
        topology=topology,
        skills=skills,
        config=config,
        memory=MapExperienceMemory(),
        pixel_scale_x=1.0,
        pixel_scale_y=1.0,
    )
    arbiter = Arbiter(random_source=RandomSource(seed=seed))
    arbiter.bind(context)
    executor = Executor(skills, config, obs_lag_sec=0.0, rng=random.Random(seed))
    blackbox = BlackboxRecorder(window_sec=60.0, max_records=3600, dump_queue_max=4)
    world = _World(
        node_x_min=spawn.x_min,
        node_x_max=spawn.x_max,
        node_y=spawn.y,
        seed=seed,
        x=(spawn.x_min + spawn.x_max) / 2.0,
    )

    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.setLevel(log_level)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(min(old_level, log_level) if old_level else log_level)

    rest_steps = 0
    false_estop = 0
    potions = 0
    attacks = 0
    step_ms_samples: list[float] = []
    energy_sum = 0.0
    next_dump_at = BLACKBOX_DUMP_EVERY_SEC
    next_stats_at = STATS_LOG_EVERY_SEC
    blackbox_bytes = 0
    started = time.perf_counter()

    try:
        for step in range(total_steps):
            now = step * DT
            snapshot = world.snapshot(now)
            step_started = time.perf_counter()
            intent = arbiter.decide(snapshot, now=now)
            cmd = executor.step(intent, snapshot, now=now)
            step_ms_samples.append((time.perf_counter() - step_started) * 1000.0)
            blackbox.record(snapshot, intent, cmd, step_ms=step_ms_samples[-1])

            if intent.intent_type == "emergency_stop":
                false_estop += 1
            if intent.intent_type == "potion":
                potions += 1
            if intent.intent_type == "attack":
                attacks += 1
            if arbiter.state.mode is FatigueMode.RESTING:
                rest_steps += 1
            energy_sum += arbiter.state.energy

            world.resolve_intent(intent.intent_type, intent.target_id)
            world.advance(DT, intent.intent_type, intent.target_x)

            if now >= next_dump_at:
                next_dump_at += BLACKBOX_DUMP_EVERY_SEC
                path = blackbox.dump_to_file(blackbox_dir, "rehearsal")
                blackbox_bytes += path.stat().st_size

            if now >= next_stats_at:
                next_stats_at += STATS_LOG_EVERY_SEC
                elapsed_ratio = rest_steps / max(1, step + 1)
                logger.info(
                    "t=%6.0fs 精力=%.2f 休息占比=%.1f%% 打断=%d 误急停=%d 击杀=%d",
                    now,
                    arbiter.state.energy,
                    elapsed_ratio * 100.0,
                    arbiter.state.rest_interrupts,
                    false_estop,
                    world.kills,
                )
    finally:
        root.removeHandler(handler)
        handler.close()
        root.setLevel(old_level)

    wall_sec = max(1e-9, time.perf_counter() - started)
    virtual_sec = total_steps * DT
    if not blackbox_bytes and blackbox_dir.exists():
        blackbox_bytes = sum(path.stat().st_size for path in blackbox_dir.glob("*.jsonl"))

    state = arbiter.state
    result: dict[str, float | int | str] = {
        "mode": "offline-simulated",
        "map": str(map_path),
        "skills": str(skills_path),
        "seed": int(seed),
        "sim_hours": round(virtual_sec / 3600.0, 4),
        "steps": total_steps,
        "virtual_seconds": round(virtual_sec, 3),
        "wall_seconds": round(wall_sec, 3),
        "speed_x": round(virtual_sec / wall_sec, 1),
        "fps": round(total_steps / wall_sec, 1),
        "step_ms_p95": round(_percentile(step_ms_samples, 0.95), 4),
        "rest_ratio": round(rest_steps / total_steps, 4),
        "rest_interrupts": state.rest_interrupts,
        "rest_completions": state.rest_completions,
        "rest_episodes": state.rest_interrupts + state.rest_completions,
        "false_estop": false_estop,
        "idle_pauses": state.idle_pauses,
        "energy_gap_total": round(state.energy_gap_total, 4),
        "final_energy": round(state.energy, 4),
        "mean_energy": round(energy_sum / total_steps, 4),
        "attacks": attacks,
        "potions": potions,
        "kills": world.kills,
        "damage_events": world.damage_events,
        "log_bytes": log_path.stat().st_size if log_path.exists() else 0,
        "blackbox_bytes": blackbox_bytes,
        "out_dir": str(output),
        "note": "离线仿真结果，不代表 Windows 实机表现；fps/step_ms/体积须实机复核",
    }

    (output / "summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info("离线预演完成：%s", result)
    return result


def _print_summary(result: dict[str, float | int | str]) -> None:
    print("=== ZDH 离线拟人化预演（非实机数据） ===")
    print(f"等效时长：{result['sim_hours']}h  步数：{result['steps']}  seed={result['seed']}")
    print(f"加速倍率：{result['speed_x']}x   fps={result['fps']}   step_ms_p95={result['step_ms_p95']}")
    print(
        f"休息占比：{float(result['rest_ratio']) * 100:.1f}%   "
        f"打断 {result['rest_interrupts']} 次 / 完整休息 {result['rest_completions']} 次"
    )
    print(
        f"误急停：{result['false_estop']} 次   走神停顿：{result['idle_pauses']} 次   "
        f"energy gap 累计：{result['energy_gap_total']}"
    )
    print(
        f"日志：{int(result['log_bytes']) / 1024:.1f} KiB   "
        f"黑匣子：{int(result['blackbox_bytes']) / 1024:.1f} KiB"
    )
    print(f"输出目录：{result['out_dir']}")
    print("以上均为离线仿真值；实机 fps/step_ms/体积/休息占比必须在 Windows 上另测。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ZDH 拟人化离线加速预演（100x 时间步进）")
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS, help="等效时长（小时）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="随机种子（同种子可复现）")
    parser.add_argument("--out", default=None, help="输出目录（日志/黑匣子/summary.json）")
    parser.add_argument("--map", default=DEFAULT_MAP, help="地图 JSON")
    parser.add_argument("--skills", default=DEFAULT_SKILLS, help="职业档案 JSON")
    parser.add_argument("--json", action="store_true", help="只打印 JSON，便于脚本消费")
    args = parser.parse_args(argv)

    try:
        result = run_rehearsal(
            hours=args.hours,
            seed=args.seed,
            out_dir=args.out,
            map_path=args.map,
            skills_path=args.skills,
        )
    except (ValueError, OSError) as exc:
        print(f"[ERROR] 预演失败：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
