import os
import json
import time
from datetime import datetime, timedelta
import pytz
import requests
import gspread
from google.oauth2.service_account import Credentials

TZ_NAME = os.environ.get("USER_TZ", "Europe/Berlin").strip() or "Europe/Berlin"
ACTIVE_MODE = os.environ.get("ACTIVE_MODE", "A").strip().upper() or "A"
TZ = pytz.timezone(TZ_NAME)
HEIGHT_M = 1.76
FFM_ANCHOR_KG = 57.8

MODE_LABELS = {
    "A": "模式A·薄肌减脂与重组",
    "B": "模式B·干净增肌增力",
    "C": "模式C·雪季专项表现",
    "D": "模式D·差旅忙碌维稳",
}

BODY_HEADERS = [
    "日期", "体重_kg", "体脂率_%", "去脂体重_kg", "BMI", "腰围_cm",
    "VO2max", "静息心率_bpm", "HRV_ms", "推算脂肪重_kg", "数据来源",
]


def safe_float(val, default=0.0):
    try:
        if val is None or str(val).strip() == "":
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def safe_int(val, default=0):
    try:
        if val is None or str(val).strip() == "":
            return default
        return int(float(val))
    except (ValueError, TypeError):
        return default


def get_env_first(*keys):
    for k in keys:
        v = os.environ.get(k)
        if v and str(v).strip():
            return str(v).strip()
    raise RuntimeError(f"缺少必要环境变量: {keys}")


def get_spreadsheet():
    sa_raw = get_env_first("GCP_SA_KEY", "GOOGLE_CREDENTIALS", "SERVICE_ACCOUNT_JSON")
    sheet_id = get_env_first("SPREADSHEET_ID", "GOOGLE_SHEET_ID")
    creds = Credentials.from_service_account_info(
        json.loads(sa_raw),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    client = gspread.authorize(creds)
    return client.open_by_key(sheet_id)


def get_or_create_worksheet(spreadsheet, title, rows, cols, headers):
    try:
        return spreadsheet.worksheet(title)
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)
        ws.append_row(headers, value_input_option="USER_ENTERED")
        return ws


def get_keep_token(phone, password):
    url = "https://api.gotokeep.com/v1.1/users/login"
    payload = {"mobile": phone, "password": password, "areaCode": "86"}
    headers = {"Content-Type": "application/json", "User-Agent": "Keep/7.0.0 (iPhone)"}

    for attempt in range(3):
        try:
            res = requests.post(url, json=payload, headers=headers, timeout=15)
            data = res.json()
            err_code = str(data.get("errorCode", ""))
            is_ok = data.get("ok", False) or err_code == "0"
            if is_ok and data.get("data"):
                token = data["data"].get("token") or data["data"].get("accessToken")
                if token:
                    return token
        except Exception:
            pass
        if attempt < 2:
            time.sleep(20)
    raise RuntimeError("KEEP_ERROR: 登录失败，请检查账号密码或接口状态。")


def fetch_keep_records(token):
    url = "https://api.gotokeep.com/pd/v3/stats/detail?dateUnit=all&type=all"
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "Keep/7.0.0 (iPhone)"}
    res = requests.get(url, headers=headers, timeout=25)
    data = res.json()
    if not data.get("data"):
        raise RuntimeError(f"KEEP_ERROR: 数据获取失败: {data}")
    return data["data"].get("records", [])


def fetch_latest_weight_best_effort(token):
    """尝试从 Keep 身体指标接口拉取最近体重；若接口格式变动则静默跳过，绝不阻塞主流程。"""
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "Keep/7.0.0 (iPhone)"}
    candidate_urls = [
        "https://api.gotokeep.com/health/v1/body/weight/list?limit=10",
        "https://api.gotokeep.com/v1.1/users/me",
    ]
    for url in candidate_urls:
        try:
            res = requests.get(url, headers=headers, timeout=10)
            if res.status_code != 200:
                continue
            payload = res.json().get("data")
            if isinstance(payload, dict):
                w = safe_float(payload.get("weight"))
                if 40.0 <= w <= 150.0:
                    return round(w, 2)
                for key in ("list", "records", "items"):
                    arr = payload.get(key)
                    if isinstance(arr, list) and arr:
                        w = safe_float(arr[0].get("weight") or arr[0].get("value"))
                        if 40.0 <= w <= 150.0:
                            return round(w, 2)
        except Exception:
            continue
    return None


