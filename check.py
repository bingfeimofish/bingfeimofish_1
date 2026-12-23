"""检查 Calendly 页面是否开放了新的预约时间，有新时间就通过 Bark 推送到 iPhone。

只用 Python 标准库，不需要安装任何依赖。
环境变量：
  BARK_KEY     Bark 的 key 或整条推送网址（在 GitHub Secrets 里设置）
  PROFILE      Calendly 用户名（在 GitHub Secrets 里设置）
  TIMEZONE     通知里显示的时区，默认 Europe/Paris
  MONTHS       往后检查几个月，默认 3
  ROUNDS       每次启动检查几轮，默认 1
  INTERVAL     两轮之间隔多少秒，默认 600
  TEST_NOTIFY  设为 true 时只发一条测试通知
"""

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime

PROFILE = os.environ.get("PROFILE", "").strip()
TIMEZONE = os.environ.get("TIMEZONE") or "Europe/Paris"
MONTHS = int(os.environ.get("MONTHS") or 3)
BARK_KEY = os.environ.get("BARK_KEY", "").strip()
ROUNDS = int(os.environ.get("ROUNDS") or 1)
INTERVAL = int(os.environ.get("INTERVAL") or 600)
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

BASE = "https://calendly.com/api/booking"
PAGE_URL = f"https://calendly.com/{PROFILE}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def describe_error(e):
    """日志是公开的，所以只写错误类型和状态码，不写网址等细节。"""
    code = getattr(e, "code", None)
    return type(e).__name__ + (f"（HTTP {code}）" if code else "")


def make_hasher():
    """用 Secrets 派生密钥，state.json 里只存哈希，外人无法还原。"""
    key = hashlib.scrypt(BARK_KEY.encode(), salt=PROFILE.encode(), n=2**14, r=8, p=1)
    return lambda text: hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def get_json(url, retries=3):
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.load(resp)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            print(f"  请求失败（第 {attempt} 次）：{describe_error(e)}")
            if attempt == retries:
                raise
            time.sleep(3 * attempt)


def month_ranges(today, months):
    """返回从本月开始的若干个 (月初, 月末) 日期字符串。"""
    y, m = today.year, today.month
    for _ in range(months):
        start = date(y, m, 1)
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        end = date.fromordinal(date(ny, nm, 1).toordinal() - 1)
        yield start.isoformat(), end.isoformat()
        y, m = ny, nm


def fetch_slots(fetch=get_json, today=None):
    """返回 (活动类型列表, 可预约时间列表)。"""
    today = today or date.today()
    event_types = fetch(f"{BASE}/profiles/{PROFILE}/event_types")
    slots = []
    for et in event_types:
        uuid, name, slug = et["uuid"], et.get("name", ""), et.get("slug", "")
        for start, end in month_ranges(today, MONTHS):
            data = fetch(
                f"{BASE}/event_types/{uuid}/calendar/range"
                f"?timezone={TIMEZONE}&diagnostics=false"
                f"&range_start={start}&range_end={end}"
            )
            for day in data.get("days", []):
                if day.get("status") != "available":
                    continue
                for spot in day.get("spots", []):
                    if spot.get("status", "available") != "available":
                        continue
                    slots.append({
                        "key": f"{uuid}|{spot['start_time']}",
                        "event": name,
                        "url": f"https://calendly.com/{PROFILE}/{slug}",
                        "start_time": spot["start_time"],
                    })
    return event_types, slots


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"slots": [], "event_types": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def fmt_time(iso):
    try:
        dt = datetime.fromisoformat(iso)
        weekday = "一二三四五六日"[dt.weekday()]
        return dt.strftime(f"%m-%d 周{weekday} %H:%M")
    except ValueError:
        return iso


