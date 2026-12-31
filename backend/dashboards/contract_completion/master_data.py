"""合同完成情况及周边模块的动态主数据服务。

运行期模块、大区、负责人、类别、业务别名和年度指标统一以数据库为准；
只有数据库尚未初始化时，才回退到 constants.py 的历史常量。
"""
import os
import re
import sqlite3
from collections import OrderedDict, defaultdict
from functools import lru_cache

from flask import g, has_app_context

from dashboards.contract_completion.constants import (
    ACCESSORY_MODULES,
    ANNUAL_TARGETS,
    CATEGORY_MAP,
    EIGHT_REGION_ORDER,
    MODULE_REGION,
    PERSON_MAP,
    REGION_DISPLAY,
    REGION_ORDER,
    TRADE_MODULES_ORDER,
)
from dashboards.contract_completion.year_utils import current_data_year


METRIC_FIELDS = (
    'sign_units', 'sign_amount', 'schedule_units', 'schedule_amount',
    'ship_units', 'ship_amount', 'payment',
)
_DB_TO_FIELD = {
    'sign_units': 'sign_units',
    'sign_amount': 'sign_amount',
    'schedule_units': 'schedule_units',
    'schedule_amount': 'schedule_amount',
    'ship_units': 'ship_units',
    'ship_amount': 'ship_amount',
    'payment_amount': 'payment',
    'payment': 'payment',
}

_DASH_MAP = {'－': '-', '—': '-', '–': '-', '−': '-', '﹣': '-'}
_SLASH_MAP = {'／': '/'}
_PAREN_MAP = {'（': '(', '）': ')'}
_INVALID_VALUES = {'', '#N/A', '#REF!', '#VALUE!', '0', '0.0', 'NONE', 'NAN'}
_STATIC_ALIASES = {
    '更新改造': '改造',
    '哈萨克斯坦-2/塔吉克斯坦': '塔吉克/哈萨克斯坦-2',
    '泰国-1': '泰国',
    '乌兹别克斯坦': '乌兹别克斯坦-1',
    '伊朗+阿曼': '阿曼',
    '孟加拉-1': '孟加拉',
    '秘鲁': '秘鲁-1',
}
_PERSON_SPLIT = re.compile(r'[／/、,，;；\s]+')
_PERSON_PLACEHOLDERS = {'', '（空）', '(空)', '空', '无', '待定', '/', '-', '—', '0', '#N/A'}


def _text(value):
    return '' if value is None else str(value).strip()


@lru_cache(maxsize=8192)
def _mapping_base(value):
    text = _text(value)
    for src, dst in _DASH_MAP.items():
        text = text.replace(src, dst)
    for src, dst in _SLASH_MAP.items():
        text = text.replace(src, dst)
    for src, dst in _PAREN_MAP.items():
        text = text.replace(src, dst)
    return re.sub(r'\s+', '', text)


@lru_cache(maxsize=8192)
def module_variants(value):
    base = _mapping_base(value)
    if not base:
        return frozenset()
    def _digit_dash(text):
        return re.sub(r'(?<=[\u4e00-\u9fff])(?=\d)', '-', text)

    seeds = {
        base,
        base.replace('一', '-'),
        base.replace('备件', '配件'),
        _digit_dash(base),
        _digit_dash(base.replace('备件', '配件')),
    }
    variants = set()
    for seed in seeds:
        variants.add(seed)
        variants.add(seed.replace('备件', '配件'))
    for item in list(variants):
        variants.add(item.replace('/', '+'))
        variants.add(item.replace('/', '-'))
        variants.add(item.replace('/', ''))
        variants.add(item.replace('-', ''))
        variants.add(item.replace('-', '/'))
        variants.add(_digit_dash(item))
        variants.add(_digit_dash(item.replace('-', '')))
    return frozenset(item for item in variants if item)


def _cache_bucket():
    if not has_app_context():
        return None
    try:
        return g._cc_master_data_cache
    except AttributeError:
        bucket = {}
        g._cc_master_data_cache = bucket
        return bucket


