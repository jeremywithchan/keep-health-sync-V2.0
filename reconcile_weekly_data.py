from sync_keep_data import sync_window

if __name__ == "__main__":
    print("🔍 开始执行每周近 7 天全量对账与原位校准（V3.1）...")
    sync_window(lookback_days=7)
    print("✅ 近 7 天训练明细、每日分析（含全运动 ACWR）与每日日报已全部校准写回 Google 表格！")
