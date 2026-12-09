# -*- coding: utf-8 -*-
import openpyxl
p2 = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
wb = openpyxl.load_workbook(p2, data_only=False)
print("sheetnames:", wb.sheetnames)
for ws in wb.worksheets:
    print("---", ws.title, "dims", ws.dimensions, "merged", list(ws.merged_cells.ranges)[:10])
    formulas = []
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith('='):
                formulas.append((cell.coordinate, cell.value))
    print("formula count:", len(formulas), formulas[:10])
    print("data validations:", len(ws.data_validations.dataValidation))
    print("conditional formatting:", len(list(ws.conditional_formatting)))
    print("images:", len(ws._images), "charts:", len(ws._charts))
print("defined names:", list(wb.defined_names))
