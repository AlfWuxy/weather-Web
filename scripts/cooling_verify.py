# -*- coding: utf-8 -*-
"""电话/现场核验 CLI：写库 + 追加 docs/data/cooling_verification_ledger.csv。

可录入的封闭码由 --help 列出。
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.cooling_contract import (
    AMENITY_KEYS, LEDGER_CHOICES, LEDGER_HEADER, LEDGER_RELATIVE_PATH,
    NOTE_CODES, RESULT_CODES, VERIFY_METHODS, has_private_numbers,
)

LEDGER_PATH = ROOT_DIR / LEDGER_RELATIVE_PATH


def _tri_bool(value):
    if value is None or value == '':
        return None
    normalized = str(value).strip().lower()
    if normalized in ('yes', 'true', '1'):
        return True
    if normalized in ('no', 'false', '0'):
        return False
    if normalized in ('unknown', 'null', 'none'):
        return None
    raise ValueError('expected yes/no/unknown')


def append_ledger_row(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not path.exists()) or path.stat().st_size == 0
    with path.open('a', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(LEDGER_HEADER)
        writer.writerow([row.get(column, '') for column in LEDGER_HEADER])


def run_verify(
    resource_id,
    method,
    open_during_alert=None,
    alert_note=None,
    amenities=None,
    transport=None,
    result='verified',
    note='ok',
    by_role='student',
):
    from core.db_models import CoolingResource
    from core.extensions import db
    from services.cooling_service import (
        amenity_csv_value,
        parse_amenities,
        record_verification,
        township_for_resource,
    )

    result_code = (result or 'verified').strip()
    notes_code = (note or 'ok').strip()
    method = (method or '').strip()
    if result_code not in RESULT_CODES:
        raise ValueError('invalid result_code')
    if notes_code not in NOTE_CODES:
        raise ValueError('invalid notes_code')
    if method not in VERIFY_METHODS:
        raise ValueError('invalid verify method')

    resource = db.session.get(CoolingResource, resource_id)
    if resource is None:
        raise ValueError(f'resource {resource_id} not found')

    now = datetime.now(timezone.utc)
    entry = {
        'verified_at': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'resource_id': resource.id,
        'resource_type': resource.resource_type or '',
        'township': township_for_resource(resource),
        'method': method,
        'result_code': result_code,
        'notes_code': notes_code,
    }
    if has_private_numbers(entry.values()):
        raise ValueError('台账含疑似手机号或身份证号')
    if result_code != 'unverified':
        record_verification(
            resource, method, open_during_alert, alert_note, amenities or {}, transport, by_role, now=now,
        )
        stored = parse_amenities(resource)
        entry.update(
            open_during_alert=resource.open_during_alert or '',
            alert_open_note_code=resource.alert_open_note_code or '',
            transport_need=resource.transport_need or '',
            **{key: amenity_csv_value(stored[key]) for key in AMENITY_KEYS},
        )
    append_ledger_row(LEDGER_PATH, entry)
    return resource


def build_parser():
    parser = argparse.ArgumentParser(description='记录避暑资源核验。unverified 只追加台账。')
    parser.add_argument('--id', type=int, required=True)
    parser.add_argument('--method', required=True, choices=sorted(VERIFY_METHODS))
    for key in AMENITY_KEYS:
        parser.add_argument('--' + key.replace('_', '-'), default='unknown', help='yes / no / unknown')
    for flag, field, default in (
        ('open', 'open_during_alert', 'unknown'),
        ('alert-note', 'alert_open_note_code', ''),
        ('transport', 'transport_need', 'unknown'),
        ('result', 'result_code', 'verified'),
        ('note', 'notes_code', 'ok'),
    ):
        parser.add_argument('--' + flag, default=default, help=' / '.join(sorted(LEDGER_CHOICES[field] - {''})))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    db_url = (os.environ.get('DATABASE_URL') or os.environ.get('DATABASE_URI') or '').strip()
    if db_url:
        os.environ['DATABASE_URI'] = db_url

    from core.app import create_app

    app = create_app(register_blueprints=False)
    amenities = {key: _tri_bool(getattr(args, key)) for key in AMENITY_KEYS}
    with app.app_context():
        resource = run_verify(
            args.id,
            args.method,
            open_during_alert=args.open,
            alert_note=args.alert_note or None,
            amenities=amenities,
            transport=args.transport,
            result=args.result,
            note=args.note,
        )
        print(f'result={(args.result or "verified").strip()} resource_id={resource.id} method={args.method}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
