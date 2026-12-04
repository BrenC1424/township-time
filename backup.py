"""Create a consistent SQLite snapshot, even while the app is running."""
import os, sqlite3, sys
from pathlib import Path
from datetime import datetime
from contextlib import closing
root=Path(__file__).resolve().parent
source=Path(os.environ.get('TIME_DB',root/'time.db')).resolve()
if not source.is_file(): sys.exit('Database not found. Start Township Time first or check TIME_DB.')
folder=Path(sys.argv[1]).expanduser().resolve() if len(sys.argv)>1 else root/'backups'
folder.mkdir(parents=True,exist_ok=True)
output=folder/('time-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.db')
try:
    with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=10)) as src, closing(sqlite3.connect(output)) as dst:
        src.backup(dst)
        if dst.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise RuntimeError('Backup failed integrity check')
except Exception:
    output.unlink(missing_ok=True)
    raise
print('Verified database backup:',output)
print('Keep a separate encrypted copy in a restricted location.')
