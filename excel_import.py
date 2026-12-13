from openpyxl import load_workbook

ALIASES = {
    "account": ["登录账号", "账号", "用户名"],
    "password": ["登录密码", "密码"],
    "trade": ["工种", "考试工种"],
    "center": ["考试中心名称", "考试中心", "考场中心"],
    "site": ["考试点名称", "考试点", "考场地区", "考点名称"],
}

def read_candidates(path):
    # 修复 V2 句柄泄漏：read_only 模式必须显式 wb.close()，
    # 否则 Windows 上文件被占用（WinError 32），无法再次读取/删除。
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        rows = ws.iter_rows(values_only=True)
        headers = [str(x).strip() if x is not None else "" for x in next(rows, [])]
        index = {}
        for key, names in ALIASES.items():
            found = next((headers.index(n) for n in names if n in headers), None)
            if found is None:
                raise ValueError(f"缺少必要列：{names[0]}")
            index[key] = found
        out = []
        for line_no, row in enumerate(rows, start=2):
            if not any(v is not None and str(v).strip() for v in row):
                continue
            item = {k: (str(row[i]).strip() if i < len(row) and row[i] is not None else "") for k, i in index.items()}
            missing = [k for k, v in item.items() if not v]
            if missing:
                raise ValueError(f"第 {line_no} 行存在空字段：{', '.join(missing)}")
            item["row"] = line_no
            out.append(item)
        if not out:
            raise ValueError("Excel 中没有考生数据")
        return out
    finally:
        wb.close()
