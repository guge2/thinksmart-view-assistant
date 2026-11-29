import datetime
import logging
import os
import subprocess
import time
from zoneinfo import ZoneInfo

from skills import Result

from shared import system as ui_system

WEATHER_FRESH_SECONDS = 30 * 60
WEATHER_FALLBACK_SECONDS = 2 * 60 * 60


def current_time(*, clock_only=False):
    now = datetime.datetime.now().astimezone()
    clock = f"{now.hour}点{now.minute:02d}分"
    if clock_only:
        result = f"现在是{clock}。"
    else:
        weekdays = "一二三四五六日"
        result = f"现在是{now.year}年{now.month}月{now.day}日，星期{weekdays[now.weekday()]}，{clock}。"
    if os.path.exists("/run/systemd/timesync/synchronized"):
        return result
    try:
        result_code = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                     capture_output=True, text=True, timeout=3, check=True)
        if result_code.stdout.strip() != "yes":
            result += "设备时间尚未与网络同步，可能不准确。"
    except (OSError, subprocess.SubprocessError):
        result += "设备时间是否准确尚未确认。"
    return result


def home_city():
    return ui_system.Settings()["location"]["name"]


def recent_weather(location, max_age):
    data = ui_system.load_weather_cache(location)
    now = time.time()
    if not data or data.get("name") != location["name"] or not 0 <= now - data["fetched"] <= max_age:
        return None
    if not all(isinstance(data.get(key), (int, float)) for key in ("code", "feels", "humidity", "wind")):
        return None
    try:
        today = datetime.datetime.fromtimestamp(now, ZoneInfo(data["timezone"])).date()
    except (KeyError, TypeError, ValueError):
        return None
    dates = [(today + datetime.timedelta(days=i)).isoformat() for i in range(3)]
    if [day["date"] for day in data.get("days", [])] == dates:
        return data
    return None


def weather(city="", day=0):
    location = ui_system.Settings()["location"]
    city = str(city or "").strip()[:40]
    if city and city not in (location["name"], "本地", "这里", "当地"):
        places = ui_system.search_places(city)
        if not places:
            return f"没有找到{city}的天气地点，请换个城市名称。", False
        location = places[0]
    note = ""
    data = recent_weather(location, WEATHER_FRESH_SECONDS)
    if data is None:
        try:
            data = ui_system.fetch_weather(location)
        except Exception as error:
            logging.warning("天气查询失败：%s", error)
            data = recent_weather(location, WEATHER_FALLBACK_SECONDS)
            if data is None:
                return "天气服务暂时不可用，请联网后再试。", False
            updated = datetime.datetime.fromtimestamp(data["fetched"])
            note = f"根据{updated.hour}点{updated.minute:02d}分更新的天气，"
    try:
        day = int(day)
    except (TypeError, ValueError):
        day = 0
    if day == 3:
        parts = []
        for idx, label in enumerate(("今天", "明天", "后天")):
            if idx >= len(data["days"]):
                break
            fc = data["days"][idx]
            code = data["code"] if idx == 0 else fc["code"]
            desc = ui_system.WEATHER_CODES.get(code, ("天气状况未知",))[0]
            parts.append(f"{label}{desc}，{fc['min']:.0f}到{fc['max']:.0f}度")
        return f"{note}{data['name']}未来三天天气：" + "；".join(parts) + "。", True
    if day not in (0, 1, 2) or day >= len(data["days"]):
        return "目前只能查询今天、明天和后天的天气。", False
    forecast = data["days"][day]
    code = data["code"] if day == 0 else forecast["code"]
    description = ui_system.WEATHER_CODES.get(code, ("天气状况未知",))[0]
    label = ("当时" if note else "现在", "明天", "后天")[day]
    result = f"{note}{data['name']}{label}{description}"
    if day == 0:
        result += f"，气温{data['temp']:.0f}度，体感{data['feels']:.0f}度，湿度{data['humidity']}%，风速{data['wind']:.0f}公里每小时"
    result += f"，{'今天' if day == 0 else '当天'}最高{forecast['max']:.0f}度，最低{forecast['min']:.0f}度。"
    return result, True


def get_current_time(args):
    return Result(current_time(clock_only=bool(args.get("clock_only"))), True)


def get_weather(args):
    try:
        return Result(*weather(args.get("city"), args.get("day", 0)))
    except Exception as error:
        logging.warning("地点查询失败：%s", error)
        return Result("天气服务暂时不可用，请联网后再试。", False)
