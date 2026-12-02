import asyncio
import json
import logging
import os
import random
import tempfile
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart
from aiogram.types import FSInputFile, Message
from aiohttp import web

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("reels-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
PORT = int(os.environ.get("PORT", "10000"))
MAX_DOWNLOAD = 20 * 1024 * 1024  # Bot API limit

variants = 1  # nechta variant qaytarish (/var 1-3)
lock = asyncio.Semaphore(1)  # bir vaqtda bitta video (server kuchsiz)

dp = Dispatcher()


async def run(*cmd: str) -> tuple[int, str, str]:
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await p.communicate()
    return p.returncode, out.decode(), err.decode()


async def probe(path: str) -> tuple[int, int, bool]:
    code, out, err = await run(
        "ffprobe", "-v", "error", "-print_format", "json", "-show_streams", path
    )
    if code != 0:
        raise RuntimeError(err[-300:])
    streams = json.loads(out)["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    has_audio = any(s["codec_type"] == "audio" for s in streams)
    return int(v["width"]), int(v["height"]), has_audio


async def uniqualize(src: str, dst: str) -> None:
    w, h, has_audio = await probe(src)

    # tasodifiy kichik o'zgarishlar
    crop = random.uniform(0.02, 0.04)
    cw = int(w * (1 - crop)) // 2 * 2
    ch = int(h * (1 - crop)) // 2 * 2
    x = random.randint(0, w - cw)
    y = random.randint(0, h - ch)
    ow, oh = w // 2 * 2, h // 2 * 2
    speed = random.uniform(1.01, 1.03)
    bright = random.uniform(-0.03, 0.03)
    contrast = random.uniform(1.02, 1.06)
    sat = random.uniform(1.02, 1.08)

    vf = (
        f"crop={cw}:{ch}:{x}:{y},scale={ow}:{oh},"
        f"eq=brightness={bright:.3f}:contrast={contrast:.3f}:saturation={sat:.3f},"
        f"noise=alls=2:allf=t,setpts=PTS/{speed:.4f}"
    )
    cmd = ["ffmpeg", "-y", "-i", src, "-vf", vf]
    if has_audio:
        vol = random.uniform(0.97, 1.03)
        cmd += ["-af", f"atempo={speed:.4f},volume={vol:.3f}", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(random.randint(21, 24)),
        "-pix_fmt", "yuv420p", "-threads", "2",
        "-map_metadata", "-1", "-movflags", "+faststart",
        "-metadata", f"comment={random.getrandbits(48):x}",
        dst,
    ]
    code, _, err = await run(*cmd)
    if code != 0:
        raise RuntimeError(err[-500:])


def is_owner(m: Message) -> bool:
    return m.from_user is not None and m.from_user.id == OWNER_ID


@dp.message(CommandStart())
async def start(m: Message):
    if not is_owner(m):
        return
    await m.answer(
        "Videoni yuboring (video yoki fayl ko'rinishida), men uni qayta ishlab fayl qilib qaytaraman.\n"
        "Variantlar soni: /var 1, /var 2 yoki /var 3"
    )


@dp.message(Command("var"))
async def set_var(m: Message):
    global variants
    if not is_owner(m):
        return
    parts = (m.text or "").split()
    if len(parts) == 2 and parts[1] in ("1", "2", "3"):
        variants = int(parts[1])
        await m.answer(f"Variantlar soni: {variants}")
    else:
        await m.answer("Misol: /var 2")


@dp.message(F.video | (F.document & F.document.mime_type.startswith("video/")))
async def on_video(m: Message):
    if not is_owner(m):
        return
    media = m.video or m.document
    if media.file_size and media.file_size > MAX_DOWNLOAD:
        await m.answer("Video 20 MB dan katta, Bot API yuklab ola olmaydi. Kichikroq video yuboring.")
        return

    status = await m.answer("Qabul qildim, ishlayapman...")
    async with lock:
        with tempfile.TemporaryDirectory() as tmp:
            src = str(Path(tmp) / "in.mp4")
            try:
                await m.bot.download(media, destination=src)
                for i in range(1, variants + 1):
                    dst = str(Path(tmp) / f"out_{i}.mp4")
                    await uniqualize(src, dst)
                    await m.answer_document(
                        FSInputFile(dst, filename=f"reel_{i}.mp4"),
                        caption=f"Variant {i}/{variants}",
                    )
                await status.delete()
            except Exception as e:  # noqa: BLE001
                log.exception("xato")
                await status.edit_text(f"Xato: {str(e)[-300:]}")


async def health(_):
    return web.Response(text="ok")


async def main():
    # Render web service port ochiq bo'lishini talab qiladi
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    bot = Bot(BOT_TOKEN, session=AiohttpSession(timeout=300))
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
