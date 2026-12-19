#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import asyncio
import aiohttp
from aiohttp import web
import datetime
import math
import websockets
import os
from urllib.parse import quote

# ==================== 配置区域 ====================
BARK_KEYS = [
    "S7t4iZzfzZJa3ywBpApVLf",
]

MIN_MAGNITUDE = 2.0
MIN_LOCAL_INTENSITY = 1

WS_EEW_URL = "wss://ws-api.wolfx.jp/all_eew"
WS_QLIST_URL = "wss://ws-api.wolfx.jp/cenc_eqlist"

REPORT_MAX_AGE_SECONDS = 900

PUSH_LEVEL = "critical"
PUSH_SOUND = "eew"

QLIST_LEVEL = "active"
QLIST_SOUND = "none"

CUI_PING_LAT = 28.77
CUI_PING_LON = 104.62

P_WAVE_SPEED = 6.0
S_WAVE_SPEED = 3.5

# 单次运行约 5 小时 50 分钟后自动退出，留给 Actions 下一次启动
MAX_RUN_SECONDS = 350 * 60

RECENT_PUSH_LIMIT = 200
# =================================================

recent_push_cache = set()
recent_push_order = []

SOURCE_MAP = {
    "cenc_eew": "中国地震台网预警",
    "sc_eew": "四川地震局预警",
    "fj_eew": "福建地震局预警",
    "cq_eew": "重庆地震局预警",
    "cwa_eew": "台湾气象署预警",
    "jma_eew": "日本气象厅紧急地震速报",
    "icec_eew": "成都减灾所预警",
    "cenc_eqlist": "中国地震台网速报",
}


def get_beijing_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)


def get_time():
    return get_beijing_now().strftime("%H:%M:%S")


def log(msg):
    print(f"[{get_time()}] {msg}", flush=True)


def safe_get(data, keys, default="未知"):
    if isinstance(keys, str):
        keys = [keys]
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def add_recent_cache(item):
    if item in recent_push_cache:
        return False
    recent_push_cache.add(item)
    recent_push_order.append(item)
    if len(recent_push_order) > RECENT_PUSH_LIMIT:
        old = recent_push_order.pop(0)
        recent_push_cache.discard(old)
    return True


def haversine(lat1, lon1, lat2, lon2):
    R = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def calc_hypocentral_distance(epicentral_distance_km, depth_km):
    return math.sqrt(epicentral_distance_km ** 2 + depth_km ** 2)


def estimate_intensity(mag, epicentral_distance_km, depth_km):
    hypocentral_distance = calc_hypocentral_distance(epicentral_distance_km, depth_km)
    if hypocentral_distance < 1:
        hypocentral_distance = 1
    return 1.5 * mag - 3.5 * math.log10(hypocentral_distance) + 3.0


def parse_origin_time(origin_time_value, source_type="unknown"):
    if origin_time_value is None:
        return None

    if isinstance(origin_time_value, (int, float)):
        ts = float(origin_time_value)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.datetime.utcfromtimestamp(ts) + datetime.timedelta(hours=8)

    s = str(origin_time_value).strip()
    if not s:
        return None

    if s.isdigit():
        ts = float(s)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.datetime.utcfromtimestamp(ts) + datetime.timedelta(hours=8)

    if "Z" in s or "+" in s[10:] or "-" in s[10:]:
        try:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt_utc = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                return dt_utc + datetime.timedelta(hours=8)
            return dt
        except Exception:
            pass

    formats = [
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S.%f",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y%m%d%H%M%S",
    ]

    for fmt in formats:
        try:
            dt = datetime.datetime.strptime(s, fmt)
            if source_type == "jma_eew":
                dt = dt - datetime.timedelta(hours=1)
            return dt
        except ValueError:
            continue

    return None


def calc_local_info(data):
    lat = safe_get(data, ["Latitude", "latitude", "lat"], None)
    lon = safe_get(data, ["Longitude", "longitude", "lon", "lng"], None)
    depth = safe_get(data, ["Depth", "depth"], 10)
    mag_str = safe_get(data, ["Magnitude", "magnitude", "Mag"], "0")

    if lat is None or lon is None:
        return None

    try:
        lat = float(lat)
        lon = float(lon)
        depth = float(depth) if depth not in (None, "") else 10.0
        mag = float(mag_str)
    except (ValueError, TypeError):
        return None

    epicentral_distance = haversine(lat, lon, CUI_PING_LAT, CUI_PING_LON)
    hypocentral_distance = calc_hypocentral_distance(epicentral_distance, depth)
    intensity = estimate_intensity(mag, epicentral_distance, depth)
    return epicentral_distance, hypocentral_distance, intensity, lat, lon, depth


