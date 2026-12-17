import os, sys, openpyxl
os.environ['DATABASE_URL'] = 'sqlite:///E:/System/tmp/verify2.db'
sys.path.insert(0, os.path.join(os.getcwd(), 'backend'))
from app import create_app
from dashboards.contract_completion import mapping_import as mi
app = create_app()
with app.app_context():
    wb = openpyxl.load_workbook(os.path.join('数据源','国家-市场-业务员12.16.xlsx'), data_only=True)
    module_rows, module_people, note_texts = mi._parse_module_sheet(mi._find_module_sheet(wb))
    new_names = [r['module_name'] for r in module_rows]
    notes = mi._parse_change_notes(note_texts)
    existing = mi._load_module_master_rows()
    aliases = mi._load_alias_rows()
    old = mi._build_old_snapshot(existing)
    pending, deleted, applied, unmatched = mi._resolve_changes(notes, old, new_names, aliases)
    mmap, conflicts = mi._build_migration_map(pending, aliases)
    print('PENDING', pending)
    print('DELETED', deleted)
    print('UNMATCHED', unmatched)
    print('MAP_THAI', {k:v for k,v in mmap.items() if '泰国' in k})
    print('MAP_ACCESSORY', {k:v for k,v in mmap.items() if '配件' in k})
    print('CONFLICTS', conflicts)
