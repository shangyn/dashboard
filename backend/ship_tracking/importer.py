"""发货梯号追踪 - 计划/订舱 Excel 导入与版本差异。"""
import datetime as dt
import hashlib
import json
import os
import re
from collections import Counter, defaultdict

from sqlalchemy import bindparam, func, text

from models import db
from ship_tracking.excel_reader import (
    canonical_ladder, column_index, expand_ladder_ranges, normalize_text,
    parse_excel_date, parse_number, read_sheet_rows,
)
from ship_tracking.plan_headers import (
    PlanHeaderError, read_plan_table,
)
from ship_tracking.models import (
    BookingRecord, ImportBatch, ImportIssue, PlanItem, TrackingItem,
)
from ship_tracking.services import (
    _audit, _dump, _is_manual_supplement, _loads, _manual_move_blocked,
    all_modules, can_import, default_month, iso, normalize_month, today,
    week_start,
)
from dashboards.contract_completion import master_data as md

MODULE_OVERRIDES = {
    'DHT-261237T': '俄罗斯（东部）',
    '124': '俄罗斯（东部）',
}


def _resolve_module_name(raw):
    """模块名统一折算到当前活跃模块；主数据启用后不再保留已删除/未知模块。"""
    text = normalize_text(raw)
    if not text:
        return ''
    resolved = md.resolve_active_module_name(text)
    if resolved:
        return resolved
    if md.has_module_master():
        return ''
    return text
PLAN_FLAGS = {
    'duplicate_source', 'module_mapped', 'module_unresolved', 'invalid_expected_date',
    'used_whole_ship_date', 'expected_from_seven_day', 'missing_expected_date', 'missing_project',
    'committed_plan_changed', 'plan_removed_committed', 'plan_removed_booked',
    'plan_removed_shipped',
}


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def infer_plan_month(filename):
    name = os.path.basename(filename or '')
    match = re.search(r'(20\d{2})[-_.年]?(0?[1-9]|1[0-2])', name)
    if match:
        return '%s-%02d' % (match.group(1), int(match.group(2)))
    return ''


def _pick(row, letter):
    return normalize_text(row.get(letter))


def _field(row, columns, field):
    """按表头映射取字段值；列不存在时返回空串。"""
    if columns is None or not columns.has(field):
        return ''
    return normalize_text(row.get(columns.letter(field)))


def _load_ledger(ladder_keys):
    keys = sorted(set(canonical_ladder(key) for key in ladder_keys if key))
    result = {}
    if not keys:
        return result
    statement = text(
        "SELECT ladder_no, contract_no, project_name, contract_amount_rmb, "
        "salesperson, business_region, mapped_module, personal_module, "
        "whole_ship_date, schedule_finish_date "
        "FROM cc_ledger_contract WHERE source = 'ledger' AND ladder_no IN :keys"
    ).bindparams(bindparam('keys', expanding=True))
    try:
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            rows = db.session.execute(statement, {'keys': chunk}).mappings().all()
            for row in rows:
                ladder = canonical_ladder(row.get('ladder_no'))
                if not ladder:
                    continue
                current = result.get(ladder)
                amount = parse_number(row.get('contract_amount_rmb')) or 0
                old_amount = parse_number(current.get('contract_amount_rmb')) if current else 0
                if current is None or amount > old_amount:
                    result[ladder] = dict(row)
    except Exception:
        db.session.rollback()
        return {}
    return result


def _clean_plan_row(row, row_number, ledger, seen, columns):
    issues = []
    ladder_raw = _field(row, columns, 'ladder')
    if not ladder_raw or ladder_raw in ('梯号', '梯号号'):
        return [], issues
    contract_no = _field(row, columns, 'contract_no')
    ladders = expand_ladder_ranges(ladder_raw, contract_no=contract_no)
    if not ladders:
        issues.append(_issue(row_number, 'error', 'missing_ladder', '梯号为空', row, columns))
        return [], issues
    unit_raw = _field(row, columns, 'unit_count')
    source_units = parse_number(unit_raw)
    project_raw = _field(row, columns, 'project_name')
    d_value = parse_number(project_raw)
    # 文件是否真的给了台数；没给时默认 1 只能用于新建行，不能覆盖已有值。
    unit_explicit = source_units is not None and source_units > 0
    if source_units is None and unit_raw == '' and d_value is not None and 0 < d_value <= 1000:
        source_units = d_value
        unit_explicit = True
    if source_units is None or source_units <= 0:
        source_units = 1
    unit_each = source_units / float(len(ladders))
    module_raw = _field(row, columns, 'module')
    if module_raw in MODULE_OVERRIDES:
        base_module = _resolve_module_name(MODULE_OVERRIDES[module_raw])
    else:
        base_module = _resolve_module_name(module_raw)
    if base_module in MODULE_OVERRIDES:
        base_module = _resolve_module_name(MODULE_OVERRIDES[base_module])
    if not base_module:
        base_module = _resolve_module_name(MODULE_OVERRIDES.get(contract_no, ''))
    ledger_row = ledger.get(canonical_ladder(ladders[0]), {})
    ledger_module = _resolve_module_name(
        ledger_row.get('mapped_module') or ledger_row.get('personal_module') or ''
    )
    module_raw_text = normalize_text(module_raw)
    if (module_raw_text and md.has_module_master() and not base_module):
        issues.append(_issue(
            row_number, 'warning', 'module_unresolved',
            '模块「%s」不在当前模块主数据中，已按台账模块/未归属处理' % module_raw_text,
            row, columns,
        ))
    module = base_module or ledger_module or '未归属'
    # 只有文件显式给了模块、或台账命中模块时，才允许覆盖已有行的模块。
    module_explicit = bool(base_module or ledger_module)
    project_name = project_raw
    reporter = _field(row, columns, 'reporter')
    source = _field(row, columns, 'source')
    remark = _field(row, columns, 'remark')
    shipping_schedule = _shipping_schedule_text(_field(row, columns, 'shipping_schedule'))
    business_expected_raw = _field(row, columns, 'business_expected')
    seven_day_raw = _field(row, columns, 'seven_day')
    business_date = parse_excel_date(business_expected_raw)
    seven_day_date = parse_excel_date(seven_day_raw)
    flags = set()
    if base_module and normalize_text(base_module) != normalize_text(module_raw):
        flags.add('module_mapped')
    # 预计发货日期只取「业务预计发货时间」和「7日前发货」两列（按表头识别）；
    # 「整梯发货日期」仅作展示，不再兜底。
    expected = business_date or seven_day_date
    if business_date:
        expected_source = 'business_expected'
        expected_raw = business_expected_raw
    elif seven_day_date:
        expected_source = 'seven_day'
        expected_raw = seven_day_raw
        flags.add('expected_from_seven_day')
    else:
        expected_source = ''
        expected_raw = business_expected_raw or seven_day_raw
        flags.add('missing_expected_date')
    if business_expected_raw and not business_date:
        flags.add('invalid_expected_date')
        if seven_day_date:
            message = ('业务预计发货时间「%s」不是有效日期，已改用 7日前发货「%s」'
                       % (business_expected_raw, seven_day_date.strftime('%Y-%m-%d')))
        else:
            message = '业务预计发货时间「%s」不是有效日期，且没有有效的 7日前发货' % business_expected_raw
        issues.append(_issue(
            row_number, 'warning', 'invalid_expected_date', message, row, columns,
        ))
    if not project_name:
        project_name = normalize_text(ledger_row.get('project_name'))
        if not project_name:
            flags.add('missing_project')
            issues.append(_issue(row_number, 'warning', 'missing_project', '缺少项目名称', row, columns))
    if not reporter:
        reporter = normalize_text(ledger_row.get('salesperson'))
    amount_rmb = None
    amount_wan = parse_number(_field(row, columns, 'amount_wan'))
    if amount_wan is not None and amount_wan > 0:
        amount_rmb = amount_wan * 10000.0
    if amount_rmb is None:
        contract_amount = parse_number(_field(row, columns, 'contract_amount_rmb'))
        if contract_amount is not None and contract_amount > 0:
            amount_rmb = contract_amount
    if amount_rmb is None:
        amount_rmb = parse_number(ledger_row.get('contract_amount_rmb'))
    if amount_rmb is None:
        amount_rmb = 0.0
    raw_letters = sorted(set(row) | set(columns.letters().values()), key=column_index)
    raw = {letter: _pick(row, letter) for letter in raw_letters}
    raw['_letters'] = columns.letters()
    raw['_expected_source'] = expected_source
    raw['_row_number'] = row_number
    result = []
    for ladder in ladders:
        ladder_ledger_row = ledger.get(canonical_ladder(ladder), {})
        item = {
            'ladder_key': ladder,
            'contract_no': contract_no or ladder.split('/')[0],
            'ladder_no': ladder,
            'module_name': module,
            'module_explicit': module_explicit,
            'project_name': project_name,
            'business_region': normalize_text(ledger_row.get('business_region')),
            'salesperson': reporter,
            'unit_count': unit_each,
            'unit_explicit': unit_explicit,
            'amount_rmb': amount_rmb / float(len(ladders)),
            'source': source,
            'reporter': reporter,
            'remark': remark,
            'shipping_schedule': shipping_schedule,
            # 排产完工 / 整梯发货只取台账；计划 Excel 的日期不参与。
            'schedule_finish_date': parse_excel_date(ladder_ledger_row.get('schedule_finish_date')),
            'whole_ship_date': parse_excel_date(ladder_ledger_row.get('whole_ship_date')),
            '_ledger_found': bool(ladder_ledger_row),
            'original_expected_ship_date': expected,
            'business_expected_raw': expected_raw,
            'validation_status': 'warning' if flags else 'ok',
            'data_flags': sorted(flags),
            'raw': raw,
        }
        if ladder in seen:
            kept = seen[ladder]
            kept['data_flags'] = sorted(set(kept.get('data_flags') or []) | {'duplicate_source'})
            kept['validation_status'] = 'warning'
            issues.append(_issue(
                row_number, 'warning', 'duplicate_ladder',
                '梯号「%s」与第 %s 行重复，已按重复导入处理，保留第一次出现的数据'
                % (ladder, kept.get('raw', {}).get('_row_number', '?')),
                row, columns,
            ))
            continue
        seen[ladder] = item
        result.append(item)
    return result, issues


