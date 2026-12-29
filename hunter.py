#!/usr/bin/env python3
"""
صياد العطور (النسخة المجانية على GitHub Actions).
كل تشغيل (كل ٥ دقايق تقريبًا) يقرأ الرسائل الجديدة في قروبات وقنوات تلقرام اللي أنت فيها،
ويرسل لك في بوتك إذا أحد عرض عطر من قائمتك، بالنص أو بقراءة الكتابة اللي في الصورة.

المفاتيح كلها تجي من أسرار المستودع (Secrets) ولا تنكتب في الملفات:
  TG_API_ID, TG_API_HASH, TG_SESSION, BOT_TOKEN, HUNTS (اختياري)

ملاحظة: سجلات GitHub Actions في المستودع العام يقدر يشوفها أي أحد،
فالسكربت ما يطبع أسماء قروبات ولا نصوص رسائل، أرقام بس.
"""

import asyncio
import gzip
import hashlib
import html
import io
import json
import logging
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

STATE_DIR = Path(os.environ.get("STATE_DIR", "state"))
STATE_FILE = STATE_DIR / "state.json.gz"
FIRST_RUN_MINUTES = 20        # أول مرة (أو لو ضاعت الحالة) يقرأ آخر ٢٠ دقيقة بس
MAX_PER_CHAT = 200            # أقصى عدد رسائل يقرأها من القروب الواحد في التشغيل
MAX_PHOTOS_PER_RUN = 60       # سقف لقراءة الصور عشان التشغيل ما يطول
REPOST_HOURS = 24
KEEP_DAYS = 7
DEFAULT_HUNTS = [["Ambre Chromatique", "امبر كروماتيك", "عنبر كروماتيك", "كروماتيك",
                  "Chromatique", "Chromatic", "Ambre Chromatic"]]

log = logging.getLogger("hunter")


# ---------------------------------------------------------------- توحيد الكتابة والمطابقة

_AR_MARKS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_AR_MAP = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي", "ء": "",
    "ک": "ك", "گ": "ك", "ی": "ي", "ڤ": "ف", "پ": "ب",
})


def normalize(text):
    t = unicodedata.normalize("NFKC", text or "")
    t = _AR_MARKS.sub("", t).translate(_AR_MAP).lower()
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    t = re.sub(r"[^\w]+", " ", t).replace("_", " ")
    return re.sub(r"\s+", " ", t).strip()


def squash(text):
    return normalize(text).replace(" ", "")


def _distance(a, b, limit):
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        best = i
        for j, cb in enumerate(b, 1):
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            cur.append(v)
            best = min(best, v)
        if best > limit:
            return limit + 1
        prev = cur
    return prev[-1]


class Hunt:
    """الأسماء اللي تبدأ بـ ~ (مثل ~Crivelli) تلميح للصور بس: لو انقرت في صورة يجيك تنبيه "ممكن"."""
    def __init__(self, names):
        self.name = names[0]
        self.aliases = list(names)
        self.strong = [n for n in names if not n.startswith("~")]
        self.weak = [n[1:].strip() for n in names if n.startswith("~") and n[1:].strip()]

    def match_weak(self, text):
        return Hunt(self.weak).match(text, fuzzy_extra=1) if self.weak else None

    def _pairs(self):
        seen = set()
        for alias in sorted(self.strong, key=lambda a: len(squash(a)), reverse=True):
            k = squash(alias)
            if k and k not in seen:
                seen.add(k)
                yield k, alias

    def match(self, text, fuzzy_extra=0):
        """يرجّع الاسم اللي طابق أو None. fuzzy_extra يسمح بأخطاء أكثر (لقراءة الصور)."""
        norm = normalize(text)
        if not norm:
            return None
        joined = norm.replace(" ", "")
        for key, alias in self._pairs():
            if key in joined:
                return alias
        tokens = norm.split()
        for key, alias in self._pairs():
            if len(key) < 7:
                continue
            limit = (1 if len(key) < 11 else 2) + fuzzy_extra
            for i in range(len(tokens)):
                window = ""
                for j in range(i, min(i + 4, len(tokens))):
                    window += tokens[j]
                    if len(window) > len(key) + limit:
                        break
                    # الحرف الأول لازم يطابق، عشان "أروماتيك" ما تنحسب "كروماتيك"
                    if len(window) >= len(key) - limit and window[0] == key[0] \
                            and _distance(window, key, limit) <= limit:
                        return alias
        return None