def clear_master_data_cache():
    if not has_app_context():
        return
    try:
        del g._cc_master_data_cache
    except AttributeError:
        pass


def _cached(key, loader):
    bucket = _cache_bucket()
    if bucket is None:
        return loader()
    if key not in bucket:
        bucket[key] = loader()
    return bucket[key]


def _direct_db_path():
    """无 Flask 上下文（脚本/离线任务）时解析 SQLite 文件路径。"""
    uri = os.environ.get('DATABASE_URL', '').strip()
    if uri:
        if uri.startswith('sqlite:///'):
            return uri[len('sqlite:///'):]
        if uri.startswith('sqlite:'):
            return ''
        return ''
    here = os.path.dirname(os.path.abspath(__file__))
    backend_dir = os.path.dirname(os.path.dirname(here))
    return os.path.join(backend_dir, 'instance', 'system.db')


def _direct_rows(sql, params=()):
    """直连 SQLite 读取；不可用/表不存在时返回 None。"""
    path = _direct_db_path()
    if not path or not os.path.isfile(path):
        return None
    try:
        conn = sqlite3.connect(path, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()
    except Exception:
        return None


def _direct_active_modules():
    rows = _direct_rows(
        "SELECT module_name, region, owner, assistant, assistant2, remark, "
        "category, sort_order, is_active FROM cc_module_master "
        "WHERE is_active = 1 ORDER BY sort_order, id"
    )
    if not rows:
        return None
    return [{
        'module_name': row.get('module_name') or '',
        'region': normalize_region(row.get('region') or ''),
        'owner': row.get('owner') or '',
        'assistant': row.get('assistant') or '',
        'assistant2': row.get('assistant2') or '',
        'remark': row.get('remark') or '',
        'category': row.get('category') or '',
        'sort_order': row.get('sort_order') or 0,
        'is_active': True,
    } for row in rows if row.get('module_name')]


def _fallback_modules():
    result = []
    for index, (name, region) in enumerate(MODULE_REGION.items()):
        result.append({
            'module_name': name,
            'region': normalize_region(region),
            'owner': PERSON_MAP.get(name, '') or '',
            'assistant': '',
            'assistant2': '',
            'remark': '',
            'category': CATEGORY_MAP.get(name, '') or '',
            'sort_order': index,
            'is_active': True,
        })
    return result


def _load_active_modules_db():
    if not has_app_context():
        direct = _direct_active_modules()
        return direct if direct is not None else _fallback_modules()
    from dashboards.contract_completion.models import ModuleMaster

    try:
        total = ModuleMaster.query.count()
        if total == 0:
            return _fallback_modules()
        rows = ModuleMaster.query.filter_by(is_active=True).order_by(
            ModuleMaster.sort_order, ModuleMaster.id
        ).all()
        return [row.to_dict() for row in rows]
    except Exception:
        return _fallback_modules()


def _load_has_module_master_db():
    from dashboards.contract_completion.models import ModuleMaster

    try:
        return ModuleMaster.query.count() > 0
    except Exception:
        return False


def has_module_master():
    if not has_app_context():
        rows = _direct_rows(
            "SELECT COUNT(*) AS total FROM cc_module_master"
        )
        return bool(rows and rows[0].get('total'))
    return _cached('has_module_master', _load_has_module_master_db)


def get_active_modules():
    return _cached('active_modules', _load_active_modules_db)


def get_active_module_names():
    return [item['module_name'] for item in get_active_modules() if item.get('module_name')]


def get_active_module_set():
    return set(get_active_module_names())


def _load_module_region_map():
    return {
        item['module_name']: normalize_region(item.get('region') or '')
        for item in get_active_modules()
        if item.get('module_name')
    }


def get_module_region_map():
    return _cached('module_region_map', _load_module_region_map)


def get_module_sort_order():
    return {name: index for index, name in enumerate(get_active_module_names())}


def get_region_order():
    regions = []
    for item in get_active_modules():
        region = normalize_region(item.get('region') or '')
        if region and region not in regions:
            regions.append(region)
    if any(region in EIGHT_REGION_ORDER for region in regions):
        return list(EIGHT_REGION_ORDER)
    if regions:
        ordered = [region for region in REGION_ORDER if region in regions]
        extra = [region for region in regions if region not in ordered]
        return ordered + extra
    return list(REGION_ORDER)


def normalize_region(value):
    text = _text(value)
    if not text:
        return ''
    if text in REGION_DISPLAY:
        text = REGION_DISPLAY[text]
    if text in EIGHT_REGION_ORDER:
        return text
    if text in REGION_ORDER:
        return text
    return ''


def is_valid_region(value):
    return bool(normalize_region(value))


def is_valid_mapping_value(value):
    text = _text(value)
    return bool(text) and text.upper() not in _INVALID_VALUES


def _load_alias_map_db():
    if not has_app_context():
        rows = _direct_rows(
            "SELECT alias_name, target_name FROM cc_module_alias "
            "WHERE alias_type IN ('rename', 'legacy') ORDER BY id"
        )
        if rows is None:
            return {}
        result = {}
        for row in rows:
            alias_name = _text(row.get('alias_name'))
            target = _text(row.get('target_name'))
            if not alias_name or not target:
                continue
            for variant in module_variants(alias_name):
                result[variant] = target
            result[alias_name] = target
        return result
    from dashboards.contract_completion.models import ModuleAlias

    try:
        rows = ModuleAlias.query.filter(
            ModuleAlias.alias_type.in_(('rename', 'legacy'))
        ).order_by(ModuleAlias.id).all()
    except Exception:
        return {}
    result = {}
    for row in rows:
        target = _text(row.target_name)
        if not row.alias_name or not target:
            continue
        alias_name = _text(row.alias_name)
        for variant in module_variants(alias_name):
            result[variant] = target
        result[alias_name] = target
    return result


def get_alias_map():
    """返回已生效的改别名映射；键同时包含原文和归一化写法。"""
    return _cached('alias_map', _load_alias_map_db)


def get_alias_records():
    if not has_app_context():
        rows = _direct_rows(
            "SELECT alias_name, target_name, alias_type, applied_at, created_at "
            "FROM cc_module_alias ORDER BY id"
        )
        return rows or []
    from dashboards.contract_completion.models import ModuleAlias

    try:
        return ModuleAlias.query.order_by(ModuleAlias.id).all()
    except Exception:
        return []


def _load_active_module_index():
    names = get_active_module_names()
    return {
        'names': names,
        'active_set': set(names),
        'by_base': {_mapping_base(name): name for name in names},
    }


def resolve_active_module_name(raw, active_names=None, alias_map=None):
    text = _text(raw)
    if not text:
        return ''
    if active_names is None:
        index = _cached('active_module_index', _load_active_module_index)
        candidates = index['names']
        if not candidates:
            return ''
        active_set = index['active_set']
        by_base = index['by_base']
    else:
        candidates = list(active_names)
        if not candidates:
            return ''
        active_set = set(candidates)
        by_base = {_mapping_base(name): name for name in candidates}
    if text in active_set:
        return text

    base = _mapping_base(text)
    if base in by_base:
        return by_base[base]

    aliases = alias_map if alias_map is not None else get_alias_map()

    def _candidate(target):
        target = _text(target)
        if not target:
            return ''
        if target in active_set:
            return target
        target_base = _mapping_base(target)
        if target_base in by_base:
            return by_base[target_base]
        return ''

    def _follow_aliases(target):
        """沿链式改名继续解析（例如 泰国-1 → 泰国 → 文莱/金三角）。"""
        seen = set()
        current = _text(target)
        for _ in range(6):
            if not current:
                break
            key = _mapping_base(current)
            if key in seen:
                break
            seen.add(key)
            nxt = aliases.get(current) or aliases.get(key)
            if not nxt:
                break
            resolved = _candidate(nxt)
            if resolved:
                return resolved
            current = nxt
        return ''

    target = aliases.get(text) or aliases.get(base)
    if target:
        resolved = _candidate(target) or _follow_aliases(target)
        if resolved:
            return resolved

    static_target = _STATIC_ALIASES.get(text) or _STATIC_ALIASES.get(base)
    if static_target:
        resolved = _follow_aliases(static_target) or _candidate(static_target)
        if resolved:
            return resolved

    variants = module_variants(text)
    hits = {name for key, name in by_base.items() if key in variants}
    if len(hits) == 1:
        return next(iter(hits))
    return ''


def resolve_module_name(raw, active_names=None, alias_map=None):
    resolved = resolve_active_module_name(raw, active_names=active_names, alias_map=alias_map)
    return resolved or _text(raw)


def get_module_region(module_name):
    resolved = resolve_active_module_name(module_name)
    region_map = get_module_region_map()
    if resolved and resolved in region_map:
        return normalize_region(region_map[resolved])
    if not has_module_master():
        return normalize_region(MODULE_REGION.get(_text(module_name), ''))
    return ''


def resolve_region(region, module_name=''):
    normalized = normalize_region(region)
    if normalized:
        return normalized
    return get_module_region(module_name)


def clean_person_names(value):
    text = _text(value)
    if not text:
        return []
    result = []
    for part in _PERSON_SPLIT.split(text):
        part = part.strip()
        if not part or part in _PERSON_PLACEHOLDERS:
            continue
        if len(part) > 30 or re.search(r'[0-9A-Za-z]', part):
            continue
        if part not in result:
            result.append(part)
    return result


def get_person_module_map(include_assistants=False):
    if not has_module_master():
        if include_assistants:
            result = {}
            for person, module in PERSON_MAP.items():
                if person and module:
                    result.setdefault(person, module)
            return result
        return dict(PERSON_MAP)

    result = {}
    for item in get_active_modules():
        module = item.get('module_name') or ''
        if not module:
            continue
        fields = [item.get('owner') or '']
        if include_assistants:
            fields.extend([item.get('assistant') or '', item.get('assistant2') or ''])
        for value in fields:
            for person in clean_person_names(value):
                if person not in result:
                    result[person] = module
    return result


def get_person_map():
    return get_person_module_map(include_assistants=False)


def get_category(module_name):
    resolved = resolve_active_module_name(module_name)
    if has_module_master():
        for item in get_active_modules():
            if item.get('module_name') == (resolved or module_name):
                return item.get('category') or CATEGORY_MAP.get(item.get('module_name'), '')
    return CATEGORY_MAP.get(resolved or module_name, '') or CATEGORY_MAP.get(module_name, '')


def get_category_map():
    if has_module_master():
        return {
            item['module_name']: item.get('category') or CATEGORY_MAP.get(item['module_name'], '')
            for item in get_active_modules() if item.get('module_name')
        }
    return dict(CATEGORY_MAP)


def is_trade_module(module_name):
    return '商贸' in _mapping_base(module_name)


def is_accessory_module(module_name):
    base = _mapping_base(module_name)
    return '配件' in base or '备件' in base


def is_renovation_module(module_name):
    base = _mapping_base(module_name)
    if base == '改造':
        return True
    if '改造' not in base:
        return False
    resolved = resolve_active_module_name(module_name)
    return bool(resolved) and _mapping_base(resolved) == '改造'


def is_trade_like_module(module_name):
    return (
        is_trade_module(module_name)
        or is_accessory_module(module_name)
        or is_renovation_module(module_name)
    )


def get_trade_like_modules():
    return [name for name in get_active_module_names() if is_trade_like_module(name)]


def get_accessory_modules():
    names = [name for name in get_active_module_names() if is_accessory_module(name)]
    if names:
        return names
    return [name for name in ACCESSORY_MODULES if is_accessory_module(name)]


def get_trade_modules_order():
    active = get_active_module_names()
    if active:
        trade = [name for name in active if is_trade_module(name)]
        accessory = [name for name in active if is_accessory_module(name)]
        renovation = [name for name in active if is_renovation_module(name)]
        ordered = []
        for group in (trade, accessory, renovation):
            for name in group:
                if name not in ordered:
                    ordered.append(name)
        if ordered:
            return ordered
    return list(TRADE_MODULES_ORDER)


def get_renovation_modules():
    names = [name for name in get_active_module_names() if is_renovation_module(name)]
    if names:
        return names
    if not has_module_master():
        return [name for name in MODULE_REGION if is_renovation_module(name)]
    return []


def get_renovation_module():
    """返回当前活跃的改造模块名（按名称规则动态识别，兼容改名别名）。"""
    names = get_renovation_modules()
    if names:
        return names[0]
    resolved = resolve_active_module_name('改造')
    if resolved:
        return resolved
    if not has_module_master() and '改造' in MODULE_REGION:
        return '改造'
    return ''


def _annual_targets_from_db_rows(rows):
    result = OrderedDict()
    for row in rows:
        module = _text(row.get('module_name'))
        if not module:
            continue
        field = _DB_TO_FIELD.get(row.get('metric_key'), row.get('metric_key'))
        if field not in METRIC_FIELDS:
            continue
        region = normalize_region(row.get('region') or '')
        values = result.setdefault(
            (region, module), {name: 0.0 for name in METRIC_FIELDS}
        )
        values[field] = row.get('target_value') or 0.0
    return dict(result)


def get_annual_targets(year=None):
    if year is None:
        year = current_data_year()
    if not has_app_context():
        master_count = _direct_rows(
            "SELECT COUNT(*) AS total FROM cc_module_master"
        )
        has_master = bool(master_count and (master_count[0].get('total') or 0) > 0)
        rows = _direct_rows(
            "SELECT region, module_name, metric_key, target_value FROM cc_annual_target "
            "WHERE target_year = ? AND module_name != ''", (year,)
        ) or []
        if not has_master:
            if rows:
                return _annual_targets_from_db_rows(rows)
            return {key: dict(value) for key, value in ANNUAL_TARGETS.items()}
        active_modules = get_active_modules()
        by_module = defaultdict(dict)
        for row in rows:
            field = _DB_TO_FIELD.get(row.get('metric_key'), row.get('metric_key'))
            if field in METRIC_FIELDS:
                by_module[row.get('module_name')][field] = row.get('target_value') or 0.0
        return {
            (item.get('region', ''), item['module_name']): {
                field: by_module.get(item['module_name'], {}).get(field, 0.0)
                for field in METRIC_FIELDS
            }
            for item in active_modules if item.get('module_name')
        }

    from dashboards.contract_completion.models import AnnualTarget

    try:
        rows = AnnualTarget.query.filter(
            AnnualTarget.target_year == year,
            AnnualTarget.module_name != '',
        ).all()
    except Exception:
        rows = []

    active_modules = get_active_modules()
    if not rows:
        if has_module_master():
            return {
                (item.get('region', ''), item['module_name']): {field: 0 for field in METRIC_FIELDS}
                for item in active_modules if item.get('module_name')
            }
        return {key: dict(value) for key, value in ANNUAL_TARGETS.items()}
    if not has_module_master():
        return _annual_targets_from_db_rows([
            {
                'region': row.region,
                'module_name': row.module_name,
                'metric_key': row.metric_key,
                'target_value': row.target_value,
            }
            for row in rows
        ])

    active_names = {item['module_name'] for item in active_modules if item.get('module_name')}
    by_module = defaultdict(dict)
    for row in rows:
        field = _DB_TO_FIELD.get(row.metric_key, row.metric_key)
        if field not in METRIC_FIELDS:
            continue
        by_module[row.module_name][field] = row.target_value or 0.0

    result = OrderedDict()
    for item in active_modules:
        module = item.get('module_name') or ''
        if not module:
            continue
        values = by_module.get(module, {})
        result[(item.get('region', ''), module)] = {
            field: values.get(field, 0.0) for field in METRIC_FIELDS
        }
    if not active_names and not has_module_master():
        for (region, module), values in ANNUAL_TARGETS.items():
            result[(region, module)] = dict(values)
    return dict(result)


def is_active_module(module_name):
    """当前模块是否仍在活跃主数据中；未初始化主数据时按历史常量回退。"""
    text = _text(module_name)
    if not text:
        return False
    if not has_module_master():
        return text in MODULE_REGION or bool(resolve_active_module_name(text))
    return bool(resolve_active_module_name(text))
