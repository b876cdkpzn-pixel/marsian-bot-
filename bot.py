import asyncio
import html
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)


# ---------------- .env loader (без внешних библиотек) ----------------
def _load_env(path: str = ".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_env()

# ---------------- config ----------------
BRAND = "MARSIANIN STUDIO"
TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
CHANNEL = os.getenv("CHANNEL", "@marsianinstudio")
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/marsianinstudio")
DB_PATH = os.getenv("DB_PATH", "bot.db")
HOSTING_DIR = Path(os.getenv("HOSTING_DIR", "./hosting")).resolve()
FREE_PROJECT_LIMIT = int(os.getenv("FREE_PROJECT_LIMIT", "1"))
BASE_PORT = int(os.getenv("BASE_PORT", "7000"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "20"))      # лимит Bot API для скачивания
MAX_UNZIP_MB = int(os.getenv("MAX_UNZIP_MB", "300"))
PAWNCC = os.getenv("PAWNCC", "pawncc")
PAWN_INCLUDE = os.getenv("PAWN_INCLUDE", "./pawno/include")
NDK_BUILD = os.getenv("NDK_BUILD", "ndk-build")
JNI_PUBLIC = os.getenv("JNI_PUBLIC", "0") == "1"           # Android.mk выполняет код -> по умолчанию только админам
MYSQL_HOST = os.getenv("MYSQL_HOST", "")
MYSQL_USER = os.getenv("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")

HOSTING_DIR.mkdir(parents=True, exist_ok=True)

# ---------------- каталог (цены в Telegram Stars) ----------------
CATALOG = {
    "projects": ("🎮 Проекты", [
        ("БР Премиум с обновами", 100),
        ("БР Премиум без обнов", 75),
        ("БР Лайт", 50),
        ("БР Эконом", 25),
        ("БР Олд", 100),
        ("БРП", 125),
        ("Матрешка", 100),
    ]),
    "sites": ("🌐 Сайты", [
        ("Сайт под ваше описание студии / проекта", 175),
        ("Сайт с готовым стилем (меняются названия)", 125),
    ]),
    "forums": ("💬 Форумы", [
        ("Форум БР", 50),
        ("Форум Суетная Россия", 50),
        ("Ваш форум (стиль)", 25),
    ]),
    "services": ("🛠 Услуги", [
        ("Залить мод", 15),
        ("Поменять авторство в лаунчере", 25),
        ("Сделать аву / фон", 15),
        ("Добавить систему", 15),
        ("Мой мод", 200),
        ("Создать игру с вашим модом", 50),
    ]),
    "ads": ("📢 Реклама", [
        ("Реклама — 1 час", 7),
        ("Реклама — 2 часа", 15),
        ("Реклама — 3 часа", 25),
        ("Реклама — 4 часа", 35),
        ("Реклама — 5 часов", 50),
    ]),
}


def get_item(cat: str, idx: int):
    if cat not in CATALOG:
        return None
    title, items = CATALOG[cat]
    if not 0 <= idx < len(items):
        return None
    name, price = items[idx]
    return title, name, price


# ---------------- db ----------------
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, role INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, name TEXT,
    port INTEGER, path TEXT, UNIQUE(owner,name));
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
    full_name TEXT, cat TEXT, item TEXT, price INTEGER, comment TEXT, status TEXT DEFAULT 'new',
    created TEXT DEFAULT CURRENT_TIMESTAMP);
