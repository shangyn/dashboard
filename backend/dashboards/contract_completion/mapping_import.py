"""国家-市场-业务员表导入、动态主数据刷新与历史数据迁移。

事务型入口：模块主数据、国家映射、历史数据迁移、年度目标与名单保护要么全部成功，
要么整批回滚；非致命问题写入 mapping_report.txt。
"""
import os
import re
from collections import Counter, defaultdict
from datetime import datetime

import openpyxl

from models import db
from dashboards.contract_completion import master_data as md
from dashboards.contract_completion.constants import (
    ANNUAL_TARGET_METRIC_KEYS,
    CATEGORY_MAP,
    MODULE_REGION,
    PERSON_MAP,
)
from dashboards.contract_completion.models import (
    AnnualTarget,
    CountryMapping,
    LedgerContract,
    ModuleAlias,
    ModuleMaster,
    OverseasDiff,
    ScheduleTracking,
    ShipmentData,
    TradeCompanySummary,
    TradeModuleData,
)


_MODULE_SHEETS = ('模块-模主-助理', '任命令模块-模主', '模主+助理对应模块')
_INVALID_TOKENS = {
    '', '#N/A', '#REF!', '#VALUE!', '#DIV/0!', '#NAME?', '#NUM!',
    '0', '0.0', 'NONE', 'NAN', 'N/A',
}
_MF_INPUT_SUM_FIELDS = (
    'sign_units', 'sign_amount', 'prod_units', 'prod_amount',
    'ship_manual_units', 'ship_manual_amount', 'payment_amount',
    'commission_amount', 'install_amount', 'travel_amount',
    'other_expense_amount',
)
_TRADE_SUM_FIELDS = ('sign_amount', 'payment_amount', 'schedule_amount', 'ship_amount')
_OVERSEAS_DIFF_FIELDS = ('sign_diff', 'schedule_diff', 'ship_diff', 'payment_diff')
_METRIC_DB_KEYS = list(dict.fromkeys(ANNUAL_TARGET_METRIC_KEYS.values()))


def _text(value):
    return '' if value is None else str(value).strip()


def _is_invalid(value):
    return _text(value).upper() in _INVALID_TOKENS


