"""内置角色库内容（计划 13.1：八名默认辩手；8.4：两套玩法预设）。"""

from __future__ import annotations

# 八名默认辩手（计划 13.1）：两代音色标识见附录 A.4
DEFAULT_DEBATERS: list[dict] = [
    {
        "id": "debater-pro-1",
        "slot": "pro-1",
        "name": "沈知微",
        "style": "沉稳知性，立论先搭框架，爱打比方，语速不快但字字落地",
        "voices": {
            "3.0": "multi_female_zhixingnv_v3_uranus_bigtts",
            "2.0": "zh_female_zhixingnv_uranus_bigtts",
        },
        "materialId": "portrait-zheng1",
    },
    {
        "id": "debater-pro-2",
        "slot": "pro-2",
        "name": "陆云舟",
        "style": "冷静锋利，习惯顺着对方逻辑推到极端再反问",
        "voices": {
            "3.0": "multi_male_m191_v3_uranus_bigtts",
            "2.0": "zh_male_m191_uranus_bigtts",
        },
        "materialId": "portrait-zheng2",
    },
    {
        "id": "debater-pro-3",
        "slot": "pro-3",
        "name": "苏淑宁",
        "style": "温和，绵里藏针，擅长用生活化的反例拆解对方",
        "voices": {
            "3.0": "multi_female_wenroushunv_v3_uranus_bigtts",
            "2.0": "zh_female_wenroushunv_uranus_bigtts",
        },
        "materialId": "portrait-zheng3",
    },
    {
        "id": "debater-pro-4",
        "slot": "pro-4",
        "name": "顾君燮",
        "style": "儒雅大气，总结时引经据典、拔高立意",
        "voices": {
            "3.0": "multi_male_youyoujunzi_v3_uranus_bigtts",
            "2.0": "zh_male_youyoujunzi_uranus_bigtts",
        },
        "materialId": "portrait-zheng4",
    },
    {
        "id": "debater-con-1",
        "slot": "con-1",
        "name": "江暖",
        "style": "亲切明朗，擅长讲故事、举亲历的例子",
        "voices": {
            "3.0": "multi_female_kefunvsheng_v3_uranus_bigtts",
            "2.0": "zh_female_kefunvsheng_uranus_bigtts",
        },
        "materialId": "portrait-fan1",
    },
    {
        "id": "debater-con-2",
        "slot": "con-2",
        "name": "程阳",
        "style": "阳光张扬，语速快，攻势猛，爱引用数据",
        "voices": {
            "3.0": "multi_male_yangguangqingnian_v3_uranus_bigtts",
            "2.0": "zh_male_yangguangqingnian_uranus_bigtts",
        },
        "materialId": "portrait-fan2",
    },
    {
        "id": "debater-con-3",
        "slot": "con-3",
        "name": "唐小俏",
        "style": "俏皮机敏，擅长反问和抖包袱",
        "voices": {
            "3.0": "multi_female_qiaopinv_v3_uranus_bigtts",
            "2.0": "zh_female_qiaopinv_uranus_bigtts",
        },
        "materialId": "portrait-fan3",
    },
    {
        "id": "debater-con-4",
        "slot": "con-4",
        "name": "白逸辰",
        "style": "从容儒雅，收束全场，以情动人",
        "voices": {
            "3.0": "multi_male_ruyayichen_v3_uranus_bigtts",
            "2.0": "zh_male_ruyayichen_uranus_bigtts",
        },
        "materialId": "portrait-fan4",
    },
]

DEFAULT_TOPIC = "人工智能的发展更应该优先考虑效率提升还是风险控制"
DEFAULT_SCENE = "大学辩论礼堂的舞台，两张长桌相对，观众席虚化，暖色灯光"
DEFAULT_BACKGROUND_ID = "background-room"


def default_presets() -> list[dict]:
    """两套玩法预设（8.4）：规则包 + 阵容（默认辩手）+ 场景。"""
    from ..engine import builtin

    presets = []
    for key, label in (("standard", "标准赛制"), ("demo", "演示速战")):
        rules = builtin.builtin_package(key)
        presets.append(
            {
                "id": f"debate-4v4-{key}",
                "name": f"四对四辩论 · {label}",
                "intro": f"四对四辩论的{label}，默认辩题：{DEFAULT_TOPIC}",
                "topic": DEFAULT_TOPIC,
                "rulesPackage": rules.model_dump(by_alias=True),
                "cast": [{"slot": d["slot"], "characterId": d["id"]} for d in DEFAULT_DEBATERS],
                "scene": {"description": DEFAULT_SCENE, "backgroundId": DEFAULT_BACKGROUND_ID},
            }
        )
    return presets


def default_library() -> dict:
    """内置角色库全量（角色预设 + 玩法预设；素材元数据由素材模块提供）。"""
    return {
        "version": 1,
        "characters": [dict(d) for d in DEFAULT_DEBATERS],
        "presets": default_presets(),
    }