def parse_bark(value):
    """BARK_KEY 可以只填 key，也可以直接粘贴 Bark 里复制的整条网址。"""
    if "://" not in value:
        return "https://api.day.app", value.strip("/")
    parts = urllib.parse.urlsplit(value)
    return f"{parts.scheme}://{parts.netloc}", parts.path.strip("/").split("/")[0]


def notify(title, message, click=PAGE_URL, retries=3):
    server, key = parse_bark(BARK_KEY)
    body = json.dumps({
        "device_key": key,
        "title": title,
        "body": message,
        "url": click,              # 点通知直接打开预约页
        "group": "Calendly",
        "level": "timeSensitive",  # 时效性通知，专注模式下也能显示
    }).encode("utf-8")
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                f"{server}/push", data=body, method="POST",
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                if json.load(resp).get("code") != 200:
                    raise ValueError("Bark 没有接受这条推送")
            print("已推送通知。")
            return
        except (OSError, ValueError) as e:
            print(f"  推送失败（第 {attempt} 次）：{describe_error(e)}")
            if attempt == retries:
                raise
            time.sleep(3 * attempt)


def build_message(new_slots, new_events):
    lines = []
    for name in new_events:
        lines.append(f"新增活动：{name}")
    by_event = {}
    for s in sorted(new_slots, key=lambda s: s["start_time"]):
        by_event.setdefault(s["event"], []).append(s)
    for name, items in by_event.items():
        lines.append(f"【{name}】")
        for s in items[:15]:
            lines.append(f"  {fmt_time(s['start_time'])}")
        if len(items) > 15:
            lines.append(f"  ……还有 {len(items) - 15} 个时间段")
    lines.append(f"（时区：{TIMEZONE}）")
    return "\n".join(lines)


def main():
    if not BARK_KEY or not PROFILE:
        print("请先在 GitHub Secrets 里设置 BARK_KEY 和 PROFILE。")
        sys.exit(1)
    if (os.environ.get("TEST_NOTIFY") or "").lower() == "true":
        notify("测试通知", "Calendly 监控已经设置好了，开放预约时会这样提醒你。")
        return

    event_types, slots = fetch_slots()
    print("检查完成。")
    h = make_hasher()

    state = load_state()
    old_keys = set(state.get("slots", []))
    old_events = set(state.get("event_types", []))
    cur_keys = {h(s["key"]) for s in slots}
    cur_events = {h(e["uuid"]) for e in event_types}

    new_slots = [s for s in slots if h(s["key"]) not in old_keys]
    # 只在“已经记录过活动列表”之后才提醒新增活动，避免第一次运行误报
    new_events = [
        e.get("name", "") for e in event_types
        if old_events and h(e["uuid"]) not in old_events
    ]

    if new_slots:
        click = new_slots[0]["url"] if len({s["url"] for s in new_slots}) == 1 else PAGE_URL
        notify(f"开放预约啦！新增 {len(new_slots)} 个时间段",
               build_message(new_slots, new_events), click)
    elif new_events:
        notify("Calendly 出现新活动（暂时还没有可约时间）",
               build_message([], new_events))
    else:
        print("没有新的预约时间。")

    new_state = {"slots": sorted(cur_keys), "event_types": sorted(cur_events)}
    if new_state != {"slots": sorted(old_keys), "event_types": sorted(old_events)}:
        save_state(new_state)
        print("状态已更新。")


def run_rounds():
    """连续检查多轮。某一轮出错不影响后面的；返回最后一轮是否成功。"""
    ok = True
    for i in range(1, ROUNDS + 1):
        if i > 1:
            time.sleep(INTERVAL)
        print(f"第 {i}/{ROUNDS} 轮（{datetime.now():%H:%M} UTC）")
        try:
            main()
            ok = True
        except Exception as e:
            print(f"运行出错：{describe_error(e)}")
            ok = False
    return ok


if __name__ == "__main__":
    # 最后一轮仍然失败才让 GitHub Actions 标记失败
    sys.exit(0 if run_rounds() else 1)
