"""玩家名字标签字形身份校验测试。"""

import numpy as np

from perception.nameplate_identity import NameplateIdentity

YELLOW_BGR = (0, 220, 240)
WHITE_BGR = (255, 255, 255)


def _glyph_plate() -> np.ndarray:
    """黄底 + 多段白色笔画（模拟玩家名字）。"""
    image = np.zeros((24, 60, 3), np.uint8)
    image[:] = YELLOW_BGR
    for index, x in enumerate((6, 12, 18, 24, 30, 36, 42, 48, 54)):
        height = 8 if index % 2 == 0 else 6
        image[8 : 8 + height, x : x + 3] = WHITE_BGR
    return image


def test_same_nameplate_is_accepted():
    template = _glyph_plate()
    identity = NameplateIdentity(template)

    assert identity.available is True
    result = identity.assess(template)
    assert result["accepted"] is True
    assert result["complete"] is True
    assert result["glyph_score"] >= 0.88
    assert min(result["block_scores"]) >= 0.80


def test_monster_name_like_plate_is_rejected():
    """同底色但字形结构完全不同（大白块）必须被拒绝，不能只靠底色相似。"""
    identity = NameplateIdentity(_glyph_plate())
    other = np.zeros((24, 60, 3), np.uint8)
    other[:] = YELLOW_BGR
    other[4:20, 8:52] = WHITE_BGR

    result = identity.assess(other)
    assert result["accepted"] is False
    assert result["reason"] in {"glyph_mismatch", "insufficient_ink"}


def test_plain_scenery_patch_is_rejected():
    """没有名字字形的普通场景块不得被当成玩家名字。"""
    identity = NameplateIdentity(_glyph_plate())
    scenery = np.full((24, 60, 3), 40, np.uint8)

    assert identity.accepts(scenery) is False


def test_template_without_glyphs_keeps_legacy_behaviour():
    """整角色/过大模板无法解析字形时保持旧行为，避免误伤既有配置。"""
    identity = NameplateIdentity(np.full((80, 120, 3), 90, np.uint8))

    assert identity.available is False
    result = identity.assess(np.full((80, 120, 3), 90, np.uint8))
    assert result["accepted"] is True
    assert result["reason"] == "legacy_no_glyph_template"


def test_wrong_patch_size_is_rejected():
    identity = NameplateIdentity(_glyph_plate())

    assert identity.accepts(np.zeros((10, 10, 3), np.uint8)) is False
