# -*- coding: utf-8 -*-
"""
ربات تلگرامی مدیریت آپتایم InstaBox (مناسب Render رایگان)

Environment Variables:
  BOT_TOKEN   توکن ربات تلگرام (از BotFather)
  OWNER_ID    آیدی عددی شما در تلگرام (چند نفر: با کاما جدا کنید)
  SLEEP_PATH  (اختیاری، لازم نیست) پیش‌فرض: suspend (Pause رسمی InstaBox)
  PORT / RENDER_EXTERNAL_URL  را خود Render ست می‌کند

requirements.txt:  requests
"""
import os
import re
import sys
import json
import time
import uuid
import html
import traceback
import hashlib
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# ==========================================
# تنظیمات
# ==========================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_IDS = [
    int(x) for x in re.split(r"[,\s]+", os.environ.get("OWNER_ID", "").strip())
    if x.lstrip("-").isdigit()
]
PORT = int(os.environ.get("PORT", "10000"))
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
SLEEP_PATH = os.environ.get("SLEEP_PATH", "suspend").strip().strip("/")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

BASE = "https://api.instabox.sh/v1/machines"
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
POLL = 15  # فاصله چک هر ماشین (ثانیه)
TZ = timezone(timedelta(hours=3, minutes=30))  # وقت تهران
BACKUP_NAME = "instabox_state.json"

if not BOT_TOKEN or not OWNER_IDS:
    print("❌ متغیرهای محیطی BOT_TOKEN و OWNER_ID باید ست شوند.", flush=True)
    sys.exit(1)

LOCK = threading.RLock()
STATE = {"machines": {}}      # تنظیمات ماندگار
RT = {}                       # وضعیت زمان اجرا هر ماشین
PENDING = {}                  # مرحله‌ی گفتگو برای هر چت
BACKUP_MSG = None
_backup_timer = None
_last_hash = None

FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def log(msg):
    print(msg, flush=True)


# ==========================================
# منطق زمان
# ==========================================
def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def fmt_dur(sec):
    sec = max(0, int(sec))
    h, mi = sec // 3600, (sec % 3600) // 60
    if h:
        return f"{h} ساعت و {mi} دقیقه"
    return f"{mi} دقیقه"


def fmt_dt(ts):
    d = datetime.fromtimestamp(ts, TZ)
    same = d.date() == datetime.now(TZ).date()
    return d.strftime("%H:%M" if same else "%m/%d %H:%M")


def parse_ts(v):
    if not v:
        return None
    try:
        if isinstance(v, (int, float)):
            return v / 1000 if v > 1e11 else float(v)
        t = str(v).strip()
        if t.isdigit():
            return parse_ts(int(t))
        t = re.sub(r"\.(\d+)", lambda x: "." + x.group(1)[:6].ljust(6, "0"), t.replace("Z", "+00:00"))
        return datetime.fromisoformat(t).timestamp()
    except Exception:
        return None


def classify(info, ts):
    """تشخیص علت وضعیت ماشین از فیلدهای InstaBox -> (kind, متن)"""
    st = str(info.get("state") or "؟").lower()
    auto = parse_ts(info.get("autoSuspendedAt"))
    cool = parse_ts(info.get("cooldownUntil"))
    run0 = parse_ts(info.get("runStartedAt"))
    maxrun = info.get("maxRunMinutes")
    if cool and cool > ts and st != "running":
        return "cooldown", (f"⛔ سرور آن را به‌خاطر سقف زمان اجرا (Max-run) خوابانده\n"
                            f"   تا {fmt_dt(cool)} ({fmt_dur(cool - ts)} دیگر) هیچ‌راهی برای بیدارکردنش نیست")
    if st == "running":
        s = "🟢 روشن و در حال اجرا"
        if run0 and isinstance(maxrun, (int, float)) and maxrun > 0:
            end = run0 + maxrun * 60
            s += (f"\n   ⏳ سقف این اجرا حدود {fmt_dt(end)}"
                  + (f" ({fmt_dur(end - ts)} دیگر)" if end > ts else "")
                  + "؛ فقط با «استفاده‌ی واقعی» تمدید می‌شود")
        return "running", s
    if st in ("paused", "suspended"):
        if auto:
            if cool:
                return "maxrun", f"😴 توسط سرور خوابانده شد (احتمالاً سقف زمان اجرا) از {fmt_dt(auto)}"
            return "idle", f"😴 به‌خاطر بیکاری توسط سرور خوابید (از {fmt_dt(auto)})"
        return "manual", "⏸ دستی Pause شده (نه توسط سرور)"
    if st == "stopped":
        return "stopped", "⏹ دستی Stop شده (حافظه پاک است؛ فقط با Start روشن می‌شود)"
    return st, f"ℹ️ وضعیت: {esc(st)}"


