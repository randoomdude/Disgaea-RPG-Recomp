"""Verify the pinned Pass 13 dispatch index and reproduce it in isolation."""
import hashlib
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory

from recover_dispatch import DATA, EVIDENCE_DIGEST, ROOT, build


def verify(db):
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('Dispatch integrity failure')
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Dispatch foreign key failure')
    checks = [
        ('metadata_sha256 FROM provenance', (EVIDENCE_DIGEST,)),
        ('count(*) FROM methods', (82515,)),
        ('count(*) FROM signature_types', (133569,)),
        ('count(*) FROM accessors', (23747,)),
        ('count(*) FROM dispatch', (90108,)),
        ('count(*) FROM contracts', (22710,)),
        ('count(*) FROM overrides', (3837,)),
        ('count(*) FROM unresolved_overrides', (389,)),
        ('count(*) FROM overrides JOIN unresolved_overrides USING(method_id)', (0,)),
        ('count(*),count(DISTINCT method_id) FROM override_candidates', (69, 38)),
        ('count(*) FROM (SELECT method_id FROM override_candidates '
         'GROUP BY method_id HAVING count(*)=1)', (28,)),
        ('count(*),count(DISTINCT parent_ref) FROM unresolved_parents', (513, 469)),
        ('count(*),count(DISTINCT method_spec) FROM parent_slot_evidence '
         "WHERE kind='spec'", (1060, 868)),
        ('count(*),count(DISTINCT declaration) FROM parent_spec_contracts', (293, 33)),
        ('count(*),count(family),count(source_shape),count(declared_type_id),'
         'count(target_type_id) FROM generic_evidence', (75, 75, 14, 0, 0)),
        ('count(*) FROM signature_differences', (76,)),
        ('count(*) FROM generic_parameters', (1033,)),
        ('count(*) FROM generic_constraints', (400,)),
    ]
    for query, expected in checks:
        actual = db.execute('SELECT ' + query).fetchall()
        if actual != [expected]:
            raise ValueError(f'{query}: expected {expected}, got {actual[:2]}')


def main():
    path = ROOT / 'recovery/dispatch.sqlite3'
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    try:
        verify(db)
    finally:
        db.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with TemporaryDirectory() as temp:
        root = Path(temp)
        shutil.copyfile(ROOT / 'code.json', root / 'code.json')
        build(DATA, root)
        if hashlib.sha256((root / 'recovery' / path.name).read_bytes()).hexdigest() != digest:
            raise ValueError('Isolated dispatch rebuild differs')
    if 'UnityPy' in sys.modules:
        raise ValueError('Unexpected UnityPy dependency')
    print('Verified Pass 13 dispatch index and isolated rebuild', digest)


if __name__ == '__main__':
    main()
