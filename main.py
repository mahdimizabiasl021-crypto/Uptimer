import time
import requests

# ==========================================
# اطلاعات سرور اینستاباکس خود را اینجا وارد کنید
# ==========================================
API_KEY = "ibk_mua72"      # کلید API (با ibk_ شروع می‌شود)
MACHINE_ID = "m_ag"  # شناسه سرور (با m_ شروع می‌شود)

HEADERS = {
    "X-API-Key": API_KEY,
    "Content-Type": "application/json",
    "Accept": "application/json"
}

def start_bot():
    print("=" * 50)
    print("🚀 ربات روشن نگه‌داشتن همیشگی InstaBox فعال شد.")
    print(f"🎯 ماشین هدف: {MACHINE_ID}")
    print("=" * 50)

    while True:
        try:
            # ۱. استعلام وضعیت فعلی ماشین
            res = requests.get(
                f"https://api.instabox.sh/v1/machines/{MACHINE_ID}",
                headers=HEADERS,
                timeout=10
            )

            # اگر با موفقیت وضعیت سرور خوانده شد
            if res.status_code == 200:
                data = res.json()
                state = data.get("state")

                # اگر سرور خاموش، متوقف یا به حالت Sleep رفته بود
                if state != "running":
                    print(f"⚠️ [هشدار] سرور خاموش است (وضعیت: {state})! در حال روشن کردن فوری...")
                    
                    wake_res = requests.post(
                        f"https://api.instabox.sh/v1/machines/{MACHINE_ID}/wake",
                        headers=HEADERS,
                        timeout=15
                    )
                    
                    if wake_res.status_code in [200, 202, 409]:
                        print("✅ [موفق] دستور Wake با موفقیت ارسال شد و سرور روشن شد.")
                    else:
                        print(f"❌ [خطا در Wake] کد: {wake_res.status_code} - متن: {wake_res.text}")
                    
                    # ۳۰ ثانیه مکث برای رعایت لیمیت استارت
                    time.sleep(30)
                    continue

                # اگر سرور روشن است، ارسال کد ضد خواب (Activity Lease)
                else:
                    lease_res = requests.put(
                        f"https://api.instabox.sh/v1/machines/{MACHINE_ID}/activity-leases/keepalive",
                        headers=HEADERS,
                        json={"ttlSeconds": 300},
                        timeout=10
                    )
                    if lease_res.status_code in [200, 204]:
                        print(f"🟢 [عالی] سرور در حال کار است | سیگنال ضد خواب تمدید شد.")
                    else:
                        print(f"🟢 [عالی] سرور در حال کار است (وضعیت: {state}).")

            # اگر به خاطر درخواست زیاد موقتاً ریت‌لیمیت شد
            elif res.status_code == 429:
                print("⏳ [محدودیت موقت] ریت‌لیمیت شدید؛ ۴۰ ثانیه مکث...")
                time.sleep(40)
                continue

            elif res.status_code == 401 or res.status_code == 403:
                print("❌ [خطای دسترسی] کلید API شما اشتباه یا منقضی است! لطفاً API_KEY را بررسی کنید.")
                time.sleep(60)
                continue

            elif res.status_code == 404:
                print("❌ [خطا] شناسه ماشین (MACHINE_ID) پیدا نشد! لطفاً کد m_ را بررسی کنید.")
                time.sleep(60)
                continue

            else:
                print(f"⚠️ پاسخ سرور: کد HTTP {res.status_code}")

        except requests.exceptions.RequestException as err:
            print(f"🌐 [خطای موقت اینترنت/ارتباط با سرور]: {err}")

        # پایش مجدد هر ۱۵ ثانیه
        time.sleep(15)

if __name__ == "__main__":
    start_bot()
