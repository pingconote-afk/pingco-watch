"""
銀山溫泉空房檢查（銀山溫泉組合網站 + 樂天 + Jalan）
- 檢查指定日期範圍每晚、指定人數的空房
- 以「來源 × 日期 × 人數 × 旅館」為單位追蹤：
    🆕 新出現空房 → 寄信通知一次
    ❌ 之前有、現在沒了 → 寄信通知一次
    同樣的空房持續存在 → 不重複寄信
- 樂天 / Jalan 每次要查很多頁，每 OTA_EVERY_MINUTES 分鐘才查一次，並同時開 OTA_WORKERS 個網頁；
  組合網站則每次觸發都查
- 只用 Python 標準函式庫，不需要安裝任何套件

環境變數（在 GitHub Secrets 設定）：
  GMAIL_USER          寄件的 Gmail 帳號
  GMAIL_APP_PASSWORD  Gmail「應用程式密碼」（16 碼，不是登入密碼）
  MAIL_TO             收件人，可填多個、用逗號分隔（可省略，預設 = GMAIL_USER）
  TEST_EMAIL          設為 1 時只寄一封測試信
  FORCE_OTA           設為 1 時這次一定查樂天 / Jalan（測試用）
"""

import datetime as dt
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import threading
from email.mime.text import MIMEText
from html import unescape
from pathlib import Path

# ===== 可以自行修改的設定 =====
START = dt.date(2027, 3, 1)
END = dt.date(2027, 3, 2)
PEOPLE = [2, 4]        # 1 間房住幾個人（三個來源都查）
MULTI_ROOMS = []  # 樂天 / Jalan 另外查「每間幾人 × 幾間」，例如 (2, 2) = 2 名×2 間；不要就改成 []
ONLY_INNS = []          # 例如 ["能登屋", "藤屋"]；空的 = 全部都通知（部分比對，寫關鍵字即可）
NOTIFY_GONE = True      # True = 之前通知過的空房消失時也寄信
# 以下三項可以不改程式，直接在 GitHub 的 Settings → Secrets and variables → Actions → Variables
# 用 CHECK_RAKUTEN / CHECK_JALAN（true / false）和 OTA_EVERY_MINUTES（數字）開關；沒設定就用這裡的預設值
CHECK_PORTAL = True     # 銀山溫泉組合網站（一定會查）
CHECK_RAKUTEN = True   # 樂天（預設關, False）
CHECK_JALAN = True      # Jalan（開, True）
OTA_EVERY_MINUTES = 10  # 樂天 / Jalan 多久查一次（分鐘）
OTA_WORKERS = 3         # 樂天 / Jalan 同時開幾個網頁（越大越快，但越容易被擋；建議 2～3）

# 樂天的旅館編號（hotel.travel.rakuten.co.jp/hotelinfo/plan/編號）
RAKUTEN_HOTELS = {
    "52933": "旅館松本",
    "176672": "旅籠いとうや",
    "68602": "旅館藤屋",
    "184539": "本館古勢起屋",
    "111235": "古勢起屋別館",
    "137447": "古山閣",
    "111234": "仙峡の宿 銀山荘",
    "135388": "滝と蕎麦の宿 瀧見舘",
    "166139": "御宿 やなだ屋",
}
# Jalan 的旅館編號（www.jalan.net/yad編號/）
JALAN_HOTELS = {
    "319755": "旅館 永澤平八",
    "331048": "昭和館",
    "321441": "能登屋旅館",
    "313120": "旅館 松本",
    "314994": "仙峡の宿 銀山荘",
    "380332": "御宿 やなだ屋",
    "323816": "本館古勢起屋",
    "373763": "古勢起屋別館",
}
# =============================



def _env_bool(name, default):
    v = (os.environ.get(name) or "").strip().lower()
    if v in ("1", "true", "yes", "on", "開"):
        return True
    if v in ("0", "false", "no", "off", "關"):
        return False
    return default


