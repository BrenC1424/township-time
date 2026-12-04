"""Durable, month-end reporting for ProjectClock (Eastern time)."""
import csv
import io
import os
import smtplib
import ssl
import time
from datetime import date, datetime, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/Detroit")

def current_month():
    return datetime.now(ET).strftime("%Y-%m")

def next_month(month):
    d = date.fromisoformat(month + "-01")
    return f"{d.year + (d.month == 12):04}-{d.month % 12 + 1:02}"

def setting(c, key, default=""):
    row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default

def put(c, key, value):
    c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

def init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS monthly_reports(
        month TEXT PRIMARY KEY, recipient TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        created INTEGER NOT NULL, last_attempt INTEGER, sent_at INTEGER)""")
    c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('monthly_enabled','1')")
    c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('monthly_start',?)", (current_month(),))

def state(c):
    return {"enabled": setting(c, "monthly_enabled") == "1",
            "start": setting(c, "monthly_start"),
            "recipient": setting(c, "email_recipient"),
            "history": [dict(r) for r in c.execute("SELECT * FROM monthly_reports ORDER BY month DESC LIMIT 24")]}

def configure(c, enabled):
    if enabled and setting(c, "monthly_enabled") != "1":
        put(c, "monthly_start", current_month())
    put(c, "monthly_enabled", "1" if enabled else "0")

def queue_due(c, now=None):
    now = now or datetime.now(ET)
    if setting(c, "monthly_enabled") != "1":
        return
    # Run just after midnight on the first, with persistent catch-up after restarts.
    if now.day == 1 and now.hour == 0 and now.minute < 5:
        return
    month = setting(c, "monthly_start", now.strftime("%Y-%m"))
    end = now.strftime("%Y-%m")
    for _ in range(120):
        if month >= end:
            break
        c.execute("INSERT OR IGNORE INTO monthly_reports(month,created) VALUES(?,?)", (month, int(now.timestamp())))
        month = next_month(month)
    put(c, "monthly_start", month)

def duration(s):
    return f"{s//3600:02}:{s//60%60:02}:{s%60:02}"

def safe(v):
    s = str(v if v is not None else "")
    return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) or s.startswith(("\t","\r","\n")) else s

def stamp(v):
    return datetime.fromtimestamp(v, timezone.utc).astimezone(ET).isoformat(timespec="seconds") if v is not None else ""

def report(c, month, address, sender):
    start, end = month + "-01", next_month(month) + "-01"
    people = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM users ORDER BY name,id")}
    rows = c.execute("""SELECT e.*,u.name AS person,t.name AS project FROM entries e
        JOIN users u ON u.id=e.user_id LEFT JOIN townships t ON t.id=e.township_id
        WHERE e.work_date>=? AND e.work_date<? ORDER BY u.name,u.id,e.work_date,e.id""", (start,end)).fetchall()
    totals = {uid: 0 for uid in people}
    projects = {}
    detail = io.StringIO(newline="")
    dw = csv.writer(detail)
    dw.writerow(["Date","Employee","Employee ID","Project","Category","Net time (HH:MM:SS)","Decimal hours","Break time (HH:MM:SS)","Punch in (Eastern)","Punch out (Eastern)","Manual start (Eastern)","Manual end (Eastern)","Source","Notes","Entry ID","Shift ID"])
    for r in rows:
        uid, sec, project = r["user_id"], r["seconds"], r["project"] or "Unassigned"
        totals[uid] += sec
        projects[(uid,project)] = projects.get((uid,project),0) + sec
        dw.writerow([r["work_date"],safe(r["person"]),uid,safe(project),safe(r["task"]),duration(sec),f"{sec/3600:.4f}",duration(r["break_seconds"]),stamp(r["punch_in"]),stamp(r["punch_out"]),r["manual_start"] or "",r["manual_end"] or "","Punch clock" if r["punch_in"] is not None else "Manual",safe(r["notes"]),r["id"],r["shift_id"] or ""])
    summary = io.StringIO(newline="")
    sw = csv.writer(summary)
    sw.writerow(["Employee","Employee ID","Project","Net time (HH:MM:SS)","Decimal hours"])
    label = date.fromisoformat(start).strftime("%B %Y")
    lines = [f"ProjectClock monthly time report — {label}", "", "EMPLOYEE TOTALS (net time, breaks excluded)"]
    for uid,name in people.items():
        total = totals[uid]
        lines.append(f"{name}: {duration(total)} ({total/3600:.2f} hours)")
        sw.writerow([safe(name),uid,"ALL PROJECTS",duration(total),f"{total/3600:.4f}"])
        for (pid,project),sec in sorted(projects.items(),key=lambda kv:kv[0][1].casefold()):
            if pid == uid:
                lines.append(f"  {project}: {duration(sec)} ({sec/3600:.2f} hours)")
                sw.writerow([safe(name),uid,safe(project),duration(sec),f"{sec/3600:.4f}"])
    grand = sum(totals.values())
    lines.extend(["",f"TEAM TOTAL: {duration(grand)} ({grand/3600:.2f} hours)",f"Saved time entries: {len(rows)}","", "Attached: detailed time entries (including notes) and employee/project totals."])
    open_shifts = c.execute("SELECT u.name,t.work_date FROM timers t JOIN users u ON u.id=t.user_id WHERE t.work_date>=? AND t.work_date<? ORDER BY u.name", (start,end)).fetchall()
    if open_shifts:
        lines.extend(["","WARNING: The following shifts have not been punched out and are not included in the totals:"]+[f"{r['name']} — {r['work_date']}" for r in open_shifts])
    lines.extend(["","This is a snapshot of saved entries by recorded work date when the report was generated (Eastern time). Later edits or late punch-outs are not included; use Team reports for updated totals. Keep these reports private."])
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender,address,f"ProjectClock — Monthly hours report: {label}"
    msg.set_content("\n".join(lines))
    msg.add_attachment(detail.getvalue().encode("utf-8-sig"),maintype="text",subtype="csv",filename=f"ProjectClock-{month}-time-entries.csv")
    msg.add_attachment(summary.getvalue().encode("utf-8-sig"),maintype="text",subtype="csv",filename=f"ProjectClock-{month}-employee-project-totals.csv")
    return msg

def send(connect, ready, month, manual=False):
    if not ready():
        return "pending"
    # Claim the report in the persistent database before any delivery attempt.
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        address = setting(c,"email_recipient")
        if not address or (not manual and setting(c,"monthly_enabled")!="1"):
            return "disabled"
        if not manual and month < setting(c,"monthly_start","") and not c.execute("SELECT 1 FROM monthly_reports WHERE month=?", (month,)).fetchone():
            return "unavailable"
        row = c.execute("SELECT * FROM monthly_reports WHERE month=?", (month,)).fetchone()
        if not row or row["status"] not in ("pending","failed"):
            return "unavailable"
        if not manual and row["last_attempt"] is not None and time.time()-row["last_attempt"]<3600:
            return "retry_later"
        c.execute("UPDATE monthly_reports SET recipient=?,status='sending',attempts=attempts+1,last_attempt=? WHERE month=?", (address,int(time.time()),month))
        c.commit()
    status, transmitting = "failed", False
    try:
        with connect() as c:
            c.execute("BEGIN")
            msg = report(c,month,address,os.environ["TIME_SMTP_FROM"])
        host = os.environ["TIME_SMTP_HOST"]
        mode = os.environ.get("TIME_SMTP_MODE","starttls")
        if mode not in ("ssl","starttls"):
            raise ValueError("TLS required")
        port = int(os.environ.get("TIME_SMTP_PORT","465" if mode=="ssl" else "587"))
        ctx = ssl.create_default_context()
        client = smtplib.SMTP_SSL(host,port,timeout=15,context=ctx) if mode=="ssl" else smtplib.SMTP(host,port,timeout=15)
        with client as smtp:
            if mode=="starttls":
                smtp.ehlo()
                smtp.starttls(context=ctx)
                smtp.ehlo()
            if os.environ.get("TIME_SMTP_USER"):
                smtp.login(os.environ["TIME_SMTP_USER"],os.environ["TIME_SMTP_PASSWORD"])
            transmitting = True
            smtp.send_message(msg)
            status = "sent"
    except Exception as e:
        # Retry explicit rejections or pre-transmission failures, not ambiguous
        # disconnects after DATA. A crash while sending is also left for review.
        if status!="sent" and transmitting and not isinstance(e,(smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPDataError)):
            status = "uncertain"
        print("Monthly report SMTP:",month,type(e).__name__,flush=True)
    with connect() as c:
        c.execute("UPDATE monthly_reports SET status=?,sent_at=? WHERE month=?", (status,int(time.time()) if status=="sent" else None,month))
    print("Monthly report:",month,status,flush=True)
    return status

def run(connect, ready):
    while True:
        try:
            with connect() as c:
                c.execute("BEGIN IMMEDIATE")
                queue_due(c)
                due = [r["month"] for r in c.execute("""SELECT month FROM monthly_reports
                    WHERE status IN ('pending','failed') AND (last_attempt IS NULL OR last_attempt<=?)
                    ORDER BY month LIMIT 12""",(int(time.time())-3600,))]
            if ready():
                for month in due:
                    send(connect,ready,month)
        except Exception as e:
            print("Monthly report scheduler:",type(e).__name__,flush=True)
        time.sleep(60)
