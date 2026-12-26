import asyncio
import logging
import os
import tempfile
from datetime import timedelta

import cv2
import numpy as np
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, CallbackQuery, ChatPermissions,
                           InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)
from dotenv import load_dotenv
from nudenet import NudeDetector

import db
from art import r18_score

load_dotenv()              # читает BOT_TOKEN из файла .env

DELETE_FROM = 0.50   # выше этого удаляем
REVIEW_FROM = 0.30   # выше этого просим админов проверить

# для этих типов удаляем только от своего порога, иначе зовём админов
STRICT = {}          # пример: {"BUTTOCKS_EXPOSED": 0.65}

BAD = {
    "FEMALE_BREAST_EXPOSED",
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
}
MAX_WARNINGS = 3
ART_DELETE = 0.85    # рисунки: от этого удаляем
ART_REVIEW = 0.50    # от этого спрашиваем админа
MAX_BYTES = 20 * 1024 * 1024   # больше бот скачать не может
MAX_SECONDS = 120              # длиннее не проверяем по кадрам
ADMIN_ID = int(os.environ["ADMIN_ID"])   # кому слать сомнительное
pending = {}          # сообщения, ждущие решения (до перезапуска)
GIF_FRAMES = 12      # сколько кадров гифки проверять
MUTE_FOR = timedelta(hours=24)

detector = NudeDetector()   # маленькая модель идёт вместе с библиотекой
lock = asyncio.Lock()       # по одному фото за раз, чтобы хватило памяти
dp = Dispatcher()


def nsfw_score(data) -> float:
    found = detector.detect(data)
    for d in found:
        if d["class"] in BAD:
            logging.info("class=%s score=%.2f", d["class"], d["score"])
    best = 0.0
    for d in found:
        if d["class"] not in BAD:
            continue
        score = d["score"]
        if score < STRICT.get(d["class"], 0):
            score = min(score, DELETE_FROM - 0.01)
        best = max(best, score)

    if best < DELETE_FROM:            # вторая модель: рисунки и аниме
        art = r18_score(data)
        logging.info("art_r18=%.2f", art)
        if art >= ART_DELETE:
            best = DELETE_FROM
        elif art >= ART_REVIEW:
            best = max(best, REVIEW_FROM)
    return best


def gif_score(data: bytes) -> float:
    """Проверяет несколько кадров гифки, возвращает самую высокую оценку."""
    with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
        tmp.write(data)
        tmp.flush()
        video = cv2.VideoCapture(tmp.name)
        total = int(video.get(cv2.CAP_PROP_FRAME_COUNT))
        step = max(total // GIF_FRAMES, 1) if total > 0 else 8
        best, checked, index = 0.0, 0, 0
        while checked < GIF_FRAMES:
            ok, frame = video.read()
            if not ok:
                break
            if index % step == 0:
                best = max(best, nsfw_score(frame))
                checked += 1
                if best >= DELETE_FROM:
                    break
            index += 1
        video.release()
    if checked == 0:
        raise ValueError("не удалось прочитать кадры гифки")
    return best


UNITS = {"m": "minutes", "h": "hours", "d": "days"}


async def is_admin(message: Message, bot: Bot) -> bool:
    if message.sender_chat:                      # анонимный админ
        return message.sender_chat.id == message.chat.id
    member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in ("creator", "administrator")


def parse_target(message: Message, command: CommandObject):
    """Возвращает (user_id, остальные аргументы). ID берём из текста или ответа."""
    args = (command.args or "").split()
    if args and args[0].isdigit():
        return int(args[0]), args[1:]
    reply = message.reply_to_message
    if reply and reply.from_user and not reply.sender_chat:
        return reply.from_user.id, args
    return None, args


def parse_duration(args) -> timedelta:
    """30m, 2h, 7d. Без аргумента берётся MUTE_FOR."""
    if not args:
        return MUTE_FOR
    number, unit = args[0][:-1], args[0][-1].lower()
    if unit not in UNITS or not number.isdigit() or not 0 < int(number):
        raise ValueError
    duration = timedelta(**{UNITS[unit]: int(number)})
    if duration > timedelta(days=366):
        raise ValueError
    return duration


@dp.message(Command("mute"), F.chat.type == "supergroup")
async def mute(message: Message, command: CommandObject, bot: Bot):
    if not await is_admin(message, bot):
        return
    user_id, args = parse_target(message, command)
    try:
        duration = parse_duration(args)
    except (ValueError, OverflowError):
        user_id = None
    if user_id is None:
        await message.reply("Пример: /mute 123456789 2h (m, h или d)")
        return
    try:
        await bot.restrict_chat_member(
            message.chat.id, user_id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=duration)
    except Exception as error:
        await message.reply(f"Не получилось: {error}")
        return
    await message.reply(f"Участник {user_id} в муте: {args[0] if args else '24h'}.")


@dp.message(Command("unmute"), F.chat.type == "supergroup")
async def unmute(message: Message, command: CommandObject, bot: Bot, database):
    if not await is_admin(message, bot):
        return
    user_id, _ = parse_target(message, command)
    if user_id is None:
        await message.reply("Пример: /unmute 123456789")
        return
    try:
        chat = await bot.get_chat(message.chat.id)   # обычные права чата
        await bot.restrict_chat_member(
            message.chat.id, user_id, permissions=chat.permissions)
    except Exception as error:
        await message.reply(f"Не получилось: {error}")
        return
    await db.reset_warnings(database, message.chat.id, user_id)
    await message.reply(f"Мут с участника {user_id} снят, предупреждения сброшены.")


async def ask_admin(message: Message, bot: Bot, score: float, file_id: str):
    if file_id in pending:            # уже спросили, просто запоминаем копию
        pending[file_id].append((message, score))
        return
    pending[file_id] = [(message, score)]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Удалить", callback_data=f"del:{file_id}"),
        InlineKeyboardButton(text="Оставить", callback_data=f"keep:{file_id}"),
    ]])
    try:
        await message.copy_to(ADMIN_ID)
        await bot.send_message(
            ADMIN_ID,
            f"Проверьте: {message.chat.title}, оценка {score:.2f}\n"
            f"{message.get_url() or ''}",
            reply_markup=keyboard)
    except Exception:
        pending.pop(file_id, None)
        logging.exception("Не удалось написать админу (нажмите /start у бота)")