def parse_plan_file(path, plan_month):
    columns, data_rows, table_stats = read_plan_table(path)
    ledger_keys = []
    raw_rows = []
    for row_number, row in data_rows:
        ladder_raw = _field(row, columns, 'ladder')
        if not ladder_raw:
            continue
        raw_rows.append((row_number, row))
        contract_no = _field(row, columns, 'contract_no')
        ledger_keys.extend(expand_ladder_ranges(ladder_raw, contract_no=contract_no))
    ledger = _load_ledger(ledger_keys)
    seen = {}
    items = []
    issues = []
    duplicate_groups = []
    for row_number, row in raw_rows:
        parsed, row_issues = _clean_plan_row(row, row_number, ledger, seen, columns)
        items.extend(parsed)
        issues.extend(row_issues)
    duplicate_counter = Counter()
    for item in items:
        if 'duplicate_source' in item.get('data_flags', []):
            duplicate_counter[item['ladder_key']] += 1
    for item in items:
        if 'duplicate_source' in item.get('data_flags', []):
            duplicate_groups.append(item['ladder_key'])
    for issue in issues:
        if issue.get('code') == 'duplicate_ladder':
            message = issue.get('message') or ''
            match = re.search(r'梯号「([^」]+)」', message)
            issue['duplicate_key'] = match.group(1) if match else ''
    ignored_columns = columns.ignored + columns.unknown
    if ignored_columns:
        issues.append(_issue(
            None, 'info', 'ignored_columns',
            '表头中以下列不参与计划导入，已忽略：%s'
            % '、'.join('%s列「%s」' % (item['letter'], item['header']) for item in ignored_columns),
        ))
    summary = {
        'row_count': len(raw_rows),
        'data_row_count': table_stats['data_row_count'],
        'unique_count': len(items),
        'total_units': round(sum(item['unit_count'] for item in items), 2),
        'duplicate_count': len(duplicate_groups),
        'duplicate_groups': duplicate_groups,
        'module_count': len(set(item['module_name'] for item in items)),
        'missing_expected_date': sum(1 for item in items if not item['original_expected_ship_date']),
        'invalid_expected_date': sum(1 for item in items if 'invalid_expected_date' in item['data_flags']),
        'missing_module': sum(1 for item in items if item['module_name'] == '未归属'),
        'missing_project': sum(1 for item in items if 'missing_project' in item['data_flags']),
        'expected_with_date': sum(1 for item in items if item['original_expected_ship_date']),
        'remark_count': sum(1 for item in items if item.get('remark')),
        'shipping_schedule_count': sum(1 for item in items if item.get('shipping_schedule')),
        'header': columns.to_dict(),
    }
    return items, issues, summary


def _issue(row_number, severity, code, message, raw=None, columns=None):
    raw = raw or {}
    if columns is not None:
        letters = sorted(set(raw) | set(columns.letters().values()), key=column_index)
    else:
        letters = list('ABCDEFGHIJKLMNOP')
    data = {letter: _pick(raw, letter) for letter in letters}
    if columns is not None:
        data['_letters'] = columns.letters()
    return {
        'row_number': row_number,
        'severity': severity,
        'code': code,
        'message': message,
        'raw': data,
    }


def _has_activity(row):
    """判断一条追踪行是否已有业务活动，重传计划时不能静默移除。

    有预计/草稿/承诺/实发/订舱，或来自手工新增、单月填报的行，都属于有活动；
    只有完全没被用过、也没被业务补录过的纯计划行，才允许按新文件软移除。
    """
    return bool(
        row.original_expected_ship_date or row.expected_ship_date
        or row.draft_expected_ship_date or row.committed_expected_ship_date
        or row.actual_ship_date
        or (row.booking_status or '') == '已订舱'
        or (row.booking_record_count or 0) > 0
        or normalize_text(getattr(row, 'shipping_schedule', ''))
        or (row.commit_status or '') == 'committed'
        or row.source_kind == 'manual'
        or 'manual_added' in row.flags()
        or 'from_monthly_forecast' in row.flags()
    )


def _plan_diff(items, overwrite_expected=False):
    new_by_key = {item['ladder_key']: item for item in items}
    current = {row.ladder_key: row for row in TrackingItem.query.all()}
    added = []
    removed = []
    preserved_absent = []
    expected_changed = []
    expected_preserved = []
    expected_filled = []
    module_changed = []
    committed_conflicts = []
    shipped_absent = []
    booked_absent = []
    remark_imported = []
    remark_conflicts = []
    shipping_filled = []
    shipping_overwritten = []
    admin_removed_skipped = []
    unchanged = 0
    for key, item in new_by_key.items():
        file_remark = normalize_text(item.get('remark'))
        row = current.get(key)
        if row is None:
            added.append(key)
            if file_remark:
                remark_imported.append(key)
            continue
        if getattr(row, 'admin_removed', False):
            admin_removed_skipped.append(key)
            continue
        current_remark = normalize_text(row.business_remark)
        remark_imported_this = bool(file_remark and not current_remark)
        if remark_imported_this:
            remark_imported.append(key)
        elif file_remark and current_remark and file_remark != current_remark:
            remark_conflicts.append({
                'ladder_key': key,
                'old': current_remark,
                'new': file_remark,
            })
        file_shipping = normalize_text(item.get('shipping_schedule'))
        current_shipping = normalize_text(getattr(row, 'shipping_schedule', ''))
        shipping_changed_this = bool(file_shipping and file_shipping != current_shipping)
        if shipping_changed_this:
            entry = {'ladder_key': key, 'old': current_shipping, 'new': file_shipping}
            if current_shipping:
                shipping_overwritten.append(entry)
            else:
                shipping_filled.append(entry)
        old_expected = (
            row.expected_ship_date or row.committed_expected_ship_date
            or row.original_expected_ship_date
        )
        file_expected = item.get('original_expected_ship_date')
        # 草稿不再写入 expected，也不参与预览/提交的已有日期判断。
        existing_expected = (
            row.expected_ship_date or row.committed_expected_ship_date
            or row.original_expected_ship_date
        )
        if file_expected and not existing_expected:
            expected_filled.append({
                'ladder_key': key,
                'old': '',
                'new': iso(file_expected),
                'committed': row.commit_status == 'committed',
            })
        elif file_expected and existing_expected and file_expected != existing_expected:
            entry = {
                'ladder_key': key,
                'old': iso(existing_expected),
                'new': iso(file_expected),
                'committed': row.commit_status == 'committed',
            }
            expected_changed.append(entry)
            if not overwrite_expected:
                expected_preserved.append(entry)
            if row.commit_status == 'committed':
                committed_conflicts.append(key)
        if overwrite_expected and file_expected:
            effective_expected = file_expected
        else:
            effective_expected = existing_expected or file_expected
        # 与提交逻辑保持一致：只有文件/台账真正给了模块，才算模块变更。
        module_explicit = item.get('module_explicit')
        if module_explicit is None:
            module_explicit = bool(item.get('module_name')) and item.get('module_name') != '未归属'
        module_changed_this = bool(
            module_explicit and item.get('module_name')
            and (row.module_name or '') != item.get('module_name')
        )
        if module_changed_this:
            module_changed.append({
                'ladder_key': key,
                'old': row.module_name or '',
                'new': item.get('module_name') or '',
            })
        if (old_expected == effective_expected and not module_changed_this
                and not remark_imported_this and not shipping_changed_this
                and row.plan_status == 'active'):
            unchanged += 1
    for key, row in current.items():
        if row.plan_status != 'active' or key in new_by_key:
            continue
        if _has_activity(row):
            preserved_absent.append(key)
            if row.actual_ship_date:
                shipped_absent.append(key)
            if row.booking_status == '已订舱' or (row.booking_record_count or 0) > 0:
                booked_absent.append(key)
            continue
        removed.append(key)
    return {
        'added_count': len(added),
        'removed_count': len(removed),
        'preserved_absent_count': len(preserved_absent),
        'expected_changed_count': len(expected_changed),
        'expected_preserved_count': len(expected_preserved),
        'expected_filled_count': len(expected_filled),
        'module_changed_count': len(module_changed),
        'committed_conflict_count': len(set(committed_conflicts)),
        'shipped_absent_count': len(shipped_absent),
        'booked_absent_count': len(booked_absent),
        'remark_imported_count': len(remark_imported),
        'remark_conflict_count': len(remark_conflicts),
        'shipping_filled_count': len(shipping_filled),
        'shipping_overwritten_count': len(shipping_overwritten),
        'shipping_changed_count': len(shipping_filled) + len(shipping_overwritten),
        'admin_removed_skipped_count': len(admin_removed_skipped),
        # 兼容旧前端字段：默认保留后不会再有「已实发/已订舱后移除」。
        'shipped_removed_count': 0,
        'booked_removed_count': 0,
        'unchanged_count': unchanged,
        'added_sample': added[:80],
        'removed_sample': removed[:80],
        'preserved_absent_sample': preserved_absent[:80],
        'expected_changed_sample': expected_changed[:80],
        'expected_preserved_sample': expected_preserved[:80],
        'expected_filled_sample': expected_filled[:80],
        'module_changed_sample': module_changed[:80],
        'committed_conflict_sample': list(dict.fromkeys(committed_conflicts))[:80],
        'shipped_absent_sample': shipped_absent[:80],
        'booked_absent_sample': booked_absent[:80],
        'remark_imported_sample': remark_imported[:80],
        'remark_conflict_sample': remark_conflicts[:80],
        'shipping_filled_sample': shipping_filled[:80],
        'shipping_overwritten_sample': shipping_overwritten[:80],
        'admin_removed_skipped_sample': admin_removed_skipped[:80],
        'shipped_removed_sample': [],
        'booked_removed_sample': [],
    }


def _store_issues(batch_id, issues):
    for issue in issues:
        db.session.add(ImportIssue(
            batch_id=batch_id,
            row_number=issue.get('row_number'),
            severity=issue.get('severity') or 'warning',
            code=issue.get('code') or '',
            message=issue.get('message') or '',
            raw_json=_dump(issue.get('raw') or {}),
        ))


def preview_plan_import(path, filename, plan_month, user):
    if not can_import(user):
        raise PermissionError('无导入权限')
    month = normalize_month(plan_month) or infer_plan_month(filename) or default_month()
    items, issues, parsed_summary = parse_plan_file(path, month)
    if not items:
        raise ValueError('未读取到任何有效梯号，请检查文件是否为当前激活的预计发货明细表')
    errors = [issue for issue in issues if issue.get('severity') == 'error']
    warnings = [issue for issue in issues if issue.get('severity') == 'warning']
    file_hash = file_sha256(path)
    previous = ImportBatch.query.filter_by(
        data_type='plan', plan_month=month, status='committed'
    ).order_by(ImportBatch.version.desc()).first()
    version = (previous.version if previous else 0) + 1
    duplicate_import = ImportBatch.query.filter_by(
        data_type='plan', file_hash=file_hash, status='committed'
    ).order_by(ImportBatch.id.desc()).first()
    diff = _plan_diff(items)
    summary = dict(parsed_summary)
    summary.update(diff)
    summary['source'] = 'excel'
    summary['plan_month'] = month
    summary['duplicate_import_batch_id'] = duplicate_import.id if duplicate_import else None
    summary['duplicate_import'] = bool(duplicate_import)
    summary['warning_count'] = len(warnings)
    summary['error_count'] = len(errors)
    batch = ImportBatch(
        data_type='plan',
        plan_month=month,
        version=version,
        filename=os.path.basename(filename),
        file_hash=file_hash,
        status='preview',
        row_count=parsed_summary['row_count'],
        unique_count=parsed_summary['unique_count'],
        total_units=parsed_summary['total_units'],
        duplicate_count=parsed_summary['duplicate_count'],
        warning_count=len(warnings),
        error_count=len(errors),
        summary_json=_dump(summary),
        payload_json=_dump(items),
        previous_batch_id=previous.id if previous else None,
        created_by=user.id,
        created_by_name=user.real_name or user.username,
    )
    db.session.add(batch)
    db.session.flush()
    _store_issues(batch.id, issues)
    db.session.commit()
    result = batch.to_dict()
    result['issues'] = [dict(issue, id=None) for issue in issues[:300]]
    result['issue_total'] = len(issues)
    return result