def get_info(m, timeout=10):
    r = requests.get(f"{BASE}/{m['machine_id']}", headers=hdr(m), timeout=timeout)
    try:
        info = r.json()
    except Exception:
        info = {}
    return r.status_code, (info if isinstance(info, dict) else {})


def in_window(ts, s, e):
    if s == e:
        return False
    h = datetime.fromtimestamp(ts, TZ).hour
    return (s <= h < e) if s < e else (h >= s or h < e)


def next_hour_ts(ts, hour):
    dt = datetime.fromtimestamp(ts, TZ).replace(hour=hour, minute=0, second=0, microsecond=0)
    if dt.timestamp() <= ts:
        dt += timedelta(days=1)
    return dt.timestamp()


def decide(m, ts):
    """-> (desired 'on'/'off', reason, until)"""
    if m["manual_off"]:
        return "off", "manual", None
    if m["off_until"] > ts:
        return "off", "timer", m["off_until"]
    sc = m["sched"]
    if sc["enabled"] and ts >= m["skip_until"] and in_window(ts, sc["start"], sc["end"]):
        return "off", "schedule", next_hour_ts(ts, sc["end"])
    return "on", "on", None


# ==========================================
# تلگرام
# ==========================================
def tg(method, **p):
    p = {k: v for k, v in p.items() if v is not None}
    try:
        return requests.post(f"{API}/{method}", json=p, timeout=60).json()
    except Exception as e:
        return {"ok": False, "description": str(e)}


def send(chat, text, kb=None):
    r = tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
           reply_markup=kb, disable_web_page_preview=True)
    if not r.get("ok"):
        log(f"⚠️ sendMessage ناموفق: {r.get('description')}")
        # اگر مشکل از HTML بود، بدون قالب‌بندی دوباره بفرست
        plain = re.sub(r"<[^>]+>", "", text)
        r = tg("sendMessage", chat_id=chat, text=plain, reply_markup=kb,
               disable_web_page_preview=True)
        if not r.get("ok"):
            log(f"⚠️ ارسال متن ساده هم ناموفق: {r.get('description')}")
    return r


