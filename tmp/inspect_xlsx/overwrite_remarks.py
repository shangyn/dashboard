# -*- coding: utf-8 -*-
"""
按「合同号 + 梯号」把 船期.xlsx 的 T 列备注覆盖到
2026-12_发货梯号明细 (53).xlsx 的 N 列备注，输出新的 Excel。
"""
import importlib.util
import os
import re
from collections import defaultdict, Counter

import openpyxl

SRC = r"E:\System\数据源\船期.xlsx"
DST = r"E:\System\数据源\2026-12_发货梯号明细 (53).xlsx"
OUT = r"E:\System\数据源\2026-12_发货梯号明细 (53)_覆盖备注.xlsx"

HELPER = r"E:\System\backend\ship_tracking\excel_reader.py"
spec = importlib.util.spec_from_file_location("ship_excel_reader", HELPER)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
normalize_text = helper.normalize_text
canonical_ladder = helper.canonical_ladder
expand_ladder_ranges = helper.expand_ladder_ranges

SHIPPING_CONTRACT_RE = re.compile(r"(?:DHT|DYT)[A-Z0-9-]+", re.IGNORECASE)
SHIPPING_LADDER_RE = re.compile(r"\d+\s*#?\s*(?:[-~～至]\s*\d+\s*#?)?")


def shipping_contracts(value):
    text = str(value or "").replace("\u3000", " ")
    return [canonical_ladder(token) for token in SHIPPING_CONTRACT_RE.findall(text.upper()) if canonical_ladder(token)]