def estimate_wave_countdowns(epicentral_distance_km, depth_km, origin_time_value, source_type):
    hypocentral_distance = calc_hypocentral_distance(epicentral_distance_km, depth_km)
    p_travel_time = hypocentral_distance / P_WAVE_SPEED
    s_travel_time = hypocentral_distance / S_WAVE_SPEED

    origin_time = parse_origin_time(origin_time_value, source_type)
    elapsed_seconds = 0.0

    if origin_time is not None:
        now = get_beijing_now()
        elapsed_seconds = (now - origin_time).total_seconds()
        if elapsed_seconds < 0:
            elapsed_seconds = 0.0

    p_remaining = max(0, int(p_travel_time - elapsed_seconds))
    s_remaining = max(0, int(s_travel_time - elapsed_seconds))

    return p_remaining, s_remaining, hypocentral_distance


def extract_eqlist_fields(data):
    no1 = data.get("No1")

    if isinstance(no1, dict):
        source = no1
        report_type = safe_get(no1, ["report_type", "eq_type", "type"], "")
        if not report_type:
            report_type = safe_get(data, ["report_type", "eq_type"], "")
    else:
        source = data
        report_type = safe_get(data, ["report_type", "eq_type"], "")

    eq_time = safe_get(source, ["time", "OriginTime", "originTime"], None)
    location = safe_get(source, ["location", "HypoCenter", "placeName"], "未知")
    mag = safe_get(source, ["magnitude", "Magnitude", "Mag"], None)
    depth = safe_get(source, ["depth", "Depth"], "未知")
    intensity = safe_get(source, ["intensity", "MaxIntensity"], "未知")
    lat = safe_get(source, ["latitude", "Latitude", "lat"], None)
    lon = safe_get(source, ["longitude", "Longitude", "lon", "lng"], None)

    report_type = str(report_type or "").strip().lower()
    if report_type == "cenc_eqlist":
        report_type = ""

    return {
        "time": eq_time,
        "location": location,
        "magnitude": mag,
        "depth": depth,
        "intensity": intensity,
        "latitude": lat,
        "longitude": lon,
        "report_type": report_type,
    }


def classify_eqlist_type(report_type):
    if report_type in ("automatic", "auto", "自动测定", "自动", "machine"):
        return "自动测定", "地震速报（自动测定）"
    if report_type in ("reviewed", "final", "正式测定", "正式", "manual", "checked"):
        return "正式测定", "地震速报（正式测定）"
    return "测定", "地震速报"


def should_push(data):
    msg_type = str(data.get("type", ""))

    if msg_type == "cenc_eqlist":
        fields = extract_eqlist_fields(data)
        mag_str = fields["magnitude"]
        lat = fields["latitude"]
        lon = fields["longitude"]
    else:
        mag_str = safe_get(data, ["Magnitude", "magnitude", "Mag"], "0")
        lat = safe_get(data, ["Latitude", "latitude", "lat"], None)
        lon = safe_get(data, ["Longitude", "longitude", "lon", "lng"], None)

    try:
        mag = float(mag_str)
    except (ValueError, TypeError):
        mag = 0.0

    if mag < MIN_MAGNITUDE:
        return False

    if lat is None or lon is None:
        hypo = str(safe_get(data, ["HypoCenter", "hypoCenter", "location", "placeName"], ""))
        return "翠屏" in hypo or "宜宾" in hypo

    try:
        lat_f = float(lat)
        lon_f = float(lon)

        if msg_type == "cenc_eqlist":
            depth_str = extract_eqlist_fields(data)["depth"]
            depth_f = float(depth_str) if depth_str not in (None, "", "未知") else 10.0
        else:
            depth_f = float(safe_get(data, ["Depth", "depth"], 10))
            if not depth_f:
                depth_f = 10.0
    except Exception:
        return False

    distance = haversine(lat_f, lon_f, CUI_PING_LAT, CUI_PING_LON)
    intensity_val = estimate_intensity(mag, distance, depth_f)
    return intensity_val >= MIN_LOCAL_INTENSITY