def _parse_iso_date(value):
    return parse_excel_date(value) if value else None


def commit_plan_import(batch_id, user, force=False, overwrite_expected=False,
                       overwrite_remark=False):
    if not can_import(user):
        raise PermissionError('无导入权限')
    batch = db.session.get(ImportBatch, batch_id)
    if not batch or batch.data_type != 'plan':
        raise ValueError('导入批次不存在')
    if batch.status == 'committed':
        raise ValueError('该批次已提交，不能重复提交')
    if batch.status == 'superseded':
        raise ValueError('该批次已被新版本替代')
    duplicate = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'plan',
        ImportBatch.file_hash == batch.file_hash,
        ImportBatch.status == 'committed',
    ).first()
    if duplicate and not force:
        raise ValueError('相同文件已导入过，如确认要重新生成版本，请勾选强制执行')
    items = _loads(batch.payload_json, [])
    if not items:
        raise ValueError('批次没有可提交的数据')

    previous = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'plan',
        ImportBatch.plan_month == batch.plan_month,
        ImportBatch.status == 'committed',
    ).order_by(ImportBatch.version.desc()).first()
    if previous:
        batch.version = max(batch.version or 0, (previous.version or 0) + 1)
    now = dt.datetime.now()
    current_rows = {row.ladder_key: row for row in TrackingItem.query.all()}
    new_by_key = {item['ladder_key']: item for item in items}

    for item in items:
        expected = _parse_iso_date(item.get('original_expected_ship_date'))
        row = PlanItem(
            batch_id=batch.id,
            plan_month=batch.plan_month,
            plan_version=batch.version,
            ladder_key=item['ladder_key'],
            contract_no=item.get('contract_no') or '',
            ladder_no=item.get('ladder_no') or item['ladder_key'],
            module_name=item.get('module_name') or '',
            project_name=item.get('project_name') or '',
            business_region=item.get('business_region') or '',
            salesperson=item.get('salesperson') or '',
            unit_count=float(item.get('unit_count') or 1),
            amount_rmb=float(item.get('amount_rmb') or 0),
            source=item.get('source') or '',
            reporter=item.get('reporter') or '',
            schedule_finish_date=_parse_iso_date(item.get('schedule_finish_date')),
            whole_ship_date=_parse_iso_date(item.get('whole_ship_date')),
            original_expected_ship_date=expected,
            business_expected_raw=item.get('business_expected_raw') or '',
            remark=item.get('remark') or '',
            validation_status=item.get('validation_status') or 'ok',
            data_flags=_dump(item.get('data_flags') or []),
            raw_json=_dump(item.get('raw') or {}),
        )
        db.session.add(row)

    changed_keys = []
    remark_overwritten_count = 0
    expected_overwritten_count = 0
    shipping_filled_count = 0
    shipping_overwritten_count = 0
    skipped_admin_removed = 0
    for key, item in new_by_key.items():
        expected = _parse_iso_date(item.get('original_expected_ship_date'))
        row = current_rows.get(key)
        new_flags = set(item.get('data_flags') or [])
        if row is None:
            row = TrackingItem(
                ladder_key=key,
                plan_month=batch.plan_month,
                plan_version=batch.version,
                plan_batch_id=batch.id,
                plan_status='active',
                contract_no=item.get('contract_no') or '',
                ladder_no=item.get('ladder_no') or key,
                module_name=item.get('module_name') or '',
                project_name=item.get('project_name') or '',
                business_region=item.get('business_region') or '',
                salesperson=item.get('salesperson') or '',
                unit_count=float(item.get('unit_count') or 1),
                amount_rmb=float(item.get('amount_rmb') or 0),
                source=item.get('source') or '',
                reporter=item.get('reporter') or '',
                business_expected_raw=item.get('business_expected_raw') or '',
                schedule_finish_date=_parse_iso_date(item.get('schedule_finish_date')),
                whole_ship_date=_parse_iso_date(item.get('whole_ship_date')),
                original_expected_ship_date=expected,
                expected_ship_date=expected,
                commit_status='unplanned',
                booking_status='未订舱',
                shipping_schedule=normalize_text(item.get('shipping_schedule')),
                source_kind='plan',
                business_remark=item.get('remark') or '',
            )
            row.set_flags(new_flags)
            db.session.add(row)
            current_rows[key] = row
            changed_keys.append(key)
            _audit(user, 'plan', 'add', key, batch_id=batch.id,
                   new_values={'expected_ship_date': iso(expected)})
            continue

        if getattr(row, 'admin_removed', False):
            skipped_admin_removed += 1
            continue

        old = {
            'module_name': row.module_name or '',
            'expected_ship_date': iso(row.expected_ship_date),
            'original_expected_ship_date': iso(row.original_expected_ship_date),
            'committed_expected_ship_date': iso(row.committed_expected_ship_date),
            'committed_week_start': iso(row.committed_week_start),
            'unit_count': row.unit_count,
            'amount_rmb': row.amount_rmb,
            'plan_status': row.plan_status,
            'business_remark': row.business_remark or '',
            'shipping_schedule': row.shipping_schedule or '',
        }
        old_expected = row.original_expected_ship_date
        file_expected = expected
        # 草稿不再写入 expected，也不参与已有日期判断。
        existing_expected = (
            row.original_expected_ship_date or row.expected_ship_date
            or row.committed_expected_ship_date
        )
        date_values_to_update = [
            row.expected_ship_date, row.original_expected_ship_date,
        ]
        if row.commit_status == 'committed':
            date_values_to_update.append(row.committed_expected_ship_date)
        will_overwrite_date = bool(
            overwrite_expected and file_expected and existing_expected
            and any(value != file_expected for value in date_values_to_update)
        )
        if will_overwrite_date:
            expected_overwritten_count += 1
        # 已有预计日期一律保留；只有空值才用文件补。
        # overwrite_expected 是预览弹窗里显式勾选的高级选项，默认关闭。
        if overwrite_expected and file_expected:
            effective_expected = file_expected
        else:
            effective_expected = existing_expected or file_expected
        if old_expected != effective_expected:
            row.plan_change_count = (row.plan_change_count or 0) + 1
        row.plan_month = batch.plan_month
        row.plan_version = batch.version
        row.plan_batch_id = batch.id
        row.plan_status = 'active'
        row.plan_removed_at = None
        if row.source_kind == 'actual_only':
            row.source_kind = 'plan'
            new_flags.discard('plan_external_actual')
        row.contract_no = item.get('contract_no') or row.contract_no
        row.ladder_no = item.get('ladder_no') or row.ladder_no
        # 文件没给模块（台账也没命中）时保留已有模块，不能被「未归属」覆盖。
        # 旧预览批次没有 module_explicit 标记，按「非空且不是未归属」兼容。
        module_explicit = item.get('module_explicit')
        if module_explicit is None:
            module_explicit = bool(item.get('module_name')) and item.get('module_name') != '未归属'
        if module_explicit and item.get('module_name'):
            row.module_name = item.get('module_name')
        row.project_name = item.get('project_name') or row.project_name
        row.business_region = item.get('business_region') or row.business_region
        row.salesperson = item.get('salesperson') or row.salesperson
        # 文件没给台数时保留已有台数，不能把已有值重置成解析默认值 1。
        if item.get('unit_explicit'):
            row.unit_count = float(item.get('unit_count') or row.unit_count or 1)
        file_amount = float(item.get('amount_rmb') or 0)
        current_amount = float(row.amount_rmb or 0)
        amount_matches_export = bool(
            current_amount > 0 and file_amount > 0
            and abs(file_amount - round(current_amount / 10000.0, 2) * 10000.0) <= 50.0
        )
        if not amount_matches_export:
            row.amount_rmb = file_amount or current_amount or 0
        row.source = item.get('source') or row.source
        row.reporter = item.get('reporter') or row.reporter
        file_remark = normalize_text(item.get('remark'))
        current_remark = normalize_text(row.business_remark)
        if overwrite_remark:
            # 导入人员显式勾选后，用文件中的非空备注覆盖现有业务备注；
            # 文件备注为空时保留原值，避免误批量清空。
            if file_remark and file_remark != current_remark:
                if current_remark:
                    remark_overwritten_count += 1
                row.business_remark = file_remark
        elif file_remark and not current_remark:
            # 默认只补空，避免重导覆盖业务填写。
            row.business_remark = file_remark
        file_shipping = normalize_text(item.get('shipping_schedule'))
        current_shipping = normalize_text(row.shipping_schedule)
        if file_shipping and file_shipping != current_shipping:
            if current_shipping:
                shipping_overwritten_count += 1
            else:
                shipping_filled_count += 1
            row.shipping_schedule = file_shipping
        new_raw = normalize_text(item.get('business_expected_raw'))
        if new_raw and (overwrite_expected or not row.business_expected_raw):
            row.business_expected_raw = new_raw
        new_schedule = _parse_iso_date(item.get('schedule_finish_date'))
        new_whole = _parse_iso_date(item.get('whole_ship_date'))
        ledger_found = item.get('_ledger_found')
        if ledger_found is True:
            # 台账有该梯号：允许覆盖，也允许按台账空值清空。
            row.schedule_finish_date = new_schedule
            row.whole_ship_date = new_whole
        elif ledger_found is False:
            # 台账没有该梯号：保留旧值，等台账进数后再同步。
            pass
        else:
            # 部署前生成的预览批次没有 _ledger_found 标记，保持旧语义。
            row.schedule_finish_date = new_schedule or row.schedule_finish_date
            row.whole_ship_date = new_whole or row.whole_ship_date
        row.original_expected_ship_date = effective_expected
        preserved_flags = set(row.flags()) - PLAN_FLAGS
        if row.commit_status == 'committed':
            if (file_expected and row.committed_expected_ship_date
                    and file_expected != row.committed_expected_ship_date
                    and not overwrite_expected):
                # 默认只提示冲突；导入人员显式勾选后才覆盖已提交的承诺日期。
                new_flags.add('committed_plan_changed')
            if overwrite_expected and file_expected:
                row.expected_ship_date = file_expected
                row.committed_expected_ship_date = file_expected
                row.committed_week_start = week_start(file_expected)
                new_flags.discard('committed_plan_changed')
        else:
            # 草稿只存在于 draft_* 字段，不再参与预计日期优先级，
            # 否则旧草稿会压过本次文件日期。
            row.expected_ship_date = (
                (file_expected if overwrite_expected else None)
                or row.expected_ship_date
                or effective_expected
            )
        row.set_flags(preserved_flags | new_flags)
        changed = any([
            old['module_name'] != (row.module_name or ''),
            old['expected_ship_date'] != iso(row.expected_ship_date),
            old['original_expected_ship_date'] != iso(row.original_expected_ship_date),
            old['committed_expected_ship_date'] != iso(row.committed_expected_ship_date),
            old['committed_week_start'] != iso(row.committed_week_start),
            old['unit_count'] != row.unit_count,
            old['amount_rmb'] != row.amount_rmb,
            old['business_remark'] != (row.business_remark or ''),
            old['shipping_schedule'] != (row.shipping_schedule or ''),
            old['plan_status'] != 'active',
        ])
        if changed:
            changed_keys.append(key)
            _audit(user, 'plan', 'update', key, batch_id=batch.id,
                   old_values=old, new_values={
                       'module_name': row.module_name or '',
                       'expected_ship_date': iso(row.expected_ship_date),
                       'original_expected_ship_date': iso(row.original_expected_ship_date),
                       'committed_expected_ship_date': iso(row.committed_expected_ship_date),
                       'committed_week_start': iso(row.committed_week_start),
                       'unit_count': row.unit_count,
                       'amount_rmb': row.amount_rmb,
                       'business_remark': row.business_remark or '',
                       'shipping_schedule': row.shipping_schedule or '',
                   })

    preserved_absent = []
    for key, row in current_rows.items():
        if key in new_by_key or row.plan_status != 'active':
            continue
        if getattr(row, 'admin_removed', False):
            continue
        if _has_activity(row):
            # 有预计/草稿/承诺/实发/订舱，或手工/单月填报痕迹的行，
            # 即使本次文件没包含，也保留原状态，不静默移除。
            preserved_absent.append(key)
            continue
        old = {'plan_status': row.plan_status, 'expected_ship_date': iso(row.expected_ship_date)}
        row.plan_status = 'removed'
        row.plan_removed_at = now
        flags = set(row.flags())
        if row.commit_status == 'committed':
            flags.add('plan_removed_committed')
        if row.actual_ship_date:
            flags.add('plan_removed_shipped')
        if row.booking_status == '已订舱':
            flags.add('plan_removed_booked')
        row.set_flags(flags)
        _audit(user, 'plan', 'remove', key, batch_id=batch.id,
               old_values=old, new_values={'plan_status': 'removed'})
        changed_keys.append(key)

    if previous:
        previous.status = 'superseded'
    batch.status = 'committed'
    batch.committed_by = user.id
    batch.committed_by_name = user.real_name or user.username
    batch.committed_at = now
    _audit(user, 'import', 'commit_plan', batch_id=batch.id,
           new_values={
               'plan_month': batch.plan_month,
               'version': batch.version,
               'unique_count': batch.unique_count,
               'changed_count': len(set(changed_keys)),
               'overwrite_expected': overwrite_expected,
               'expected_overwritten_count': expected_overwritten_count,
               'overwrite_remark': overwrite_remark,
               'remark_overwritten_count': remark_overwritten_count,
               'shipping_filled_count': shipping_filled_count,
               'shipping_overwritten_count': shipping_overwritten_count,
               'skipped_admin_removed': skipped_admin_removed,
           })
    db.session.commit()
    try:
        from ship_tracking.sync import sync_tracking_dates
        sync_result = sync_tracking_dates(
            user, source='plan_commit', sync_payment_ratio=False
        )
    except Exception as exc:
        sync_result = {'ok': False, 'message': str(exc)}
    return {
        'batch_id': batch.id,
        'plan_month': batch.plan_month,
        'version': batch.version,
        'unique_count': batch.unique_count,
        'total_units': batch.total_units,
        'changed_count': len(set(changed_keys)),
        'expected_overwritten_count': expected_overwritten_count,
        'remark_overwritten_count': remark_overwritten_count,
        'shipping_filled_count': shipping_filled_count,
        'shipping_overwritten_count': shipping_overwritten_count,
        'skipped_admin_removed': skipped_admin_removed,
        'preserved_absent_count': len(preserved_absent),
        'sync': sync_result,
    }


