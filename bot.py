import asyncio, html, logging, os, re, time
from datetime import datetime

import aiohttp, aiosqlite
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise SystemExit("Не задан BOT_TOKEN: добавь его в переменные окружения на bothost.ru (или в локальный .env)")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "aqrip").lstrip("@").lower()
GETGEMS_KEY = os.getenv("GETGEMS_API_KEY", "")
DB_PATH = os.getenv("DB_PATH", "bot.db")
UPDATE_EVERY = 300  # 5 минут
COOP_URL = "https://t.me/aqrip"

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nftbot")

# ───────────────────────── Эмодзи ─────────────────────────
# ключ -> обычный эмодзи (fallback). Premium ID задаются через /admin → Эмодзи
EMOJI = {
    "gem": "💎", "gift": "🎁", "chart": "📊", "down": "📉", "up": "📈", "fire": "🔥",
    "clock": "🕔", "link": "🔗", "warn": "⚠️", "ok": "✅", "star": "⭐", "money": "💰",
    "dna": "🧬", "paint": "🎨", "spark": "✨", "ton": "💠", "refresh": "🔄", "coop": "🤝",
}
EMOJI_IDS: dict[str, str] = {}

def e(key: str) -> str:
    fb = EMOJI.get(key, "•")
    eid = EMOJI_IDS.get(key)
    return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>' if eid else fb

def render(text: str) -> str:
    return re.sub(r"\{e:(\w+)\}", lambda m: e(m.group(1)), text)

# ───────────────────────── Тексты по умолчанию ─────────────────────────
DEFAULT_TEXTS = {
    "start_text": (
        "{e:gem} <b>NFT Gift Price</b>\n\n"
        "<blockquote>{e:gift} Оценю подарок за секунду:\n"
        "{e:down} Floor · {e:chart} Avg · {e:money} Примерная цена\n"
        "{e:ton} В TON, USD, EUR, RUB и др.</blockquote>\n\n"
        "{e:link} <b>Просто отправь ссылку на подарок:</b>\n"
        "<code>https://t.me/nft/PlushPepe-1234</code>"
    ),
    "bad_link": "{e:warn} <b>Не вижу ссылки на подарок.</b>\nОтправь вида <code>https://t.me/nft/PlushPepe-1234</code>",
    "coop_btn": "Сотрудничество",
}

# ───────────────────────── БД ─────────────────────────
db: aiosqlite.Connection

async def db_init():
    global db
    db = await aiosqlite.connect(DB_PATH)
    await db.executescript("""
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS emojis(k TEXT PRIMARY KEY, id TEXT);
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT, joined INTEGER, banned INTEGER DEFAULT 0, checks INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS collections(slug TEXT PRIMARY KEY, floor REAL, avg REAL, source TEXT, updated INTEGER, manual INTEGER DEFAULT 0, addr TEXT);
    """)
    await db.commit()
    async with db.execute("SELECT k,id FROM emojis") as c:
        for k, i in await c.fetchall():
            EMOJI_IDS[k] = i

async def get_setting(k, default=None):
    async with db.execute("SELECT v FROM settings WHERE k=?", (k,)) as c:
        r = await c.fetchone()
    return r[0] if r else (DEFAULT_TEXTS.get(k) if default is None else default)

