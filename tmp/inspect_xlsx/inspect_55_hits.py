# -*- coding: utf-8 -*-
import openpyxl
p = r"E:\System\数据源\2026-12_发货梯号明细 (55).xlsx"
ws = openpyxl.load_workbook(p, data_only=True)["发货明细"]
for r in [537,538,545,546,547,551,552,578,579,764,803,804]:
    print(r, [ws.cell(r,c).value for c in range(1,15)])
