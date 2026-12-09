# -*- coding: utf-8 -*-
import openpyxl
p1 = r"E:\System\数据源\船期.xlsx"
wb1 = openpyxl.load_workbook(p1, data_only=True)
ws1 = wb1["Sheet1"]
for r in range(2, ws1.max_row+1):
    a = ws1.cell(r,1).value
    b = ws1.cell(r,2).value
    c = ws1.cell(r,3).value
    d = ws1.cell(r,4).value
    t = ws1.cell(r,20).value
    print(f"{r:>3} | {a!r} | {b!r} | 合同={c!r} | 梯号={d!r} | 备注={t!r}")
