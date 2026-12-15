from sync_keep_data import (
    get_env_first,
    get_keep_token,
    fetch_keep_records,
    parse_all_logs,
    get_spreadsheet,
    get_or_create_worksheet,
)

if __name__ == "__main__":
    print("🚀 开始执行安全增量 Backfill 回填（保留全部历史，仅补齐缺失记录）...")
    phone = get_env_first("KEEP_PHONE", "KEEP_MOBILE")
    password = get_env_first("KEEP_PASSWORD")
    token = get_keep_token(phone, password)
    records = fetch_keep_records(token)
    cleaned_logs = parse_all_logs(records)

    all_rows = [
        [
            l["isoDate"], l["type"], l["name"], l["kmDistance"], l["duration"], l["calorie"],
            l["avgHR"] or "", l["maxHR"] or "", l["elevation"], l["pace"], l["loadScore"],
            l["doneDate"], l["dataType"],
        ]
        for l in cleaned_logs
    ]

    spreadsheet = get_spreadsheet()
    h1 = ["日期", "运动类型", "训练名称", "距离 km", "时长 秒", "消耗 kcal", "均心率 bpm", "最大心率 bpm", "爬升 m", "配速 秒/km", "负荷分", "完成日期", "dataType"]
    sheet = get_or_create_worksheet(spreadsheet, "训练记录", 5000, 15, h1)

    existing = sheet.get_all_values()
    existing_done_dates = {str(r[11]).strip() for r in existing[1:] if len(r) > 11}
    missing_rows = [r for r in all_rows if str(r[11]).strip() not in existing_done_dates]

    if missing_rows:
        missing_rows.sort(key=lambda x: str(x[11]))
        sheet.append_rows(missing_rows, value_input_option="USER_ENTERED")
        print(f"🎉 安全增量回填完成！新增补齐 {len(missing_rows)} 条缺失记录（原有 {len(existing_done_dates)} 条完好保留）。")
    else:
        print("✅ 所有历史与延迟同步记录均已完整存在，无需补填。")
