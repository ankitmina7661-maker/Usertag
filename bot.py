import asyncio
import html
import logging
import os
import re

from pyrogram import Client, filters, idle
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("usertag")


# ----------------------------------------------------------------------------
# Config (Railway Variables)
# ----------------------------------------------------------------------------
def need(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Variable missing: {name}")
    return value


API_ID = int(need("API_ID"))
API_HASH = need("API_HASH")
BOT_TOKEN = need("BOT_TOKEN")
OWNER_ID = int(need("OWNER_ID"))
DELAY = float(os.environ.get("DELAY", "2"))  # har tag message ke beech seconds
PER_PAGE = 8


def collect_strings():
    """STRING se shuru hone wale sab variables (STRING_SESSION, STRING2, ...).
    Ek variable me comma se alag karke kai strings bhi daal sakte ho."""
    found = []
    for key in sorted(os.environ):
        if key.upper().startswith("STRING"):
            for part in re.split(r"[,\s]+", os.environ[key].strip()):
                if len(part) > 50 and part not in found:
                    found.append(part)
    return found


# ----------------------------------------------------------------------------
# Accounts
# ----------------------------------------------------------------------------
class Account:
    def __init__(self, idx, string):
        self.idx = idx
        self.client = Client(
            f"user_{idx}",
            api_id=API_ID,
            api_hash=API_HASH,
            session_string=string,
            in_memory=True,
            no_updates=True,
            parse_mode=ParseMode.HTML,
        )
        self.lock = asyncio.Lock()
        self.user_id = None
        self.name = f"String #{idx + 1}"
        self.username = None
        self.connected = False
        self.error = None

    async def connect(self):
        async with self.lock:
            if self.connected:
                return True
            try:
                await self.client.start()
                me = await self.client.get_me()
                self.user_id = me.id
                full = " ".join(x for x in (me.first_name, me.last_name) if x)
                self.name = full.strip() or self.name
                self.username = me.username
                self.connected = True
                self.error = None
                BY_USER[self.user_id] = self
                log.info("Connected: %s (%s)", self.name, self.user_id)
                return True
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                log.error("Connect failed for string #%s: %s", self.idx + 1, self.error)
                try:
                    await self.client.stop()
                except Exception:
                    pass
                self.connected = False
                return False

    async def disconnect(self):
        async with self.lock:
            job = JOBS.get(self.user_id)
            if job:
                job["stop"] = True
            if self.connected:
                try:
                    await self.client.stop()
                except Exception as e:
                    log.warning("Stop error: %s", e)
                self.connected = False
                log.info("Disconnected: %s (%s)", self.name, self.user_id)


ACCOUNTS = []
BY_USER = {}  # telegram user id -> Account
STATE = {}  # user id -> dict (group select state)
JOBS = {}  # user id -> {"stop": bool, "task": Task}

bot = Client(
    "usertag_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    parse_mode=ParseMode.HTML,
)


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
async def safe_edit(msg, text, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except Exception as e:
        log.debug("edit skipped: %s", e)


def short(text, n=30):
    text = str(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def make_mention(u):
    if u.username:
        return f"@{u.username}"
    name = " ".join(x for x in (u.first_name, u.last_name) if x).strip() or "User"
    return f'<a href="tg://user?id={u.id}">{html.escape(name)}</a>'


def panel():
    lines = ["🔐 <b>Strings Panel</b>", ""]
    rows = []
    if not ACCOUNTS:
        lines.append("Koi STRING variable add nahi hai.")
    for a in ACCOUNTS:
        if a.connected:
            icon = "🟢"
        elif a.user_id:
            icon = "🔴"
        else:
            icon = "❌"
        uname = f" (@{a.username})" if a.username else ""
        uid = f" — <code>{a.user_id}</code>" if a.user_id else ""
        lines.append(f"{a.idx + 1}. {icon} {html.escape(a.name)}{html.escape(uname)}{uid}")
        if not a.user_id and a.error:
            lines.append(f"    ⚠️ <code>{html.escape(short(a.error, 90))}</code>")
        label = "🔴 Disconnect" if a.connected else "🟢 Connect"
        rows.append(
            [InlineKeyboardButton(f"{label} • {short(a.name, 22)}", callback_data=f"tg|{a.idx}")]
        )
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="panel")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def groups_markup(groups, page):
    total_pages = max(1, (len(groups) + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    chunk = groups[page * PER_PAGE:(page + 1) * PER_PAGE]
    rows = [
        [InlineKeyboardButton(short(title, 40) or "Group", callback_data=f"sel|{cid}")]
        for cid, title in chunk
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"pg|{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"pg|{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
    return InlineKeyboardMarkup(rows), page


CANCEL_MARKUP = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]])
STOP_MARKUP = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop", callback_data="stop")]])


# ----------------------------------------------------------------------------
# Tagging job
# ----------------------------------------------------------------------------
async def run_tag(acc, uid, chat_id, title, text_html, status, job):
    client = acc.client
    sent = 0
    failed = 0
    streak = 0
    last_error = ""
    total = 0
    safe_title = html.escape(title)
    try:
        members = []
        async for mem in client.get_chat_members(chat_id):
            u = mem.user
            if not u or u.is_bot or u.is_deleted or u.id == acc.user_id:
                continue
            members.append(u)
        total = len(members)
        if total == 0:
            await safe_edit(status, "⚠️ Is group me tag karne layak koi member nahi mila.")
            return

        await safe_edit(
            status,
            f"🚀 <b>{safe_title}</b>\nTagging shuru: {total} members",
            STOP_MARKUP,
        )

        aborted = False
        for i, u in enumerate(members, 1):
            if job["stop"]:
                break
            text = f"{text_html}\n{make_mention(u)}"
            while True:
                try:
                    await client.send_message(
                        chat_id,
                        text,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    sent += 1
                    streak = 0
                    break
                except FloodWait as e:
                    await asyncio.sleep(e.value + 1)
                    if job["stop"]:
                        break
                except Exception as e:
                    failed += 1
                    streak += 1
                    last_error = f"{type(e).__name__}: {e}"
                    log.warning("send failed: %s", last_error)
                    break
            if streak >= 5:
                aborted = True
                break
            if i % 10 == 0:
                await safe_edit(
                    status,
                    f"🚀 <b>{safe_title}</b>\nSent: {sent}/{total} | Failed: {failed}",
                    STOP_MARKUP,
                )
            await asyncio.sleep(DELAY)

        if aborted:
            head = "❌ Lagatar errors aaye, tagging band."
        elif job["stop"]:
            head = "🛑 Tagging roki gayi."
        else:
            head = "✅ Tagging complete."
        final = f"{head}\n<b>{safe_title}</b>\nSent: {sent}/{total} | Failed: {failed}"
        if aborted and last_error:
            final += f"\n<code>{html.escape(short(last_error, 120))}</code>"
        await safe_edit(status, final)
    except Exception as e:
        log.exception("tag job error")
        await safe_edit(
            status,
            f"❌ Error: <code>{html.escape(short(f'{type(e).__name__}: {e}', 200))}</code>\n"
            f"Sent: {sent}/{total} | Failed: {failed}",
        )
    finally:
        JOBS.pop(uid, None)
        STATE.pop(uid, None)


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------
@bot.on_message(filters.private & filters.command("start"))
async def start_cmd(_, m):
    uid = m.from_user.id
    if uid == OWNER_ID:
        text, markup = panel()
        await m.reply(
            text + "\n\nUser tag karne ke liye /usertag bhejo (agar aapki string add hai).",
            reply_markup=markup,
        )
    elif uid in BY_USER:
        await m.reply("👋 Namaste!\n\nGroup me members tag karne ke liye /usertag bhejo.")
    else:
        await m.reply("❌ Aap is bot ko use nahi kar sakte. Aapki string add nahi hai.")


@bot.on_message(filters.private & filters.command("strings"))
async def strings_cmd(_, m):
    if m.from_user.id != OWNER_ID:
        await m.reply("❌ Ye command sirf owner ke liye hai.")
        return
    text, markup = panel()
    await m.reply(text, reply_markup=markup)


@bot.on_message(filters.private & filters.command("cancel"))
async def cancel_cmd(_, m):
    uid = m.from_user.id
    job = JOBS.get(uid)
    if job:
        job["stop"] = True
    STATE.pop(uid, None)
    await m.reply("❌ Cancel kar diya.")


@bot.on_message(filters.private & filters.command("usertag"))
async def usertag_cmd(_, m):
    uid = m.from_user.id
    acc = BY_USER.get(uid)
    if not acc:
        await m.reply("❌ Aap is bot ko use nahi kar sakte. Aapki string add nahi hai.")
        return
    if not acc.connected:
        await m.reply("🔴 Aapka account abhi disconnected hai. Owner se connect karwao.")
        return
    if uid in JOBS:
        await m.reply("⚠️ Ek tagging pehle se chal rahi hai. Rokne ke liye /cancel bhejo.")
        return

    wait = await m.reply("⏳ Aapke groups load ho rahe hain...")
    groups = []
    try:
        async for d in acc.client.get_dialogs():
            c = d.chat
            if c.type in (ChatType.GROUP, ChatType.SUPERGROUP):
                groups.append((c.id, c.title or str(c.id)))
    except Exception as e:
        await safe_edit(
            wait, f"❌ Groups load nahi hue: <code>{html.escape(short(str(e), 150))}</code>"
        )
        return

    if not groups:
        await safe_edit(wait, "⚠️ Aapke account me koi group nahi mila.")
        return

    STATE[uid] = {"groups": groups, "chat_id": None, "title": None, "waiting": False}
    markup, _page = groups_markup(groups, 0)
    await safe_edit(wait, "📋 <b>Group select karo:</b>", markup)


async def _waiting(_, __, m):
    u = m.from_user
    if not u:
        return False
    st = STATE.get(u.id)
    return bool(st and st.get("waiting"))


is_waiting = filters.create(_waiting)


@bot.on_message(filters.private & filters.text & ~filters.regex(r"^/") & is_waiting)
async def got_message(_, m):
    uid = m.from_user.id
    st = STATE.get(uid)
    acc = BY_USER.get(uid)
    if not st or not acc:
        return
    if not acc.connected:
        STATE.pop(uid, None)
        await m.reply("🔴 Aapka account disconnected hai. Owner se connect karwao.")
        return
    if uid in JOBS:
        await m.reply("⚠️ Ek tagging pehle se chal rahi hai.")
        return

    text_html = m.text.html
    if len(text_html) > 3500:
        await m.reply("⚠️ Message bahut bada hai. Chhota message bhejo.")
        return

    st["waiting"] = False
    status = await m.reply("⏳ Members fetch ho rahe hain...", reply_markup=STOP_MARKUP)
    job = {"stop": False}
    JOBS[uid] = job
    job["task"] = asyncio.create_task(
        run_tag(acc, uid, st["chat_id"], st["title"], text_html, status, job)
    )


# ----------------------------------------------------------------------------
# Buttons
# ----------------------------------------------------------------------------
@bot.on_callback_query()
async def callbacks(_, q):
    uid = q.from_user.id
    data = q.data or ""

    if data == "noop":
        await q.answer()
        return

    # Owner panel
    if data == "panel" or data.startswith("tg|"):
        if uid != OWNER_ID:
            await q.answer("❌ Ye sirf owner ke liye hai.", show_alert=True)
            return
        if data.startswith("tg|"):
            try:
                acc = ACCOUNTS[int(data.split("|", 1)[1])]
            except (ValueError, IndexError):
                await q.answer("Invalid button.", show_alert=True)
                return
            await q.answer("⏳ Please wait...")
            if acc.connected:
                await acc.disconnect()
            else:
                await acc.connect()
        else:
            await q.answer()
        text, markup = panel()
        await safe_edit(q.message, text, markup)
        return

    # Baaki sab sirf authorized users ke liye
    acc = BY_USER.get(uid)
    if not acc:
        await q.answer("❌ Aap authorized nahi ho.", show_alert=True)
        return

    if data == "cancel":
        STATE.pop(uid, None)
        await q.answer("Cancel")
        await safe_edit(q.message, "❌ Cancel kar diya.")
        return

    if data == "stop":
        job = JOBS.get(uid)
        if job:
            job["stop"] = True
            await q.answer("🛑 Rok raha hoon...")
        else:
            await q.answer("Koi tagging nahi chal rahi.")
        return

    st = STATE.get(uid)
    if not st:
        await q.answer("Session expire ho gaya. /usertag dobara bhejo.", show_alert=True)
        return

    if data.startswith("pg|"):
        try:
            page = int(data.split("|", 1)[1])
        except ValueError:
            await q.answer()
            return
        markup, _page = groups_markup(st["groups"], page)
        await q.answer()
        await safe_edit(q.message, "📋 <b>Group select karo:</b>", markup)
        return

    if data.startswith("sel|"):
        try:
            cid = int(data.split("|", 1)[1])
        except ValueError:
            await q.answer()
            return
        title = None
        for gid, gtitle in st["groups"]:
            if gid == cid:
                title = gtitle
                break
        if title is None:
            await q.answer("Group nahi mila. /usertag dobara bhejo.", show_alert=True)
            return
        if not acc.connected:
            await q.answer("🔴 Aapka account disconnected hai.", show_alert=True)
            return
        if uid in JOBS:
            await q.answer("Tagging pehle se chal rahi hai.", show_alert=True)
            return
        st["chat_id"] = cid
        st["title"] = title
        st["waiting"] = True
        await q.answer()
        await safe_edit(
            q.message,
            f"✅ Group: <b>{html.escape(title)}</b>\n\n"
            "✍️ Ab wo message bhejo jo har member ke sath tag karke bheja jayega.\n"
            "Cancel ke liye /cancel.",
            CANCEL_MARKUP,
        )
        return

    await q.answer()


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
async def main():
    strings = collect_strings()
    if not strings:
        log.warning("Koi STRING variable nahi mila.")
    for i, s in enumerate(strings):
        ACCOUNTS.append(Account(i, s))

    await bot.start()
    me = await bot.get_me()
    log.info("Bot started: @%s", me.username)

    for acc in ACCOUNTS:
        await acc.connect()

    await idle()

    for acc in ACCOUNTS:
        await acc.disconnect()
    await bot.stop()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
