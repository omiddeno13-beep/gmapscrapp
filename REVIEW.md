# بررسی کامل و اجرای پروژه Google Maps Deep Scrape

**تاریخ بررسی:** ۲۵ دسامبر ۲۰۲۶
**نتیجه کلی:** پروژه سالم و قابل اجراست. یک پایپ‌لاین CLI پایتونی ۴ اسکریپته است (نه وب‌اپ) که از API پولی RapidAPI نقشه‌ها را اسکرپ می‌کند. چند باگ واقعی پیدا و اصلاح شد؛ کل پایپ‌لاین بدون نیاز به کلید واقعی و بدون اینترنت (با API ساختگی) تست شد و همه تست‌ها پاس شدند. اجرای واقعی به دو چیز نیاز دارد که در این محیط نیست: کلید RapidAPI و دسترسی اینترنت به `rapidapi.com`.

---

## پروژه چیست؟

| بخش | توضیح |
|---|---|
| `scripts/scraper.py` | اسکرپر اصلی — چندکارگره (پیش‌فرض ۵)، قفل PID، چک‌پوینت اتمیک هر ۵۰ کال، `seen_ids` برای حذف تکراری، flush سطر‌به‌سطر CSV، هندلر SIGINT/SIGTERM، retry برای 429 با backoff ‏`[5,15,30,60]`، پشتیبانی `--pilot` / `--resume` / `--dry-run` / `--reset` |
| `scripts/prepare_locations.py` | ساخت `locations.json` — حالت `us-zips` (فیلتر دیتابیس ۴۲٬۷۳۵ زیپ bundled) یا `cities` (ژئوکد از Wikipedia، بعد RapidAPI؛ گرید تطبیقی ۲×۲ تا ۸×۸ بر اساس جمعیت) |
| `scripts/pilot_analyze.py` | تحلیل خروجی پایلوت: بازده هر کوئری، پراکندگی مکانی، کیفیت داده + توصیه خودکار |
| `scripts/post_filter.py` | فیلتر پس از اسکرپ: ‎`stats`‏ / ‎`sample`‏ / ‎`drop`‏ / ‎`split`‏ / ‎`undo` (پیش‌فرض dry-run، با بکاپ timestamps) |
| `data/us-zip-codes.csv` | ۴۲٬۷۳۵ زیپ US با جمعیت و lat/lng |
| `examples/` | دو کانفیگ واقعی تولیدی: سالن‌های موسیقی UK و کلینیک‌های روان‌پزشکی US |
| `references/` + `SKILL.md` | متدولوژی اسکرپ عمیق + اسکیل تعریف‌شده به‌صورت Claude Code skill |

نکته ساختاری: ریپو فقط یک فایل `google-maps-deep-scrape-main.zip` بود. محتوای آن استخراج شد و فایل‌ها به ریشه ریپو منتقل شدند تا مسیرهای `scripts/` و `data/` که در README فرض شده‌اند درست کار کنند؛ فایل zip حذف شد (محتوا داخل گیت هست).

## باگ‌های پیدا و اصلاح‌شده

1. **`scraper.py --help` و `--dry-run` بدون کلید کار نمی‌کردند (مهم).** چک `RAPIDAPI_KEY` در زمان import بود و با `sys.exit(1)` خارج می‌شد — حتی `--help` هم خطا می‌داد. به تابع `require_api_key()` منتقل شد که فقط قبل از اولین فراخوانی واقعی API صدا زده می‌شود.
2. **خطاهای شبکه/HTTP کاملاً silent بودند (مهم).** در `search_maps` همه `RequestException`ها بی‌صدا retry می‌شدند و در پایان `[]` برمی‌گشت؛ یعنی با کلید خراب یا قطع اینترنت، اسکرپ «موفق» تمام می‌شد و CSV خالی تحویل می‌داد — و هر کال ~۱۱۰ ثانیه backoff هدر می‌داد. حالا: خطاها با `[warn]`/`[error]` لاگ می‌شوند، خطاهای 4xx دائمی (به‌جز 429) فوراً متوقف و گزارش می‌شوند، و 429 همچنان backoff می‌گیرد.
3. **تقسیم بر صفر روی CSV خالی.** `post_filter stats` روی فایل فقط-هدر کرش می‌کرد؛ در `stats`/`sample`/`drop` محافظ گذاشته شد.
4. **فلگ `--queries` در `pilot_analyze` مستند شده بود ولی وجود نداشت.** اضافه شد؛ اگر با کوئری‌های داخل CSV نخواند هشدار می‌دهد.
5. **SKILL.md از کاربر می‌خواست کلیدش را بدهد تا در `~/.zshrc` نوشته شود.** اصلاح شد: کاربر باید خودش کلید را ست کند؛ «هرگز کلید را در چت نفرستید و در ریپو کامیت نکنید.»

یافته‌های جزئی باقی‌مانده (بی‌اثر، دست نخورده‌اند): چند متغیر بلااستفاده (`pops`، `pl` در `pilot_analyze`) و f-stringهای بدون placeholder که pyflakes گزارش می‌کند.

بررسی امنیتی: هیچ کلید هاردکد، `eval`/`exec`/`subprocess`/`pickle` در اسکریپت‌ها نیست؛ تنها وابستگی `requests` است. کلید فقط از environment خوانده می‌شود و `.gitignore` فایل‌های خروجی/قفل/چک‌پوینت را نادیده می‌گیرد.