CHECK_RAKUTEN = _env_bool("CHECK_RAKUTEN", CHECK_RAKUTEN)
CHECK_JALAN = _env_bool("CHECK_JALAN", CHECK_JALAN)
try:
    OTA_EVERY_MINUTES = int(os.environ.get("OTA_EVERY_MINUTES") or OTA_EVERY_MINUTES)
except ValueError:
    pass

PORTAL_URL = "https://www.nj-yoyaku.net/portal/search?date={date}&nz={nz}&pref=6&area=0&onse=10&city=0"
PORTAL_NONE = "表示できるプランがございません"
RAKUTEN_URL = ("https://hotel.travel.rakuten.co.jp/hotelinfo/plan/{hid}"
               "?f_nen1={y}&f_tuki1={m}&f_hi1={d}&f_nen2={y2}&f_tuki2={m2}&f_hi2={d2}"
               "&f_heya_su={rooms}&f_otona_su={nz}")
RAKUTEN_NONE = "ご指定の条件での空室が見つかりませんでした"
JALAN_URL = ("https://www.jalan.net/yad{hid}/plan/"
             "?stayYear={y}&stayMonth={m}&stayDay={d}&stayCount=1&roomCount={rooms}&adultNum={nz}")
JALAN_NONE = "設定された条件でご利用できるプランがないか"
PORTAL_MAX_FAILS_IN_ROW = 3  # 組合網站連續失敗幾次就跳過這一輪剩下的日期
BUSY_MSG = "込み合っております"  # 「伺服器目前非常擁擠」頁面
# 判斷「沒有空房」時也接受的其他說法（比對前會先去掉 HTML 標籤和空白）
NONE_EXTRA = ["ご利用できるプランがない", "予約受付を停止", "空室が見つかりませんでした",
              "該当するプランがありません"]