def _forecast_plan_items(month):
    """从单月填报的最新已提交版本生成计划行（只读 mf_submission）。

    只取 data_month == 计划月份、每个模块 version 最大的一条；
    草稿（mf_ship_selection）不参与。返回 (items, issues, stats)。
    """
    from monthly_forecast.models import Submission

    submissions = Submission.query.filter_by(data_month=month).order_by(
        Submission.module_name, Submission.version.desc()
    ).all()
    latest = {}
    for sub in submissions:
        sub_module = _resolve_module_name(sub.module_name) or normalize_text(sub.module_name)
        if sub_module in latest:
            continue
        latest[sub_module] = sub
    if not latest:
        raise ValueError('该月份没有已提交的模块填报')

    selections = []
    for module in sorted(latest):
        sub = latest[module]
        payload = _loads(sub.payload, {})
        for sel in payload.get('ship_selections') or []:
            sel = sel or {}
            ladder = canonical_ladder(sel.get('ladder_no'))
            if ladder:
                selections.append((module, sub, sel, ladder))
    if not selections:
        raise ValueError('该月份已提交填报中没有发货梯号')

    ledger = _load_ledger([ladder for _, _, _, ladder in selections])
    items = []
    issues = []
    seen = {}
    ledger_missing = 0
    duplicate_submission = 0
    module_mismatch = 0
    module_breakdown = {}
    for module, sub, sel, ladder in selections:
        module = _resolve_module_name(module) or normalize_text(module)
        entry = module_breakdown.setdefault(
            module, {'version': sub.version, 'selections': 0}
        )
        entry['selections'] += 1
        if ladder in seen:
            duplicate_submission += 1
            issues.append(_issue(
                None, 'warning', 'duplicate_submission_ladder',
                '梯号「%s」同时出现在模块 %s / %s，保留前者'
                % (ladder, seen[ladder], module),
            ))
            continue
        seen[ladder] = module
        ledger_row = ledger.get(ladder)
        if not ledger_row:
            ledger_missing += 1
            issues.append(_issue(
                None, 'warning', 'forecast_ledger_missing',
                '梯号「%s」台账未命中，已跳过' % ladder,
            ))
            continue
        flags = ['from_monthly_forecast']
        ledger_module = _resolve_module_name(
            ledger_row.get('mapped_module') or ledger_row.get('personal_module') or ''
        )
        if ledger_module and ledger_module != module:
            flags.append('forecast_module_mismatch')
            module_mismatch += 1
        unit_count = parse_number(sel.get('unit_count'))
        if unit_count is None or unit_count <= 0:
            unit_count = 1
        expected_date = parse_excel_date(sel.get('expected_ship_date'))
        amount_rmb = parse_number(ledger_row.get('contract_amount_rmb'))
        if amount_rmb is None:
            amount_wan = parse_number(sel.get('amount_wan'))
            amount_rmb = (amount_wan or 0) * 10000.0
        project_name = (
            normalize_text(ledger_row.get('project_name'))
            or normalize_text(sel.get('project_name'))
        )
        items.append({
            'ladder_key': ladder,
            'contract_no': (
                normalize_text(ledger_row.get('contract_no'))
                or normalize_text(sel.get('contract_no'))
                or ladder.split('/')[0]
            ),
            'ladder_no': normalize_text(ledger_row.get('ladder_no')) or ladder,
            'module_name': module,
            'project_name': project_name,
            'business_region': normalize_text(ledger_row.get('business_region')),
            'salesperson': normalize_text(ledger_row.get('salesperson')),
            'unit_count': unit_count,
            'amount_rmb': amount_rmb,
            'source': '单月填报',
            'reporter': sub.submitted_by_name or '',
            'schedule_finish_date': parse_excel_date(ledger_row.get('schedule_finish_date')),
            'whole_ship_date': parse_excel_date(ledger_row.get('whole_ship_date')),
            '_ledger_found': True,
            'original_expected_ship_date': expected_date.isoformat() if expected_date else None,
            'expected_ship_date': expected_date.isoformat() if expected_date else None,
            'business_expected_raw': expected_date.isoformat() if expected_date else '',
            'validation_status': 'warning' if flags else 'ok',
            'data_flags': flags,
            'raw': {
                '_source': 'monthly_forecast',
                '_module': module,
                '_version': sub.version,
                '_submission_id': sub.id,
                '_submitted_at': sub.submitted_at.strftime('%Y-%m-%d %H:%M:%S')
                if sub.submitted_at else '',
            },
        })
    if not items:
        raise ValueError('该月份已提交填报中的梯号均未匹配到台账，未生成计划')

    stats = {
        'submission_versions': {module: sub.version for module, sub in sorted(latest.items())},
        'submission_module_count': len(latest),
        'submitted_modules': sorted(latest),
        'selected_ladder_keys': sorted(seen),
        'selection_count': len(selections),
        'unique_count': len(items),
        'ledger_missing_count': ledger_missing,
        'duplicate_submission_count': duplicate_submission,
        'module_mismatch_count': module_mismatch,
        'expected_date_count': sum(
            1 for item in items if item.get('expected_ship_date')
        ),
        'module_breakdown': module_breakdown,
    }
    return items, issues, stats


def _forecast_expected_date(item):
    """单月填报携带的预计日期；兼容新旧批次字段。"""
    return (_parse_iso_date(item.get('expected_ship_date'))
            or _parse_iso_date(item.get('original_expected_ship_date')))


def _forecast_date_action(row, item):
    """返回 (fill/overwrite, 日期)。单月填报的空日期永远不参与覆盖。"""
    expected = _forecast_expected_date(item)
    if expected is None:
        return '', None
    existing = (
        row.expected_ship_date
        or row.original_expected_ship_date
        or row.committed_expected_ship_date
    )
    if not existing:
        return 'fill', expected
    committed_date_changed = (
        row.commit_status == 'committed'
        and (row.committed_expected_ship_date != expected
             or row.committed_week_start != week_start(expected))
    )
    if (row.expected_ship_date != expected
            or row.original_expected_ship_date != expected
            or committed_date_changed):
        return 'overwrite', expected
    return '', expected


def _apply_forecast_expected_date(row, item, user, batch_id):
    """用单月填报的最新非空日期更新明细，并同步已提交的承诺日期。"""
    action, expected = _forecast_date_action(row, item)
    if not action:
        return ''
    old_values = {
        'expected_ship_date': iso(row.expected_ship_date),
        'original_expected_ship_date': iso(row.original_expected_ship_date),
        'committed_expected_ship_date': iso(row.committed_expected_ship_date),
        'committed_week_start': iso(row.committed_week_start),
        'business_expected_raw': row.business_expected_raw or '',
    }
    row.expected_ship_date = expected
    row.original_expected_ship_date = expected
    row.business_expected_raw = expected.isoformat()
    if row.commit_status == 'committed':
        row.committed_expected_ship_date = expected
        row.committed_week_start = week_start(expected)
        flags = set(row.flags())
        if 'committed_plan_changed' in flags:
            flags.discard('committed_plan_changed')
            row.set_flags(flags)
    row.plan_change_count = (row.plan_change_count or 0) + 1
    action_name = 'fill_expected_date' if action == 'fill' else 'overwrite_expected_date'
    _audit(user, 'forecast', action_name, row.ladder_key, batch_id=batch_id,
           old_values=old_values,
           new_values={
               'expected_ship_date': expected.isoformat(),
               'original_expected_ship_date': expected.isoformat(),
               'committed_expected_ship_date': iso(row.committed_expected_ship_date),
               'committed_week_start': iso(row.committed_week_start),
               'business_expected_raw': expected.isoformat(),
           })
    return action


