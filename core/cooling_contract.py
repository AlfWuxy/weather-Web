"""避暑资源核验服务和台账共用的字段与封闭码。"""

import re

AMENITY_KEYS = ('ac', 'water', 'seats', 'toilet', 'step_free', 'shade')
VERIFY_METHODS = frozenset({'phone', 'onsite', 'official_doc'})
OPEN_DURING_ALERT_CODES = frozenset({'yes', 'no', 'unknown', 'conditional'})
ALERT_OPEN_NOTE_CODES = frozenset({
    'same_hours', 'extended', 'closed_on_alert', 'staff_dependent',
})
TRANSPORT_CODES = frozenset({'walkable', 'bus', 'ride_needed', 'unknown'})
RESULT_CODES = frozenset({'verified', 'unverified', 'closed', 'relocated'})
NOTE_CODES = frozenset({
    'ok', 'no_answer', 'wrong_number', 'hours_changed', 'relocated', 'refused',
})

LEDGER_RELATIVE_PATH = 'docs/data/cooling_verification_ledger.csv'
LEDGER_HEADER = [
    'verified_at', 'resource_id', 'resource_type', 'township',
    'method', 'open_during_alert', 'alert_open_note_code',
    *AMENITY_KEYS, 'transport_need', 'result_code', 'notes_code',
]
LEDGER_CHOICES = {
    'method': VERIFY_METHODS,
    'open_during_alert': OPEN_DURING_ALERT_CODES | {''},
    'alert_open_note_code': ALERT_OPEN_NOTE_CODES | {''},
    'transport_need': TRANSPORT_CODES | {''},
    'result_code': RESULT_CODES,
    'notes_code': NOTE_CODES,
    **dict.fromkeys(AMENITY_KEYS, frozenset({'', 'true', 'false'})),
}

PRIVATE_NUMBER = re.compile(r"(?<!\d)(?:1[3-9]\d{9}|\d{17}[\dXx])(?!\d)")


def has_private_numbers(values):
    return any(PRIVATE_NUMBER.search(str(value)) for value in values)
