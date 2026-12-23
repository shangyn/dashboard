"""「国家-市场-业务员」映射文件版本识别与选择。"""
import os

from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.constants import EIGHT_REGION_ORDER


EIGHT_MARKERS = (
    '2026年八大区模块',
    '2026八大区',
    '模块类型',
    '区总',
)


def _header_values(path):
    values = []
    try:
        if path.lower().endswith('.xls'):
            import xlrd

            book = xlrd.open_workbook(path, on_demand=True)
            try:
                for sheet in book.sheets():
                    if sheet.name != 'Sheet3' and '模块' not in sheet.name:
                        continue
                    for row_index in range(min(5, sheet.nrows)):
                        values.extend(
                            str(sheet.cell_value(row_index, col) or '').strip()
                            for col in range(sheet.ncols)
                        )
            finally:
                book.release_resources()
        else:
            import openpyxl

            workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                for name in workbook.sheetnames:
                    if name != 'Sheet3' and '模块' not in name:
                        continue
                    worksheet = workbook[name]
                    for row in worksheet.iter_rows(min_row=1, max_row=5, values_only=True):
                        values.extend(str(cell or '').strip() for cell in row)
            finally:
                workbook.close()
    except Exception:
        return []
    return values


def mapping_file_kind(path):
    """返回 'eight' 或 'legacy'，用于判断映射表是否为八大区版本。"""
    headers = set(_header_values(path))
    return 'eight' if any(marker in headers for marker in EIGHT_MARKERS) else 'legacy'


def _target_kind():
    if not md.has_module_master():
        return ''
    active_regions = {
        md.normalize_region(item.get('region') or '')
        for item in md.get_active_modules()
    }
    return 'eight' if active_regions & set(EIGHT_REGION_ORDER) else 'legacy'


def select_mapping_file(paths, prefer_eight_when_unknown=True):
    """按当前主数据版本优先、同版本按修改时间最新选择映射表。"""
    entries = []
    for path in paths:
        if not path or not os.path.isfile(path):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        entries.append((mtime, path, mapping_file_kind(path)))
    if not entries:
        return None

    target_kind = _target_kind()
    if not target_kind and prefer_eight_when_unknown:
        if any(kind == 'eight' for _, _, kind in entries):
            target_kind = 'eight'

    if target_kind:
        matched = [entry for entry in entries if entry[2] == target_kind]
        if matched:
            entries = matched
    return max(entries, key=lambda entry: (entry[0], entry[1]))[1]
