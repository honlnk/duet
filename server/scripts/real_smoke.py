"""四类服务真调用冒烟（有密钥时运行，计划阶段 2 验收 4）。

用法（server/ 下，密钥取数据目录各默认连接）::

    uv run python scripts/real_smoke.py            # 全部
    uv run python scripts/real_smoke.py tts asr    # 只跑指定项

- tts：默认合成连接合成一句，断言 PCM 时长 > 0。
- asr：把合成的 PCM 重采样到 16kHz 后送默认识别连接，断言非空文本。
- image：默认生图连接生成一张透明底立绘，断言 PNG 且含透明像素（产物只写 /tmp）。

约定：只打印结论与字节数等非敏感信息，不打印密钥。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

if _data_dir := os.environ.get("DUET_DATA_DIR"):
    os.environ.setdefault("DATA_DIR", _data_dir)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from duet_langgraph.ai import asr as asr_client  # noqa: E402
from duet_langgraph.ai import image as image_client  # noqa: E402
from duet_langgraph.ai import tts as tts_client  # noqa: E402
from duet_langgraph.ai import voices as voices_mod  # noqa: E402
from duet_langgraph.store import image_ops  # noqa: E402
from duet_langgraph.store import providers as provider_store  # noqa: E402

SMOKE_TEXT = "对方辩友你好，这是一次真实链路的冒烟测试。"


def default_record(category: str) -> dict:
    listing = provider_store.list_connections(category)
    default_id = listing["defaults"].get(category, "")
    if not default_id:
        raise SystemExit(f"缺少「{category}」默认连接：请先在服务设置里配置并设为默认")
    record = provider_store.get_connection(default_id)
    if not record or not provider_store.connection_available(record):
        raise SystemExit(f"「{category}」默认连接配置不完整")
    return record


def pick_voice(generation: str) -> str:
    voices = voices_mod.list_voices(generation)["voices"]
    for v in voices:
        if "团子" in v.get("name", ""):
            return str(v["id"])
    return str(voices[0]["id"])


def resample_16k(pcm: bytes, src_rate: int = 24000) -> bytes:
    """线性插值重采样 16 位单声道 PCM（仅冒烟用；生产链路浏览器直接出 16kHz）。"""
    dst_rate = 16000
    n = len(pcm) // 2
    if n == 0:
        return pcm
    samples = [int.from_bytes(pcm[i * 2 : i * 2 + 2], "little", signed=True) for i in range(n)]
    out_n = round(n * dst_rate / src_rate)
    out = bytearray()
    for j in range(out_n):
        pos = j * src_rate / dst_rate
        i = int(pos)
        frac = pos - i
        a = samples[i]
        b = samples[min(i + 1, n - 1)]
        val = round(a + (b - a) * frac)
        val = max(-32768, min(32767, val))
        out += int(val).to_bytes(2, "little", signed=True)
    return bytes(out)


async def smoke_tts() -> bytes:
    record = default_record("tts")
    generation = record.get("generation", "3.0")
    voice = pick_voice(generation)
    pcm = await tts_client.synthesize(record, SMOKE_TEXT, voice, timeout_s=30)
    seconds = tts_client.pcm_duration_seconds(pcm)
    assert seconds > 0, "合成音频时长为 0"
    print(f"[tts] ok：generation={generation} voice={voice} {len(pcm)} 字节 ≈ {seconds:.2f}s")
    return pcm


async def smoke_asr(pcm_24k: bytes) -> None:
    record = default_record("asr")
    pcm_16k = resample_16k(pcm_24k)
    stream = await asr_client.AsrStream.connect(record)
    try:
        # 按 200ms 一包转发（320 字节/包 @16kHz16bit）
        step = 320 * 10  # 200ms = 16000*0.2*2 字节
        for i in range(0, len(pcm_16k), step):
            stream.send(pcm_16k[i : i + step])
            await asyncio.sleep(0.05)
        text = await stream.finish(timeout_s=30)
    finally:
        await stream.close()
    assert text.strip(), "识别结果为空"
    print(f"[asr] ok：识别文本「{text}」")


async def smoke_image() -> None:
    record = default_record("image")
    raw, meta = await image_client.generate(
        record,
        "知性沉稳的年轻女性辩手，齐肩深棕短发，深蓝色西装外套。扁平厚涂插画，微Q版约三头身，"
        "半身像，柔和描边，暖色系配色，纯透明背景，无文字",
        size="1024x1536",
        transparent=True,
    )
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", "产物不是 PNG"
    compressed = image_ops.fit_long_edge(raw, 768)
    assert image_ops.has_transparent_pixels(compressed), "产物没有透明像素"
    out = Path("/tmp/duet-smoke-portrait.png")
    out.write_bytes(compressed)
    print(f"[image] ok：模型 {meta.get('model')}，压缩后 {len(compressed)} 字节 → {out}")


async def main_async(targets: list[str]) -> int:
    pcm = None
    if "tts" in targets:
        pcm = await smoke_tts()
    if "asr" in targets:
        if pcm is None:
            pcm = await smoke_tts()
        await smoke_asr(pcm)
    if "image" in targets:
        await smoke_image()
    print("冒烟完成：", "、".join(targets))
    return 0


if __name__ == "__main__":
    wanted = sys.argv[1:] or ["tts", "asr", "image"]
    raise SystemExit(asyncio.run(main_async(wanted)))
