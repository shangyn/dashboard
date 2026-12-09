# -*- coding: utf-8 -*-
import openpyxl, sys
io = sys.stdout
paths = [r"E:\System\数据源\船期.xlsx", r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"]
for p in paths:
    print("=" * 80)
    print(p)
    wb = openpyxl.load_workbook(p, data_only=True)
    for ws in wb.worksheets:
        print("--- sheet:", ws.title, ws.max_row, ws.max_column)
        for r in range(1, min(ws.max_row, 6) + 1):
            vals = [ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)]
            print(r, vals)
