import sqlite3
from pathlib import Path
db = str(Path(__file__).resolve().parents[1] / 'db' / 'app.db')
c = sqlite3.connect(db)
c.row_factory = sqlite3.Row
for r in c.execute("select id,name,mode,is_active from personas order by id"):
    print(dict(r))