def _forecast_manual_cleanup_candidates(month, selected_keys, submitted_modules):
    """本月填报未勾选、且没有执行事实的手工补充行，生成计划时软移除。"""
    modules = {module for module in (submitted_modules or []) if module}
    if not modules:
        return [], []
    selected = set(selected_keys or [])
    rows = TrackingItem.query.filter(
        TrackingItem.plan_month == month,
        TrackingItem.plan_status == 'active',
        TrackingItem.module_name.in_(sorted(modules)),
    ).all()
    removable = []
    protected = []
    for row in rows:
        if row.ladder_key in selected or not _is_manual_supplement(row):
            continue
        if _manual_move_blocked(row):
            protected.append(row)
        else:
            removable.append(row)
    return removable, protected


def preview_plan_from_forecast(month, user):
    """导入管理预览：从单月填报生成计划批次，不写追踪表。"""
    if not can_import(user):
        raise PermissionError('无导入权限')
    month = normalize_month(month)
    if not month:
        raise ValueError('请选择计划月份（YYYY-MM）')
    items, issues, stats = _forecast_plan_items(month)
    selected_keys = stats.get('selected_ladder_keys') or [
        item['ladder_key'] for item in items
    ]
    submitted_modules = stats.get('submitted_modules') or sorted({
        item.get('module_name') for item in items if item.get('module_name')
    })
    manual_remove_rows, manual_protected_rows = _forecast_manual_cleanup_candidates(
        month, selected_keys, submitted_modules
    )

    current_rows = {row.ladder_key: row for row in TrackingItem.query.all()}
    added = existing = moved = restored = skipped_shipped = date_fill = date_update = 0
    skipped_admin_removed = 0
    breakdown = stats.get('module_breakdown') or {}
    for item in items:
        entry = breakdown.setdefault(
            item['module_name'],
            {'version': stats['submission_versions'].get(item['module_name'], 0),
             'selections': 0, 'added': 0, 'existing': 0, 'moved': 0, 'restored': 0},
        )
        entry.setdefault('added', 0)
        entry.setdefault('existing', 0)
        entry.setdefault('moved', 0)
        entry.setdefault('restored', 0)
        entry.setdefault('date_fill', 0)
        entry.setdefault('date_update', 0)
        entry.setdefault('admin_removed', 0)
        row = current_rows.get(item['ladder_key'])
        if row is None:
            added += 1
            entry['added'] += 1
        elif row.actual_ship_date or row.source_kind == 'actual_only':
            skipped_shipped += 1
        elif row.plan_status == 'active':
            if row.plan_month == month:
                existing += 1
                entry['existing'] += 1
            else:
                moved += 1
                entry['moved'] += 1
        else:
            restored += 1
            entry['restored'] += 1
        if (row is not None and not row.actual_ship_date
                and row.source_kind != 'actual_only'):
            action, _ = _forecast_date_action(row, item)
            if action == 'fill':
                date_fill += 1
                entry['date_fill'] += 1
            elif action == 'overwrite':
                date_update += 1
                entry['date_update'] += 1

    warnings = [issue for issue in issues if issue.get('severity') == 'warning']
    errors = [issue for issue in issues if issue.get('severity') == 'error']
    version = (db.session.query(func.max(ImportBatch.version)).filter(
        ImportBatch.data_type == 'plan_forecast',
        ImportBatch.plan_month == month,
        ImportBatch.status == 'committed',
    ).scalar() or 0) + 1
    summary = {
        'source': 'monthly_forecast',
        'data_month': month,
        'plan_month': month,
        'submission_versions': stats['submission_versions'],
        'submission_module_count': stats['submission_module_count'],
        'submitted_modules': submitted_modules,
        'selected_ladder_keys': selected_keys,
        'selection_count': stats['selection_count'],
        'unique_count': len(items),
        'ledger_missing_count': stats['ledger_missing_count'],
        'duplicate_submission_count': stats['duplicate_submission_count'],
        'module_mismatch_count': stats['module_mismatch_count'],
        'expected_date_count': stats.get('expected_date_count', 0),
        'added_count': added,
        'existing_count': existing,
        'moved_count': moved,
        'restored_count': restored,
        'date_fill_count': date_fill,
        'date_update_count': date_update,
        'skipped_shipped_count': skipped_shipped,
        'skipped_admin_removed_count': skipped_admin_removed,
        'manual_remove_count': len(manual_remove_rows),
        'manual_remove_protected_count': len(manual_protected_rows),
        'module_breakdown': breakdown,
        'warning_count': len(warnings),
        'error_count': len(errors),
    }
    file_hash = hashlib.sha256(
        _dump({'month': month, 'versions': stats['submission_versions']}).encode('utf-8')
    ).hexdigest()
    batch = ImportBatch(
        data_type='plan_forecast',
        plan_month=month,
        version=version,
        filename='单月填报生成_%s' % month,
        file_hash=file_hash,
        status='preview',
        row_count=stats['selection_count'],
        unique_count=len(items),
        total_units=round(sum(float(item.get('unit_count') or 0) for item in items), 2),
        duplicate_count=stats['duplicate_submission_count'],
        warning_count=len(warnings),
        error_count=len(errors),
        summary_json=_dump(summary),
        payload_json=_dump(items),
        created_by=user.id,
        created_by_name=user.real_name or user.username,
    )
    db.session.add(batch)
    db.session.flush()
    _store_issues(batch.id, issues)
    db.session.commit()
    result = batch.to_dict()
    result['issues'] = [dict(issue, id=None) for issue in issues[:300]]
    result['issue_total'] = len(issues)
    return result


def _takeover_manual_row(row, user, batch_id):
    """单月填报接管手工补充行，后续由填报计划管理。"""
    current_flags = set(row.flags())
    manual_origin = (
        row.source_kind == 'manual'
        or 'manual_added' in current_flags
        or '手工新增' in (row.source or '')
    )
    if not manual_origin:
        return False
    old_values = {
        'source': row.source or '',
        'source_kind': row.source_kind or '',
        'data_flags': sorted(current_flags),
    }
    flags = {flag for flag in current_flags if flag != 'manual_added'}
    flags.add('from_monthly_forecast')
    row.set_flags(flags)
    row.source = '单月填报'
    row.source_kind = 'plan'
    _audit(user, 'forecast', 'takeover_manual', row.ladder_key,
           batch_id=batch_id, old_values=old_values,
           new_values={'source': row.source, 'source_kind': row.source_kind,
                       'data_flags': row.flags()})
    return True


def commit_forecast_import(batch_id, user):
    """按单月填报同步追踪表：补齐、恢复、迁入，并移出未选中的手工补充行。"""
    if not can_import(user):
        raise PermissionError('无导入权限')
    batch = db.session.get(ImportBatch, batch_id)
    if not batch or batch.data_type != 'plan_forecast':
        raise ValueError('导入批次不存在')
    if batch.status == 'committed':
        raise ValueError('该批次已提交，不能重复提交')
    if batch.status == 'superseded':
        raise ValueError('该批次已被新版本替代')
    # 预览不再推进版本号，提交时按已生效批次重算。
    previous = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'plan_forecast',
        ImportBatch.plan_month == batch.plan_month,
        ImportBatch.status == 'committed',
    ).order_by(ImportBatch.version.desc()).first()
    if previous:
        batch.version = max(batch.version or 0, (previous.version or 0) + 1)
    items = _loads(batch.payload_json, [])
    if not items:
        raise ValueError('批次没有可提交的数据')
    summary = batch.summary()
    selected_keys = summary.get('selected_ladder_keys') or [
        item.get('ladder_key') for item in items if item.get('ladder_key')
    ]
    submitted_modules = summary.get('submitted_modules') or sorted({
        item.get('module_name') for item in items if item.get('module_name')
    })

    current_rows = {row.ladder_key: row for row in TrackingItem.query.all()}
    now = dt.datetime.now()
    added = moved = restored = skipped_existing = skipped_shipped = 0
    skipped_admin_removed = 0
    date_filled = date_updated = 0
    for item in items:
        key = item['ladder_key']
        row = current_rows.get(key)
        if row is not None:
            if row.actual_ship_date or row.source_kind == 'actual_only':
                skipped_shipped += 1
                continue
            if row.plan_status == 'active':
                if row.plan_month == batch.plan_month:
                    _takeover_manual_row(row, user, batch.id)
                    action = _apply_forecast_expected_date(row, item, user, batch.id)
                    if action == 'fill':
                        date_filled += 1
                    elif action == 'overwrite':
                        date_updated += 1
                    else:
                        skipped_existing += 1
                    continue
                # 其他月份的有效计划被本月重新选中：更新计划归属，
                # 预计日期、承诺、备注、订舱和实发信息全部保留。
                old_values = {
                    'plan_month': row.plan_month or '',
                    'plan_batch_id': row.plan_batch_id,
                    'plan_version': row.plan_version or 0,
                }
                row.plan_month = batch.plan_month
                row.plan_batch_id = batch.id
                row.plan_version = batch.version
                row.plan_removed_at = None
                row.plan_change_count = (row.plan_change_count or 0) + 1
                _takeover_manual_row(row, user, batch.id)
                _audit(user, 'forecast', 'move_month', key, batch_id=batch.id,
                       old_values=old_values,
                       new_values={
                           'plan_month': row.plan_month,
                           'plan_batch_id': row.plan_batch_id,
                           'plan_version': row.plan_version,
                       })
                action = _apply_forecast_expected_date(row, item, user, batch.id)
                if action == 'fill':
                    date_filled += 1
                elif action == 'overwrite':
                    date_updated += 1
                moved += 1
                continue
            # 已移除但未实发：恢复计划状态，日期/承诺/订舱原样保留。
            old_plan_month = row.plan_month or ''
            old_admin_removed = bool(getattr(row, 'admin_removed', False))
            flags = {
                flag for flag in row.flags()
                if not str(flag).startswith('plan_removed_')
                and not str(flag).startswith('admin_removed')
            }
            flags.add('restored_from_forecast')
            row.set_flags(flags)
            row.plan_status = 'active'
            row.plan_removed_at = None
            row.admin_removed = False
            row.admin_removed_at = None
            row.admin_removed_by = None
            row.admin_removed_by_name = ''
            row.admin_remove_reason = ''
            row.admin_removed_prev_plan_status = ''
            row.plan_month = batch.plan_month
            row.plan_batch_id = batch.id
            row.plan_version = batch.version
            _takeover_manual_row(row, user, batch.id)
            if old_plan_month != batch.plan_month:
                row.plan_change_count = (row.plan_change_count or 0) + 1
            _audit(user, 'forecast', 'restore', key, batch_id=batch.id,
                   old_values={'plan_status': 'removed', 'plan_month': old_plan_month,
                               'admin_removed': old_admin_removed},
                   new_values={'plan_status': 'active', 'module_name': row.module_name or '',
                               'plan_month': row.plan_month, 'plan_batch_id': row.plan_batch_id,
                               'plan_version': row.plan_version,
                               'admin_removed': False})
            action = _apply_forecast_expected_date(row, item, user, batch.id)
            if action == 'fill':
                date_filled += 1
            elif action == 'overwrite':
                date_updated += 1
            restored += 1
            continue

        expected_date = _parse_iso_date(item.get('expected_ship_date'))
        if expected_date is None:
            expected_date = _parse_iso_date(item.get('original_expected_ship_date'))
        row = TrackingItem(
            ladder_key=key,
            plan_month=batch.plan_month,
            plan_version=batch.version,
            plan_batch_id=batch.id,
            plan_status='active',
            contract_no=item.get('contract_no') or '',
            ladder_no=item.get('ladder_no') or key,
            module_name=item.get('module_name') or '',
            project_name=item.get('project_name') or '',
            business_region=item.get('business_region') or '',
            salesperson=item.get('salesperson') or '',
            unit_count=float(item.get('unit_count') or 1),
            amount_rmb=float(item.get('amount_rmb') or 0),
            source=item.get('source') or '单月填报',
            reporter=item.get('reporter') or '',
            business_expected_raw=expected_date.isoformat() if expected_date else '',
            schedule_finish_date=_parse_iso_date(item.get('schedule_finish_date')),
            whole_ship_date=_parse_iso_date(item.get('whole_ship_date')),
            original_expected_ship_date=expected_date,
            expected_ship_date=expected_date,
            commit_status='unplanned',
            booking_status='未订舱',
            source_kind='plan',
        )
        flags = set(item.get('data_flags') or [])
        flags.add('from_monthly_forecast')
        row.set_flags(flags)
        db.session.add(row)
        current_rows[key] = row
        _audit(user, 'forecast', 'add', key, batch_id=batch.id,
               new_values={
                   'module_name': row.module_name or '',
                   'source': '单月填报',
                   'version': (item.get('raw') or {}).get('_version'),
               })
        added += 1

    manual_remove_rows, manual_protected_rows = _forecast_manual_cleanup_candidates(
        batch.plan_month, selected_keys, submitted_modules
    )
    manual_removed = 0
    for row in manual_remove_rows:
        old_values = {
            'plan_status': row.plan_status or '',
            'plan_month': row.plan_month or '',
            'source': row.source or '',
        }
        row.plan_status = 'removed'
        row.plan_removed_at = now
        row.plan_change_count = (row.plan_change_count or 0) + 1
        _audit(user, 'forecast', 'remove_unselected_manual', row.ladder_key,
               batch_id=batch.id, old_values=old_values,
               new_values={'plan_status': 'removed', 'plan_month': row.plan_month})
        manual_removed += 1

    batch.status = 'committed'
    batch.committed_by = user.id
    batch.committed_by_name = user.real_name or user.username
    batch.committed_at = now
    _audit(user, 'import', 'commit_forecast', batch_id=batch.id,
           new_values={
               'plan_month': batch.plan_month,
               'added_count': added,
               'moved_count': moved,
               'restored_count': restored,
               'date_filled_count': date_filled,
               'date_updated_count': date_updated,
               'skipped_admin_removed': skipped_admin_removed,
               'manual_removed_count': manual_removed,
               'manual_remove_protected_count': len(manual_protected_rows),
           })
    db.session.commit()
    try:
        from ship_tracking.sync import sync_tracking_dates
        sync_result = sync_tracking_dates(
            user, source='forecast_commit', sync_payment_ratio=False
        )
    except Exception as exc:
        sync_result = {'ok': False, 'message': str(exc)}
    return {
        'batch_id': batch.id,
        'plan_month': batch.plan_month,
        'version': batch.version,
        'added_count': added,
        'moved_count': moved,
        'restored_count': restored,
        'date_filled_count': date_filled,
        'date_updated_count': date_updated,
        'skipped_existing': skipped_existing,
        'skipped_shipped': skipped_shipped,
        'skipped_admin_removed': skipped_admin_removed,
        'manual_removed_count': manual_removed,
        'manual_remove_protected_count': len(manual_protected_rows),
        'sync': sync_result,
    }


