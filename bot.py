import os
import asyncio
import shlex
from datetime import date, time, datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
import aiosqlite

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from aiogram.exceptions import TelegramNetworkError



# -------------------- ENV --------------------
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DOCTOR_LINK = os.getenv("DOCTOR_LINK", "https://t.me/DrIgorVoynyak").strip()

VIDEO_DAYS = int(os.getenv("VIDEO_DAYS", "11"))
VIDEO_REPEAT_DAYS = int(os.getenv("VIDEO_REPEAT_DAYS", "2"))
COURSE_DAYS = int(os.getenv("COURSE_DAYS", "60"))

# Fixed-time reminders in Moscow time
TIMEZONE_NAME = os.getenv("TIMEZONE_NAME", "Europe/Moscow").strip()
REMINDER_HOUR = int(os.getenv("REMINDER_HOUR", "12"))
REMINDER_MINUTE = int(os.getenv("REMINDER_MINUTE", "0"))

# Auto cleanup
DAYS_TILL_DELETE = int(os.getenv("DAYS_TILL_DELETE", "120"))
CLEANUP_EVERY_DAYS = int(os.getenv("CLEANUP_EVERY_DAYS", "7"))

DB_PATH = os.getenv("DB_PATH", "lfk.db").strip()

MOSCOW_TZ = ZoneInfo("Europe/Moscow")

CONSENT_TEXT = (
    "Перед началом работы с ботом, пожалуйста, ознакомьтесь с документами:\n\n"
    "🔹 Политика конфиденциальности:\n"
    "https://drvoynyak.info/politika-konfidenczialnosti/\n\n"
    "🔹 Договор оферты:\n"
    "https://drvoynyak.info/dogovor-oferta/\n\n"
    "🔹 Политика передачи персональных данных третьим лицам:\n"
    "https://drvoynyak.info/politika-peredachi-personalnyh-dannyh-tretim-liczam/\n\n"
    "Продолжая пользоваться ботом, вы подтверждаете согласие с этими документами."
)

# -------------------- Keyboards --------------------
def kb_ok():
    kb = InlineKeyboardBuilder()
    kb.button(text="Ок, понял(а)", callback_data="ack_start")
    return kb.as_markup()

def kb_video():
    kb = InlineKeyboardBuilder()
    kb.button(text="Сделаю", callback_data="video_will_do")
    kb.button(text="Уже сделал(а)", callback_data="video_done")
    kb.adjust(2)
    return kb.as_markup()

def kb_write_doctor():
    kb = InlineKeyboardBuilder()
    kb.button(text="Написать врачу", url=DOCTOR_LINK)
    return kb.as_markup()

def kb_start_inline():
    kb = InlineKeyboardBuilder()
    kb.button(text="▶️ Start", callback_data="start_course")
    return kb.as_markup()

def kb_consent():
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Я согласен(на) и хочу продолжить", callback_data="accept_consent")
    return kb.as_markup()

# -------------------- Helpers --------------------
def require_admin(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id == ADMIN_ID)

def today_moscow() -> date:
    return datetime.now(MOSCOW_TZ).date()

def reminder_dt_moscow(start_d: date, plus_days: int) -> datetime:
    d = start_d + timedelta(days=plus_days)
    return datetime.combine(d, time(REMINDER_HOUR, REMINDER_MINUTE), tzinfo=MOSCOW_TZ)

async def safe_get_username(bot: Bot, tg_user_id: int) -> str | None:
    """
    Try to fetch username from Telegram API. Might fail if bot can't access user.
    """
    try:
        chat = await bot.get_chat(tg_user_id)
        if chat and getattr(chat, "username", None):
            return chat.username
    except Exception:
        pass
    return None

