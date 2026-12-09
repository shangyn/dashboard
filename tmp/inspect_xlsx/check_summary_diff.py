# -*- coding: utf-8 -*-
import openpyxl
orig = openpyxl.load_workbook(r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx", data_only=True)["发货汇总"]
out = openpyxl.load_workbook(r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx", data_only=True)["发货汇总"]
for r in range(1, max(orig.max_row,out.max_row)+1):
    for c in range(1, max(orig.max_column,out.max_column)+1):
        if orig.cell(r,c).value != out.cell(r,c).value:
            print(r,c,repr(orig.cell(r,c).value),'->',repr(out.cell(r,c).value))