STATE_FILE = Path(__file__).with_name("last_hits.json")
WEEKDAY = "一二三四五六日"
TW = dt.timezone(dt.timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
SOURCE_NAME = {"portal": "組合網站", "rakuten": "樂天", "jalan": "Jalan"}


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja,zh-TW;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            header_cs = r.headers.get_content_charset()
    except urllib.error.HTTPError as e:
        # Jalan 沒有可訂方案時可能回 404，但頁面裡仍有說明文字 → 照樣讀內容判斷
        if e.code == 404:
            raw = e.read()
            header_cs = e.headers.get_content_charset() if e.headers else None
        else:
            raise
    return decode_html(raw, header_cs)


def decode_html(raw: bytes, header_cs: str | None = None) -> str:
    """依序嘗試：伺服器宣告的編碼 → 網頁 meta 宣告的編碼 → UTF-8 → Shift_JIS(cp932) → EUC-JP，
    用第一個能「完整」解讀的；都不行就選亂碼最少的。"""
    cands = []
    if header_cs:
        cands.append(header_cs)
    for m in re.finditer(rb'charset=["\']?([A-Za-z0-9_\-]+)', raw[:5000]):
        cands.append(m.group(1).decode("ascii", "ignore"))
    cands += ["utf-8", "cp932", "euc_jp"]
    seen, order = set(), []
    for c in cands:
        c = c.lower()
        if c in ("shift_jis", "sjis", "x-sjis", "shift-jis", "windows-31j", "ms932"):
            c = "cp932"
        if c not in seen:
            seen.add(c)
            order.append(c)
    best, best_bad = None, None
    for c in order:
        try:
            return raw.decode(c)
        except LookupError:
            continue
        except UnicodeDecodeError:
            text = raw.decode(c, errors="replace")
            bad = text.count("\ufffd")
            if best_bad is None or bad < best_bad:
                best, best_bad = text, bad
    return best if best is not None else raw.decode("utf-8", errors="replace")


_log_lock = threading.Lock()


def warn(msg: str) -> None:
    with _log_lock:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()


def plain_text(html: str) -> str:
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    return re.sub(r"[\s\u3000]+", "", text)


def page_hint(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.S | re.I)
    title = unescape(m.group(1)).strip() if m else "（無標題）"
    return f"標題：{title[:60]}｜開頭文字：{plain_text(html)[:80]}"


def inn_names(html: str) -> list[str]:
    names = re.findall(r"<h1[^>]*>(.*?)</h1>", html, flags=re.S | re.I)
    names = [unescape(re.sub(r"<[^>]+>", "", n)).strip() for n in names]
    return list(dict.fromkeys(n for n in names if n))


def wanted(inn: str) -> bool:
    if not ONLY_INNS:
        return True
    norm = lambda s: re.sub(r"[\s　]", "", s)
    return any(norm(w) in norm(inn) for w in ONLY_INNS)


def key(s: dict) -> str:
    return f"{s['source']}|{s['date']}|{s['people']}|{s.get('rooms', 1)}|{s['inn']}"


def dates():
    d = START
    while d <= END:
        yield d
        d += dt.timedelta(days=1)


def check_portal(slots, failed):
    combos = [(d, nz) for d in dates() for nz in PEOPLE]
    fails_in_row = 0
    for i, (d, nz) in enumerate(combos):
        url = PORTAL_URL.format(date=d.isoformat(), nz=nz)
        try:
            html = fetch(url)
            fails_in_row = 0
        except Exception as e:
            warn(f"[WARN] 組合網站 {d} {nz}名 查詢失敗: {e}")
            failed.add(("portal", d.isoformat(), nz, 1, None))
            fails_in_row += 1
            if fails_in_row >= PORTAL_MAX_FAILS_IN_ROW:
                # 網站可能暫時掛掉：剩下的日期全部當作「查詢失敗」（沿用上次狀態），不再一頁一頁等
                for d2, nz2 in combos[i + 1:]:
                    failed.add(("portal", d2.isoformat(), nz2, 1, None))
                warn(f"[WARN] 組合網站連續 {fails_in_row} 次查詢失敗，可能暫時無法連線，這次跳過剩下的 "
                     f"{len(combos) - i - 1} 項（下次會自動再試）")
                return
            time.sleep(2)
            continue
        if PORTAL_NONE not in html:
            for inn in inn_names(html) or ["（旅館名稱解析失敗）"]:
                if wanted(inn):
                    s = {"source": "portal", "date": d.isoformat(), "people": nz, "rooms": 1, "inn": inn, "url": url}
                    slots[key(s)] = s
        time.sleep(1)


def check_ota(source, hotels, url_tmpl, none_msg, slots, failed):
    stats = {"none": 0, "hit": 0, "fail": 0}
    tasks = []
    for hid, inn in hotels.items():
        if not wanted(inn):
            continue
        for d in dates():
            d2 = d + dt.timedelta(days=1)
            for nz, rooms in [(p, 1) for p in PEOPLE] + list(MULTI_ROOMS):
                url = url_tmpl.format(hid=hid, y=d.year, m=d.month, d=d.day,
                                      y2=d2.year, m2=d2.month, d2=d2.day, nz=nz, rooms=rooms)
                tasks.append((inn, d, nz, rooms, url))

    hinted = {}

    def one(task):
        inn, d, nz, rooms, url = task
        tag = f"{nz}名" + (f"×{rooms}間" if rooms > 1 else "")
        try:
            html = fetch(url)
            for wait in (5, 15):  # 「伺服器擁擠」頁面 → 等一下再試，最多 2 次
                if BUSY_MSG not in html:
                    break
                time.sleep(wait)
                html = fetch(url)
        except Exception as e:
            warn(f"[WARN] {SOURCE_NAME[source]} {inn} {d} {tag} 查詢失敗: {e}")
            time.sleep(2)
            return task, "fail"
        finally:
            time.sleep(0.7)  # 每個執行緒之間仍保留間隔，對網站客氣一點
        text = plain_text(html)
        if none_msg in html or re.sub(r"[\s\u3000]+", "", none_msg) in text or any(x in text for x in NONE_EXTRA):
            return task, "none"
        if "円" in text and len(html) > 5000:
            return task, "hit"
        if BUSY_MSG in html:
            warn(f"[WARN] {SOURCE_NAME[source]} {inn} {d} {tag} 伺服器擁擠，重試後仍失敗")
            return task, "fail"
        # 看不懂的頁面（被擋、維護中等）→ 當作查詢失敗，不誤報；印出標題和開頭文字方便判斷
        warn(f"[WARN] {SOURCE_NAME[source]} {inn} {d} {tag} 頁面無法判斷（長度 {len(html)}）"
              + (f"｜{page_hint(html)}" if not hinted.get(source) else ""))
        hinted[source] = True
        return task, "fail"

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, OTA_WORKERS)) as ex:
        for (inn, d, nz, rooms, url), result in ex.map(one, tasks):
            stats[result] += 1
            if result == "hit":
                s = {"source": source, "date": d.isoformat(), "people": nz, "rooms": rooms, "inn": inn, "url": url}
                slots[key(s)] = s
            elif result == "fail":
                failed.add((source, d.isoformat(), nz, rooms, inn))
    print(f"{SOURCE_NAME[source]}：無空房 {stats['none']}、有空房 {stats['hit']}、失敗 {stats['fail']}"
          f"（{len(tasks)} 頁，{time.time() - t0:.0f} 秒）")


