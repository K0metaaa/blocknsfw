import asyncio
import logging
import os
from datetime import timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.types import ChatPermissions, Message
from dotenv import load_dotenv
from nudenet import NudeDetector

import db

load_dotenv()              # читает BOT_TOKEN из файла .env

DELETE_FROM = 0.50   # выше этого удаляем
REVIEW_FROM = 0.30   # выше этого просим админов проверить

BAD = {
    "FEMALE_BREAST_EXPOSED",
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
}
MAX_WARNINGS = 3
MUTE_FOR = timedelta(hours=24)

detector = NudeDetector()   # маленькая модель идёт вместе с библиотекой
lock = asyncio.Lock()       # по одному фото за раз, чтобы хватило памяти
dp = Dispatcher()


def nsfw_score(data: bytes) -> float:
    found = detector.detect(data)
    return max((d["score"] for d in found if d["class"] in BAD), default=0.0)


async def warn(message: Message, bot: Bot, database, score: float):
    user = message.from_user
    # сообщения от имени канала или анонимного админа не считаем
    if message.sender_chat or user is None:
        await message.answer("Сообщение удалено: откровенное изображение.")
        return

    count = await db.add_violation(
        database, message.chat.id, user.id, score, MAX_WARNINGS)

    text = f"{user.full_name}, фото удалено. Предупреждение {count} из {MAX_WARNINGS}."
    if count >= MAX_WARNINGS:
        try:
            await bot.restrict_chat_member(
                message.chat.id,
                user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=MUTE_FOR,
            )
            text += " Писать нельзя 24 часа."
        except Exception:
            logging.exception("Не удалось ограничить участника")
    await message.answer(text)


@dp.message(F.photo | F.document.mime_type.startswith("image/") | F.sticker)
async def check(message: Message, bot: Bot, database):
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
            logging.info("score=%.2f", score)
        if score >= DELETE_FROM:
            await message.delete()
            await warn(message, bot, database, score)
        elif score >= REVIEW_FROM:
            await message.reply("Админы, проверьте это изображение, пожалуйста.")
    except Exception:
        logging.exception("Не удалось проверить или удалить сообщение")


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(os.environ["BOT_TOKEN"])
    database = await db.init()
    try:
        await dp.start_polling(bot, database=database)
    finally:
        await database.close()


if __name__ == "__main__":
    asyncio.run(main())