def shipping_chunks(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    lines = [normalize_text(line) for line in text.split("\n") if normalize_text(line)]
    if len(lines) > 1:
        return lines
    if not text.strip():
        return []
    parts = [normalize_text(part) for part in re.split(r"\s{2,}", text.strip()) if normalize_text(part)]
    return parts or [normalize_text(text)]


def chunk_expression(value):
    text = normalize_text(value).replace("＃", "#").replace("－", "-")
    tokens = []
    for match in SHIPPING_LADDER_RE.findall(text):
        token = normalize_text(match)
        if token and token not in tokens:
            tokens.append(token)
    return ",".join(tokens)


def expand_chunk(contract_no, chunk):
    result = []
    contract_key = canonical_ladder(contract_no)
    for token in chunk_expression(chunk).split(","):
        if not token:
            continue
        for ladder in expand_ladder_ranges(token, contract_no=contract_no):
            key = canonical_ladder(ladder)
            if contract_key and "/" not in key:
                key = "%s/%s" % (contract_key, key)
            if key and key not in result:
                result.append(key)
    return result


# ---------- 读取船期 ----------
src_wb = openpyxl.load_workbook(SRC, data_only=True)
src_ws = src_wb["Sheet1"]

source_remarks = {}              # key -> 最后出现的非空备注
source_occurrences = defaultdict(list)  # key -> [(row, remark)]
skipped_rows = []
ambiguous_rows = []
conflicts = []

for row_no in range(2, src_ws.max_row + 1):
    contract_text = src_ws.cell(row_no, 3).value
    ladder_text = src_ws.cell(row_no, 4).value
    remark = normalize_text(src_ws.cell(row_no, 20).value)

    contracts = shipping_contracts(contract_text)
    chunks = shipping_chunks(ladder_text)
    if not any([contract_text, ladder_text, remark]):
        continue
    if not contracts:
        skipped_rows.append((row_no, "缺少合同号", contract_text, ladder_text))
        continue
    if not chunks:
        skipped_rows.append((row_no, "缺少梯号", contract_text, ladder_text))
        continue

    if len(contracts) == 1:
        pairs = [(contracts[0], " ".join(chunks))]
    elif len(chunks) <= 1:
        pairs = [(contract_no, chunks[0] if chunks else "") for contract_no in contracts]
    else:
        if len(contracts) != len(chunks):
            ambiguous_rows.append((row_no, contracts, chunks))
        pairs = []
        for index, contract_no in enumerate(contracts):
            if index >= len(chunks):
                break
            pairs.append((contract_no, chunks[index]))

    seen_keys = []
    for contract_no, chunk in pairs:
        for key in expand_chunk(contract_no, chunk):
            if key not in seen_keys:
                seen_keys.append(key)

    if not seen_keys:
        skipped_rows.append((row_no, "梯号无法展开", contract_text, ladder_text))
        continue

    if remark:
        for key in seen_keys:
            previous = source_remarks.get(key)
            if previous is not None and previous != remark:
                conflicts.append((key, row_no, previous, remark))
            source_remarks[key] = remark
            source_occurrences[key].append((row_no, remark))
    else:
        for key in seen_keys:
            source_occurrences[key].append((row_no, ""))

print("船期数据行:", src_ws.max_row - 1)
print("解析出的唯一梯号键:", len(source_occurrences))
print("有非空备注的梯号键:", len(source_remarks))
print("缺合同/梯号而未参与匹配的行:", len(skipped_rows))
for item in skipped_rows:
    print("  skip row", item[0], item[1], repr(item[2]), repr(item[3]))
print("合同号/梯号段数量不一致的行:", len(ambiguous_rows))
for item in ambiguous_rows:
    print("  ambiguous row", item[0], item[1], item[2])
print("同一梯号出现多个不同非空备注:", len(conflicts))
for key, row_no, old, new in conflicts:
    print("  conflict", key, "row", row_no, repr(old), "->", repr(new), "(后出现值生效)")

# ---------- 覆盖目标明细备注 ----------
dst_wb = openpyxl.load_workbook(DST, data_only=False)
dst_ws = dst_wb["发货明细"]
if normalize_text(dst_ws.cell(1, 14).value) != "备注":
    raise RuntimeError("目标表第 14 列不是「备注」，实际为：%r" % dst_ws.cell(1, 14).value)

stats = Counter()
changed_rows = []
matched_keys = set()

for row_no in range(2, dst_ws.max_row + 1):
    contract_no = normalize_text(dst_ws.cell(row_no, 3).value)
    ladder_no = normalize_text(dst_ws.cell(row_no, 4).value)
    if not contract_no or not ladder_no:
        continue
    key = canonical_ladder(ladder_no)
    if key not in source_remarks:
        continue
    matched_keys.add(key)
    new_remark = source_remarks[key]
    old_value = dst_ws.cell(row_no, 14).value
    old_remark = normalize_text(old_value)
    if old_remark == new_remark:
        stats["unchanged"] += 1
        continue
    if old_remark:
        stats["overwritten"] += 1
    else:
        stats["filled"] += 1
    dst_ws.cell(row_no, 14).value = new_remark
    changed_rows.append((row_no, contract_no, ladder_no, old_value, new_remark))

print("目标明细行数:", dst_ws.max_row - 1)
print("命中有非空船期备注的明细行:", stats["unchanged"] + stats["overwritten"] + stats["filled"])
print("  原本为空、已填入:", stats["filled"])
print("  原本非空、已覆盖:", stats["overwritten"])
print("  字符串已一致、未改动:", stats["unchanged"])
print("船期中有非空备注但明细中找不到的梯号键:", len(set(source_remarks) - matched_keys))
for key in sorted(set(source_remarks) - matched_keys)[:50]:
    print("  unmatched source key:", key, "remark:", repr(source_remarks[key]))

dst_wb.save(OUT)
print("输出文件:", OUT)

# ---------- 复核输出 ----------
check_wb = openpyxl.load_workbook(OUT, data_only=True)
check_ws = check_wb["发货明细"]
bad = []
for row_no, contract_no, ladder_no, old_value, new_remark in changed_rows:
    actual = normalize_text(check_ws.cell(row_no, 14).value)
    if actual != new_remark:
        bad.append((row_no, actual, new_remark))
print("复核改动行数:", len(changed_rows), "不一致:", len(bad))
for item in bad[:20]:
    print("  verify mismatch", item)
print("输出文件大小:", os.path.getsize(OUT), "bytes")