def _month_ordinal(month):
    return int(month[:4]) * 12 + int(month[5:7])


def preview_carryover(source_month, target_month, user):
    """预览“上月未发货结转到本月”，只建预览批次，不改追踪表。"""
    if not can_import(user):
        raise PermissionError('无导入权限')
    source = normalize_month(source_month)
    target = normalize_month(target_month)
    if not source or not target:
        raise ValueError('请选择源月份和目标月份')
    if _month_ordinal(target) <= _month_ordinal(source):
        raise ValueError('目标月份必须晚于源月份')

    source_rows = TrackingItem.query.filter(TrackingItem.plan_month == source).all()
    active_rows = [row for row in source_rows if row.plan_status == 'active']
    shipped_rows = [row for row in active_rows if row.actual_ship_date]
    removed_rows = [row for row in source_rows if row.plan_status != 'active']
    admin_removed_rows = [row for row in source_rows if getattr(row, 'admin_removed', False)]
    eligible_rows = [
        row for row in active_rows
        if not getattr(row, 'admin_removed', False)
        and not row.actual_ship_date and row.source_kind != 'actual_only'
    ]
    manual_skipped = sum(1 for row in eligible_rows if _is_manual_supplement(row))
    carry_rows = [row for row in eligible_rows if not _is_manual_supplement(row)]
    target_keys = {
        row.ladder_key for row in TrackingItem.query.filter(
            TrackingItem.plan_month == target
        ).all()
    }
    target_existing = [row for row in carry_rows if row.ladder_key in target_keys]
    carry_rows = [row for row in carry_rows if row.ladder_key not in target_keys]
    if not carry_rows:
        raise ValueError('没有可结转的未发货明细')

    items = [{
        'ladder_key': row.ladder_key,
        'contract_no': row.contract_no or '',
        'ladder_no': row.ladder_no or '',
        'module_name': row.module_name or '',
        'project_name': row.project_name or '',
        'unit_count': row.unit_count or 0,
        'expected_ship_date': iso(row.expected_ship_date),
    } for row in carry_rows]
    summary = {
        'source': 'carryover',
        'source_month': source,
        'plan_month': target,
        'source_active_count': len(active_rows),
        'carry_count': len(carry_rows),
        'shipped_count': len(shipped_rows),
        'removed_count': len(removed_rows),
        'admin_removed_count': len(admin_removed_rows),
        'manual_skipped_count': manual_skipped,
        'target_existing_count': len(target_existing),
    }
    version = (db.session.query(func.max(ImportBatch.version)).filter(
        ImportBatch.data_type == 'plan_carryover',
        ImportBatch.plan_month == target,
        ImportBatch.status == 'committed',
    ).scalar() or 0) + 1
    batch = ImportBatch(
        data_type='plan_carryover',
        plan_month=target,
        version=version,
        filename='结转_%s_至_%s' % (source, target),
        file_hash=hashlib.sha256(('%s->%s' % (source, target)).encode('utf-8')).hexdigest(),
        status='preview',
        row_count=len(carry_rows),
        unique_count=len(carry_rows),
        total_units=round(sum(float(row.unit_count or 0) for row in carry_rows), 2),
        summary_json=_dump(summary),
        payload_json=_dump(items),
        created_by=user.id,
        created_by_name=user.real_name or user.username,
    )
    db.session.add(batch)
    db.session.commit()
    return batch.to_dict()


def commit_carryover(batch_id, user):
    """提交结转批次。提交时重新校验，避免预览后实发/移除造成误转。"""
    if not can_import(user):
        raise PermissionError('无导入权限')
    batch = db.session.get(ImportBatch, batch_id)
    if not batch or batch.data_type != 'plan_carryover':
        raise ValueError('结转批次不存在')
    if batch.status == 'committed':
        raise ValueError('该结转批次已提交，不能重复提交')
    if batch.status == 'superseded':
        raise ValueError('该结转批次已被新版本替代')

    source = (batch.summary().get('source_month') or '').strip()
    target = batch.plan_month or ''
    if not source or not target:
        raise ValueError('结转批次缺少源月份或目标月份')
    items = _loads(batch.payload_json, [])
    if not items:
        raise ValueError('结转批次没有可提交的数据')

    keys = [item.get('ladder_key') for item in items if item.get('ladder_key')]
    current_rows = {}
    # SQLite 的 IN 参数有上限（默认 999），按月整批结转很容易超过，分批查。
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        for row in TrackingItem.query.filter(TrackingItem.ladder_key.in_(chunk)).all():
            current_rows[row.ladder_key] = row
    carried = skipped_shipped = skipped_removed = skipped_missing = skipped_existing = 0
    skipped_admin_removed = skipped_manual = 0
    for item in items:
        key = item.get('ladder_key') or ''
        if not key:
            continue
        row = current_rows.get(key)
        if row is None:
            skipped_missing += 1
            continue
        if row.plan_month == target:
            skipped_existing += 1
            continue
        if row.plan_month != source:
            skipped_missing += 1
            continue
        if getattr(row, 'admin_removed', False):
            skipped_admin_removed += 1
            continue
        if _is_manual_supplement(row):
            skipped_manual += 1
            continue
        if row.actual_ship_date or row.source_kind == 'actual_only':
            skipped_shipped += 1
            continue
        if row.plan_status != 'active':
            skipped_removed += 1
            continue

        old_values = {'plan_month': row.plan_month or '', 'plan_batch_id': row.plan_batch_id,
                      'plan_version': row.plan_version or 0}
        row.plan_month = target
        row.plan_batch_id = batch.id
        row.plan_version = batch.version
        row.plan_change_count = (row.plan_change_count or 0) + 1
        flags = set(row.flags())
        flags.add('carried_over')
        row.set_flags(flags)
        _audit(user, 'forecast', 'carry_over', key, batch_id=batch.id,
               old_values=old_values,
               new_values={'plan_month': row.plan_month, 'plan_batch_id': row.plan_batch_id,
                           'plan_version': row.plan_version})
        carried += 1

    batch.status = 'committed'
    batch.committed_by = user.id
    batch.committed_by_name = user.real_name or user.username
    batch.committed_at = dt.datetime.now()
    _audit(user, 'import', 'commit_carryover', batch_id=batch.id,
           new_values={'source_month': source, 'plan_month': target,
                       'carried_count': carried, 'skipped_shipped': skipped_shipped,
                       'skipped_removed': skipped_removed, 'skipped_missing': skipped_missing,
                       'skipped_existing': skipped_existing,
                       'skipped_admin_removed': skipped_admin_removed,
                       'skipped_manual': skipped_manual})
    db.session.commit()
    return {
        'batch_id': batch.id,
        'source_month': source,
        'target_month': target,
        'carried_count': carried,
        'skipped_shipped': skipped_shipped,
        'skipped_removed': skipped_removed,
        'skipped_missing': skipped_missing,
        'skipped_existing': skipped_existing,
        'skipped_admin_removed': skipped_admin_removed,
        'skipped_manual': skipped_manual,
    }


SHIPPING_CONTRACT_RE = re.compile(r'(?:DHT|DYT)[A-Z0-9-]+', re.IGNORECASE)
SHIPPING_LADDER_RE = re.compile(r'\d+\s*#?\s*(?:[-~～至]\s*\d+\s*#?)?')