async def set_setting(k, v):
    await db.execute("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    await db.commit()

async def del_setting(k):
    await db.execute("DELETE FROM settings WHERE k=?", (k,)); await db.commit()

async def touch_user(m: Message):
    u = m.from_user
    await db.execute("INSERT OR IGNORE INTO users(id,username,joined) VALUES(?,?,?)", (u.id, u.username, int(time.time())))
    await db.execute("UPDATE users SET username=? WHERE id=?", (u.username, u.id))
    await db.commit()

# ───────────────────────── Курсы ─────────────────────────
SYM = {"usd": "$", "eur": "€", "rub": "₽", "uah": "₴", "kzt": "₸"}
ALL_CUR = list(SYM)
RATES: dict[str, float] = {}
RATES_TS = 0

async def update_rates(session: aiohttp.ClientSession):
    global RATES_TS
    url = "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=" + ",".join(ALL_CUR)
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
            data = (await r.json())["the-open-network"]
        RATES.update({k: float(v) for k, v in data.items()})
        RATES_TS = int(time.time())
    except Exception as ex:
        log.warning("rates failed: %s", ex)

async def currencies() -> list[str]:
    v = await get_setting("currencies", ",".join(ALL_CUR))
    return [c for c in v.split(",") if c in SYM]

async def money(ton: float | None) -> str:
    if ton is None:
        return "—"
    out = [f"<b>{ton:,.2f} TON</b>".replace(",", " ")]
    for c in await currencies():
        if c in RATES:
            v = ton * RATES[c]
            out.append(f"{SYM[c]}{v:,.0f}" if v >= 100 else f"{SYM[c]}{v:,.2f}")
    return " · ".join(out).replace(",", " ")

# ───────────────────────── Источники цен ─────────────────────────
HDRS = {"User-Agent": "Mozilla/5.0 (compatible; NFTPriceBot/1.0)"}

async def fetch_text(session, url):
    async with session.get(url, headers=HDRS, timeout=aiohttp.ClientTimeout(total=15)) as r:
        r.raise_for_status()
        return await r.text()

async def gift_info(session, slug: str, num: str) -> dict:
    """Атрибуты подарка со страницы t.me/nft/Slug-N (модель, фон, узор + редкость)."""
    page = await fetch_text(session, f"https://t.me/nft/{slug}-{num}")
    info = {"title": slug, "attrs": {}}
    m = re.search(r'<meta property="og:title" content="([^"]+)"', page)
    if m:
        info["title"] = html.unescape(m.group(1))
    for k, v in re.findall(r"<tr><th>([^<]+)</th><td>(.*?)</td></tr>", page, re.S):
        name = re.sub(r"<.*?>", "", re.sub(r"<mark>.*?</mark>", "", v, flags=re.S)).strip()
        rar = re.search(r"<mark>([\d.,]+)%</mark>", v)
        info["attrs"][k.strip()] = (html.unescape(name), float(rar.group(1).replace(",", ".")) if rar else None)
    return info

async def floor_fragment(session, slug: str):
    """Best-effort: минимальная цена в продаже на Fragment (парсинг HTML, может ломаться)."""
    page = await fetch_text(session, f"https://fragment.com/gifts/{slug.lower()}?sort=price_asc&filter=sale")
    nums = []
    for p in re.findall(r'icon-ton">([\d\s,\.]+)<', page):
        try: nums.append(float(p.replace(",", "").replace(" ", "")))
        except ValueError: pass
    return min(nums[:10]) if nums else None

async def stats_getgems(session, addr: str):
    """Floor + avg по последним продажам через Getgems public API (проверь эндпоинты по доке)."""
    if not (GETGEMS_KEY and addr):
        return None, None
    h = {"Authorization": GETGEMS_KEY, **HDRS}
    base = "https://api.getgems.io/public-api/v1"
    floor = avg = None
    async with session.get(f"{base}/collection/stats/{addr}", headers=h) as r:
        if r.status == 200:
            d = (await r.json()).get("response", {})
            fp = d.get("floorPrice") or d.get("floor")
            floor = float(fp) / 1e9 if fp and float(fp) > 1e6 else (float(fp) if fp else None)
    async with session.get(f"{base}/nfts/history/collection/{addr}?types=sold&limit=50", headers=h) as r:
        if r.status == 200:
            items = (await r.json()).get("response", {}).get("items", [])
            prices = []
            for it in items:
                p = (it.get("typeData") or {}).get("price")
                if p: prices.append(float(p) / 1e9)
            if prices: avg = sum(prices) / len(prices)
    return floor, avg

async def refresh_collection(session, slug: str):
    async with db.execute("SELECT manual,addr,floor,avg FROM collections WHERE slug=?", (slug,)) as c:
        row = await c.fetchone()
    manual, addr, old_f, old_a = (row or (0, None, None, None))
    if manual:
        return
    floor = avg = None
    src = []
    try:
        floor, avg = await stats_getgems(session, addr)
        if floor or avg: src.append("Getgems")
    except Exception as ex:
        log.warning("getgems %s: %s", slug, ex)
    if floor is None:
        try:
            floor = await floor_fragment(session, slug)
            if floor: src.append("Fragment")
        except Exception as ex:
            log.warning("fragment %s: %s", slug, ex)
    floor = floor or old_f; avg = avg or old_a
    await db.execute(
        "INSERT INTO collections(slug,floor,avg,source,updated) VALUES(?,?,?,?,?) "
        "ON CONFLICT(slug) DO UPDATE SET floor=excluded.floor,avg=excluded.avg,source=excluded.source,updated=excluded.updated",
        (slug, floor, avg, " + ".join(src) or "кэш", int(time.time())))
    await db.commit()

async def get_collection(session, slug: str):
    async with db.execute("SELECT floor,avg,source,updated,manual FROM collections WHERE slug=?", (slug,)) as c:
        row = await c.fetchone()
    if not row or (time.time() - (row[3] or 0) > UPDATE_EVERY and not row[4]):
        await refresh_collection(session, slug)
        async with db.execute("SELECT floor,avg,source,updated,manual FROM collections WHERE slug=?", (slug,)) as c:
            row = await c.fetchone()
    return row

def rarity_mult(p):
    if p is None: return 1.0
    for lim, m in ((0.5, 2.5), (1, 2.0), (2, 1.6), (5, 1.3), (12, 1.1)):
        if p <= lim: return m
    return 1.0

# ───────────────────────── Бот ─────────────────────────
SESSION: aiohttp.ClientSession
user_r, admin_r = Router(), Router()
LINK_RE = re.compile(r"(?:https?://)?(?:t\.me/nft/|(?:www\.)?fragment\.com/gift/)([A-Za-z0-9_]+?)-(\d+)", re.I)

class IsAdmin(BaseFilter):
    async def __call__(self, ev) -> bool:
        u = ev.from_user
        return bool(u and u.username and u.username.lower() == ADMIN_USERNAME)

class BanMiddleware(BaseMiddleware):
    async def __call__(self, handler, ev, data):
        u = getattr(ev, "from_user", None)
        if u:
            async with db.execute("SELECT banned FROM users WHERE id=?", (u.id,)) as c:
                r = await c.fetchone()
            if r and r[0]:
                return
        return await handler(ev, data)

async def coop_kb(extra_rows=None):
    btn = {"text": await get_setting("coop_btn"), "url": COOP_URL, "style": "danger"}
    if "coop" in EMOJI_IDS:
        btn["icon_custom_emoji_id"] = EMOJI_IDS["coop"]
    rows = list(extra_rows or []) + [[InlineKeyboardButton(**btn)]]
    return InlineKeyboardMarkup(inline_keyboard=rows)

@user_r.message(CommandStart())
async def cmd_start(m: Message):
    await touch_user(m)
    text = render(await get_setting("start_text"))
    kb = await coop_kb()
    photo = await get_setting("start_photo", "")
    if photo:
        try:
            return await m.answer_photo(photo, caption=text, reply_markup=kb)
        except TelegramBadRequest:
            pass
    await m.answer(text, reply_markup=kb, disable_web_page_preview=True)

async def build_result(slug: str, num: str):
    info = await gift_info(SESSION, slug, num)
    floor, avg, src, upd, manual = await get_collection(SESSION, slug)
    attrs = info["attrs"]
    model = attrs.get("Model")
    mult = rarity_mult(model[1] if model else None)
    base = avg or floor
    est = max(floor or 0, (base or 0) * mult) if base else None
    lines = [f"{e('gift')} <b>{html.escape(info['title'])}</b>", ""]
    if attrs:
        a = []
        for key, em, label in (("Model", "dna", "Модель"), ("Backdrop", "paint", "Фон"), ("Symbol", "spark", "Узор")):
            if key in attrs:
                n, p = attrs[key]
                a.append(f"{e(em)} {label}: <b>{html.escape(n)}</b>" + (f" <i>({p}%)</i>" if p is not None else ""))
        lines += ["<blockquote>" + "\n".join(a) + "</blockquote>", ""]
    if est:
        lines += [f"{e('money')} <b>Примерная цена</b>", f"<blockquote>{await money(est)}\n"
                  f"<i>диапазон: {est*0.9:,.1f} – {est*1.15:,.1f} TON</i></blockquote>".replace(",", " "), ""]
    else:
        lines += [f"{e('warn')} <b>Нет данных по цене</b> для этой коллекции.", ""]
    lines += [f"{e('down')} <b>Floor:</b> {await money(floor)}", f"{e('chart')} <b>Avg:</b> {await money(avg)}", ""]
    tm = datetime.fromtimestamp(RATES_TS).strftime("%H:%M") if RATES_TS else "—"
    lines.append(f"{e('clock')} <i>Курс обновлён {tm} · данные: {html.escape(src or '—')}{' (вручную)' if manual else ''}</i>")
    lines.append("<i>Оценка приблизительная, не финансовый совет.</i>")
    kb = await coop_kb([[
        InlineKeyboardButton(text="Обновить", callback_data=f"r:{slug}:{num}",
                             **({"icon_custom_emoji_id": EMOJI_IDS["refresh"]} if "refresh" in EMOJI_IDS else {})),
        InlineKeyboardButton(text="Открыть", url=f"https://t.me/nft/{slug}-{num}"),
    ]])
    return "\n".join(lines), kb

@user_r.message(F.text.regexp(LINK_RE))
async def on_link(m: Message):
    await touch_user(m)
    slug, num = LINK_RE.search(m.text).groups()
    wait = await m.answer(f"{e('refresh')} Считаю…")
    try:
        text, kb = await build_result(slug, num)
    except Exception as ex:
        log.exception("build_result")
        return await wait.edit_text(f"{e('warn')} Не удалось получить данные подарка. Проверь ссылку.")
    await db.execute("UPDATE users SET checks=checks+1 WHERE id=?", (m.from_user.id,)); await db.commit()
    await wait.edit_text(text, reply_markup=kb, disable_web_page_preview=True)

@user_r.callback_query(F.data.startswith("r:"))
async def on_refresh(c: CallbackQuery):
    _, slug, num = c.data.split(":")
    await db.execute("UPDATE collections SET updated=0 WHERE slug=? AND manual=0", (slug,)); await db.commit()
    try:
        text, kb = await build_result(slug, num)
        await c.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
        await c.answer("Обновлено")
    except TelegramBadRequest:
        await c.answer("Без изменений")
    except Exception:
        await c.answer("Ошибка обновления", show_alert=True)

@user_r.message(F.text & ~F.text.startswith("/"), F.chat.type == "private")
async def on_other(m: Message):
    await m.answer(render(await get_setting("bad_link")))

# ───────────────────────── Админка ─────────────────────────
class S(StatesGroup):
    broadcast = State(); text_key = State(); text_val = State()
    emoji_msg = State(); emoji_key = State(); photo = State(); price = State(); ban = State()

def admin_kb():
    b = lambda t, d: InlineKeyboardButton(text=t, callback_data=d)
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("📊 Статистика", "adm:stats"), b("📣 Рассылка", "adm:bc")],
        [b("✏️ Тексты", "adm:text"), b("🌟 Премиум эмодзи", "adm:emoji")],
        [b("🖼 Картинка /start", "adm:photo"), b("💰 Цены коллекций", "adm:price")],
        [b("💱 Валюты", "adm:cur"), b("🚫 Бан/разбан", "adm:ban")],
    ])