""")


def q(sql, *a):
    cur = db.execute(sql, a)
    db.commit()
    return cur


def user(uid: int):
    q("INSERT OR IGNORE INTO users(id) VALUES(?)", uid)
    if uid == OWNER_ID:
        q("UPDATE users SET role=2 WHERE id=?", uid)
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


# roles: 0 user, 1 admin, 2 owner
h = html.escape

# ---------------- helpers ----------------
def safe_unzip(src: Path, dst: Path):
    dst = dst.resolve()
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIP_MB * 1024 * 1024:
            raise ValueError("Архив слишком большой после распаковки")
        for i in z.infolist():
            t = (dst / i.filename).resolve()
            if t != dst and dst not in t.parents:
                raise ValueError("Небезопасный путь в архиве")
        z.extractall(dst)


async def run(cmd, cwd, timeout=180, stdin=None):
    p = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdin=stdin,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "MYSQL_PWD": MYSQL_PASSWORD})
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return -1, "Таймаут"
    return p.returncode, out.decode(errors="replace")


async def fetch(m: Message, dest: Path):
    d = m.document
    if d.file_size and d.file_size > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValueError(f"Файл больше {MAX_UPLOAD_MB} МБ")
    await m.bot.download(d, destination=dest)


def my_project(pid: int, u):
    p = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if p and (p["owner"] == u["id"] or u["role"] >= 1):
        return p
    return None


def menu():
    rows = [
        [InlineKeyboardButton(text="🛒 Магазин / прайс", callback_data="shop")],
        [InlineKeyboardButton(text="➕ Создать проект (бесплатно)", callback_data="new")],
        [InlineKeyboardButton(text="📂 Мои проекты", callback_data="projects")],
        [InlineKeyboardButton(text="📦 Залить мод (zip)", callback_data="act:mod"),
         InlineKeyboardButton(text="🗄 Залить БД (.sql)", callback_data="act:db")],
        [InlineKeyboardButton(text="🛠 Компилировать PWN", callback_data="act:pwn"),
         InlineKeyboardButton(text="⚙️ Компилировать JNI", callback_data="act:jni")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


WELCOME = f"👽 {BRAND}\nВыбери действие:"


async def show(c: CallbackQuery, text: str, kb: InlineKeyboardMarkup):
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except Exception:
        await c.message.answer(text, reply_markup=kb)
    await c.answer()


class S(StatesGroup):
    name = State()
    file = State()
    order = State()


r = Router()


# ---------------- проверка подписки ----------------
async def is_subscribed(bot: Bot, uid: int) -> bool:
    if uid == OWNER_ID:
        return True
    try:
        cm = await bot.get_chat_member(CHANNEL, uid)
    except Exception:
        logging.exception("Не удалось проверить подписку (бот должен быть админом канала %s)", CHANNEL)
        return False
    if cm.status == "restricted":
        return bool(getattr(cm, "is_member", False))
    return cm.status not in ("left", "kicked")


def sub_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Я подписался", callback_data="checksub")],
    ])


SUB_TEXT = f"Чтобы пользоваться ботом {BRAND}, подпишись на наш канал {CHANNEL} и нажми «Я подписался»."


class SubMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        tg_user = data.get("event_from_user")
        if tg_user is None or tg_user.is_bot:
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and event.data == "checksub":
            return await handler(event, data)
        if await is_subscribed(data["bot"], tg_user.id):
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.message.answer(SUB_TEXT, reply_markup=sub_kb())
            await event.answer()
        else:
            await event.answer(SUB_TEXT, reply_markup=sub_kb())
        return None


r.message.outer_middleware(SubMiddleware())
r.callback_query.outer_middleware(SubMiddleware())


@r.callback_query(F.data == "checksub")
async def checksub(c: CallbackQuery):
    if await is_subscribed(c.bot, c.from_user.id):
        user(c.from_user.id)
        await c.message.answer(WELCOME, reply_markup=menu())
        await c.answer()
    else:
        await c.answer("Подписка не найдена. Подпишись и попробуй снова.", show_alert=True)


# ---------------- basic ----------------
@r.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    user(m.from_user.id)
    await m.answer(WELCOME, reply_markup=menu())


@r.message(Command("me"))
async def me(m: Message):
    u = user(m.from_user.id)
    role = {0: "пользователь", 1: "админ", 2: "владелец"}[u["role"]]
    await m.answer(f"ID: {u['id']}\nРоль: {role}")


@r.callback_query(F.data == "home")
async def home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, WELCOME, menu())


# ---------------- магазин ----------------
@r.callback_query(F.data == "shop")
async def shop(c: CallbackQuery):
    rows = [[InlineKeyboardButton(text=title, callback_data=f"cat:{key}")] for key, (title, _) in CATALOG.items()]
    rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="home")])
    await show(c, f"🛒 {BRAND} — выбери раздел.\nЦены указаны в ⭐️", InlineKeyboardMarkup(inline_keyboard=rows))


@r.callback_query(F.data.startswith("cat:"))
async def category(c: CallbackQuery):
    key = c.data.split(":")[1]
    if key not in CATALOG:
        return await c.answer("Раздел не найден", show_alert=True)
    title, items = CATALOG[key]
    rows = [[InlineKeyboardButton(text=f"{name} — {price}⭐️", callback_data=f"item:{key}:{i}")]
            for i, (name, price) in enumerate(items)]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="shop")])
    await show(c, title, InlineKeyboardMarkup(inline_keyboard=rows))


@r.callback_query(F.data.startswith("item:"))
async def item_card(c: CallbackQuery):
    _, key, idx = c.data.split(":")
    it = get_item(key, int(idx))
    if not it:
        return await c.answer("Товар не найден", show_alert=True)
    title, name, price = it
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Заказать", callback_data=f"order:{key}:{idx}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"cat:{key}")],
    ])
    await show(c, f"{title}\n\n{name}\nЦена: {price}⭐️", kb)


@r.callback_query(F.data.startswith("order:"))
async def order_start(c: CallbackQuery, state: FSMContext):
    _, key, idx = c.data.split(":")
    it = get_item(key, int(idx))
    if not it:
        return await c.answer("Товар не найден", show_alert=True)
    await state.set_state(S.order)
    await state.update_data(cat=key, idx=int(idx))
    await c.message.answer(
        f"Заказ: {it[1]} — {it[2]}⭐️\n\n"
        "Опиши, что именно нужно (название проекта, пожелания, ссылки). "
        "Если описание не нужно — отправь «-». Отмена — /start")
    await c.answer()


def staff_ids() -> set:
    ids = {OWNER_ID} | ADMIN_IDS
    ids |= {row["id"] for row in db.execute("SELECT id FROM users WHERE role>=1")}
    ids.discard(0)
    return ids


@r.message(S.order, F.text, ~F.text.startswith("/"))
async def order_submit(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    it = get_item(d["cat"], d["idx"])
    if not it:
        return await m.answer("Товар не найден, начни заново: /start")
    cat_title, name, price = it
    comment = (m.text or "").strip()[:1000]
    if comment == "-":
        comment = ""
    fu = m.from_user
    cur = q("INSERT INTO orders(user_id,username,full_name,cat,item,price,comment) VALUES(?,?,?,?,?,?,?)",
            fu.id, fu.username or "", fu.full_name, cat_title, name, price, comment)
    oid = cur.lastrowid

    uname = f"@{h(fu.username)}" if fu.username else "нет username"
    text = (
        f"🆕 <b>Заказ #{oid}</b> — {BRAND}\n"
        f"👤 <a href=\"tg://user?id={fu.id}\">{h(fu.full_name)}</a> ({uname})\n"
        f"🆔 <code>{fu.id}</code>\n"
        f"📂 Раздел: {h(cat_title)}\n"
        f"📦 Товар: {h(name)}\n"
        f"💰 Цена: {price}⭐️\n"
        f"📝 Описание: {h(comment) if comment else '—'}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Выполнен", callback_data=f"ord:done:{oid}"),
        InlineKeyboardButton(text="❌ Отменить", callback_data=f"ord:cancel:{oid}"),
    ]])
    sent = 0
    for sid in staff_ids():
        try:
            await m.bot.send_message(sid, text, parse_mode=ParseMode.HTML, reply_markup=kb)
            sent += 1
        except Exception:
            logging.warning("Не удалось отправить заказ админу %s (он должен нажать /start у бота)", sid)
    if sent:
        await m.answer(f"✅ Заказ #{oid} принят! Админ скоро свяжется с тобой в Telegram для оплаты ⭐️.",
                       reply_markup=menu())
    else:
        await m.answer(f"Заказ #{oid} сохранён, но админ пока не получил уведомление. Напиши в канал {CHANNEL}.",
                       reply_markup=menu())


@r.callback_query(F.data.startswith("ord:"))
async def order_status(c: CallbackQuery):
    u = user(c.from_user.id)
    if u["role"] < 1:
        return await c.answer("Нет доступа", show_alert=True)
    _, act, oid = c.data.split(":")
    o = db.execute("SELECT * FROM orders WHERE id=?", (int(oid),)).fetchone()
    if not o:
        return await c.answer("Заказ не найден", show_alert=True)
    if o["status"] != "new":
        return await c.answer("Заказ уже обработан", show_alert=True)
    done = act == "done"
    q("UPDATE orders SET status=? WHERE id=?", "done" if done else "cancel", o["id"])
    label = "✅ Выполнен" if done else "❌ Отменён"
    try:
        await c.message.edit_text(f"{c.message.html_text}\n\n{label} — {h(c.from_user.full_name)}",
                                  parse_mode=ParseMode.HTML)
    except Exception:
        pass
    try:
        await c.bot.send_message(
            o["user_id"],
            f"✅ Твой заказ #{o['id']} ({o['item']}) выполнен! Спасибо, {BRAND}." if done
            else f"❌ Заказ #{o['id']} ({o['item']}) отменён. Вопросы — к админу.")
    except Exception:
        logging.warning("Не удалось уведомить покупателя %s", o["user_id"])
    await c.answer("Готово")


@r.message(Command("orders"))
async def orders_cmd(m: Message):
    if user(m.from_user.id)["role"] < 1:
        return
    rows = db.execute("SELECT * FROM orders WHERE status='new' ORDER BY id DESC LIMIT 20").fetchall()
    if not rows:
        return await m.answer("Новых заказов нет.")
    await m.answer("\n".join(
        f"#{o['id']} {o['item']} — {o['price']}⭐️ — "
        f"{'@' + o['username'] if o['username'] else o['full_name']} (ID {o['user_id']})" for o in rows))


# ---------------- projects ----------------
@r.callback_query(F.data == "new")
async def new_project(c: CallbackQuery, state: FSMContext):
    u = user(c.from_user.id)
    n = db.execute("SELECT COUNT(*) FROM projects WHERE owner=?", (u["id"],)).fetchone()[0]
    if u["role"] == 0 and n >= FREE_PROJECT_LIMIT:
        return await c.answer(f"Лимит бесплатных проектов: {FREE_PROJECT_LIMIT}", show_alert=True)
    await state.set_state(S.name)
    await c.message.answer("Название проекта (a-z, 0-9, _ -, 3–24 символа):")
    await c.answer()


@r.message(S.name, F.text, ~F.text.startswith("/"))
async def project_name(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,24}", name):
        return await m.answer("Неверное имя. Попробуй ещё раз.")
    u = user(m.from_user.id)
    path = HOSTING_DIR / str(u["id"]) / name
    try:
        cur = q("INSERT INTO projects(owner,name,port,path) VALUES(?,?,0,?)", u["id"], name, str(path))
    except sqlite3.IntegrityError:
        return await m.answer("Такой проект у тебя уже есть.")
    pid = cur.lastrowid
    port = BASE_PORT + pid
    q("UPDATE projects SET port=? WHERE id=?", port, pid)
    for d in ("gamemodes", "filterscripts", "scriptfiles", "plugins"):
        (path / d).mkdir(parents=True, exist_ok=True)
    (path / "server.cfg").write_text(
        f"hostname {name}\nport {port}\nmaxplayers 50\ngamemode0 main 1\nlanplay 0\n")
    await state.clear()
    await m.answer(f"Проект «{name}» создан. Порт: {port}", reply_markup=menu())


@r.callback_query(F.data == "projects")
async def projects(c: CallbackQuery):
    u = user(c.from_user.id)
    rows = db.execute("SELECT * FROM projects WHERE owner=?", (u["id"],)).fetchall()
    text = "\n".join(f"#{p['id']} {p['name']} — порт {p['port']}" for p in rows) or "Проектов нет."
    await c.message.answer(text)
    await c.answer()


# ---------------- actions: mod / db / pwn / jni ----------------
PROMPTS = {
    "mod": "Пришли zip с модом — распакую в проект.",
    "db": "Пришли .sql файл — импортирую в БД проекта.",
    "pwn": "Пришли .pwn или zip с .pwn и инклудами.",
    "jni": "Пришли zip с папкой jni/ (Android.mk, Application.mk).",
}


@r.callback_query(F.data.startswith("act:"))
async def act(c: CallbackQuery, state: FSMContext):
    u = user(c.from_user.id)
    action = c.data.split(":")[1]
    if action == "jni" and u["role"] == 0 and not JNI_PUBLIC:
        return await c.answer("Компиляция JNI доступна только админам", show_alert=True)
    if action in ("pwn", "jni"):
        await state.set_state(S.file)
        await state.update_data(act=action, pid=0)
        await c.message.answer(PROMPTS[action])
        return await c.answer()
    rows = db.execute("SELECT * FROM projects WHERE owner=?", (u["id"],)).fetchall()
    if not rows:
        return await c.answer("Сначала создай проект", show_alert=True)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=p["name"], callback_data=f"pick:{action}:{p['id']}")] for p in rows])
    await c.message.answer("Выбери проект:", reply_markup=kb)
    await c.answer()


@r.callback_query(F.data.startswith("pick:"))
async def pick(c: CallbackQuery, state: FSMContext):
    _, action, pid = c.data.split(":")
    if not my_project(int(pid), user(c.from_user.id)):
        return await c.answer("Нет доступа", show_alert=True)
    await state.set_state(S.file)
    await state.update_data(act=action, pid=int(pid))
    await c.message.answer(PROMPTS[action])
    await c.answer()


@r.message(S.file, F.document)
async def got_file(m: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    u = user(m.from_user.id)
    fname = m.document.file_name or "file"
    action = data["act"]
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        f = tmp / "upload.bin"
        try:
            await fetch(m, f)
            await m.answer("Обрабатываю…")
            if action == "mod":
                await do_mod(m, u, data["pid"], f, fname)
            elif action == "db":
                await do_db(m, u, data["pid"], f, fname)
            elif action == "pwn":
                await do_pwn(m, tmp, f, fname)
            elif action == "jni":
                await do_jni(m, u, tmp, f, fname)
        except Exception as e:  # noqa
            logging.exception("action failed")
            await m.answer(f"Ошибка: {e}")


async def do_mod(m, u, pid, f, fname):
    p = my_project(pid, u)
    if not p or not fname.lower().endswith(".zip"):
        raise ValueError("Нужен zip и доступ к проекту")
    safe_unzip(f, Path(p["path"]))
    await m.answer(f"Мод залит в «{p['name']}».")


async def do_db(m, u, pid, f, fname):
    p = my_project(pid, u)
    if not p or not fname.lower().endswith(".sql"):
        raise ValueError("Нужен .sql и доступ к проекту")
    dbdir = Path(p["path"]) / "database"
    dbdir.mkdir(exist_ok=True)
    shutil.copy(f, dbdir / "import.sql")
    if not MYSQL_HOST:
        return await m.answer("MySQL не настроен — файл сохранён в проект (database/import.sql).")
    dbname = f"crmp_{p['id']}"  # только цифры из нашей БД — безопасно
    base = ["mysql", "-h", MYSQL_HOST, "-u", MYSQL_USER]
    code, out = await run(base + ["-e", f"CREATE DATABASE IF NOT EXISTS `{dbname}`"], ".")
    if code:
        raise ValueError(out[:500])
    with open(f, "rb") as fh:
        code, out = await run(base + [dbname], ".", timeout=300, stdin=fh)
    await m.answer("БД импортирована: " + dbname if code == 0 else "Ошибка импорта:\n" + out[:1500])


async def do_pwn(m, tmp, f, fname):
    src = tmp / "src"
    src.mkdir()
    if fname.lower().endswith(".zip"):
        safe_unzip(f, src)
        found = sorted(src.rglob("*.pwn"))
        if not found:
            raise ValueError("В архиве нет .pwn")
        main = found[0]
    elif fname.lower().endswith(".pwn"):
        main = src / Path(fname).name
        shutil.copy(f, main)
    else:
        raise ValueError("Нужен .pwn или .zip")
    inc = Path(PAWN_INCLUDE).resolve()
    code, out = await run([PAWNCC, main.name, f"-i{inc}", f"-i{main.parent}", "-d3"], main.parent)
    amx = main.with_suffix(".amx")
    await m.answer(f"pawncc код {code}\n{out[-3000:]}")
    if amx.exists():
        await m.answer_document(FSInputFile(amx))


async def do_jni(m, u, tmp, f, fname):
    if u["role"] == 0 and not JNI_PUBLIC:
        raise ValueError("Только для админов")
    if not fname.lower().endswith(".zip"):
        raise ValueError("Нужен zip")
    src = tmp / "jni_src"
    safe_unzip(f, src)
    root = next((p.parent for p in src.rglob("Android.mk")), None)
    if root is None:
        raise ValueError("Не найден Android.mk")
    if root.name == "jni":
        root = root.parent
    code, out = await run([NDK_BUILD, f"NDK_PROJECT_PATH={root}", "APP_BUILD_SCRIPT=" + str(root / "jni" / "Android.mk")],
                          root, timeout=600)
    await m.answer(f"ndk-build код {code}\n{out[-3000:]}")
    libs = root / "libs"
    if code == 0 and libs.exists():
        z = shutil.make_archive(str(tmp / "libs"), "zip", libs)
        await m.answer_document(FSInputFile(z, filename="libs.zip"))


# ---------------- admin ----------------
@r.message(Command("giveadmin", "takeadmin"))
async def admin_cmd(m: Message):
    if user(m.from_user.id)["role"] < 2:
        return
    try:
        uid = int(m.text.split()[1])
    except (IndexError, ValueError):
        return await m.answer("Формат: /giveadmin ID или /takeadmin ID")
    user(uid)
    new = 1 if m.text.startswith("/giveadmin") else 0
    q("UPDATE users SET role=? WHERE id=? AND role<2", new, uid)
    await m.answer("Готово.")


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN)
    try:
        me_ = await bot.get_me()
        cm = await bot.get_chat_member(CHANNEL, me_.id)
        if cm.status not in ("administrator", "creator"):
            logging.warning("Бот не админ канала %s — проверка подписки работать не будет!", CHANNEL)
    except Exception:
        logging.warning("Не могу проверить канал %s: добавь бота в админы канала.", CHANNEL)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(r)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