def _shipping_contracts(value):
    text = str(value or '').replace('\u3000', ' ')
    result = []
    for token in SHIPPING_CONTRACT_RE.findall(text.upper()):
        token = canonical_ladder(token)
        if token and token not in result:
            result.append(token)
    return result


def _shipping_chunks(value):
    text = str(value or '').replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace('\u3000', ' ')
    lines = [normalize_text(line) for line in text.split('\n') if normalize_text(line)]
    if len(lines) > 1:
        return lines
    if not text.strip():
        return []
    # 合同号与梯号可能挤在同一行，用两个及以上空格分隔多组值。
    parts = [normalize_text(part) for part in re.split(r'\s{2,}', text.strip()) if normalize_text(part)]
    return parts or [normalize_text(text)]


def _shipping_chunk_expression(value):
    text = normalize_text(value).replace('＃', '#').replace('－', '-')
    tokens = []
    for match in SHIPPING_LADDER_RE.findall(text):
        token = normalize_text(match)
        if token and token not in tokens:
            tokens.append(token)
    return ','.join(tokens)


def _expand_shipping_ladders(contract_no, chunk):
    result = []
    contract_key = canonical_ladder(contract_no)
    for token in _shipping_chunk_expression(chunk).split(','):
        if not token:
            continue
        for ladder in expand_ladder_ranges(token, contract_no=contract_no):
            key = canonical_ladder(ladder)
            # D 列常只写 1# / 436#，需补上 C 列合同号，才能命中计划梯号。
            if contract_key and '/' not in key:
                key = '%s/%s' % (contract_key, key)
            if key and key not in result:
                result.append(key)
    return result


def _shipping_schedule_text(value):
    text = normalize_text(value).lstrip(chr(39)).strip()
    if not text:
        return ''
    if re.fullmatch(r'\d{1,2}[./]\d{1,2}', text):
        return text
    parsed = parse_excel_date(value)
    return parsed.isoformat() if parsed else text


def parse_shipping_file(path):
    rows = []
    issues = []
    keys = set()
    etd_count = 0
    railroad_count = 0
    blank_schedule_count = 0
    for row_number, row in read_sheet_rows(path, min_row=2):
        contract_text = _pick(row, 'C')
        ladder_text = _pick(row, 'D')
        etd_text = _shipping_schedule_text(row.get('S'))
        remark = _pick(row, 'T')
        if not any([contract_text, ladder_text, etd_text, remark]):
            continue
        contracts = _shipping_contracts(contract_text)
        chunks = _shipping_chunks(row.get('D'))
        if not contracts:
            issues.append(_issue(row_number, 'warning', 'shipping_missing_contract',
                                 '船期行缺少可识别的合同号，未参与匹配', row))
            continue
        if not chunks:
            issues.append(_issue(row_number, 'warning', 'shipping_missing_ladder',
                                 '船期行缺少梯号，未参与匹配', row))
            continue
        pairs = []
        if len(contracts) == 1:
            pairs = [(contracts[0], ' '.join(chunks))]
        elif len(chunks) <= 1:
            for contract_no in contracts:
                pairs.append((contract_no, chunks[0]))
        else:
            for index, contract_no in enumerate(contracts):
                if index >= len(chunks):
                    issues.append(_issue(
                        row_number, 'warning', 'shipping_contract_ladder_mismatch',
                        '合同号「%s」没有对应的梯号段，未参与匹配' % contract_no, row,
                    ))
                    continue
                pairs.append((contract_no, chunks[index]))
            for index in range(len(contracts), len(chunks)):
                issues.append(_issue(
                    row_number, 'warning', 'shipping_contract_ladder_mismatch',
                    '梯号段「%s」没有对应的合同号，未参与匹配' % chunks[index], row,
                ))
        ladders = []
        ladder_contracts = {}
        for contract_no, chunk in pairs:
            for ladder in _expand_shipping_ladders(contract_no, chunk):
                if ladder not in ladder_contracts:
                    ladder_contracts[ladder] = contract_no
                    ladders.append(ladder)
        if not ladders:
            issues.append(_issue(row_number, 'warning', 'shipping_unparsed_ladder',
                                 '船期行梯号无法展开，未参与匹配', row))
            continue
        if etd_text:
            schedule = etd_text
            etd_count += len(ladders)
        elif remark == '铁路班列':
            schedule = '铁路班列'
            railroad_count += len(ladders)
        else:
            schedule = ''
            blank_schedule_count += len(ladders)
            issues.append(_issue(row_number, 'info', 'shipping_schedule_blank',
                                 '船期和铁路班列均为空，本次不更新船期', row))
        for ladder in ladders:
            keys.add(ladder)
            rows.append({
                'row_number': row_number,
                'ladder_key': ladder,
                'contract_no': ladder_contracts.get(ladder, ''),
                'ladder_raw': ladder_text,
                'shipping_schedule': schedule,
                'etd': etd_text,
                'remark': remark,
            })
    summary = {
        'row_count': len(rows),
        'unique_ladder_count': len(keys),
        'etd_count': etd_count,
        'railroad_count': railroad_count,
        'blank_schedule_count': blank_schedule_count,
        'warning_count': sum(1 for issue in issues if issue.get('severity') == 'warning'),
    }
    return rows, issues, summary


def _shipping_aggregates(rows):
    result = {}
    conflicts = []
    for row in rows:
        key = canonical_ladder(row.get('ladder_key'))
        schedule = normalize_text(row.get('shipping_schedule'))
        if not key or not schedule:
            continue
        if key in result and result[key] != schedule:
            conflicts.append({'ladder_key': key, 'old': result[key], 'new': schedule})
        result[key] = schedule
    return result, conflicts


def preview_shipping_import(path, filename, user):
    if not can_import(user):
        raise PermissionError('无导入权限')
    rows, issues, parsed_summary = parse_shipping_file(path)
    if not rows:
        raise ValueError('未读取到船期数据，请确认 C 列合同号、D 列梯号是否存在')
    aggregates, conflicts = _shipping_aggregates(rows)
    for conflict in conflicts:
        issues.append({
            'row_number': None,
            'severity': 'warning',
            'code': 'shipping_schedule_conflict',
            'message': '梯号「%s」在同一文件中有多个船期，已按后出现值「%s」处理' %
                       (conflict['ladder_key'], conflict['new']),
            'raw': conflict,
        })
    tracking = {
        row.ladder_key: row for row in TrackingItem.query.filter(
            TrackingItem.admin_removed.is_(False)
        ).all()
    }
    matched = []
    unmatched = []
    filled = 0
    overwritten = 0
    unchanged = 0
    for key, schedule in aggregates.items():
        row = tracking.get(key)
        if row is None:
            unmatched.append(key)
            continue
        matched.append(key)
        current = normalize_text(getattr(row, 'shipping_schedule', ''))
        if current == schedule:
            unchanged += 1
        elif current:
            overwritten += 1
        else:
            filled += 1
    for key in unmatched[:200]:
        issues.append({
            'row_number': None,
            'severity': 'warning',
            'code': 'shipping_unmatched_ladder',
            'message': '梯号「%s」不在当前发货明细中，未参与匹配' % key,
            'raw': {},
        })
    file_hash = file_sha256(path)
    duplicate_import = ImportBatch.query.filter_by(
        data_type='shipping', file_hash=file_hash, status='committed'
    ).order_by(ImportBatch.id.desc()).first()
    version = (db.session.query(func.max(ImportBatch.version)).filter(
        ImportBatch.data_type == 'shipping',
        ImportBatch.status == 'committed',
    ).scalar() or 0) + 1
    summary = dict(parsed_summary)
    summary.update({
        'matched_plan_count': len(matched),
        'unmatched_plan_count': len(unmatched),
        'fill_count': filled,
        'overwrite_count': overwritten,
        'unchanged_count': unchanged,
        'conflict_count': len(conflicts),
        'unmatched_sample': unmatched[:80],
        'matched_sample': matched[:80],
        'duplicate_import_batch_id': duplicate_import.id if duplicate_import else None,
        'duplicate_import': bool(duplicate_import),
    })
    summary['warning_count'] = sum(1 for issue in issues if issue.get('severity') == 'warning')
    batch = ImportBatch(
        data_type='shipping',
        plan_month=default_month(),
        version=version,
        filename=os.path.basename(filename),
        file_hash=file_hash,
        status='preview',
        row_count=parsed_summary['row_count'],
        unique_count=parsed_summary['unique_ladder_count'],
        duplicate_count=len(conflicts),
        warning_count=summary['warning_count'],
        error_count=0,
        summary_json=_dump(summary),
        payload_json=_dump(rows),
        created_by=user.id,
        created_by_name=user.real_name or user.username,
    )
    db.session.add(batch)
    db.session.flush()
    _store_issues(batch.id, issues)
    db.session.commit()
    result = batch.to_dict()
    result['issues'] = [dict(issue, id=None) for issue in issues[:300]]
    result['issue_total'] = len(issues)
    return result


def commit_shipping_import(batch_id, user, force=False):
    if not can_import(user):
        raise PermissionError('无导入权限')
    batch = db.session.get(ImportBatch, batch_id)
    if not batch or batch.data_type != 'shipping':
        raise ValueError('导入批次不存在')
    if batch.status == 'committed':
        raise ValueError('该批次已提交，不能重复提交')
    if batch.status == 'superseded':
        raise ValueError('该批次已被新版本替代')
    duplicate = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'shipping',
        ImportBatch.file_hash == batch.file_hash,
        ImportBatch.status == 'committed',
    ).first()
    if duplicate and not force:
        raise ValueError('相同船期文件已导入过，如确认重新导入，请勾选强制执行')
    previous = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'shipping',
        ImportBatch.status == 'committed',
    ).order_by(ImportBatch.version.desc()).first()
    if previous:
        batch.version = max(batch.version or 0, (previous.version or 0) + 1)
    rows = _loads(batch.payload_json, [])
    aggregates, conflicts = _shipping_aggregates(rows)
    if not aggregates:
        raise ValueError('批次没有可更新的非空船期')
    tracking = {
        row.ladder_key: row for row in TrackingItem.query.all()
    }
    updated = 0
    unchanged = 0
    skipped_not_found = 0
    skipped_admin_removed = 0
    for key, schedule in aggregates.items():
        row = tracking.get(key)
        if row is None:
            skipped_not_found += 1
            continue
        if getattr(row, 'admin_removed', False):
            skipped_admin_removed += 1
            continue
        current = normalize_text(getattr(row, 'shipping_schedule', ''))
        if current == schedule:
            unchanged += 1
            continue
        row.shipping_schedule = schedule
        updated += 1
        _audit(user, 'shipping', 'update_schedule', key, batch_id=batch.id,
               old_values={'shipping_schedule': current},
               new_values={'shipping_schedule': schedule})
    if previous:
        previous.status = 'superseded'
    batch.status = 'committed'
    batch.committed_by = user.id
    batch.committed_by_name = user.real_name or user.username
    batch.committed_at = dt.datetime.now()
    _audit(user, 'import', 'commit_shipping', batch_id=batch.id,
           new_values={'matched_plan_count': len(aggregates) - skipped_not_found - skipped_admin_removed,
                       'updated_count': updated,
                       'conflict_count': len(conflicts), 'row_count': len(rows)})
    db.session.commit()
    return {
        'batch_id': batch.id,
        'row_count': len(rows),
        'unique_count': batch.unique_count,
        'matched_plan_count': len(aggregates) - skipped_not_found - skipped_admin_removed,
        'updated_count': updated,
        'unchanged_count': unchanged,
        'skipped_not_found': skipped_not_found,
        'skipped_admin_removed': skipped_admin_removed,
        'conflict_count': len(conflicts),
    }