admin_r.message.filter(IsAdmin()); admin_r.callback_query.filter(IsAdmin())

@admin_r.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())

@admin_r.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear(); await m.answer("Отменено. /admin")

@admin_r.callback_query(F.data == "adm:stats")
async def a_stats(c: CallbackQuery):
    async def one(q):
        async with db.execute(q) as cur: return (await cur.fetchone())[0] or 0
    total = await one("SELECT COUNT(*) FROM users"); day = await one(f"SELECT COUNT(*) FROM users WHERE joined>{int(time.time())-86400}")
    checks = await one("SELECT SUM(checks) FROM users"); banned = await one("SELECT COUNT(*) FROM users WHERE banned=1")
    cols = await one("SELECT COUNT(*) FROM collections")
    await c.message.answer(f"📊 <b>Статистика</b>\n\n👥 Юзеров: <b>{total}</b> (+{day} за 24ч)\n🔎 Проверок: <b>{checks}</b>\n"
                           f"🚫 Забанено: <b>{banned}</b>\n🗂 Коллекций в кэше: <b>{cols}</b>\n💠 TON: {RATES.get('usd','—')} $")
    await c.answer()

# рассылка (copy_message сохраняет форматирование, фото, премиум эмодзи)
@admin_r.callback_query(F.data == "adm:bc")
async def a_bc(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.broadcast)
    await c.message.answer("📣 Пришли сообщение для рассылки (текст/фото/видео, можно с премиум эмодзи). /cancel — отмена.")
    await c.answer()

