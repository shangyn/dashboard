'''
单月签排发填报 — 复用既有「国家-市场-业务员」表，把「人名」解析成系统正式模块名

数据来源（只读，绝不修改既有模块的任何文件与数据）：
    backend/uploads/contract_completion/contract_mapping/国家-市场-业务员*.xlsx
    该文件由既有「合同完成情况」模块上传维护，本模块只读取其中最新的一份。

为什么必须做归一化：
    同一张表里同一个模块会写成多种形态，例如
        越南－1（工厂） / 越南-1（工厂）      全角、半角破折号
        朝鲜／韩国 / 朝鲜-韩国                全角斜杠
        商贸-1 / 商贸1                        多余破折号
        埃及一1 / 埃及-1                      「一」被误写成破折号
        英国／意大利 / 英国意大利             斜杠有无
    必须折算到系统正式模块名，否则归属判定对不上（台账口径用的是正式名）。

判定原则：宁可漏，不可错。
    一个原始模块名会生成若干等价写法，只有当所有能对上的写法都指向同一个正式模块时才算解析成功；
    对不上、或指向多个 → 视为未解析，交由人工处理。
'''
import os
import re

from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.mapping_files import select_mapping_file

# 业务员表所在的既有上传目录（只读）
MAPPING_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'uploads', 'contract_completion', 'contract_mapping',
)
# 回退目录：尚未上传新表时，直接用项目「数据源/」下的最新一份
SOURCE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    '数据源',
)
MAPPING_PREFIX = '国家-市场-业务员'

GAZAO_MODULE = '改造'

# 表头里这些列不是人名（子串匹配）
_SKIP_HEADER_PARTS = ('大区', '国家', '组织', '岗位', '序号', '备注', '负责人', '区总')

# 表头「恰好」等于这些的列也不是人名（模块列本身单独处理）
_SKIP_HEADER_EXACT = ('模块', 'module', '模块类型')

# 这些不是模块，是表格里的标题行 / 合计行 / 组织名
_SKIP_MODULE_PARTS = ('大区', '合计', '小计', '个模块')

# 占位符，不是人名
_PLACEHOLDERS = ('（空）', '(空)', '空', '无', '待定', '/', '-', '—')

# 人名前后缀：前任、暂时接管
_PREFIXES = ('原', '前')
_SUFFIXES = ('暂时代管', '暂时兼管', '代管', '兼管')

_SPLIT_CHARS = '／/、,，;；'

_DASH_MAP = {'－': '-', '—': '-', '–': '-', '−': '-', '﹣': '-'}
_SLASH_MAP = {'／': '/'}
_PAREN_MAP = {'（': '(', '）': ')'}
_ONE = '一'

# 源表里的固定别名写法 -> 系统正式模块名（仅保留写法确实不同、无法由
# 破折号/斜杠/括号归一自动对上的；其余一律由 _variants 自动匹配）
_MODULE_ALIASES = {
    '泰国－1': '泰国',
    '哈萨克斯坦－2／塔吉克斯坦': '塔吉克/哈萨克斯坦-2',
    '更新改造': '改造',
}

# 模主/模块对应关系的权威 sheet：逐人一行、专表专用；其它 sheet 只做补充
# 2026-09-30 起源表改名为「模块-模主-助理」，旧名保留兼容
AUTHORITATIVE_SHEET = '模块-模主-助理'
AUTHORITATIVE_SHEET_ALIASES = ('模块-模主-助理', '任命令模块-模主')


def _text(value):
    return '' if value is None else str(value).strip()


def _base(text):
    '''基础归一化：去空白 + 全角转半角（破折号 / 斜杠 / 括号）'''
    value = _text(text)
    for src, dst in _DASH_MAP.items():
        value = value.replace(src, dst)
    for src, dst in _SLASH_MAP.items():
        value = value.replace(src, dst)
    for src, dst in _PAREN_MAP.items():
        value = value.replace(src, dst)
    return re.sub(r'\s+', '', value)


_ALIAS_TABLE = tuple((_base(key), value) for key, value in _MODULE_ALIASES.items())


def _variants(text):
    '''一个模块名的若干等价写法'''
    base = _base(text)
    if not base:
        return set()
    out = {base}
    out.add(base.replace(_ONE, '-'))
    out.add(base.replace('/', '+'))
    out.add(base.replace('/', '-'))
    out.add(base.replace('/', ''))
    out.add(base.replace('-', ''))
    out.add(base.replace('-', '/'))
    return {item for item in out if item}