def parse_booking_file(path):
    rows = []
    issues = []
    for row_number, row in read_sheet_rows(path, min_row=3):
        audit_status = _pick(row, 'C')
        full_ladder = _pick(row, 'AG')
        ladder_raw = _pick(row, 'K')
        document_no = _pick(row, 'B')
        application_date = parse_excel_date(_pick(row, 'H'))
        contract_no = _pick(row, 'AE')
        if not any([audit_status, full_ladder, document_no]):
            continue
        if not full_ladder:
            issues.append(_issue(row_number, 'warning', 'blank_booking_ladder',
                                 '订舱行没有 AG 列完整梯号，未参与匹配', row))
            continue
        ladder_key = canonical_ladder(full_ladder)
        rows.append({
            'ladder_key': ladder_key,
            'document_no': document_no,
            'audit_status': audit_status,
            'current_node': _pick(row, 'D'),
            'application_date': application_date,
            'contract_no': contract_no,
            'ladder_raw': ladder_raw,
            'full_ladder_no': full_ladder,
            'elevator_type': _pick(row, 'AH'),
            'price_term': _pick(row, 'AI'),
            'raw': {letter: _pick(row, letter) for letter in (
                'B', 'C', 'D', 'H', 'K', 'AE', 'AG', 'AH', 'AI'
            )},
        })
    statuses = Counter(item['audit_status'] or '未填写' for item in rows)
    groups = defaultdict(list)
    for item in rows:
        groups[item['ladder_key']].append(item)
    for key, group in groups.items():
        unique_statuses = set(item['audit_status'] for item in group)
        if len(group) > 1 or len(unique_statuses) > 1:
            issues.append({
                'row_number': None,
                'severity': 'info',
                'code': 'multiple_booking_rows',
                'message': '梯号「%s」有 %d 条订舱记录，状态：%s' %
                           (key, len(group), ' / '.join(sorted(unique_statuses))),
                'raw': {},
            })
    summary = {
        'row_count': len(rows),
        'unique_ladder_count': len(groups),
        'blank_ladder_count': sum(1 for issue in issues if issue.get('code') == 'blank_booking_ladder'),
        'status_counts': dict(statuses),
        'multiple_ladder_count': sum(1 for group in groups.values() if len(group) > 1),
    }
    return rows, issues, summary


def _booking_aggregates(rows):
    groups = defaultdict(list)
    for row in rows:
        normalized = dict(row)
        normalized['application_date'] = parse_excel_date(row.get('application_date'))
        groups[normalized['ladder_key']].append(normalized)
    result = {}
    for key, group in groups.items():
        non_void = [row for row in group if row.get('audit_status') != '已作废']
        completed = [row for row in non_void if row.get('audit_status') == '已完成']
        if completed:
            chosen = sorted(
                completed,
                key=lambda row: (row.get('application_date') or dt.date.min, row.get('document_no') or ''),
                reverse=True,
            )[0]
            status = '已订舱'
            audit = '已完成'
        elif non_void:
            chosen = sorted(
                non_void,
                key=lambda row: (row.get('application_date') or dt.date.min, row.get('document_no') or ''),
                reverse=True,
            )[0]
            status = '已订舱'
            audit = chosen.get('audit_status') or '审批中'
        else:
            chosen = sorted(
                group,
                key=lambda row: (row.get('application_date') or dt.date.min, row.get('document_no') or ''),
                reverse=True,
            )[0]
            status = '未订舱'
            audit = '已作废'
        dates = [row.get('application_date') for row in non_void if row.get('application_date')]
        result[key] = {
            'booking_status': status,
            'booking_audit_status': audit,
            'booking_record_count': len(group),
            'booking_last_date': max(dates) if dates else None,
            'chosen': chosen,
        }
    return result


def preview_booking_import(path, filename, user):
    if not can_import(user):
        raise PermissionError('无导入权限')
    rows, issues, parsed_summary = parse_booking_file(path)
    if not rows:
        raise ValueError('未读取到订舱数据，请确认 AG 列存在完整梯号')
    aggregates = _booking_aggregates(rows)
    tracking = {
        row.ladder_key: row for row in TrackingItem.query.filter(
            TrackingItem.admin_removed.is_(False)
        ).all()
    }
    matched = [key for key in aggregates if key in tracking]
    unmatched = [key for key in aggregates if key not in tracking]
    current_booked = sum(1 for row in tracking.values() if row.booking_status == '已订舱')
    # 提交时未出现在报表中的追踪行会统一重置为未订舱，预览先把范围和样本说清楚。
    reset_keys = sorted(key for key in tracking if key not in aggregates)
    summary = dict(parsed_summary)
    summary.update({
        'matched_plan_count': len(matched),
        'unmatched_plan_count': len(unmatched),
        'current_booked_count': current_booked,
        'preview_booked_count': sum(1 for value in aggregates.values() if value['booking_status'] == '已订舱'),
        'unmatched_sample': unmatched[:80],
        'matched_sample': matched[:80],
        'reset_count': len(reset_keys),
        'reset_sample': reset_keys[:80],
    })
    file_hash = file_sha256(path)
    version = (db.session.query(func.max(ImportBatch.version)).filter(
        ImportBatch.data_type == 'booking',
        ImportBatch.status == 'committed',
    ).scalar() or 0) + 1
    batch = ImportBatch(
        data_type='booking',
        plan_month=default_month(),
        version=version,
        filename=os.path.basename(filename),
        file_hash=file_hash,
        status='preview',
        row_count=len(rows),
        unique_count=len(aggregates),
        duplicate_count=parsed_summary.get('multiple_ladder_count', 0),
        warning_count=sum(1 for issue in issues if issue.get('severity') == 'warning'),
        error_count=0,
        summary_json=_dump(summary),
        payload_json=_dump(rows),
        created_by=user.id,
        created_by_name=user.real_name or user.username,
    )
    db.session.add(batch)
    db.session.flush()
    _store_issues(batch.id, issues)
    db.session.commit()
    result = batch.to_dict()
    result['issues'] = [dict(issue, id=None) for issue in issues[:300]]
    result['issue_total'] = len(issues)
    return result


def commit_booking_import(batch_id, user, force=False):
    if not can_import(user):
        raise PermissionError('无导入权限')
    batch = db.session.get(ImportBatch, batch_id)
    if not batch or batch.data_type != 'booking':
        raise ValueError('导入批次不存在')
    if batch.status == 'committed':
        raise ValueError('该批次已提交，不能重复提交')
    duplicate = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'booking',
        ImportBatch.file_hash == batch.file_hash,
        ImportBatch.status == 'committed',
    ).first()
    if duplicate and not force:
        raise ValueError('相同订舱文件已导入过，如确认重新导入，请勾选强制执行')
    # 预览不再推进版本号，提交时按已生效批次重算，保证版本单调递增。
    previous = ImportBatch.query.filter(
        ImportBatch.id != batch.id,
        ImportBatch.data_type == 'booking',
        ImportBatch.status == 'committed',
    ).order_by(ImportBatch.version.desc()).first()
    if previous:
        batch.version = max(batch.version or 0, (previous.version or 0) + 1)
    rows = _loads(batch.payload_json, [])
    if not rows:
        raise ValueError('批次没有可提交的数据')
    aggregates = _booking_aggregates(rows)
    BookingRecord.query.filter_by(is_current=True).update({'is_current': False})
    for item in rows:
        db.session.add(BookingRecord(
            batch_id=batch.id,
            ladder_key=item.get('ladder_key') or '',
            document_no=item.get('document_no') or '',
            audit_status=item.get('audit_status') or '',
            current_node=item.get('current_node') or '',
            application_date=_parse_iso_date(item.get('application_date')),
            contract_no=item.get('contract_no') or '',
            ladder_raw=item.get('ladder_raw') or '',
            full_ladder_no=item.get('full_ladder_no') or '',
            elevator_type=item.get('elevator_type') or '',
            price_term=item.get('price_term') or '',
            is_current=True,
            raw_json=_dump(item.get('raw') or {}),
        ))
    matched = 0
    reset_count = 0
    for row in TrackingItem.query.filter(TrackingItem.admin_removed.is_(False)).all():
        aggregate = aggregates.get(row.ladder_key)
        if aggregate:
            row.booking_status = aggregate['booking_status']
            row.booking_audit_status = aggregate['booking_audit_status']
            row.booking_record_count = aggregate['booking_record_count']
            row.booking_last_date = aggregate['booking_last_date']
            matched += 1
        else:
            reset_count += 1
            row.booking_status = '未订舱'
            row.booking_audit_status = ''
            row.booking_record_count = 0
            row.booking_last_date = None
    batch.status = 'committed'
    batch.committed_by = user.id
    batch.committed_by_name = user.real_name or user.username
    batch.committed_at = dt.datetime.now()
    _audit(user, 'import', 'commit_booking', batch_id=batch.id,
           new_values={'matched_plan_count': matched, 'row_count': len(rows)})
    db.session.commit()
    return {
        'batch_id': batch.id,
        'row_count': len(rows),
        'unique_count': batch.unique_count,
        'matched_plan_count': matched,
        'reset_count': reset_count,
    }


def delete_import_batch(batch_id, user):
    """删除未提交的预览批次；已生效/已替代的批次必须保留留痕。"""
    if not can_import(user):
        raise PermissionError('无导入权限')
    batch = db.session.get(ImportBatch, batch_id)
    if not batch:
        raise ValueError('导入批次不存在')
    if batch.status != 'preview':
        raise ValueError('只有预览状态的批次可以删除')
    ImportIssue.query.filter_by(batch_id=batch.id).delete(synchronize_session=False)
    _audit(user, 'import', 'delete_preview_batch', batch_id=batch.id,
           reason='清理预览批次',
           old_values={'filename': batch.filename, 'data_type': batch.data_type,
                       'plan_month': batch.plan_month, 'version': batch.version})
    db.session.delete(batch)
    db.session.commit()
    return {'deleted': batch_id}


def cleanup_preview_batches(user, data_type=''):
    """一键清理预览批次，返回删除条数。"""
    if not can_import(user):
        raise PermissionError('无导入权限')
    query = ImportBatch.query.filter(ImportBatch.status == 'preview')
    if data_type:
        query = query.filter(ImportBatch.data_type == data_type)
    batches = query.all()
    ids = [batch.id for batch in batches]
    if ids:
        ImportIssue.query.filter(ImportIssue.batch_id.in_(ids)).delete(synchronize_session=False)
        _audit(user, 'import', 'cleanup_preview_batches',
               reason='批量清理预览批次',
               new_values={'deleted': len(ids), 'batch_ids': ids[:100]})
        ImportBatch.query.filter(ImportBatch.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()
    return {'deleted': len(ids)}
