import asyncio
import json
import logging
import os
import random
import tempfile
from datetime import date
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

DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "5"))  # har bir foydalanuvchiga kuniga (egasi uchun cheksiz)
MAX_QUEUE = int(os.environ.get("MAX_QUEUE", "10"))  # navbatda eng ko'pi bilan nechta video

user_variants: dict[int, int] = {}  # foydalanuvchi -> variantlar soni (1-3)
usage: dict[int, tuple[str, int]] = {}  # foydalanuvchi -> (sana, ishlatilgan soni)
busy: set[int] = set()  # hozir videosi ishlanayotgan foydalanuvchilar
waiting = 0  # navbatdagilar soni
stats = {"videos": 0, "users": set()}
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


def used_today(uid: int) -> int:
    today = date.today().isoformat()
    d, n = usage.get(uid, (today, 0))
    return n if d == today else 0


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "Salom! Reels videoni yuboring (video yoki fayl ko'rinishida), men uni qayta ishlab "
        "fayl qilib qaytaraman.\n\n"
        "Variantlar soni: /var 1, /var 2 yoki /var 3\n"
        f"Kunlik limit: {DAILY_LIMIT} ta video\n"
        "Video 20 MB gacha bo'lsin. Ishlash bir necha daqiqa olishi mumkin."
    )


@dp.message(Command("var"))
async def set_var(m: Message):
    parts = (m.text or "").split()
    if len(parts) == 2 and parts[1] in ("1", "2", "3"):
        user_variants[m.from_user.id] = int(parts[1])
        await m.answer(f"Variantlar soni: {parts[1]}")
    else:
        await m.answer("Misol: /var 2")


@dp.message(Command("stats"))
async def show_stats(m: Message):
    if not is_owner(m):
        return
    await m.answer(
        f"Ishlangan: {stats['videos']} ta\nFoydalanuvchilar: {len(stats['users'])} ta\n"
        f"Navbatda: {waiting}"
    )


@dp.message(F.video | (F.document & F.document.mime_type.startswith("video/")))
async def on_video(m: Message):
    global waiting
    uid = m.from_user.id
    owner = is_owner(m)
    media = m.video or m.document

    if media.file_size and media.file_size > MAX_DOWNLOAD:
        await m.answer("Video 20 MB dan katta, kichikroq video yuboring.")
        return
    if uid in busy:
        await m.answer("Oldingi videongiz hali ishlanyapti, tugashini kuting.")
        return

    n = user_variants.get(uid, 1)
    if not owner and used_today(uid) + n > DAILY_LIMIT:
        await m.answer(
            f"Bugungi limit tugadi ({DAILY_LIMIT} ta). Ertaga yana urinib ko'ring "
            "yoki /var 1 qilib variantlarni kamaytiring."
        )
        return
    if waiting >= MAX_QUEUE:
        await m.answer("Hozir navbat to'la, birozdan keyin urinib ko'ring.")
        return

    busy.add(uid)
    waiting += 1
    status = await m.answer(f"Navbatga qo'shildi (oldingizda: {waiting - 1} ta)...")
    try:
        async with lock:
            await status.edit_text("Ishlayapman, bir necha daqiqa kuting...")
            with tempfile.TemporaryDirectory() as tmp:
                src = str(Path(tmp) / "in.mp4")
                await m.bot.download(media, destination=src)
                for i in range(1, n + 1):
                    dst = str(Path(tmp) / f"out_{i}.mp4")
                    await uniqualize(src, dst)
                    await m.answer_document(
                        FSInputFile(dst, filename=f"reel_{i}.mp4"),
                        caption=f"Variant {i}/{n}",
                    )
        if not owner:
            today = date.today().isoformat()
            usage[uid] = (today, used_today(uid) + n)
        stats["videos"] += 1
        stats["users"].add(uid)
        await status.delete()
    except Exception as e:  # noqa: BLE001
        log.exception("xato")
        await status.edit_text(f"Xato chiqdi, qayta urinib ko'ring. ({str(e)[-150:]})")
    finally:
        waiting -= 1
        busy.discard(uid)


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