class ModuleResolver:
    '''把各种写法的模块名折算成系统正式模块名'''

    def __init__(self, module_names):
        self._keys = {}
        self._names = set()
        for name in module_names:
            if name:
                self._names.add(name)
                self._keys.setdefault(_base(name), name)

    def resolve(self, raw):
        '''返回可能对应的正式模块名集合（空集 = 未解析）'''
        base = _base(raw)
        if not base:
            return set()
        dynamic = md.resolve_active_module_name(raw)
        if dynamic and (not self._names or dynamic in self._names):
            return {dynamic}
        for alias, target in _ALIAS_TABLE:
            if base == alias:
                canonical = self._keys.get(_base(target))
                if canonical:
                    return {canonical}
                break  # 别名目标在当前模块表里不存在 → 退回自动匹配，避免整行丢失
        hits = set()
        for variant in _variants(raw):
            canonical = self._keys.get(variant)
            if canonical:
                hits.add(canonical)
        return hits


def clean_person(raw):
    '''规整人名为若干候选（可能一人多名，如 马月/马玉）'''
    text = re.sub(r'\s+', '', _text(raw))
    if not text or text in _PLACEHOLDERS:
        return []
    for suffix in _SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
    for prefix in _PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix) + 1:
            text = text[len(prefix):]
    results = []
    for part in re.split('[' + re.escape(_SPLIT_CHARS) + ']', text):
        part = part.strip()
        if not part or part in _PLACEHOLDERS:
            continue
        if len(part) > 20 or re.search(r'[0-9A-Za-z]', part):
            continue
        results.append(part)
    return results


def canonical_modules():
    '''系统正式模块名：国家映射表 + 商贸模块 + 改造 + 常量模块表（含暂无国家绑定的模块）'''
    if md.has_module_master():
        active = md.get_active_module_names()
        if active:
            return set(active)
    from dashboards.contract_completion.models import CountryMapping, TradeModuleData
    from dashboards.contract_completion.constants import MODULE_REGION

    names = {item.module_name for item in CountryMapping.query.all() if item.module_name}
    names.update(item.module_name for item in TradeModuleData.query.all() if item.module_name)
    names.update(MODULE_REGION)
    renovation = md.get_renovation_module()
    if renovation:
        names.add(renovation)
    names.add(GAZAO_MODULE)
    return names


def latest_mapping_file():
    '''当前版本的「国家-市场-业务员」表：上传目录与 数据源/ 里按版本优先、最新时间选择；找不到返回 None'''
    paths = []
    for directory in (MAPPING_DIR, SOURCE_DIR):
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            if not name.startswith(MAPPING_PREFIX):
                continue
            if not name.lower().endswith(('.xlsx', '.xls')):
                continue
            path = os.path.join(directory, name)
            try:
                os.path.getmtime(path)
            except OSError:
                continue
            paths.append(path)
    return select_mapping_file(paths)


def _load_sheet_rows(path):
    '''读取工作簿所有 sheet → {sheet 名: 二维文本列表}'''
    if path.lower().endswith('.xls'):
        import xlrd
        book = xlrd.open_workbook(path)
        result = {}
        for sheet in book.sheets():
            result[sheet.name] = [
                [_text(sheet.cell_value(r, c)) for c in range(sheet.ncols)]
                for r in range(sheet.nrows)
            ]
        return result

    import openpyxl
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        result = {}
        for name in workbook.sheetnames:
            result[name] = [
                [_text(cell) for cell in row]
                for row in workbook[name].iter_rows(values_only=True)
            ]
        return result
    finally:
        workbook.close()


def _header_index(rows):
    '''表头所在行：表格首行常是标题，真正的表头在第 2 行'''
    for index in range(min(2, len(rows))):
        if any(cell == '模块' for cell in rows[index]):
            return index
    return None


def _is_module_row(value):
    if not value or value == '模块':
        return False
    return not any(part in value for part in _SKIP_MODULE_PARTS)


def _person_column_indexes(header, module_col, width):
    columns = []
    for index in range(width):
        if index == module_col:
            continue
        label = header[index] if index < len(header) else ''
        if label and (label in _SKIP_HEADER_EXACT
                      or any(part in label for part in _SKIP_HEADER_PARTS)):
            continue
        columns.append(index)
    return columns