def sync_and_resolve_weight(spreadsheet, api_weight, today_ymd):
    """严格对齐 11 列《身体指标》结构，非破坏性更新当日体重并返回最新有效体重。"""
    sheet = get_or_create_worksheet(spreadsheet, "身体指标", 3000, 12, BODY_HEADERS)
    existing = sheet.get_all_values()

    if api_weight:
        bmi = round(api_weight / (HEIGHT_M ** 2), 2)
        est_fat = round(max(0.0, api_weight - FFM_ANCHOR_KG), 2)
        date_to_row = {str(r[0]).strip(): (idx, r) for idx, r in enumerate(existing, start=1) if idx > 1 and len(r) > 0}

        if today_ymd in date_to_row:
            row_idx, old_row = date_to_row[today_ymd]
            merged = list(old_row) + [""] * max(0, len(BODY_HEADERS) - len(old_row))
            merged = merged[:len(BODY_HEADERS)]
            merged[0] = today_ymd
            merged[1] = api_weight
            merged[4] = bmi
            if not str(merged[9]).strip():
                merged[9] = est_fat
            if not str(merged[10]).strip():
                merged[10] = "Keep自动同步"
            sheet.update(range_name=f"A{row_idx}", values=[merged], value_input_option="USER_ENTERED")
        else:
            new_row = [today_ymd, api_weight, "", "", bmi, "", "", "", "", est_fat, "Keep自动同步"]
            sheet.append_row(new_row, value_input_option="USER_ENTERED")
        return api_weight

    # 若 Keep 接口未返回体重，回读《身体指标》最近一次有效体重
    for r in reversed(existing[1:]):
        if len(r) > 1:
            w = safe_float(r[1])
            if 40.0 <= w <= 150.0:
                return round(w, 2)
    return None


def parse_local_date(done_date_str):
    raw = str(done_date_str or "").strip()
    if not raw:
        return ""
    try:
        iso_clean = raw.replace("Z", "+00:00")
        if len(iso_clean) >= 5 and (iso_clean[-5] in ["+", "-"]) and iso_clean[-3] != ":":
            iso_clean = iso_clean[:-2] + ":" + iso_clean[-2:]
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = pytz.timezone("Asia/Shanghai").localize(dt)
        return dt.astimezone(TZ).strftime("%Y-%m-%d")
    except Exception:
        return raw.split("T")[0]


def parse_all_logs(records):
    cleaned = []
    seen_ukeys = set()
    for rc in records:
        if not isinstance(rc, dict):
            continue
        for lg in rc.get("logs", []):
            s = lg.get("stats") if isinstance(lg, dict) else lg
            if not isinstance(s, dict):
                continue
            done_date = str(s.get("doneDate", "")).strip()
            if not done_date:
                continue

            l_iso = parse_local_date(done_date)
            name = str(s.get("name", ""))
            dur = safe_int(s.get("duration"))
            km = safe_float(s.get("kmDistance"))
            ukey = f"{done_date}_{name}_{dur}_{km}"
            if ukey in seen_ukeys:
                continue
            seen_ukeys.add(ukey)

            hr = s.get("heartRate") if isinstance(s.get("heartRate"), dict) else {}
            avg_hr = safe_float(hr.get("averageHeartRate"))
            max_hr = safe_float(hr.get("maxHeartRate"))

            cleaned.append({
                "isoDate": l_iso,
                "type": str(s.get("type", "")),
                "name": name,
                "kmDistance": km,
                "duration": dur,
                "calorie": safe_int(s.get("calorie")),
                "avgHR": avg_hr if avg_hr > 0 else None,
                "maxHR": max_hr if max_hr > 0 else None,
                "elevation": safe_float(s.get("accumulativeUpliftedHeight")),
                "doneDate": done_date,
                "dataType": str(s.get("dataType", "")),
                "pace": safe_float(s.get("averagePace")),
                "loadScore": safe_float(s.get("trainingLoadScore")),
            })
    cleaned.sort(key=lambda x: str(x["doneDate"]))
    return cleaned


