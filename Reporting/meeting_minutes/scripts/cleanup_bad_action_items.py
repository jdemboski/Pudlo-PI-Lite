"""One-time cleanup: remove action items the updated parser would now reject.

Run once after deploying the _NON_ACTION_PREFIXES / question-mark / date-owner fixes.
Safe to re-run — idempotent.
"""
import re
import sqlite3
import sys
from pathlib import Path

_DB = Path(__file__).parent.parent.parent / "shared" / "db" / "reporting.db"

_DATE_OWNER_RE = re.compile(
    r'^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d', re.IGNORECASE
)
_TIMING_BLOCKED = frozenset({
    'asap', 'immediately', 'urgent', 'ongoing', 'eod', 'eow', 'today', 'tomorrow',
})


def _is_bad(owner, desc):
    if desc:
        if re.match(r'^no\s+(?:\w+\s+)*action\s+items?\b', desc, re.IGNORECASE):
            return True
        if re.match(r'^none\s+identified\b', desc, re.IGNORECASE):
            return True
        if re.match(r'^no\s+(?:\w+\s+)*actions?\s*[.—\-:]', desc, re.IGNORECASE):
            return True
        if re.match(r'^no\s+formal\b', desc, re.IGNORECASE):
            return True
        if '?' in desc:
            return True
    if owner:
        if owner.strip().lower() in _TIMING_BLOCKED:
            return True
        if _DATE_OWNER_RE.match(owner.strip()):
            return True
    return False


def main():
    dry_run = '--dry-run' in sys.argv
    conn = sqlite3.connect(str(_DB))
    conn.row_factory = sqlite3.Row
    rows = conn.execute('SELECT id, owner, description FROM meeting_action_item').fetchall()
    bad_ids = [r['id'] for r in rows if _is_bad(r['owner'], r['description'])]
    print(f'[cleanup] Bad rows found: {len(bad_ids)}')
    if not bad_ids:
        print('[cleanup] Nothing to delete.')
        conn.close()
        return 0
    if dry_run:
        for row_id in bad_ids:
            r = conn.execute('SELECT owner, description FROM meeting_action_item WHERE id=?', (row_id,)).fetchone()
            print(f'  would delete: owner={r["owner"]!r} | desc={r["description"][:70]!r}')
        conn.close()
        return 0
    conn.executemany('DELETE FROM meeting_action_item WHERE id=?', [(i,) for i in bad_ids])
    conn.commit()
    remaining = conn.execute('SELECT COUNT(*) FROM meeting_action_item').fetchone()[0]
    print(f'[cleanup] Deleted {len(bad_ids)} rows. Total remaining: {remaining}')
    conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
