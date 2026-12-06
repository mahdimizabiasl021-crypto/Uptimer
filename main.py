import os
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# ==========================================
# تنظیمات از Environment Variables خوانده می‌شود
# ==========================================
API_KEY = os.environ.get("API_KEY", "").strip()
MACHINE_ID = os.environ.get("MACHINE_ID", "").strip()
PORT = int(os.environ.get("PORT", "10000"))  # Render خودش PORT را ست می‌کند
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()  # Render خودش ست می‌کند

if not API_KEY or not MACHINE_ID:
    print("❌ متغیرهای محیطی API_KEY و MACHINE_ID باید ست شوند.", flush=True)
    sys.exit(1)

BASE = "https://api.instabox.sh/v1/machines"
HEADERS = {
    "X-API-Key": API_KEY,
    "Content-Type": "application/json",
    "Accept": "application/json",
}


def log(msg):
    print(msg, flush=True)


# ------------------------------------------
# وب‌سرور کوچک برای اینکه Render سرویس را زنده بداند
# ------------------------------------------
class Health(BaseHTTPRequestHandler):
    def _ok(self, body=True):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if body:
            self.wfile.write("OK - InstaBox keep-alive bot is running".encode())

    def do_GET(self):
        self._ok()

    def do_HEAD(self):
        self._ok(body=False)

    def log_message(self, *args):
        pass  # لاگ درخواست‌های health را ساکت کن


def run_web():
    ThreadingHTTPServer(("0.0.0.0", PORT), Health).serve_forever()


# ------------------------------------------
# پینگ خودکار به آدرس عمومی سرویس (کمک برای خوابیدن Render)
# ------------------------------------------
def self_ping():
    if not SELF_URL:
        return
    while True:
        time.sleep(600)  # هر ۱۰ دقیقه
        try:
            requests.get(SELF_URL, timeout=10)
        except requests.exceptions.RequestException:
            pass


# ------------------------------------------
# ربات اصلی
# ------------------------------------------
def start_bot():
    log("=" * 50)
    log("🚀 ربات روشن نگه‌داشتن همیشگی InstaBox فعال شد.")
    log(f"🎯 ماشین هدف: {MACHINE_ID}")
    log("=" * 50)

    while True:
        try:
            res = requests.get(f"{BASE}/{MACHINE_ID}", headers=HEADERS, timeout=10)

            if res.status_code == 200:
                state = res.json().get("state")

                if state != "running":
                    log(f"⚠️ [هشدار] سرور خاموش است (وضعیت: {state})! در حال روشن کردن فوری...")
                    wake_res = requests.post(
                        f"{BASE}/{MACHINE_ID}/wake", headers=HEADERS, timeout=15
                    )
                    if wake_res.status_code in [200, 202, 409]:
                        log("✅ [موفق] دستور Wake با موفقیت ارسال شد.")
                    else:
                        log(f"❌ [خطا در Wake] کد: {wake_res.status_code} - متن: {wake_res.text}")
                    time.sleep(30)
                    continue

                lease_res = requests.put(
                    f"{BASE}/{MACHINE_ID}/activity-leases/keepalive",
                    headers=HEADERS,
                    json={"ttlSeconds": 300},
                    timeout=10,
                )
                if lease_res.status_code in [200, 204]:
                    log("🟢 [عالی] سرور در حال کار است | سیگنال ضد خواب تمدید شد.")
                else:
                    log(f"🟢 [عالی] سرور در حال کار است (وضعیت: {state}).")

            elif res.status_code == 429:
                log("⏳ [محدودیت موقت] ریت‌لیمیت شدید؛ ۴۰ ثانیه مکث...")
                time.sleep(40)
                continue

            elif res.status_code in (401, 403):
                log("❌ [خطای دسترسی] API_KEY اشتباه یا منقضی است!")
                time.sleep(60)
                continue

            elif res.status_code == 404:
                log("❌ [خطا] MACHINE_ID پیدا نشد! مقدار m_ را بررسی کنید.")
                time.sleep(60)
                continue

            else:
                log(f"⚠️ پاسخ سرور: کد HTTP {res.status_code}")

        except requests.exceptions.RequestException as err:
            log(f"🌐 [خطای موقت ارتباط]: {err}")

        time.sleep(15)


if __name__ == "__main__":
    threading.Thread(target=start_bot, daemon=True).start()
    threading.Thread(target=self_ping, daemon=True).start()
    run_web()  # thread اصلی؛ پورت را برای Render باز نگه می‌دارد