def censor(data: bytes):
    """Замазывает найденные участки. None, если замазывать нечего."""
    found = [d for d in detector.detect(data)
             if d["class"] in BAD and d["score"] >= 0.2]
    if not found:
        return None
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    height, width = image.shape[:2]
    for d in found:
        x, y, w, h = d["box"]
        dx, dy = int(w * 0.2), int(h * 0.2)          # берём с запасом
        x1, y1 = max(x - dx, 0), max(y - dy, 0)
        x2, y2 = min(x + w + dx, width), min(y + h + dy, height)
        if x2 <= x1 or y2 <= y1:
            continue
        small = cv2.resize(image[y1:y2, x1:x2], (8, 8))
        image[y1:y2, x1:x2] = cv2.resize(
            small, (x2 - x1, y2 - y1), interpolation=cv2.INTER_NEAREST)
    return cv2.imencode(".jpg", image)[1].tobytes()


async def send_censored(message: Message, bot: Bot):
    try:
        async with lock:
            data = (await bot.download(message.photo[-1])).getvalue()
            result = await asyncio.to_thread(censor, data)
        if result is None:
            return
        name = message.from_user.full_name if message.from_user else "участника"
        await message.answer_photo(
            BufferedInputFile(result, "censored.jpg"),
            caption=f"Фото от {name}, откровенные участки скрыты.",
            has_spoiler=True)
    except Exception:
        logging.exception("Не удалось отправить замазанную копию")


async def remove(message: Message, bot: Bot, database, score: float):
    await message.delete()
    if message.photo:
        await send_censored(message, bot)
    await warn(message, bot, database, score)


@dp.callback_query(F.data.startswith("del:") | F.data.startswith("keep:"))
async def decide(callback: CallbackQuery, bot: Bot, database):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа")
        return
    await callback.answer()
    action, file_id = callback.data.split(":", 1)
    await db.save_decision(database, file_id, action)
    copies = pending.pop(file_id, [])
    if action == "keep":
        result = "Оставлено. Больше не спрошу."
    else:
        failed = 0
        for message, score in copies:
            try:
                await remove(message, bot, database, score)
            except Exception:
                failed += 1
                logging.exception("Не удалось удалить сообщение")
        result = f"Удалено сообщений: {len(copies) - failed}. Дальше удаляю сам."
        if failed or not copies:
            result += " Проверьте чат: что-то могло остаться."
    await callback.message.edit_text(result)


@dp.message(Command("start"), F.chat.type == "private")
async def start(message: Message):
    await message.answer(f"Ваш ID: {message.from_user.id}")


async def warn(message: Message, bot: Bot, database, score: float):
    user = message.from_user
    # сообщения от имени канала или анонимного админа не считаем
    if message.sender_chat or user is None:
        await message.answer("Сообщение удалено: откровенное изображение.")
        return

    count = await db.add_violation(
        database, message.chat.id, user.id, score, MAX_WARNINGS)

    text = f"{user.full_name}, сообщение удалено. Предупреждение {count} из {MAX_WARNINGS}. ID: {user.id}"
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


@dp.message(F.animation | F.video | F.video_note | F.document.mime_type.startswith("video/") | F.photo | F.document.mime_type.startswith("image/") | F.sticker)
async def check(message: Message, bot: Bot, database):
    scorer = nsfw_score
    video = message.animation or message.video or message.video_note
    if video:
        file = video
        scorer = gif_score
    elif message.photo:
        file = message.photo[-1]
    elif message.document:
        file = message.document
        if (file.mime_type or "").startswith("video/"):
            scorer = gif_score
    else:
        sticker = message.sticker
        if sticker.is_video:
            file, scorer = sticker, gif_score       # проверяем кадры
        elif sticker.is_animated:
            file = sticker.thumbnail                # .tgs: только превью
        else:
            file = sticker
    if file is None:
        return
    logging.info("проверяю %s", message.content_type)

    file_id = file.file_unique_id     # по нему помним решения
    duration = getattr(file, "duration", 0) or 0
    if isinstance(duration, timedelta):
        duration = duration.total_seconds()
    too_big = scorer is gif_score and (
        (file.file_size or 0) > MAX_BYTES or duration > MAX_SECONDS)
    if too_big:                       # проверим только превью
        file, scorer = file.thumbnail, nsfw_score

    try:
        decision = await db.get_decision(database, file_id)
        if decision == "keep":
            return
        if decision == "del":
            await remove(message, bot, database, 1.0)
            return
        score = 0.0
        if file is not None:          # у большого видео превью может не быть
            async with lock:
                data = (await bot.download(file)).getvalue()
                score = await asyncio.to_thread(scorer, data)
            logging.info("score=%.2f", score)
        if score >= DELETE_FROM:
            await remove(message, bot, database, score)
        elif score >= REVIEW_FROM or too_big:
            await ask_admin(message, bot, score, file_id)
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