def is_pure_running(item):
    """
    纯跑量判定（防误杀版）：
    1. 越野跑（trail / 越野）无条件豁免纳入，不设距离和时长下限
    2. 常规跑距离 > 0.05 km，排除健走/爬楼/热身/拉伸/徒步
    3. 废除 11:00/km 一刀切，仅当配速慢于 15:00/km (900秒/km) 且均心率 < 100 bpm（或无心率）时剔除
    """
    dt = item["dataType"].lower()
    nm = item["name"].lower()
    tp = item["type"].lower()
    km = item["kmDistance"]
    dur = item["duration"]

    if "trail" in dt or "越野" in nm:
        return km > 0

    if km <= 0.05:
        return False

    if any(k in dt for k in ["walking", "stair", "warmup", "stretching", "hiking"]):
        return False

    is_run = (tp == "running") or ("running" in dt) or ("跑步" in nm)
    if not is_run:
        return False

    if dur > 0:
        pace_sec = dur / km
        avg_hr = item["avgHR"]
        if pace_sec > 900 and (avg_hr is None or avg_hr < 100):
            return False

    return True


def is_strength_session(item):
    dt = item["dataType"].lower()
    nm = item["name"].lower()
    tp = item["type"].lower()
    return (
        dt in ("traditionalgymtraining", "manualstrengthtraining", "strengthtraining")
        or tp in ("training", "strength")
        or any(k in nm for k in ("力量", "胸", "背", "腿", "二头", "三头", "哑铃", "引体", "核心", "健身"))
    )


def calc_session_load(item):
    if item["loadScore"] > 0:
        return item["loadScore"]
    mins = item["duration"] / 60.0
    if mins <= 0:
        return 0.0
    hr = item["avgHR"] or 130.0
    intensity = max(0.6, min(1.8, hr / 140.0))
    return round(mins * intensity, 2)


def suggest_dynamic_focus(acwr60, s7, r7c):
    if acwr60 > 1.3:
        return "高负荷主动恢复（拉伸 + 轻松步行 + 抗炎恢复）"
    if s7 < 3:
        return "三分化力量推进（优先推日胸/三头 或 拉日背/二头；雪前72h内避开重下肢离心）"
    if r7c == 0:
        return "冬季 Zone 2 低心率有氧（139-157 bpm，遇雨雪切室内坡度走/单车）"
    return "按体感推进三分化轮转或功能核心（Core Bag 旋转核心 + 护眼/早补水/深睡）"


def generate_daily_report_md(m):
    acwr = m["acwr60"]
    mode_label = MODE_LABELS.get(ACTIVE_MODE, MODE_LABELS["A"])
    w = m["latest_weight"]
    if w:
        prot_low, prot_high = round(w * 1.8), round(w * 2.0)
        weight_text = f"{w} kg（动态蛋白参考 {prot_low}–{prot_high} g/天）"
    else:
        weight_text = "待同步（默认按 135–150 g/天 蛋白保肌）"

    anti_inflam = "\n- ⚠️ **高负荷抗炎协议（ACWR > 1.3）**：立即补充 Omega-3 鱼油、蓝莓、酸樱桃汁及姜黄。" if acwr > 1.3 else ""
    yd_summary = "当日无已入账运动记录（Keep 可能存在 1–2 天同步延迟，后续将自动原位补齐修正）"
    if m["yd_logs"]:
        items = [f"{l['name']} ({l['kmDistance']}km, {round(l['duration']/60)}分钟)" for l in m["yd_logs"]]
        yd_summary = "；".join(items)

    return (
        f"# ⚡ 动态健康日报 ({m['ymd']}) | {mode_label} | 时区: {TZ_NAME}\n\n"
        f"### 1. 近 7 天综合负荷与状态（截至 {m['ymd']} 本地自然日）\n"
        f"- **总运动时长**：{m['min7']} 分钟 | **纯跑量**：{m['r7']} km | **力量频次**：{m['s7']} 次 | **全运动 ACWR**：{m['acwr60']}（安全区 0.8–1.3）\n"
        f"- **Z2 有氧占比**：{m['z2r']}% | **最新参考体重**：{weight_text}\n\n"
        f"### 2. 结算日运动明细（{m['ymd']}）\n- {yd_summary}\n\n"
        f"### 3. 次日动态训练与营养方向\n"
        f"- **建议重点**：{m['dynamic_focus']}\n"
        f"- **营养原则**：模式A保持 300–400 kcal 温和缺口 + 高蛋白保肌（目标去脂体重回升至 59–60 kg）+ 碳水循环{anti_inflam}\n\n"
        f"### 4. 年轻态日常提醒\n"
        f"- 20-20-20 护眼 + 睡前热敷 10–15 分钟；19:00 前完成 70–80% 饮水；晚练后慢呼吸降温助深睡。"
    )