@admin_r.message(S.broadcast)
async def a_bc_send(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    async with db.execute("SELECT id FROM users WHERE banned=0") as cur:
        ids = [r[0] for r in await cur.fetchall()]
    st = await m.answer(f"Отправляю {len(ids)}…"); ok = fail = 0
    for uid in ids:
        try:
            await bot.copy_message(uid, m.chat.id, m.message_id); ok += 1
        except TelegramRetryAfter as ex:
            await asyncio.sleep(ex.retry_after)
            try: await bot.copy_message(uid, m.chat.id, m.message_id); ok += 1
            except Exception: fail += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            fail += 1
        await asyncio.sleep(0.05)
    await st.edit_text(f"✅ Готово. Доставлено: {ok}, ошибок: {fail}")

# замена текстов
@admin_r.callback_query(F.data == "adm:text")
async def a_text(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.text_key)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=k, callback_data=f"adm:tk:{k}")] for k in DEFAULT_TEXTS]
                              + [[InlineKeyboardButton(text="↩️ Сбросить все тексты", callback_data="adm:tk:_reset")]])
    await c.message.answer("✏️ Какой текст меняем?", reply_markup=kb); await c.answer()

@admin_r.callback_query(F.data.startswith("adm:tk:"))
async def a_text_pick(c: CallbackQuery, state: FSMContext):
    k = c.data.split(":")[2]
    if k == "_reset":
        for key in DEFAULT_TEXTS: await del_setting(key)
        await state.clear(); return await c.message.answer("Тексты сброшены.")
    await state.update_data(key=k); await state.set_state(S.text_val)
    cur = await get_setting(k)
    await c.message.answer("Текущий (сырой) текст:")
    await c.message.answer(html.escape(cur), parse_mode=None)
    await c.message.answer("Пришли новый текст. Форматирование и премиум эмодзи сохранятся как есть. "
                           "Токены <code>{e:gem}</code> подставят эмодзи из реестра. /cancel — отмена.")
    await c.answer()