async def bark_fetch(session, key, title, subtitle, body, level, group_name, sound="eew", call=True):
    encoded_title = quote(title)
    encoded_subtitle = quote(subtitle)
    encoded_body = quote(body)
    encoded_group = quote(group_name)

    params = f"?level={level}&group={encoded_group}&isArchive=1"

    if sound and sound != "none":
        params += f"&sound={quote(sound)}"
        if call:
            params += "&call=1"
    else:
        params += "&sound=none"

    url = (
        f"https://api.day.app/{key}/"
        f"{encoded_title}/{encoded_subtitle}/{encoded_body}"
        f"{params}"
    )

    async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
        return await response.text()


async def push(session, title, subtitle, body, dedup_key=None, level=PUSH_LEVEL,
               group_name="地震预警", sound="eew", call=True):
    unique_key = dedup_key or f"{title}|{subtitle}|{body}"
    if not add_recent_cache(unique_key):
        log(f"[跳过重复] {title} | {subtitle}")
        return

    tasks = [
        asyncio.create_task(
            bark_fetch(session, key, title, subtitle, body, level, group_name, sound, call)
        )
        for key in BARK_KEYS
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for i, result in enumerate(results):
        if isinstance(result, Exception):
            log(f"[Bark失败] key_index={i} error={result}")
        else:
            log(f"[Bark成功] key_index={i} {title} | {subtitle}")


def format_eew_content(data, source_name, source_type):
    report_num = safe_get(data, ["ReportNum", "reportNum"], "1")
    origin_time = safe_get(data, ["OriginTime", "originTime", "time"], "未知")
    update_time = safe_get(data, ["UpdateTime", "updateTime"], "")
    hypo = safe_get(data, ["HypoCenter", "hypoCenter", "location", "placeName"], "未知")
    mag = safe_get(data, ["Magnitude", "magnitude", "Mag"], "未知")
    depth = safe_get(data, ["Depth", "depth"], "未知")
    max_intensity = safe_get(data, ["MaxIntensity", "maxIntensity", "intensity"], "未知")

    title = f"地震预警 · M{mag}（第{report_num}报）"
    subtitle = f"{hypo}"

    lines = [
        "消息类型：地震预警",
        f"数据来源：{source_name}",
        f"发震时刻：{origin_time}",
        f"震中位置：{hypo}",
        f"震级：M{mag}",
        f"震源深度：{depth} km",
        f"最大烈度：{max_intensity} 度",
    ]

    info = calc_local_info(data)
    if info is not None:
        epicentral_distance, hypocentral_distance, intensity, lat, lon, depth_val = info
        p_remaining, s_remaining, _ = estimate_wave_countdowns(
            epicentral_distance, depth_val, origin_time, source_type
        )

        if p_remaining > 0:
            lines.append(f"P波倒计时：预计 {p_remaining} 秒后到达")
        else:
            lines.append("P波状态：已到达或已过境")

        if s_remaining > 0:
            lines.append(f"S波倒计时：预计 {s_remaining} 秒后到达")
        else:
            lines.append("S波状态：已到达或已过境")

        lines.append(f"震中距翠屏区：{epicentral_distance:.1f} km")
        lines.append(f"震源距翠屏区：{hypocentral_distance:.1f} km")
        lines.append(f"预估本地烈度：{intensity:.1f} 度")
        lines.append(f"震中坐标：{lat:.3f}, {lon:.3f}")
    else:
        lines.append("震中距翠屏区：未知（缺经纬度）")

    if update_time:
        lines.append(f"更新时间：{update_time}")
    lines.append(f"推送时间：{get_beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")

    body = "\n".join(lines)
    dedup_key = f"EEW|{source_type}|{report_num}|{origin_time}|{hypo}|{mag}|{max_intensity}"
    group_name = f"地震预警-{source_name}-第{report_num}报-{origin_time}"

    return {
        "title": title,
        "subtitle": subtitle,
        "body": body,
        "dedup_key": dedup_key,
        "group_name": group_name,
        "level": PUSH_LEVEL,
        "sound": PUSH_SOUND,
        "call": True,
    }


def format_eqlist_content(data):
    fields = extract_eqlist_fields(data)
    eq_time = fields["time"]
    location = fields["location"]
    mag = fields["magnitude"]
    depth = fields["depth"]
    max_intensity = fields["intensity"]
    report_type = fields["report_type"]

    parsed_time = parse_origin_time(eq_time, "cenc_eqlist")
    if parsed_time is not None:
        age = (get_beijing_now() - parsed_time).total_seconds()
        if age > REPORT_MAX_AGE_SECONDS:
            return None
        if age < -60:
            return None

    type_label, msg_kind = classify_eqlist_type(report_type)

    title = f"{msg_kind} · M{mag}"
    subtitle = f"{location}"

    lines = [
        f"消息类型：{msg_kind}",
        f"数据来源：中国地震台网（{type_label}）",
        f"发震时刻：{eq_time}",
        f"震中位置：{location}",
        f"震级：M{mag}",
        f"震源深度：{depth} km",
        f"最大烈度：{max_intensity} 度",
    ]

    lat = fields["latitude"]
    lon = fields["longitude"]
    if lat is not None and lon is not None:
        try:
            lat_f = float(lat)
            lon_f = float(lon)
            depth_f = float(depth) if depth not in (None, "", "未知") else 10.0
            mag_f = float(mag)
            epicentral_distance = haversine(lat_f, lon_f, CUI_PING_LAT, CUI_PING_LON)
            hypocentral_distance = calc_hypocentral_distance(epicentral_distance, depth_f)
            intensity = estimate_intensity(mag_f, epicentral_distance, depth_f)
            lines.append(f"震中距翠屏区：{epicentral_distance:.1f} km")
            lines.append(f"震源距翠屏区：{hypocentral_distance:.1f} km")
            lines.append(f"预估本地烈度：{intensity:.1f} 度")
            lines.append(f"震中坐标：{lat_f:.3f}, {lon_f:.3f}")
        except Exception:
            pass

    lines.append(f"推送时间：{get_beijing_now().strftime('%Y-%m-%d %H:%M:%S')}")
    body = "\n".join(lines)

    dedup_key = f"QLIST|{type_label}|{eq_time}|{location}|{mag}|{depth}|{max_intensity}"
    group_name = f"地震速报-{type_label}-{location}-{eq_time}"

    return {
        "title": title,
        "subtitle": subtitle,
        "body": body,
        "dedup_key": dedup_key,
        "group_name": group_name,
        "level": QLIST_LEVEL,
        "sound": QLIST_SOUND,
        "call": False,
    }


def build_message(data):
    msg_type = str(data.get("type", "unknown"))

    if msg_type in ("heartbeat", "pong"):
        return None

    if msg_type == "cenc_eqlist":
        return format_eqlist_content(data)

    source_name = SOURCE_MAP.get(msg_type, f"地震预警（{msg_type}）")

    if safe_get(data, ["Magnitude", "magnitude", "Mag"], None) is None:
        return None

    return format_eew_content(data, source_name, msg_type)


async def websocket_client(session, ws_url):
    reconnect_delay = 1
    max_delay = 30

    while True:
        try:
            async with websockets.connect(
                ws_url,
                ping_interval=20,
                ping_timeout=10,
                close_timeout=5,
                max_size=2 ** 20,
            ) as websocket:
                log(f"已连接到 {ws_url}")
                reconnect_delay = 1

                async for raw in websocket:
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    msg_type = data.get("type")
                    if msg_type == "heartbeat":
                        log(f"{ws_url} 收到心跳包")
                        continue

                    if not should_push(data):
                        continue

                    message = build_message(data)
                    if not message:
                        continue

                    log(f"准备推送: {message['title']} | {message['subtitle']} | group={message['group_name']}")
                    await push(
                        session,
                        message["title"],
                        message["subtitle"],
                        message["body"],
                        message["dedup_key"],
                        level=message["level"],
                        group_name=message["group_name"],
                        sound=message["sound"],
                        call=message["call"],
                    )

        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"{ws_url} 错误: {e}, {reconnect_delay}s后重连")
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 2, max_delay)


async def health_check(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/healthz", health_check)
    app.router.add_get("/", health_check)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.environ.get("PORT", 8000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log(f"健康检查服务已启动，监听端口 {port}")


async def run_all():
    timeout = aiohttp.ClientTimeout(total=15)
    connector = aiohttp.TCPConnector(limit=20)

    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        await asyncio.gather(
            start_web_server(),
            websocket_client(session, WS_EEW_URL),
            websocket_client(session, WS_QLIST_URL),
        )


async def main():
    log(f"启动地震预警，单次最长运行 {MAX_RUN_SECONDS} 秒")
    try:
        await asyncio.wait_for(run_all(), timeout=MAX_RUN_SECONDS)
    except asyncio.TimeoutError:
        log("达到单次最长运行时间，正常退出，等待下一轮定时启动")
    except asyncio.CancelledError:
        log("收到取消信号，退出")


if __name__ == "__main__":
    asyncio.run(main())