def compute_day_metrics(cleaned_logs, target_date_dt, now_local, latest_weight):
    ymd = target_date_dt.strftime("%Y-%m-%d")
    yst = TZ.localize(datetime(target_date_dt.year, target_date_dt.month, target_date_dt.day, 0, 0, 0))
    d7s = yst - timedelta(days=6)
    d60s = yst - timedelta(days=59)
    wk_start = yst - timedelta(days=yst.weekday())

    r7, wk, min7 = 0.0, 0.0, 0.0
    load7, load60 = 0.0, 0.0
    r7c, r7hs, r7hn, s7, z2c, z2t = 0, 0, 0, 0, 0, 0
    has_trail_7d = 0

    for l in cleaned_logs:
        try:
            r_date = TZ.localize(datetime.strptime(l["isoDate"], "%Y-%m-%d"))
        except ValueError:
            continue

        run_flag = is_pure_running(l)
        km = l["kmDistance"]
        avg_hr = l["avgHR"]
        s_load = calc_session_load(l)

        if d7s <= r_date <= yst:
            load7 += s_load
            min7 += l["duration"] / 60.0
        if d60s <= r_date <= yst:
            load60 += s_load

        if run_flag and km > 0:
            if d7s <= r_date <= yst:
                r7 += km
                r7c += 1
                if "trail" in l["dataType"].lower() or "越野" in l["name"].lower():
                    has_trail_7d = 1
            if wk_start <= r_date <= yst:
                wk += km

        if d7s <= r_date <= yst:
            if is_strength_session(l):
                s7 += 1
            if avg_hr and 139 <= avg_hr <= 157:
                z2c += 1
            if avg_hr and avg_hr > 0:
                z2t += 1
                if run_flag and km > 0:
                    r7hs += avg_hr
                    r7hn += 1

    chronic_weekly = load60 / (60.0 / 7.0) if load60 > 0 else 0.0
    acwr60 = round(load7 / chronic_weekly, 2) if chronic_weekly > 0 else 0.0
    r7hr = round(r7hs / r7hn) if r7hn > 0 else 0
    z2r = round(z2c / z2t * 100) if z2t > 0 else 0

    warnings = []
    if acwr60 > 1.3:
        warnings.append("ACWR>1.3超负荷")
    elif 0 < acwr60 < 0.8:
        warnings.append("ACWR<0.8负荷偏低")
    if s7 < 3:
        warnings.append("近7天力量不足3次")
    warning_str = "；".join(warnings) if warnings else "正常"

    dynamic_focus = suggest_dynamic_focus(acwr60, s7, r7c)
    sync_time_str = now_local.strftime("%Y-%m-%d %H:%M:%S %Z")

    yd_logs = [l for l in cleaned_logs if l["isoDate"] == ymd]
    yd_run_km = sum(l["kmDistance"] for l in yd_logs if is_pure_running(l))
    yd_str_cnt = sum(1 for l in yd_logs if is_strength_session(l))

    mode_label = MODE_LABELS.get(ACTIVE_MODE, MODE_LABELS["A"])
    analysis_row = [
        ymd, round(wk, 2), r7c, s7, r7hr, z2r, acwr60, has_trail_7d,
        round(yd_run_km, 2), yd_str_cnt, json.dumps(yd_logs, ensure_ascii=False), warning_str,
        "三分化(推/拉/功能下肢)", mode_label, round(min7, 1), dynamic_focus,
        latest_weight or "", 0, f"V3.1动态同步({TZ_NAME})", sync_time_str,
    ]

    metrics_dict = {
        "ymd": ymd, "wk": round(wk, 2), "r7": round(r7, 2), "min7": round(min7, 1),
        "r7c": r7c, "r7hr": r7hr, "acwr60": acwr60, "s7": s7, "z2r": z2r,
        "dynamic_focus": dynamic_focus, "yd_logs": yd_logs,
        "latest_weight": latest_weight, "sync_time": sync_time_str,
    }
    report_row = [ymd, generate_daily_report_md(metrics_dict), sync_time_str]
    return analysis_row, report_row