def parse_hunts(text):
    hunts = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            names = [n.strip() for n in re.split(r"[,،]", line) if n.strip()]
            if names:
                hunts.append(names)
    return hunts


# ---------------------------------------------------------------- قراءة الكتابة في الصور (مجاني)

def ocr_text(image_bytes):
    """يقرأ الكتابة في الصورة بـ Tesseract (إنقليزي وعربي). يرجّع نص أو "" لو فشل."""
    try:
        import pytesseract
        from PIL import Image, ImageOps
        img = Image.open(io.BytesIO(image_bytes)).convert("L")
        if max(img.size) < 1600:
            scale = 1600 / max(img.size)
            img = img.resize((int(img.width * scale), int(img.height * scale)))
        img = ImageOps.autocontrast(img)
        texts = [pytesseract.image_to_string(img, lang="eng+ara", config="--psm 11", timeout=20)]
        texts.append(pytesseract.image_to_string(img, lang="eng", config="--psm 3", timeout=20))
        return "\n".join(texts)
    except Exception as e:
        log.warning("قراءة صورة فشلت: %s", type(e).__name__)
        return ""


# ---------------------------------------------------------------- الحالة بين التشغيلات

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(gzip.decompress(STATE_FILE.read_bytes()).decode())
        except Exception:
            log.warning("ملف الحالة تالف، أبدأ من جديد")
    return {}


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_bytes(gzip.compress(json.dumps(state, ensure_ascii=False).encode()))


# ---------------------------------------------------------------- بوت التنبيهات

class AlertBot:
    def __init__(self, token, owner_id):
        import httpx
        self.http = httpx.AsyncClient(timeout=30)
        self.url = f"https://api.telegram.org/bot{token}"
        self.owner = owner_id

    async def call(self, method, files=None, **params):
        r = await self.http.post(f"{self.url}/{method}", data=params if files else None,
                                 json=None if files else params, files=files)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method} failed")
        return data["result"]

    async def send(self, text, photo=None, to=None):
        chat_id = to or self.owner
        try:
            if photo:
                await self.call("sendPhoto", files={"photo": ("p.jpg", photo, "image/jpeg")},
                                chat_id=str(chat_id), caption=text[:1024], parse_mode="HTML")
            else:
                await self.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                                disable_web_page_preview=True)
            return True
        except Exception:
            log.error("ما قدرت أرسل رسالة (لازم المستخدم يضغط Start في البوت)")
            return False


def message_link(chat, msg_id):
    from telethon.tl.types import Channel
    username = getattr(chat, "username", None)
    if not username and getattr(chat, "usernames", None):
        username = chat.usernames[0].username
    if username:
        return f"https://t.me/{username}/{msg_id}"
    if isinstance(chat, Channel):
        return f"https://t.me/c/{chat.id}/{msg_id}"
    return None


def small_jpeg(image_bytes, size=1024):
    from PIL import Image
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img.thumbnail((size, size))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85)
    return out.getvalue()