@admin_r.message(S.text_val)
async def a_text_save(m: Message, state: FSMContext):
    k = (await state.get_data())["key"]
    await set_setting(k, m.html_text or m.text or ""); await state.clear()
    await m.answer("✅ Сохранено. Предпросмотр:"); await m.answer(render(await get_setting(k)))

# премиум эмодзи
@admin_r.callback_query(F.data == "adm:emoji")
async def a_emoji(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.emoji_msg)
    keys = ", ".join(EMOJI)
    have = "\n".join(f"{k}: <code>{v}</code>" for k, v in EMOJI_IDS.items()) or "пока пусто"
    await c.message.answer(f"🌟 Пришли сообщение с ОДНИМ премиум эмодзи — получу его ID.\n\nКлючи: <code>{keys}</code>\n\nСейчас:\n{have}")
    await c.answer()

@admin_r.message(S.emoji_msg)
async def a_emoji_got(m: Message, state: FSMContext):
    ents = [x for x in (m.entities or []) if x.type == "custom_emoji"]
    if not ents:
        return await m.answer("Не нашёл премиум эмодзи. Пришли ещё раз или /cancel.")
    ids = [x.custom_emoji_id for x in ents]
    await state.update_data(eid=ids[0]); await state.set_state(S.emoji_key)
    await m.answer(f"ID: <code>{ids[0]}</code>\nПод каким ключом сохранить? (например <code>gem</code>). "
                   "Любой новый ключ тоже можно, используй его как <code>{e:ключ}</code>.")

@admin_r.message(S.emoji_key)
async def a_emoji_key(m: Message, state: FSMContext):
    key = re.sub(r"\W", "", (m.text or "").strip().lower())
    if not key: return await m.answer("Нужен ключ из букв/цифр.")
    eid = (await state.get_data())["eid"]
    await db.execute("INSERT INTO emojis(k,id) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET id=excluded.id", (key, eid)); await db.commit()
    EMOJI_IDS[key] = eid; EMOJI.setdefault(key, "⭐"); await state.clear()
    await m.answer(f"✅ <code>{key}</code> → {e(key)}")

# картинка для /start
@admin_r.callback_query(F.data == "adm:photo")
async def a_photo(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.photo)
    await c.message.answer("🖼 Пришли фото для /start. Напиши <code>удалить</code>, чтобы убрать. /cancel — отмена."); await c.answer()

