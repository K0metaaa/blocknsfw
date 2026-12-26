import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message
from dotenv import load_dotenv
from nudenet import NudeDetector

load_dotenv()              # читает BOT_TOKEN из файла .env

DELETE_FROM = 0.70   # выше этого удаляем
REVIEW_FROM = 0.40   # выше этого просим админов проверить

BAD = {
    "FEMALE_BREAST_EXPOSED",
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
}

detector = NudeDetector()   # маленькая модель идёт вместе с библиотекой
lock = asyncio.Lock()       # по одному фото за раз, чтобы хватило памяти
dp = Dispatcher()


def nsfw_score(data: bytes) -> float:
    found = detector.detect(data)
    return max((d["score"] for d in found if d["class"] in BAD), default=0.0)


@dp.message(F.photo | F.document.mime_type.startswith("image/") | F.sticker)
async def check(message: Message, bot: Bot):
    if message.photo:
        file = message.photo[-1]
    elif message.document:
        file = message.document
    else:
        sticker = message.sticker
        animated = sticker.is_animated or sticker.is_video
        file = sticker.thumbnail if animated else sticker
    if file is None:
        return

    try:
        async with lock:
            data = (await bot.download(file)).getvalue()
            score = await asyncio.to_thread(nsfw_score, data)
        if score >= DELETE_FROM:
            await message.delete()
            await message.answer("Сообщение удалено: откровенное изображение.")
        elif score >= REVIEW_FROM:
            await message.reply("Админы, проверьте это изображение, пожалуйста.")
    except Exception:
        logging.exception("Не удалось проверить или удалить сообщение")


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(os.environ["BOT_TOKEN"])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