def edit(chat, mid, text, kb=None):
    r = tg("editMessageText", chat_id=chat, message_id=mid, text=text,
           parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    if not r.get("ok") and "not modified" not in str(r.get("description", "")):
        send(chat, text, kb)


def notify(text):
    for o in OWNER_IDS:
        send(o, text)


def btn(t, d):
    return {"text": t, "callback_data": d}


def esc(s):
    return html.escape(str(s))


def mask(k):
    return k if len(k) <= 10 else f"{k[:4]}…{k[-4:]}"


# ==========================================
# ذخیره‌سازی (فایل محلی + پشتیبان پین‌شده در تلگرام)
# چون دیسک Render رایگان با هر ری‌استارت پاک می‌شود
# ==========================================
def norm_machine(m):
    m.setdefault("manual_off", False)
    m.setdefault("off_until", 0)
    m.setdefault("skip_until", 0)
    sc = m.setdefault("sched", {})
    sc.setdefault("enabled", False)
    sc.setdefault("start", 1)
    sc.setdefault("end", 6)
    return m


def save_state():
    with LOCK:
        data = json.dumps(STATE, ensure_ascii=False, indent=1)
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(data)
    except Exception as e:
        log(f"⚠️ ذخیره محلی ناموفق: {e}")
    global _backup_timer
    if _backup_timer:
        _backup_timer.cancel()
    _backup_timer = threading.Timer(5, do_backup)
    _backup_timer.daemon = True
    _backup_timer.start()


def do_backup():
    global BACKUP_MSG, _last_hash
    with LOCK:
        data = json.dumps(STATE, ensure_ascii=False, indent=1).encode("utf-8")
    h = hashlib.sha256(data).hexdigest()
    if h == _last_hash:
        return
    chat = OWNER_IDS[0]
    try:
        if BACKUP_MSG:
            r = requests.post(
                f"{API}/editMessageMedia",
                data={"chat_id": chat, "message_id": BACKUP_MSG,
                      "media": json.dumps({"type": "document", "media": "attach://f"})},
                files={"f": (BACKUP_NAME, data)}, timeout=60).json()
            if r.get("ok") or "not modified" in str(r.get("description", "")):
                _last_hash = h
                return
        r = requests.post(
            f"{API}/sendDocument",
            data={"chat_id": chat, "disable_notification": "true",
                  "caption": "💾 پشتیبان تنظیمات ربات (پین شده؛ حذفش نکنید)"},
            files={"document": (BACKUP_NAME, data)}, timeout=60).json()
        if r.get("ok"):
            BACKUP_MSG = r["result"]["message_id"]
            tg("pinChatMessage", chat_id=chat, message_id=BACKUP_MSG, disable_notification=True)
            _last_hash = h
    except Exception as e:
        log(f"⚠️ پشتیبان‌گیری ناموفق: {e}")


def load_state():
    global BACKUP_MSG
    loaded = None
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception:
            loaded = None
    # پیدا کردن پیام پین‌شده‌ی پشتیبان
    r = tg("getChat", chat_id=OWNER_IDS[0])
    pm = (r.get("result") or {}).get("pinned_message") if r.get("ok") else None
    if pm and (pm.get("document") or {}).get("file_name") == BACKUP_NAME:
        BACKUP_MSG = pm["message_id"]
        if loaded is None:
            try:
                fi = tg("getFile", file_id=pm["document"]["file_id"])
                path = fi["result"]["file_path"]
                raw = requests.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{path}", timeout=30)
                loaded = raw.json()
                log("♻️ تنظیمات از پشتیبان تلگرام بازیابی شد.")
            except Exception as e:
                log(f"⚠️ بازیابی از تلگرام ناموفق: {e}")
    if loaded and isinstance(loaded.get("machines"), dict):
        STATE["machines"] = {k: norm_machine(v) for k, v in loaded["machines"].items()}


# ==========================================
# API اینستاباکس
# ==========================================
def hdr(m):
    # InstaBox برای POST/DELETE هدر Idempotency-Key می‌خواهد؛ برای هر درخواست یک کلید تازه
    return {"X-API-Key": m["api_key"], "Content-Type": "application/json",
            "Accept": "application/json", "Idempotency-Key": uuid.uuid4().hex}


def check_creds(api_key, machine_id):
    """-> (status, message)  status: ok / bad_key / bad_id / warn"""
    try:
        r = requests.get(f"{BASE}/{machine_id}",
                         headers={"X-API-Key": api_key, "Accept": "application/json"}, timeout=12)
    except Exception as e:
        return "warn", f"ارتباط با InstaBox برقرار نشد ({e})؛ ذخیره می‌شود."
    if r.status_code == 200:
        return "ok", f"اتصال موفق (وضعیت سرور: {r.json().get('state')})"
    if r.status_code in (401, 403):
        return "bad_key", "API Key اشتباه یا منقضی است."
    if r.status_code == 404:
        return "bad_id", "Machine ID پیدا نشد."
    return "warn", f"پاسخ غیرمنتظره (HTTP {r.status_code})؛ ذخیره می‌شود."


def do_sleep(m):
    """آزاد کردن lease و Pause رسمی (POST /suspend). -> (ok, متن)"""
    base, out = f"{BASE}/{m['machine_id']}", []
    try:
        r = requests.delete(f"{base}/activity-leases/keepalive", headers=hdr(m), timeout=10)
        out.append(f"lease={r.status_code}")
    except Exception:
        out.append("lease=ERR")
    ok = False
    for _ in range(2):
        try:
            r = requests.post(f"{base}/{SLEEP_PATH}", headers=hdr(m), json={}, timeout=15)
            out.append(f"{SLEEP_PATH}={r.status_code}" + ("" if r.status_code < 300 else f" {r.text[:120]}"))
            if r.status_code in (200, 202):
                ok = True
                break
        except Exception:
            out.append(f"{SLEEP_PATH}=ERR")
        time.sleep(3)
    if not ok:  # شاید از قبل خاموش بوده
        try:
            _, info = get_info(m)
            ok = str(info.get("state")).lower() != "running"
        except Exception:
            pass
    return ok, " | ".join(out)


def keepalive_step(m, rt):
    """منطق اصلی ربات + تشخیص Pause دستی/Stop/Cooldown. خروجی: ثانیه‌ی انتظار."""
    base = f"{BASE}/{m['machine_id']}"
    code, info = get_info(m)
    if code == 200:
        state = str(info.get("state") or "").lower()
        rt["api_state"] = state
        kind, _ = classify(info, time.time())
        if state != "running":
            if kind == "cooldown":
                cool = parse_ts(info.get("cooldownUntil"))
                rt["last"] = f"⏳ سرور خوابانده (Cooldown) تا {fmt_dt(cool)}"
                if not rt.get("cool_notified"):
                    rt["cool_notified"] = True
                    notify(f"⛔ ماشین «{esc(m['name'])}» به‌خاطر سقف زمان اجرا توسط سرور خوابانده شد.\n"
                           f"تا {fmt_dt(cool)} نمی‌شود بیدارش کرد؛ بعدش ربات خودش بیدارش می‌کند.")
                return max(15, min(cool - time.time() + 5, 300))
            if state in ("creating", "starting", "resuming", "stopping", "suspending"):
                rt["last"] = f"⏳ ماشین در حال تغییر وضعیت است ({state})"
                return 10
            auto = parse_ts(info.get("autoSuspendedAt"))
            if state == "stopped":
                path = "start"
            elif state in ("paused", "suspended") and not auto:
                path = "resume"   # Pause دستی با wake بیدار نمی‌شود
            else:
                path = "wake"
            log(f"⚠️ [{m['name']}] state={state} → {path}")
            wr = requests.post(f"{base}/{path}", headers=hdr(m), json={}, timeout=15)
            if (wr.status_code == 409 and path == "wake"
                    and not any(x in wr.text for x in ("cooldown", "operation_conflict"))):
                path = "resume"
                wr = requests.post(f"{base}/{path}", headers=hdr(m), json={}, timeout=15)
            if "machine_cooldown" in wr.text:
                rt["last"] = "⏳ سرور اجازه‌ی بیدارشدن نمی‌دهد (Cooldown)"
                return 60
            if wr.status_code in (200, 202, 409):
                rt["last"] = f"✅ دستور {path} ارسال شد (وضعیت: {state})"
            else:
                rt["last"] = f"❌ خطای {path}: {wr.status_code} {wr.text[:60]}"
            return 30
        if rt.get("cool_notified"):
            rt["cool_notified"] = False
            notify(f"🟢 ماشین «{esc(m['name'])}» بعد از Cooldown دوباره بیدار شد.")
        lr = requests.put(f"{base}/activity-leases/keepalive", headers=hdr(m),
                          json={"ttlSeconds": 300}, timeout=10)
        rt["last"] = ("🟢 سرور روشن است | سیگنال ضدخواب تمدید شد"
                      if lr.status_code in (200, 204) else "🟢 سرور روشن است")
        return POLL
    if code == 429:
        rt["last"] = "⏳ ریت‌لیمیت؛ ۴۰ ثانیه مکث"
        return 40
    if code in (401, 403):
        rt["last"] = "❌ API Key اشتباه یا منقضی است"
        return 60
    if code == 404:
        rt["last"] = "❌ Machine ID پیدا نشد"
        return 60
    rt["last"] = f"⚠️ پاسخ سرور: HTTP {code}"
    return POLL


def sleep_now(key):
    """خاموشی فوری: همین لحظه Pause می‌زند و صبر می‌کند تا ماشین واقعاً از حالت running خارج شود."""
    rt = RT.get(key)
    with LOCK:
        src = STATE["machines"].get(key)
        if not src or not rt:
            return False, "—"
        m = json.loads(json.dumps(src))
    rt["cmd_ts"] = time.time()
    with rt["lock"]:  # جلوی تمدید lease/ بیدارکردن هم‌زمان worker را می‌گیرد
        _, res = do_sleep(m)
        ok = False
        for _ in range(8):  # حداکثر ~۱۶ ثانیه تا تایید خوابیدن
            try:
                _, info = get_info(m, 8)
                if str(info.get("state")).lower() in ("suspended", "paused", "stopped"):
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(2)
        rt["applied"], rt["sleep_ok"] = "off", ok
        rt["last"] = (f"⛔ ماشین Pause شد ({res})" if ok
                      else f"❌ Pause تایید نشد، دوباره تلاش می‌شود ({res})")
    return ok, res


# ==========================================
# Worker هر ماشین (یک thread مستقل برای هر کدام)
# ==========================================
def start_worker(key):
    RT[key] = {"event": threading.Event(), "stop": False, "applied": None,
               "last": "—", "api_state": None, "cmd_ts": 0,
               "lock": threading.RLock()}
    threading.Thread(target=worker, args=(key,), daemon=True).start()


def poke(key, user=True):
    rt = RT.get(key)
    if rt:
        if user:
            rt["cmd_ts"] = time.time()
        rt["event"].set()


def worker(key):
    rt = RT[key]
    time.sleep(len(RT) % 5)  # کمی پراکنده‌سازی
    while not rt["stop"]:
        rt["event"].clear()
        wait = POLL
        with rt["lock"]:
            with LOCK:  # snapshot را داخل قفل ماشین بگیر تا داده‌ی قدیمی استفاده نشود
                src = STATE["machines"].get(key)
                if not src:
                    return
                m = json.loads(json.dumps(src))
            try:
                desired, reason, until = decide(m, time.time())
                prev = rt["applied"]
                if desired == "off":
                    if prev != "off" or not rt.get("sleep_ok", True):
                        ok, res = do_sleep(m)
                        rt["sleep_ok"] = ok
                        rt["last"] = (f"⛔ ماشین Pause شد ({res})" if ok
                                      else f"❌ Pause ناموفق، دوباره تلاش می‌شود ({res})")
                        rt["applied"] = "off"
                        if prev != "off" and prev is not None and time.time() - rt["cmd_ts"] > 20:
                            why = "طبق زمان‌بندی" if reason == "schedule" else "طبق تایمر"
                            notify(f"🔴 ماشین «{esc(m['name'])}» {why} خاموش شد"
                                   + (f" (تا {fmt_time(until)})" if until else ""))
                    wait = 20
                else:
                    if prev != "on":
                        rt["applied"] = "on"
                        if prev is not None and time.time() - rt["cmd_ts"] > 20:
                            notify(f"🟢 ماشین «{esc(m['name'])}» دوباره فعال شد و آپتایم از سر گرفته شد.")
                    wait = keepalive_step(m, rt)
            except requests.exceptions.RequestException as e:
                rt["last"] = f"🌐 خطای موقت ارتباط: {str(e)[:80]}"
            except Exception as e:
                rt["last"] = f"⚠️ خطا: {str(e)[:80]}"
        rt["event"].wait(wait)


# ==========================================
# نمایش‌ها (UI)
# ==========================================
def icon(m):
    return "🟢" if decide(m, time.time())[0] == "on" else "🔴"


def main_view():
    with LOCK:
        ms = list(STATE["machines"].values())
    kb = [[btn(f"{icon(m)} {m['name']}", f"m:{m['id']}")] for m in ms]
    kb.append([btn("➕ افزودن ماشین", "add")])
    text = "🤖 <b>پنل مدیریت آپتایم InstaBox</b>\n\n"
    text += ("یکی از ماشین‌ها را انتخاب کنید:" if ms
             else "هنوز ماشینی اضافه نکرده‌اید. با دکمه‌ی زیر اولین ماشین را اضافه کنید.")
    return text, {"inline_keyboard": kb}


def panel_view(key):
    with LOCK:
        src = STATE["machines"].get(key)
        if not src:
            return main_view()
        m = json.loads(json.dumps(src))
    rt = RT.get(key, {})
    ts = time.time()
    desired, reason, until = decide(m, ts)
    try:
        code, info = get_info(m, timeout=8)
        server = classify(info, ts)[1] if code == 200 else f"HTTP {code}"
    except Exception:
        server = "خطای ارتباط"
    if reason == "manual":
        bot = "🔴 خاموش (دستی) — تا زمانی که «روشن فوری» بزنید"
    elif reason == "timer":
        bot = f"🔴 خاموش تا {fmt_time(until)} (حدود {fmt_dur(until - ts)} دیگر)"
    elif reason == "schedule":
        bot = f"🔴 خاموش طبق زمان‌بندی تا {fmt_time(until)}"
    else:
        bot = "🟢 فعال — آپتایم در حال برقراری است"
    sc = m["sched"]
    sched = f"{'✅ فعال' if sc['enabled'] else '▫️ غیرفعال'} ({sc['start']:02d}:00 تا {sc['end']:02d}:00)"
    if sc["enabled"] and m["skip_until"] > ts:
        sched += f"\n   ↪️ این بازه تا {fmt_time(m['skip_until'])} نادیده گرفته شده"
    text = (
        f"🖥 <b>{esc(m['name'])}</b>\n"
        f"🆔 <code>{esc(m['machine_id'])}</code>\n"
        f"🔑 <code>{esc(mask(m['api_key']))}</code>\n"
        f"━━━━━━━━━━\n"
        f"📡 سرور: {server}\n"
        f"🤖 وضعیت ربات: {bot}\n"
        f"🌙 زمان‌بندی روزانه: {sched}\n"
        f"📝 آخرین عملیات: {esc(rt.get('last', '—'))}\n"
        f"🕒 ساعت: {fmt_time(ts)} (تهران)"
    )
    k = m["id"]
    kb = [
        [btn("⚡ روشن فوری", f"on:{k}"), btn("⛔ خاموش فوری", f"off:{k}")],
        [btn("⏱ ۱ ساعت", f"t:{k}:1"), btn("⏱ ۲ ساعت", f"t:{k}:2"), btn("⏱ ۵ ساعت", f"t:{k}:5")],
        [btn("🌙 زمان‌بندی: " + ("خاموش کن" if sc["enabled"] else "روشن کن"), f"sch:{k}"),
         btn("🕐 تغییر ساعت", f"schset:{k}")],
        [btn("🔑 ست مجدد API Key", f"setkey:{k}"), btn("🆔 ست مجدد Machine ID", f"setmid:{k}")],
        [btn("🔎 وضعیت ماشین", f"st:{k}")],
        [btn("🔄 بروزرسانی", f"m:{k}"), btn("🗑 حذف", f"del:{k}")],
        [btn("⬅️ لیست ماشین‌ها", "menu")],
    ]
    return text, {"inline_keyboard": kb}


def status_view(key):
    with LOCK:
        src = STATE["machines"].get(key)
        if not src:
            return main_view()
        m = json.loads(json.dumps(src))
    ts = time.time()
    try:
        code, info = get_info(m, timeout=10)
    except Exception as e:
        code, info = 0, {"error": str(e)[:80]}
    if code == 200:
        head = classify(info, ts)[1]
    else:
        head = f"⚠️ دریافت وضعیت ناموفق (HTTP {code})"
    raw = []
    for f in ("state", "autoSuspendedAt", "cooldownUntil", "runStartedAt", "maxRunMinutes"):
        v = info.get(f)
        t = parse_ts(v) if f.endswith("At") or f.endswith("Until") else None
        raw.append(f"{f}: {v if v not in (None, '') else '—'}" + (f"  ({fmt_dt(t)})" if t else ""))
    text = (f"🔎 <b>وضعیت ماشین «{esc(m['name'])}»</b>\n\n{head}\n\n"
            f"<pre>{esc(chr(10).join(raw))}</pre>\n"
            f"🕒 الان: {fmt_dt(ts)} (تهران)")
    kb = {"inline_keyboard": [[btn("🔄 بروزرسانی", f"st:{key}"), btn("⬅️ پنل", f"m:{key}")]]}
    return text, kb


def cancel_kb():
    return {"inline_keyboard": [[btn("❌ انصراف", "cancel")]]}


# ==========================================
# هندلرها
# ==========================================
def new_id():
    return os.urandom(3).hex()


def create_machine(name, api_key, machine_id):
    key = new_id()
    m = norm_machine({"id": key, "name": name, "api_key": api_key, "machine_id": machine_id})
    with LOCK:
        STATE["machines"][key] = m
    save_state()
    start_worker(key)
    return key


def handle_callback(cb):
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    if cb["from"]["id"] not in OWNER_IDS or "message" not in cb:
        return
    chat, mid = cb["message"]["chat"]["id"], cb["message"]["message_id"]
    parts = cb.get("data", "").split(":")
    cmd, key = parts[0], (parts[1] if len(parts) > 1 else None)
    now = time.time()

    def show_panel(delay=0):
        time.sleep(delay)
        t, kb = panel_view(key)
        edit(chat, mid, t, kb)

    if cmd in ("menu", "cancel"):
        PENDING.pop(chat, None)
        t, kb = main_view()
        edit(chat, mid, t, kb)
        return
    if cmd == "add":
        PENDING[chat] = {"step": "add_name"}
        edit(chat, mid, "➕ یک <b>نام</b> برای این ماشین بفرستید (مثلاً: سرور اصلی):", cancel_kb())
        return

    with LOCK:
        m = STATE["machines"].get(key)
    if not m:
        t, kb = main_view()
        edit(chat, mid, "⚠️ این ماشین دیگر وجود ندارد.\n\n" + t, kb)
        return

    if cmd == "m":
        show_panel()
    elif cmd == "st":
        t, kb = status_view(key)
        edit(chat, mid, t, kb)
    elif cmd == "on":
        with LOCK:
            m["manual_off"], m["off_until"] = False, 0
            sc = m["sched"]
            m["skip_until"] = (next_hour_ts(now, sc["end"])
                               if sc["enabled"] and in_window(now, sc["start"], sc["end"]) else 0)
        save_state()
        poke(key)
        show_panel(3)
    elif cmd == "off":
        with LOCK:
            m["manual_off"], m["off_until"] = True, 0
        save_state()
        edit(chat, mid, f"⏳ در حال خاموش کردن «{esc(m['name'])}» ...")
        sleep_now(key)
        poke(key, user=False)
        show_panel()
    elif cmd == "t":
        hours = float(parts[2])
        with LOCK:
            m["manual_off"], m["off_until"] = False, now + hours * 3600
        save_state()
        edit(chat, mid, f"⏳ در حال خاموش کردن «{esc(m['name'])}» برای {parts[2]} ساعت ...")
        sleep_now(key)
        poke(key, user=False)
        show_panel()
    elif cmd == "sch":
        with LOCK:
            m["sched"]["enabled"] = not m["sched"]["enabled"]
            m["skip_until"] = 0
        save_state()
        poke(key, user=False)
        show_panel(1)
    elif cmd == "schset":
        PENDING[chat] = {"step": "set_sched", "key": key}
        edit(chat, mid, "🕐 ساعت شروع و پایان خاموشی روزانه را بفرستید.\nمثال: <code>1-6</code> "
                        "(یعنی از ۱ بامداد تا ۶ صبح)\nبازه‌ی شبانه مثل <code>23-5</code> هم پشتیبانی می‌شود.",
             cancel_kb())
    elif cmd == "setkey":
        PENDING[chat] = {"step": "set_key", "key": key}
        edit(chat, mid, "🔑 <b>API Key</b> جدید را بفرستید (پیام شما بعد از دریافت حذف می‌شود):", cancel_kb())
    elif cmd == "setmid":
        PENDING[chat] = {"step": "set_mid", "key": key}
        edit(chat, mid, "🆔 <b>Machine ID</b> جدید را بفرستید (مثل <code>m_...</code>):", cancel_kb())
    elif cmd == "del":
        kb = {"inline_keyboard": [[btn("✅ بله، حذف شود", f"delc:{key}"), btn("↩️ نه", f"m:{key}")]]}
        edit(chat, mid, f"❗ ماشین «{esc(m['name'])}» از ربات حذف شود؟ (خود سرور دست نمی‌خورد)", kb)
    elif cmd == "delc":
        RT[key]["stop"] = True
        poke(key, user=False)
        with LOCK:
            STATE["machines"].pop(key, None)
        RT.pop(key, None)
        save_state()
        t, kb = main_view()
        edit(chat, mid, "🗑 حذف شد.\n\n" + t, kb)


def handle_message(msg):
    chat, uid = msg["chat"]["id"], msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    if uid not in OWNER_IDS:
        send(chat, f"⛔ دسترسی ندارید.\nآیدی شما: <code>{uid}</code>")
        return
    if text.startswith("/ping"):
        send(chat, "pong ✅")
        return
    if text.startswith("/start") or text.startswith("/menu") or text.startswith("/help"):
        PENDING.pop(chat, None)
        t, kb = main_view()
        send(chat, t, kb)
        return
    p = PENDING.get(chat)
    if not p:
        t, kb = main_view()
        send(chat, t, kb)
        return
    step = p["step"]
    secret = step in ("add_key", "add_mid", "set_key", "set_mid")
    if secret:
        tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])

    if step == "add_name":
        p["name"], p["step"] = text[:30] or "ماشین", "add_key"
        send(chat, "🔑 <b>API Key</b> را بفرستید (پیام شما بعد از دریافت حذف می‌شود):", cancel_kb())

    elif step == "add_key":
        p["api_key"], p["step"] = text, "add_mid"
        send(chat, "🆔 حالا <b>Machine ID</b> را بفرستید (مثل <code>m_...</code>):", cancel_kb())

    elif step == "add_mid":
        st, info = check_creds(p["api_key"], text)
        if st == "bad_key":
            p["step"] = "add_key"
            send(chat, f"❌ {info}\nدوباره <b>API Key</b> را بفرستید:", cancel_kb())
        elif st == "bad_id":
            send(chat, f"❌ {info}\nدوباره <b>Machine ID</b> را بفرستید:", cancel_kb())
        else:
            key = create_machine(p["name"], p["api_key"], text)
            PENDING.pop(chat, None)
            send(chat, f"✅ {info}")
            t, kb = panel_view(key)
            send(chat, t, kb)

    elif step in ("set_key", "set_mid"):
        key = p["key"]
        with LOCK:
            m = STATE["machines"].get(key)
        if not m:
            PENDING.pop(chat, None)
            return
        api_key = text if step == "set_key" else m["api_key"]
        machine_id = text if step == "set_mid" else m["machine_id"]
        st, info = check_creds(api_key, machine_id)
        if st in ("bad_key", "bad_id"):
            send(chat, f"❌ {info}\nدوباره بفرستید:", cancel_kb())
            return
        with LOCK:
            m["api_key"], m["machine_id"] = api_key, machine_id
        save_state()
        if RT.get(key):
            RT[key]["applied"] = None
        poke(key, user=False)
        PENDING.pop(chat, None)
        send(chat, f"✅ ذخیره شد. {info}")
        t, kb = panel_view(key)
        send(chat, t, kb)

    elif step == "set_sched":
        nums = re.findall(r"\d{1,2}", text.translate(FA_DIGITS))
        if len(nums) != 2 or not all(0 <= int(n) <= 23 for n in nums) or nums[0] == nums[1]:
            send(chat, "⚠️ فرمت درست نیست. مثل <code>1-6</code> بفرستید (ساعت‌ها بین ۰ تا ۲۳).", cancel_kb())
            return
        key = p["key"]
        with LOCK:
            m = STATE["machines"].get(key)
            if m:
                m["sched"].update(start=int(nums[0]), end=int(nums[1]), enabled=True)
                m["skip_until"] = 0
        save_state()
        poke(key, user=False)
        PENDING.pop(chat, None)
        send(chat, f"✅ زمان‌بندی روزانه روی {int(nums[0]):02d}:00 تا {int(nums[1]):02d}:00 (وقت تهران) فعال شد.")
        t, kb = panel_view(key)
        send(chat, t, kb)