def load_state() -> tuple[dict, str | None]:
    if not STATE_FILE.exists():
        return {}, None
    data = json.loads(STATE_FILE.read_text("utf-8"))
    last_ota = None
    if isinstance(data, dict):
        last_ota = data.get("last_ota")
        data = data.get("slots", [])
    out = {}
    for h in data:
        src = h.get("source", "portal")
        inns = [h["inn"]] if "inn" in h else (h.get("inns") or ["（旅館名稱解析失敗）"])
        for inn in inns:
            s = {"source": src, "date": h["date"], "people": h["people"], "rooms": h.get("rooms", 1),
                 "inn": inn, "url": h["url"]}
            out[key(s)] = s
    return out, last_ota


def send_mail(subject: str, body: str) -> None:
    user = os.environ["GMAIL_USER"]
    pwd = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "")
    # MAIL_TO 可填多個收件人，用逗號分隔，例如 "a@gmail.com, b@gmail.com"
    raw = os.environ.get("MAIL_TO") or user
    to_list = [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to_list)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pwd)
        s.sendmail(user, to_list, msg.as_string())
    print(f"已寄出通知給 {len(to_list)} 位收件人")


def label(s: dict) -> str:
    d = dt.date.fromisoformat(s["date"])
    rooms = s.get("rooms", 1)
    tag = f"{s['people']}名" + (f"×{rooms}間" if rooms > 1 else "")
    return f"[{SOURCE_NAME.get(s['source'], s['source'])}] {d.month}/{d.day}（週{WEEKDAY[d.weekday()]}）{tag}：{s['inn']}"


def sort_slots(xs):
    return sorted(xs, key=lambda s: (s["date"], s.get("rooms", 1), s["people"], s["source"], s["inn"]))


