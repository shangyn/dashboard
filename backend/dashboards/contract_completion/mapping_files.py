"""「国家-市场-业务员」映射文件版本识别、选择与人员模块映射读取。"""
import os
import re

from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.constants import EIGHT_REGION_ORDER


EIGHT_MARKERS = (
    '2026年八大区模块',
    '2026八大区',
    '模块类型',
    '区总',
)
EIGHT_YEAR_PATTERN = re.compile(r'20\d{2}年?八大区')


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
    is_eight = (
        any(marker in headers for marker in EIGHT_MARKERS)
        or any(EIGHT_YEAR_PATTERN.search(value) for value in headers)
    )
    return 'eight' if is_eight else 'legacy'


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


PERSON_MODULE_SHEET = '所有人员对模块'
_PERSON_EMPTY = {'', '（空）', '(空)', '空', '无', '待定', '/', '-', '—', '0', '#N/A'}
_PERSON_SPLIT = '／/、,，;；'


def split_person_names(value):
    """人名归一化：去空白并拆分多个人名。"""
    text = '' if value is None else str(value).strip()
    if not text:
        return []
    names = []
    for part in re.split('[' + re.escape(_PERSON_SPLIT) + ']', text):
        name = part.strip()
        if name in _PERSON_EMPTY:
            continue
        names.append(name)
    return names


def load_person_module_map_from_workbook(workbook):
    """从「所有人员对模块」读取 人员 -> 模块 映射，缺失、空表或一人多模块时报错。"""
    if PERSON_MODULE_SHEET not in workbook.sheetnames:
        raise ValueError('未找到「%s」工作表' % PERSON_MODULE_SHEET)

    worksheet = workbook[PERSON_MODULE_SHEET]
    header_row = None
    person_col = None
    module_col = None
    for row_index, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
        cells = ['' if cell is None else str(cell).strip() for cell in row]
        if '人员' in cells and '模块' in cells:
            header_row = row_index
            person_col = cells.index('人员')
            module_col = cells.index('模块')
            break
    if header_row is None:
        raise ValueError('「%s」缺少「人员/模块」表头' % PERSON_MODULE_SHEET)

    mapping = {}
    conflicts = {}
    for row in worksheet.iter_rows(min_row=header_row + 1, values_only=True):
        person_value = row[person_col] if person_col < len(row) else None
        module_value = row[module_col] if module_col < len(row) else None
        module = '' if module_value is None else str(module_value).strip()
        if not module or module in _PERSON_EMPTY or module == '模块':
            continue
        for person in split_person_names(person_value):
            previous = mapping.get(person)
            if previous is not None and previous != module:
                modules = conflicts.setdefault(person, [previous])
                if module not in modules:
                    modules.append(module)
                continue
            mapping.setdefault(person, module)

    if conflicts:
        details = '；'.join(
            '%s（%s）' % (person, '、'.join(modules))
            for person, modules in sorted(conflicts.items())
        )
        raise ValueError('「%s」存在同一人员对应多个模块：%s' % (PERSON_MODULE_SHEET, details))
    if not mapping:
        raise ValueError('「%s」没有有效人员映射' % PERSON_MODULE_SHEET)
    return mapping


def load_person_module_map_from_file(path):
    """读取指定「国家-市场-业务员」表中的人员模块映射。"""
    if not path or not os.path.isfile(path):
        raise ValueError('映射表文件不存在')
    import openpyxl

    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        return load_person_module_map_from_workbook(workbook)
    finally:
        workbook.close()
