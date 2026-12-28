#!/usr/bin/env python3
"""
إعداد صياد العطور، مرة وحدة، داخل GitHub Codespaces من متصفح الجوال.
  python3 setup.py

يسوي بالترتيب:
  1) يربط الـ Codespace بحسابك في GitHub (تدخل كود في صفحة github.com/login/device).
  2) يرتّب الملفات ويرفعها للمستودع.
  3) يسألك عن api_id و api_hash وتوكن البوت، ويسجّل دخولك لتلقرام.
  4) يحفظ كل المفاتيح في أسرار المستودع (Secrets) بنفسه، ويشغّل البوت أول مرة.
اكتب المفاتيح هنا بنفسك فقط. لا ترسلها لأحد ولا في أي محادثة.
"""
import asyncio
import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# توكن الـ Codespace ما يقدر يرفع ملفات الـ workflow ولا يحفظ أسرار، فنستخدم دخولك أنت
ENV = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}


def gh(*args, input_text=None, check=True):
    return subprocess.run(["gh", *args], env=ENV, input=input_text, text=True, check=check)


def login_github():
    if gh("auth", "status", "-h", "github.com", check=False).returncode == 0:
        return
    print("\n=== الخطوة ١: ربط حسابك في GitHub ===")
    print("بيطلع لك كود من ٨ حروف. انسخه، وافتح github.com/login/device في Safari وحطه هناك ووافق.")
    print("(لو سألك أي سؤال هنا، اضغط Enter)\n")
    gh("auth", "login", "-h", "github.com", "-p", "https", "-w", "-s", "workflow")


def arrange_and_push():
    print("\n=== الخطوة ٢: ترتيب الملفات ورفعها ===")
    wf = ROOT / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    if (ROOT / "github" / "hunter.yml").exists():
        shutil.move(str(ROOT / "github" / "hunter.yml"), wf / "hunter.yml")
        shutil.rmtree(ROOT / "github", ignore_errors=True)
    if (ROOT / "requirements-github.txt").exists():
        shutil.move(str(ROOT / "requirements-github.txt"), ROOT / "requirements.txt")
    (ROOT / ".gitignore").write_text("state/\n__pycache__/\n*.session\n")
    for z in ROOT.glob("*.zip"):
        z.unlink()
    git = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    subprocess.run(["git", "add", "-A"], cwd=ROOT, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Set up perfume hunter"], cwd=ROOT)
    r = subprocess.run(git + ["push", "-q"], cwd=ROOT, env=ENV)
    if r.returncode != 0:
        sys.exit("ما قدرت أرفع الملفات. شغّل setup.py مرة ثانية.")
    print("تمام، الملفات في المستودع.")


async def telegram_login():
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "telethon", "httpx"], check=True)
    import httpx
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    print("\n=== الخطوة ٣: مفاتيح تلقرام ===")
    api_id = input("api_id (أرقام من my.telegram.org): ").strip()
    api_hash = input("api_hash: ").strip()
    if not api_id.isdigit() or not api_hash:
        sys.exit("api_id لازم يكون أرقام و api_hash ما يكون فاضي. شغّل setup.py مرة ثانية.")
    token = getpass.getpass("توكن البوت من BotFather (ما يظهر وأنت تلصقه، عادي): ").strip()
    r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=30).json()
    if not r.get("ok"):
        sys.exit("توكن البوت غير صحيح. انسخه من BotFather من جديد وشغّل setup.py مرة ثانية.")
    bot_name = r["result"]["username"]

    print("\nالحين تسجيل الدخول لحسابك في تلقرام: رقم جوالك بالصيغة الدولية (+9665...)،")
    print("وبعده الكود اللي يوصلك في تطبيق تلقرام، وكلمة مرور التحقق بخطوتين لو عندك.\n")
    client = TelegramClient(StringSession(), int(api_id), api_hash)
    await client.start()
    me = await client.get_me()
    session = client.session.save()
    await client.disconnect()
    print(f"تم الدخول باسم {me.first_name}.")
    return {"TG_API_ID": api_id, "TG_API_HASH": api_hash, "BOT_TOKEN": token, "TG_SESSION": session}, bot_name


def save_secrets(secrets):
    print("\n=== الخطوة ٤: حفظ المفاتيح في أسرار المستودع ===")
    for name, value in secrets.items():
        gh("secret", "set", name, input_text=value)
    print("حفظت المفاتيح في أسرار المستودع. ما تنشاف لأحد، ولا تطلع في السجلات.")


if __name__ == "__main__":
    login_github()
    arrange_and_push()
    secrets, bot_name = asyncio.run(telegram_login())
    save_secrets(secrets)
    print(f"\nآخر شي: افتح @{bot_name} في تلقرام واضغط Start.")
    input("اضغط Enter بعد ما تضغط Start... ")
    gh("workflow", "run", "hunter.yml", check=False)
    print("\nشغّلت البوت أول مرة. خلال دقيقتين يوصلك في البوت: \"صياد العطور اشتغل\".")
    print("بعدها احذف الـ Codespace: من صفحة المستودع، Code ثم Codespaces ثم ... ثم Delete.")