def main() -> None:
    if os.environ.get("TEST_EMAIL") == "1":
        srcs = [n for n, on in (("組合網站", CHECK_PORTAL), ("樂天", CHECK_RAKUTEN), ("Jalan", CHECK_JALAN)) if on]
        send_mail("🔔 銀山溫泉空房通知：測試信",
                  "GitHub Actions 的 Email 設定成功！\n"
                  f"檢查範圍：{START}～{END}，{'/'.join(map(str, PEOPLE))}名"
                  + "".join(f"、{p}名×{r}間" for p, r in MULTI_ROOMS) + "。\n"
                  f"檢查來源：{'、'.join(srcs)}")
        return

    print(f"設定：組合網站 {'開' if CHECK_PORTAL else '關'}、樂天 {'開' if CHECK_RAKUTEN else '關'}、"
          f"Jalan {'開' if CHECK_JALAN else '關'}、樂天/Jalan 每 {OTA_EVERY_MINUTES} 分鐘")
    old_slots, last_ota = load_state()
    # 改了日期範圍或人數後，範圍外的舊紀錄直接丟掉，不寄「沒了」
    enabled = {"portal": CHECK_PORTAL, "rakuten": CHECK_RAKUTEN, "jalan": CHECK_JALAN}
    old_slots = {k: s for k, s in old_slots.items()
                 if enabled.get(s["source"], False)  # 關掉的來源，舊紀錄直接丟掉、不寄「沒了」
                 and START.isoformat() <= s["date"] <= END.isoformat()
                 and (s["people"], s.get("rooms", 1)) in [(p, 1) for p in PEOPLE] + list(MULTI_ROOMS)}
    now_utc = dt.datetime.now(dt.timezone.utc)
    do_ota = (os.environ.get("FORCE_OTA") == "1" or last_ota is None or
              now_utc - dt.datetime.fromisoformat(last_ota) >= dt.timedelta(minutes=OTA_EVERY_MINUTES - 5))

    now_slots, failed, checked = {}, set(), set()
    if CHECK_PORTAL:
        check_portal(now_slots, failed)
        checked.add("portal")
    if do_ota:
        if CHECK_RAKUTEN:
            check_ota("rakuten", RAKUTEN_HOTELS, RAKUTEN_URL, RAKUTEN_NONE, now_slots, failed)
            checked.add("rakuten")
        if CHECK_JALAN:
            check_ota("jalan", JALAN_HOTELS, JALAN_URL, JALAN_NONE, now_slots, failed)
            checked.add("jalan")
        last_ota = now_utc.isoformat()
    else:
        print("這次不查樂天 / Jalan（未到間隔時間）")

    # 這次沒查的來源、或查詢失敗的項目：沿用上次的狀態，避免誤判成「沒了」
    for k, s in old_slots.items():
        if s["source"] not in checked:
            now_slots.setdefault(k, s)
        elif ((s["source"], s["date"], s["people"], s.get("rooms", 1), None) in failed or
              (s["source"], s["date"], s["people"], s.get("rooms", 1), s["inn"]) in failed):
            now_slots.setdefault(k, s)

    new = sort_slots(s for k, s in now_slots.items() if k not in old_slots)
    gone = sort_slots(s for k, s in old_slots.items() if k not in now_slots)
    still = sort_slots(s for k, s in now_slots.items() if k in old_slots)

    print(f"檢查完成：目前空房 {len(now_slots)} 筆，新出現 {len(new)}，消失 {len(gone)}，查詢失敗 {len(failed)}")

    if not NOTIFY_GONE:
        gone = []

    if new or gone:
        now = dt.datetime.now(TW).strftime("%m/%d %H:%M")
        body = f"銀山溫泉空房變動（台灣時間 {now} 確認）\n"
        if new:
            body += "\n🆕 新出現空房（請盡快預約）：\n"
            body += "\n".join(f"• {label(s)}\n  {s['url']}" for s in new) + "\n"
        if gone:
            body += "\n❌ 已經沒有了（之前通知過的空房）：\n"
            body += "\n".join(f"• {label(s)}" for s in gone) + "\n"
        if still:
            body += "\n⏳ 目前仍有空房（之前通知過，供參考）：\n"
            body += "\n".join(f"• {label(s)}\n  {s['url']}" for s in still) + "\n"
        if not now_slots:
            body += "\n目前檢查範圍內已經沒有任何空房。\n"
        body += "\n※ 樂天 / Jalan 的結果請點連結再確認一次房型與人數。\n"

        parts = []
        if new:
            parts.append(f"🆕 新空房 {len(new)} 筆")
        if gone:
            parts.append(f"❌ 沒了 {len(gone)} 筆")
        send_mail(f"銀山溫泉：{'、'.join(parts)}（{now}）", body)
    else:
        print("空房沒有變動，不寄信。")

    STATE_FILE.write_text(json.dumps({"last_ota": last_ota, "slots": sort_slots(now_slots.values())},
                                     ensure_ascii=False, indent=1), "utf-8")


if __name__ == "__main__":
    main()