# -------------------- DB --------------------
async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS patients (
            tg_user_id INTEGER PRIMARY KEY,
            fio TEXT NOT NULL,
            cabinet_url TEXT NOT NULL,
            cabinet_password TEXT NOT NULL,

            start_date TEXT,                         -- YYYY-MM-DD, Moscow date
            video_status TEXT DEFAULT 'pending',      -- pending | done | reminded_once
            video_job_id TEXT,
            course_job_id TEXT,

            consent INTEGER DEFAULT 0,                -- 0/1
            status TEXT DEFAULT 'progress'            -- progress | finish | delete
        )
        """)
        await db.commit()

async def db_get_patient(tg_user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM patients WHERE tg_user_id=?", (tg_user_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

async def db_upsert_patient(tg_user_id: int, fio: str, url: str, password: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO patients (tg_user_id, fio, cabinet_url, cabinet_password)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(tg_user_id) DO UPDATE SET
          fio=excluded.fio,
          cabinet_url=excluded.cabinet_url,
          cabinet_password=excluded.cabinet_password
        """, (tg_user_id, fio, url, password))
        await db.commit()

async def db_reset_patient_keep_or_update(tg_user_id: int, fio: str | None, url: str | None, password: str | None):
    """
    Reset course data (start_date/status/jobs/video_status) while:
    - if fio/url/password provided: update them
    - else: keep existing values
    Also sets status='progress' and consent stays as-is.
    """
    p = await db_get_patient(tg_user_id)
    if not p:
        # If not exists, require full data
        if fio is None or url is None or password is None:
            raise ValueError("Patient not found. Provide fio/url/password to create.")
        await db_upsert_patient(tg_user_id, fio, url, password)
    else:
        # Update if provided
        new_fio = fio if fio is not None else p["fio"]
        new_url = url if url is not None else p["cabinet_url"]
        new_pass = password if password is not None else p["cabinet_password"]
        await db_upsert_patient(tg_user_id, new_fio, new_url, new_pass)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        UPDATE patients
        SET start_date=NULL,
            video_status='pending',
            video_job_id=NULL,
            course_job_id=NULL,
            status='progress'
        WHERE tg_user_id=?
        """, (tg_user_id,))
        await db.commit()

async def db_set_jobs(tg_user_id: int, video_job_id: str | None, course_job_id: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        UPDATE patients
        SET video_job_id = ?,
            course_job_id = ?
        WHERE tg_user_id=?
        """, (video_job_id, course_job_id, tg_user_id))
        await db.commit()

