"""明确天气请求的路由、只读工具与可核对答复。"""

from datetime import datetime
from http.client import HTTPSConnection, HTTPException
import json
import re
from urllib.parse import urlencode
from uuid import uuid4

from newcode.tools.types import ToolCall, ToolResult, ToolSpec

WEATHER_TOOL = "get_weather"
ASK_LOCATION = "请问要查询哪个城市或地点的天气？"
_LOCATION = r"[\u3400-\u9fffA-Za-z·\-]{1,32}"
_DAY = r"现在|目前|当前|今天|今日|明天|明日|后天"
_QUERY = (
    r"天气(?:预报)?(?:怎么样|如何|怎样)?|气温(?:多少|怎么样)?|"
    r"(?:会|要)?(?:下雨|降雨|下雪)(?:吗|么)?|有没有雨|降雨概率(?:是多少|多少)?"
)
_WEATHER_REQUEST = re.compile(
    rf"(?:(?P<first>{_DAY})(?P<after>{_LOCATION}?)??|(?!(?:{_DAY}))(?P<before>{_LOCATION}?)(?P<last>{_DAY})?)?"
    rf"的?(?P<query>{_QUERY})(?:吗|呢|么)?"
)
_DAY_INDEX = {"明天": 1, "明日": 1, "后天": 2}


def weather_request(text, previous_user=None, previous_reply=None):
    """返回地点和日期偏移。None 表示交还普通对话。"""
    normalized = re.sub(r"\s+", "", text.strip().rstrip("？?。！!"))
    normalized = re.sub(r"^(?:请问|请帮我查一下|帮我查一下|查一下)", "", normalized)
    match = _WEATHER_REQUEST.fullmatch(normalized)
    if not match:
        if previous_reply == ASK_LOCATION and previous_user and re.fullmatch(_LOCATION, normalized):
            previous = weather_request(previous_user)
            if previous and not previous[0]:
                return normalized, previous[1]
        return None
    place = (match["after"] or match["before"] or "").removesuffix("的")
    day = match["first"] or match["last"] or ""
    if any(word in place for word in ("昨天", "去年", "下周", "写", "代码", "为什么", "解释", "修改", "测试", "应用", "接口", "今天", "明天", "后天")):
        return None
    if place in {"这儿", "这里", "当地", "本地", "外面", "的"}:
        place = ""
    return place, _DAY_INDEX.get(day, 0)


def make_weather_call(location, day):
    arguments = {"location": location, "day": day}
    return ToolCall("weather-" + uuid4().hex, WEATHER_TOOL, arguments, json.dumps(arguments, ensure_ascii=False))


def _get_json(host, path, params):
    # 固定 HTTPS 端点。HTTPSConnection 不跟随重定向，也不从环境继承代理。
    conn = HTTPSConnection(host, timeout=5)
    try:
        conn.request("GET", path + "?" + urlencode(params))
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("weather_http_status")
        content = response.read(65537)
        if len(content) > 65536:
            raise ValueError("weather_response_size")
        return json.loads(content)
    finally:
        conn.close()


class WeatherTool:
    spec = ToolSpec(WEATHER_TOOL, "通过 Open-Meteo 只读查询指定地点的天气。",
                    {"type": "object", "properties": {"location": {"type": "string"},
                     "day": {"type": "integer", "minimum": 0, "maximum": 2}},
                     "required": ["location", "day"], "additionalProperties": False})

    def run(self, arguments, context):
        location, day = arguments.get("location"), arguments.get("day")
        if not isinstance(location, str) or not re.fullmatch(_LOCATION, location) or type(day) is not int or day not in range(3):
            return ToolResult.failure(WEATHER_TOOL, "weather_input_invalid", "天气查询参数无效。")
        try:
            matches = _get_json("geocoding-api.open-meteo.com", "/v1/search",
                                {"name": location, "count": 1, "language": "zh"}).get("results")
            if not matches:
                return ToolResult.failure(WEATHER_TOOL, "weather_location_not_found", "未找到该地点，请提供更具体的城市或地区。")
            lat, lon = float(matches[0]["latitude"]), float(matches[0]["longitude"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("weather_coordinates")
            data = _get_json("api.open-meteo.com", "/v1/forecast", {
                "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": day + 1,
                "current": "temperature_2m",
                "daily": "temperature_2m_min,temperature_2m_max,precipitation_probability_max,weather_code",
            })
            daily = data["daily"]
            date = datetime.strptime(daily["time"][day], "%Y-%m-%d").date().isoformat()
            timezone = data["timezone"]
            if not isinstance(timezone, str) or not re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", timezone):
                raise ValueError("weather_timezone")
            values = {
                "minimum": daily["temperature_2m_min"][day],
                "maximum": daily["temperature_2m_max"][day],
                "rain": daily["precipitation_probability_max"][day],
                "code": daily["weather_code"][day],
            }
            if not all(type(v) in (int, float) and -100 <= v <= 100 for v in values.values()):
                raise ValueError("weather_values")
            if not 0 <= values["rain"] <= 100:
                raise ValueError("weather_rain")
            if day == 0:
                current = data["current"]
                measured_at = datetime.fromisoformat(current["time"]).isoformat(timespec="minutes")
                temperature = current["temperature_2m"]
                if type(temperature) not in (int, float) or not -100 <= temperature <= 100:
                    raise ValueError("weather_temperature")
                values.update(temperature=temperature, measured_at=measured_at)
            return ToolResult.success(WEATHER_TOOL, {
                **values, "location": location, "date": date, "timezone": timezone,
                "source": "Open-Meteo",
            })
        except (OSError, HTTPException, ValueError, AttributeError, KeyError, IndexError, TypeError):
            return ToolResult.failure(WEATHER_TOOL, "weather_source_failed", "天气数据源请求失败或返回的数据不完整。")


def weather_reply(location, result):
    if not result.ok:
        if result.error and result.error.code == "permission_denied":
            return f"查询{location}天气的权限未获允许，未向天气数据源发出请求。"
        return f"未能取得{location}的天气数据。{result.error.message if result.error else ''}"
    data = result.data
    code = data["code"]
    if code == 0:
        condition = "晴"
    elif code in (1, 2, 3):
        condition = "少云至阴"
    elif code in (45, 48):
        condition = "有雾"
    elif code in (71, 73, 75, 77, 85, 86):
        condition = "有降雪"
    elif code in (95, 96, 99):
        condition = "有雷暴"
    elif code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        condition = "有降雨"
    else:
        condition = "天气状况未明确"
    current = ""
    if "temperature" in data:
        current = f"当地 {data['measured_at'].replace('T', ' ')} 的气温为 {data['temperature']:g} °C。"
    return (
        f"{location}（{data['date']}，{data['timezone']}）：{condition}。{current}"
        f"预计气温 {data['minimum']:g}～{data['maximum']:g} °C，"
        f"当日最高降水概率 {data['rain']:g}%。来源：{data['source']}。"
    )
