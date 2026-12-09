# -*- coding: utf-8 -*-
import openpyxl
p = r"E:\System\数据源\2026-12_发货梯号明细 (55).xlsx"
wb = openpyxl.load_workbook(p, data_only=True)
print("sheets:", wb.sheetnames)
for ws in wb.worksheets:
    print("---", ws.title, ws.max_row, ws.max_column)
    for r in range(1, min(ws.max_row, 5)+1):
        print(r, [ws.cell(r,c).value for c in range(1, ws.max_column+1)])
    if ws.title == '发货明细':
        # find header remark column
        headers = [ws.cell(1,c).value for c in range(1, ws.max_column+1)]
        print("headers:", headers)
        idx = headers.index('备注') + 1 if '备注' in headers else None
        print("备注 column:", idx)
        hits = []
        for r in range(2, ws.max_row+1):
            v = ws.cell(r, idx).value if idx else None
            if v is not None and '确认不发货' in str(v):
                hits.append((r, ws.cell(r,4).value, ws.cell(r,3).value, v, ws.cell(r,14).value if ws.max_column>=14 else None))
        print("hits:", len(hits))
        for h in hits[:50]: print(h)
