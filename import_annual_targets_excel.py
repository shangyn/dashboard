#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从八大区指标 Excel 一次性导入 cc_annual_target。

默认 dry-run；只有传 --apply 才写库。写库前自动生成 SQLite 一致性备份，
并在一个事务内替换指定年份指标、更新 cc_module_master.category。

用法：
  python -X utf8 import_annual_targets_excel.py
  python -X utf8 import_annual_targets_excel.py --file 数据源/2026.12.21八大区指标.xlsx --apply
  python -X utf8 import_annual_targets_excel.py --db backend/instance/system.db --apply
"""
import argparse
import datetime
import glob
import math
import os
import sqlite3
import sys
from pathlib import Path

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(ROOT_DIR, 'backend')
DEFAULT_DB = os.path.join(BACKEND_DIR, 'instance', 'system.db')


def _latest_indicator_xlsx():
    matches = sorted(glob.glob(os.path.join(ROOT_DIR, '数据源', '*八大区指标.xlsx')))
    if matches:
        return matches[-1]
    return os.path.join(ROOT_DIR, '数据源', '八大区指标.xlsx')


DEFAULT_XLSX = _latest_indicator_xlsx()

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass

METRIC_COLUMNS = (
    ('签订台数指标', 'sign_units'),
    ('签订额指标', 'sign_amount'),
    ('排产台数指标', 'schedule_units'),
    ('排产额指标', 'schedule_amount'),
    ('发货台数指标', 'ship_units'),
    ('发货额指标', 'ship_amount'),
    ('回款指标', 'payment_amount'),
)
REQUIRED_HEADERS = ('模块', '大区', '模块级别') + tuple(name for name, _key in METRIC_COLUMNS)
CATEGORY_VALUES = {'', 'A', 'B', 'C', 'D'}


def parse_sqlite_target(value):
    text = (value or '').strip()
    if not text:
        return ''
    if text.startswith('sqlite:///'):
        text = text[len('sqlite:///'):].split('?', 1)[0]
    elif text.startswith('sqlite:'):
        raise SystemExit('仅支持文件型 SQLite 数据库: %s' % value)
    return os.path.abspath(text)


def resolve_db_path(raw_db):
    if raw_db:
        return parse_sqlite_target(raw_db)
    try:
        from config import Config
        uri = Config.SQLALCHEMY_DATABASE_URI
    except Exception:
        uri = os.environ.get('DATABASE_URL', 'sqlite:///' + DEFAULT_DB)
    return parse_sqlite_target(uri)


def clean_text(value):
    if value is None:
        return ''
    return str(value).strip()


def normalize_region_value(value):
    from dashboards.contract_completion.constants import (
        EIGHT_REGION_ORDER,
        REGION_DISPLAY,
        REGION_ORDER,
    )
    text = clean_text(value)
    if text in REGION_DISPLAY:
        text = REGION_DISPLAY[text]
    if text in EIGHT_REGION_ORDER or text in REGION_ORDER:
        return text
    return ''


def parse_number(value, module, metric_name, row_index):
    if value is None or clean_text(value) == '':
        return 0.0
    text = clean_text(value).replace(',', '').replace('，', '')
    if text in ('-', '--', '—', '/', '无'):
        return 0.0
    try:
        number = float(text)
    except (TypeError, ValueError):
        raise SystemExit('模块 %s（第 %d 行）的「%s」不是数字: %r' % (module, row_index, metric_name, value))
    if not math.isfinite(number):
        raise SystemExit('模块 %s（第 %d 行）的「%s」不是有限数字: %r' % (module, row_index, metric_name, value))
    return number


def read_excel_modules(xlsx_path):
    try:
        import openpyxl
    except ImportError as exc:
        raise SystemExit('缺少 openpyxl 依赖: %s' % exc)
    if not os.path.isfile(xlsx_path):
        raise SystemExit('指标文件不存在: %s' % xlsx_path)

    workbook = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        sheet_name = 'Sheet1' if 'Sheet1' in workbook.sheetnames else workbook.sheetnames[0]
        worksheet = workbook[sheet_name]
        rows = list(worksheet.iter_rows(values_only=True))
    finally:
        workbook.close()

    header_index = None
    header = None
    for index, row in enumerate(rows[:10]):
        cells = [clean_text(cell) for cell in row]
        if all(name in cells for name in REQUIRED_HEADERS):
            header_index = index
            header = cells
            break
    if header is None:
        raise SystemExit('未找到指标表头，需要包含: %s' % '、'.join(REQUIRED_HEADERS))

    columns = {name: header.index(name) for name in REQUIRED_HEADERS}
    modules = []
    seen = set()
    for row_index, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        module = clean_text(row[columns['模块']] if columns['模块'] < len(row) else '')
        if not module or module in ('合计', '总计', '小计'):
            continue
        if module in seen:
            raise SystemExit('指标表存在重复模块: %s（第 %d 行）' % (module, row_index))
        seen.add(module)

        raw_region = clean_text(row[columns['大区']] if columns['大区'] < len(row) else '')
        region = normalize_region_value(raw_region)
        if not region:
            raise SystemExit('模块 %s（第 %d 行）大区为空或不在八大区/两大区范围内: %r' % (module, row_index, raw_region))

        category = clean_text(row[columns['模块级别']] if columns['模块级别'] < len(row) else '').upper()
        if category in ('0', '0.0', '#N/A', '-', '--', '—', '/', '无'):
            category = ''
        if category not in CATEGORY_VALUES:
            raise SystemExit('模块 %s（第 %d 行）模块级别无效: %r' % (module, row_index, category))

        metrics = {}
        for metric_name, metric_key in METRIC_COLUMNS:
            raw_value = row[columns[metric_name]] if columns[metric_name] < len(row) else None
            metrics[metric_key] = parse_number(raw_value, module, metric_name, row_index)

        modules.append({
            'module_name': module,
            'region': region,
            'category': category,
            'metrics': metrics,
            'row_index': row_index,
        })

    if not modules:
        raise SystemExit('指标表没有有效模块行')
    return modules


def build_target_rows(year, modules):
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
    rows = []
    for item in modules:
        for _column_name, metric_key in METRIC_COLUMNS:
            rows.append((
                year, item['region'], item['module_name'], metric_key,
                float(item['metrics'][metric_key] or 0), now,
            ))

    regions = []
    for item in modules:
        if item['region'] not in regions:
            regions.append(item['region'])
    for region in regions:
        for _column_name, metric_key in METRIC_COLUMNS:
            total = sum(
                float(item['metrics'][metric_key] or 0)
                for item in modules if item['region'] == region
            )
            rows.append((year, region, '', metric_key, round(total, 2), now))
    return rows, regions


def connect_readonly(db_path):
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.execute('PRAGMA busy_timeout = 15000')
    return conn


def connect_readwrite(db_path):
    conn = sqlite3.connect(db_path, timeout=15)
    conn.execute('PRAGMA busy_timeout = 15000')
    return conn


def table_exists(conn, table_name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def load_active_modules(conn):
    if not table_exists(conn, 'cc_module_master'):
        raise SystemExit('数据库缺少表: cc_module_master')
    rows = conn.execute(
        'SELECT module_name, region, category FROM cc_module_master '
        'WHERE is_active = 1 ORDER BY sort_order, id'
    ).fetchall()
    result = []
    for module_name, region, category in rows:
        module = clean_text(module_name)
        if not module:
            continue
        result.append({
            'module_name': module,
            'region': normalize_region_value(region),
            'category': clean_text(category).upper(),
        })
    return result


def compare_modules(excel_modules, active_modules):
    expected = {(item['region'], item['module_name']) for item in excel_modules}
    actual = {(item['region'], item['module_name']) for item in active_modules}
    return sorted(expected - actual), sorted(actual - expected)


def create_backup(db_path, year):
    backup_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'backups')
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    base_name = os.path.basename(db_path)
    backup_path = os.path.join(
        backup_dir,
        '%s.bak-annual-excel-%s' % (base_name, stamp),
    )
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = os.path.join(
            backup_dir,
            '%s.bak-annual-excel-%s-%d' % (base_name, stamp, suffix),
        )
        suffix += 1

    source = connect_readwrite(db_path)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()

    check = connect_readonly(backup_path)
    try:
        integrity = check.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError('备份完整性校验失败: %s' % integrity)
        if not table_exists(check, 'cc_annual_target'):
            raise RuntimeError('备份中缺少 cc_annual_target 表')
        backup_rows = check.execute(
            'SELECT COUNT(*) FROM cc_annual_target WHERE target_year = ?',
            (year,),
        ).fetchone()[0]
    finally:
        check.close()
    return backup_path, backup_rows


def verify_import(conn, year, modules, rows, update_category):
    total = conn.execute(
        'SELECT COUNT(*) FROM cc_annual_target WHERE target_year = ?',
        (year,),
    ).fetchone()[0]
    if total != len(rows):
        raise RuntimeError('总行数校验失败: expected=%d actual=%d' % (len(rows), total))

    bad_modules = conn.execute(
        "SELECT region, module_name, COUNT(*) FROM cc_annual_target "
        "WHERE target_year = ? AND module_name <> '' "
        "GROUP BY region, module_name HAVING COUNT(*) <> 7",
        (year,),
    ).fetchall()
    if bad_modules:
        raise RuntimeError('存在指标数不为 7 的模块: %s' % bad_modules)

    expected_totals = {}
    for item in modules:
        for _column_name, metric_key in METRIC_COLUMNS:
            key = (item['region'], metric_key)
            expected_totals[key] = expected_totals.get(key, 0.0) + float(item['metrics'][metric_key] or 0)
    actual_totals = {
        (region, metric_key): value
        for region, metric_key, value in conn.execute(
            "SELECT region, metric_key, ROUND(SUM(target_value), 2) FROM cc_annual_target "
            "WHERE target_year = ? AND module_name = '' GROUP BY region, metric_key",
            (year,),
        ).fetchall()
    }
    for key, expected_value in expected_totals.items():
        actual_value = float(actual_totals.get(key, 0) or 0)
        if abs(actual_value - round(expected_value, 2)) > 0.01:
            raise RuntimeError(
                '大区汇总校验失败 %s/%s: expected=%.2f actual=%.2f'
                % (key[0], key[1], expected_value, actual_value)
            )

    if update_category:
        actual_categories = {
            clean_text(module): clean_text(category).upper()
            for module, category in conn.execute(
                'SELECT module_name, category FROM cc_module_master WHERE is_active = 1'
            ).fetchall()
        }
        for item in modules:
            if actual_categories.get(item['module_name'], '') != item['category']:
                raise RuntimeError(
                    '模块级别校验失败: %s expected=%r actual=%r'
                    % (item['module_name'], item['category'], actual_categories.get(item['module_name']))
                )


def apply_import(db_path, year, modules, rows, update_category):
    backup_path, backup_rows = create_backup(db_path, year)
    print('备份完成:', backup_path)
    print('备份中本年指标行数:', backup_rows)

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
    conn = connect_readwrite(db_path)
    try:
        has_updated_at = any(
            row[1] == 'updated_at'
            for row in conn.execute('PRAGMA table_info(cc_module_master)').fetchall()
        )
        conn.isolation_level = None
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('DELETE FROM cc_annual_target WHERE target_year = ?', (year,))
            conn.executemany(
                'INSERT INTO cc_annual_target '
                '(target_year, region, module_name, metric_key, target_value, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                rows,
            )
            if update_category:
                for item in modules:
                    if has_updated_at:
                        conn.execute(
                            'UPDATE cc_module_master SET category = ?, updated_at = ? '
                            'WHERE module_name = ? AND is_active = 1',
                            (item['category'], now, item['module_name']),
                        )
                    else:
                        conn.execute(
                            'UPDATE cc_module_master SET category = ? '
                            'WHERE module_name = ? AND is_active = 1',
                            (item['category'], item['module_name']),
                        )
            verify_import(conn, year, modules, rows, update_category)
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description='从八大区指标 Excel 导入 cc_annual_target')
    parser.add_argument('--file', default=DEFAULT_XLSX, help='指标 Excel 路径')
    parser.add_argument('--db', default='', help='SQLite 文件路径或 sqlite:/// URL')
    parser.add_argument('--year', type=int, default=datetime.date.today().year, help='目标年份，默认当前年份')
    parser.add_argument('--apply', action='store_true', help='确认写库，默认只预览')
    parser.add_argument('--skip-category', action='store_true', help='只导入指标，不更新模块级别')
    parser.add_argument('--allow-extra-modules', action='store_true', help='允许正式库存在指标表之外的活跃模块')
    args = parser.parse_args()

    db_path = resolve_db_path(args.db)
    if not db_path:
        raise SystemExit('无法解析 SQLite 数据库路径')
    if not os.path.isfile(db_path):
        raise SystemExit('数据库不存在: %s' % db_path)

    xlsx_path = os.path.abspath(args.file)
    modules = read_excel_modules(xlsx_path)
    rows, regions = build_target_rows(args.year, modules)
    expected_total = len(modules) * len(METRIC_COLUMNS) + len(regions) * len(METRIC_COLUMNS)
    if len(rows) != expected_total:
        raise SystemExit('指标行数异常: expected=%d actual=%d' % (expected_total, len(rows)))

    conn = connect_readonly(db_path)
    try:
        if not table_exists(conn, 'cc_annual_target'):
            raise SystemExit('数据库缺少表: cc_annual_target')
        current_rows = conn.execute(
            'SELECT COUNT(*) FROM cc_annual_target WHERE target_year = ?',
            (args.year,),
        ).fetchone()[0]
        active_modules = load_active_modules(conn)
    finally:
        conn.close()

    missing_in_db, extra_in_db = compare_modules(modules, active_modules)
    active_by_name = {item['module_name']: item for item in active_modules}
    category_changes = [
        (item['module_name'], active_by_name.get(item['module_name'], {}).get('category', ''), item['category'])
        for item in modules
        if active_by_name.get(item['module_name'], {}).get('category', '') != item['category']
    ]

    print('数据库:', db_path)
    print('指标文件:', xlsx_path)
    print('年份:', args.year)
    print('Excel 有效模块数:', len(modules))
    print('Excel 大区数:', len(regions), '（%s）' % '、'.join(regions))
    print('当前数据库本年指标行数:', current_rows)
    print('将写入指标行数:', len(rows), '（模块级 %d，大区级 %d）' % (
        len(modules) * len(METRIC_COLUMNS), len(regions) * len(METRIC_COLUMNS),
    ))
    print('正式库活跃模块数:', len(active_modules))
    if category_changes:
        print('模块级别将更新:', len(category_changes), '个')
        for module, old_value, new_value in category_changes[:10]:
            print('  %s: %s -> %s' % (module, old_value or '(空)', new_value or '(空)'))
        if len(category_changes) > 10:
            print('  ... 其余省略')
    else:
        print('模块级别无需更新')

    if missing_in_db:
        print('缺失模块（Excel 有、正式库活跃模块没有）:')
        for region, module in missing_in_db:
            print('  %s / %s' % (region, module))
    if extra_in_db:
        print('额外模块（正式库有、Excel 没有）:')
        for region, module in extra_in_db:
            print('  %s / %s' % (region, module))

    if missing_in_db:
        raise SystemExit('已停止：请先将最新「八大区版A」模块映射表上传到正式版，确保活跃模块一致。')
    if extra_in_db and not args.allow_extra_modules:
        raise SystemExit('已停止：正式库存在指标表之外的活跃模块；确认可忽略后加 --allow-extra-modules。')

    sample = next((item for item in modules if item['module_name'] == '俄罗斯（中部）'), modules[0])
    print('样例校验:', sample['module_name'], '签订台数=%s 签订额=%s 排产台数=%s 排产额=%s 发货台数=%s 发货额=%s 回款=%s' % (
        sample['metrics']['sign_units'], sample['metrics']['sign_amount'],
        sample['metrics']['schedule_units'], sample['metrics']['schedule_amount'],
        sample['metrics']['ship_units'], sample['metrics']['ship_amount'],
        sample['metrics']['payment_amount'],
    ))
    print('说明: 「新有效」列系统当前没有对应字段，不写入。')

    if not args.apply:
        print('当前为 dry-run，未修改数据库；确认无误后增加 --apply 执行。')
        return

    apply_import(db_path, args.year, modules, rows, not args.skip_category)
    print('导入完成: 共写入 %d 行，模块级别已%s。' % (
        len(rows), '跳过' if args.skip_category else '同步',
    ))


if __name__ == '__main__':
    main()