## چه چیزهایی اجرا و تست شد

| تست | نتیجه |
|---|---|
| `py_compile` هر ۴ اسکریپت | ✅ |
| `scraper.py --help` بدون کلید | ✅ (قبل از اصلاح: خروج با خطا) |
| `prepare_locations.py us-zips --states PA,NJ --min-pop 5000` | ✅ ۱٬۰۰۶ لوکیشن (PA ‏۵۹۱ + NJ ‏۴۱۵)، برآورد ‎~۷٬۵۴۵ کال |
| `prepare_locations.py cities --skip-geocode` (دموی هلند: آمستردام، روتردام، اوترخت، آیندهوون، خرونینگن، ماستریخت) | ✅ ۶ شهر، گریدها ۶/۴/۴/۳/۳/۳، مجموع ۹۵ نقطه، ‎~۷۱۲ کال برآوردی |
| ژئوکد زنده از Wikipedia در این سندباکس | ❌ محیط فقط به github/npm/pypi دسترسی دارد؛ اتصال با خطای SSL رد شد. روی ماشین شما با اینترنت کار می‌کند؛ راه جایگزین `--skip-geocode` با lat/lng آماده همیشه آفلاین کار می‌کند |
| تلاش اجرای واقعی با کلید ساختگی به RapidAPI | ❌ اتصال توسط egress سندباکس بلاک شد (`SSLError`) — کد درست رفتار کرد: خطا لاگ شد، با SIGTERM ‏state ذخیره و قفل آزاد شد، خروج تمیز |
| **`tests/test_offline_pipeline.py` (۴ تست، بدون شبکه و بدون کلید واقعی)** | ✅ **همه پاس** |

تست آفلاین چه چیزی را پوشش می‌دهد: `search_maps` با فیک deterministic جایگزین می‌شود و سپس **خود اسکرپر واقعی** اجرا می‌شود — لوکیشن با `grid_dim=2` (گرید ۴ نقطه‌ای)، dedup روی `business_id` مشترک بین کوئری‌ها، حذف کسب‌وکار بسته (`is_permanently_closed`)، pagination با `offset=20` وقتی offset اول دقیقاً ۲۰ نتیجه دارد، فایل‌های ایمنی (checkpoint، seen_ids، status) و آزادشدن قفل. خروجی واقعی CSV (۱۵۰ ردیف یکتا) بعد به `pilot_analyze.py` و `post_filter.py` (`stats`، ‏`drop` درای‌ران، ‏`drop --apply`، ‏`undo`) داده می‌شود و درستی همه بررسی می‌شود. اجرا:

```bash
.venv/bin/python tests/test_offline_pipeline.py   # Ran 4 tests — OK
```

## اجرای واقعی روی ماشین شما

پیش‌نیاز: یک کلید RapidAPI از https://rapidapi.com/alexanderxbx/api/maps-data (اشتراک لازم است؛ کوتا بررسی هزینه در README هست). **کلید را در چت نفرستید** — فقط در ترمینال خودتان ست کنید.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export RAPIDAPI_KEY=your_key_here        # هرگز کامیت نکنید

# ۱) لیست لوکیشن — گزینه الف: زیپ‌های آمریکا
.venv/bin/python scripts/prepare_locations.py us-zips \
    --states "PA,NJ,DE,MD,VA" --min-pop 5000 --output locations.json

# گزینه ب: شهرها (مثلاً هلند، با lat/lng آماده ⇒ بدون نیاز به ژئوکد آنلاین)
# فایل cities.csv با ستون‌های name,population,state,lat,lng بسازید، بعد:
.venv/bin/python scripts/prepare_locations.py cities \
    --csv-in nl-cities.csv --country nl --skip-geocode --output locations.json

# ۲) کپی و کانفیگ اسکرپر — فقط بلوک CONFIG بالای فایل را ویرایش کنید:
cp scripts/scraper.py my-project.py
#   PROJECT_NAME, LOCATIONS_FILE, COUNTRY (برای هلند: "nl" — پیش‌فرض قالب "us" است!)
#   SEARCH_QUERIES (۴–۶ کوئری متعامد، ترجیحاً به زبان محلی)، PILOT_KEYS

# ۳) اول پایلوت (۱۰ لوکیشن اول یا PILOT_KEYS)، بعد تحلیل
.venv/bin/python -u my-project.py --pilot
.venv/bin/python scripts/pilot_analyze.py

# ۴) اجرای کامل + ازسرگیری بعد از توقف
.venv/bin/python -u my-project.py                 # یا nohup ... & برای ران طولانی
.venv/bin/python -u my-project.py --resume
cat my-project_run_status.txt                     # مشاهده وضعیت

# ۵) (اختیاری) فیلتر خروجی
.venv/bin/python scripts/post_filter.py stats my-project_results.csv
```

هشدارها: قبل از اجرای کامل حتماً پایلوت را ببینید (کوئری مرده یا پراکندگی مکانی عجیب همان‌جا معلوم می‌شود)؛ شرایط استفاده RapidAPI/Google و سهمیه ماهانه‌تان را چک کنید؛ برای ران‌های چندساعته روی مک، `caffeinate -dis` را دور دستور بگذارید (توضیح در `references/architecture.md`).