def format_alert(hunt_name, how, chat, sender, text, msg_id):
    e = html.escape
    parts = [f"لقيت لك صيدة: <b>{e(hunt_name)}</b>",
             f"القروب: {e(getattr(chat, 'title', None) or 'قروب')}"]
    if sender is not None:
        name = " ".join(x for x in [getattr(sender, "first_name", None),
                                    getattr(sender, "last_name", None)] if x) \
            or getattr(sender, "title", None) or "بدون اسم"
        uname = getattr(sender, "username", None)
        parts.append(f"المعلن: {e(name)}" + (f" (@{e(uname)})" if uname else ""))
    parts.append(f"<i>{e(how)}</i>")
    if text.strip():
        s = text.strip()
        parts.append(e(s[:350] + ("…" if len(s) > 350 else "")))
    link = message_link(chat, msg_id)
    parts.append(f'<a href="{e(link)}">افتح الرسالة</a>' if link
                 else "هالقروب ما يعطي روابط للرسائل، افتحه وشوف آخر الرسائل.")
    return "\n".join(parts)


# ---------------------------------------------------------------- المستخدمين والأوامر
# state["users"] = {"<id>": {"name": str, "hunts": [[...]], "ok": bool, "ah": access_hash}}
# صاحب البوت (أنت) موافق عليه دايمًا. أي أحد ثاني يضغط Start يوصلك طلبه، وتوافق بـ /approve.

HELP = ("أوامري:\n/list عطورك اللي أدوّرها\n/add الاسم، اسم ثاني، اسم ثالث\n"
        "/edit رقم العطر والأسماء الجديدة: تبدّل أسماءه\n/remove رقم العطر\n/status\n\n"
        "الاسم اللي يبدأ بـ ~ يستخدم للصور بس، ويجيك معه تنبيه \"ممكن\". لا تحط اسم الماركة لحاله، يكثر التنبيهات.\n"
        "أشيّك كل ٥ دقايق تقريبًا، فالرد على الأوامر يتأخر شوي.")
OWNER_HELP = ("\n\nأوامر صاحب البوت:\n/users المشتركين\n/approve رقم الشخص: توافق على طلبه\n"
              "/kick رقم الشخص: تشيله\n/photos on أو off: قراءة الصور للكل")


def user_name(frm):
    name = " ".join(x for x in [frm.get("first_name"), frm.get("last_name")] if x) or "بدون اسم"
    return name + (f" (@{frm['username']})" if frm.get("username") else "")


async def resolve_user(client, uid, frm):
    """يجيب access_hash للشخص عشان نقدر نتأكد إنه عضو في القروب قبل ما نرسل له."""
    from telethon.tl.functions.contacts import GetContactsRequest
    try:
        if frm.get("username"):
            ent = await client.get_entity(frm["username"])
            if ent.id == uid:
                return ent.access_hash
        await client(GetContactsRequest(hash=0))
        ent = await client.get_entity(uid)
        return ent.access_hash
    except Exception:
        return None