@admin_r.message(S.photo)
async def a_photo_save(m: Message, state: FSMContext):
    if m.photo:
        await set_setting("start_photo", m.photo[-1].file_id); await m.answer("✅ Картинка сохранена.")
    elif (m.text or "").lower().startswith("удал"):
        await del_setting("start_photo"); await m.answer("✅ Картинка удалена.")
    else:
        return await m.answer("Пришли фото или «удалить».")
    await state.clear()

# ручные цены / адреса коллекций
@admin_r.callback_query(F.data == "adm:price")
async def a_price(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.price)
    await c.message.answer("💰 Форматы:\n<code>PlushPepe 12.5 11.8</code> — floor и avg вручную\n"
                           "<code>PlushPepe auto</code> — вернуть авто-режим\n"
                           "<code>addr PlushPepe EQ...</code> — адрес коллекции для Getgems\n/cancel — выход"); await c.answer()

@admin_r.message(S.price)
async def a_price_save(m: Message):
    p = (m.text or "").split()
    try:
        if p[0] == "addr":
            await db.execute("INSERT INTO collections(slug,addr) VALUES(?,?) ON CONFLICT(slug) DO UPDATE SET addr=excluded.addr", (p[1], p[2]))
        elif p[1] == "auto":
            await db.execute("UPDATE collections SET manual=0, updated=0 WHERE slug=?", (p[0],))
        else:
            await db.execute("INSERT INTO collections(slug,floor,avg,source,updated,manual) VALUES(?,?,?,?,?,1) "
                             "ON CONFLICT(slug) DO UPDATE SET floor=excluded.floor,avg=excluded.avg,source='вручную',updated=excluded.updated,manual=1",
                             (p[0], float(p[1]), float(p[2]) if len(p) > 2 else None, "вручную", int(time.time())))
        await db.commit(); await m.answer("✅ Ок. Ещё одну строку или /cancel.")
    except Exception:
        await m.answer("Не понял формат.")

# валюты
@admin_r.callback_query(F.data == "adm:cur")
async def a_cur(c: CallbackQuery):
    cur = await currencies()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=("✅ " if x in cur else "▫️ ") + x.upper(), callback_data=f"adm:c:{x}") for x in ALL_CUR]])
    await c.message.answer("💱 Валюты в выдаче:", reply_markup=kb); await c.answer()

@admin_r.callback_query(F.data.startswith("adm:c:"))
async def a_cur_toggle(c: CallbackQuery):
    x = c.data.split(":")[2]; cur = await currencies()
    cur = [i for i in cur if i != x] if x in cur else cur + [x]
    await set_setting("currencies", ",".join(i for i in ALL_CUR if i in cur))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=("✅ " if y in cur else "▫️ ") + y.upper(), callback_data=f"adm:c:{y}") for y in ALL_CUR]])
    await c.message.edit_reply_markup(reply_markup=kb); await c.answer()

# бан
@admin_r.callback_query(F.data == "adm:ban")
async def a_ban(c: CallbackQuery, state: FSMContext):
    await state.set_state(S.ban)
    await c.message.answer("🚫 Пришли <code>ban ID</code> или <code>unban ID</code>."); await c.answer()

@admin_r.message(S.ban)
async def a_ban_do(m: Message, state: FSMContext):
    try:
        act, uid = (m.text or "").split(); await db.execute("UPDATE users SET banned=? WHERE id=?", (1 if act == "ban" else 0, int(uid)))
        await db.commit(); await state.clear(); await m.answer("✅ Готово.")
    except Exception:
        await m.answer("Формат: ban 123456")

# ───────────────────────── Запуск ─────────────────────────
async def updater():
    while True:
        await update_rates(SESSION)
        async with db.execute("SELECT slug FROM collections WHERE manual=0 AND (floor IS NOT NULL OR avg IS NOT NULL OR addr IS NOT NULL)") as c:
            slugs = [r[0] for r in await c.fetchall()]
        for s in slugs:
            await refresh_collection(SESSION, s); await asyncio.sleep(1)
        await asyncio.sleep(UPDATE_EVERY)

async def main():
    global SESSION
    await db_init()
    SESSION = aiohttp.ClientSession()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(BanMiddleware()); dp.callback_query.outer_middleware(BanMiddleware())
    dp.include_router(admin_r); dp.include_router(user_r)
    await update_rates(SESSION)
    asyncio.create_task(updater())
    try:
        await dp.start_polling(bot)
    finally:
        await SESSION.close()

if __name__ == "__main__":
    asyncio.run(main())