def handle_update(u):
    chat = None
    try:
        if "callback_query" in u:
            chat = (u["callback_query"].get("message") or {}).get("chat", {}).get("id")
            handle_callback(u["callback_query"])
        elif "message" in u:
            chat = u["message"]["chat"]["id"]
            handle_message(u["message"])
    except Exception as e:
        log("⚠️ خطا در پردازش آپدیت:\n" + traceback.format_exc())
        if chat:
            PENDING.pop(chat, None)
            send(chat, f"⚠️ خطای داخلی: <code>{esc(str(e)[:200])}</code>\nدوباره /start بزنید.")


def poll_loop():
    tg("deleteWebhook")
    offset = 0
    while True:
        try:
            r = requests.post(f"{API}/getUpdates", timeout=65, json={
                "timeout": 50, "offset": offset,
                "allowed_updates": ["message", "callback_query"]}).json()
            if not r.get("ok"):
                log(f"⚠️ getUpdates: {r.get('description')} "
                    "(اگر Conflict است، یک نمونه‌ی دیگر ربات با همین توکن در حال اجراست)")
                time.sleep(5)
                continue
            for u in r["result"]:
                offset = u["update_id"] + 1
                threading.Thread(target=handle_update, args=(u,), daemon=True).start()
        except Exception as e:
            log(f"🌐 خطای polling: {e}")
            time.sleep(5)


# ==========================================
# وب‌سرور سلامت + پینگ خودکار (برای Render)
# ==========================================
class Health(BaseHTTPRequestHandler):
    def _ok(self, body=True):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if body:
            self.wfile.write("OK - InstaBox Telegram keep-alive bot is running".encode())

    def do_GET(self):
        self._ok()

    def do_HEAD(self):
        self._ok(body=False)

    def log_message(self, *args):
        pass


def run_web():
    ThreadingHTTPServer(("0.0.0.0", PORT), Health).serve_forever()


def self_ping():
    if not SELF_URL:
        return
    while True:
        time.sleep(600)
        try:
            requests.get(SELF_URL, timeout=10)
        except requests.exceptions.RequestException:
            pass


if __name__ == "__main__":
    log("🚀 InstaBox Telegram bot starting...")
    load_state()
    for k in list(STATE["machines"]):
        start_worker(k)
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=self_ping, daemon=True).start()
    t, kb = main_view()
    send(OWNER_IDS[0], "♻️ ربات راه‌اندازی شد.\n\n" + t, kb)
    run_web()