def _base_name(value):
    text = _text(value)
    replacements = {
        '－': '-', '—': '-', '–': '-', '−': '-', '﹣': '-',
        '／': '/', '（': '(', '）': ')',
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    return re.sub(r'\s+', '', text)


def _build_variant_index(names):
    index = defaultdict(set)
    for name in names:
        if not name:
            continue
        index[name].add(name)
        index[_base_name(name)].add(name)
        for variant in md.module_variants(name):
            index[variant].add(name)
    return index


def _match_name(raw, candidate_names, variant_index=None):
    text = _text(raw)
    if not text:
        return ''
    names = set(candidate_names)
    if text in names:
        return text
    base = _base_name(text)
    for name in names:
        if _base_name(name) == base:
            return name
    index = variant_index if variant_index is not None else _build_variant_index(names)
    hits = set(index.get(text, ())) | set(index.get(base, ()))
    for variant in md.module_variants(text):
        hits.update(index.get(variant, ()))
    if len(hits) == 1:
        return next(iter(hits))
    return ''


def _find_module_sheet(workbook):
    for name in _MODULE_SHEETS:
        if name in workbook.sheetnames:
            return workbook[name]
    for sheet_name in workbook.sheetnames:
        if sheet_name == 'Sheet3' or '人事' in sheet_name:
            continue
        ws = workbook[sheet_name]
        for row in ws.iter_rows(min_row=1, max_row=6, values_only=True):
            cells = [_text(cell) for cell in row]
            if '模块' in cells and ('模主' in cells or any('助理' in cell for cell in cells)):
                return ws
    raise ValueError('未找到「模块-模主-助理」工作表')


def _find_sheet3(workbook):
    for name in workbook.sheetnames:
        if name == 'Sheet3':
            return workbook[name]
    for name in workbook.sheetnames:
        if 'Sheet3' in name:
            return workbook[name]
    candidates = [n for n in workbook.sheetnames if '人事' not in n]
    if len(candidates) >= 3:
        return workbook[candidates[2]]
    raise ValueError('未找到 Sheet3 工作表')


def _find_header(ws, predicate, max_rows=6):
    for row_index, row in enumerate(ws.iter_rows(min_row=1, max_row=max_rows, values_only=True), start=1):
        cells = [_text(cell) for cell in row]
        if predicate(cells):
            return row_index, cells
    return None, []


def _column_index(header, exact=(), contains=(), exclude=()):
    for index, value in enumerate(header):
        if value and value in exact and not any(part in value for part in exclude):
            return index
    for index, value in enumerate(header):
        if not value or any(part in value for part in exclude):
            continue
        if any(key in value for key in contains):
            return index
    return None


def _join_people(value):
    names = []
    for name in md.clean_person_names(value):
        if name in ('不设助理', '不设', '暂无', '无'):
            continue
        if name not in names:
            names.append(name)
    return '、'.join(names)


def _split_people(value):
    return md.clean_person_names(value)


def _parse_module_sheet(ws):
    header_row, header = _find_header(
        ws,
        lambda cells: '模块' in cells and ('模主' in cells or any('助理' in cell for cell in cells)),
    )
    if not header_row:
        raise ValueError('「模块-模主-助理」缺少表头（需要 模块 / 模主 / 助理）')

    module_col = _column_index(header, exact=('模块', '模块名称'), contains=('模块',), exclude=('负责人',))
    owner_col = _column_index(header, exact=('模主',), contains=('模主',))
    remark_col = _column_index(header, exact=('备注',), contains=('备注',))
    region_col = _column_index(header, exact=('负责人', '大区', '区域'), contains=('负责人', '大区', '区域'), exclude=('备注',))
    if module_col is None:
        raise ValueError('「模块-模主-助理」缺少「模块」列')
    if owner_col is None:
        owner_col = _column_index(header, contains=('模主', '经理'))

    if owner_col is not None:
        end = len(header)
        for boundary in (remark_col, region_col):
            if boundary is not None and boundary > owner_col:
                end = min(end, boundary)
        assistant_cols = list(range(owner_col + 1, end))
    else:
        assistant_cols = [i for i, value in enumerate(header) if value and '助理' in value]

    modules = []
    seen = set()
    seen_rows = set()
    person_names = set()
    table_max_col = max([i for i, value in enumerate(header) if value] or [module_col]) + 1

    for row_index, row in enumerate(ws.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
        values = list(row)
        name = _text(values[module_col]) if module_col < len(values) else ''
        if not name or name in ('模块', '模块名称') or _is_invalid(name):
            continue
        if any(part in name for part in ('合计', '小计', '个模块')):
            continue
        if name in seen:
            raise ValueError('模块主数据存在重复模块：%s' % name)
        seen.add(name)
        seen_rows.add(row_index)

        owner = _join_people(values[owner_col] if owner_col is not None and owner_col < len(values) else '')
        assistants = []
        for col in assistant_cols:
            if col < len(values):
                value = _join_people(values[col])
                if value:
                    assistants.append(value)
        assistant = assistants[0] if assistants else ''
        assistant2 = assistants[1] if len(assistants) > 1 else ''
        if len(assistants) > 2:
            assistant2 = '、'.join(assistants[1:])

        remark = _text(values[remark_col]) if remark_col is not None and remark_col < len(values) else ''
        raw_region = _text(values[region_col]) if region_col is not None and region_col < len(values) else ''
        region = md.normalize_region(raw_region) if md.is_valid_region(raw_region) else ''

        for person in _split_people(owner):
            person_names.add(person)
        for person in _split_people(assistant):
            person_names.add(person)
        for person in _split_people(assistant2):
            person_names.add(person)

        modules.append({
            'module_name': name,
            'owner': owner,
            'assistant': assistant,
            'assistant2': assistant2,
            'remark': remark,
            'region': region,
            'raw_region': raw_region,
            'row_index': row_index,
        })

    if not modules:
        raise ValueError('「模块-模主-助理」没有有效模块行')

    note_texts = []
    seen_notes = set()
    for row in ws.iter_rows():
        for cell in row:
            if not cell.value:
                continue
            text = _text(cell.value)
            if not text or text in seen_notes:
                continue
            if cell.row in seen_rows and cell.column <= table_max_col:
                continue
            if ('模块变动' in text or ('删除' in text and '模块' in text)
                    or ('修改' in text and '模块' in text and ('名称' in text or '→' in text or '->' in text))
                    or (('添加' in text or '新增' in text) and '模块' in text)):
                seen_notes.add(text)
                note_texts.append(text)

    return modules, person_names, note_texts


def _clean_note_item(value):
    text = _text(value)
    text = re.sub(r'^\s*(?:\d+[\.、\)]|[（(]\d+[）)]|[-*•])\s*', '', text)
    text = text.strip(' \t\r\n：:；;，,。')
    if not text or any(part in text for part in ('修改前', '修改后', '合计', '共')):
        return ''
    return text


def _parse_change_notes(note_texts):
    deleted = []
    renames = []
    added = []
    section = None

    def append_deleted(text):
        for item in re.split(r'[、,，;；]+', text):
            item = _clean_note_item(item)
            if item and '模块' not in item and item not in deleted:
                deleted.append(item)

    def append_added(text):
        for item in re.split(r'[、,，;；]+', text):
            item = _clean_note_item(item)
            if item and '模块' not in item and item not in added:
                added.append(item)

    def append_renames(text):
        for item in re.split(r'[；;，,\n]+', text):
            item = _text(item)
            if not item:
                continue
            match = re.match(r'^(.+?)\s*(?:→|->|=>|改为|更名为|变更为)\s*(.+)$', item)
            if not match:
                continue
            old_name = _clean_note_item(match.group(1))
            new_name = _clean_note_item(match.group(2))
            if old_name and new_name and (old_name, new_name) not in renames:
                renames.append((old_name, new_name))

    for block in note_texts:
        for raw_line in block.splitlines():
            line = _text(raw_line)
            if not line:
                continue
            clean = re.sub(r'^\s*(?:\d+[\.、\)]|[（(]\d+[）)]|[-*•])\s*', '', line)
            if '修改前' in clean or re.match(r'^修改后', clean):
                section = None
                continue
            if re.search(r'(删除|删减).*模块', clean):
                section = 'deleted'
                parts = re.split(r'[:：]', clean, 1)
                if len(parts) > 1:
                    append_deleted(parts[1])
                continue
            if re.search(r'(修改|更改|调整).*模块.*(名称|名)', clean):
                section = 'renames'
                parts = re.split(r'[:：]', clean, 1)
                if len(parts) > 1:
                    append_renames(parts[1])
                continue
            if re.search(r'(添加|新增).*模块', clean):
                section = 'added'
                parts = re.split(r'[:：]', clean, 1)
                if len(parts) > 1:
                    append_added(parts[1])
                continue
            if section == 'deleted':
                append_deleted(clean)
            elif section == 'renames':
                append_renames(clean)
            elif section == 'added':
                append_added(clean)

    return {'deleted': deleted, 'renames': renames, 'added': added}


def _parse_sheet3(ws, active_names):
    header_row, header = _find_header(
        ws,
        lambda cells: any('国家' in cell for cell in cells) and any('模块' in cell for cell in cells),
    )
    if not header_row:
        header_row = 1
        header = [_text(cell) for cell in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]

    country_col = _column_index(header, exact=('国家',), contains=('国家',))
    module_col = None
    for index, value in enumerate(header):
        if '2026' in value and '模块' in value and '上半年' not in value:
            module_col = index
            break
    if module_col is None:
        module_col = _column_index(header, exact=('2026年对应模块',), contains=('2026', '模块'), exclude=('上半年',))
    region_col = None
    for index, value in enumerate(header):
        if '2026' in value and '大区' in value:
            region_col = index
            break
    if region_col is None:
        region_col = _column_index(header, exact=('2026对应大区',), contains=('2026', '大区'))
    business_col = _column_index(header, exact=('业务', '业务员'), contains=('业务',))

    if country_col is None:
        country_col = 0
    if module_col is None:
        module_col = 3
    if region_col is None:
        region_col = 4

    active_set = set(active_names)
    active_index = _build_variant_index(active_set)
    mappings = []
    invalid = []
    duplicates = []
    first_rows = {}
    module_regions = defaultdict(list)
    business_people = set()
    skipped_empty_country = 0

    for row_index, row in enumerate(ws.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
        values = list(row)
        country = _text(values[country_col]) if country_col < len(values) else ''
        if not country or _is_invalid(country):
            skipped_empty_country += 1
            continue

        raw_module = values[module_col] if module_col < len(values) else ''
        raw_region = values[region_col] if region_col < len(values) else ''
        if _is_invalid(raw_module):
            invalid.append((country, _text(raw_module), _text(raw_region), '模块为空/无效', row_index))
            continue

        module = _match_name(raw_module, active_set, active_index)
        if not module:
            invalid.append((country, _text(raw_module), _text(raw_region), '模块不在新表', row_index))
            continue
        if _is_invalid(raw_region) or not md.is_valid_region(raw_region):
            invalid.append((country, _text(raw_module), _text(raw_region), '大区为空/无效', row_index))
            continue
        region = md.normalize_region(raw_region)

        if business_col is not None and business_col < len(values) and not _is_invalid(values[business_col]):
            for person in _split_people(values[business_col]):
                business_people.add(person)

        if country in first_rows:
            duplicates.append((country, first_rows[country], row_index, module, region))
            continue
        first_rows[country] = row_index
        mappings.append({
            'country': country,
            'module_name': module,
            'region': region,
            'row_index': row_index,
        })
        if region not in module_regions[module]:
            module_regions[module].append(region)

    return {
        'mappings': mappings,
        'invalid': invalid,
        'duplicates': duplicates,
        'module_regions': module_regions,
        'business_people': business_people,
        'skipped_empty_country': skipped_empty_country,
    }


def _load_module_master_rows():
    try:
        return ModuleMaster.query.order_by(ModuleMaster.id).all()
    except Exception:
        return []


def _load_alias_rows():
    try:
        return ModuleAlias.query.order_by(ModuleAlias.id).all()
    except Exception:
        return []


def _build_old_snapshot(existing_rows):
    if existing_rows:
        active = {}
        for row in existing_rows:
            if not row.is_active or not row.module_name:
                continue
            active[row.module_name] = {
                'module_name': row.module_name,
                'region': row.region or '',
                'owner': row.owner or '',
                'assistant': row.assistant or '',
                'assistant2': row.assistant2 or '',
                'remark': row.remark or '',
                'category': row.category or '',
                'sort_order': row.sort_order or 0,
            }
        return active
    fallback = {}
    for index, (name, region) in enumerate(MODULE_REGION.items()):
        fallback[name] = {
            'module_name': name,
            'region': md.normalize_region(region),
            'owner': PERSON_MAP.get(name, '') or '',
            'assistant': '',
            'assistant2': '',
            'remark': '',
            'category': CATEGORY_MAP.get(name, '') or '',
            'sort_order': index,
        }
    return fallback


def _resolve_changes(note_changes, old_active, new_active_names, alias_rows):
    old_names = set(old_active)
    new_set = set(new_active_names)
    old_index = _build_variant_index(old_names)
    new_index = _build_variant_index(new_set)
    same_active_set = old_names == new_set

    applied_aliases = {
        (row.alias_name, row.target_name)
        for row in alias_rows
        if row.alias_type == 'rename' and row.applied_at is not None
    }
    pending_renames = {}
    already_applied = []
    unmatched_notes = []
    for raw_old, raw_new in note_changes.get('renames', []):
        old_name = _match_name(raw_old, old_names, old_index)
        new_name = _match_name(raw_new, set(new_active_names), new_index)
        if not old_name or not new_name:
            unmatched_notes.append((raw_old, raw_new))
            continue
        if old_name == new_name:
            continue
        if same_active_set or ((old_name, new_name) in applied_aliases
                               and old_name not in old_names):
            already_applied.append((old_name, new_name))
            continue
        existing = pending_renames.get(old_name)
        if existing and existing != new_name:
            unmatched_notes.append((raw_old, '冲突: %s vs %s' % (existing, new_name)))
            continue
        pending_renames[old_name] = new_name

    # 目标版本缺少「修改说明」时，按历史改别名反向还原当前版本使用的名称。
    # 例如 74 版把「泰国」改为「文莱/金三角」，切回 80 版时需要反向迁回；
    # 若两个模块互换名称，先占用目标名，再沿原名链回溯（避免泰国/泰国2串位）。
    reverse_candidates = defaultdict(set)
    for row in alias_rows:
        if row.alias_type != 'rename':
            continue
        source = _text(row.alias_name)
        target = _text(row.target_name)
        if not source or not target or source == target:
            continue
        if target in old_names and source in new_set:
            reverse_candidates[target].add(source)

    mapped_targets = set(pending_renames.values())
    for old_name in old_active:
        if old_name in new_set or old_name in pending_renames:
            continue
        choices = sorted(c for c in reverse_candidates.get(old_name, ())
                         if c not in mapped_targets)
        if len(choices) == 1:
            pending_renames[old_name] = choices[0]
            mapped_targets.add(choices[0])

    changed = True
    while changed:
        changed = False
        for old_name in old_active:
            if old_name not in new_set or old_name in pending_renames:
                continue
            if old_name not in mapped_targets:
                continue
            choices = sorted(
                c for c in reverse_candidates.get(old_name, ())
                if c not in mapped_targets and c not in pending_renames
            )
            if len(choices) != 1:
                continue
            pending_renames[old_name] = choices[0]
            mapped_targets.add(choices[0])
            changed = True

    deleted_candidates = set()
    for raw_old in note_changes.get('deleted', []):
        matched = _match_name(raw_old, old_names, old_index)
        if matched and matched not in new_set and matched not in pending_renames:
            deleted_candidates.add(matched)
        elif raw_old in new_set:
            unmatched_notes.append((raw_old, '仍在活跃模块中，忽略删除说明'))

    for name in old_names:
        if name not in new_set and name not in pending_renames:
            deleted_candidates.add(name)

    deleted = [name for name in old_active if name in deleted_candidates]
    return pending_renames, deleted, already_applied, unmatched_notes


def _build_migration_map(pending_renames, alias_rows, new_active_names):
    if not pending_renames:
        return {}, []

    pending_sources = set(pending_renames)
    new_active_set = set(new_active_names)
    alias_sources = defaultdict(list)
    for row in alias_rows:
        if row.alias_type in ('rename', 'legacy') and row.alias_name and row.target_name:
            alias_sources[row.target_name].append(row.alias_name)

    def expand_sources(name, seen):
        if name in seen:
            return
        seen.add(name)
        for source in alias_sources.get(name, ()):
            if source in pending_sources or source in new_active_set:
                continue
            expand_sources(source, seen)

    migration_map = {}
    conflicts = []
    for old_name, target in pending_renames.items():
        expanded = set()
        expand_sources(old_name, expanded)
        keys = set()
        for name in expanded:
            keys.add(name)
            keys.update(md.module_variants(name))
        for key in keys:
            if not key or key == target:
                continue
            existing = migration_map.get(key)
            if existing and existing != target:
                conflicts.append((key, existing, target))
                continue
            migration_map[key] = target
    return migration_map, conflicts


def _build_residual_migration_plan(alias_rows, active_names):
    active = set(active_names)
    edges = []
    for row in alias_rows:
        if row.alias_type != 'rename':
            continue
        source = _text(row.alias_name)
        target = _text(row.target_name)
        if not source or not target or source == target:
            continue
        edges.append((source, target, row.applied_at, row.id or 0))
    if not edges:
        return {}, {}, []

    adjacency = defaultdict(set)
    for source, target, _applied_at, _row_id in edges:
        adjacency[source].add(target)
        adjacency[target].add(source)

    legacy_targets = {}
    for name in adjacency:
        if name in active:
            continue
        visited = {name}
        frontier = {name}
        targets = set()
        for _ in range(6):
            next_frontier = set()
            for current in frontier:
                for neighbor in adjacency.get(current, ()):
                    if neighbor in visited:
                        continue
                    visited.add(neighbor)
                    if neighbor in active:
                        targets.add(neighbor)
                    else:
                        next_frontier.add(neighbor)
            if targets:
                break
            frontier = next_frontier
            if not frontier:
                break
        if len(targets) == 1:
            legacy_targets[name] = next(iter(targets))

    batches = defaultdict(list)
    for source, target, applied_at, row_id in edges:
        key = applied_at if applied_at is not None else ('legacy', row_id)
        batches[key].append((source, target, row_id))

    def batch_order(item):
        key, batch_edges = item
        row_id = min(edge[2] for edge in batch_edges)
        if isinstance(key, tuple):
            return (0, datetime.min, row_id)
        return (1, key, row_id)

    ambiguous = {}
    conflicts = []
    for _key, batch_edges in reversed(sorted(batches.items(), key=batch_order)):
        reverse_score = 0
        forward_score = 0
        overlap_count = 0
        for source, target, _row_id in batch_edges:
            source_active = source in active
            target_active = target in active
            if source_active and not target_active:
                reverse_score += 1
            elif target_active and not source_active:
                forward_score += 1
            elif source_active and target_active:
                overlap_count += 1
        if reverse_score <= forward_score or not (reverse_score or overlap_count):
            continue
        for source, target, _row_id in batch_edges:
            if source not in active:
                continue
            if target in active:
                existing = ambiguous.get(target)
                if existing and existing != source:
                    conflicts.append((target, existing, source))
                    continue
                ambiguous[target] = source
            else:
                existing = legacy_targets.get(target)
                if existing and existing != source:
                    conflicts.append((target, existing, source))
                    continue
                legacy_targets[target] = source
        break

    residual_map = {}
    for legacy, target in legacy_targets.items():
        if not legacy or legacy in active or legacy == target:
            continue
        keys = {legacy}
        keys.update(md.module_variants(legacy))
        for key in keys:
            if not key or key == target or key in active:
                continue
            existing = residual_map.get(key)
            if existing and existing != target:
                conflicts.append((key, existing, target))
                continue
            residual_map[key] = target

    ambiguous_map = {}
    for legacy, target in ambiguous.items():
        if legacy in active and target in active and legacy != target:
            ambiguous_map[legacy] = target

    return residual_map, ambiguous_map, conflicts


def _collect_business_module_names():
    from monthly_forecast.models import MonthlyInput, ShipSelection, Submission, UserScope
    from ship_tracking.models import PlanItem, TrackingItem

    def distinct_names(column):
        return {
            _text(row[0])
            for row in db.session.query(column).distinct().all()
            if _text(row[0])
        }

    return {
        'cc_ledger_contract': (
            distinct_names(LedgerContract.mapped_module)
            | distinct_names(LedgerContract.personal_module)
        ),
        'cc_schedule_tracking': distinct_names(ScheduleTracking.mapped_module),
        'st_plan_item': distinct_names(PlanItem.module_name),
        'st_tracking_item': distinct_names(TrackingItem.module_name),
        'mf_monthly_input': distinct_names(MonthlyInput.module_name),
        'mf_ship_selection': distinct_names(ShipSelection.module_name),
        'mf_submission': distinct_names(Submission.module_name),
        'mf_user_scope': distinct_names(UserScope.module_name),
        'cc_trade_module_data': distinct_names(TradeModuleData.module_name),
        'cc_trade_company_summary': distinct_names(TradeCompanySummary.module_name),
        'cc_shipment_data': distinct_names(ShipmentData.module_name),
        'cc_overseas_diff': distinct_names(OverseasDiff.module_name),
        'cc_annual_target': distinct_names(AnnualTarget.module_name),
    }


def _table_migration_map(base_map, names, ambiguous_map, repair_ambiguous):
    if not repair_ambiguous or not ambiguous_map:
        return base_map
    result = None
    for source, target in ambiguous_map.items():
        if source not in names or target in names or source in base_map:
            continue
        if result is None:
            result = dict(base_map)
        result[source] = target
    return result if result is not None else base_map


def _resolve_module_regions(module_rows, sheet3_module_regions, old_active, reverse_renames):
    region_warnings = []
    resolved = {}
    for row in module_rows:
        name = row['module_name']
        regions = sheet3_module_regions.get(name, [])
        predecessor = reverse_renames.get(name) or (name if name in old_active else None)
        old_region = old_active.get(predecessor, {}).get('region', '') if predecessor else ''
        if len(regions) == 1:
            region = regions[0]
        elif len(regions) > 1:
            region = row.get('region') or old_region or regions[0]
            region_warnings.append((name, '、'.join(regions), '取模块表/旧模块大区：%s' % region))
        else:
            region = row.get('region') or old_region or ''
            if not region:
                region_warnings.append((name, 'Sheet3 无有效大区', '模块表/旧模块也无大区'))
        resolved[name] = region
    return resolved, region_warnings


def _refresh_module_master(module_rows, existing_rows, old_active,
                           new_active_names, pending_renames, deleted_names,
                           active_region_map):
    now = datetime.now()
    reverse_renames = {target: old_name for old_name, target in pending_renames.items()}

    orig_by_id = {row.id: row.module_name for row in existing_rows}
    rows_by_original = {row.module_name: row for row in existing_rows}

    for index, row in enumerate(existing_rows):
        row.module_name = '__cc_migrating_%s_%s__' % (row.id or index, index)
    if existing_rows:
        db.session.flush()

    rename_row_by_target = {}
    for old_name, target in pending_renames.items():
        row = rows_by_original.get(old_name)
        if row is not None:
            rename_row_by_target[target] = row

    used_ids = set()
    for sort_order, spec in enumerate(module_rows):
        name = spec['module_name']
        row = rename_row_by_target.get(name) or rows_by_original.get(name)
        if row is None:
            row = ModuleMaster(module_name=name)
            db.session.add(row)
        else:
            used_ids.add(row.id)
            row.module_name = name

        predecessor = reverse_renames.get(name)
        if predecessor is None and name in old_active:
            predecessor = name

        if name in reverse_renames:
            category = old_active.get(predecessor, {}).get('category', '')
            if not category:
                category = CATEGORY_MAP.get(predecessor, '') or CATEGORY_MAP.get(name, '')
        elif name in old_active:
            category = old_active.get(name, {}).get('category', '') or CATEGORY_MAP.get(name, '')
        else:
            category = ''

        row.module_name = name
        row.region = active_region_map.get(name, spec.get('region') or '')
        row.owner = spec.get('owner') or ''
        row.assistant = spec.get('assistant') or ''
        row.assistant2 = spec.get('assistant2') or ''
        row.remark = spec.get('remark') or ''
        row.category = category
        row.sort_order = sort_order
        row.is_active = True
        row.updated_at = now

    if existing_rows:
        active_now = set(new_active_names)
        for row in existing_rows:
            if row.id in used_ids:
                continue
            original = orig_by_id.get(row.id, '')
            if original in active_now:
                original = '%s__inactive_%s' % (original, row.id)
            row.module_name = original
            row.is_active = False
            row.updated_at = now
        db.session.flush()
    else:
        for name in deleted_names:
            info = old_active.get(name) or {}
            db.session.add(ModuleMaster(
                module_name=name,
                region=info.get('region') or '',
                owner=info.get('owner') or '',
                assistant=info.get('assistant') or '',
                assistant2=info.get('assistant2') or '',
                remark=info.get('remark') or '',
                category=info.get('category') or '',
                sort_order=999,
                is_active=False,
                updated_at=now,
            ))
        db.session.flush()

    return reverse_renames


def _update_aliases(alias_rows, pending_renames, deleted_names, now):
    alias_by_key = {(row.alias_name, row.target_name, row.alias_type): row for row in alias_rows}
    for old_name, target in pending_renames.items():
        key = (old_name, target, 'rename')
        row = alias_by_key.get(key)
        if row is None:
            row = ModuleAlias(
                alias_name=old_name, target_name=target,
                alias_type='rename', applied_at=now, created_at=now,
            )
            db.session.add(row)
            alias_by_key[key] = row
        elif row.applied_at is None:
            row.applied_at = now

    for old_name in deleted_names:
        key = (old_name, '', 'deleted')
        if key not in alias_by_key:
            row = ModuleAlias(
                alias_name=old_name, target_name='',
                alias_type='deleted', applied_at=now, created_at=now,
            )
            db.session.add(row)
            alias_by_key[key] = row


def _replace_country_mappings(mapping_rows, now):
    CountryMapping.query.delete(synchronize_session=False)
    db.session.flush()
    for item in mapping_rows:
        db.session.add(CountryMapping(
            country=item['country'],
            module_name=item['module_name'],
            region=item['region'],
            module_manager='',
            salesperson='',
            uploaded_at=now,
        ))
    db.session.flush()


def _migrate_ledger_and_schedule(migration_map, active_region_map,
                                 schedule_migration_map=None):
    if schedule_migration_map is None:
        schedule_migration_map = migration_map
    ledger_stats = {'mapped_migrated': 0, 'personal_migrated': 0, 'region_synced': 0}
    rows = LedgerContract.query.filter(
        db.or_(
            LedgerContract.mapped_module.isnot(None),
            LedgerContract.personal_module.isnot(None),
        )
    ).all()
    for row in rows:
        changed_region = False
        if row.mapped_module:
            target = migration_map.get(row.mapped_module)
            if target:
                row.mapped_module = target
                ledger_stats['mapped_migrated'] += 1
                changed_region = True
            active_name = row.mapped_module if row.mapped_module in active_region_map else ''
            if active_name:
                region = active_region_map.get(active_name) or ''
                if region and row.mapped_region != region:
                    row.mapped_region = region
                    changed_region = True
        if row.personal_module:
            target = migration_map.get(row.personal_module)
            if target:
                row.personal_module = target
                ledger_stats['personal_migrated'] += 1
                changed_region = True
            active_name = row.personal_module if row.personal_module in active_region_map else ''
            if active_name:
                region = active_region_map.get(active_name) or ''
                if region and row.personal_region != region:
                    row.personal_region = region
                    changed_region = True
        if changed_region:
            ledger_stats['region_synced'] += 1

    schedule_stats = {'migrated': 0, 'region_synced': 0}
    for row in ScheduleTracking.query.all():
        if not row.mapped_module:
            continue
        target = schedule_migration_map.get(row.mapped_module)
        if target:
            row.mapped_module = target
            schedule_stats['migrated'] += 1
        active_name = row.mapped_module if row.mapped_module in active_region_map else ''
        if active_name:
            region = active_region_map.get(active_name) or ''
            if region and row.mapped_region != region:
                row.mapped_region = region
                schedule_stats['region_synced'] += 1
    db.session.flush()
    return ledger_stats, schedule_stats


def _migrate_ship_tracking(migration_map, active_region_map,
                           plan_migration_map=None, tracking_migration_map=None):
    from ship_tracking.models import PlanItem, TrackingItem

    table_maps = {
        'st_plan_item': plan_migration_map if plan_migration_map is not None else migration_map,
        'st_tracking_item': tracking_migration_map if tracking_migration_map is not None else migration_map,
    }
    stats = {}
    for model, label in ((PlanItem, 'st_plan_item'), (TrackingItem, 'st_tracking_item')):
        table_map = table_maps[label]
        migrated = 0
        region_synced = 0
        for row in model.query.all():
            module = _text(row.module_name)
            if not module:
                continue
            target = table_map.get(module)
            if target:
                row.module_name = target
                migrated += 1
            active_name = row.module_name if row.module_name in active_region_map else ''
            if active_name:
                region = active_region_map.get(active_name) or ''
                if region and row.business_region != region:
                    row.business_region = region
                    region_synced += 1
        stats[label] = {'migrated': migrated, 'region_synced': region_synced}
    db.session.flush()
    return stats


def _max_datetime(left, right):
    if left is None:
        return right
    if right is None:
        return left
    return left if left >= right else right


def _migrate_monthly_input(migration_map, stats):
    from monthly_forecast.models import MonthlyInput

    result = {'migrated': 0, 'merged': 0}
    if not migration_map:
        stats['mf_monthly_input'] = result
        return
    candidates = MonthlyInput.query.filter(
        MonthlyInput.module_name.in_(list(migration_map.keys()))
    ).order_by(MonthlyInput.id).all()
    if not candidates:
        stats['mf_monthly_input'] = result
        return

    pending = []
    for index, row in enumerate(candidates):
        pending.append((row, migration_map[row.module_name]))
        row.module_name = '__cc_mig_mf_%s_%s__' % (row.id or index, index)
    db.session.flush()

    target_names = {target for _row, target in pending}
    existing_by_key = {}
    for row in MonthlyInput.query.filter(MonthlyInput.module_name.in_(list(target_names))).all():
        existing_by_key[(row.data_month, row.module_name)] = row

    for row, target in pending:
        key = (row.data_month, target)
        existing = existing_by_key.get(key)
        if existing is not None:
            for field in _MF_INPUT_SUM_FIELDS:
                setattr(existing, field, float(getattr(existing, field) or 0) + float(getattr(row, field) or 0))
            if existing.status != 'submitted' and row.status == 'submitted':
                existing.status = 'submitted'
            existing.submitted_at = _max_datetime(existing.submitted_at, row.submitted_at)
            if (row.updated_at or datetime.min) > (existing.updated_at or datetime.min):
                existing.updated_by = row.updated_by
                existing.updated_by_name = row.updated_by_name
                existing.updated_at = row.updated_at
            db.session.delete(row)
            result['merged'] += 1
        else:
            row.module_name = target
            existing_by_key[key] = row
            result['migrated'] += 1
    db.session.flush()
    stats['mf_monthly_input'] = result


def _migrate_ship_selection(migration_map, stats):
    from monthly_forecast.models import ShipSelection

    result = {'migrated': 0, 'duplicates_dropped': 0}
    if not migration_map:
        stats['mf_ship_selection'] = result
        return
    candidates = ShipSelection.query.filter(
        ShipSelection.module_name.in_(list(migration_map.keys()))
    ).order_by(ShipSelection.id).all()
    if not candidates:
        stats['mf_ship_selection'] = result
        return

    pending = []
    for index, row in enumerate(candidates):
        pending.append((row, migration_map[row.module_name]))
        row.module_name = '__cc_mig_ship_%s_%s__' % (row.id or index, index)
    db.session.flush()

    target_names = {target for _row, target in pending}
    existing_by_key = {}
    for row in ShipSelection.query.filter(ShipSelection.module_name.in_(list(target_names))).all():
        existing_by_key[(row.data_month, row.module_name, row.ladder_no or '')] = row

    for row, target in pending:
        key = (row.data_month, target, row.ladder_no or '')
        existing = existing_by_key.get(key)
        if existing is not None:
            if existing.expected_ship_date is None and row.expected_ship_date:
                existing.expected_ship_date = row.expected_ship_date
            if not existing.is_manual and row.is_manual:
                existing.is_manual = True
            db.session.delete(row)
            result['duplicates_dropped'] += 1
        else:
            row.module_name = target
            existing_by_key[key] = row
            result['migrated'] += 1
    db.session.flush()
    stats['mf_ship_selection'] = result


def _migrate_submissions(migration_map, stats):
    from monthly_forecast.models import Submission

    result = {'migrated_rows': 0, 'groups_resequenced': 0}
    if not migration_map:
        stats['mf_submission'] = result
        return
    source_names = list(migration_map.keys())
    target_names = list({target for target in migration_map.values()})
    rows = Submission.query.filter(
        db.or_(Submission.module_name.in_(source_names), Submission.module_name.in_(target_names))
    ).order_by(Submission.id).all()
    if not rows:
        stats['mf_submission'] = result
        return

    groups = defaultdict(list)
    candidate_groups = set()
    for row in rows:
        target = migration_map.get(row.module_name, row.module_name)
        key = (row.data_month, target)
        groups[key].append(row)
        if row.module_name in migration_map:
            candidate_groups.add(key)
    if not candidate_groups:
        stats['mf_submission'] = result
        return

    for key in candidate_groups:
        group_rows = groups[key]
        target = key[1]
        for row in group_rows:
            row.module_name = target
            row.version = -(abs(row.id or 0) + 1)
    db.session.flush()

    for key in candidate_groups:
        group_rows = sorted(groups[key], key=lambda item: (item.submitted_at or datetime.min, item.id or 0))
        for version, row in enumerate(group_rows, start=1):
            row.module_name = key[1]
            row.version = version
        result['migrated_rows'] += len(group_rows)
        result['groups_resequenced'] += 1
    db.session.flush()
    stats['mf_submission'] = result


def _migrate_trade_module_data(migration_map, stats):
    result = {'migrated': 0, 'merged': 0}
    if not migration_map:
        stats['cc_trade_module_data'] = result
        return
    candidates = TradeModuleData.query.filter(
        TradeModuleData.module_name.in_(list(migration_map.keys()))
    ).order_by(TradeModuleData.id).all()
    if not candidates:
        stats['cc_trade_module_data'] = result
        return

    pending = []
    for index, row in enumerate(candidates):
        pending.append((row, migration_map.get(_text(row.module_name), _text(row.module_name)), row.data_year))
        row.module_name = '__cc_mig_trade_%s_%s__' % (row.id or index, index)
    db.session.flush()

    target_names = {target for _row, target, _year in pending}
    existing_by_key = {}
    for row in TradeModuleData.query.filter(TradeModuleData.module_name.in_(list(target_names))).all():
        existing_by_key[(row.data_year, row.module_name)] = row

    for row, target, year in pending:
        key = (year, target)
        existing = existing_by_key.get(key)
        if existing is not None:
            for field in _TRADE_SUM_FIELDS:
                setattr(existing, field, float(getattr(existing, field) or 0) + float(getattr(row, field) or 0))
            existing.uploaded_at = _max_datetime(existing.uploaded_at, row.uploaded_at)
            db.session.delete(row)
            result['merged'] += 1
        else:
            row.module_name = target
            existing_by_key[key] = row
            result['migrated'] += 1
    db.session.flush()
    stats['cc_trade_module_data'] = result


def _migrate_trade_company_summary(migration_map, stats):
    result = {'migrated': 0, 'merged': 0}
    if not migration_map:
        stats['cc_trade_company_summary'] = result
        return
    candidates = TradeCompanySummary.query.filter(
        TradeCompanySummary.module_name.in_(list(migration_map.keys()))
    ).order_by(TradeCompanySummary.id).all()
    if not candidates:
        stats['cc_trade_company_summary'] = result
        return

    pending = []
    for index, row in enumerate(candidates):
        pending.append((row, migration_map.get(_text(row.module_name), _text(row.module_name)), row.data_year))
        row.module_name = '__cc_mig_trade_company_%s_%s__' % (row.id or index, index)
    db.session.flush()

    target_names = {target for _row, target, _year in pending}
    existing_by_key = {}
    for row in TradeCompanySummary.query.filter(
        TradeCompanySummary.module_name.in_(list(target_names))
    ).all():
        existing_by_key[(row.data_year, row.module_name)] = row

    for row, target, year in pending:
        key = (year, target)
        existing = existing_by_key.get(key)
        if existing is not None:
            for field in _TRADE_SUM_FIELDS:
                setattr(existing, field, float(getattr(existing, field) or 0) + float(getattr(row, field) or 0))
            existing.uploaded_at = _max_datetime(existing.uploaded_at, row.uploaded_at)
            db.session.delete(row)
            result['merged'] += 1
        else:
            row.module_name = target
            existing_by_key[key] = row
            result['migrated'] += 1
    db.session.flush()
    stats['cc_trade_company_summary'] = result


def _migrate_shipment_data(migration_map, stats):
    result = {'migrated': 0, 'merged': 0}
    if not migration_map:
        stats['cc_shipment_data'] = result
        return
    candidates = ShipmentData.query.filter(
        ShipmentData.module_name.in_(list(migration_map.keys()))
    ).order_by(ShipmentData.id).all()
    if not candidates:
        stats['cc_shipment_data'] = result
        return

    pending = []
    for index, row in enumerate(candidates):
        pending.append((row, migration_map.get(_text(row.module_name), _text(row.module_name)), row.data_year))
        row.module_name = '__cc_mig_shipment_%s_%s__' % (row.id or index, index)
    db.session.flush()

    target_names = {target for _row, target, _year in pending}
    existing_by_key = {}
    for row in ShipmentData.query.filter(ShipmentData.module_name.in_(list(target_names))).all():
        existing_by_key[(row.data_year, row.module_name)] = row

    for row, target, year in pending:
        key = (year, target)
        existing = existing_by_key.get(key)
        if existing is not None:
            existing.ship_units = int(existing.ship_units or 0) + int(row.ship_units or 0)
            existing.ship_amount = float(existing.ship_amount or 0) + float(row.ship_amount or 0)
            existing.uploaded_at = _max_datetime(existing.uploaded_at, row.uploaded_at)
            db.session.delete(row)
            result['merged'] += 1
        else:
            row.module_name = target
            existing_by_key[key] = row
            result['migrated'] += 1
    db.session.flush()
    stats['cc_shipment_data'] = result


def _sum_optional(left, right):
    if left is None:
        return right
    if right is None:
        return left
    return float(left) + float(right)


def _migrate_overseas_diff(migration_map, stats):
    result = {'migrated': 0, 'merged': 0}
    if not migration_map:
        stats['cc_overseas_diff'] = result
        return
    candidates = OverseasDiff.query.filter(
        OverseasDiff.module_name.in_(list(migration_map.keys()))
    ).order_by(OverseasDiff.id).all()
    if not candidates:
        stats['cc_overseas_diff'] = result
        return

    pending = []
    for index, row in enumerate(candidates):
        pending.append((row, migration_map.get(_text(row.module_name), _text(row.module_name)), row.data_year))
        row.module_name = '__cc_mig_overseas_%s_%s__' % (row.id or index, index)
    db.session.flush()

    target_names = {target for _row, target, _year in pending}
    existing_by_key = {}
    for row in OverseasDiff.query.filter(OverseasDiff.module_name.in_(list(target_names))).all():
        existing_by_key[(row.data_year, row.module_name)] = row

    for row, target, year in pending:
        key = (year, target)
        existing = existing_by_key.get(key)
        if existing is not None:
            for field in _OVERSEAS_DIFF_FIELDS:
                setattr(existing, field, _sum_optional(getattr(existing, field), getattr(row, field)))
            existing.uploaded_at = _max_datetime(existing.uploaded_at, row.uploaded_at)
            db.session.delete(row)
            result['merged'] += 1
        else:
            row.module_name = target
            existing_by_key[key] = row
            result['migrated'] += 1
    db.session.flush()
    stats['cc_overseas_diff'] = result


def _migrate_user_scope(migration_map, active_region_map, known_people, stats):
    from models import User
    from monthly_forecast.models import UserScope

    rows = UserScope.query.order_by(UserScope.id).all()
    result = {
        'total': len(rows),
        'migrated': 0,
        'conflicts': [],
        'inactive': [],
        'unmatched_people': [],
        'duplicates': [],
    }

    def scope_key(row, module):
        if row.user_id is not None:
            return ('uid', row.user_id, module)
        return ('null', row.match_key or '', module)

    occupied = set()
    for row in rows:
        if row.module_name not in migration_map:
            occupied.add(scope_key(row, row.module_name))

    for row in rows:
        target = migration_map.get(row.module_name)
        if not target:
            continue
        key = scope_key(row, target)
        if key in occupied:
            result['conflicts'].append({
                'id': row.id,
                'user_id': row.user_id,
                'match_key': row.match_key or '',
                'old_module': row.module_name,
                'target_module': target,
                'action': '保留旧行，不覆盖现有手工名单',
            })
            continue
        row.module_name = target
        occupied.add(key)
        result['migrated'] += 1

    active_set = set(active_region_map)
    users = {}
    try:
        users = {user.id: user for user in User.query.all()}
    except Exception:
        users = {}

    for row in rows:
        module = _text(row.module_name)
        if module and module not in active_set:
            result['inactive'].append({
                'id': row.id,
                'user_id': row.user_id,
                'match_key': row.match_key or '',
                'module_name': module,
            })
        user = users.get(row.user_id)
        display = ''
        if user is not None:
            display = _text(user.real_name) or _text(user.username)
        if not display:
            display = _text(row.match_key)
        person_candidates = set(md.clean_person_names(display)) | set(md.clean_person_names(row.match_key or ''))
        if person_candidates and not (person_candidates & known_people):
            result['unmatched_people'].append({
                'id': row.id,
                'user_id': row.user_id,
                'display': display,
                'match_key': row.match_key or '',
                'module_name': module,
            })

    counts = Counter(scope_key(row, row.module_name) for row in rows)
    for key, count in counts.items():
        if count > 1:
            result['duplicates'].append({
                'user_id': key[1],
                'match_key': key[1] if key[0] == 'null' else '',
                'module_name': key[2],
                'count': count,
            })

    db.session.flush()
    stats.update(result)


def _migrate_annual_targets(module_renames, active_region_map, active_names, stats):
    result = {'years': [], 'module_rows': 0, 'region_rows': 0, 'zero_filled': 0}
    rows = AnnualTarget.query.order_by(AnnualTarget.id).all()
    years = sorted({row.target_year or 2026 for row in rows}) if rows else [datetime.now().year]
    result['years'] = years
    active_set = set(active_names)

    target_values = {}
    priorities = {}
    if rows:
        for row in rows:
            year = row.target_year or 2026
            metric = 'payment_amount' if row.metric_key == 'payment' else _text(row.metric_key)
            if not metric:
                continue
            module = _text(row.module_name)
            region = _text(row.region)
            if module and module in module_renames:
                new_module = module_renames[module]
                priority = 3
            elif module and module in active_set:
                new_module = module
                priority = 2
            else:
                continue
            if new_module not in active_set:
                continue
            new_region = active_region_map.get(new_module, region)
            key = (year, new_region, new_module, metric)
            if key not in target_values or priority >= priorities.get(key, -1):
                target_values[key] = float(row.target_value or 0)
                priorities[key] = priority

    for year in years:
        for module in active_names:
            region = active_region_map.get(module, '')
            for metric in _METRIC_DB_KEYS:
                key = (year, region, module, metric)
                if key not in target_values:
                    target_values[key] = 0.0
                    result['zero_filled'] += 1

        regions = []
        for module in active_names:
            region = active_region_map.get(module, '')
            if region and region not in regions:
                regions.append(region)
        for region in regions:
            for metric in _METRIC_DB_KEYS:
                total = 0.0
                for module in active_names:
                    if active_region_map.get(module, '') == region:
                        total += float(target_values.get((year, region, module, metric), 0) or 0)
                target_values[(year, region, '', metric)] = round(total, 2)

    AnnualTarget.query.delete(synchronize_session='fetch')
    db.session.flush()
    module_rows = 0
    region_rows = 0
    for (year, region, module, metric), value in sorted(target_values.items()):
        db.session.add(AnnualTarget(
            target_year=year,
            region=region,
            module_name=module,
            metric_key=metric,
            target_value=float(value or 0),
            created_at=datetime.now(),
        ))
        if module:
            module_rows += 1
        else:
            region_rows += 1
    result['module_rows'] = module_rows
    result['region_rows'] = region_rows
    db.session.flush()
    stats['cc_annual_target'] = result


def _write_report(path, source_path, parsed, old_source, note_changes,
                  pending_renames, already_applied, deleted_names, unmatched_notes,
                  module_regions_warnings, migration_stats, scope_stats,
                  active_names):
    lines = []
    lines.append('国家-市场-业务员表导入报告 - %s' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    lines.append('源文件：%s' % os.path.basename(source_path or ''))
    lines.append('旧主数据来源：%s' % old_source)
    lines.append('=' * 72)
    lines.append('活跃模块：%d 个' % len(active_names))
    lines.append('新增模块：%s' % ('、'.join(note_changes.get('added', [])) or '无'))
    lines.append('本次应用改名：%d 个' % len(pending_renames))
    for old_name, target in pending_renames.items():
        lines.append('  %s → %s' % (old_name, target))
    lines.append('已应用过、重复上传跳过：%d 个' % len(already_applied))
    for old_name, target in already_applied:
        lines.append('  %s → %s' % (old_name, target))
    lines.append('标记为删除/停用：%d 个' % len(deleted_names))
    for name in deleted_names:
        lines.append('  ' + name)
    if unmatched_notes:
        lines.append('')
        lines.append('[未能匹配的模块变动说明]')
        for item in unmatched_notes:
            lines.append('  %s → %s' % item)
    if module_regions_warnings:
        lines.append('')
        lines.append('[模块大区冲突/缺失]')
        for item in module_regions_warnings:
            lines.append('  %s：%s；%s' % item)

    lines.append('')
    lines.append('国家映射：成功 %d 条，重复 %d 条，无效 %d 条，无国家跳过 %d 行'
                 % (len(parsed['mappings']), len(parsed['duplicates']),
                    len(parsed['invalid']), parsed['skipped_empty_country']))
    if parsed['duplicates']:
        lines.append('')
        lines.append('[重复国家，保留首次出现]')
        for country, first_row, dup_row, module, region in parsed['duplicates']:
            lines.append('  %s：保留第 %s 行，跳过第 %s 行（%s / %s）'
                         % (country, first_row, dup_row, module, region))
    if parsed['invalid']:
        lines.append('')
        lines.append('[无效映射，已跳过]')
        lines.append('%-28s %-20s %-12s %-18s %s' % ('国家', 'D(2026模块)', 'E(2026大区)', '原因', '行号'))
        for country, raw_module, raw_region, reason, row_index in parsed['invalid']:
            lines.append('%-28s %-20s %-12s %-18s %s' % (country, raw_module, raw_region, reason, row_index))

    lines.append('')
    lines.append('历史数据迁移：')
    for table, info in migration_stats.items():
        lines.append('  %s：%s' % (table, info))

    lines.append('')
    lines.append('mf_user_scope 保护结果（不整表覆盖、不删除）')
    lines.append('  总行数：%d，改名迁移：%d，冲突保留旧行：%d'
                 % (scope_stats.get('total', 0), scope_stats.get('migrated', 0),
                    len(scope_stats.get('conflicts', []))))
    if scope_stats.get('conflicts'):
        lines.append('  [改名后同账号已存在目标模块，保留旧行]')
        for item in scope_stats['conflicts']:
            lines.append('    id=%s user=%s %s：%s → %s（%s）'
                         % (item['id'], item['user_id'], item['match_key'],
                            item['old_module'], item['target_module'], item['action']))
    if scope_stats.get('inactive'):
        lines.append('  [删除/停用模块的名单，保留不删]')
        for item in scope_stats['inactive']:
            lines.append('    id=%s user=%s %s：%s'
                         % (item['id'], item['user_id'], item['match_key'], item['module_name']))
    if scope_stats.get('unmatched_people'):
        lines.append('  [新表中查不到对应人员的账号，保留不删]')
        for item in scope_stats['unmatched_people']:
            lines.append('    id=%s user=%s %s（%s）：%s'
                         % (item['id'], item['user_id'], item['display'],
                            item['match_key'], item['module_name']))
    if scope_stats.get('duplicates'):
        lines.append('  [重复 scope 行]')
        for item in scope_stats['duplicates']:
            lines.append('    %s' % item)

    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines))
    return path


def parse_country_mapping(file_path):
    """导入国家-市场-业务员表，统一刷新模块主数据并迁移历史数据。"""
    if not file_path or not os.path.isfile(file_path):
        return {'success': False, 'message': '映射表文件不存在', 'rows': 0}

    workbook = None
    try:
        workbook = openpyxl.load_workbook(file_path, data_only=True)
        module_ws = _find_module_sheet(workbook)
        sheet3_ws = _find_sheet3(workbook)

        module_rows, module_people, note_texts = _parse_module_sheet(module_ws)
        new_active_names = [row['module_name'] for row in module_rows]
        new_active_set = set(new_active_names)
        note_changes = _parse_change_notes(note_texts)
        parsed_sheet3 = _parse_sheet3(sheet3_ws, new_active_set)

        existing_rows = _load_module_master_rows()
        alias_rows = _load_alias_rows()
        old_active = _build_old_snapshot(existing_rows)
        old_source = '数据库 cc_module_master' if existing_rows else 'constants.py 历史常量'

        pending_renames, deleted_names, already_applied, unmatched_notes = _resolve_changes(
            note_changes, old_active, new_active_names, alias_rows,
        )
        reverse_renames = {target: old for old, target in pending_renames.items()}
        active_region_map, region_warnings = _resolve_module_regions(
            module_rows, parsed_sheet3['module_regions'], old_active, reverse_renames,
        )

        now = datetime.now()
        _refresh_module_master(
            module_rows, existing_rows, old_active,
            new_active_names, pending_renames, deleted_names,
            active_region_map,
        )
        _update_aliases(alias_rows, pending_renames, deleted_names, now)
        _replace_country_mappings(parsed_sheet3['mappings'], now)

        pending_migration_map, migration_conflicts = _build_migration_map(
            pending_renames, alias_rows, new_active_names,
        )
        base_migration_keys = set(pending_migration_map)
        residual_map, ambiguous_map, residual_conflicts = _build_residual_migration_plan(
            alias_rows, new_active_names,
        )
        migration_map = dict(pending_migration_map)
        for key, target in residual_map.items():
            existing = migration_map.get(key)
            if existing and existing != target:
                migration_conflicts.append((key, existing, target))
                continue
            migration_map[key] = target
        migration_conflicts.extend(residual_conflicts)

        business_names = _collect_business_module_names()
        all_business_names = set()
        for names in business_names.values():
            all_business_names.update(names)
        repair_ambiguous = bool(all_business_names & set(residual_map))
        pending_sources = set(pending_renames)
        pending_targets = set(pending_renames.values())
        old_only_names = pending_sources - pending_targets
        target_only_names = pending_targets - pending_sources
        has_global_old = bool(all_business_names & old_only_names)
        has_global_target = bool(all_business_names & target_only_names)
        table_maps = {}
        for table, names in business_names.items():
            already_target = False
            if pending_renames:
                has_table_old = bool(names & old_only_names)
                has_table_target = bool(names & target_only_names)
                if has_table_target and not has_table_old:
                    already_target = True
                elif not has_table_old and not has_table_target:
                    already_target = has_global_target and not has_global_old
            if already_target:
                table_maps[table] = dict(residual_map)
            else:
                table_maps[table] = _table_migration_map(
                    migration_map, names, ambiguous_map, repair_ambiguous,
                )
        repaired_keys = set(residual_map) - base_migration_keys
        if repair_ambiguous:
            repaired_keys.update(set(ambiguous_map) - base_migration_keys)
        repaired_modules = sorted(repaired_keys & all_business_names)

        migration_stats = {}
        ledger_stats, schedule_stats = _migrate_ledger_and_schedule(
            table_maps.get('cc_ledger_contract', migration_map),
            active_region_map,
            table_maps.get('cc_schedule_tracking', migration_map),
        )
        migration_stats['cc_ledger_contract'] = ledger_stats
        migration_stats['cc_schedule_tracking'] = schedule_stats
        ship_stats = _migrate_ship_tracking(
            migration_map,
            active_region_map,
            table_maps.get('st_plan_item', migration_map),
            table_maps.get('st_tracking_item', migration_map),
        )
        migration_stats.update(ship_stats)
        _migrate_monthly_input(table_maps.get('mf_monthly_input', migration_map), migration_stats)
        _migrate_ship_selection(table_maps.get('mf_ship_selection', migration_map), migration_stats)
        _migrate_submissions(table_maps.get('mf_submission', migration_map), migration_stats)
        _migrate_trade_module_data(
            table_maps.get('cc_trade_module_data', migration_map), migration_stats,
        )
        _migrate_trade_company_summary(
            table_maps.get('cc_trade_company_summary', migration_map), migration_stats,
        )
        _migrate_shipment_data(
            table_maps.get('cc_shipment_data', migration_map), migration_stats,
        )
        _migrate_overseas_diff(
            table_maps.get('cc_overseas_diff', migration_map), migration_stats,
        )
        if repaired_modules:
            migration_stats['legacy_repaired_modules'] = repaired_modules
        if migration_conflicts:
            migration_stats['migration_conflicts'] = migration_conflicts

        known_people = set(module_people) | set(parsed_sheet3['business_people'])
        scope_stats = {}
        _migrate_user_scope(
            table_maps.get('mf_user_scope', migration_map),
            active_region_map, known_people, scope_stats,
        )
        _migrate_annual_targets(
            table_maps.get('cc_annual_target', migration_map),
            active_region_map, new_active_names, migration_stats,
        )

        db.session.commit()

        uploads_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            'uploads',
        )
        os.makedirs(uploads_dir, exist_ok=True)
        report_path = os.path.join(uploads_dir, 'mapping_report.txt')
        _write_report(
            report_path, file_path, parsed_sheet3, old_source, note_changes,
            pending_renames, already_applied, deleted_names, unmatched_notes,
            region_warnings, migration_stats, scope_stats,
            new_active_names,
        )

        md.clear_master_data_cache()
        try:
            from dashboards.contract_completion.services import invalidate_two_year_cache
            invalidate_two_year_cache()
        except Exception:
            pass
        try:
            from business_assistant import resolver as assistant_resolver
            for name in ('_alias_index', 'module_aliases'):
                func = getattr(assistant_resolver, name, None)
                if func is not None and hasattr(func, 'cache_clear'):
                    func.cache_clear()
        except Exception:
            pass

        parts = [
            '导入 %d 条国家映射' % len(parsed_sheet3['mappings']),
            '活跃模块 %d 个' % len(new_active_names),
        ]
        if pending_renames:
            parts.append('应用改名 %d 个' % len(pending_renames))
        if repaired_modules:
            parts.append('修复历史旧模块 %d 个' % len(repaired_modules))
        if deleted_names:
            parts.append('停用/删除 %d 个' % len(deleted_names))
        if parsed_sheet3['duplicates']:
            parts.append('%d 条重复国家跳过' % len(parsed_sheet3['duplicates']))
        if parsed_sheet3['invalid']:
            parts.append('%d 条无效映射跳过' % len(parsed_sheet3['invalid']))
        return {
            'success': True,
            'message': '，'.join(parts),
            'rows': len(parsed_sheet3['mappings']),
            'report_path': report_path,
            'active_modules': len(new_active_names),
            'renamed': len(pending_renames),
            'repaired': len(repaired_modules),
            'deleted': len(deleted_names),
            'duplicates': len(parsed_sheet3['duplicates']),
            'invalid': len(parsed_sheet3['invalid']),
            'scope_migrated': scope_stats.get('migrated', 0),
            'scope_conflicts': len(scope_stats.get('conflicts', [])),
        }
    except Exception as exc:
        db.session.rollback()
        return {'success': False, 'message': '映射表解析失败: %s' % exc, 'rows': 0}
    finally:
        if workbook is not None:
            try:
                workbook.close()
            except Exception:
                pass




