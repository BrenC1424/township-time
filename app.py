#!/usr/bin/env python3
import threading, tempfile, argparse, csv, hashlib, hmac, io, json, os, secrets, sqlite3, time, smtplib, ssl, re
from contextlib import closing
from email.message import EmailMessage
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from http.cookies import SimpleCookie
import monthly
ROOT=Path(__file__).resolve().parent
DB=Path(os.environ.get('TIME_DB',ROOT/'time.db'))
VERSION='5.8-cloud'
CLOUD=os.environ.get('TIME_SECURE_COOKIE')=='1'
REMEMBER_SECONDS=30*86400
TEMP_SESSION_SECONDS=24*3600

# Keep the legacy storage identifiers so databases from earlier releases still work.
DEFAULT_PROJECTS=('Bell Stone Group','Birch Run','Brady Township','Maple Grove Deputy Clerk','Millington','Mott CC','Oakland Capital','Oakley','RLH Collective')

def connect():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; c.execute('PRAGMA foreign_keys=ON'); return c

def init():
    if CLOUD and (not os.environ.get('TIME_DB') or not DB.parent.is_dir() or not os.path.ismount(DB.parent)):
        raise RuntimeError('Cloud database must be on the mounted persistent disk.')
    if CLOUD and len(os.environ.get('TIME_SETUP_KEY',''))<24:
        raise RuntimeError('Set TIME_SETUP_KEY to a private random secret of at least 24 characters.')
    with connect() as c:
        c.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','member')));
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires INTEGER NOT NULL, csrf TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS townships(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS entries(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), work_date TEXT NOT NULL, seconds INTEGER NOT NULL CHECK(seconds>0), township_id INTEGER REFERENCES townships(id), task TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS timers(user_id INTEGER PRIMARY KEY REFERENCES users(id), started INTEGER NOT NULL, work_date TEXT NOT NULL, township_id INTEGER REFERENCES townships(id), task TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '');''')
        c.executescript('''CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS email_outbox(id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL, recipient TEXT NOT NULL, person TEXT NOT NULL, work_date TEXT NOT NULL, seconds INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created INTEGER NOT NULL, sent_at INTEGER);''')
        c.executescript('''CREATE TABLE IF NOT EXISTS shift_segments(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES timers(user_id) ON DELETE CASCADE, township_id INTEGER REFERENCES townships(id), task TEXT NOT NULL, notes TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER NOT NULL, seconds INTEGER NOT NULL CHECK(seconds>=0), break_seconds INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS shifts(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), work_date TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER NOT NULL, seconds INTEGER NOT NULL, break_seconds INTEGER NOT NULL);''')
        c.execute('CREATE TABLE IF NOT EXISTS invitations(code_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL, created_by INTEGER NOT NULL REFERENCES users(id), used_at INTEGER)')
        # In-place migration: preserve all earlier accounts, entries and running timers.
        for table, columns in {'timers': [('break_seconds','INTEGER NOT NULL DEFAULT 0'),('break_started','INTEGER'),('segment_started','INTEGER')], 'entries': [('break_seconds','INTEGER NOT NULL DEFAULT 0'),('punch_in','INTEGER'),('punch_out','INTEGER'),('manual_start','TEXT'),('manual_end','TEXT'),('shift_id','INTEGER REFERENCES shifts(id)')]}.items():
            existing={r['name'] for r in c.execute('PRAGMA table_info('+table+')')}
            for name, definition in columns:
                if name not in existing: c.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
        c.execute('UPDATE timers SET segment_started=started WHERE segment_started IS NULL')
        # Seed once, including on upgrade; retain existing project IDs and custom projects.
        if not c.execute("SELECT 1 FROM settings WHERE key='v4_projects_seeded'").fetchone():
            c.executemany('INSERT OR IGNORE INTO townships(name) VALUES(?)', ((name,) for name in DEFAULT_PROJECTS))
            c.execute("INSERT INTO settings(key,value) VALUES('v4_projects_seeded','1')")
        monthly.init(c)

def hashpw(p):
    salt=secrets.token_hex(16); return salt+':'+hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(salt),600000).hex()
def checkpw(p,stored):
    salt,expected=stored.split(':'); actual=hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(salt),600000).hex(); return hmac.compare_digest(actual,expected)
def clean(v,n=200): return str(v or '').strip()[:n]
def validdate(v):
    try: return date.fromisoformat(v).isoformat()
    except (ValueError,TypeError): raise ValueError('Choose a valid work date.')
def account(d):
    name=clean(d.get('name'),80); username=clean(d.get('username'),60); pw=d.get('password','')
    if not name or not username or not all(x.isalnum() or x in '._-@' for x in username): raise ValueError('Enter a name and a username (letters, numbers, . _ - @).')
    if not isinstance(pw,str) or not 10<=len(pw)<=200: raise ValueError('Password must be 10–200 characters.')
    return name,username,hashpw(pw)
def fields(c,d):
    day=validdate(d.get('work_date')); task=clean(d.get('task'),120); notes=clean(d.get('notes'),2000); town=d.get('township_id') or None
    if not task: raise ValueError('Select a work category.')
    if town is not None:
        town=int(town)
        if not c.execute('SELECT id FROM townships WHERE id=?',(town,)).fetchone(): raise ValueError('Project not found.')
    return day,town,task,notes

def entries(c,u,query):
    clauses=[]; args=[]
    if u['role']!='admin' or query.get('scope',['mine'])[0]!='team': clauses.append('e.user_id=?'); args.append(u['id'])
    for key,op in [('start','>='),('end','<=')]:
        if query.get(key,[''])[0]: clauses.append('e.work_date'+op+'?'); args.append(validdate(query[key][0]))
    if query.get('township',[''])[0]:
        t=query['township'][0]
        if t=='unassigned': clauses.append('e.township_id IS NULL')
        else: clauses.append('e.township_id=?'); args.append(int(t))
    if query.get('person',[''])[0]: clauses.append('e.user_id=?'); args.append(int(query['person'][0]))
    sql='SELECT e.*,u.name AS person,t.name AS township FROM entries e JOIN users u ON u.id=e.user_id LEFT JOIN townships t ON t.id=e.township_id'+(' WHERE '+' AND '.join(clauses) if clauses else '')+' ORDER BY e.work_date DESC,e.id DESC'
    return [dict(r) for r in c.execute(sql,args)]

def recipient(c):
    r=c.execute("SELECT value FROM settings WHERE key='email_recipient'").fetchone()
    return r['value'] if r else ''
def smtp_ready():
    return bool(os.environ.get('TIME_SMTP_HOST') and os.environ.get('TIME_SMTP_FROM') and (not os.environ.get('TIME_SMTP_USER') or os.environ.get('TIME_SMTP_PASSWORD')))
def send_notice(notice_id):
    # Claim once; a crash after SMTP acceptance is deliberately not retried automatically.
    if not smtp_ready(): return 'pending'
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        r=c.execute("SELECT * FROM email_outbox WHERE id=? AND status IN ('pending','failed')",(notice_id,)).fetchone()
        if not r: return 'unavailable'
        c.execute("UPDATE email_outbox SET status='sending' WHERE id=?",(notice_id,)); c.commit()
    msg=EmailMessage(); msg['From']=os.environ['TIME_SMTP_FROM']; msg['To']=r['recipient']; msg['Subject']='ProjectClock — punch out'
    sec=r['seconds']; msg.set_content(f"{r['person']} worked {sec//3600} hours, {sec//60%60} minutes, {sec%60} seconds ({sec/3600:.2f} hours) on {r['work_date']} (excluding breaks).")
    status='failed'
    try:
        host=os.environ['TIME_SMTP_HOST']; mode=os.environ.get('TIME_SMTP_MODE','starttls'); port=int(os.environ.get('TIME_SMTP_PORT','465' if mode=='ssl' else '587'))
        if mode not in ('ssl','starttls'): raise ValueError('TLS required')
        context=ssl.create_default_context()
        client=smtplib.SMTP_SSL(host,port,timeout=8,context=context) if mode=='ssl' else smtplib.SMTP(host,port,timeout=8)
        with client as smtp:
            if mode=='starttls': smtp.ehlo(); smtp.starttls(context=context); smtp.ehlo()
            if os.environ.get('TIME_SMTP_USER'): smtp.login(os.environ['TIME_SMTP_USER'],os.environ['TIME_SMTP_PASSWORD'])
            smtp.send_message(msg); status='sent'
    except Exception as e:
        print('Notification SMTP:',type(e).__name__,flush=True)
    with connect() as c: c.execute('UPDATE email_outbox SET status=?,sent_at=? WHERE id=?',(status,int(time.time()) if status=='sent' else None,notice_id))
    return status

def manual_fields(d):
    start=d.get('manual_start',''); end=d.get('manual_end','')
    if not all(isinstance(v,str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',v) for v in (start,end)): raise ValueError('Enter valid start and end times.')
    def mins(v): return int(v[:2])*60+int(v[3:])
    breaks=int(d.get('break_minutes',0)); elapsed=mins(end)-mins(start)
    if elapsed<=0: raise ValueError('End time must be later than start time. Split overnight work into two cards.')
    if breaks<0 or breaks>=elapsed: raise ValueError('Break time must be less than total elapsed time.')
    return (elapsed-breaks)*60,breaks*60,start,end

_auth_lock=threading.Lock()
_auth_attempts={}
def allow_auth(name):
    now=time.monotonic()
    with _auth_lock:
        for k,v in list(_auth_attempts.items()):
            if now-v[0]>=60: del _auth_attempts[k]
        key='user:'+str(name).casefold()[:60]
        for k,limit in [('all',45),(key,8)]:
            if _auth_attempts.get(k,(now,0))[1]>=limit: return False
        for k in ('all',key):
            start,count=_auth_attempts.get(k,(now,0)); _auth_attempts[k]=(start,count+1)
        return True

class Handler(BaseHTTPRequestHandler):
    timeout=15
    def reply(self,data,status=200,cookie=None,ctype='application/json; charset=utf-8'):
        body=json.dumps(data).encode() if ctype.startswith('application/json') else data
        self.send_response(status); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('X-Frame-Options','DENY')
        if CLOUD: self.send_header('Strict-Transport-Security','max-age=31536000')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie: self.send_header('Set-Cookie',cookie)
        if ctype=='application/x-sqlite3': self.send_header('Content-Disposition','attachment; filename=projectclock-backup.db')
        if ctype.startswith('text/csv'): self.send_header('Content-Disposition','attachment; filename=project-timesheet.csv')
        self.end_headers(); self.wfile.write(body)
    def session(self,c):
        jar=SimpleCookie(); jar.load(self.headers.get('Cookie','')); token=jar.get('tt_session'); token=token.value if token else ''
        row=c.execute('SELECT u.id,u.name,u.username,u.role,s.csrf FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?',(token,int(time.time()))).fetchone()
        return (dict(row) if row else None),token
    def session_cookie(self,token,age=None):
        return 'tt_session='+token+'; Path=/; HttpOnly; SameSite=Strict'+('' if age is None else '; Max-Age='+str(age))+('; Secure' if os.environ.get('TIME_SECURE_COOKIE')=='1' else '')
    def new_session(self,c,uid,remember=True,old_token=''):
        token=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(24); now=int(time.time())
        c.execute('DELETE FROM sessions WHERE expires<=? OR token=?',(now,old_token))
        lifetime=REMEMBER_SECONDS if remember else TEMP_SESSION_SECONDS
        c.execute('INSERT INTO sessions VALUES(?,?,?,?)',(token,uid,now+lifetime,csrf))
        return self.session_cookie(token,lifetime if remember else None)
    def do_GET(self): self.route('GET')
    def do_POST(self): self.route('POST')
    def do_DELETE(self): self.route('DELETE')
    def do_PUT(self): self.route('PUT')
    def route(self,method):
        url=urlparse(self.path); p=url.path; q=parse_qs(url.query)
        if method=='GET' and p=='/health':
            with connect() as c: c.execute('SELECT 1 FROM users LIMIT 1').fetchone()
            return self.reply({'ok':True})
        if method=='GET' and p=='/api/version': return self.reply({'app':'ProjectClock','version':VERSION})
        if method=='GET' and p in ('/','/index.html','/style.css','/app.js','/manifest.webmanifest','/sw.js','/icon-192.png','/icon-512.png','/apple-touch-icon.png'):
            name={'/':'index.html'}.get(p,p.lstrip('/'))
            types={'index.html':'text/html; charset=utf-8','style.css':'text/css; charset=utf-8','app.js':'application/javascript; charset=utf-8','manifest.webmanifest':'application/manifest+json; charset=utf-8','sw.js':'application/javascript; charset=utf-8','icon-192.png':'image/png','icon-512.png':'image/png','apple-touch-icon.png':'image/png'}
            return self.reply((ROOT/'static'/name).read_bytes(),ctype=types[name])
        try:
            with connect() as c:
                u,token=self.session(c); d={}
                if method in ('POST','PUT','DELETE'):
                    if self.headers.get('Content-Type','').split(';')[0]!='application/json': return self.reply({'error':'JSON required.'},415)
                    size=int(self.headers.get('Content-Length','0'))
                    if size<0 or size>20000: return self.reply({'error':'Request too large.'},413)
                    d=json.loads(self.rfile.read(size) or b'{}')
                    if not isinstance(d,dict): raise ValueError('Invalid request.')
                if p=='/api/state' and method=='GET': return self.reply({'user':u,'setup':not c.execute('SELECT 1 FROM users LIMIT 1').fetchone(),'setup_key_required':CLOUD})
                if p in ('/api/login','/api/setup','/api/register') and method=='POST' and not allow_auth(d.get('username','')):
                    return self.reply({'error':'Too many sign-in attempts. Wait a minute and try again.'},429)
                if p=='/api/setup' and method=='POST':
                    if CLOUD and not hmac.compare_digest(str(d.get('setup_key','')).encode(),os.environ['TIME_SETUP_KEY'].encode()): return self.reply({'error':'Incorrect private setup key.'},403)
                    c.execute('BEGIN IMMEDIATE')
                    if c.execute('SELECT 1 FROM users LIMIT 1').fetchone(): return self.reply({'error':'Setup already completed.'},409)
                    a=account(d); uid=c.execute('INSERT INTO users(name,username,password,role) VALUES(?,?,?,\'admin\')',a).lastrowid; cookie=self.new_session(c,uid,d.get('remember') is True,token); c.commit(); return self.reply({'ok':True},cookie=cookie)
                if p=='/api/register' and method=='POST':
                    code=clean(d.get('invite_code'),100)
                    digest=hashlib.sha256(code.encode()).hexdigest()
                    now=int(time.time())
                    c.execute('BEGIN IMMEDIATE')
                    if not c.execute('SELECT 1 FROM users LIMIT 1').fetchone(): return self.reply({'error':'The administrator must set up the workspace first.'},403)
                    if not c.execute('SELECT 1 FROM invitations WHERE code_hash=? AND expires>? AND used_at IS NULL',(digest,now)).fetchone(): return self.reply({'error':'Invalid, expired or already used invitation code.'},403)
                    a=account(d)
                    uid=c.execute("INSERT INTO users(name,username,password,role) VALUES(?,?,?,'member')",a).lastrowid
                    c.execute('UPDATE invitations SET used_at=? WHERE code_hash=?',(now,digest))
                    cookie=self.new_session(c,uid,d.get('remember') is True,token)
                    c.commit(); return self.reply({'ok':True},cookie=cookie)
                if p=='/api/login' and method=='POST':
                    r=c.execute('SELECT * FROM users WHERE username=?',(clean(d.get('username'),60),)).fetchone(); pw=d.get('password','')
                    if not isinstance(pw,str) or len(pw)>200 or not r or not checkpw(pw,r['password']): return self.reply({'error':'Incorrect username or password.'},401)
                    cookie=self.new_session(c,r['id'],d.get('remember') is True,token); c.commit(); return self.reply({'ok':True},cookie=cookie)
                if not u: return self.reply({'error':'Please sign in.'},401)
                if method=='GET' and self.headers.get('X-CSRF-Token') and not hmac.compare_digest(self.headers['X-CSRF-Token'],u['csrf']): return self.reply({'error':'Account changed. Please sign in again.'},401)
                if method!='GET' and not hmac.compare_digest(self.headers.get('X-CSRF-Token',''),u['csrf']): return self.reply({'error':'Session check failed. Refresh and try again.'},403)
                if p=='/api/invitations' and method=='POST':
                    if u['role']!='admin': return self.reply({'error':'Administrator access required.'},403)
                    code=secrets.token_urlsafe(24); now=int(time.time())
                    c.execute('INSERT INTO invitations(code_hash,expires,created_by) VALUES(?,?,?)',(hashlib.sha256(code.encode()).hexdigest(),now+86400,u['id']))
                    c.commit(); return self.reply({'code':code,'expires':now+86400})
                if p=='/api/logout' and method=='POST':
                    c.execute('DELETE FROM sessions WHERE token=?',(token,)); c.commit(); return self.reply({'ok':True},cookie=self.session_cookie('',0))
                if p=='/api/password' and method=='POST':
                    r=c.execute('SELECT password FROM users WHERE id=?',(u['id'],)).fetchone(); old=d.get('old',''); new=d.get('password','')
                    if not isinstance(old,str) or len(old)>200 or not checkpw(old,r['password']): raise ValueError('Current password is incorrect.')
                    if not isinstance(new,str) or not 10<=len(new)<=200: raise ValueError('New password must be 10–200 characters.')
                    c.execute('UPDATE users SET password=? WHERE id=?',(hashpw(new),u['id'])); c.execute('DELETE FROM sessions WHERE user_id=? AND token<>?',(u['id'],token)); c.commit(); return self.reply({'ok':True})
                if p=='/api/monthly' or p.startswith('/api/monthly/retry/'):
                    if u['role']!='admin': return self.reply({'error':'Administrator access required.'},403)
                    if p=='/api/monthly' and method=='GET':
                        return self.reply(monthly.state(c))
                    if p=='/api/monthly' and method=='POST':
                        if not isinstance(d.get('enabled'),bool): raise ValueError('Choose whether to enable monthly reports.')
                        monthly.configure(c,d['enabled']); c.commit(); return self.reply({'ok':True})
                    if p.startswith('/api/monthly/retry/') and method=='POST':
                        if not smtp_ready() or not recipient(c): raise ValueError('Configure a sender and recipient first.')
                        return self.reply({'status':monthly.send(connect,smtp_ready,p.split('/')[-1],manual=True)})
                if p=='/api/notifications' or p.startswith('/api/notifications/retry/'):
                    if u['role']!='admin': return self.reply({'error':'Administrator access required.'},403)
                    if p=='/api/notifications' and method=='GET':
                        return self.reply({'recipient':recipient(c),'configured':smtp_ready(),'history':[dict(r) for r in c.execute('SELECT * FROM email_outbox ORDER BY id DESC LIMIT 50')]})
                    if p=='/api/notifications' and method=='POST':
                        address=clean(d.get('recipient'),254)
                        if address and not re.fullmatch(r'[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,]+',address): raise ValueError('Enter one valid email address or leave blank to disable.')
                        c.execute("INSERT INTO settings(key,value) VALUES('email_recipient',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(address,)); c.commit(); return self.reply({'ok':True})
                    if p.startswith('/api/notifications/retry/') and method=='POST':
                        if not smtp_ready(): raise ValueError('Configure the email sender first.')
                        nid=int(p.split('/')[-1]); return self.reply({'status':send_notice(nid)})
                if p=='/api/manual' and method=='POST' or p.startswith('/api/manual/') and method=='PUT':
                    day,town,task,notes=fields(c,d); sec,breaks,start,end=manual_fields(d)
                    if method=='POST':
                        c.execute('INSERT INTO entries(user_id,work_date,seconds,township_id,task,notes,created,break_seconds,manual_start,manual_end) VALUES(?,?,?,?,?,?,?,?,?,?)',(u['id'],day,sec,town,task,notes,int(time.time()),breaks,start,end))
                    else:
                        cur=c.execute('UPDATE entries SET work_date=?,seconds=?,township_id=?,task=?,notes=?,break_seconds=?,manual_start=?,manual_end=? WHERE id=? AND user_id=? AND manual_start IS NOT NULL',(day,sec,town,task,notes,breaks,start,end,int(p.split('/')[-1]),u['id']))
                        if not cur.rowcount: return self.reply({'error':'Manual card not found or not yours.'},404)
                    c.commit(); return self.reply({'ok':True,'seconds':sec})
                if p=='/api/data' and method=='GET':
                    towns=[dict(r) for r in c.execute('SELECT * FROM townships ORDER BY name')]; timer=c.execute('SELECT * FROM timers WHERE user_id=?',(u['id'],)).fetchone(); people=[dict(r) for r in c.execute('SELECT id,name,username,role FROM users ORDER BY name')] if u['role']=='admin' else []
                    active=dict(timer) if timer else None
                    if active:
                        segments=[dict(r) for r in c.execute('SELECT * FROM shift_segments WHERE user_id=? ORDER BY id',(u['id'],))]
                        active.update(segments=segments, prior_seconds=sum(r['seconds'] for r in segments), prior_break_seconds=sum(r['break_seconds'] for r in segments))
                    return self.reply({'entries':entries(c,u,q),'townships':towns,'timer':active,'people':people,'now':int(time.time())})
                if p=='/api/backup' and method=='GET':
                    if u['role']!='admin': return self.reply({'error':'Administrator access required.'},403)
                    with tempfile.TemporaryDirectory() as tmp:
                        path=Path(tmp)/'snapshot.db'
                        with closing(sqlite3.connect(path)) as dst:
                            c.backup(dst); dst.execute('PRAGMA journal_mode=DELETE'); dst.execute('DELETE FROM sessions'); dst.commit()
                            if dst.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise RuntimeError('Backup integrity check failed')
                        return self.reply(path.read_bytes(),ctype='application/x-sqlite3')
                if p=='/api/export' and method=='GET':
                    f=io.StringIO(); w=csv.writer(f); w.writerow(['Date','Person','Project','Category','Duration (HH:MM:SS)','Decimal hours','Notes','Break duration (HH:MM:SS)','Punch in (UTC)','Punch out (UTC)','Manual start (ET)','Manual end (ET)','Source','Shift ID'])
                    def safe(s):
                        s=str(s or ''); return "'"+s if s.lstrip().startswith(('=','+','-','@')) or s.startswith(('\t','\r','\n')) else s
                    for r in entries(c,u,q):
                        sec=r['seconds']; w.writerow([r['work_date'],safe(r['person']),safe(r['township'] or 'Unassigned'),safe(r['task']),f'{sec//3600:02}:{sec//60%60:02}:{sec%60:02}',f'{sec/3600:.4f}',safe(r['notes']),f"{r['break_seconds']//3600:02}:{r['break_seconds']//60%60:02}:{r['break_seconds']%60:02}",datetime.fromtimestamp(r['punch_in'],timezone.utc).isoformat() if r['punch_in'] is not None else '',datetime.fromtimestamp(r['punch_out'],timezone.utc).isoformat() if r['punch_out'] is not None else '',r['manual_start'] or '',r['manual_end'] or '', 'Punch clock' if r['punch_in'] is not None else 'Manual',r['shift_id'] or ''])
                    return self.reply(f.getvalue().encode('utf-8-sig'),ctype='text/csv; charset=utf-8')
                if p=='/api/entries' and method=='POST' or p.startswith('/api/entries/') and method=='PUT':
                    day,town,task,notes=fields(c,d); minutes=int(d.get('minutes',0)); seconds=d.get('seconds',minutes*60)
                    if not isinstance(seconds,int) or not 1<=seconds<=86400: raise ValueError('Enter a duration between one second and 24 hours.')
                    if method=='POST': c.execute('INSERT INTO entries(user_id,work_date,seconds,township_id,task,notes,created) VALUES(?,?,?,?,?,?,?)',(u['id'],day,seconds,town,task,notes,int(time.time())))
                    else:
                        cur=c.execute('UPDATE entries SET work_date=?,seconds=?,township_id=?,task=?,notes=? WHERE id=? AND user_id=? AND manual_start IS NULL',(day,seconds,town,task,notes,int(p.split('/')[-1]),u['id']))
                        if not cur.rowcount: return self.reply({'error':'Entry not found or not yours.'},404)
                    c.commit(); return self.reply({'ok':True})
                if p.startswith('/api/entries/') and method=='DELETE':
                    cur=c.execute('DELETE FROM entries WHERE id=? AND user_id=?',(int(p.split('/')[-1]),u['id'])); c.commit(); return self.reply({'ok':True}) if cur.rowcount else self.reply({'error':'Entry not found or not yours.'},404)
                if p=='/api/timer/start' and method=='POST':
                    day,town,task,notes=fields(c,d); now=int(time.time()); c.execute('INSERT INTO timers(user_id,started,work_date,township_id,task,notes,segment_started) VALUES(?,?,?,?,?,?,?)',(u['id'],now,day,town,task,notes,now)); c.commit(); return self.reply({'ok':True})
                if p in ('/api/timer/break','/api/timer/resume','/api/timer/stop','/api/timer/switch') and method=='POST':
                    c.execute('BEGIN IMMEDIATE'); r=c.execute('SELECT * FROM timers WHERE user_id=?',(u['id'],)).fetchone()
                    if not r: raise ValueError('You are not punched in.')
                    now=max(r['segment_started'],int(time.time())); paused=r['break_started'] is not None
                    if p.endswith('/break'):
                        if paused: raise ValueError('You are already on break.')
                        c.execute('UPDATE timers SET break_started=? WHERE user_id=?',(now,u['id']))
                    elif p.endswith('/resume'):
                        if not paused: raise ValueError('You are not on break.')
                        c.execute('UPDATE timers SET break_seconds=break_seconds+?,break_started=NULL WHERE user_id=?',(max(0,now-r['break_started']),u['id']))
                    elif p.endswith('/switch'):
                        if paused: raise ValueError('End your break before switching projects.')
                        if d.get('expected_segment_started') != r['segment_started']: raise ValueError('Your clock changed. Refresh and try again.')
                        _,town,task,notes=fields(c,{**d,'work_date':r['work_date']})
                        if town==r['township_id']: raise ValueError('Select a different project.')
                        if town is not None and not c.execute('SELECT 1 FROM townships WHERE id=? AND active=1',(town,)).fetchone(): raise ValueError('Select an active project.')
                        sec=max(0,now-r['segment_started']-r['break_seconds'])
                        if not sec: raise ValueError('Work at least one second before switching projects.')
                        c.execute('INSERT INTO shift_segments(user_id,township_id,task,notes,started,ended,seconds,break_seconds) VALUES(?,?,?,?,?,?,?,?)',(u['id'],r['township_id'],r['task'],r['notes'],r['segment_started'],now,sec,r['break_seconds']))
                        c.execute('UPDATE timers SET segment_started=?,township_id=?,task=?,notes=?,break_seconds=0,break_started=NULL WHERE user_id=?',(now,town,task,notes,u['id']))
                    else:
                        current_break=r['break_seconds']+(max(0,now-r['break_started']) if paused else 0)
                        current_sec=max(0,now-r['segment_started']-current_break)
                        segments=[dict(x) for x in c.execute('SELECT * FROM shift_segments WHERE user_id=? ORDER BY id',(u['id'],))]
                        segments.append(dict(township_id=r['township_id'],task=r['task'],notes=r['notes'],started=r['segment_started'],ended=now,seconds=current_sec,break_seconds=current_break))
                        sec=sum(x['seconds'] for x in segments); breaks=sum(x['break_seconds'] for x in segments)
                        entry_id=None; shift_id=None
                        if sec:
                            shift_id=c.execute('INSERT INTO shifts(user_id,work_date,started,ended,seconds,break_seconds) VALUES(?,?,?,?,?,?)',(u['id'],r['work_date'],r['started'],now,sec,breaks)).lastrowid
                            for x in segments:
                                if not x['seconds']: continue
                                entry_id=c.execute('INSERT INTO entries(user_id,work_date,seconds,township_id,task,notes,created,break_seconds,punch_in,punch_out,shift_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(u['id'],r['work_date'],x['seconds'],x['township_id'],x['task'],x['notes'],now,x['break_seconds'],x['started'],x['ended'],shift_id)).lastrowid
                        address=recipient(c); notice_id=None
                        if sec and address:
                            notice_id=c.execute('INSERT INTO email_outbox(entry_id,recipient,person,work_date,seconds,created) VALUES(?,?,?,?,?,?)',(entry_id,address,u['name'],r['work_date'],sec,now)).lastrowid
                        c.execute('DELETE FROM timers WHERE user_id=?',(u['id'],)); c.commit()
                        status=send_notice(notice_id) if notice_id else 'disabled'
                        return self.reply({'ok':True,'saved':bool(sec),'seconds':sec,'break_seconds':breaks,'shift_id':shift_id,'email_status':status})
                    c.commit(); return self.reply({'ok':True})
                if p=='/api/timer/cancel' and method=='POST': c.execute('DELETE FROM timers WHERE user_id=?',(u['id'],)); c.commit(); return self.reply({'ok':True})
                if p in ('/api/users','/api/townships') and method=='POST':
                    if u['role']!='admin': return self.reply({'error':'Administrator access required.'},403)
                    if p.endswith('users'):
                        a=account(d); role=d.get('role','member');
                        if role not in ('admin','member'): raise ValueError('Invalid role.')
                        c.execute('INSERT INTO users(name,username,password,role) VALUES(?,?,?,?)',(*a,role))
                    else:
                        name=clean(d.get('name'),100)
                        if not name: raise ValueError('Enter a project name.')
                        c.execute('INSERT INTO townships(name) VALUES(?)',(name,))
                    c.commit(); return self.reply({'ok':True})
                return self.reply({'error':'Not found.'},404)
        except sqlite3.IntegrityError: return self.reply({'error':'That username or project already exists, or a timer is already running.'},409)
        except (ValueError,TypeError,OverflowError,KeyError): return self.reply({'error':'Invalid input. Check your fields and try again.'} if not __import__('sys').exc_info()[1].args else {'error':str(__import__('sys').exc_info()[1])},400)
        except Exception as e: print(type(e).__name__,str(e)); return self.reply({'error':'Something went wrong. Try again.'},500)

if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('--host',default='127.0.0.1'); parser.add_argument('--port',type=int,default=8766); args=parser.parse_args(); init(); threading.Thread(target=monthly.run,args=(connect,smtp_ready),daemon=True,name='monthly-reports').start(); print(f'ProjectClock v{VERSION} running at http://{args.host}:{args.port}',flush=True); ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()