def authoritative_persons(path=None):
    '''返回「模块-模主-助理」表中出现过的所有人员（按表头动态定位人员列）'''
    path = path or latest_mapping_file()
    if not path:
        return set()
    persons = set()
    sheets = _load_sheet_rows(path)
    for sheet_name in AUTHORITATIVE_SHEET_ALIASES:
        rows = sheets.get(sheet_name)
        if not rows:
            continue
        header_index = _header_index(rows)
        if header_index is None:
            continue
        header = rows[header_index]
        module_col = next(
            (index for index, cell in enumerate(header) if cell == '模块'),
            None,
        )
        if module_col is None:
            continue
        data_rows = rows[header_index + 1:]
        width = len(header)
        for row in data_rows:
            width = max(width, len(row))
        for col in _person_column_indexes(header, module_col, width):
            for row in data_rows:
                value = row[col] if col < len(row) else ''
                for person in clean_person(value):
                    persons.add(person)
    return persons


def extract_person_modules(path, resolver=None):
    '''从业务员表里抽出 人名 → 正式模块名集合，以及未解析的模块写法

    模主对应关系以「模块-模主-助理」为准：这张表里命中的人只认它的结果，
    即使模块名没认出来也不算其它 sheet 的推断值（宁可漏，不可错）；
    其余 sheet 只用来补这张表没覆盖到的人。
    '''
    resolver = resolver or ModuleResolver(canonical_modules())
    authoritative = {}
    fallback = {}
    authoritative_seen = set()
    unresolved = set()

    for sheet_name, rows in _load_sheet_rows(path).items():
        if '人事表' in sheet_name:
            continue
        is_authoritative = sheet_name in AUTHORITATIVE_SHEET_ALIASES
        target = authoritative if is_authoritative else fallback
        header_index = _header_index(rows)
        if header_index is None:
            continue
        header = rows[header_index]
        module_col = None
        for index, cell in enumerate(header):
            if cell == '模块':
                module_col = index
                break
        if module_col is None:
            continue

        data_rows = rows[header_index + 1:]
        width = len(header)
        for row in data_rows:
            width = max(width, len(row))

        person_cols = _person_column_indexes(header, module_col, width)
        if not person_cols:
            continue

        for row in data_rows:
            raw_module = row[module_col] if module_col < len(row) else ''
            if not _is_module_row(raw_module):
                continue
            modules = resolver.resolve(raw_module)
            if not modules:
                unresolved.add(raw_module)
                if is_authoritative:
                    for col in person_cols:
                        value = row[col] if col < len(row) else ''
                        for person in clean_person(value):
                            authoritative_seen.add(person)
                continue
            for col in person_cols:
                value = row[col] if col < len(row) else ''
                for person in clean_person(value):
                    if is_authoritative:
                        authoritative_seen.add(person)
                    target.setdefault(person, set()).update(modules)

    person2modules = dict(fallback)
    person2modules.update(authoritative)
    for person in authoritative_seen:
        person2modules.setdefault(person, set())

    return person2modules, unresolved, resolver


def load_person_modules(path=None):
    '''读取业务员表；主数据已初始化时优先以数据库模块主数据为准'''
    explicit_path = path
    path = path or latest_mapping_file()
    if not explicit_path and md.has_module_master():
        active_modules = md.get_active_modules()
        if active_modules:
            person2modules = {}
            for item in active_modules:
                module = item.get('module_name') or ''
                if not module:
                    continue
                for field in ('owner', 'assistant', 'assistant2'):
                    for person in md.clean_person_names(item.get(field) or ''):
                        person2modules.setdefault(person, set()).add(module)
            resolver = ModuleResolver(md.get_active_module_names())
            return {
                'path': path or '数据库模块主数据',
                'person2modules': person2modules,
                'unresolved': set(),
                'resolver': resolver,
            }
    if not path:
        raise FileNotFoundError(
            '未找到「国家-市场-业务员」表，请先在「合同完成情况」模块上传该表'
        )
    person2modules, unresolved, resolver = extract_person_modules(path)
    return {
        'path': path,
        'person2modules': person2modules,
        'unresolved': unresolved,
        'resolver': resolver,
    }