async def handle_commands(client, bot, state, owner_id):
    try:
        updates = await bot.call("getUpdates", offset=state.get("bot_offset", 0), timeout=0,
                                 allowed_updates=["message"])
    except Exception:
        log.warning("ما قدرت أقرأ أوامر البوت")
        return
    users = state["users"]
    for u in updates:
        state["bot_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        frm = m.get("from") or {}
        uid = frm.get("id")
        if not uid or m.get("chat", {}).get("type") != "private":
            continue
        key = str(uid)
        me_owner = uid == owner_id
        user = users.get(key)
        text = (m.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()

        if not me_owner and not (user and user.get("ok")):
            if user is None:
                users[key] = {"name": user_name(frm), "hunts": [], "ok": False,
                              "username": frm.get("username")}
                await bot.send(f"{html.escape(user_name(frm))} يبي يستخدم بوت العطور.\n"
                               f"للموافقة: /approve {uid}")
                await bot.send("وصل طلبك لصاحب البوت، وبيوصلك رد لما يوافق.", to=uid)
            continue

        hunts = user["hunts"]
        if cmd in ("/start", "/help"):
            await bot.send(HELP + (OWNER_HELP if me_owner else ""), to=uid)
        elif cmd == "/list":
            rows = [f"{i}. <b>{html.escape(h[0])}</b>: {html.escape('، '.join(h[1:]))}"
                    for i, h in enumerate(hunts, 1)]
            await bot.send("\n".join(rows) or "قائمتك فاضية. أضف: /add الاسم، اسم ثاني", to=uid)
        elif cmd == "/add":
            names = [n.strip() for n in re.split(r"[,،]", arg) if n.strip()]
            if names:
                hunts.append(names)
                await bot.send(f"أضفت {html.escape(names[0])}. صار عندك {len(hunts)} عطر.", to=uid)
            else:
                await bot.send("اكتبها كذا: /add Ambre Chromatique، امبر كروماتيك، كروماتيك", to=uid)
        elif cmd == "/edit":
            num, _, rest = arg.partition(" ")
            names = [n.strip() for n in re.split(r"[,،]", rest) if n.strip()]
            if num.isdigit() and 1 <= int(num) <= len(hunts) and names:
                old = hunts[int(num) - 1]
                hunts[int(num) - 1] = names
                await bot.send(f"عدّلت {html.escape(old[0])}. صار يدوّر على: "
                               f"{html.escape('، '.join(names))}", to=uid)
            else:
                await bot.send("اكتبها كذا: /edit 1 Ambre Chromatique، امبر كروماتيك، كروماتيك\n"
                               "الرقم من /list، وبعده كل الأسماء الجديدة.", to=uid)
        elif cmd == "/remove":
            if arg.isdigit() and 1 <= int(arg) <= len(hunts):
                gone = hunts.pop(int(arg) - 1)
                await bot.send(f"حذفت {html.escape(gone[0])}.", to=uid)
            else:
                await bot.send("اكتب رقم العطر من /list، مثل: /remove 2", to=uid)
        elif cmd == "/status":
            last = state.get("last_run")
            ago = f"قبل {int((time.time() - last) / 60)} دقيقة" if last else "ما فيه"
            extra = f"\nقروبات وقنوات أتابعها: {len(state.get('last_ids', {}))}." if me_owner else ""
            await bot.send(f"شغّال. أدوّر لك {len(hunts)} عطر.\nآخر فحص: {ago}.{extra}", to=uid)
        elif me_owner and cmd == "/photos":
            if arg.lower() in ("on", "off"):
                state["photos"] = arg.lower()
                await bot.send(f"قراءة الصور: {'شغّالة' if arg.lower() == 'on' else 'طافية'}.")
            else:
                await bot.send("اكتب /photos on أو /photos off")
        elif me_owner and cmd == "/users":
            rows = [f"{k}: {html.escape(v['name'])} - {'موافق' if v.get('ok') else 'ينتظر موافقتك'}"
                    f" - {len(v['hunts'])} عطر" for k, v in users.items() if k != key]
            await bot.send("\n".join(rows) or "ما فيه أحد غيرك.")
        elif me_owner and cmd == "/approve":
            target = users.get(arg)
            if not target:
                await bot.send("اكتب رقم الشخص من /users، مثل: /approve 12345")
                continue
            ah = await resolve_user(client, int(arg), {"username": target.get("username")})
            if ah is None:
                await bot.send(f"ما قدرت أتعرف على حساب {html.escape(target['name'])}. "
                               "أضفه في جهات اتصالك في تلقرام، أو خله يحط له يوزرنيم، وبعدها /approve مرة ثانية.")
                continue
            target.update(ok=True, ah=ah)
            await bot.send(f"وافقت على {html.escape(target['name'])}. بيوصله تنبيه بس من القروبات اللي هو فيها.")
            await bot.send("تمت الموافقة. أضف عطورك بـ /add، واكتب /help تشوف الأوامر.", to=int(arg))
        elif me_owner and cmd == "/kick":
            if arg in users and arg != key:
                gone = users.pop(arg)
                await bot.send(f"شلت {html.escape(gone['name'])} من البوت.")
            else:
                await bot.send("اكتب رقم الشخص من /users، مثل: /kick 12345")


async def is_member(client, state, chat_entity, cid, uid, ah):
    """هل الشخص عضو في القروب؟ نخزّن الجواب يوم كامل. لو ما نقدر نتأكد، الجواب لا."""
    from telethon.tl.types import InputPeerUser
    cache = state.setdefault("members", {})
    k = f"{cid}:{uid}"
    hit = cache.get(k)
    if hit and time.time() - hit[1] < 86400:
        return hit[0]
    ok = False
    try:
        perms = await client.get_permissions(chat_entity, InputPeerUser(uid, ah))
        ok = bool(perms) and not perms.has_left
    except Exception:
        ok = False
    cache[k] = [ok, time.time()]
    return ok


# ---------------------------------------------------------------- التشغيل الواحد

async def run_once():
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    env = os.environ
    missing = [k for k in ("TG_API_ID", "TG_API_HASH", "TG_SESSION", "BOT_TOKEN") if not env.get(k)]
    if missing:
        sys.exit("ناقص أسرار في المستودع: " + ", ".join(missing))

    state = load_state()
    first_run = not state
    state.setdefault("last_ids", {})
    state.setdefault("seen", {})
    state.setdefault("users", {})
    now = time.time()
    state["seen"] = {k: v for k, v in state["seen"].items() if now - v < KEEP_DAYS * 86400}
    state["members"] = {k: v for k, v in state.get("members", {}).items() if now - v[1] < 86400}

    client = TelegramClient(StringSession(env["TG_SESSION"]), int(env["TG_API_ID"]), env["TG_API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        sys.exit("الجلسة (TG_SESSION) انتهت أو غلط. سوّ جلسة جديدة بـ setup.py.")
    me = await client.get_me()
    owner = str(me.id)
    users = state["users"]
    if owner not in users:
        users[owner] = {"name": "أنت", "ok": True,
                        "hunts": state.pop("hunts", None) or parse_hunts(env.get("HUNTS", "")) or DEFAULT_HUNTS}
    bot = AlertBot(env["BOT_TOKEN"], me.id)
    bot_info = await bot.call("getMe")

    await handle_commands(client, bot, state, me.id)
    # (صاحب العطر، العطر)
    hunts = [(uid, Hunt(h)) for uid, u in users.items() if u.get("ok") for h in u["hunts"]]
    photos_on = state.get("photos", "on") == "on"
    cutoff = now - FIRST_RUN_MINUTES * 60

    if first_run:
        await bot.send(f"صياد العطور اشتغل، ويراقب {len(users[owner]['hunts'])} عطر. "
                       "أشيّك كل ٥ دقايق تقريبًا. اكتب /help تشوف الأوامر.")

    chats = msgs = photo_count = alerts = 0
    async for dialog in client.iter_dialogs():
        if not (dialog.is_group or dialog.is_channel) or dialog.id == bot_info["id"]:
            continue
        top = dialog.message
        if top is None:
            continue
        cid = str(dialog.id)
        last_id = state["last_ids"].get(cid)
        if last_id is None:
            state["last_ids"][cid] = top.id
            if top.date.timestamp() < cutoff:
                continue
            last_id = 0
        if top.id <= last_id:
            continue
        chats += 1
        new_last = last_id
        batch = []
        async for msg in client.iter_messages(dialog.entity, min_id=last_id, limit=MAX_PER_CHAT):
            if last_id == 0 and msg.date.timestamp() < cutoff:
                break
            batch.append(msg)
            new_last = max(new_last, msg.id)
        state["last_ids"][cid] = max(new_last, top.id)

        groups = {}
        for msg in reversed(batch):
            if msg.out:
                continue
            key = f"g{msg.grouped_id}" if msg.grouped_id else f"m{msg.id}"
            groups.setdefault(key, []).append(msg)

        for gkey, items in groups.items():
            msgs += 1
            text = "\n".join(m.message for m in items if m.message)
            first = items[0]
            found = []  # (uid, hunt, how, photo, extra_key)
            for uid, h in hunts:
                if first.sender_id and str(first.sender_id) == uid:
                    continue  # ما ننبه الشخص على إعلانه هو
                alias = h.match(text)
                if alias:
                    found.append((uid, h, f"لقيت \"{alias}\" في النص", None, None))
            left = [(uid, h) for uid, h in hunts if not any(f[0] == uid and f[1] is h for f in found)
                    and not (first.sender_id and str(first.sender_id) == uid)]
            if left and photos_on:
                for m in [m for m in items if m.photo][:3]:
                    if photo_count >= MAX_PHOTOS_PER_RUN or not left:
                        break
                    pid = f"img:{m.photo.id}"
                    if pid in state["seen"]:
                        continue
                    state["seen"][pid] = now
                    data = await client.download_media(m, file=bytes)
                    photo_count += 1
                    if not data:
                        continue
                    seen_text = ocr_text(data)
                    jpeg = None
                    for uid, h in list(left):
                        alias = h.match(seen_text)
                        weak = None if alias else h.match_weak(seen_text)
                        if alias or weak:
                            how = ("قريت اسمه في الصورة" if alias else
                                   f"الصورة فيها \"{weak}\"، ممكن يكون هو، شيّك عليها")
                            jpeg = jpeg or small_jpeg(data)
                            found.append((uid, h, how, jpeg, f"p:{uid}:{h.name}:{m.photo.id}"))
                            left.remove((uid, h))
            if not found:
                continue

            sender = await first.get_sender()
            sender_id = getattr(sender, "id", 0)
            th = hashlib.sha1(normalize(text)[:300].encode()).hexdigest()[:12] if text.strip() else None
            chat = await first.get_chat()
            for uid, h, how, photo, extra in found:
                k = f"m:{uid}:{cid}:{gkey}:{h.name}"
                rk = f"t:{uid}:{h.name}:{sender_id}:{th}" if th else None
                if k in state["seen"]:
                    continue
                if (rk and now - state["seen"].get(rk, 0) < REPOST_HOURS * 3600) or \
                        (extra and extra in state["seen"]):
                    state["seen"][k] = now
                    continue
                if uid != owner:
                    u = users.get(uid) or {}
                    if not u.get("ah") or not await is_member(client, state, dialog.entity, cid, int(uid), u["ah"]):
                        continue  # ما نرسل لصاحبك من قروب هو مو فيه
                if await bot.send(format_alert(h.name, how, chat, sender, text, first.id), photo=photo, to=int(uid)):
                    alerts += 1
                for key in (k, rk, extra):
                    if key:
                        state["seen"][key] = now

    state["last_run"] = now
    save_state(state)
    await client.disconnect()
    log.info("checked chats=%d posts=%d photos=%d alerts=%d users=%d", chats, msgs, photo_count, alerts, len(users))



def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("telethon", "httpx", "PIL"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        text = " ".join(sys.argv[2:])
        hunts = [Hunt(h) for h in (parse_hunts(os.environ.get("HUNTS", "")) or DEFAULT_HUNTS)]
        hits = [(h.name, h.match(text)) for h in hunts if h.match(text)]
        print("طابق:" if hits else "ما طابق شي.", *[f"{n} ({a})" for n, a in hits], sep="\n  ")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "testphoto":
        text = ocr_text(Path(sys.argv[2]).read_bytes())
        hunts = [Hunt(h) for h in DEFAULT_HUNTS]
        hits = [h.name + ("" if h.match(text) else " (ممكن، من اسم الماركة)")
                for h in hunts if h.match(text) or h.match_weak(text)]
        print("OCR:", text.replace("\n", " ")[:300])
        print("عرفته:" if hits else "ما عرفت شي.", *hits, sep="\n  ")
        return
    try:
        asyncio.run(run_once())
    except SystemExit:
        raise
    except Exception as e:
        # بدون تفاصيل في السجل العام
        log.error("التشغيل فشل: %s", type(e).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