def upsert_by_date(sheet, rows_to_upsert):
    existing = sheet.get_all_values()
    date_to_row = {str(r[0]).strip(): idx for idx, r in enumerate(existing, start=1) if idx > 1 and len(r) > 0}
    to_append = []
    for row in rows_to_upsert:
        ymd = str(row[0]).strip()
        if ymd in date_to_row:
            row_idx = date_to_row[ymd]
            sheet.update(range_name=f"A{row_idx}", values=[row], value_input_option="USER_ENTERED")
        else:
            to_append.append(row)
    if to_append:
        sheet.append_rows(to_append, value_input_option="USER_ENTERED")


def sync_window(lookback_days=3):
    phone = get_env_first("KEEP_PHONE", "KEEP_MOBILE")
    password = get_env_first("KEEP_PASSWORD")
    token = get_keep_token(phone, password)
    records = fetch_keep_records(token)
    cleaned_logs = parse_all_logs(records)
    api_weight = fetch_latest_weight_best_effort(token)

    spreadsheet = get_spreadsheet()
    now_local = datetime.now(TZ)
    today_ymd = now_local.strftime("%Y-%m-%d")
    effective_weight = sync_and_resolve_weight(spreadsheet, api_weight, today_ymd)

    yesterday = now_local - timedelta(days=1)
    start_window = yesterday - timedelta(days=lookback_days - 1)
    start_ymd = start_window.strftime("%Y-%m-%d")
    end_ymd = yesterday.strftime("%Y-%m-%d")

    raw_rows = [
        [
            l["isoDate"], l["type"], l["name"], l["kmDistance"], l["duration"], l["calorie"],
            l["avgHR"] or "", l["maxHR"] or "", l["elevation"], l["pace"], l["loadScore"],
            l["doneDate"], l["dataType"],
        ]
        for l in cleaned_logs
        if start_ymd <= l["isoDate"] <= end_ymd
    ]

    analysis_rows, report_rows = [], []
    for offset in range(lookback_days - 1, -1, -1):
        target_dt = yesterday - timedelta(days=offset)
        a_row, r_row = compute_day_metrics(cleaned_logs, target_dt, now_local, effective_weight)
        analysis_rows.append(a_row)
        report_rows.append(r_row)

    h1 = ["日期", "运动类型", "训练名称", "距离 km", "时长 秒", "消耗 kcal", "均心率 bpm", "最大心率 bpm", "爬升 m", "配速 秒/km", "负荷分", "完成日期", "dataType"]
    sheet1 = get_or_create_worksheet(spreadsheet, "训练记录", 5000, 15, h1)
    if raw_rows:
        existing = sheet1.get_all_values()
        existing_done_dates = {str(r[11]).strip() for r in existing[1:] if len(r) > 11}
        new_raw = [r for r in raw_rows if str(r[11]).strip() not in existing_done_dates]
        if new_raw:
            new_raw.sort(key=lambda x: str(x[11]))
            sheet1.append_rows(new_raw, value_input_option="USER_ENTERED")

    h2 = ["昨日日期", "本周已完成跑量 km", "近7天跑步次数", "近7天力量次数", "近7天跑步均心率", "Z2占比 %", "ACWR", "近7天有越野", "昨日跑距 km", "昨日力量次数", "昨日明细 JSON", "警告", "力量结构", "当前模式", "近7天总时长(分)", "动态建议方向", "最新体重 kg", "预留", "同步说明", "同步时间"]
    sheet2 = get_or_create_worksheet(spreadsheet, "每日分析", 1000, 22, h2)
    upsert_by_date(sheet2, analysis_rows)

    h3 = ["日期", "日报 Markdown 全文", "生成时间"]
    sheet3 = get_or_create_worksheet(spreadsheet, "每日日报", 1000, 5, h3)
    upsert_by_date(sheet3, report_rows)

    print(f"🎉 V3.1 完成 {start_ymd} 至 {end_ymd}（时区 {TZ_NAME}）增量同步与原位校准！当前参考体重: {effective_weight or '无'}")


if __name__ == "__main__":
    sync_window(lookback_days=3)