async def db_set_video_status(tg_user_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE patients SET video_status=? WHERE tg_user_id=?", (status, tg_user_id))
        await db.commit()

async def db_clear_video_job(tg_user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE patients SET video_job_id=NULL WHERE tg_user_id=?", (tg_user_id,))
        await db.commit()

async def db_delete_patient(tg_user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM patients WHERE tg_user_id=?", (tg_user_id,))
        await db.commit()

async def db_get_start_date(tg_user_id: int) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT start_date FROM patients WHERE tg_user_id=?", (tg_user_id,))
        row = await cur.fetchone()
        return row[0] if row else None

async def db_set_start_date_if_empty(tg_user_id: int, start_date_str: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        UPDATE patients
        SET start_date = COALESCE(start_date, ?),
            video_status = CASE WHEN start_date IS NULL THEN 'pending' ELSE video_status END,
            status = 'progress'
        WHERE tg_user_id=?
        """, (start_date_str, tg_user_id))
        await db.commit()

async def db_set_status(tg_user_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE patients SET status=? WHERE tg_user_id=?", (status, tg_user_id))
        await db.commit()

async def db_has_consent(tg_user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT consent FROM patients WHERE tg_user_id=?", (tg_user_id,))
        row = await cur.fetchone()
        return bool(row and row[0])

async def db_set_consent(tg_user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE patients SET consent=1 WHERE tg_user_id=?", (tg_user_id,))
        await db.commit()

async def db_mark_deletes(days_till_delete: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
        UPDATE patients
        SET status='delete'
        WHERE start_date IS NOT NULL
          AND status != 'delete'
          AND (julianday('now') - julianday(start_date)) >= ?
        """, (days_till_delete,))
        await db.commit()
        return cur.rowcount if cur.rowcount is not None else 0

async def db_get_marked_for_delete():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""
            SELECT tg_user_id, fio, video_job_id, course_job_id
            FROM patients
            WHERE status='delete'
        """)
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

async def db_delete_marked() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM patients WHERE status='delete'")
        await db.commit()
        return cur.rowcount if cur.rowcount is not None else 0

# -------------------- Admin notifications --------------------
async def notify_admin(bot: Bot, patient: dict, reminder_type: str):
    tg_user_id = patient["tg_user_id"]
    fio = patient["fio"]

    # Try username for best UX
    username = await safe_get_username(bot, tg_user_id)

    types = {
        "video_first": "Первичное напоминание — отправить видео",
        "video_repeat": "Повторное напоминание — отправить видео",
        "course_end": "Напоминание — написать врачу (конец курса)",
    }

    kb = InlineKeyboardBuilder()

    if username:
        user_label = f"@{username}"
        chat_text = f"https://t.me/{username}"
        kb.button(text="Открыть чат с пациентом", url=f"https://t.me/{username}")
    else:
        user_label = f"id {tg_user_id}"
        chat_text = "нет username (открытие через кнопку ниже)"
        # Deep-link works in Telegram clients
        kb.button(text="Открыть чат с пациентом", url=f"tg://user?id={tg_user_id}")

    kb.adjust(1)

    text = (
        "🔔 *Напоминание пациенту*\n\n"
        f"*ФИО:* {fio}\n"
        f"*Тип:* {types.get(reminder_type, reminder_type)}\n"
        f"*Пациент:* {user_label}\n"
        f"*Чат:* {chat_text}"
    )

    await bot.send_message(
        ADMIN_ID,
        text,
        parse_mode="Markdown",
        disable_web_page_preview=True,
        reply_markup=kb.as_markup()
    )

# -------------------- Reminder senders --------------------
async def send_video_reminder(bot: Bot, tg_user_id: int, reminder_type: str = "video_first"):
    patient = await db_get_patient(tg_user_id)
    if not patient:
        return
    if patient.get("video_status") == "done":
        return

    text = (
        "Напоминание 👋\n\n"
        "Пора снять *видео вашей тренировки* и отправить врачу для оценки техники и корректировок.\n\n"
        "Статья - подсказка, как правильно снимать видео для ЛФК:.\n"
        "https://drvoynyak.info/lfk/kak-pravilno-snimat-uprazhneniya-lfk-na-video-podrobnaya-instrukcziya-dlya-paczientov/.\n\n"
        "Нажмите одну из кнопок ниже:"
    )
    await bot.send_message(tg_user_id, text, parse_mode="Markdown", reply_markup=kb_video())
    await notify_admin(bot, patient, reminder_type)

async def send_course_reminder(bot: Bot, tg_user_id: int):
    patient = await db_get_patient(tg_user_id)
    if not patient:
        return

    # шлём только один раз
    if patient.get("status") != "progress":
        return

    text = (
        "Напоминание ✅\n\n"
        "Вы занимаетесь по курсу ЛФК уже около *2 месяцев*.\n"
        "Пора написать врачу и уточнить дальнейший план.\n\n"
        "Нажмите кнопку ниже:"
    )

    try:
        await bot.send_message(
            tg_user_id,
            text,
            parse_mode="Markdown",
            reply_markup=kb_write_doctor()
        )
    except TelegramNetworkError as e:
        # Сеть/Telegram временно недоступны — НЕ меняем статус, чтобы повторно попытаться позже
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ Не смог отправить напоминание (конец курса) пользователю {tg_user_id}: {e}")
        except Exception:
            pass
        return
    except Exception as e:
        # Любая другая ошибка (например, бот заблокирован пользователем)
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ Ошибка отправки напоминания (конец курса) пользователю {tg_user_id}: {e}")
        except Exception:
            pass
        return

    # если отправка успешна — ставим finish, чтобы больше не слать
    await db_set_status(tg_user_id, "finish")
    await notify_admin(bot, patient, "course_end")


# -------------------- Scheduling --------------------
def schedule_jobs(scheduler: AsyncIOScheduler, bot: Bot, tg_user_id: int, start_d: date):
    # First video reminder
    video_run = reminder_dt_moscow(start_d, VIDEO_DAYS)
    video_job_id = f"video_{tg_user_id}_{int(video_run.timestamp())}"

    scheduler.add_job(
        send_video_reminder,
        trigger=DateTrigger(run_date=video_run),
        args=[bot, tg_user_id, "video_first"],
        id=video_job_id,
        replace_existing=True,
        misfire_grace_time=3600 * 24,
    )

    # Course end reminder
    course_run = reminder_dt_moscow(start_d, COURSE_DAYS)
    course_job_id = f"course_{tg_user_id}_{int(course_run.timestamp())}"

    scheduler.add_job(
        send_course_reminder,
        trigger=DateTrigger(run_date=course_run),
        args=[bot, tg_user_id],
        id=course_job_id,
        replace_existing=True,
        misfire_grace_time=3600 * 24,
    )

    return video_job_id, course_job_id

def reschedule_video_repeat(scheduler: AsyncIOScheduler, bot: Bot, tg_user_id: int):
    repeat_run = reminder_dt_moscow(today_moscow(), VIDEO_REPEAT_DAYS)
    repeat_job_id = f"video_{tg_user_id}_{int(repeat_run.timestamp())}"

    scheduler.add_job(
        send_video_reminder,
        trigger=DateTrigger(run_date=repeat_run),
        args=[bot, tg_user_id, "video_repeat"],
        id=repeat_job_id,
        replace_existing=True,
        misfire_grace_time=3600 * 24,
    )

    return repeat_job_id

async def restore_jobs_from_db(scheduler: AsyncIOScheduler, bot: Bot):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM patients WHERE start_date IS NOT NULL AND status != 'delete'")
        rows = await cur.fetchall()

    for r in rows:
        tg_user_id = int(r["tg_user_id"])
        start_date_str = r["start_date"]
        video_status = r["video_status"] or "pending"

        sd = date.fromisoformat(start_date_str)

        # Always schedule course reminder. Video only if not done.
        if video_status != "done":
            video_job_id, course_job_id = schedule_jobs(scheduler, bot, tg_user_id, sd)
        else:
            # only course reminder
            course_run = reminder_dt_moscow(sd, COURSE_DAYS)
            course_job_id = f"course_{tg_user_id}_{int(course_run.timestamp())}"
            scheduler.add_job(
                send_course_reminder,
                trigger=DateTrigger(run_date=course_run),
                args=[bot, tg_user_id],
                id=course_job_id,
                replace_existing=True,
                misfire_grace_time=3600 * 24,
            )
            video_job_id = None

        await db_set_jobs(tg_user_id, video_job_id, course_job_id)

# -------------------- Cleanup --------------------
async def cleanup_old_patients(bot: Bot, scheduler: AsyncIOScheduler):
    # 1) mark deletes
    marked_count = await db_mark_deletes(DAYS_TILL_DELETE)

    # 2) list for removing jobs
    to_delete = await db_get_marked_for_delete()
    deleted_names = [p["fio"] for p in to_delete]

    # 3) remove jobs in current scheduler (if exist)
    for p in to_delete:
        for key in ("video_job_id", "course_job_id"):
            jid = p.get(key)
            if jid:
                try:
                    scheduler.remove_job(jid)
                except Exception:
                    pass

    # 4) delete from DB
    deleted_count = await db_delete_marked()

    # 5) notify admin if something happened
    if marked_count or deleted_count:
           if deleted_names:
               names_block = "\n".join(f"• {name}" for name in deleted_names)
           else:
               names_block = "—"

           await bot.send_message(
               ADMIN_ID,
               "🧹 Очистка базы выполнена\n\n"
               f"Помечено на удаление: {marked_count}\n"
               f"Удалено: {deleted_count}\n\n"
               "ФИО удалённых пациентов:\n"
               f"{names_block}\n\n"
               f"(правило: delete через {DAYS_TILL_DELETE} дней от start_date, очистка раз в {CLEANUP_EVERY_DAYS} дней)"
           )

# -------------------- Main --------------------
async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is empty. Put it into .env")

    await db_init()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    scheduler = AsyncIOScheduler(timezone=TIMEZONE_NAME)
    scheduler.start()

    # Restore jobs after restart
    await restore_jobs_from_db(scheduler, bot)

    # Weekly cleanup
    scheduler.add_job(
        cleanup_old_patients,
        trigger=IntervalTrigger(days=CLEANUP_EVERY_DAYS),
        args=[bot, scheduler],
        id="weekly_cleanup",
        replace_existing=True,
    )

    # -------------------- shared start logic --------------------
    async def start_course_for(tg_user_id: int, chat_id: int):
        p = await db_get_patient(tg_user_id)
        if not p:
            await bot.send_message(
                chat_id,
                "Я не нашёл вас в базе.\n\n"
                "Пожалуйста, напишите врачу, чтобы он добавил ваш Telegram ID в систему."
            )
            return

        # Consent gate
        if not await db_has_consent(tg_user_id):
            await bot.send_message(
                chat_id,
                CONSENT_TEXT,
                disable_web_page_preview=True,
                reply_markup=kb_consent(),
            )
            return

        # Mark progress whenever they start
        await db_set_status(tg_user_id, "progress")

        # Fix start_date only once
        start_date_str = await db_get_start_date(tg_user_id)
        if not start_date_str:
            sd = today_moscow()
            start_date_str = sd.isoformat()
            await db_set_start_date_if_empty(tg_user_id, start_date_str)
        else:
            sd = date.fromisoformat(start_date_str)

        # Remove old jobs if exist (in scheduler memory)
        if p.get("video_job_id"):
            try:
                scheduler.remove_job(p["video_job_id"])
            except Exception:
                pass
        if p.get("course_job_id"):
            try:
                scheduler.remove_job(p["course_job_id"])
            except Exception:
                pass

        # Schedule new jobs based on saved start_date
        video_job_id, course_job_id = schedule_jobs(scheduler, bot, tg_user_id, sd)
        await db_set_jobs(tg_user_id, video_job_id, course_job_id)

        text = (
            f"Здравствуйте, {p['fio']} 👋\n\n"
            "Ваш личный кабинет:\n"
            f"{p['cabinet_url']}\n\n"
            f"Пароль: `{p['cabinet_password']}`\n\n"
            f"Дата старта курса (зафиксирована): *{start_date_str}* (МСК)\n\n"
            "План:\n"
            f"• Через *{VIDEO_DAYS} дней* — пришлите врачу видео выполнения.\n"
            f"• Через *{COURSE_DAYS} дней* — напишите врачу для решения, что делать дальше.\n"
        )
        await bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=kb_ok())

    # -------------------- Admin commands --------------------
    @dp.message(Command("whoami"))
    async def cmd_whoami(message: Message):
        if not require_admin(message):
            return
        await message.answer(f"Ваш ADMIN_ID: `{message.from_user.id}`", parse_mode="Markdown")


    # /info 123
    @dp.message(Command("info"))
    async def cmd_info(message: Message):
        if not require_admin(message):
            return

        parts = (message.text or "").split()
        if len(parts) != 2:
            await message.answer(
                "Формат:\n"
                "`/info <tg_user_id>`",
                parse_mode="Markdown"
            )
            return

        try:
            tg_user_id = int(parts[1])
        except ValueError:
            await message.answer("tg_user_id должен быть числом.")
            return

        p = await db_get_patient(tg_user_id)
        if not p:
            await message.answer(
                f"❌ Пользователь `{tg_user_id}` не найден в базе!",
                parse_mode="Markdown"
            )
            return

        text = (
            "ℹ️ *Информация о пациенте*\n\n"
            f"*tg_user_id:* `{p['tg_user_id']}`\n"
            f"*ФИО:* {p['fio']}\n\n"
            f"*Статус курса:* `{p.get('status')}`\n"
            f"*Дата старта:* `{p.get('start_date')}`\n"
            f"*Видео-статус:* `{p.get('video_status')}`\n\n"
            f"*Согласие:* `{bool(p.get('consent'))}`\n\n"

        )

        await message.answer(text, parse_mode="Markdown")


    # /add 123 "FIO" "url" "pass"
    @dp.message(Command("add"))
    async def cmd_add(message: Message):
        if not require_admin(message):
            return

        parts = shlex.split(message.text or "")
        if len(parts) < 5:
            await message.answer(
                "Формат:\n"
                '`/add 123456789 "ФИО" "https://link" "пароль"`',
                parse_mode="Markdown"
            )
            return

        try:
            tg_user_id = int(parts[1])
            fio = parts[2]
            url = parts[3]
            password = parts[4]
        except Exception:
            await message.answer("Не смог распарсить команду. Проверь формат.")
            return

        await db_upsert_patient(tg_user_id, fio, url, password)
        await db_set_status(tg_user_id, "progress")

        await message.answer(
            "Готово ✅\n\n"
            f"Пациент: {fio}\n"
            f"tg_user_id: `{tg_user_id}`\n\n"
            "Теперь пациент должен написать боту /start.",
            parse_mode="Markdown"
        )

    @dp.message(Command("get"))
    async def cmd_get(message: Message):
        if not require_admin(message):
            return
        parts = (message.text or "").split()
        if len(parts) != 2:
            await message.answer("Формат: /get <tg_user_id>")
            return
        tg_user_id = int(parts[1])
        p = await db_get_patient(tg_user_id)
        if not p:
            await message.answer("Не найдено.")
            return

        await message.answer(
            "Найдено:\n"
            f"ФИО: {p['fio']}\n"
            f"URL: {p['cabinet_url']}\n"
            f"Пароль: {p['cabinet_password']}\n"
            f"start_date: {p.get('start_date')}\n"
            f"video_status: {p.get('video_status')}\n"
            f"status: {p.get('status')}\n"
            f"consent: {p.get('consent')}\n"
        )

    @dp.message(Command("del"))
    async def cmd_del(message: Message):
        if not require_admin(message):
            return
        parts = (message.text or "").split()
        if len(parts) != 2:
            await message.answer("Формат: /del <tg_user_id>")
            return
        tg_user_id = int(parts[1])

        # try remove jobs from scheduler memory
        p = await db_get_patient(tg_user_id)
        if p:
            for key in ("video_job_id", "course_job_id"):
                jid = p.get(key)
                if jid:
                    try:
                        scheduler.remove_job(jid)
                    except Exception:
                        pass

        await db_delete_patient(tg_user_id)
        await message.answer("Удалено.")

    # /reset 123
    # /reset 123 "FIO" "url" "pass"
    @dp.message(Command("reset"))
    async def cmd_reset(message: Message):
        if not require_admin(message):
            return

        parts = shlex.split(message.text or "")
        if len(parts) not in (2, 5):
            await message.answer(
                "Формат:\n"
                '`/reset 123456789`\n'
                'или\n'
                '`/reset 123456789 "ФИО" "https://link" "пароль"`',
                parse_mode="Markdown"
            )
            return

        try:
            tg_user_id = int(parts[1])
        except Exception:
            await message.answer("Неверный tg_user_id.")
            return

        # remove old jobs from scheduler memory if possible
        old = await db_get_patient(tg_user_id)
        if old:
            for key in ("video_job_id", "course_job_id"):
                jid = old.get(key)
                if jid:
                    try:
                        scheduler.remove_job(jid)
                    except Exception:
                        pass

        fio = url = password = None
        if len(parts) == 5:
            fio, url, password = parts[2], parts[3], parts[4]

        try:
            await db_reset_patient_keep_or_update(tg_user_id, fio, url, password)
        except ValueError as e:
            await message.answer(str(e))
            return

        # Tell patient with inline Start button
        try:
            await bot.send_message(
                tg_user_id,
                "Курс обновлён ✅\n\n"
                "Нажмите кнопку *Start*, чтобы получить доступ к кабинету и запустить новый отсчёт напоминаний.",
                parse_mode="Markdown",
                reply_markup=kb_start_inline()
            )
        except Exception:
            pass

        await message.answer(
            "Сброс выполнен ✅\n\n"
            f"tg_user_id: `{tg_user_id}`\n"
            "Пациенту отправлено сообщение с кнопкой Start.",
            parse_mode="Markdown"
        )

    # -------------------- Patient /start --------------------
    @dp.message(Command("start"))
    async def cmd_start(message: Message):
        await start_course_for(message.from_user.id, message.chat.id)

    # -------------------- Callbacks --------------------
    @dp.callback_query(F.data == "ack_start")
    async def cb_ack_start(call: CallbackQuery):
        await call.answer("Отлично!")
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    @dp.callback_query(F.data == "accept_consent")
    async def cb_accept_consent(call: CallbackQuery):
        await call.answer()
        await db_set_consent(call.from_user.id)

        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        await bot.send_message(
            call.message.chat.id,
            "Спасибо! ✅\n\nТеперь нажмите кнопку *Start* ниже.",
            parse_mode="Markdown",
            reply_markup=kb_start_inline()
        )

    @dp.callback_query(F.data == "start_course")
    async def cb_start_course(call: CallbackQuery):
        await call.answer()
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await start_course_for(call.from_user.id, call.message.chat.id)

    @dp.callback_query(F.data == "video_done")
    async def cb_video_done(call: CallbackQuery):
        tg_user_id = call.from_user.id
        p = await db_get_patient(tg_user_id)
        if not p:
            await call.answer("Не найдено.", show_alert=True)
            return

        await db_set_video_status(tg_user_id, "done")

        # cancel future video reminder if stored
        if p.get("video_job_id"):
            try:
                scheduler.remove_job(p["video_job_id"])
            except Exception:
                pass
            await db_clear_video_job(tg_user_id)

        await call.answer("Супер, спасибо!")
        await call.message.edit_text(
            "Принято ✅\n\nЕсли вы уже отправили видео врачу — отлично. "
            "Если ещё нет, отправьте при первой возможности."
        )

    @dp.callback_query(F.data == "video_will_do")
    async def cb_video_will_do(call: CallbackQuery):
        tg_user_id = call.from_user.id
        p = await db_get_patient(tg_user_id)
        if not p:
            await call.answer("Не найдено.", show_alert=True)
            return

        # One repeat maximum
        if p.get("video_status") == "reminded_once":
            await call.answer("Ок!")
            await call.message.edit_text("Ок 👍 Я больше не буду повторно напоминать об этом.")
            return

        await db_set_video_status(tg_user_id, "reminded_once")

        repeat_job_id = reschedule_video_repeat(scheduler, bot, tg_user_id)
        # keep course_job_id as is
        await db_set_jobs(tg_user_id, repeat_job_id, p.get("course_job_id"))

        await call.answer("Ок!")
        await call.message.edit_text(
            f"Хорошо 👍\n\nЯ напомню вам ещё раз через *{VIDEO_REPEAT_DAYS} дня*.",
            parse_mode="Markdown"
        )

    print("Bot is running (polling)...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
