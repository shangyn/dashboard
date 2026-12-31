#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 constants.ANNUAL_TARGETS 重建 cc_annual_target 标准年度指标。

默认 dry-run，只校验并打印将要执行的操作；只有传 --apply 才会写库。
写库前会使用 SQLite 在线备份 API 生成一致性备份，并在单个事务内完成替换。

用法：
  python -X utf8 rebuild_annual_targets.py
  python -X utf8 rebuild_annual_targets.py --db backend/instance/system.db
  python -X utf8 rebuild_annual_targets.py --db backend/instance/system.db --apply
"""
import argparse
import datetime
import os
import sqlite3
import sys
from pathlib import Path

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(ROOT_DIR, 'backend')
DEFAULT_DB = os.path.join(BACKEND_DIR, 'instance', 'system.db')

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass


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


def load_standard_targets():
    from dashboards.contract_completion.constants import (
        ANNUAL_TARGETS,
        ANNUAL_TARGET_METRIC_KEYS,
        REGION_DISPLAY,
        REGION_ORDER,
    )

    module_targets = {
        (region, module): dict(values)
        for (region, module), values in ANNUAL_TARGETS.items()
    }
    if not module_targets:
        raise RuntimeError('ANNUAL_TARGETS 为空')
    if not ANNUAL_TARGET_METRIC_KEYS:
        raise RuntimeError('ANNUAL_TARGET_METRIC_KEYS 为空')
    if not REGION_ORDER:
        raise RuntimeError('REGION_ORDER 为空')

    target_regions = {region for region, _module in module_targets}
    missing_regions = sorted(target_regions - set(REGION_ORDER))
    if missing_regions:
        raise RuntimeError('指标中存在未配置的大区: %s' % ', '.join(missing_regions))

    return (
        module_targets,
        dict(ANNUAL_TARGET_METRIC_KEYS),
        list(REGION_ORDER),
        dict(REGION_DISPLAY),
    )


def build_rows(year, module_targets, metric_keys, regions):
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')
    rows = []

    for (region, module), values in module_targets.items():
        for field, metric_key in metric_keys.items():
            value = float(values.get(field, 0) or 0)
            rows.append((year, region or '', module or '', metric_key, value, now))

    for region in regions:
        for field, metric_key in metric_keys.items():
            total = 0.0
            for (row_region, _module), values in module_targets.items():
                if row_region == region:
                    total += float(values.get(field, 0) or 0)
            rows.append((year, region, '', metric_key, round(total, 2), now))

    return rows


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


def normalize_region(value, region_display):
    text = (value or '').strip()
    return region_display.get(text, text)


def inspect_database(conn, year, expected_pairs, region_display):
    if not table_exists(conn, 'cc_annual_target'):
        raise SystemExit('数据库缺少表: cc_annual_target')

    current_rows = conn.execute(
        'SELECT COUNT(*) FROM cc_annual_target WHERE target_year = ?',
        (year,),
    ).fetchone()[0]

    actual_pairs = None
    if table_exists(conn, 'cc_module_master'):
        actual_pairs = {
            (normalize_region(region, region_display), module_name or '')
            for region, module_name in conn.execute(
                'SELECT region, module_name FROM cc_module_master '
                'WHERE is_active = 1'
            ).fetchall()
            if module_name
        }

    return current_rows, actual_pairs


def print_module_check(actual_pairs, expected_pairs):
    if actual_pairs is None:
        print('模块主数据: 缺少 cc_module_master，无法校验')
        return False

    print('活跃模块数:', len(actual_pairs), '（标准模块数: %d）' % len(expected_pairs))
    if actual_pairs == expected_pairs:
        print('模块主数据校验: 通过')
        return True

    missing = sorted(expected_pairs - actual_pairs)
    extra = sorted(actual_pairs - expected_pairs)
    print('模块主数据校验: 未通过')
    if missing:
        print('缺少的标准模块:', ', '.join(module for _region, module in missing))
    if extra:
        print('多余/未识别模块:', ', '.join(module for _region, module in extra))
    return False


def create_backup(db_path, backup_dir, year):
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    base_name = os.path.basename(db_path)
    backup_path = os.path.join(
        backup_dir,
        '%s.bak-annual-targets-%s' % (base_name, stamp),
    )
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = os.path.join(
            backup_dir,
            '%s.bak-annual-targets-%s-%d' % (base_name, stamp, suffix),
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


def verify_rebuilt(conn, year, expected_rows, regions):
    total = conn.execute(
        'SELECT COUNT(*) FROM cc_annual_target WHERE target_year = ?',
        (year,),
    ).fetchone()[0]
    module_rows = conn.execute(
        "SELECT COUNT(*) FROM cc_annual_target "
        "WHERE target_year = ? AND module_name <> ''",
        (year,),
    ).fetchone()[0]
    region_rows = conn.execute(
        "SELECT COUNT(*) FROM cc_annual_target "
        "WHERE target_year = ? AND module_name = ''",
        (year,),
    ).fetchone()[0]
    bad_module_sets = conn.execute(
        "SELECT module_name, COUNT(*) FROM cc_annual_target "
        "WHERE target_year = ? AND module_name <> '' "
        "GROUP BY region, module_name HAVING COUNT(*) <> 7",
        (year,),
    ).fetchall()

    if total != expected_rows:
        raise RuntimeError('总行数校验失败: expected=%d actual=%d' % (expected_rows, total))
    if bad_module_sets:
        raise RuntimeError('存在指标数不为 7 的模块: %s' % bad_module_sets)

    print('重建完成: 总计 %d 行（模块级 %d，大区级 %d）' % (
        total, module_rows, region_rows,
    ))
    for region in regions:
        value = conn.execute(
            "SELECT ROUND(COALESCE(SUM(target_value), 0), 2) "
            "FROM cc_annual_target "
            "WHERE target_year = ? AND region = ? AND module_name = '' "
            "AND metric_key = 'sign_amount'",
            (year, region),
        ).fetchone()[0]
        print('%s sign_amount: %s' % (region, value))


def apply_rebuild(db_path, year, rows, regions):
    backup_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'backups')
    backup_path, backup_rows = create_backup(db_path, backup_dir, year)
    print('备份完成:', backup_path)
    print('备份中本年指标行数:', backup_rows)

    conn = connect_readwrite(db_path)
    try:
        conn.isolation_level = None
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute(
                'DELETE FROM cc_annual_target WHERE target_year = ?',
                (year,),
            )
            conn.executemany(
                'INSERT INTO cc_annual_target '
                '(target_year, region, module_name, metric_key, target_value, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                rows,
            )
            verify_rebuilt(conn, year, len(rows), regions)
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description='重建 cc_annual_target 标准年度指标')
    parser.add_argument('--db', default='', help='SQLite 文件路径或 sqlite:/// URL')
    parser.add_argument('--year', type=int, default=datetime.date.today().year, help='目标年份，默认当前年份')
    parser.add_argument('--apply', action='store_true', help='确认写库，默认只预览')
    args = parser.parse_args()

    db_path = resolve_db_path(args.db)
    if not db_path:
        raise SystemExit('无法解析 SQLite 数据库路径')
    if not os.path.isfile(db_path):
        raise SystemExit('数据库不存在: %s' % db_path)

    module_targets, metric_keys, regions, region_display = load_standard_targets()
    rows = build_rows(args.year, module_targets, metric_keys, regions)
    expected_rows = len(module_targets) * len(metric_keys) + len(regions) * len(metric_keys)
    if len(rows) != expected_rows:
        raise SystemExit('标准指标行数异常: expected=%d actual=%d' % (expected_rows, len(rows)))

    expected_pairs = set(module_targets.keys())
    conn = connect_readonly(db_path)
    try:
        current_rows, actual_pairs = inspect_database(
            conn, args.year, expected_pairs, region_display,
        )
    finally:
        conn.close()

    print('数据库:', db_path)
    print('年份:', args.year)
    print('标准模块数:', len(module_targets))
    print('指标项数:', len(metric_keys))
    print('当前本年指标行数:', current_rows)
    print('将插入标准指标行数:', len(rows))
    modules_ok = print_module_check(actual_pairs, expected_pairs)

    if not args.apply:
        print('当前为 dry-run，未修改数据库；确认无误后增加 --apply 执行。')
        return

    if not modules_ok:
        raise SystemExit('已停止：请先上传标准 80 模块映射表，确认活跃模块与标准一致。')

    apply_rebuild(db_path, args.year, rows, regions)


if __name__ == '__main__':
    main()
