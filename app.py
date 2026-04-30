#!/usr/bin/env python3
"""
================================================================
  OFFICE ASSET & HELPDESK MANAGEMENT SYSTEM  v6
  Government of India -- Internal Use Only
  Python standard library only -- no external packages

  HOW TO RUN:
    Double-click START_APP.bat  OR  run:  python app.py

  OPEN IN BROWSER:
    http://localhost:8080
  FROM OTHER OFFICE PCs:
    http://<server-IP>:8080

  DEFAULT ADMIN LOGIN:
    Email:    admin@office.local
    Password: Admin@1234

  ROLES:
    admin              -- Full system access
    it_support_desk    -- Entry point: create/assign tickets; view all
    it_team            -- IT tickets only; fills IT inventory fields
    network_team       -- Network tickets only; fills Network fields
    cybersecurity_team -- Security tickets; ONLY role that can close tickets

  NEW IN v4:
    1. Change Password (user self-service)
    2. Ticket Detail & History View
    3. Dropdown Approval System (Admin approves new values)
    4. Draft System (IT/Network teams save partial inventory data)
    5. Inventory Lock (one team edits at a time, 30-min timeout)
    6. Cybersecurity Verification Checkbox (mandatory before close)
    7. Ticket Closure Validation (checks inventory completeness)
    8. Print / Export Single Asset
    9. Expiry / End-of-Life Alerts on Dashboard (30-day window)
   10. CSV Error Report Download

  NEW IN v6 — COMPLETE TICKET TRANSFER SYSTEM:
    ✓ Automatic Team Assignment (keyword-based intelligent routing)
    ✓ Manual Ticket Transfer (with remarks and full audit trail)
    ✓ Team-based Ticket Ownership (assigned_team field tracking)
    ✓ Transfer History Timeline (complete audit of all changes)
    ✓ Auto-Reassignment on Update (dynamic routing when category changes)
    ✓ Enhanced Access Control (role-based transfer permissions)
    ✓ Team Badges & Visual Indicators (color-coded team display)
    ✓ Comprehensive Audit Logging (all transfers logged with performer & timestamp)
    ✓ Production-Ready & Migration-Safe (backward compatible)
================================================================
"""

import http.server
import socketserver
import sqlite3
import hashlib
import secrets
import json
import os
import csv
import io
import shutil
import threading
import urllib.parse
from datetime import datetime, date, timedelta

# ── Configuration ─────────────────────────────────────────────────────────────

PORT                  = 8080
BASE_DIR              = os.path.dirname(os.path.abspath(__file__))
DB_FILE               = os.path.join(BASE_DIR, "office_data.db")
BACKUP_DIR            = os.path.join(BASE_DIR, "backups")
UPLOAD_DIR            = os.path.join(BASE_DIR, "uploads")
RETENTION_YEARS       = 3
MAX_UPLOAD_MB         = 10
ESCALATE_HOURS        = 24       # escalate ticket if no update within N hours
LOCK_TIMEOUT_MINUTES  = 30       # inventory edit lock expires after N minutes
EXPIRY_ALERT_DAYS     = 30       # warn when asset expiry is within N days
MIN_PASSWORD_LEN      = 8

sessions        = {}   # token -> user dict (in-memory)
pending_uploads = {}   # token -> rows OR "err_TOKEN" -> error rows

# ── Role definitions ──────────────────────────────────────────────────────────

ROLES = {
    "admin":              ("Admin",              None),
    "it_support_desk":    ("IT Support Desk",    None),
    "it_team":            ("IT Team",            "IT"),
    "network_team":       ("Network Team",       "Network"),
    "cybersecurity_team": ("Cybersecurity Team", "Security"),
}

def role_display(r):
    return ROLES.get(r, (r, None))[0]

def role_dept_filter(r):
    return ROLES.get(r, (None, None))[1]

# ── Ticket workflow permissions ───────────────────────────────────────────────

ALL_STATUSES = ["Open","Assigned","In Progress","Pending","Completed","Closed"]

def allowed_statuses(role, current=""):
    if role == "admin":              return ALL_STATUSES
    if role == "it_support_desk":    return ["Open","Assigned","In Progress","Pending","Completed"]
    if role == "cybersecurity_team": return ["In Progress","Pending","Completed","Closed"]
    return ["In Progress","Pending","Completed"]   # it_team / network_team

def can_close(role):              return role in ("admin","cybersecurity_team")
def can_reassign(role):           return role in ("admin","it_support_desk")
def can_manage_users(role):       return role == "admin"
def can_view_all_tickets(role):   return role in ("admin","it_support_desk")

def determine_assigned_team(title, description, ticket_type):
    """Determine the assigned team based on category keywords.
    
    Rules:
    - Network keywords → Network Team
    - Security keywords → Cybersecurity Team
    - Hardware/Software keywords → IT Team
    - Otherwise → IT Help Desk (default)
    """
    text = " ".join(filter(None, [title, description, ticket_type])).lower()
    
    # Network Team: LAN, IP, routing, switch, connectivity issues
    if any(k in text for k in ("network","lan","switch","ip","router","gateway","vlan","subnet","connectivity","port","ethernet")):
        return "Network Team"
    
    # Cybersecurity Team: Security, malware, EDR, phishing, encryption
    if any(k in text for k in ("virus","malware","security","edr","phishing","encryption","compliance","firewall","breach","attack","cyber")):
        return "Cybersecurity Team"
    
    # IT Team: Hardware, software, installation, update, patch
    if any(k in text for k in ("hardware","software","printer","laptop","pc","desktop","monitor","application","app","install","update","patch","driver","bios","firmware")):
        return "IT Team"
    
    # Default fallback for general issues
    return "IT Help Desk"

def assign_dept_for_team(team_name):
    return {
        "IT Help Desk": "IT",
        "IT Team": "IT",
        "Network Team": "Network",
        "Cybersecurity Team": "Security",
    }.get(team_name, "IT")

# ── Inventory field ownership ─────────────────────────────────────────────────

ORG_FIELDS = [
    "ministry","department","location",
    "block","floor","room","workstation",
    "asset_user","division","designation",
    "user_email_id","user_phone_no","asset_custodian",
]
IT_FIELDS = [
    "asset_category","asset_id","device_name","asset_description",
    "make_brand","model","serial_no","purchase_date","operating_system",
    "mac_address","os_installation_date","asset_status","asset_removal_date",
    "asset_installation_date","asset_end_of_support_date","asset_end_of_life_date",
    "amc_warranty_status","aw_expiry_date","critical",
]
NET_FIELDS = [
    "ip_address","port_details","subnet_mask","vlan_id",
    "network_connection_type","edr","edr_reason","uem","uem_reason",
]
REMARK_FIELDS = ["remark"]

ALL_INV_FIELDS = [
    "asset_id","ministry","department","location","block", "floor", "room", "workstation",
    "asset_user","division","designation","user_email_id","user_phone_no","asset_custodian",
    "asset_category","device_name","asset_description","make_brand","model","serial_no",
    "purchase_date","operating_system","ip_address","mac_address","os_installation_date",
    "port_details","subnet_mask","vlan_id","network_connection_type","edr","edr_reason","uem","uem_reason",
    "asset_status","asset_removal_date",
    "asset_installation_date","asset_end_of_support_date","asset_end_of_life_date",
    "amc_warranty_status","aw_expiry_date","critical","remark",
]

DATE_FIELDS = [
    "purchase_date","os_installation_date","asset_installation_date",
    "asset_end_of_support_date","asset_end_of_life_date","asset_removal_date","aw_expiry_date",
]

# Fields checked before a ticket linked to this asset can be closed
CLOSURE_REQUIRED_FIELDS = [
    ("department",     "Department"),
    ("location",       "Location"),
    ("asset_category", "Asset Category"),
    ("device_name",    "Device Name"),
    ("serial_no",      "Serial No."),
    ("operating_system","Operating System"),
    ("mac_address",    "MAC Address"),
    ("ip_address",     "IP Address"),
    ("asset_status",   "Asset Status"),
]

# Dropdown fields that support user-requested values (approved by Admin)
DYNAMIC_DROPDOWN_FIELDS = [
    "ministry","department","location","asset_category",
    "designation","division","network_connection_type",
    "block","floor",
]

# Default seed values for dynamic dropdowns (loaded into DB on first run)
DROPDOWN_SEEDS = {
    "ministry":               ["MeitY","MHA","Finance Ministry","Education Ministry"],
    "department":             ["IT Division","Network Division","Cybersecurity","Administration","Finance","HR"],
    "location":               ["Block A","Block B","Ground Floor","1st Floor","2nd Floor","Server Room"],
    "asset_category":         ["Computer","Laptop","Printer","Router","Switch","CCTV Camera","UPS","Scanner","Server","Other"],
    "designation":            ["Section Officer","Under Secretary","Director","Deputy Secretary","Clerk","System Administrator"],
    "division":               ["Operations","Finance Wing","HR Wing","IT Wing","Legal"],
    "network_connection_type":["LAN","WiFi","Fiber","Leased Line"],
    "block":                  ["Block 1","Block 2","S&T Block","CISF Block"],
    "floor":                  ["Ground Floor","1","2","3","4","5"],
}

def editable_inv_fields(role):
    if role == "admin":            return set(ORG_FIELDS + IT_FIELDS + NET_FIELDS + REMARK_FIELDS)
    if role == "it_support_desk":  return set(ORG_FIELDS + REMARK_FIELDS)
    if role == "it_team":          return set(IT_FIELDS + REMARK_FIELDS)
    if role == "network_team":     return set(NET_FIELDS + REMARK_FIELDS)
    if role == "cybersecurity_team": return set(REMARK_FIELDS)
    return set()

# ── Helpers ───────────────────────────────────────────────────────────────────

def hash_pw(pw):
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()

def new_token():
    return secrets.token_hex(32)

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def safe(v):
    return v if v is not None else ""

def fmt_date(v):
    if not v: return ""
    try:    return datetime.strptime(str(v), "%Y-%m-%d").strftime("%d-%m-%Y")
    except: return str(v)

def parse_date(v):
    if not v or not str(v).strip(): return ""
    v = str(v).strip()
    for fmt in ("%d-%m-%Y","%Y-%m-%d","%d/%m/%Y","%Y/%m/%d"):
        try:    return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except: continue
    return ""

def esc(v):
    return str(v).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")\
                 .replace('"',"&quot;").replace("'","&#39;")

def log_action(action, by_user, detail="", role=""):
    """Centralised audit logger — stores user, role, action, detail, timestamp."""
    try:
        conn = get_db()
        entry = "[{}] {}".format(role, str(detail)[:500]) if role else str(detail)[:550]
        conn.execute("INSERT INTO audit_log(action,by_user,detail) VALUES(?,?,?)",
                     (action, by_user, entry))
        conn.commit(); conn.close()
    except: pass

def next_ticket_id():
    conn = get_db()
    n = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    conn.close()
    return "TKT-{:04d}".format(n + 1)

def next_asset_id():
    conn = get_db()
    row = conn.execute("SELECT asset_id FROM inventory ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()

    if not row or not row["asset_id"]:
        return "AST-0001"

    last = row["asset_id"]
    num = int(last.split("-")[-1]) + 1
    return "AST-" + str(num).zfill(4)

def is_escalated(ticket):
    if ticket["status"] in ("Closed","Completed"): return False
    try:
        upd = datetime.strptime(ticket["updated_at"], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - upd) > timedelta(hours=ESCALATE_HOURS)
    except: return False

def get_escalated_tickets(conn, limit=20):
    """Return active tickets that have exceeded the SLA escalation threshold."""
    tickets = conn.execute(
        "SELECT * FROM tickets WHERE status NOT IN ('Closed','Completed')"
        " ORDER BY updated_at ASC").fetchall()
    return [t for t in tickets if is_escalated(t)][:limit]

def ticket_age_hours(ticket, field="created_at"):
    """Return age of a ticket in hours based on a timestamp field."""
    try:
        ts = datetime.strptime(ticket[field], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - ts).total_seconds() / 3600
    except: return 0

# ── Page: SLA Report (GAP 5) ──────────────────────────────────────────────────

def page_sla_report(user):
    """Dedicated SLA tracking report page for Admin and IT Support Desk."""
    conn = get_db()
    # All tickets with their timing
    all_t = conn.execute(
        "SELECT * FROM tickets ORDER BY created_at DESC LIMIT 200").fetchall()

    # Summaries
    total       = len(all_t)
    closed      = sum(1 for t in all_t if t["status"] == "Closed")
    open_cnt    = sum(1 for t in all_t if t["status"] not in ("Closed","Completed"))
    escalated   = [t for t in all_t if is_escalated(t)]

    # Avg resolution time (only closed tickets with resolved_at)
    resolution_times = []
    for t in all_t:
        if t["status"] == "Closed" and t["resolved_at"] and t["created_at"]:
            try:
                created  = datetime.strptime(t["created_at"],  "%Y-%m-%d %H:%M:%S")
                resolved = datetime.strptime(t["resolved_at"], "%Y-%m-%d %H:%M:%S")
                hrs = (resolved - created).total_seconds() / 3600
                resolution_times.append(hrs)
            except: pass
    avg_hrs = sum(resolution_times) / len(resolution_times) if resolution_times else 0

    # Team breakdown
    team_stats = {}
    for t in all_t:
        dept = t["assigned_dept"] or "Unassigned"
        if dept not in team_stats:
            team_stats[dept] = {"total":0,"closed":0,"open":0,"escalated":0}
        team_stats[dept]["total"] += 1
        if t["status"] == "Closed": team_stats[dept]["closed"] += 1
        elif t["status"] not in ("Closed","Completed"): team_stats[dept]["open"] += 1
        if is_escalated(t): team_stats[dept]["escalated"] += 1

    conn.close()

    # Escalated table
    esc_rows = ""
    for t in escalated:
        try:
            upd = datetime.strptime(t["updated_at"], "%Y-%m-%d %H:%M:%S")
            idle_hrs = int((datetime.now() - upd).total_seconds() / 3600)
        except: idle_hrs = 0
        esc_rows += (
            "<tr>"
            "<td><b><a href='/tickets/view?id={tid}' style='color:#c62828'>{tid}</a></b></td>"
            "<td>{ttl}</td><td>{db}</td><td>{sb}</td>"
            "<td><b style='color:#c62828'>{hrs}h idle</b></td>"
            "<td style='color:#888'>{upd}</td>"
            "</tr>"
        ).format(
            tid=esc(t["ticket_id"]), ttl=esc(t["title"]),
            db=dept_badge(t["assigned_dept"]),
            sb=status_badge(t["status"]),
            hrs=idle_hrs, upd=esc(t["updated_at"][:16])
        )
    if not esc_rows:
        esc_rows = '<tr><td colspan="6" class="empty">No escalated tickets.</td></tr>'

    # Team stats table
    team_rows = ""
    for dept, s in sorted(team_stats.items()):
        team_rows += (
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td>"
            "<td><b style='color:{}' >{}</b></td></tr>"
        ).format(
            dept_badge(dept),
            s["total"], s["open"], s["closed"],
            "#c62828" if s["escalated"] else "#2e7d32",
            s["escalated"] if s["escalated"] else "0"
        )
    if not team_rows:
        team_rows = '<tr><td colspan="5" class="empty">No data.</td></tr>'

    # All tickets table (recent)
    tkt_rows = ""
    for t in all_t[:50]:
        age_h = int(ticket_age_hours(t, "created_at"))
        res_h = ""
        if t["status"] == "Closed" and t["resolved_at"] and t["created_at"]:
            try:
                c = datetime.strptime(t["created_at"],  "%Y-%m-%d %H:%M:%S")
                r = datetime.strptime(t["resolved_at"], "%Y-%m-%d %H:%M:%S")
                res_h = "{:.0f}h".format((r-c).total_seconds()/3600)
            except: pass
        ef = is_escalated(t)
        tkt_rows += (
            "<tr class='{}'>"
            "<td><b><a href='/tickets/view?id={tid}' style='color:#1a3e6f'>{tid}</a></b></td>"
            "<td>{ttl}</td><td>{db}</td><td>{sb}</td>"
            "<td style='color:#888'>{ca}</td>"
            "<td>{aa}</td>"
            "<td>{rh}</td>"
            "<td>{age}h</td>"
            "</tr>"
        ).format(
            "escalated-row" if ef else "",
            tid=esc(t["ticket_id"]), ttl=esc(t["title"][:40]),
            db=dept_badge(t["assigned_dept"]),
            sb=status_badge(t["status"]),
            ca=esc(t["created_at"][:16]),
            aa=esc(t["assigned_at"][:16] if t["assigned_at"] else "-"),
            rh=res_h or ("-" if t["status"]!="Closed" else "-"),
            age=age_h
        )
    if not tkt_rows:
        tkt_rows = '<tr><td colspan="8" class="empty">No tickets.</td></tr>'

    content = (
        '<div class="top-bar"><div class="page-title">SLA Report</div>'
        '<div style="font-size:11px;color:#888">Escalation threshold: {}h &nbsp;|&nbsp; '
        'Generated: {}</div></div>'
        '<div class="stats-grid" style="grid-template-columns:repeat(4,1fr)">'
        '<div class="stat-card"><div class="lbl">Total Tickets</div>'
        '<div class="val">{}</div><div class="sub">All time</div></div>'
        '<div class="stat-card rd"><div class="lbl">Escalated</div>'
        '<div class="val">{}</div><div class="sub">No update &gt; {}h</div></div>'
        '<div class="stat-card gr"><div class="lbl">Closed</div>'
        '<div class="val">{}</div><div class="sub">Resolved tickets</div></div>'
        '<div class="stat-card or"><div class="lbl">Avg Resolution</div>'
        '<div class="val">{:.0f}h</div><div class="sub">Closed tickets only</div></div>'
        '</div>'
        '<div class="card"><div class="card-title" style="color:#c62828">'
        '&#9888; Escalated Tickets (no update in {}h+)</div>'
        '<table><tr><th>Ticket ID</th><th>Title</th><th>Team</th>'
        '<th>Status</th><th>Idle Time</th><th>Last Updated</th></tr>'
        '{}</table></div>'
        '<div class="card"><div class="card-title">Team Performance</div>'
        '<table><tr><th>Team</th><th>Total</th><th>Open</th>'
        '<th>Closed</th><th>Escalated</th></tr>{}</table></div>'
        '<div class="card"><div class="card-title">Recent Tickets (last 50)</div>'
        '<table><tr><th>Ticket ID</th><th>Title</th><th>Team</th><th>Status</th>'
        '<th>Created</th><th>Assigned</th><th>Resolution Time</th><th>Total Age</th></tr>'
        '{}</table></div>'
    ).format(
        ESCALATE_HOURS, datetime.now().strftime("%d %b %Y %I:%M %p"),
        total, len(escalated), ESCALATE_HOURS,
        closed, avg_hrs,
        ESCALATE_HOURS, esc_rows,
        team_rows, tkt_rows
    )
    return wrap_page(content, user, "sla")

# ── Dropdown helpers (Feature 3) ──────────────────────────────────────────────

def get_dropdown_values(field_name):
    """Return list of approved values for a dynamic dropdown field."""
    conn = get_db()
    rows = conn.execute(
        "SELECT value FROM dropdown_values WHERE field_name=? AND status='Approved'"
        " ORDER BY value", (field_name,)).fetchall()
    conn.close()
    return [r["value"] for r in rows]

def build_dropdown(field_name, selected="", include_blank=True, blank_label="-- Select --"):
    """Build <option> tags for a dynamic dropdown field.
    Always appends 'Request New' and 'No Data Available' options.
    """
    values = get_dropdown_values(field_name)
    out = ""
    if include_blank:
        out = '<option value=""{}>{}</option>'.format(
            " selected" if not selected else "", esc(blank_label))
    for v in values:
        out += '<option value="{}"{}>{}</option>'.format(
            esc(v), " selected" if v == selected else "", esc(v))
    # Include "Request New" option
    RN = "Request New"
    out += '<option value="{}"{}>{}</option>'.format(
        esc(RN), " selected" if selected == RN else "", esc(RN))
    # Always include "No Data Available" as the last option
    NA = "No Data Available"
    out += '<option value="{}"{}>{}</option>'.format(
        esc(NA), " selected" if selected == NA else "", esc(NA))
    return out

# ── Inventory lock helpers (Feature 5) ───────────────────────────────────────

def get_lock(asset_id):
    """Return lock row if it exists and has not timed out, else None."""
    conn = get_db()
    lock = conn.execute(
        "SELECT * FROM inventory_locks WHERE asset_id=?", (asset_id,)).fetchone()
    conn.close()
    if not lock: return None
    try:
        locked_at = datetime.strptime(lock["locked_at"], "%Y-%m-%d %H:%M:%S")
        if (datetime.now() - locked_at) > timedelta(minutes=LOCK_TIMEOUT_MINUTES):
            release_lock(asset_id)   # expired — auto release
            return None
    except: pass
    return lock

def acquire_lock(asset_id, team, user_name):
    """Acquire or refresh lock. Returns True on success."""
    conn = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO inventory_locks(asset_id,locked_by_team,locked_by_user,locked_at)"
            " VALUES(?,?,?,?)", (asset_id, team, user_name, now))
        conn.commit(); conn.close(); return True
    except: conn.close(); return False

def release_lock(asset_id):
    """Release edit lock for an asset."""
    try:
        conn = get_db()
        conn.execute("DELETE FROM inventory_locks WHERE asset_id=?", (asset_id,))
        conn.commit(); conn.close()
    except: pass

def user_lock_team(role):
    """Return the team name used for locking, based on user role."""
    return {
        "admin": "Admin", "it_support_desk": "IT Support Desk",
        "it_team": "IT Team", "network_team": "Network Team",
        "cybersecurity_team": "Cybersecurity Team",
    }.get(role, role)

# ── Ticket closure validation (Feature 7) ────────────────────────────────────

def check_closure_requirements(ticket, conn):
    """
    Returns (ok: bool, errors: list[str]).
    Checks cybersecurity verification + inventory completeness.
    """
    errors = []
    # Cybersecurity verification must be set
    if not ticket["cyber_verified"]:
        errors.append("Cybersecurity verification checkbox has not been confirmed.")
    # If ticket is linked to an asset, check mandatory fields
    if ticket["asset_id_ref"]:
        asset = conn.execute(
            "SELECT * FROM inventory WHERE asset_id=?",
            (ticket["asset_id_ref"],)).fetchone()
        if asset:
            for field, label in CLOSURE_REQUIRED_FIELDS:
                if not safe(asset[field]).strip():
                    errors.append(
                        "Inventory field '{}' is empty for asset {}.".format(
                            label, ticket["asset_id_ref"]))
        else:
            errors.append("Linked asset '{}' not found in inventory.".format(
                ticket["asset_id_ref"]))
    return len(errors) == 0, errors

# ── Expiry alert helper (Feature 9) ──────────────────────────────────────────

def get_expiry_alerts(conn):
    """
    Return list of dicts describing assets expiring within EXPIRY_ALERT_DAYS.
    Each dict: {asset_id, device_name, field_label, expiry_date, days_left}
    """
    alerts = []
    today   = date.today()
    cutoff  = today + timedelta(days=EXPIRY_ALERT_DAYS)
    rows = conn.execute(
        "SELECT asset_id, device_name, department,"
        " asset_end_of_support_date, asset_end_of_life_date, aw_expiry_date"
        " FROM inventory WHERE asset_status='Active'").fetchall()
    for r in rows:
        for db_field, label in [
            ("asset_end_of_support_date", "End of Support"),
            ("asset_end_of_life_date",    "End of Life"),
            ("aw_expiry_date",            "AMC/Warranty Expiry"),
        ]:
            val = safe(r[db_field])
            if not val: continue
            try:
                d = datetime.strptime(val, "%Y-%m-%d").date()
                days_left = (d - today).days
                if 0 <= days_left <= EXPIRY_ALERT_DAYS:
                    alerts.append({
                        "asset_id":   r["asset_id"],
                        "device_name": r["device_name"] or "-",
                        "department":  r["department"] or "-",
                        "field_label": label,
                        "expiry_date": fmt_date(val),
                        "days_left":   days_left,
                    })
            except: continue
    alerts.sort(key=lambda x: x["days_left"])
    return alerts

# ── CSV column synonyms ───────────────────────────────────────────────────────

SYNONYMS = {
    "assetid":"asset_id","asset_no":"asset_id","assetno":"asset_id","id":"asset_id",
    "ministry":"ministry","dept":"department","depart":"department",
    "location":"location","block":"location","room":"location",
    "assetuser":"asset_user","user":"asset_user","assignedto":"asset_user",
    "division":"division","div":"division","designation":"designation","desig":"designation",
    "useremail":"user_email_id","email":"user_email_id","emailid":"user_email_id",
    "userphone":"user_phone_no","phone":"user_phone_no","mobile":"user_phone_no",
    "phoneno":"user_phone_no","custodian":"asset_custodian","assetcustodian":"asset_custodian",
    "assetcategory":"asset_category","category":"asset_category","cat":"asset_category",
    "devicename":"device_name","device":"device_name","name":"device_name",
    "assetdescription":"asset_description","description":"asset_description","desc":"asset_description",
    "makebrand":"make_brand","brand":"make_brand","make":"make_brand","manufacturer":"make_brand",
    "model":"model","modelno":"model",
    "serialno":"serial_no","serialnumber":"serial_no","serial":"serial_no","sno":"serial_no",
    "purchasedate":"purchase_date","dateofpurchase":"purchase_date",
    "os":"operating_system","operatingsystem":"operating_system",
    "ip":"ip_address","ipaddress":"ip_address","ipaddr":"ip_address",
    "mac":"mac_address","macaddress":"mac_address","macaddr":"mac_address",
    "osinstalldate":"os_installation_date","osinstallationdate":"os_installation_date",
    "portdetails":"port_details","port":"port_details",
    "subnetmask":"subnet_mask","subnet":"subnet_mask","mask":"subnet_mask",
    "vlanid":"vlan_id","vlan":"vlan_id",
    "networkconnectiontype":"network_connection_type","networktype":"network_connection_type",
    "edr":"edr","uem":"uem",
    "assetstatus":"asset_status","status":"asset_status","state":"asset_status",
    "removaldate":"asset_removal_date","installationdate":"asset_installation_date",
    "endofsupportdate":"asset_end_of_support_date","eos":"asset_end_of_support_date",
    "endoflifedate":"asset_end_of_life_date","eol":"asset_end_of_life_date",
    "amcwarrantystatus":"amc_warranty_status","warrantytype":"amc_warranty_status",
    "awexpirydate":"aw_expiry_date","warrantyexpiry":"aw_expiry_date","expirydate":"aw_expiry_date",
    "critical":"critical","criticality":"critical",
    "remark":"remark","remarks":"remark","note":"remark","notes":"remark",
}
MANDATORY_FIELDS = ["asset_id","asset_category","device_name","asset_status"]

def normalize_col(col):
    return col.lower().strip().replace(" ","").replace("_","").replace("-","").replace("/","")

def map_csv_columns(headers):
    mapping = {}
    for h in headers:
        nrm = normalize_col(h)
        if nrm in SYNONYMS:
            mapping[h] = SYNONYMS[nrm]
        else:
            matched = next((f for f in ALL_INV_FIELDS if normalize_col(f)==nrm), None)
            mapping[h] = matched
    return mapping

# ── Database initialisation ───────────────────────────────────────────────────

def init_db():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            email      TEXT UNIQUE NOT NULL,
            password   TEXT NOT NULL,
            role       TEXT NOT NULL DEFAULT 'it_team',
            active     INTEGER DEFAULT 1,
            created_at TEXT DEFAULT(datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS inventory(
            id                        INTEGER PRIMARY KEY AUTOINCREMENT,
            asset_id                  TEXT UNIQUE NOT NULL,
            ministry                  TEXT,
            department                TEXT,
            location                  TEXT,
            asset_user                TEXT,
            division                  TEXT,
            designation               TEXT,
            user_email_id             TEXT,
            user_phone_no             TEXT,
            asset_custodian           TEXT,
            asset_category            TEXT,
            device_name               TEXT,
            asset_description         TEXT,
            make_brand                TEXT,
            model                     TEXT,
            serial_no                 TEXT,
            purchase_date             TEXT,
            operating_system          TEXT,
            ip_address                TEXT,
            mac_address               TEXT,
            os_installation_date      TEXT,
            port_details              TEXT,
            subnet_mask               TEXT,
            vlan_id                   TEXT,
            network_connection_type   TEXT,
            edr                       TEXT,
            edr_reason                TEXT,
            uem                       TEXT,
            uem_reason                TEXT,
            asset_status              TEXT DEFAULT 'Active',
            asset_removal_date        TEXT,
            asset_installation_date   TEXT,
            asset_end_of_support_date TEXT,
            asset_end_of_life_date    TEXT,
            amc_warranty_status       TEXT,
            aw_expiry_date            TEXT,
            critical                  TEXT DEFAULT 'N',
            remark                    TEXT,
            created_at                TEXT DEFAULT(datetime('now','localtime')),
            updated_at                TEXT DEFAULT(datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS tickets(
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id        TEXT UNIQUE NOT NULL,
            title            TEXT NOT NULL,
            description      TEXT,
            ticket_type      TEXT DEFAULT 'General',
            priority         TEXT DEFAULT 'Normal',
            raised_by        TEXT NOT NULL,
            raised_by_role   TEXT,
            assigned_dept    TEXT,
            assigned_team    TEXT DEFAULT 'IT Help Desk',
            pending_team     TEXT,
            asset_id_ref     TEXT,
            status           TEXT DEFAULT 'Open',
            location         TEXT,
            resolution_notes TEXT,
            cyber_verified   INTEGER DEFAULT 0,
            created_at       TEXT DEFAULT(datetime('now','localtime')),
            assigned_at      TEXT,
            updated_at       TEXT DEFAULT(datetime('now','localtime')),
            completed_at     TEXT,
            resolved_at      TEXT
        );

        CREATE TABLE IF NOT EXISTS ticket_history(
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id    TEXT NOT NULL,
            action       TEXT NOT NULL,
            from_team    TEXT,
            to_team      TEXT,
            remarks      TEXT,
            performed_by TEXT,
            ts           TEXT DEFAULT(datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS audit_log(
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      TEXT DEFAULT(datetime('now','localtime')),
            action  TEXT,
            by_user TEXT,
            detail  TEXT
        );

        -- Feature 3: Dropdown Approval System
        CREATE TABLE IF NOT EXISTS dropdown_values(
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            field_name     TEXT NOT NULL,
            value          TEXT NOT NULL,
            status         TEXT DEFAULT 'Pending',
            requested_by   TEXT,
            requested_role TEXT,
            approved_by    TEXT,
            created_at     TEXT DEFAULT(datetime('now','localtime')),
            updated_at     TEXT DEFAULT(datetime('now','localtime')),
            UNIQUE(field_name, value)
        );

        -- Feature 4: Draft System
        CREATE TABLE IF NOT EXISTS inventory_drafts(
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_name   TEXT NOT NULL,
            team         TEXT NOT NULL,
            asset_id_ref TEXT,
            created_by   TEXT NOT NULL,
            updated_by   TEXT,
            data_json    TEXT NOT NULL,
            created_at   TEXT DEFAULT(datetime('now','localtime')),
            updated_at   TEXT DEFAULT(datetime('now','localtime'))
        );

        -- Feature 5: Inventory Lock System
        CREATE TABLE IF NOT EXISTS inventory_locks(
            asset_id        TEXT PRIMARY KEY,
            locked_by_team  TEXT NOT NULL,
            locked_by_user  TEXT NOT NULL,
            locked_at       TEXT NOT NULL
        );
    """)

    # Migrate edr_reason column if missing
    existing_cols = [r[1] for r in conn.execute("PRAGMA table_info(inventory)").fetchall()]
    if "edr_reason" not in existing_cols:
        try: conn.execute("ALTER TABLE inventory ADD COLUMN edr_reason TEXT")
        except: pass

    # Migrate uem_reason column if missing
    if "uem_reason" not in existing_cols:
        try: conn.execute("ALTER TABLE inventory ADD COLUMN uem_reason TEXT")
        except: pass

    # Migrate existing tickets table if cyber_verified column is missing
    existing_cols = [r[1] for r in conn.execute("PRAGMA table_info(tickets)").fetchall()]
    if "cyber_verified" not in existing_cols:
        try: conn.execute("ALTER TABLE tickets ADD COLUMN cyber_verified INTEGER DEFAULT 0")
        except: pass

    # Migrate assigned_team column if missing
    existing_cols = [r[1] for r in conn.execute("PRAGMA table_info(tickets)").fetchall()]
    if "assigned_team" not in existing_cols:
        try: conn.execute("ALTER TABLE tickets ADD COLUMN assigned_team TEXT DEFAULT 'IT Help Desk'")
        except: pass
        try:
            conn.execute("UPDATE tickets SET assigned_team='IT Team' WHERE assigned_team IS NULL OR assigned_team='' AND assigned_dept='IT'")
            conn.execute("UPDATE tickets SET assigned_team='Network Team' WHERE assigned_team IS NULL OR assigned_team='' AND assigned_dept='Network'")
            conn.execute("UPDATE tickets SET assigned_team='Cybersecurity Team' WHERE assigned_team IS NULL OR assigned_team='' AND assigned_dept='Security'")
            conn.execute("UPDATE tickets SET assigned_team='IT Help Desk' WHERE assigned_team IS NULL OR assigned_team=''")
        except: pass

    # GAP 3: Migrate requestor detail columns (pre-ticket Step 1 form)
    req_migrations = [
        ("req_ministry",     "TEXT"),
        ("req_department",   "TEXT"),
        ("req_location",     "TEXT"),
        ("req_asset_user",   "TEXT"),
        ("req_division",     "TEXT"),
        ("req_designation",  "TEXT"),
        ("req_user_email",   "TEXT"),
        ("req_user_phone",   "TEXT"),
        ("req_custodian",    "TEXT"),
    ]
    existing_cols = [r[1] for r in conn.execute("PRAGMA table_info(tickets)").fetchall()]
    for col, typ in req_migrations:
        if col not in existing_cols:
            try: conn.execute("ALTER TABLE tickets ADD COLUMN {} {}".format(col, typ))
            except: pass

    # Create default admin user if none exists
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        conn.execute("INSERT INTO users(name,email,password,role) VALUES(?,?,?,?)",
                     ("Administrator","admin@office.local",hash_pw("Admin@1234"),"admin"))

    # Seed approved dropdown values if table is empty
    if conn.execute("SELECT COUNT(*) FROM dropdown_values").fetchone()[0] == 0:
        for field, values in DROPDOWN_SEEDS.items():
            for val in values:
                try:
                    conn.execute(
                        "INSERT INTO dropdown_values(field_name,value,status,requested_by)"
                        " VALUES(?,?,'Approved','system')", (field, val))
                except: pass

    conn.commit(); conn.close()

# ── Daily backup ──────────────────────────────────────────────────────────────

def run_backup():
    try:
        today = date.today().strftime("%Y%m%d")
        dest  = os.path.join(BACKUP_DIR, "office_data_{}.db".format(today))
        if not os.path.exists(dest): shutil.copy2(DB_FILE, dest)
        cutoff = date.today().replace(year=date.today().year - RETENTION_YEARS)
        for f in os.listdir(BACKUP_DIR):
            if f.startswith("office_data_") and f.endswith(".db"):
                try:
                    d = datetime.strptime(f[12:20],"%Y%m%d").date()
                    if d < cutoff: os.remove(os.path.join(BACKUP_DIR, f))
                except: pass
    except: pass

def schedule_backup():
    run_backup()
    t = threading.Timer(86400, schedule_backup)
    t.daemon = True; t.start()

# ── CSS ───────────────────────────────────────────────────────────────────────

CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:Arial,sans-serif;background:#f0f4f8;color:#333;font-size:14px}
a{text-decoration:none;color:inherit}
.navbar{background:#1a3e6f;color:#fff;padding:0 20px;display:flex;align-items:center;
  height:54px;position:sticky;top:0;z-index:100;box-shadow:0 2px 8px rgba(0,0,0,.3)}
.brand{font-size:14px;font-weight:bold;flex:1;line-height:1.2}
.brand span{font-size:10px;color:#90b4d8;display:block;font-weight:normal}
.nav-links a{color:#cce0f5;padding:6px 10px;border-radius:5px;font-size:12px;
  display:inline-block;transition:background .2s}
.nav-links a:hover,.nav-links a.active{background:rgba(255,255,255,.18);color:#fff}
.nav-user{margin-left:12px;font-size:11px;color:#90b4d8;white-space:nowrap}
.nav-user a{color:#ff8c69;margin-left:6px}
.container{max-width:1280px;margin:20px auto;padding:0 16px}
.page-title{font-size:19px;font-weight:bold;color:#1a3e6f}
.top-bar{display:flex;justify-content:space-between;align-items:center;
  margin-bottom:16px;flex-wrap:wrap;gap:10px}
.top-bar-right{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.stats-grid{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:20px}
.stat-card{background:#fff;border-radius:10px;padding:16px;
  border-left:4px solid #1a3e6f;box-shadow:0 1px 4px rgba(0,0,0,.08)}
.stat-card .lbl{font-size:10px;color:#888;text-transform:uppercase;letter-spacing:.4px}
.stat-card .val{font-size:26px;font-weight:bold;color:#1a3e6f;margin:3px 0}
.stat-card .sub{font-size:10px;color:#aaa}
.or{border-left-color:#e07b39!important}.or .val{color:#e07b39!important}
.gr{border-left-color:#2e7d32!important}.gr .val{color:#2e7d32!important}
.rd{border-left-color:#c62828!important}.rd .val{color:#c62828!important}
.am{border-left-color:#f9a825!important}.am .val{color:#f9a825!important}
.pu{border-left-color:#6a1b9a!important}.pu .val{color:#6a1b9a!important}
.card{background:#fff;border-radius:10px;padding:18px;margin-bottom:18px;
  box-shadow:0 1px 4px rgba(0,0,0,.08);overflow-x:auto}
.card-title{font-size:13px;font-weight:bold;color:#1a3e6f;margin-bottom:11px;
  border-bottom:2px solid #e8f0fe;padding-bottom:7px;
  display:flex;justify-content:space-between;align-items:center}
table{width:100%;border-collapse:collapse;min-width:520px}
th{background:#1a3e6f;color:#fff;padding:8px 10px;text-align:left;
  font-weight:600;font-size:11px;white-space:nowrap}
td{padding:7px 10px;border-bottom:1px solid #eee;vertical-align:middle;font-size:12px}
tr:hover td{background:#f5f8ff}
tr:last-child td{border-bottom:none}
.badge{display:inline-block;padding:2px 8px;border-radius:20px;
  font-size:10px;font-weight:700;white-space:nowrap}
.b-open{background:#fde8e8;color:#c62828}
.b-assigned{background:#e8eaf6;color:#3949ab}
.b-inprogress{background:#fff3e0;color:#e07b39}
.b-pending{background:#fce4ec;color:#880e4f}
.b-completed{background:#e0f2f1;color:#00695c}
.b-closed{background:#e8f5e9;color:#2e7d32}
.b-active{background:#e8f5e9;color:#2e7d32}
.b-removed{background:#fde8e8;color:#c62828}
.b-it{background:#e3f2fd;color:#1565c0}
.b-network{background:#e8f5e9;color:#2e7d32}
.b-security{background:#fff3e0;color:#e07b39}
.b-admin{background:#1a3e6f;color:#fff}
.b-it-support-desk{background:#4a148c;color:#fff}
.b-it-team{background:#0d47a1;color:#fff}
.b-network-team{background:#1b5e20;color:#fff}
.b-cybersecurity-team{background:#e65100;color:#fff}
.b-normal{background:#f5f5f5;color:#666}
.b-high{background:#fde8e8;color:#c62828}
.b-urgent{background:#c62828;color:#fff}
.b-y{background:#fde8e8;color:#c62828}
.b-n{background:#f5f5f5;color:#888}
.b-a{background:#e3f2fd;color:#1565c0}
.b-w{background:#e8f5e9;color:#2e7d32}
.b-approved{background:#e8f5e9;color:#2e7d32}
.b-pending-dd{background:#fff8e1;color:#f57f17}
.b-rejected{background:#fde8e8;color:#c62828}
.b-draft{background:#e8eaf6;color:#283593}
.b-locked{background:#fce4ec;color:#880e4f}
.escalated-row td{background:#fff8f0!important}
.escalated-badge{background:#ff6d00;color:#fff;font-size:10px;
  padding:1px 6px;border-radius:10px;margin-left:3px}
.btn{display:inline-block;padding:7px 14px;border-radius:6px;font-size:12px;
  font-weight:700;cursor:pointer;border:none;font-family:Arial;
  transition:all .2s;text-align:center;white-space:nowrap}
.btn-p{background:#1a3e6f;color:#fff}.btn-p:hover{background:#0f2a4f}
.btn-s{background:#2e7d32;color:#fff}.btn-s:hover{background:#1b5e20}
.btn-d{background:#c62828;color:#fff}.btn-d:hover{background:#8b0000}
.btn-o{background:#fff;color:#1a3e6f;border:1px solid #1a3e6f}
.btn-o:hover{background:#e8f0fe}
.btn-am{background:#e65100;color:#fff}.btn-am:hover{background:#bf360c}
.btn-pu{background:#6a1b9a;color:#fff}.btn-pu:hover{background:#4a148c}
.btn-sm{padding:3px 8px;font-size:11px}
.ro-field{background:#f8f9fa!important;color:#777!important;cursor:not-allowed}
.form-section{margin-bottom:16px}
.form-section-title{font-size:11px;font-weight:bold;color:#fff;
  background:#1a3e6f;padding:6px 11px;border-radius:5px;margin-bottom:9px;
  display:flex;justify-content:space-between;align-items:center}
.form-section-owner{font-size:10px;background:rgba(255,255,255,.2);
  padding:1px 7px;border-radius:10px}
.form-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:11px}
.form-grid-2{display:grid;grid-template-columns:1fr 1fr;gap:11px}
.fg{margin-bottom:0}
.fg label{display:block;font-size:11px;color:#555;margin-bottom:3px;font-weight:700}
.fg input,.fg select,.fg textarea{width:100%;padding:7px 9px;
  border:1px solid #ccc;border-radius:5px;font-size:12px;font-family:Arial;
  transition:border-color .2s}
.fg input:focus,.fg select:focus,.fg textarea:focus{outline:none;
  border-color:#1a3e6f;box-shadow:0 0 0 3px rgba(26,62,111,.1)}
.fg.full{grid-column:1/-1}
.req{color:#c62828}
.alert{padding:9px 13px;border-radius:6px;margin-bottom:12px;font-size:12px}
.al-ok{background:#e8f5e9;color:#2e7d32;border:1px solid #a5d6a7}
.al-er{background:#fde8e8;color:#c62828;border:1px solid #ef9a9a}
.al-wa{background:#fff8e1;color:#f57f17;border:1px solid #ffe082}
.al-in{background:#e3f2fd;color:#1565c0;border:1px solid #90caf9}
.modal-bg{display:none;position:fixed;top:0;left:0;right:0;bottom:0;
  background:rgba(0,0,0,.6);z-index:200;align-items:flex-start;
  justify-content:center;overflow-y:auto;padding:14px}
.modal-bg.open{display:flex}
.modal{background:#fff;border-radius:12px;padding:22px;width:100%;
  max-width:960px;margin:auto}
.modal h2{font-size:14px;color:#1a3e6f;margin-bottom:14px;padding-bottom:8px;
  border-bottom:2px solid #e8f0fe}
.login-wrap{min-height:100vh;display:flex;align-items:center;
  justify-content:center;background:#1a3e6f}
.login-box{background:#fff;border-radius:14px;padding:36px;width:100%;max-width:420px}
.login-logo{text-align:center;margin-bottom:22px}
.login-logo .lt{font-size:16px;font-weight:bold;color:#1a3e6f;margin-top:8px}
.login-logo .ls{font-size:11px;color:#888;margin-top:2px}
.filter-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.filter-bar select,.filter-bar input{padding:6px 8px;border:1px solid #ccc;
  border-radius:5px;font-size:12px;font-family:Arial}
.empty{text-align:center;padding:32px;color:#aaa;font-size:13px}
.sla-ok{color:#2e7d32;font-size:10px}
.sla-warn{color:#c62828;font-size:10px;font-weight:bold}
.ro-notice{font-size:11px;color:#e07b39;padding:6px 10px;
  background:#fff8e1;border-radius:5px;margin-bottom:10px;border:1px solid #ffe082}
.timeline{list-style:none;padding:0;margin:0}
.timeline li{padding:8px 0 8px 24px;border-left:2px solid #e8f0fe;
  margin-left:8px;position:relative;font-size:12px}
.timeline li:before{content:'';width:10px;height:10px;background:#1a3e6f;
  border-radius:50%;position:absolute;left:-6px;top:12px}
.timeline li.tl-close:before{background:#2e7d32}
.timeline li.tl-pending:before{background:#880e4f}
.alert-row{background:#fff8e1!important}
.alert-row td{color:#8b4513}
.expiry-urgent td{background:#fde8e8!important}
.verify-box{background:#e8f5e9;border:2px solid #2e7d32;border-radius:8px;
  padding:12px 16px;margin:12px 0}
.verify-box label{font-size:13px;font-weight:bold;color:#2e7d32;cursor:pointer}
.draft-card{border:1px solid #c5cae9;border-radius:8px;padding:12px;
  margin-bottom:10px;background:#f3f4fb}
.lock-banner{background:#fce4ec;border:1px solid #f48fb1;border-radius:6px;
  padding:10px 14px;margin-bottom:14px;font-size:12px;color:#880e4f}
@media print{
  .navbar,.top-bar-right,.btn,.filter-bar,form,.modal-bg,
  .nav-links,.nav-user,.al-ok,.al-er,.al-wa{display:none!important}
  body{background:#fff}
  .container{margin:0;padding:0;max-width:100%}
  .card{box-shadow:none;border:1px solid #ccc}
}
@media(max-width:900px){.stats-grid{grid-template-columns:repeat(3,1fr)}}
@media(max-width:600px){
  .stats-grid{grid-template-columns:1fr 1fr}
  .form-grid{grid-template-columns:1fr 1fr}
  .nav-links a{padding:4px 6px;font-size:11px}
}
@media(max-width:440px){
  .stats-grid{grid-column:1fr}
  .form-grid,.form-grid-2{grid-template-columns:1fr}
  .nav-links{display:none}
}
"""

JS = """
function openModal(id){document.getElementById(id).classList.add('open')}
function closeModal(id){document.getElementById(id).classList.remove('open')}
window.onclick=function(e){
  document.querySelectorAll('.modal-bg.open').forEach(function(m){
    if(e.target===m)m.classList.remove('open')
  })
}
function fillTicketUpdate(data){
  for(var k in data){
    var el=document.getElementById('tu_'+k);
    if(!el)continue;
    if(el.tagName==='SELECT'){
      for(var i=0;i<el.options.length;i++){
        if(el.options[i].value===data[k]){el.selectedIndex=i;break}
      }
    }else{el.value=data[k];}
  }
  toggleCyberBox();
}
function toggleCyberBox(){
  var sel=document.getElementById('tu_status');
  var box=document.getElementById('cyber_verify_box');
  if(!sel||!box)return;
  box.style.display=(sel.value==='Closed')?'block':'none';
}
function fillInvEdit(data){
  for(var k in data){
    var el=document.getElementById('e_'+k);
    if(!el||el.readOnly||el.disabled)continue;
    if(el.tagName==='SELECT'){
      for(var i=0;i<el.options.length;i++){
        if(el.options[i].value===data[k]){el.selectedIndex=i;break}
      }
    }else{el.value=data[k];}
  }
}
function updateReqLocation(){
  var parts=[];
  ['req_block','req_floor','req_room','req_workstation'].forEach(function(name){
    var el=document.querySelector('[name="'+name+'"]');
    if(el && el.value.trim()) parts.push(el.value.trim());
  });
  var hidden=document.getElementById('req_location_hidden');
  if(hidden) hidden.value = parts.join(' - ');
}
function fillUser(u){
  var setField=function(name,value){
    var el=document.querySelector('[name="'+name+'"]');
    if(el) el.value = value || "";
  };
  setField('req_ministry', u.ministry);
  setField('req_department', u.department);
  setField('req_block', u.block);
  setField('req_floor', u.floor);
  setField('req_room', u.room);
  setField('req_workstation', u.workstation);
  setField('req_asset_user', u.name);
  setField('req_division', u.division);
  setField('req_designation', u.designation);
  setField('req_user_email', u.email);
  setField('req_user_phone', u.phone);
  setField('req_custodian', u.custodian);
  updateReqLocation();
  var list=document.getElementById('search_results');
  if(list) list.innerHTML='';
}
function searchUsers(q){
  console.log('search triggered', q);
  var list=document.getElementById('search_results');
  if(!list) return;
  var section=document.getElementById('requestor_section');
  if(section && q && q.length >= 2){ section.style.display = 'block'; }
  if(!q || q.length < 2){ list.innerHTML=''; return; }
  fetch('/api/users/search?q='+encodeURIComponent(q))
    .then(function(res){ return res.json(); })
    .then(function(data){
      list.innerHTML='';
      if(!data || !data.length){
        var no=document.createElement('div');
        no.style.padding='8px 10px';
        no.style.color='#555';
        no.style.fontSize='13px';
        no.textContent='No users found.';
        list.appendChild(no);
        return;
      }
      data.forEach(function(u){
        var row=document.createElement('div');
        row.style.cursor='pointer';
        row.style.padding='8px 10px';
        row.style.borderBottom='1px solid #e0e0e0';
        row.style.fontSize='13px';
        row.textContent = (u.name || '') + ' (' + (u.email || '') + ')' + (u.phone ? ' ' + u.phone : '');
        row.addEventListener('click', function(){ fillUser(u); });
        list.appendChild(row);
      });
    }).catch(function(){ list.innerHTML=''; });
}
/* GAP 8: Asset removal date client-side validation */
function checkRemovalDate(){
  var st=document.querySelector('select[name="asset_status"]');
  var rd=document.querySelector('input[name="asset_removal_date"]');
  if(!st||!rd)return true;
  if(st.value==='Removed'&&!rd.value.trim()){
    alert('Asset Removal Date is mandatory when Asset Status is set to Removed.');
    rd.focus(); rd.style.border='2px solid #c62828'; return false;
  }
  rd.style.border=''; return true;
}
document.addEventListener('DOMContentLoaded',function(){
  var st=document.querySelector('select[name="asset_status"]');
  if(st) st.addEventListener('change',function(){
    var rd=document.querySelector('input[name="asset_removal_date"]');
    if(!rd)return;
    var lbl=rd.previousElementSibling;
    if(st.value==='Removed'){
      rd.style.border='2px solid #e07b39';
      if(lbl) lbl.innerHTML=lbl.innerHTML.replace(' *','')+'<span style="color:#c62828"> *</span>';
    } else {
      rd.style.border='';
    }
  });
  var search=document.getElementById('user_search');
  if(search) search.addEventListener('input', function(){ searchUsers(this.value); });
  ['req_block','req_floor','req_room','req_workstation'].forEach(function(name){
    var el=document.querySelector('[name="'+name+'"]');
    if(el) el.addEventListener('input', updateReqLocation);
  });
});
/* GAP 7: Workflow guidance per ticket type */
var WORKFLOW_HINTS={
  'New Installation':'Suggested flow: IT Team &rarr; Network Team &rarr; Cybersecurity &rarr; Close',
  'Format':'Suggested flow: IT Team &rarr; Network Team &rarr; Cybersecurity &rarr; Close',
  'Relocation':'Suggested flow: Network Team &rarr; IT Team &rarr; Cybersecurity &rarr; Close',
  'Cybersecurity':'Suggested flow: Cybersecurity Team &rarr; Close',
  'General':'Assign to the appropriate team as needed'
};
function updateWorkflowHint(){
  var sel=document.getElementById('ticket_type_sel');
  var hint=document.getElementById('workflow_hint');
  if(!sel||!hint)return;
  hint.innerHTML=WORKFLOW_HINTS[sel.value]||'';
  hint.style.display=sel.value?'block':'none';
}
/* GAP 9: Pre-ticket requestor section toggle */
function toggleRequestorSection(){
  var sec=document.getElementById('requestor_section');
  if(sec) sec.style.display=(sec.style.display==='none'?'block':'none');
}
"""

# ── HTML primitives ───────────────────────────────────────────────────────────

def wrap_page(content, user, active=""):
    links = [
        ("dashboard",  "/dashboard",  "Dashboard"),
        ("inventory",  "/inventory",  "Inventory"),
        ("tickets",    "/tickets",    "Tickets"),
    ]
    if user["role"] == "admin":
        links += [
            ("users",     "/users",     "Users"),
            ("dropdowns", "/dropdowns", "Dropdowns"),
            ("sla",       "/sla",       "SLA Report"),
            ("log",       "/log",       "Activity Log"),
        ]
    elif user["role"] == "it_support_desk":
        links += [
            ("sla", "/sla", "SLA Report"),
            ("log", "/log", "Activity Log"),
        ]

    nav = "".join(
        '<a href="{}" class="{}">{}</a>'.format(
            href, "active" if active==k else "", lbl)
        for k, href, lbl in links)

    rcls = "b-" + user["role"].replace("_","-")
    return (
        '<!DOCTYPE html><html lang="en"><head>'
        '<meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Office Management System</title>'
        '<style>{css}</style></head><body>'
        '<nav class="navbar">'
        '<div class="brand">Office Management System'
        '<span>Government of India &mdash; Internal Use Only</span></div>'
        '<div class="nav-links">{nav}</div>'
        '<div class="nav-user">'
        '<span class="badge {rcls}">{rname}</span>&nbsp;{uname}'
        '&nbsp;<a href="/change_password">&#128272;</a>'
        '&nbsp;<a href="/logout">Logout</a></div>'
        '</nav>'
        '<div class="container">{content}</div>'
        '<script>{js}</script></body></html>'
    ).format(
        css=CSS, js=JS, nav=nav,
        rcls=rcls, rname=esc(role_display(user["role"])),
        uname=esc(user["name"]), content=content)

def login_page(error=""):
    err = '<div class="alert al-er">{}</div>'.format(esc(error)) if error else ""
    return (
        '<!DOCTYPE html><html><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Login</title><style>{}</style></head><body>'
        '<div class="login-wrap"><div class="login-box">'
        '<div class="login-logo"><div style="font-size:44px">&#127988;</div>'
        '<div class="lt">Office Management System</div>'
        '<div class="ls">Government of India &mdash; Internal Use Only</div>'
        '</div>{}'
        '<form method="POST" action="/login">'
        '<div class="fg" style="margin-bottom:11px"><label>Email Address</label>'
        '<input type="email" name="email" required autofocus placeholder="your@office.local"></div>'
        '<div class="fg" style="margin-bottom:16px"><label>Password</label>'
        '<input type="password" name="password" required placeholder="Enter password"></div>'
        '<button type="submit" class="btn btn-p"'
        ' style="width:100%;padding:11px;font-size:14px">Sign In</button></form>'
        '<p style="text-align:center;margin-top:12px;font-size:11px;color:#aaa">'
        'Default: admin@office.local / Admin@1234</p>'
        '</div></div></body></html>'
    ).format(CSS, err)

def alert(msg, kind="ok"):
    return '<div class="alert al-{}">{}</div>'.format(kind, msg) if msg else ""

def sel_opts(options, selected=""):
    out = ""
    for o in options:
        v, l = (o, o) if isinstance(o, str) else o
        s = " selected" if str(v) == str(selected) else ""
        out += '<option value="{}"{}>{}</option>'.format(esc(v), s, esc(l))
    return out

def status_badge(st):
    cls = {
        "Open":"b-open","Assigned":"b-assigned","In Progress":"b-inprogress",
        "Pending":"b-pending","Completed":"b-completed","Closed":"b-closed",
    }.get(st,"b-normal")
    return "<span class='badge {}'>{}</span>".format(cls, esc(st))

def dept_badge(d):
    cls = {"IT":"b-it","Network":"b-network","Security":"b-security"}.get(d,"b-normal")
    return "<span class='badge {}'>{}</span>".format(cls, esc(d or "-"))

def prio_badge(p):
    cls = {"Normal":"b-normal","High":"b-high","Urgent":"b-urgent"}.get(p,"b-normal")
    return "<span class='badge {}'>{}</span>".format(cls, esc(p))

def type_badge(t):
    cls = {
        "New Installation":"b-assigned","Format":"b-pending",
        "Relocation":"b-inprogress","Cybersecurity":"b-security","General":"b-normal",
    }.get(t,"b-normal")
    return "<span class='badge {}'>{}</span>".format(cls, esc(t or "General"))

def asset_status_badge(s):
    cls = {"Active":"b-active","Removed":"b-removed"}.get(s,"b-normal")
    return "<span class='badge {}'>{}</span>".format(cls, esc(s))

def team_badge(team):
    """Display team name with appropriate color badge."""
    cls = {
        "IT Help Desk":"b-it","IT Team":"b-it",
        "Network Team":"b-network","Cybersecurity Team":"b-security"
    }.get(team,"b-normal")
    return "<span class='badge {}'>{}</span>".format(cls, esc(team or "Unassigned"))

# ── Inventory form (role-aware, with dynamic dropdowns) ───────────────────────

def inv_form(data, user_role, action, submit_label="Save", hidden=None,
             cancel_url="/inventory", show_draft_btn=False, is_locked=False):
    """
    Render the full inventory form.
    - Respects field-level RBAC (read-only fields for non-owners).
    - Dynamic dropdowns from dropdown_values table.
    - Optional draft save button for IT/Network teams.
    """
    d        = data or {}
    # Split location into parts for edit form
    loc = d.get("location","")
    parts = [p.strip() for p in loc.split("-")]

    if len(parts) > 0: d["block"] = parts[0]
    if len(parts) > 1: d["floor"] = parts[1]
    if len(parts) > 2: d["room"] = parts[2]
    if len(parts) > 3: d["workstation"] = parts[3]
    editable = editable_inv_fields(user_role)

    def fa(name):
        return "" if name in editable else ' readonly class="ro-field"'

    def fa_sel(name):
        return "" if name in editable else ' disabled'

    def fi(name, label, ph="", req=False, t="text"):
        r = ' <span class="req">*</span>' if req else ""
        v = esc(safe(d.get(name,"")))
        return (
            '<div class="fg"><label>{}{}</label>'
            '<input type="{}" name="{}" value="{}" placeholder="{}"{}>''</div>'
        ).format(label, r, t, name, v, esc(ph), fa(name))

    def fd(name, label):
        v = esc(fmt_date(safe(d.get(name,""))))
        return (
            '<div class="fg"><label>{}</label>'
            '<input type="text" name="{}" value="{}" placeholder="DD-MM-YYYY"{}></div>'
        ).format(label, name, v, fa(name))

    def fs_static(name, label, opts, req=False):
        """Static dropdown (non-dynamic fields)."""
        r = ' <span class="req">*</span>' if req else ""
        sel = safe(d.get(name,""))
        return (
            '<div class="fg"><label>{}{}</label>'
            '<select name="{}"{} id="e_{}">{}</select></div>'
        ).format(label, r, name, fa_sel(name), name, sel_opts(opts, sel))

    def fs_dyn(name, label, req=False, request_new_input=False):
        """Dynamic dropdown from dropdown_values table."""
        r = ' <span class="req">*</span>' if req else ""
        sel = safe(d.get(name,""))
        opts_html = build_dropdown(name, sel)
        req_link = ""
        if name in editable:
            req_link = (
                ' <a href="/dropdowns/request?field={}&amp;return=/inventory" '
                'style="font-size:10px;color:#1565c0">+ Request new</a>'
            ).format(esc(name))
        html = (
            '<div class="fg"><label>{}{}{}</label>'
            '<select name="{}"{} id="e_{}" onchange="toggleRequestNew(this, \'{}\')">{}</select>'
        ).format(label, r, req_link, name, fa_sel(name), name, name, opts_html)
        if request_new_input:
            new_val = esc(safe(d.get(name + "_new", "")))
            html += '<input type="text" name="{}_new" id="e_{}_new" value="{}" placeholder="Enter new {}" style="display:none;margin-top:5px;width:100%;padding:6px;border:1px solid #ccc;border-radius:4px;">'.format(name, name, new_val, label.lower())
        html += '</div>'
        return html

    def fta(name, label, rows=2):
        v = esc(safe(d.get(name,"")))
        a = fa(name)
        return (
            '<div class="fg full"><label>{}</label>'
            '<textarea name="{}" rows="{}"{} id="e_{}">{}</textarea></div>'
        ).format(label, name, rows, a, name, v)

    def sec(title, owner, inner):
        return (
            '<div class="form-section">'
            '<div class="form-section-title">{}'
            '<span class="form-section-owner">{}</span></div>{}</div>'
        ).format(title, owner, inner)

    ro_notice = ""
    if editable != set(ALL_INV_FIELDS) and user_role != "admin":
        sec_name = {
            "it_support_desk": "Organisation Details",
            "it_team":         "Asset Identification &amp; Procurement",
            "network_team":    "Network &amp; Security Details",
            "cybersecurity_team": "Remark only (read access to all fields)",
        }.get(user_role, "your assigned fields")
        ro_notice = (
            '<div class="ro-notice">Your role can only edit: <b>{}</b>. '
            'All other fields are read-only.</div>'
        ).format(sec_name)

    hid = "".join(
        '<input type="hidden" name="{}" value="{}">'.format(k, esc(str(v)))
        for k, v in (hidden or {}).items())

    cat_opts   = [("","-- Select --"),"Computer","Laptop","Printer","Router","Switch",
                  "CCTV Camera","UPS","Scanner","Server","Other"]
    amc_opts   = [("","-- Select --"),("A","AMC (A)"),("W","Warranty (W)")]
    stat_opts  = ["Active","Removed"]
    crit_opts  = ["N","Y"]

    html = '<form method="POST" action="{}" id="inv_form">{}{}'.format(action, hid, ro_notice)

    html += sec("1. Organisation Details","IT Support Desk / Admin",
        '<div class="form-grid">'
        + '<div class="fg"><label>Asset ID <span class="req">*</span></label>'
        + '<input type="text" name="asset_id" value="{}" readonly class="ro-field"></div>'.format(esc(safe(d.get("asset_id","Auto Generated"))))
        + fs_dyn("ministry","Ministry")
        + fs_dyn("department","Department")
        + fs_dyn("block","Block",req=True, request_new_input=True)
        + fs_dyn("floor","Floor",req=True, request_new_input=True)
        + fi("room","Room","Optional")
        + fi("workstation","Workstation","Optional")
        + '</div>')

    html += sec("2. Asset Ownership","IT Support Desk / Admin",
        '<div class="form-grid">'
        + fi("asset_user","Asset User","Name of user")
        + fs_dyn("division","Division")
        + fs_dyn("designation","Designation")
        + fi("user_email_id","User Email ID","user@office.gov.in",t="email")
        + fi("user_phone_no","User Phone No.","9XXXXXXXXX")
        + fi("asset_custodian","Asset Custodian","Custodian name")
        + '</div>')

    html += sec("3. Asset Identification &amp; System Details","IT Team",
        '<div class="form-grid">'
        + fs_dyn("asset_category","Asset Category",req=True)
        + fi("device_name","Device Name","e.g. Dell OptiPlex 7090",req=True)
        + fi("make_brand","Make / Brand","e.g. Dell")
        + fi("model","Model","e.g. OptiPlex 7090")
        + fi("serial_no","Serial No.","e.g. ABC123")
        + fd("purchase_date","Purchase Date")
        + fi("operating_system","Operating System","e.g. Windows 11 Pro")
        + fi("mac_address","MAC Address","AA:BB:CC:DD:EE:FF")
        + fd("os_installation_date","OS Installation Date")
        + fta("asset_description","Asset Description")
        + '</div>')

    html += sec("4. Network &amp; Security Details","Network Team",
        '<div class="form-grid">'
        + fi("ip_address","IP Address","192.168.x.x")
        + fi("port_details","Port Details","e.g. Port Number Switch Name")
        + fi("subnet_mask","Subnet Mask","255.255.255.0")
        + fi("vlan_id","VLAN ID","e.g. 10")
        + fs_dyn("network_connection_type","Network Connection Type")
        + '<div class="fg"><label>EDR</label>'
        + '<select name="edr" id="e_edr" onchange="toggleEDRReason()" style="width:100%;padding:6px;border:1px solid #ccc;border-radius:4px;">'
        + '<option value="">-- Select --</option>'
        + '<option value="Yes"' + (' selected' if d.get("edr") == "Yes" else '') + '>Yes</option>'
        + '<option value="No"' + (' selected' if d.get("edr") == "No" else '') + '>No</option>'
        + '</select></div>'
        + '<div id="edr_reason_div" style="display:none;">'  
        + '<div class="fg"><label>Reason (required when EDR is No)</label>'
        + '<input type="text" name="edr_reason" id="e_edr_reason" value="{}" placeholder="Reason for No EDR" style="width:100%;padding:6px;border:1px solid #ccc;border-radius:4px;"></div>'
        + '</div>'
        + '<div class="fg"><label>UEM</label>'
        + '<select name="uem" id="e_uem" onchange="toggleUEMReason()" style="width:100%;padding:6px;border:1px solid #ccc;border-radius:4px;">'
        + '<option value="">-- Select --</option>'
        + '<option value="Yes"' + (' selected' if d.get("uem") == "Yes" else '') + '>Yes</option>'
        + '<option value="No"' + (' selected' if d.get("uem") == "No" else '') + '>No</option>'
        + '</select></div>'
        + '<div id="uem_reason_div" style="display:none;">'  
        + '<div class="fg"><label>Reason (required when UEM is No)</label>'
        + '<input type="text" name="uem_reason" id="e_uem_reason" value="{}" placeholder="Reason for No UEM" style="width:100%;padding:6px;border:1px solid #ccc;border-radius:4px;"></div>'
        + '</div>'
        + '</div>').format(esc(safe(d.get("edr_reason",""))), esc(safe(d.get("uem_reason",""))))

    html += sec("5. Asset Status","IT Team",
        '<div class="form-grid-2">'
        + fs_static("asset_status","Asset Status",stat_opts,req=True)
        + fd("asset_removal_date","Asset Removal Date (if Removed)")
        + '</div>')

    html += sec("6. Asset Procurement","IT Team",
        '<div class="form-grid">'
        + fd("asset_installation_date","Asset Installation Date")
        + fd("asset_end_of_support_date","Asset End of Support Date")
        + fd("asset_end_of_life_date","Asset End of Life Date")
        + '</div>')

    html += sec("7. AMC / Warranty Status","IT Team",
        '<div class="form-grid-2">'
        + fs_static("amc_warranty_status","AMC (A) or Warranty (W)",amc_opts)
        + fd("aw_expiry_date","AMC / Warranty Expiry Date")
        + '</div>')

    html += sec("8. Criticality","IT Team",
        '<div class="form-grid">'
        + fs_static("critical","Critical (Y/N)",crit_opts)
        + '</div>')

    html += sec("9. Remark","All Roles",
        '<div class="form-grid">' + fta("remark","Remark") + '</div>')

    # Action buttons — GAP 9: user-settable draft name
    draft_btn = ""
    if show_draft_btn and user_role in ("it_team","network_team","admin"):
        draft_btn = (
            '<div style="display:flex;align-items:center;gap:8px;flex:1">'
            '<input type="text" name="draft_name" placeholder="Draft name (optional)"'
            ' style="padding:6px 9px;border:1px solid #ccc;border-radius:5px;'
            'font-size:12px;font-family:Arial;min-width:200px">'
            '<button type="submit" form="inv_form" name="_action" value="draft"'
            ' class="btn btn-pu">Save as Draft</button>'
            '</div>'
        )

    html += (
        '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:12px">'
        '<a href="{}" class="btn btn-o">&larr; Cancel</a>'
        '{}'
        '<button type="submit" class="btn btn-p">{}</button>'
        '</div></form>'
        '<script>'
        'function toggleRequestNew(select, field) {{'
        '  var input = document.getElementById("e_" + field + "_new");'
        '  if (select.value === "Request New") {{'
        '    input.style.display = "block";'
        '    input.required = true;'
        '  }} else {{'
        '    input.style.display = "none";'
        '    input.required = false;'
        '  }}'
        '}}'
        'function toggleEDRReason() {{'
        '  var edr = document.getElementById("e_edr").value;'
        '  var div = document.getElementById("edr_reason_div");'
        '  var input = document.getElementById("e_edr_reason");'
        '  if (edr === "No") {{'
        '    div.style.display = "block";'
        '    input.required = true;'
        '  }} else {{'
        '    div.style.display = "none";'
        '    input.required = false;'
        '    input.value = "";'
        '  }}'  
        '}}'  
        'function toggleUEMReason() {{'
        '  var uem = document.getElementById("e_uem").value;'
        '  var div = document.getElementById("uem_reason_div");'
        '  var input = document.getElementById("e_uem_reason");'
        '  if (uem === "No") {{'
        '    div.style.display = "block";'
        '    input.required = true;'
        '  }} else {{'
        '    div.style.display = "none";'
        '    input.required = false;'
        '    input.value = "";'
        '  }}'
        '}}'
        'document.addEventListener("DOMContentLoaded", function() {{'
        '  var blockSelect = document.getElementById("e_block");'
        '  var floorSelect = document.getElementById("e_floor");'
        '  var edrSelect = document.getElementById("e_edr");'
        '  var uemSelect = document.getElementById("e_uem");'
        '  if (blockSelect) toggleRequestNew(blockSelect, "block");'
        '  if (floorSelect) toggleRequestNew(floorSelect, "floor");'
        '  if (edrSelect) toggleEDRReason();'
        '  if (uemSelect) toggleUEMReason();'
        '}});'
        '</script>'
    ).format(esc(cancel_url), draft_btn, submit_label)

    return html

# ── Page: Dashboard (with expiry alerts) ──────────────────────────────────────

def page_dashboard(user, flash="", fk="ok"):
    conn = get_db()
    total_assets  = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
    active_assets = conn.execute("SELECT COUNT(*) FROM inventory WHERE asset_status='Active'").fetchone()[0]
    critical_cnt  = conn.execute("SELECT COUNT(*) FROM inventory WHERE critical='Y'").fetchone()[0]
    open_cnt      = conn.execute("SELECT COUNT(*) FROM tickets WHERE status='Open'").fetchone()[0]
    assigned_cnt  = conn.execute("SELECT COUNT(*) FROM tickets WHERE status='Assigned'").fetchone()[0]
    inprog_cnt    = conn.execute("SELECT COUNT(*) FROM tickets WHERE status='In Progress'").fetchone()[0]
    pending_cnt   = conn.execute("SELECT COUNT(*) FROM tickets WHERE status='Pending'").fetchone()[0]
    closed_today  = conn.execute(
        "SELECT COUNT(*) FROM tickets WHERE status='Closed'"
        " AND date(resolved_at)=date('now','localtime')").fetchone()[0]

    # Expiry alerts (Feature 9)
    alerts = get_expiry_alerts(conn)

       # GAP 6: Escalated tickets for admin view
    escalated_tickets = get_escalated_tickets(conn) if can_view_all_tickets(user["role"]) else []

    # Default empty block
    escalated_block = ""

    # Build escalated tickets block
    if escalated_tickets:
        esc_rows = ""
        for t in escalated_tickets[:10]:
            esc_rows += (
                "<tr>"
                "<td><b>{}</b></td>"
                "<td>{}</td>"
                "<td>{}</td>"
                "<td style='color:#c62828'><b>Escalated</b></td>"
                "</tr>"
            ).format(
                esc(t["ticket_id"]),
                esc(t["title"]),
                dept_badge(t["assigned_dept"])
            )

        escalated_block = (
            '<div class="card">'
            '<div class="card-title" style="color:#c62828">'
            '&#9888; Escalated Tickets (No update for {} hours)</div>'
            '<table>'
            '<tr><th>ID</th><th>Title</th><th>Team</th><th>Status</th></tr>'
            '{}'
            '</table></div>'
        ).format(ESCALATE_HOURS, esc_rows)

    # Continue normal flow
    dept_filter = role_dept_filter(user["role"])

    # Pending dropdown requests count (for admin badge)
    pending_dd = 0
    if user["role"] == "admin":
        c2 = get_db()
        pending_dd = c2.execute(
            "SELECT COUNT(*) FROM dropdown_values WHERE status='Pending'").fetchone()[0]
        c2.close()

    # Build expiry alert table
    alert_html_block = ""
    if alerts:
        rows = ""
        for a in alerts[:10]:
            cls = "expiry-urgent" if a["days_left"] <= 7 else "alert-row"
            rows += (
                "<tr class='{}'><td><b>{}</b></td><td>{}</td><td>{}</td>"
                "<td>{}</td><td><b style='color:{}'>{} days</b></td></tr>"
            ).format(
                cls, esc(a["asset_id"]), esc(a["device_name"]),
                esc(a["department"]), esc(a["field_label"]),
                "#c62828" if a["days_left"] <= 7 else "#e07b39",
                a["days_left"]
            )
        alert_html_block = (
            '<div class="card">'
            '<div class="card-title" style="color:#c62828">'
            '&#9888; Expiry Alerts &mdash; Next {} days ({} asset(s))</div>'
            '<table><tr><th>Asset ID</th><th>Device</th><th>Department</th>'
            '<th>Alert Type</th><th>Days Left</th></tr>{}</table></div>'
        ).format(EXPIRY_ALERT_DAYS, len(alerts), rows)

    # Pending dropdown admin notice
    dd_notice = ""
    if pending_dd > 0:
        dd_notice = (
            '<div class="alert al-wa">&#128276; <b>{}</b> dropdown value request(s) awaiting approval. '
            '<a href="/dropdowns" style="color:#1565c0">Review now &rarr;</a></div>'
        ).format(pending_dd)

    # Ticket table
    # ✅ FIX: make sure recent_t is always defined
    dept_filter = role_dept_filter(user["role"])

    if can_view_all_tickets(user["role"]):
        recent_t = conn.execute(
            "SELECT * FROM tickets ORDER BY updated_at DESC LIMIT 10"
        ).fetchall()

        team_q = conn.execute(
            "SELECT assigned_dept, COUNT(*) c FROM tickets "
            "WHERE status NOT IN ('Closed') GROUP BY assigned_dept"
        ).fetchall()
    else:
        recent_t = conn.execute(
            "SELECT * FROM tickets WHERE assigned_dept=? "
            "ORDER BY updated_at DESC LIMIT 10",
            (dept_filter,)
        ).fetchall()

        team_q = []
    t_rows = ""
    for t in recent_t:
        ef = is_escalated(t)
        eb = '<span class="escalated-badge" title="No update in {}h">!</span>'.format(ESCALATE_HOURS) if ef else ""
        t_rows += (
            "<tr class='{}'><td><b>{}</b></td><td>{}{}</td>"
            "<td>{}</td><td>{}</td><td>{}</td>"
            "<td style='color:#888;white-space:nowrap'>{}</td></tr>"
        ).format(
            "escalated-row" if ef else "",
            esc(t["ticket_id"]),
            esc(t["title"]), eb,
            dept_badge(t["assigned_dept"]),
            status_badge(t["status"]),
            prio_badge(t["priority"]),
            esc(t["created_at"][:16])
        )
    if not t_rows:
        t_rows = '<tr><td colspan="6" class="empty">No tickets found.</td></tr>'

    recent_assets = conn.execute(
        "SELECT * FROM inventory ORDER BY updated_at DESC LIMIT 10").fetchall()
    a_rows = ""
    for a in recent_assets:
        a_rows += (
            "<tr><td><b>{}</b></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>"
        ).format(
            esc(a["asset_id"]),
            esc(a["device_name"] or "-"),
            esc(a["asset_category"] or "-"),
            asset_status_badge(a["asset_status"]),
            esc(a["department"] or "-")
        )
    if not a_rows:
        a_rows = '<tr><td colspan="5" class="empty">No assets yet.</td></tr>'

    team_html = ""
    if team_q:
        team_html = (
            '<div class="card"><div class="card-title">Open Tickets by Team</div><table>'
            '<tr><th>Team</th><th>Active</th></tr>'
        )
        for r in team_q:
            team_html += "<tr><td>{}</td><td><b>{}</b></td></tr>".format(
                dept_badge(r["assigned_dept"]), r["c"])
        team_html += "</table></div>"

    content = (
        alert(flash, fk) + dd_notice +
        '<div class="top-bar"><div class="page-title">Dashboard</div>'
        '<div style="font-size:11px;color:#888">{dt}</div></div>'
        '<div class="stats-grid">'
        '<div class="stat-card"><div class="lbl">Total Assets</div>'
        '<div class="val">{ta}</div><div class="sub">{aa} Active</div></div>'
        '<div class="stat-card rd"><div class="lbl">Open Tickets</div>'
        '<div class="val">{oc}</div><div class="sub">Unassigned</div></div>'
        '<div class="stat-card pu"><div class="lbl">Assigned / In Progress</div>'
        '<div class="val">{ac}</div><div class="sub">{ip} in progress</div></div>'
        '<div class="stat-card or"><div class="lbl">Pending</div>'
        '<div class="val">{pc}</div><div class="sub">Waiting for team</div></div>'
        '<div class="stat-card gr"><div class="lbl">Closed Today</div>'
        '<div class="val">{ct}</div><div class="sub">Critical: {cr}</div></div>'
        '</div>'
        '{esc_block}'
        '{alerts}'
        '{team}'
        '<div class="card">'
        '<div class="card-title">Recent Tickets'
        '<a href="/tickets" style="font-size:10px;font-weight:normal">View all &rarr;</a></div>'
        '<table><tr><th>ID</th><th>Title</th><th>Team</th>'
        '<th>Status</th><th>Priority</th><th>Date</th></tr>{tr}</table></div>'
        '<div class="card">'
        '<div class="card-title">Recently Updated Assets'
        '<a href="/inventory" style="font-size:10px;font-weight:normal">View all &rarr;</a></div>'
        '<table><tr><th>Asset ID</th><th>Device</th><th>Category</th>'
        '<th>Status</th><th>Department</th></tr>{ar}</table></div>'
    ).format(
        dt=datetime.now().strftime("%d %B %Y, %I:%M %p"),
        ta=total_assets, aa=active_assets,
        oc=open_cnt, ac=assigned_cnt, ip=inprog_cnt,
        pc=pending_cnt, ct=closed_today, cr=critical_cnt,
        esc_block=escalated_block, alerts=alert_html_block,
        team=team_html, tr=t_rows, ar=a_rows)

    return wrap_page(content, user, "dashboard")

# ── Page: Inventory list ──────────────────────────────────────────────────────

def page_inventory(user, flash="", fk="ok",
                   fd_="", fc="", fs_="", fcr="", q=""):
    conn = get_db()
    wh = "WHERE 1=1"; ps = []
    if fd_: wh += " AND department=?"; ps.append(fd_)
    if fc:  wh += " AND asset_category=?"; ps.append(fc)
    if fs_: wh += " AND asset_status=?";   ps.append(fs_)
    if fcr: wh += " AND critical=?";       ps.append(fcr)
    if q:
        wh += (" AND (asset_id LIKE ? OR device_name LIKE ?"
               " OR serial_no LIKE ? OR asset_user LIKE ?)")
        s = "%{}%".format(q); ps += [s,s,s,s]
    assets = conn.execute(
        "SELECT i.*,l.locked_by_team,l.locked_by_user FROM inventory i"
        " LEFT JOIN inventory_locks l ON i.asset_id=l.asset_id"
        " {} ORDER BY i.created_at DESC".format(wh), ps).fetchall()
    depts = [r[0] for r in conn.execute(
        "SELECT DISTINCT department FROM inventory WHERE department IS NOT NULL"
        " AND department!='' ORDER BY department").fetchall()]
    cats  = [r[0] for r in conn.execute(
        "SELECT DISTINCT asset_category FROM inventory WHERE asset_category IS NOT NULL"
        " AND asset_category!='' ORDER BY asset_category").fetchall()]
    conn.close()

    rows = ""
    for idx, a in enumerate(assets, start=1):   # GAP 2: Sr. No. uses enumeration
        sc  = {"Active":"b-active","Removed":"b-removed"}.get(a["asset_status"],"b-normal")
        cc  = "b-y" if a["critical"]=="Y" else "b-n"
        # Check lock
        lock_info = ""
        lock      = get_lock(a["asset_id"])
        if lock:
            lock_info = (
                ' <span class="badge b-locked" title="Locked by {} at {}">'
                '&#128274; {}</span>'
            ).format(esc(lock["locked_by_user"]), esc(lock["locked_at"]),
                     esc(lock["locked_by_team"]))

        rows += (
            "<tr>"
            "<td style='color:#888;font-size:11px'>{srno}</td>"  # Sr. No.
            "<td><b>{aid}</b></td><td>{dn}</td><td>{cat}</td>"
            "<td>{au}</td><td>{dept}</td>"
            "<td><span class='badge {sc}'>{st}</span></td>"
            "<td><span class='badge {cc}'>{cr}</span></td>"
            "<td>{eol}</td>"
            "<td>"
            "<a href='/inventory/view?id={aid2}' class='btn btn-o btn-sm'>View</a>&nbsp;"
            "<a href='/inventory/edit?id={aid2}' class='btn btn-p btn-sm'>Edit</a>&nbsp;"
            "<a href='/inventory/print?id={aid2}' class='btn btn-o btn-sm'>Print</a>"
            "{li}"
            "</td></tr>"
        ).format(
            srno=idx,
            aid=esc(a["asset_id"]), dn=esc(a["device_name"] or "-"),
            cat=esc(a["asset_category"] or "-"), au=esc(a["asset_user"] or "-"),
            dept=esc(a["department"] or "-"), sc=sc, st=esc(a["asset_status"]),
            cc=cc, cr=esc(a["critical"] or "N"),
            eol=esc(fmt_date(a["asset_end_of_life_date"]) or "-"),
            aid2=esc(a["asset_id"]), li=lock_info
        )
    if not rows:
        rows = '<tr><td colspan="9" class="empty">No assets found.</td></tr>'

    def op(v, l, fv):
        return '<option value="{}"{}>{}</option>'.format(
            esc(v), " selected" if v==fv else "", esc(l))

    d_sel = '<option value="">All Depts</option>'+"".join(op(d,d,fd_) for d in depts)
    c_sel = '<option value="">All Categories</option>'+"".join(op(c,c,fc) for c in cats)
    s_sel = ('<option value="">All Status</option>'
             +op("Active","Active",fs_)+op("Removed","Removed",fs_))
    cr_sel= ('<option value="">All</option>'
             +op("Y","Critical (Y)",fcr)+op("N","Normal (N)",fcr))

    btns = ""
    if user["role"] in ("admin","it_team","it_support_desk"):
        btns += '<a href="/inventory/add" class="btn btn-p">+ Add Asset</a>&nbsp;'
    if user["role"] in ("it_team","network_team","admin"):
        btns += '<a href="/inventory/drafts" class="btn btn-pu">Drafts</a>&nbsp;'
    if user["role"] == "admin":
        btns += ('<a href="/inventory/upload" class="btn btn-am">&#8679; Upload CSV</a>&nbsp;'
                 '<a href="/inventory/template" class="btn btn-o">&#8681; Template</a>&nbsp;')
    btns += '<a href="/inventory/export" class="btn btn-s">&#8681; Export CSV</a>'

    content = (
        alert(flash, fk) +
        '<div class="top-bar">'
        '<div class="page-title">Inventory ({} assets)</div>'
        '<div class="top-bar-right">{}</div></div>'
        '<form method="GET" action="/inventory"><div class="filter-bar">'
        '<input name="q" value="{}" placeholder="Search ID / Device / Serial / User"'
        ' style="min-width:180px">'
        '<select name="dept">{}</select>'
        '<select name="cat">{}</select>'
        '<select name="status">{}</select>'
        '<select name="crit">{}</select>'
        '<button type="submit" class="btn btn-o">Filter</button>'
        '<a href="/inventory" class="btn btn-o">Reset</a>'
        '</div></form>'
        '<div class="card"><table><tr>'
        '<th>#</th>'   # Sr. No.
        '<th>Asset ID</th><th>Device Name</th><th>Category</th>'
        '<th>Asset User</th><th>Department</th>'
        '<th>Status</th><th>Critical</th><th>End of Life</th><th>Actions</th>'
        '</tr>{}</table></div>'
    ).format(len(assets), btns, esc(q), d_sel, c_sel, s_sel, cr_sel, rows)
    return wrap_page(content, user, "inventory")

# ── Page: Inventory view (with print link) ────────────────────────────────────

def page_inventory_view(user, asset_id):
    conn = get_db()
    a = conn.execute("SELECT * FROM inventory WHERE asset_id=?", (asset_id,)).fetchone()
    conn.close()
    if not a: return None

    def row(label, val):
        return (
            '<tr><td style="width:200px;font-weight:bold;color:#555;font-size:11px">{}</td>'
            '<td style="font-size:12px">{}</td></tr>'
        ).format(esc(label), esc(safe(val)))
    def drow(label, val): return row(label, fmt_date(safe(val)))

    def sec(title, rows_html):
        return (
            '<div class="card"><div class="card-title">{}</div>'
            '<table style="min-width:0">{}</table></div>'
        ).format(title, rows_html)

    html = (
        '<div class="top-bar">'
        '<div class="page-title">Asset: {}</div>'
        '<div class="top-bar-right">'
        '<a href="/inventory/print?id={}" class="btn btn-o" target="_blank">&#128438; Print</a>'
        '<a href="/inventory/print_csv?id={}" class="btn btn-s">&#8681; Export</a>'
        '<a href="/inventory/edit?id={}" class="btn btn-p">Edit</a>'
        '<a href="/inventory" class="btn btn-o">Back</a>'
        '</div></div>'
    ).format(esc(asset_id), esc(asset_id), esc(asset_id), esc(asset_id))

    html += sec("Organisation Details",
        row("Asset ID",a["asset_id"])+row("Ministry",a["ministry"])+
        row("Department",a["department"])+row("Location",a["location"]))
    html += sec("Asset Ownership",
        row("Asset User",a["asset_user"])+row("Division",a["division"])+
        row("Designation",a["designation"])+row("User Email ID",a["user_email_id"])+
        row("User Phone No.",a["user_phone_no"])+row("Asset Custodian",a["asset_custodian"]))
    html += sec("Asset Identification",
        row("Asset Category",a["asset_category"])+row("Device Name",a["device_name"])+
        row("Asset Description",a["asset_description"])+row("Make / Brand",a["make_brand"])+
        row("Model",a["model"])+row("Serial No.",a["serial_no"])+
        drow("Purchase Date",a["purchase_date"])+row("Operating System",a["operating_system"])+
        row("MAC Address",a["mac_address"])+drow("OS Installation Date",a["os_installation_date"]))
    html += sec("Network &amp; Security Details",
        row("IP Address",a["ip_address"])+row("Port Details",a["port_details"])+
        row("Subnet Mask",a["subnet_mask"])+row("VLAN ID",a["vlan_id"])+
        row("Network Connection Type",a["network_connection_type"])+
        row("EDR",a["edr"])+row("UEM",a["uem"]))
    html += sec("Status &amp; Procurement",
        row("Asset Status",a["asset_status"])+drow("Asset Removal Date",a["asset_removal_date"])+
        drow("Asset Installation Date",a["asset_installation_date"])+
        drow("Asset End of Support Date",a["asset_end_of_support_date"])+
        drow("Asset End of Life Date",a["asset_end_of_life_date"])+
        row("AMC / Warranty",a["amc_warranty_status"])+drow("AMC / Warranty Expiry",a["aw_expiry_date"])+
        row("Critical (Y/N)",a["critical"])+row("Remark",a["remark"])+
        row("Last Updated",a["updated_at"]))

    return wrap_page(html, user, "inventory")

# ── Page: Print view for single asset (Feature 8) ─────────────────────────────

def page_inventory_print(asset):
    """Clean print-ready HTML page (no navbar, no buttons in print mode)."""
    def row(label, val):
        return (
            '<tr><td style="padding:6px 10px;font-weight:bold;color:#555;'
            'width:220px;border:1px solid #ddd;font-size:12px">{}</td>'
            '<td style="padding:6px 10px;border:1px solid #ddd;font-size:12px">{}</td></tr>'
        ).format(esc(label), esc(safe(val)))
    def drow(l, v): return row(l, fmt_date(safe(v)))

    def sec(title, rows_html):
        return (
            '<h3 style="margin:16px 0 6px;font-size:13px;color:#1a3e6f;'
            'border-bottom:1px solid #1a3e6f;padding-bottom:4px">{}</h3>'
            '<table style="width:100%;border-collapse:collapse">{}</table>'
        ).format(title, rows_html)

    return (
        '<!DOCTYPE html><html><head><meta charset="UTF-8">'
        '<title>Asset {aid}</title>'
        '<style>'
        'body{{font-family:Arial,sans-serif;padding:20px;color:#333;font-size:13px}}'
        'h1{{font-size:18px;color:#1a3e6f;margin-bottom:4px}}'
        '.header-bar{{border-bottom:3px solid #1a3e6f;margin-bottom:16px;padding-bottom:8px}}'
        '.sub{{font-size:11px;color:#888;margin-bottom:2px}}'
        '.print-btn{{margin-bottom:16px;display:inline-block;padding:8px 16px;'
        'background:#1a3e6f;color:#fff;border:none;border-radius:5px;'
        'cursor:pointer;font-size:13px;font-family:Arial}}'
        '@media print{{.print-btn{{display:none}}}}'
        '</style></head><body>'
        '<button class="print-btn" onclick="window.print()">&#128438; Print This Page</button>'
        '<div class="header-bar">'
        '<div class="sub">Government of India &mdash; Office Management System &mdash; Internal Use Only</div>'
        '<h1>Asset Record: {aid}</h1>'
        '<div class="sub">Printed on: {dt}</div></div>'
        '{s1}{s2}{s3}{s4}{s5}'
        '</body></html>'
    ).format(
        aid=esc(asset["asset_id"]),
        dt=datetime.now().strftime("%d-%m-%Y %I:%M %p"),
        s1=sec("Organisation Details",
            row("Asset ID",asset["asset_id"])+row("Ministry",asset["ministry"])+
            row("Department",asset["department"])+row("Location",asset["location"])),
        s2=sec("Asset Ownership",
            row("Asset User",asset["asset_user"])+row("Division",asset["division"])+
            row("Designation",asset["designation"])+row("User Email ID",asset["user_email_id"])+
            row("User Phone No.",asset["user_phone_no"])+row("Asset Custodian",asset["asset_custodian"])),
        s3=sec("Asset Identification",
            row("Category",asset["asset_category"])+row("Device Name",asset["device_name"])+
            row("Make / Brand",asset["make_brand"])+row("Model",asset["model"])+
            row("Serial No.",asset["serial_no"])+row("Operating System",asset["operating_system"])+
            row("MAC Address",asset["mac_address"])+drow("Purchase Date",asset["purchase_date"])),
        s4=sec("Network Details",
            row("IP Address",asset["ip_address"])+row("Subnet Mask",asset["subnet_mask"])+
            row("VLAN ID",asset["vlan_id"])+row("EDR",asset["edr"])+row("UEM",asset["uem"])),
        s5=sec("Status &amp; Expiry",
            row("Asset Status",asset["asset_status"])+
            drow("Installation Date",asset["asset_installation_date"])+
            drow("End of Support",asset["asset_end_of_support_date"])+
            drow("End of Life",asset["asset_end_of_life_date"])+
            row("AMC / Warranty",asset["amc_warranty_status"])+
            drow("AMC/Warranty Expiry",asset["aw_expiry_date"])+
            row("Critical",asset["critical"])+row("Remark",asset["remark"]))
    )

# ── Page: Inventory add / edit (with lock) ────────────────────────────────────

def page_inventory_add(user, flash="", fk="ok"):
    content = (
        alert(flash, fk) +
        '<div class="top-bar"><div class="page-title">Add New Asset</div></div>'
        '<div class="card">{}</div>'
    ).format(inv_form({}, user["role"], "/inventory/add", "Save Asset",
                      show_draft_btn=True))
    return wrap_page(content, user, "inventory")

def page_inventory_edit(user, asset_id, flash="", fk="ok"):
    conn = get_db()
    a = conn.execute("SELECT * FROM inventory WHERE asset_id=?", (asset_id,)).fetchone()
    conn.close()
    if not a: return None

    # Lock check (Feature 5)
    lock = get_lock(asset_id)
    my_team = user_lock_team(user["role"])
    lock_banner = ""
    if lock and lock["locked_by_team"] != my_team:
        lock_banner = (
            '<div class="lock-banner">&#128274; This asset is currently being edited by '
            '<b>{}</b> (locked at {}, auto-releases after {} min). '
            'Your changes cannot be saved until the lock is released.</div>'
        ).format(esc(lock["locked_by_team"]), esc(lock["locked_at"]), LOCK_TIMEOUT_MINUTES)
    else:
        acquire_lock(asset_id, my_team, user["name"])

    content = (
        alert(flash, fk) + lock_banner +
        '<div class="top-bar"><div class="page-title">Edit Asset: {}</div>'
        '<div class="top-bar-right">'
        '<a href="/inventory/view?id={}" class="btn btn-o">View</a>'
        '<a href="/inventory/locks/release?id={}" class="btn btn-d btn-sm">Release Lock</a>'
        '</div></div>'
        '<div class="card">{}</div>'
    ).format(
        esc(asset_id), esc(asset_id), esc(asset_id),
        inv_form(dict(a), user["role"], "/inventory/edit",
                 "Update Asset",
                 hidden={"original_id": asset_id},
                 cancel_url="/inventory/view?id={}".format(esc(asset_id)),
                 show_draft_btn=True)
    )
    return wrap_page(content, user, "inventory")

# ── Page: CSV upload ──────────────────────────────────────────────────────────

def page_upload_form(user, flash="", fk="ok"):
    content = (
        alert(flash, fk) +
        '<div class="top-bar"><div class="page-title">Upload Inventory CSV</div>'
        '<div class="top-bar-right">'
        '<a href="/inventory/template" class="btn btn-o">Download Template</a>'
        '<a href="/inventory" class="btn btn-o">Back</a></div></div>'
        '<div class="card"><div class="card-title">Instructions</div>'
        '<ul style="margin:0 0 14px 20px;line-height:2;font-size:12px">'
        '<li>Only <b>.csv</b> files accepted &mdash; in Excel: File &rarr; Save As &rarr; CSV UTF-8</li>'
        '<li>Max file size: {}MB</li>'
        '<li>Mandatory: <b>Asset ID, Asset Category, Device Name, Asset Status</b></li>'
        '<li>Dates in <b>DD-MM-YYYY</b> format</li>'
        '<li>Column names matched automatically (flexible mapping)</li>'
        '<li>Duplicate Asset IDs are skipped, not overwritten</li>'
        '<li>A preview is shown before import is confirmed</li>'
        '<li>A downloadable error report is generated for any failed rows</li>'
        '</ul>'
        '<form method="POST" action="/inventory/upload" enctype="multipart/form-data">'
        '<div class="fg" style="max-width:380px;margin-bottom:12px">'
        '<label>Select CSV File <span class="req">*</span></label>'
        '<input type="file" name="csvfile" accept=".csv" required></div>'
        '<button type="submit" class="btn btn-am" style="padding:9px 20px">'
        'Upload &amp; Preview</button></form></div>'
    ).format(MAX_UPLOAD_MB)
    return wrap_page(content, user, "inventory")

def page_upload_preview(user, preview_token, rows_preview, mapping, errors, total, err_token=""):
    map_rows = ""
    for orig, mapped in mapping.items():
        if mapped in ALL_INV_FIELDS:
            cls = "mapping-ok"
            note = " (mandatory)" if mapped in MANDATORY_FIELDS else ""
        elif mapped:
            cls = "mapping-warn"; note = " (partial match)"
        else:
            cls = "mapping-skip"; note = " -- unrecognised"
        map_rows += (
            '<tr><td style="font-size:11px">{}</td>'
            '<td style="font-size:11px" class="{}">{}{}</td></tr>'
        ).format(esc(orig), cls, esc(mapped or ""), note)

    ptbl = ""
    if rows_preview:
        hs = list(rows_preview[0].keys())
        ptbl = (
            '<table style="font-size:11px"><tr>'
            + "".join("<th>{}</th>".format(esc(h)) for h in hs)
            + "</tr>"
            + "".join(
                "<tr>" + "".join(
                    "<td>{}</td>".format(esc(str(r.get(h,"")))) for h in hs)
                + "</tr>" for r in rows_preview[:10])
            + "</table>"
        )
    else:
        ptbl = '<p class="empty">No valid rows detected.</p>'

    err_html = ""
    if errors:
        err_html = (
            '<div class="alert al-wa">{} column mapping issue(s) detected; '
            'affected rows will be skipped.</div>'
        ).format(len(errors))

    content = (
        '<div class="top-bar"><div class="page-title">CSV Preview</div>'
        '<a href="/inventory/upload" class="btn btn-o">Cancel</a></div>'
        '{}'
        '<div class="card"><div class="card-title">Column Mapping ({} detected)</div>'
        '<table style="min-width:0"><tr><th>Your Column</th><th>Maps To</th></tr>'
        '{}</table></div>'
        '<div class="card"><div class="card-title">'
        'Data Preview (first 10 of {} rows)</div>{}</div>'
        '<div class="card">'
        '<p style="margin-bottom:10px;font-size:12px">'
        'Ready to import <b>{}</b> row(s). Duplicates will be skipped.</p>'
        '<form method="POST" action="/inventory/upload/confirm">'
        '<input type="hidden" name="preview_token" value="{}">'
        '<div style="display:flex;gap:10px">'
        '<a href="/inventory/upload" class="btn btn-o">Cancel</a>'
        '<button type="submit" class="btn btn-s" style="padding:9px 20px">'
        'Confirm Import</button></div></form></div>'
    ).format(err_html, len(mapping), map_rows, total, ptbl, total, esc(preview_token))
    return wrap_page(content, user, "inventory")

# ── Page: Tickets (with cyber checkbox + closure validation) ──────────────────

def page_tickets(user, flash="", fk="ok",
                 fst="", fdept="", fprio="", ftype="", q=""):
    conn = get_db()
    wh = "WHERE 1=1"; ps = []
    dept_filter = role_dept_filter(user["role"])
    if not can_view_all_tickets(user["role"]) and dept_filter:
        wh += " AND assigned_dept=?"; ps.append(dept_filter)
    if fst:   wh += " AND status=?";       ps.append(fst)
    if fdept and can_view_all_tickets(user["role"]):
        wh += " AND assigned_dept=?"; ps.append(fdept)
    if fprio: wh += " AND priority=?";     ps.append(fprio)
    if ftype: wh += " AND ticket_type=?";  ps.append(ftype)
    if q:
        wh += (" AND (ticket_id LIKE ? OR title LIKE ?"
               " OR raised_by LIKE ? OR asset_id_ref LIKE ?)")
        s = "%{}%".format(q); ps += [s,s,s,s]
    wh += " ORDER BY created_at DESC"
    tickets = conn.execute("SELECT * FROM tickets {}".format(wh), ps).fetchall()
    asset_ids = [r[0] for r in conn.execute(
        "SELECT asset_id FROM inventory WHERE asset_status='Active' ORDER BY asset_id").fetchall()]
    conn.close()

    rows = ""
    for t in tickets:
        ef  = is_escalated(t)
        eb  = ('<span class="escalated-badge" title="No update in {}h">!</span>'
               .format(ESCALATE_HOURS)) if ef else ""
        pn  = ""
        if t["status"] == "Pending" and t["pending_team"]:
            pn = ' <span style="font-size:10px;color:#880e4f">(waiting: {})</span>'.format(
                esc(t["pending_team"]))

        upd_js = (
            "fillTicketUpdate({{tid:'{tid}',status:'{st}',"
            "resolution_notes:'{rn}',pending_team:'{pt}',"
            "assigned_dept:'{ad}'}});openModal('updateModal')"
        ).format(
            tid=esc(str(t["id"])), st=esc(t["status"]),
            rn=esc((t["resolution_notes"] or "").replace("\n"," ")[:200]),
            pt=esc(t["pending_team"] or ""),
            ad=esc(t["assigned_dept"] or ""))

        sla = ""
        try:
            age = datetime.now() - datetime.strptime(t["updated_at"],"%Y-%m-%d %H:%M:%S")
            hrs = int(age.total_seconds()/3600)
            sla = '<span class="{}">{:.0f}h</span>'.format(
                "sla-warn" if hrs>=ESCALATE_HOURS else "sla-ok", hrs)
        except: pass

        # Verification badge
        vbadge = ""
        if t["cyber_verified"]:
            vbadge = ' <span class="badge b-closed" title="Cybersecurity verified">&#10003;</span>'

        rows += (
            "<tr class='{ec}'>"
            "<td><b><a href='/tickets/view?id={tid}' style='color:#1a3e6f'>{tid}</a></b></td>"
            "<td>{ttl}{eb}{pn}{vb}</td>"
            "<td>{assigned_team}</td>"
            "<td>{type_b}</td>"   # GAP 4: type column
            "<td>{tb}</td><td>{sb}</td><td>{pb}</td>"
            "<td>{aid}</td><td>{sla}</td>"
            "<td>"
            "<button class='btn btn-o btn-sm' onclick=\"location.href='/tickets/view?id={tid}'\">View</button> "
            "<button class='btn btn-o btn-sm' onclick=\"{upd}\">Update</button></td>"
            "</tr>"
        ).format(
            ec="escalated-row" if ef else "",
            tid=esc(t["ticket_id"]), ttl=esc(t["title"]),
            eb=eb, pn=pn, vb=vbadge,
            type_b=type_badge(t["ticket_type"]),
            assigned_team=team_badge(t.get("assigned_team") or "IT Help Desk"),
            tb=dept_badge(t["assigned_dept"]),
            sb=status_badge(t["status"]),
            pb=prio_badge(t["priority"]),
            aid=esc(t["asset_id_ref"] or "-"),
            sla=sla, upd=upd_js
        )
    if not rows:
        rows = '<tr><td colspan="10" class="empty">No tickets found.</td></tr>'

    # Filter selects
    def st_o(v, l): return '<option value="{}"{}>{}</option>'.format(
        v, " selected" if v==fst else "", l)
    st_sel = ('<option value="">All Status</option>'
              +st_o("Open","Open")+st_o("Assigned","Assigned")
              +st_o("In Progress","In Progress")+st_o("Pending","Pending")
              +st_o("Completed","Completed")+st_o("Closed","Closed"))
    def tp_o(v): return '<option value="{}"{}>{}</option>'.format(
        v, " selected" if v==ftype else "", v)
    tp_sel = ('<option value="">All Types</option>'
              +tp_o("New Installation")+tp_o("Format")
              +tp_o("Relocation")+tp_o("Cybersecurity")+tp_o("General"))
    def pr_o(v): return '<option value="{}"{}>{}</option>'.format(
        v, " selected" if v==fprio else "", v)
    pr_sel = '<option value="">All Priority</option>'+pr_o("Normal")+pr_o("High")+pr_o("Urgent")

    dept_filt = ""
    if can_view_all_tickets(user["role"]):
        def dp_o(v, l): return '<option value="{}"{}>{}</option>'.format(
            v, " selected" if v==fdept else "", l)
        dept_filt = ('<select name="dept"><option value="">All Teams</option>'
                     +dp_o("IT","IT")+dp_o("Network","Network")+dp_o("Security","Security")
                     +'</select>')

    # Cybersecurity checkbox — shown when role=cybersecurity and status=Closed selected
    cyber_check = ""
    if user["role"] in ("cybersecurity_team","admin"):
        cyber_check = (
            '<div id="cyber_verify_box" style="display:none">'
            '<div class="verify-box">'
            '<input type="checkbox" name="cyber_verified" value="1" id="cv_chk"'
            ' required style="width:auto;margin-right:6px">'
            '<label for="cv_chk">'
            '&#10003; I confirm that all data has been verified and is correct. '
            'All teams have completed their tasks. Inventory is fully updated.</label>'
            '</div></div>'
        )

    # Reassign section
    reassign_html = ""
    if can_reassign(user["role"]):
        reassign_html = (
            '<div class="fg"><label>Reassign to Team</label>'
            '<select id="tu_assigned_dept" name="assigned_dept">'
            '<option value="">-- Keep current --</option>'
            '<option value="IT">IT</option>'
            '<option value="Network">Network</option>'
            '<option value="Security">Security</option>'
            '</select></div>'
        )

    # Status options for update modal
    upd_sts = sel_opts([("","-- Select Status --")] + [(s,s) for s in allowed_statuses(user["role"])])

    # Asset IDs for add form
    asset_opts = sel_opts([("","-- Select Asset (optional) --")] + asset_ids)
    type_opts  = sel_opts([("","-- Select Type --"),"New Installation","Format",
                            "Relocation","Cybersecurity","General"])
    team_opts  = sel_opts([("","-- Select Team --"),"IT","Network","Security"])
    prio_opts  = sel_opts(["Normal","High","Urgent"])

    content = (
        alert(flash, fk) +
        '<div class="top-bar">'
        '<div class="page-title">Tickets ({})</div>'
        '<button class="btn btn-p" onclick="openModal(\'addModal\')">+ Raise Ticket</button>'
        '</div>'
        '<form method="GET" action="/tickets"><div class="filter-bar">'
        '<input name="q" value="{}" placeholder="Search ID / title / raised by / asset"'
        ' style="min-width:160px">'
        '<select name="status">{}</select>'
        '{}'
        '<select name="type">{}</select>'
        '<select name="prio">{}</select>'
        '<button type="submit" class="btn btn-o">Filter</button>'
        '<a href="/tickets" class="btn btn-o">Reset</a>'
        '</div></form>'
        '<div class="card"><table>'
        '<tr><th>Ticket ID</th><th>Title</th><th>Assigned Team</th><th>Type</th><th>Team</th>'
        '<th>Status</th><th>Priority</th><th>Asset</th><th>Age</th><th>Action</th></tr>'
        '{} </table></div>'

        # Add ticket modal — GAP 7: workflow hint; GAP 3: requestor section
        '<div class="modal-bg" id="addModal"><div class="modal">'
        '<h2>Raise New Ticket</h2><form method="POST" action="/tickets/add">'
        '<div class="form-grid">'
        '<div class="fg full"><label>Problem Title <span class="req">*</span></label>'
        '<input name="title" required placeholder="e.g. Printer not working in Room 204"></div>'
        '<div class="fg"><label>Ticket Type <span class="req">*</span></label>'
        '<select name="ticket_type" id="ticket_type_sel" required onchange="updateWorkflowHint()">'
        '{to}</select></div>'
        '<div class="fg"><label>Assign to Team <span class="req">*</span></label>'
        '<select name="assigned_dept" required>{tmo}</select></div>'
        '<div class="fg"><label>Priority</label>'
        '<select name="priority">{po}</select></div>'
        '<div class="fg"><label>Link to Asset ID</label>'
        '<select name="asset_id_ref">{ao}</select></div>'
        '<div class="fg"><label>Location</label>'
        '<input name="location" placeholder="e.g. Room 204, Block A"></div>'
        '<div class="fg full"><label>Description</label>'
        '<textarea name="description" rows="2"'
        ' placeholder="Describe the problem in detail"></textarea></div>'
        '</div>'
        '<div id="workflow_hint" style="display:none;font-size:11px;color:#1565c0;'
        'background:#e3f2fd;padding:6px 10px;border-radius:5px;margin:8px 0"></div>'
        # GAP 3: Pre-ticket requestor section (Step 1 — IT Support Desk)
        '<div class="fg full"><label>Search Existing User</label>'
        '<input type="text" id="user_search" placeholder="Search user by name, email or phone">'
        '<div id="search_results" style="background:#fff;border:1px solid #d1d8e0;'
        'border-radius:4px;max-height:180px;overflow:auto;margin-top:6px"></div></div>'
        '<div style="margin-top:10px">'
        '<button type="button" class="btn btn-o btn-sm" onclick="toggleRequestorSection()">'
        '+ Step 1: Organisation &amp; User Details (optional but recommended)</button>'
        '</div>'
        '<div id="requestor_section" style="margin-top:10px;'
        'border:1px solid #c5cae9;border-radius:8px;padding:12px;background:#f3f4fb">'
        '<p style="font-size:11px;color:#555;margin-bottom:10px">'
        'Fill these before creating the ticket (as per Step 1 workflow):</p>'
        '<div class="form-grid">'
        '<div class="fg"><label>Ministry</label>'
        '<select name="req_ministry">{min_opts}</select></div>'
        '<div class="fg"><label>Department</label>'
        '<select name="req_department">{dept_opts}</select></div>'
        '<div class="fg"><label>Block</label>'
        '<select name="req_block">{block_opts}</select></div>'
        '<div class="fg"><label>Floor</label>'
        '<select name="req_floor">{floor_opts}</select></div>'
        '<div class="fg"><label>Room</label>'
        '<input name="req_room" placeholder="Room"></div>'
        '<div class="fg"><label>Workstation</label>'
        '<input name="req_workstation" placeholder="Workstation"></div>'
        '<input type="hidden" name="req_location" id="req_location_hidden">'
        '<div class="fg"><label>Asset User</label>'
        '<input name="req_asset_user" placeholder="Name of user"></div>'
        '<div class="fg"><label>Division</label>'
        '<select name="req_division">{div_opts}</select></div>'
        '<div class="fg"><label>Designation</label>'
        '<select name="req_designation">{desig_opts}</select></div>'
        '<div class="fg"><label>User Email ID</label>'
        '<input name="req_user_email" type="email" placeholder="user@office.gov.in"></div>'
        '<div class="fg"><label>User Phone No.</label>'
        '<input name="req_user_phone" placeholder="9XXXXXXXXX"></div>'
        '<div class="fg"><label>Asset Custodian</label>'
        '<input name="req_custodian" placeholder="Custodian name"></div>'
        '</div></div>'
        '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:12px">'
        '<button type="button" class="btn btn-o" onclick="closeModal(\'addModal\')">Cancel</button>'
        '<button type="submit" class="btn btn-p">Submit Ticket</button>'
        '</div></form></div></div>'

        # Update ticket modal
        '<div class="modal-bg" id="updateModal"><div class="modal">'
        '<h2>Update Ticket</h2><form method="POST" action="/tickets/update">'
        '<input type="hidden" id="tu_tid" name="tid">'
        '<div class="form-grid">'
        '<div class="fg"><label>New Status <span class="req">*</span></label>'
        '<select id="tu_status" name="status" onchange="toggleCyberBox()">{uso}</select></div>'
        '{rah}'
        '<div class="fg"><label>Pending With Team (if Pending)</label>'
        '<select id="tu_pending_team" name="pending_team">'
        '<option value="">-- N/A --</option>'
        '<option value="IT">IT</option>'
        '<option value="Network">Network</option>'
        '<option value="Security">Security</option>'
        '</select></div>'
        '<div class="fg full"><label>Resolution / Progress Notes</label>'
        '<textarea id="tu_resolution_notes" name="resolution_notes" rows="3"'
        ' placeholder="What was done or is pending?"></textarea></div>'
        '</div>'
        '{cyber}'
        '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:10px">'
        '<button type="button" class="btn btn-o" onclick="closeModal(\'updateModal\')">'
        'Cancel</button>'
        '<button type="submit" class="btn btn-s">Update Ticket</button>'
        '</div></form></div></div>'
    ).format(
        len(tickets), esc(q),
        st_sel, dept_filt, tp_sel, pr_sel, rows,
        to=type_opts, tmo=team_opts, po=prio_opts, ao=asset_opts,
        uso=upd_sts, rah=reassign_html, cyber=cyber_check,
        min_opts=build_dropdown("ministry",""),
        dept_opts=build_dropdown("department",""),
        block_opts=build_dropdown("block",""),
        floor_opts=build_dropdown("floor",""),
        div_opts=build_dropdown("division",""),
        desig_opts=build_dropdown("designation",""),
    )
    return wrap_page(content, user, "tickets")

# ── Page: Ticket detail & history (Feature 2) ─────────────────────────────────

def page_ticket_view(user, ticket_id):
    conn = get_db()
    t = conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
    if not t:
        conn.close(); return None

    # RBAC check
    dept_filter = role_dept_filter(user["role"])
    if not can_view_all_tickets(user["role"]) and t["assigned_dept"] != dept_filter:
        conn.close(); return None

    asset_info = None
    if t["asset_id_ref"]:
        asset_info = conn.execute(
            "SELECT device_name, asset_category FROM inventory WHERE asset_id=?",
            (t["asset_id_ref"],)).fetchone()

    # Fetch history from audit_log (all entries mentioning this ticket_id)
    history = conn.execute(
        "SELECT * FROM audit_log WHERE detail LIKE ? ORDER BY ts ASC",
        ("%{}%".format(ticket_id),)).fetchall()

    transfer_history = conn.execute(
        "SELECT * FROM ticket_history WHERE ticket_id=? ORDER BY ts ASC",
        (ticket_id,)).fetchall()
    conn.close()

    def row(label, val, html=False):
        v = val if html else esc(safe(val))
        return (
            '<tr><td style="font-weight:bold;color:#555;font-size:11px;'
            'width:180px;padding:6px 10px;border-bottom:1px solid #eee">{}</td>'
            '<td style="font-size:12px;padding:6px 10px;border-bottom:1px solid #eee">{}</td></tr>'
        ).format(esc(label), v)

    cv_badge = ""
    if t["cyber_verified"]:
        cv_badge = ' <span class="badge b-closed">&#10003; Cybersecurity Verified</span>'

    detail_html = (
        '<div class="card"><div class="card-title">'
        'Ticket Information&nbsp;{}&nbsp;{}&nbsp;{}</div>'
        '<table style="min-width:0">'
        '{}'
        '</table></div>'
    ).format(
        status_badge(t["status"]),
        prio_badge(t["priority"]),
        cv_badge,
        row("Ticket ID",  t["ticket_id"])
        + row("Title",    t["title"])
        + row("Assigned Team", team_badge(t.get("assigned_team") or "IT Help Desk"), html=True)
        + row("Team",     t["assigned_dept"])
        + row("Raised By",t["raised_by"])
        + row("Role",     role_display(t["raised_by_role"] or ""))
        + row("Location", t["location"])
        + row("Asset ID", t["asset_id_ref"])
        + (row("Asset Name", asset_info["device_name"]) if asset_info and asset_info["device_name"] else "")
        + (row("Asset Category", asset_info["asset_category"]) if asset_info and asset_info["asset_category"] else "")
        + row("Created",  t["created_at"])
        + row("Assigned At", t["assigned_at"])
        + row("Completed At",t["completed_at"])
        + row("Closed At",   t["resolved_at"])
        + row("Last Updated",t["updated_at"])
        + row("Description", t["description"])
        + row("Resolution Notes", t["resolution_notes"])
    )

    # GAP 3: Requestor details section if filled
    req_fields = [
        ("Ministry",      t["req_ministry"]),
        ("Department",    t["req_department"]),
        ("Location",      t["req_location"]),
        ("Asset User",    t["req_asset_user"]),
        ("Division",      t["req_division"]),
        ("Designation",   t["req_designation"]),
        ("User Email",    t["req_user_email"]),
        ("User Phone",    t["req_user_phone"]),
        ("Custodian",     t["req_custodian"]),
    ]
    filled_req = [(l, safe(v)) for l, v in req_fields if safe(v).strip()]
    if filled_req:
        req_rows = "".join(row(l, v) for l, v in filled_req)
        detail_html += (
            '<div class="card"><div class="card-title">'
            'Step 1 — Requestor / Organisation Details</div>'
            '<table style="min-width:0">{}</table></div>'
        ).format(req_rows)

    transfer_rows = ""
    for h in transfer_history:
        from_badge = team_badge(h["from_team"]) if h["from_team"] else "-"
        to_badge = team_badge(h["to_team"]) if h["to_team"] else "-"
        transfer_rows += (
            '<tr><td style="font-size:11px;white-space:nowrap;color:#888">{}</td>'
            '<td style="font-size:12px;font-weight:bold">{}</td>'
            '<td style="font-size:12px">{}</td>'
            '<td style="font-size:12px">{}</td>'
            '<td style="font-size:11px;color:#555">{}</td></tr>'
        ).format(
            esc(h["ts"]), esc(h["action"]), from_badge,
            to_badge, esc(h["remarks"] or "")
        )
    if not transfer_rows:
        transfer_rows = '<tr><td colspan="5" class="empty">No transfer history for this ticket.</td></tr>'

    detail_html += (
        '<div class="card"><div class="card-title">Transfer History</div>'
        '<table style="min-width:0"><tr><th>Time</th><th>Action</th>'
        '<th>From</th><th>To</th><th>Remarks</th></tr>{}</table></div>'
    ).format(transfer_rows)

    transfer_html = ""
    if user["role"] in ("admin","it_support_desk","it_team","network_team","cybersecurity_team"):
        team_options = ""
        for team in ["IT Help Desk","IT Team","Network Team","Cybersecurity Team"]:
            team_options += '<option value="{}"{}>{}</option>'.format(
                team, " selected" if team == (t.get("assigned_team") or "IT Help Desk") else "", team)
        transfer_html = (
            '<div class="card"><div class="card-title">Transfer Ticket</div>'
            '<form method="POST" action="/tickets/transfer">'
            '<input type="hidden" name="ticket_id" value="{}">'
            '<div class="fg"><label>Transfer To</label>'
            '<select name="to_team" required>{}</select></div>'
            '<div class="fg full"><label>Remarks</label>'
            '<textarea name="remarks" rows="2" placeholder="Optional comments"></textarea></div>'
            '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:8px">'
            '<button type="submit" class="btn btn-p">Transfer</button>'
            '</div></form></div>'
        ).format(esc(ticket_id), team_options)

    # Build status timeline
    timeline_html = '<ul class="timeline">'
    # Show standard lifecycle steps with highlight on current
    for st in ALL_STATUSES:
        cls = ""
        ts  = ""
        if st == "Closed":   cls = "tl-close"; ts = safe(t["resolved_at"])
        if st == "Completed":ts = safe(t["completed_at"])
        if st == "Assigned": ts = safe(t["assigned_at"])
        if st == "Pending":  cls = "tl-pending"
        active = "font-weight:bold;color:#1a3e6f" if st == t["status"] else "color:#888"
        timeline_html += (
            '<li class="{}">'
            '<span style="{}">{}</span>'
            '{}'
            '</li>'
        ).format(cls, active, esc(st),
                 '<br><span style="font-size:10px;color:#aaa">{}</span>'.format(esc(ts)) if ts else "")
    timeline_html += "</ul>"

    # Audit history
    hist_rows = ""
    for h in history:
        hist_rows += (
            '<tr><td style="font-size:11px;white-space:nowrap;color:#888">{}</td>'
            '<td style="font-size:12px;font-weight:bold">{}</td>'
            '<td style="font-size:12px">{}</td>'
            '<td style="font-size:11px;color:#555">{}</td></tr>'
        ).format(esc(h["ts"]), esc(h["by_user"]), esc(h["action"]), esc(h["detail"] or ""))
    if not hist_rows:
        hist_rows = '<tr><td colspan="4" class="empty">No log entries for this ticket.</td></tr>'

    html = (
        '<div class="top-bar">'
        '<div class="page-title">Ticket: {}</div>'
        '<a href="/tickets" class="btn btn-o">Back to Tickets</a>'
        '</div>'
        '{}'  # details card(s)
        '{}'  # transfer form card
        '<div style="display:grid;grid-template-columns:1fr 280px;gap:16px">'
        '<div>'
        '<div class="card"><div class="card-title">Activity History</div>'
        '<table style="min-width:0">'
        '<tr><th>Time</th><th>User</th><th>Action</th><th>Detail</th></tr>'
        '{}</table></div></div>'
        '<div><div class="card"><div class="card-title">Status Timeline</div>'
        '{}</div></div>'
        '</div>'
    ).format(esc(ticket_id), detail_html, transfer_html, hist_rows, timeline_html)

    return wrap_page(html, user, "tickets")

# ── Page: Change Password (Feature 1) ─────────────────────────────────────────

def page_change_password(user, flash="", fk="ok"):
    content = (
        alert(flash, fk) +
        '<div class="top-bar"><div class="page-title">Change Password</div></div>'
        '<div class="card" style="max-width:480px">'
        '<form method="POST" action="/change_password">'
        '<div class="fg" style="margin-bottom:12px"><label>Current Password <span class="req">*</span></label>'
        '<input type="password" name="current_pw" required placeholder="Enter your current password"></div>'
        '<div class="fg" style="margin-bottom:12px"><label>New Password <span class="req">*</span></label>'
        '<input type="password" name="new_pw" required placeholder="Minimum {} characters"></div>'
        '<div class="fg" style="margin-bottom:16px"><label>Confirm New Password <span class="req">*</span></label>'
        '<input type="password" name="confirm_pw" required placeholder="Re-enter new password"></div>'
        '<div style="display:flex;gap:10px">'
        '<a href="/dashboard" class="btn btn-o">Cancel</a>'
        '<button type="submit" class="btn btn-p">Update Password</button>'
        '</div></form></div>'
    ).format(MIN_PASSWORD_LEN)
    return wrap_page(content, user, "dashboard")

# ── Page: Dropdown Approval System (Feature 3) ────────────────────────────────

def page_dropdowns(user, flash="", fk="ok"):
    if user["role"] != "admin": return None
    conn = get_db()
    all_dd = conn.execute(
        "SELECT * FROM dropdown_values ORDER BY status,field_name,value").fetchall()
    conn.close()

    # Group by status
    by_status = {"Pending": [], "Approved": [], "Rejected": []}
    for r in all_dd:
        by_status.get(r["status"], []).append(r)

    pending_rows = ""
    for r in by_status["Pending"]:
        pending_rows += (
            "<tr>"
            "<td><b>{}</b></td><td>{}</td>"
            "<td>{}</td><td style='color:#888'>{}</td>"
            "<td>"
            "<form method='POST' action='/dropdowns/approve' style='display:inline'>"
            "<input type='hidden' name='id' value='{}'>"
            "<button type='submit' class='btn btn-s btn-sm'>Approve</button>"
            "</form>&nbsp;"
            "<form method='POST' action='/dropdowns/reject' style='display:inline'>"
            "<input type='hidden' name='id' value='{}'>"
            "<button type='submit' class='btn btn-d btn-sm'>Reject</button>"
            "</form>"
            "</td></tr>"
        ).format(
            esc(r["field_name"]), esc(r["value"]),
            esc(r["requested_by"] or "-"),
            esc(r["created_at"][:16]),
            r["id"], r["id"]
        )
    if not pending_rows:
        pending_rows = '<tr><td colspan="5" class="empty">No pending requests.</td></tr>'

    approved_rows = "".join(
        "<tr><td><b>{}</b></td><td>{}</td>"
        "<td style='color:#888'>{}</td>"
        "<td><form method='POST' action='/dropdowns/reject' style='display:inline'>"
        "<input type='hidden' name='id' value='{}'>"
        "<button type='submit' class='btn btn-d btn-sm'>Remove</button>"
        "</form></td></tr>".format(
            esc(r["field_name"]), esc(r["value"]),
            esc(r["approved_by"] or "system"),
            r["id"])
        for r in by_status["Approved"]
    ) or '<tr><td colspan="4" class="empty">No approved values.</td></tr>'

    dd_field_opts = sel_opts([("","-- Select Field --")] +
                             [(f,f.replace("_"," ").title()) for f in DYNAMIC_DROPDOWN_FIELDS])

    content = (
        alert(flash, fk) +
        '<div class="top-bar">'
        '<div class="page-title">Dropdown Management</div>'
        '<button class="btn btn-p" onclick="openModal(\'addModal\')">+ Add Approved Value</button>'
        '</div>'
        '<div class="card"><div class="card-title">Pending Requests ({})</div>'
        '<table><tr><th>Field</th><th>Requested Value</th>'
        '<th>Requested By</th><th>Date</th><th>Action</th></tr>'
        '{}</table></div>'
        '<div class="card"><div class="card-title">Approved Values</div>'
        '<table><tr><th>Field</th><th>Value</th><th>Approved By</th><th>Action</th></tr>'
        '{}</table></div>'
        '<div class="modal-bg" id="addModal"><div class="modal">'
        '<h2>Add Approved Dropdown Value</h2>'
        '<form method="POST" action="/dropdowns/add">'
        '<div class="form-grid-2" style="margin-bottom:14px">'
        '<div class="fg"><label>Field <span class="req">*</span></label>'
        '<select name="field_name" required>{}</select></div>'
        '<div class="fg"><label>Value <span class="req">*</span></label>'
        '<input name="value" required placeholder="e.g. Block C"></div>'
        '</div>'
        '<div style="display:flex;gap:10px;justify-content:flex-end">'
        '<button type="button" class="btn btn-o" onclick="closeModal(\'addModal\')">Cancel</button>'
        '<button type="submit" class="btn btn-p">Add Value</button>'
        '</div></form></div></div>'
    ).format(
        len(by_status["Pending"]),
        pending_rows, approved_rows, dd_field_opts
    )
    return wrap_page(content, user, "dropdowns")

def page_dropdown_request(user, field="", flash="", fk="ok"):
    """Page for any user to request a new dropdown value."""
    field_opts = sel_opts(
        [("","-- Select Field --")]
        + [(f, f.replace("_"," ").title()) for f in DYNAMIC_DROPDOWN_FIELDS],
        selected=field)
    content = (
        alert(flash, fk) +
        '<div class="top-bar">'
        '<div class="page-title">Request New Dropdown Value</div></div>'
        '<div class="card" style="max-width:480px">'
        '<p style="font-size:12px;margin-bottom:12px;color:#555">'
        'Your request will be sent to the Admin for approval before the value '
        'becomes available in the system.</p>'
        '<form method="POST" action="/dropdowns/request">'
        '<div class="fg" style="margin-bottom:12px">'
        '<label>Field <span class="req">*</span></label>'
        '<select name="field_name" required>{}</select></div>'
        '<div class="fg" style="margin-bottom:16px">'
        '<label>New Value <span class="req">*</span></label>'
        '<input name="value" required placeholder="Enter the new value to add"></div>'
        '<div style="display:flex;gap:10px">'
        '<a href="/inventory" class="btn btn-o">Cancel</a>'
        '<button type="submit" class="btn btn-p">Submit Request</button>'
        '</div></form></div>'
    ).format(field_opts)
    return wrap_page(content, user, "inventory")

# ── Page: Inventory Drafts (Feature 4) ────────────────────────────────────────

def page_drafts(user, flash="", fk="ok"):
    team_name = user_lock_team(user["role"])
    conn = get_db()
    if user["role"] == "admin":
        drafts = conn.execute(
            "SELECT * FROM inventory_drafts ORDER BY updated_at DESC").fetchall()
    else:
        drafts = conn.execute(
            "SELECT * FROM inventory_drafts WHERE team=? ORDER BY updated_at DESC",
            (team_name,)).fetchall()
    conn.close()

    rows = ""
    for d in drafts:
        rows += (
            "<tr>"
            "<td><b>{name}</b></td>"
            "<td><span class='badge b-draft'>{team}</span></td>"
            "<td>{created}</td><td>{updated}</td><td>{by}</td>"
            "<td>"
            "<a href='/inventory/drafts/load?id={did}' class='btn btn-p btn-sm'>Resume</a>&nbsp;"
            "<form method='POST' action='/inventory/drafts/delete' style='display:inline'>"
            "<input type='hidden' name='draft_id' value='{did}'>"
            "<button type='submit' class='btn btn-d btn-sm'"
            " onclick=\"return confirm('Delete this draft?')\">Delete</button>"
            "</form>"
            "</td></tr>"
        ).format(
            name=esc(d["draft_name"]), team=esc(d["team"]),
            created=esc(d["created_at"][:16]), updated=esc(d["updated_at"][:16]),
            by=esc(d["updated_by"] or d["created_by"]),
            did=d["id"]
        )
    if not rows:
        rows = '<tr><td colspan="6" class="empty">No drafts saved yet.</td></tr>'

    content = (
        alert(flash, fk) +
        '<div class="top-bar"><div class="page-title">Inventory Drafts</div>'
        '<a href="/inventory/add" class="btn btn-p">+ New Asset</a></div>'
        '<div class="alert al-in">'
        'Drafts are visible to your entire team. They do NOT update the live inventory '
        'until you load and submit the draft as a completed form.</div><br>'
        '<div class="card"><table>'
        '<tr><th>Draft Name</th><th>Team</th><th>Created</th>'
        '<th>Last Updated</th><th>By</th><th>Actions</th></tr>'
        '{}</table></div>'
    ).format(rows)
    return wrap_page(content, user, "inventory")

# ── Page: Users ───────────────────────────────────────────────────────────────

def page_users(user, flash="", fk="ok"):
    conn = get_db()
    users = conn.execute("SELECT * FROM users ORDER BY name").fetchall()
    conn.close()
    role_opts = [
        ("admin","Admin"),("it_support_desk","IT Support Desk"),
        ("it_team","IT Team"),("network_team","Network Team"),
        ("cybersecurity_team","Cybersecurity Team"),
    ]
    rows = ""
    for u in users:
        rcls = "b-" + u["role"].replace("_","-")
        acls = "b-active" if u["active"] else "b-removed"
        al   = "Active" if u["active"] else "Inactive"
        ta   = "/users/deactivate" if u["active"] else "/users/activate"
        tl   = "Deactivate" if u["active"] else "Activate"
        rows += (
            "<tr><td><b>{}</b></td><td>{}</td>"
            "<td><span class='badge {}'>{}</span></td>"
            "<td><span class='badge {}'>{}</span></td>"
            "<td style='color:#888'>{}</td>"
            "<td>"
            "<a href='/users/edit?id={}' class='btn btn-o btn-sm'>Edit</a> "
            "<form method='POST' action='{}' style='display:inline'>"
            "<input type='hidden' name='uid' value='{}'>"
            "<button type='submit' class='btn btn-o btn-sm'>{}</button>"
            "</form></td></tr>"
        ).format(
            esc(u["name"]), esc(u["email"]),
            rcls, esc(role_display(u["role"])),
            acls, al, esc(u["created_at"][:16]),
            u["id"], ta, u["id"], tl)
    if not rows:
        rows = '<tr><td colspan="6" class="empty">No users.</td></tr>'

    content = (
        alert(flash, fk) +
        '<div class="top-bar"><div class="page-title">Users</div>'
        '<button class="btn btn-p" onclick="openModal(\'addModal\')">+ Add User</button></div>'
        '<div class="card"><table>'
        '<tr><th>Name</th><th>Email</th><th>Role</th>'
        '<th>Status</th><th>Created</th><th>Action</th></tr>'
        '{}</table></div>'
        '<div class="modal-bg" id="addModal"><div class="modal"><h2>Add New User</h2>'
        '<form method="POST" action="/users/add">'
        '<div class="form-grid">'
        '<div class="fg"><label>Full Name <span class="req">*</span></label>'
        '<input name="name" required></div>'
        '<div class="fg"><label>Email <span class="req">*</span></label>'
        '<input name="email" type="email" required placeholder="name@office.local"></div>'
        '<div class="fg"><label>Password <span class="req">*</span></label>'
        '<input name="password" type="password" required placeholder="Min {} chars"></div>'
        '<div class="fg"><label>Role <span class="req">*</span></label>'
        '<select name="role">{}</select></div>'
        '</div>'
        '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:10px">'
        '<button type="button" class="btn btn-o" onclick="closeModal(\'addModal\')">Cancel</button>'
        '<button type="submit" class="btn btn-p">Create User</button>'
        '</div></form></div></div>'
    ).format(rows, MIN_PASSWORD_LEN, sel_opts(role_opts))
    return wrap_page(content, user, "users")

def page_user_edit(user, edit_user, flash="", fk="ok"):
    if not edit_user:
        return '<h2 style="font-family:Arial;padding:30px">User not found.</h2>'
    role_opts = [
        ("admin","Admin"),("it_support_desk","IT Support Desk"),
        ("it_team","IT Team"),("network_team","Network Team"),
        ("cybersecurity_team","Cybersecurity Team"),
    ]
    content = (
        alert(flash, fk) +
        '<div class="top-bar"><div class="page-title">Edit User</div>'
        '<a href="/users" class="btn btn-o">Back to Users</a></div>'
        '<div class="card" style="max-width:520px">'
        '<form method="POST" action="/users/edit">'
        '<input type="hidden" name="uid" value="{uid}">' 
        '<div class="form-grid">'
        '<div class="fg"><label>Full Name</label>'
        '<input name="name" value="{name}" readonly></div>'
        '<div class="fg"><label>Email</label>'
        '<input name="email" value="{email}" readonly></div>'
        '<div class="fg"><label>Role <span class="req">*</span></label>'
        '<select name="role">{role_opts}</select></div>'
        '<div class="fg"><label>New Password</label>'
        '<input name="password" type="password" placeholder="Leave blank to keep current password"></div>'
        '</div>'
        '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:10px">'
        '<a href="/users" class="btn btn-o">Cancel</a>'
        '<button type="submit" class="btn btn-p">Save Changes</button>'
        '</div></form></div>'
    ).format(
        uid=esc(edit_user["id"]),
        name=esc(edit_user["name"]),
        email=esc(edit_user["email"]),
        role_opts=sel_opts(role_opts, selected=edit_user["role"])
    )
    return wrap_page(content, user, "users")

# ── Page: Activity Log ────────────────────────────────────────────────────────

def page_log(user, flash="", fk="ok", from_date="", to_date=""):
    conn = get_db()
    q = "SELECT * FROM audit_log WHERE 1=1"; ps = []
    if from_date: q += " AND date(ts)>=?"; ps.append(from_date)
    if to_date:   q += " AND date(ts)<=?"; ps.append(to_date)
    q += " ORDER BY ts DESC LIMIT 500"
    entries = conn.execute(q, ps).fetchall()
    conn.close()

    rows = "".join(
        "<tr><td style='white-space:nowrap;color:#888;font-size:10px'>{}</td>"
        "<td style='font-size:11px;font-weight:bold'>{}</td>"
        "<td style='font-size:11px'>{}</td>"
        "<td style='color:#666;font-size:10px'>{}</td></tr>".format(
            esc(e["ts"]), esc(e["by_user"]), esc(e["action"]), esc(e["detail"] or ""))
        for e in entries
    ) or '<tr><td colspan="4" class="empty">No entries found.</td></tr>'

    content = (
        alert(flash, fk) +
        '<div class="top-bar">'
        '<div class="page-title">Activity Log ({} entries)</div>'
        '<a href="/log/export?from={}&amp;to={}" class="btn btn-s">Export CSV</a></div>'
        '<form method="GET" action="/log"><div class="filter-bar">'
        '<label style="font-size:12px">From:</label><input type="date" name="from" value="{}">'
        '<label style="font-size:12px">To:</label><input type="date" name="to" value="{}">'
        '<button type="submit" class="btn btn-o">Filter</button>'
        '<a href="/log" class="btn btn-o">Reset</a></div></form>'
        '<div class="card"><table>'
        '<tr><th>Timestamp</th><th>User</th><th>Action</th><th>Details</th></tr>'
        '{}</table></div>'
    ).format(len(entries), esc(from_date), esc(to_date),
             esc(from_date), esc(to_date), rows)
    return wrap_page(content, user, "log")

# ── CSV generation ────────────────────────────────────────────────────────────

EXPORT_HEADERS = [
    "Asset ID","Ministry","Department","Location",
    "Asset User","Division","Designation","User Email ID","User Phone No.","Asset Custodian",
    "Asset Category","Device Name","Asset Description","Make Brand","Model","Serial No.",
    "Purchase Date","Operating System","IP Address","MAC Address","OS Installation Date",
    "Port Details","Subnet Mask","VLAN ID","Network Connection Type","EDR","UEM",
    "Asset Status","Asset Removal Date",
    "Asset Installation Date","Asset End of Support Date","Asset End of Life Date",
    "AMC/Warranty Status","AW Expiry Date","Critical","Remark",
]

def generate_inventory_csv(conn):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADERS)
    for r in conn.execute("SELECT * FROM inventory ORDER BY asset_id").fetchall():
        w.writerow([fmt_date(r[f]) if f in DATE_FIELDS else safe(r[f]) for f in ALL_INV_FIELDS])
    return buf.getvalue().encode("utf-8-sig")

def generate_single_asset_csv(asset):
    """Generate CSV for a single asset (Feature 8)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADERS)
    w.writerow([fmt_date(safe(asset[f])) if f in DATE_FIELDS else safe(asset[f])
                for f in ALL_INV_FIELDS])
    return buf.getvalue().encode("utf-8-sig")

def generate_log_csv(conn, from_date="", to_date=""):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Timestamp","User","Action","Details"])
    q = "SELECT * FROM audit_log WHERE 1=1"; ps = []
    if from_date: q += " AND date(ts)>=?"; ps.append(from_date)
    if to_date:   q += " AND date(ts)<=?"; ps.append(to_date)
    q += " ORDER BY ts"
    for e in conn.execute(q, ps).fetchall():
        w.writerow([e["ts"],e["by_user"],e["action"],e["detail"] or ""])
    return buf.getvalue().encode("utf-8-sig")

def generate_template_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADERS)
    w.writerow([
        "AST-0001","MeitY","IT Division","Block A, Room 101",
        "Rahul Sharma","Operations","Section Officer","rahul@office.gov.in","9XXXXXXXXX","Custodian",
        "Computer","Dell OptiPlex 7090","Desktop PC","Dell","OptiPlex 7090","SN-123",
        "01-04-2023","Windows 11 Pro","192.168.1.101","AA:BB:CC:DD:EE:FF","01-04-2023",
        "Port Number, Switch Name","255.255.255.0","10","LAN","CrowdStrike","SOTI",
        "Active","","05-04-2023","01-04-2028","01-04-2030","W","01-04-2026","N","Sample remark"
    ])
    return buf.getvalue().encode("utf-8-sig")

def generate_error_report_csv(err_rows):
    """Generate downloadable CSV error report (Feature 10)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Row Number","Asset ID","Error Reason"])
    for row in err_rows:
        w.writerow(row)
    return buf.getvalue().encode("utf-8-sig")

# ── CSV upload processing ─────────────────────────────────────────────────────

def process_csv_upload(filedata):
    errors = []
    try:    text = filedata.decode("utf-8-sig")
    except: text = filedata.decode("latin-1")
    reader  = csv.DictReader(io.StringIO(text))
    headers = reader.fieldnames or []
    if not headers:
        return {}, [], [], ["File is empty or has no headers."], 0
    mapping = map_csv_columns(headers)
    mapped_vals = [v for v in mapping.values() if v]
    for mf in MANDATORY_FIELDS:
        if mf not in mapped_vals:
            errors.append("Mandatory column '{}' not found.".format(mf))
    all_mapped = []; preview = []
    for i, row in enumerate(reader):
        mr = {}
        for orig, dbf in mapping.items():
            if dbf: mr[dbf] = (row.get(orig,"") or "").strip()
        for df in DATE_FIELDS:
            if df in mr: mr[df] = parse_date(mr[df])
        all_mapped.append(mr)
        if i < 10: preview.append(mr)
    return mapping, preview, all_mapped, errors, len(all_mapped)

def insert_csv_rows(all_rows, by_user):
    """Insert rows, collect error rows for downloadable report (Feature 10)."""
    conn = get_db()
    success = 0; skipped = 0; error_rows = []
    for i, row in enumerate(all_rows, start=2):
        asset_id = row.get("asset_id","").strip()
        if not asset_id:
            error_rows.append([i,"","Missing Asset ID"]); skipped+=1; continue
        if not row.get("asset_category"):
            error_rows.append([i,asset_id,"Missing Asset Category"]); skipped+=1; continue
        if not row.get("device_name"):
            error_rows.append([i,asset_id,"Missing Device Name"]); skipped+=1; continue
        if not row.get("asset_status"):
            error_rows.append([i,asset_id,"Missing Asset Status"]); skipped+=1; continue
            error_rows.append([i,asset_id,"Duplicate Asset ID -- skipped"]); skipped+=1; continue
        try:
            conn.execute(
                "INSERT INTO inventory("+",".join(ALL_INV_FIELDS)+") VALUES("
                +",".join(["?"]*len(ALL_INV_FIELDS))+")",
                tuple(row.get(f,"") for f in ALL_INV_FIELDS))
            success += 1
        except Exception as ex:
            error_rows.append([i,asset_id,str(ex)]); skipped+=1
    conn.commit(); conn.close()
    log_action("CSV Import", by_user,
               "{}: Inserted:{} Skipped:{}".format(by_user, success, skipped))
    return success, skipped, error_rows

# ── Request Handler ───────────────────────────────────────────────────────────

class Handler(http.server.BaseHTTPRequestHandler):

    def log_message(self, fmt, *args): pass   # suppress console noise

    def get_session(self):
        for part in self.headers.get("Cookie","").split(";"):
            part = part.strip()
            if part.startswith("session="):
                return sessions.get(part[8:])
        return None

    def send_html(self, body, code=200):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Content-Length",str(len(b)))
        self.send_header("Cache-Control","no-store")
        self.end_headers()
        self.wfile.write(b)

    def send_csv(self, data, filename):
        self.send_response(200)
        self.send_header("Content-Type","text/csv; charset=utf-8")
        self.send_header("Content-Disposition",'attachment; filename="{}"'.format(filename))
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, loc):
        self.send_response(302)
        self.send_header("Location",loc)
        self.end_headers()

    def read_form(self):
        n = int(self.headers.get("Content-Length",0))
        return urllib.parse.parse_qs(
            self.rfile.read(n).decode("utf-8","replace"),
            keep_blank_values=True)

    def fv(self, form, key):
        return form.get(key,[""])[0].strip()

    def qv(self, key, default=""):
        parts = self.path.split("?",1)
        if len(parts)<2: return default
        return urllib.parse.parse_qs(parts[1],keep_blank_values=True).get(key,[""])[0].strip() or default

    def pbase(self):
        return self.path.split("?")[0]

    # ── GET ───────────────────────────────────────────────────────────────────

    def do_GET(self):
        path = self.pbase()
        user = self.get_session()

        # ----- Public pages -----
        if path in ("/","/login"):
            if user: self.redirect("/dashboard")
            else:    self.send_html(login_page())
            return

        if path == "/logout":
            for part in self.headers.get("Cookie","").split(";"):
                part = part.strip()
                if part.startswith("session="):
                    sessions.pop(part[8:], None)
            self.send_response(302)
            self.send_header("Set-Cookie","session=; Path=/; Max-Age=0")
            self.send_header("Location","/login")
            self.end_headers()
            return

        if not user:
            self.redirect("/login"); return

        # ----- Dashboard -----
        if path == "/dashboard":
            self.send_html(page_dashboard(user)); return

        # ----- Change Password (Feature 1) -----
        if path == "/change_password":
            self.send_html(page_change_password(user)); return

        # ----- Inventory -----
        if path == "/inventory":
            self.send_html(page_inventory(user,
                fd_=self.qv("dept"), fc=self.qv("cat"),
                fs_=self.qv("status"), fcr=self.qv("crit"), q=self.qv("q"))); return

        if path == "/inventory/view":
            pg = page_inventory_view(user, self.qv("id"))
            self.send_html(pg or "<h2 style='font-family:Arial;padding:30px'>"
                           "Not found. <a href='/inventory'>Back</a></h2>",
                           200 if pg else 404); return

        if path == "/inventory/add":
            if user["role"] not in ("admin","it_team","it_support_desk"):
                self.redirect("/inventory"); return
            self.send_html(page_inventory_add(user)); return

        if path == "/inventory/edit":
            pg = page_inventory_edit(user, self.qv("id"))
            self.send_html(pg or "<h2 style='font-family:Arial;padding:30px'>"
                           "Not found.</h2>", 200 if pg else 404); return

        # ----- Print single asset (Feature 8) -----
        if path == "/inventory/print":
            conn = get_db()
            a = conn.execute("SELECT * FROM inventory WHERE asset_id=?",
                             (self.qv("id"),)).fetchone()
            conn.close()
            if a: self.send_html(page_inventory_print(a))
            else: self.redirect("/inventory")
            return

        if path == "/inventory/print_csv":
            conn = get_db()
            a = conn.execute("SELECT * FROM inventory WHERE asset_id=?",
                             (self.qv("id"),)).fetchone()
            conn.close()
            if a:
                data  = generate_single_asset_csv(a)
                fname = "asset_{}.csv".format(a["asset_id"].replace("/","_"))
                log_action("Asset Exported", user["name"],
                           "Single asset CSV: {}".format(a["asset_id"]))
                self.send_csv(data, fname)
            else: self.redirect("/inventory")
            return

        if path == "/inventory/upload":
            if user["role"] != "admin":
                self.redirect("/inventory"); return
            self.send_html(page_upload_form(user)); return

        if path == "/inventory/export":
            conn = get_db()
            data = generate_inventory_csv(conn); conn.close()
            fname = "inventory_{}.csv".format(datetime.now().strftime("%Y%m%d_%H%M%S"))
            log_action("Inventory Export", user["name"], fname)
            self.send_csv(data, fname); return

        if path == "/inventory/template":
            self.send_csv(generate_template_csv(), "inventory_template.csv"); return

        # ----- CSV Error Report download (Feature 10) -----
        if path == "/inventory/upload/errors":
            t = self.qv("t")
            err_rows = pending_uploads.pop("err_" + t, None)
            if err_rows is None:
                self.redirect("/inventory"); return
            data  = generate_error_report_csv(err_rows)
            fname = "upload_errors_{}.csv".format(datetime.now().strftime("%Y%m%d_%H%M%S"))
            log_action("CSV Error Report Downloaded", user["name"], fname)
            self.send_csv(data, fname); return

        # ----- Inventory Lock release (Feature 5) -----
        if path == "/inventory/locks/release":
            asset_id = self.qv("id")
            release_lock(asset_id)
            log_action("Lock Released", user["name"], "Asset: {}".format(asset_id))
            self.redirect("/inventory/edit?id={}".format(
                urllib.parse.quote(asset_id))); return

        # ----- Inventory Drafts (Feature 4) -----
        if path == "/inventory/drafts":
            if user["role"] not in ("admin","it_team","network_team"):
                self.redirect("/inventory"); return
            self.send_html(page_drafts(user)); return

        if path == "/inventory/drafts/load":
            if user["role"] not in ("admin","it_team","network_team"):
                self.redirect("/inventory"); return
            draft_id = self.qv("id")
            conn = get_db()
            d = conn.execute("SELECT * FROM inventory_drafts WHERE id=?",
                             (draft_id,)).fetchone()
            conn.close()
            if not d:
                self.send_html(page_drafts(user,"Draft not found.","er")); return
            try:
                data = json.loads(d["data_json"])
            except:
                data = {}
            # Determine action: if asset_id_ref exists, load into edit; else add
            if d["asset_id_ref"]:
                target = "/inventory/edit?id={}".format(
                    urllib.parse.quote(d["asset_id_ref"]))
            else:
                target = "/inventory/add"
            # Store in session for pre-fill (pass as query param won't work for large data)
            # Simpler: render the add form with pre-filled data directly
            content = (
                '<div class="alert al-in">Loaded draft: <b>{}</b>. '
                'Review the form and click Save Asset to add to inventory.</div>'
                '<div class="top-bar"><div class="page-title">Resume Draft: {}</div></div>'
                '<div class="card">{}</div>'
            ).format(esc(d["draft_name"]), esc(d["draft_name"]),
                     inv_form(data, user["role"], "/inventory/add", "Save Asset",
                              show_draft_btn=True))
            self.send_html(wrap_page(content, user, "inventory")); return

        # ----- Tickets -----
        if path == "/tickets":
            self.send_html(page_tickets(user,
                fst=self.qv("status"), fdept=self.qv("dept"),
                fprio=self.qv("prio"), ftype=self.qv("type"), q=self.qv("q"))); return

        if path == "/api/users/search":
            if not user:
                self.redirect("/login"); return
            q = self.qv("q")
            print("API HIT:", q)
            if not q or len(q) < 2:
                self.send_response(200)
                self.send_header("Content-Type","application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"[]")
                return
            conn = get_db()
            pattern = "%" + q + "%"
            rows = conn.execute(
                "SELECT DISTINCT asset_user AS name, user_email_id AS email, ministry, department, location, division, designation, user_phone_no AS phone, asset_custodian AS custodian "
                "FROM inventory WHERE asset_user LIKE ? OR user_email_id LIKE ? OR user_phone_no LIKE ? "
                "ORDER BY asset_user LIMIT 15",
                (pattern, pattern, pattern)).fetchall()
            conn.close()
            results = []
            for r in rows:
                loc = r["location"] or ""
                parts = [p.strip() for p in loc.split(" - ") if p.strip()]
                results.append({
                    "name": r["name"] or "",
                    "email": r["email"] or "",
                    "ministry": r["ministry"] or "",
                    "department": r["department"] or "",
                    "block": parts[0] if len(parts) > 0 else "",
                    "floor": parts[1] if len(parts) > 1 else "",
                    "room": parts[2] if len(parts) > 2 else "",
                    "workstation": parts[3] if len(parts) > 3 else "",
                    "division": r["division"] or "",
                    "designation": r["designation"] or "",
                    "phone": r["phone"] or "",
                    "custodian": r["custodian"] or ""
                })
            data = json.dumps(results)
            b = data.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type","application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return

        # ----- Ticket detail & history (Feature 2) -----
        if path == "/tickets/view":
            ticket_id = self.qv("id")
            pg = page_ticket_view(user, ticket_id)
            if pg: self.send_html(pg)
            else:  self.redirect("/tickets")
            return

        # ----- Users -----
        if path == "/users":
            if not can_manage_users(user["role"]):
                self.redirect("/dashboard"); return
            self.send_html(page_users(user)); return

        if path == "/users/edit":
            if not can_manage_users(user["role"]):
                self.redirect("/dashboard"); return
            uid = self.qv("id")
            conn = get_db()
            edit_user = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            conn.close()
            if not edit_user:
                self.send_html(page_users(user, "User not found.", "er")); return
            self.send_html(page_user_edit(user, edit_user)); return

        # ----- Dropdown management (Feature 3) -----
        if path == "/dropdowns":
            if user["role"] != "admin":
                self.redirect("/dashboard"); return
            pg = page_dropdowns(user)
            self.send_html(pg or "<h2>Forbidden</h2>"); return

        if path == "/dropdowns/request":
            self.send_html(page_dropdown_request(user, field=self.qv("field"))); return

        # ----- SLA Report (GAP 5) -----
        if path == "/sla":
            if user["role"] not in ("admin","it_support_desk"):
                self.redirect("/dashboard"); return
            self.send_html(page_sla_report(user)); return

        # ----- Activity Log -----
        if path == "/log":
            if user["role"] not in ("admin","it_support_desk"):
                self.redirect("/dashboard"); return
            self.send_html(page_log(user,
                from_date=self.qv("from"), to_date=self.qv("to"))); return

        if path == "/log/export":
            if user["role"] not in ("admin","it_support_desk"):
                self.redirect("/dashboard"); return
            conn = get_db()
            data = generate_log_csv(conn, self.qv("from"), self.qv("to"))
            conn.close()
            fname = "activity_log_{}.csv".format(datetime.now().strftime("%Y%m%d_%H%M%S"))
            log_action("Log Export", user["name"], fname)
            self.send_csv(data, fname); return

        self.send_html("<h2 style='font-family:Arial;padding:30px'>Page not found. "
                       "<a href='/dashboard'>Home</a></h2>", 404)

    # ── POST ──────────────────────────────────────────────────────────────────

    def do_POST(self):
        path = self.pbase()
        user = self.get_session()

        # ── Login ─────────────────────────────────────────────────────────────
        if path == "/login":
            form  = self.read_form()
            email = self.fv(form,"email")
            pw    = self.fv(form,"password")
            conn  = get_db()
            row   = conn.execute(
                "SELECT * FROM users WHERE email=? AND password=? AND active=1",
                (email, hash_pw(pw))).fetchone()
            conn.close()
            if row:
                token = new_token()
                sessions[token] = {
                    "id":row["id"],"name":row["name"],
                    "email":row["email"],"role":row["role"],
                }
                log_action("Login", row["name"], email, row["role"])
                self.send_response(302)
                self.send_header("Set-Cookie","session={}; Path=/; HttpOnly".format(token))
                self.send_header("Location","/dashboard")
                self.end_headers()
            else:
                log_action("Failed Login","unknown",email)
                self.send_html(login_page("Invalid email or password."))
            return

        if not user:
            self.redirect("/login"); return

        # ── Feature 1: Change Password ────────────────────────────────────────
        if path == "/change_password":
            form       = self.read_form()
            current_pw = self.fv(form,"current_pw")
            new_pw     = self.fv(form,"new_pw")
            confirm_pw = self.fv(form,"confirm_pw")
            conn = get_db()
            row  = conn.execute(
                "SELECT * FROM users WHERE id=? AND password=? AND active=1",
                (user["id"], hash_pw(current_pw))).fetchone()
            if not row:
                conn.close()
                self.send_html(page_change_password(
                    user,"Current password is incorrect.","er")); return
            if len(new_pw) < MIN_PASSWORD_LEN:
                conn.close()
                self.send_html(page_change_password(
                    user,"New password must be at least {} characters.".format(
                        MIN_PASSWORD_LEN),"er")); return
            if new_pw != confirm_pw:
                conn.close()
                self.send_html(page_change_password(
                    user,"New passwords do not match.","er")); return
            conn.execute("UPDATE users SET password=? WHERE id=?",
                         (hash_pw(new_pw), user["id"]))
            conn.commit(); conn.close()
            log_action("Password Changed", user["name"],
                       "User {} changed their password.".format(user["email"]),
                       user["role"])
            self.send_html(page_change_password(
                user,"Password updated successfully.","ok")); return

        # ── Add asset ─────────────────────────────────────────────────────────
        if path == "/inventory/add":
            if user["role"] not in ("admin","it_team","it_support_desk"):
                self.redirect("/inventory"); return
            form     = self.read_form()
            action   = self.fv(form,"_action")  # "draft" or ""
            asset_id = next_asset_id()

            # Save as Draft (Feature 4) — GAP 9: use user-supplied draft name
            if action == "draft":
                team_name  = user_lock_team(user["role"])
                data       = {f: (parse_date(self.fv(form,f)) if f in DATE_FIELDS
                                  else self.fv(form,f))
                              for f in ALL_INV_FIELDS}
                # Include new request fields
                data["block_new"] = self.fv(form,"block_new")
                data["floor_new"] = self.fv(form,"floor_new")
                user_name  = self.fv(form,"draft_name").strip()
                draft_name = (user_name or (asset_id or "Draft") +
                              " - " + datetime.now().strftime("%d/%m %H:%M"))
                conn = get_db()
                conn.execute(
                    "INSERT INTO inventory_drafts(draft_name,team,created_by,updated_by,"
                    "data_json) VALUES(?,?,?,?,?)",
                    (draft_name, team_name, user["name"], user["name"], json.dumps(data)))
                conn.commit(); conn.close()
                log_action("Draft Saved", user["name"],
                           "New asset draft: {}".format(draft_name), user["role"])
                self.send_html(page_inventory_add(
                    user,"Draft '{}' saved.".format(draft_name),"ok")); return

            # Normal save
            if not asset_id:
                self.send_html(page_inventory_add(user,"Asset ID is required.","er")); return
            if not self.fv(form,"device_name"):
                self.send_html(page_inventory_add(user,"Device Name is required.","er")); return
            if not self.fv(form,"asset_category"):
                self.send_html(page_inventory_add(user,"Asset Category is required.","er")); return
            conn = get_db()
            if conn.execute("SELECT 1 FROM inventory WHERE asset_id=?", (asset_id,)).fetchone():
                conn.close()
                self.send_html(page_inventory_add(user,"Asset ID already exists.","er")); return
            editable = editable_inv_fields(user["role"])
            vals = {}
            # 🔹 Build location from new fields
            block = self.fv(form,"block")
            print("BLOCK:", repr(block))
            if block == "Request New":
                block_new = self.fv(form,"block_new").strip()
                print("BLOCK_NEW:", repr(block_new))
                if not block_new:
                    conn.close()
                    self.send_html(page_inventory_add(user,"Please enter a new Block value.","er")); return
                # Save request
                try:
                    conn.execute(
                        "INSERT INTO dropdown_values(field_name,value,status,requested_by,requested_role)"
                        " VALUES(?,?, 'Pending',?,?)",
                        ("block", block_new, user["name"], user["role"]))
                except sqlite3.IntegrityError:
                    conn.close()
                    self.send_html(page_inventory_add(user,"This Block value has already been requested and is pending approval.","er")); return
                block = ""  # Don't save to inventory
            floor = self.fv(form,"floor")
            if floor == "Request New":
                floor_new = self.fv(form,"floor_new").strip()
                print("FLOOR:", repr(floor))
                print("FLOOR_NEW:", repr(floor_new))
                if not floor_new:
                    conn.close()
                    self.send_html(page_inventory_add(user,"Please enter a new Floor value.","er")); return
                # Save request
                try:
                    conn.execute(
                        "INSERT INTO dropdown_values(field_name,value,status,requested_by,requested_role)"
                        " VALUES(?,?, 'Pending',?,?)",
                        ("floor", floor_new, user["name"], user["role"]))
                except sqlite3.IntegrityError:
                    conn.close()
                    self.send_html(page_inventory_add(user,"This Floor value has already been requested and is pending approval.","er")); return
                floor = ""  # Don't save to inventory
            room = self.fv(form,"room").strip()
            ws = self.fv(form,"workstation").strip()

            # 🔹 Validate EDR field
            edr = self.fv(form,"edr")
            edr_reason = self.fv(form,"edr_reason").strip()
            if edr == "No" and not edr_reason:
                conn.close()
                self.send_html(page_inventory_add(user,"Reason is required when EDR is No.","er")); return

            # 🔹 Validate UEM field
            uem = self.fv(form,"uem")
            uem_reason = self.fv(form,"uem_reason").strip()
            if uem == "No" and not uem_reason:
                conn.close()
                self.send_html(page_inventory_add(user,"Reason is required when UEM is No.","er")); return

            location = " - ".join(filter(None, [block, floor, room, ws]))

            # 🔹 Save data
            for f in ALL_INV_FIELDS:
                if f in editable:
                    if f == "location":
                        vals[f] = location
                    else:
                        vals[f] = parse_date(self.fv(form,f)) if f in DATE_FIELDS else self.fv(form,f)
                else:
                    vals[f] = ""

            vals["asset_id"] = asset_id
            conn.execute(
                "INSERT INTO inventory("+",".join(ALL_INV_FIELDS)+") VALUES("
                +",".join(["?"]*len(ALL_INV_FIELDS))+")",
                tuple(vals[f] for f in ALL_INV_FIELDS))
            conn.commit(); conn.close()
            log_action("Asset Added", user["name"],
                       "{} | {}: {}".format(user["role"], asset_id, self.fv(form,"device_name")))
            self.redirect("/inventory/view?id="+urllib.parse.quote(asset_id)); return

        # ── Edit asset (with lock release on submit) ──────────────────────────
        if path == "/inventory/edit":
            form     = self.read_form()
            action   = self.fv(form,"_action")
            orig_id  = self.fv(form,"original_id")
            asset_id = orig_id

            if not orig_id:
                self.redirect("/inventory"); return

            # Save as Draft (Feature 4) — GAP 9: user-supplied draft name
            if action == "draft":
                team_name  = user_lock_team(user["role"])
                data       = {f: (parse_date(self.fv(form,f)) if f in DATE_FIELDS
                                  else self.fv(form,f))
                              for f in ALL_INV_FIELDS}
                # Include new request fields
                data["block_new"] = self.fv(form,"block_new")
                data["floor_new"] = self.fv(form,"floor_new")
                user_dn    = self.fv(form,"draft_name").strip()
                draft_name = (user_dn or (orig_id or "Draft") +
                              " edit - " + datetime.now().strftime("%d/%m %H:%M"))
                conn = get_db()
                conn.execute(
                    "INSERT INTO inventory_drafts(draft_name,team,asset_id_ref,"
                    "created_by,updated_by,data_json) VALUES(?,?,?,?,?,?)",
                    (draft_name, team_name, orig_id,
                     user["name"], user["name"], json.dumps(data)))
                conn.commit(); conn.close()
                log_action("Draft Saved", user["name"],
                           "Edit draft for {}: {}".format(orig_id, draft_name), user["role"])
                pg = page_inventory_edit(user, orig_id,
                                         "Draft '{}' saved.".format(draft_name), "ok")
                self.send_html(pg or ""); return

            # Lock check: prevent save if locked by another team
            lock = get_lock(orig_id)
            my_team = user_lock_team(user["role"])
            if lock and lock["locked_by_team"] != my_team:
                pg = page_inventory_edit(user, orig_id,
                    "Cannot save — asset is locked by {}. Please wait.".format(
                        lock["locked_by_team"]), "er")
                self.send_html(pg or ""); return

            editable = editable_inv_fields(user["role"])
            conn = get_db()
            existing = conn.execute(
                "SELECT * FROM inventory WHERE asset_id=?", (orig_id,)).fetchone()
            if not existing:
                conn.close(); self.redirect("/inventory"); return
            # 🔹 Build location from new fields for edit
            block = self.fv(form,"block")
            print("BLOCK (edit):", repr(block))
            if block == "Request New":
                block_new = self.fv(form,"block_new").strip()
                print("BLOCK_NEW (edit):", repr(block_new))
                if not block_new:
                    conn.close()
                    pg = page_inventory_edit(user, orig_id, "Please enter a new Block value.", "er")
                    self.send_html(pg or ""); return
                # Save request
                try:
                    conn.execute(
                        "INSERT INTO dropdown_values(field_name,value,status,requested_by,requested_role)"
                        " VALUES(?,?, 'Pending',?,?)",
                        ("block", block_new, user["name"], user["role"]))
                except sqlite3.IntegrityError:
                    conn.close()
                    pg = page_inventory_edit(user, orig_id, "This Block value has already been requested and is pending approval.", "er")
                    self.send_html(pg or ""); return
                block = ""  # Don't save to inventory
            floor = self.fv(form,"floor")
            if floor == "Request New":
                floor_new = self.fv(form,"floor_new").strip()
                print("FLOOR (edit):", repr(floor))
                print("FLOOR_NEW (edit):", repr(floor_new))
                if not floor_new:
                    conn.close()
                    pg = page_inventory_edit(user, orig_id, "Please enter a new Floor value.", "er")
                    self.send_html(pg or ""); return
                # Save request
                try:
                    conn.execute(
                        "INSERT INTO dropdown_values(field_name,value,status,requested_by,requested_role)"
                        " VALUES(?,?, 'Pending',?,?)",
                        ("floor", floor_new, user["name"], user["role"]))
                except sqlite3.IntegrityError:
                    conn.close()
                    pg = page_inventory_edit(user, orig_id, "This Floor value has already been requested and is pending approval.", "er")
                    self.send_html(pg or ""); return
                floor = ""  # Don't save to inventory
            room = self.fv(form,"room").strip()
            ws = self.fv(form,"workstation").strip()
            
            # 🔹 Validate EDR field
            edr = self.fv(form,"edr")
            edr_reason = self.fv(form,"edr_reason").strip()
            if edr == "No" and not edr_reason:
                conn.close()
                pg = page_inventory_edit(user, orig_id, "Reason is required when EDR is No.", "er")
                self.send_html(pg or ""); return

            # 🔹 Validate UEM field
            uem = self.fv(form,"uem")
            uem_reason = self.fv(form,"uem_reason").strip()
            if uem == "No" and not uem_reason:
                conn.close()
                pg = page_inventory_edit(user, orig_id, "Reason is required when UEM is No.", "er")
                self.send_html(pg or ""); return

            new_location = " - ".join(filter(None, [block, floor, room, ws]))

            sets = []; vals = []
            for f in ALL_INV_FIELDS:
                if f in editable:
                    if f == "location":
                        v = new_location
                    else:
                        v = parse_date(self.fv(form,f)) if f in DATE_FIELDS else self.fv(form,f)
                else: v = safe(existing[f])
                sets.append("{}=?".format(f)); vals.append(v)
            sets.append("updated_at=datetime('now','localtime')")
            vals.append(orig_id)
            conn.execute("UPDATE inventory SET {} WHERE asset_id=?".format(",".join(sets)), vals)
            if self.fv(form,"asset_status") == "Removed" and "asset_status" in editable:
                conn.execute(
                    "UPDATE tickets SET status='Completed',"
                    "resolution_notes='Asset removed.',updated_at=datetime('now','localtime')"
                    " WHERE asset_id_ref=? AND status NOT IN ('Closed','Completed')",
                    (asset_id,))
                log_action("Asset Removed", user["name"],
                           "Tickets completed for {}".format(asset_id), user["role"])
            conn.commit(); conn.close()
            # Release lock on successful save (Feature 5)
            release_lock(orig_id)
            log_action("Asset Updated", user["name"],
                       "[{}] {} -> {}".format(user["role"], orig_id, asset_id))
            self.redirect("/inventory/view?id="+urllib.parse.quote(asset_id)); return

        # ── CSV upload parse ──────────────────────────────────────────────────
        if path == "/inventory/upload":
            if user["role"] != "admin":
                self.redirect("/inventory"); return
            ct     = self.headers.get("Content-Type","")
            length = int(self.headers.get("Content-Length",0))
            if "multipart/form-data" not in ct:
                self.send_html(page_upload_form(user,"No file received.","er")); return
            if length > MAX_UPLOAD_MB * 1024 * 1024:
                self.send_html(page_upload_form(
                    user,"File too large (max {}MB).".format(MAX_UPLOAD_MB),"er")); return
            boundary = ct.split("boundary=")[-1].encode()
            body = self.rfile.read(length)
            filedata = None
            for part in body.split(b"--" + boundary):
                if b'filename=' in part and b".csv" in part.lower():
                    idx = part.find(b"\r\n\r\n")
                    if idx >= 0:
                        filedata = part[idx+4:].rstrip(b"\r\n--"); break
            if not filedata or not filedata.strip():
                self.send_html(page_upload_form(user,"No valid CSV file found.","er")); return
            mapping, preview, all_rows, errors, total = process_csv_upload(filedata)
            if total == 0:
                self.send_html(page_upload_form(
                    user,"File is empty or columns could not be mapped.","er")); return
            token = new_token()
            pending_uploads[token] = all_rows
            self.send_html(page_upload_preview(user, token, preview, mapping, errors, total))
            return

        # ── CSV upload confirm ────────────────────────────────────────────────
        if path == "/inventory/upload/confirm":
            if user["role"] != "admin":
                self.redirect("/inventory"); return
            form  = self.read_form()
            token = self.fv(form,"preview_token")
            rows  = pending_uploads.pop(token, None)
            if rows is None:
                self.send_html(page_upload_form(user,"Session expired. Re-upload.","er")); return
            success, skipped, err_rows = insert_csv_rows(rows, user["name"])
            msg  = "Import complete: <b>{}</b> records added, <b>{}</b> skipped.".format(
                success, skipped)
            kind = "ok" if success > 0 else "wa"
            # Store error report for download (Feature 10)
            err_link = ""
            if err_rows:
                err_token = new_token()
                pending_uploads["err_" + err_token] = err_rows
                err_link = (
                    ' <a href="/inventory/upload/errors?t={}" style="color:#1565c0">'
                    '&#8681; Download error report ({} rows)</a>'
                ).format(err_token, len(err_rows))
            self.send_html(page_inventory(user, msg + err_link, kind)); return

        # ── Draft delete (Feature 4) ──────────────────────────────────────────
        if path == "/inventory/drafts/delete":
            form     = self.read_form()
            draft_id = self.fv(form,"draft_id")
            conn = get_db()
            d = conn.execute("SELECT * FROM inventory_drafts WHERE id=?",
                             (draft_id,)).fetchone()
            if d:
                conn.execute("DELETE FROM inventory_drafts WHERE id=?", (draft_id,))
                conn.commit()
                log_action("Draft Deleted", user["name"],
                           "Draft: {}".format(d["draft_name"]), user["role"])
            conn.close()
            self.redirect("/inventory/drafts"); return

        # ── Draft update (save existing draft with new data) ──────────────────
        if path == "/inventory/drafts/update":
            form     = self.read_form()
            draft_id = self.fv(form,"draft_id")
            data     = {f: (parse_date(self.fv(form,f)) if f in DATE_FIELDS
                            else self.fv(form,f))
                        for f in ALL_INV_FIELDS}
            conn = get_db()
            conn.execute(
                "UPDATE inventory_drafts SET data_json=?,updated_by=?,"
                "updated_at=datetime('now','localtime') WHERE id=?",
                (json.dumps(data), user["name"], draft_id))
            conn.commit(); conn.close()
            log_action("Draft Updated", user["name"],
                       "Draft ID: {}".format(draft_id), user["role"])
            self.redirect("/inventory/drafts"); return

        # ── Add ticket ────────────────────────────────────────────────────────
        if path == "/tickets/add":
            form  = self.read_form()
            title = self.fv(form,"title")
            dept  = self.fv(form,"assigned_dept")
            ttype = self.fv(form,"ticket_type") or "General"
            location = self.fv(form,"location")
            if not title or not dept:
                self.send_html(page_tickets(
                    user,"Title and team are required.","er")); return
            tid = next_ticket_id()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            assigned_team = determine_assigned_team(title,
                self.fv(form,"description"), ttype)
            conn = get_db()
            conn.execute(
                "INSERT INTO tickets(ticket_id,title,description,ticket_type,priority,"
                "assigned_dept,assigned_team,raised_by,raised_by_role,status,location,asset_id_ref,"
                "assigned_at,updated_at,"
                "req_ministry,req_department,req_location,req_asset_user,"
                "req_division,req_designation,req_user_email,req_user_phone,req_custodian"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    title,
                    self.fv(form,"description"),
                    ttype,
                    self.fv(form,"priority") or "Normal",
                    dept,
                    assigned_team,
                    user["name"],
                    user["role"],
                    "Assigned",
                    location,
                    self.fv(form,"asset_id_ref") or None,
                    now,
                    now,
                    self.fv(form,"req_ministry"),
                    self.fv(form,"req_department"),
                    self.fv(form,"req_location"),
                    self.fv(form,"req_asset_user"),
                    self.fv(form,"req_division"),
                    self.fv(form,"req_designation"),
                    self.fv(form,"req_user_email"),
                    self.fv(form,"req_user_phone"),
                    self.fv(form,"req_custodian")
                )
            )
            conn.execute(
                "INSERT INTO ticket_history(ticket_id,action,from_team,to_team,remarks,performed_by)"
                " VALUES(?,?,?,?,?,?)",
                (tid, "Created", "", assigned_team, "Auto-routed on creation", user["name"])
            )
            conn.commit(); conn.close()
            log_action("Ticket Raised", user["name"],
                       "{} | {}: {} -> {}".format(user["role"], tid, title, dept))
            self.redirect("/tickets"); return

        # ── Transfer ticket (manual team transfer) ────────────────────────────────
        if path == "/tickets/transfer":
            form      = self.read_form()
            ticket_id = self.fv(form,"ticket_id")
            to_team   = self.fv(form,"to_team")
            remarks   = self.fv(form,"remarks") or ""
            
            # RBAC: Only authorized roles can transfer
            if user["role"] not in ("admin","it_support_desk","it_team","network_team","cybersecurity_team"):
                self.redirect("/tickets"); return
            
            if not ticket_id or not to_team:
                self.redirect("/tickets/view?id=" + urllib.parse.quote(ticket_id or "")); return
            
            conn = get_db()
            ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
            if not ticket:
                conn.close(); self.redirect("/tickets"); return
            
            # RBAC: Verify user can access this ticket
            dept_filter = role_dept_filter(user["role"])
            if not can_view_all_tickets(user["role"]) and ticket["assigned_dept"] != dept_filter:
                conn.close()
                self.send_html(page_tickets(user,"Access denied to this ticket.","er")); return
            
            # Perform transfer
            from_team = ticket.get("assigned_team") or "IT Help Desk"
            
            # Prevent redundant transfer (same team)
            if from_team == to_team:
                conn.close()
                self.send_html(page_ticket_view(user, ticket_id) or 
                    page_tickets(user, "Ticket already assigned to {}.".format(to_team), "wa"))
                return
            
            assigned_dept = assign_dept_for_team(to_team)
            
            # Update ticket with new team
            conn.execute(
                "UPDATE tickets SET assigned_team=?,assigned_dept=?,updated_at=datetime('now','localtime')"
                " WHERE ticket_id=?",
                (to_team, assigned_dept, ticket_id)
            )
            
            # Log transfer in ticket_history
            conn.execute(
                "INSERT INTO ticket_history(ticket_id,action,from_team,to_team,remarks,performed_by)"
                " VALUES(?,?,?,?,?,?)",
                (ticket_id, "Transferred", from_team, to_team, remarks, user["name"])
            )
            
            conn.commit(); conn.close()
            log_action("Ticket Transferred", user["name"],
                       "Ticket {} transferred from {} to {} by {}".format(
                           ticket_id, from_team, to_team, user["name"]),
                       user["role"])
            self.redirect("/tickets/view?id=" + urllib.parse.quote(ticket_id)); return

        # ── Update ticket (with cyber verification + closure validation + auto-transfer) ──
        if path == "/tickets/update":
            form        = self.read_form()
            tid         = self.fv(form,"tid")
            new_status  = self.fv(form,"status")
            notes       = self.fv(form,"resolution_notes")
            new_dept    = self.fv(form,"assigned_dept") or None
            pending_tm  = self.fv(form,"pending_team") or None
            cyber_check = self.fv(form,"cyber_verified")  # "1" if checked

            if not tid or not new_status:
                self.redirect("/tickets"); return

            conn = get_db()
            ticket = conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
            if not ticket:
                conn.close(); self.redirect("/tickets"); return

            # RBAC: verify user can see this ticket
            dept_filter = role_dept_filter(user["role"])
            if not can_view_all_tickets(user["role"]) and ticket["assigned_dept"] != dept_filter:
                conn.close()
                self.send_html(page_tickets(
                    user,"Access denied to this ticket.","er")); return

            # RBAC: verify status transition is allowed
            if new_status not in allowed_statuses(user["role"], ticket["status"]):
                conn.close()
                self.send_html(page_tickets(user,
                    "Your role cannot set status to '{}'.".format(new_status),"er")); return

            # Only Cybersecurity/Admin can close
            if new_status == "Closed" and not can_close(user["role"]):
                conn.close()
                self.send_html(page_tickets(
                    user,"Only the Cybersecurity Team can close tickets.","er")); return

            # Feature 6: Cybersecurity verification checkbox
            if new_status == "Closed" and user["role"] == "cybersecurity_team":
                if cyber_check != "1":
                    conn.close()
                    self.send_html(page_tickets(user,
                        "You must tick the verification checkbox before closing a ticket.","er"))
                    return

            # Feature 7: Ticket closure validation — check inventory completeness
            if new_status == "Closed":
                ok, err_list = check_closure_requirements(ticket, conn)
                if not ok:
                    conn.close()
                    err_msg = ("Ticket cannot be closed. The following issues must be resolved: "
                               + "; ".join(err_list))
                    self.send_html(page_tickets(user, err_msg, "er")); return

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            resolved_at  = now if new_status == "Closed"    else ticket["resolved_at"]
            completed_at = now if new_status == "Completed" else ticket["completed_at"]
            assigned_at  = (now if new_status == "Assigned" and not ticket["assigned_at"]
                            else ticket["assigned_at"])
            update_dept  = (new_dept if can_reassign(user["role"]) and new_dept
                            else ticket["assigned_dept"])
            # Set cyber_verified if checkbox was ticked
            new_cyber = 1 if cyber_check == "1" else ticket["cyber_verified"]

            # Check if ticket type/category changed and auto-reassign if needed
            old_team = ticket.get("assigned_team") or "IT Help Desk"
            new_team = determine_assigned_team(
                ticket["title"],
                ticket["description"],
                ticket["ticket_type"]
            )
            
            # If auto-reassignment would change the team, log it
            auto_transfer_made = False
            if new_team != old_team:
                conn.execute(
                    "INSERT INTO ticket_history(ticket_id,action,from_team,to_team,remarks,performed_by)"
                    " VALUES(?,?,?,?,?,?)",
                    (ticket["ticket_id"], "Transferred", old_team, new_team,
                     "Auto-transferred due to ticket category", "system")
                )
                auto_transfer_made = True
            else:
                new_team = old_team

            conn.execute(
                "UPDATE tickets SET status=?,resolution_notes=?,assigned_dept=?,"
                "assigned_team=?,pending_team=?,assigned_at=?,completed_at=?,resolved_at=?,"
                "updated_at=?,cyber_verified=? WHERE id=?",
                (new_status, notes, update_dept, new_team, pending_tm,
                 assigned_at, completed_at, resolved_at, now, new_cyber, tid))
            conn.commit(); conn.close()

            detail = "{} | {} | {} -> {}".format(
                user["role"], ticket["ticket_id"], ticket["status"], new_status)
            if update_dept != ticket["assigned_dept"]:
                detail += " (reassigned to {})".format(update_dept)
            if auto_transfer_made:
                detail += " | auto-transferred: {} → {}".format(old_team, new_team)
            log_action("Ticket Updated", user["name"], detail, user["role"])
            self.redirect("/tickets"); return

        # ── Add user ──────────────────────────────────────────────────────────
        if path == "/users/add":
            if not can_manage_users(user["role"]):
                self.redirect("/dashboard"); return
            form  = self.read_form()
            name  = self.fv(form,"name")
            email = self.fv(form,"email")
            pw    = self.fv(form,"password")
            role  = self.fv(form,"role") or "it_team"
            if not name or not email or not pw:
                self.send_html(page_users(
                    user,"Name, email, and password are required.","er")); return
            if len(pw) < MIN_PASSWORD_LEN:
                self.send_html(page_users(
                    user,"Password must be at least {} characters.".format(
                        MIN_PASSWORD_LEN),"er")); return
            if role not in ROLES:
                self.send_html(page_users(user,"Invalid role.","er")); return
            try:
                conn = get_db()
                conn.execute("INSERT INTO users(name,email,password,role) VALUES(?,?,?,?)",
                             (name, email, hash_pw(pw), role))
                conn.commit(); conn.close()
                log_action("User Added", user["name"],
                           "{} ({}) as {}".format(name, email, role_display(role)),
                           user["role"])
                self.redirect("/users"); return
            except sqlite3.IntegrityError:
                self.send_html(page_users(user,"Email already registered.","er")); return

        # ── Edit user ──────────────────────────────────────────────────────────
        if path == "/users/edit":
            if not can_manage_users(user["role"]):
                self.redirect("/dashboard"); return
            form      = self.read_form()
            uid       = self.fv(form,"uid")
            new_role  = self.fv(form,"role") or ""
            password  = self.fv(form,"password")

            if not uid:
                self.redirect("/users"); return
            if new_role not in ROLES:
                conn = get_db()
                edit_user = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
                conn.close()
                self.send_html(page_user_edit(user, edit_user, "Invalid role.", "er")); return

            conn = get_db()
            existing = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not existing:
                conn.close()
                self.send_html(page_users(user,"User not found.","er")); return

            updates = ["role=?"]
            params  = [new_role]
            detail_parts = []
            if existing["role"] != new_role:
                detail_parts.append("role: {} -> {}".format(existing["role"], new_role))

            if password:
                if len(password) < MIN_PASSWORD_LEN:
                    conn.close()
                    self.send_html(page_user_edit(user, existing,
                        "Password must be at least {} characters.".format(MIN_PASSWORD_LEN), "er")); return
                updates.append("password=?")
                params.append(hash_pw(password))
                detail_parts.append("password changed")

            params.append(uid)
            conn.execute("UPDATE users SET {} WHERE id=?".format(
                         ",".join(updates)), params)
            conn.commit(); conn.close()

            if not detail_parts:
                detail_parts.append("no changes made")
            log_action("User Updated", user["name"],
                       "{} | {}".format(existing["email"], "; ".join(detail_parts)),
                       user["role"])
            self.redirect("/users"); return

        # ── Activate / Deactivate user ────────────────────────────────────────
        if path in ("/users/activate","/users/deactivate"):
            if not can_manage_users(user["role"]):
                self.redirect("/dashboard"); return
            form       = self.read_form()
            uid        = self.fv(form,"uid")
            new_active = 1 if path == "/users/activate" else 0
            conn = get_db()
            conn.execute("UPDATE users SET active=? WHERE id=?", (new_active, uid))
            conn.commit(); conn.close()
            log_action("User {}".format("Activated" if new_active else "Deactivated"),
                       user["name"], "UID {}".format(uid), user["role"])
            self.redirect("/users"); return

        # ── Feature 3: Dropdown request (any user) ────────────────────────────
        if path == "/dropdowns/request":
            form       = self.read_form()
            field_name = self.fv(form,"field_name")
            value      = self.fv(form,"value").strip()
            if not field_name or not value or field_name not in DYNAMIC_DROPDOWN_FIELDS:
                self.send_html(page_dropdown_request(
                    user, field=field_name,
                    flash="Please select a valid field and enter a value.",
                    fk="er")); return
            try:
                conn = get_db()
                conn.execute(
                    "INSERT INTO dropdown_values(field_name,value,status,requested_by,requested_role)"
                    " VALUES(?,?,'Pending',?,?)",
                    (field_name, value, user["name"], user["role"]))
                conn.commit(); conn.close()
                log_action("Dropdown Requested", user["name"],
                           "Field: {} | Value: {}".format(field_name, value), user["role"])
                self.send_html(page_dropdown_request(
                    user, flash="Request submitted for Admin approval.", fk="ok")); return
            except sqlite3.IntegrityError:
                self.send_html(page_dropdown_request(
                    user, field=field_name,
                    flash="That value already exists for this field.", fk="er")); return

        # ── Feature 3: Dropdown admin add (direct approve) ────────────────────
        if path == "/dropdowns/add":
            if user["role"] != "admin":
                self.redirect("/dashboard"); return
            form       = self.read_form()
            field_name = self.fv(form,"field_name")
            value      = self.fv(form,"value").strip()
            if not field_name or not value:
                pg = page_dropdowns(user,"Field and value are required.","er")
                self.send_html(pg or ""); return
            try:
                conn = get_db()
                conn.execute(
                    "INSERT INTO dropdown_values(field_name,value,status,"
                    "requested_by,approved_by) VALUES(?,?,'Approved',?,?)",
                    (field_name, value, user["name"], user["name"]))
                conn.commit(); conn.close()
                log_action("Dropdown Added", user["name"],
                           "Field: {} | Value: {}".format(field_name, value), user["role"])
            except sqlite3.IntegrityError: pass
            pg = page_dropdowns(user,"Value added successfully.","ok")
            self.send_html(pg or ""); return

        # ── Feature 3: Dropdown approve ───────────────────────────────────────
        if path == "/dropdowns/approve":
            if user["role"] != "admin":
                self.redirect("/dashboard"); return
            form = self.read_form()
            did  = self.fv(form,"id")
            conn = get_db()
            row  = conn.execute("SELECT * FROM dropdown_values WHERE id=?", (did,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE dropdown_values SET status='Approved',approved_by=?,"
                    "updated_at=datetime('now','localtime') WHERE id=?",
                    (user["name"], did))
                conn.commit()
                log_action("Dropdown Approved", user["name"],
                           "Field: {} | Value: {} | Requested by: {}".format(
                               row["field_name"], row["value"], row["requested_by"]),
                           user["role"])
            conn.close()
            pg = page_dropdowns(user,"Value approved.","ok")
            self.send_html(pg or ""); return

        # ── Feature 3: Dropdown reject ────────────────────────────────────────
        if path == "/dropdowns/reject":
            if user["role"] != "admin":
                self.redirect("/dashboard"); return
            form = self.read_form()
            did  = self.fv(form,"id")
            conn = get_db()
            row  = conn.execute("SELECT * FROM dropdown_values WHERE id=?", (did,)).fetchone()
            if row:
                conn.execute("DELETE FROM dropdown_values WHERE id=?", (did,))
                conn.commit()
                log_action("Dropdown Rejected", user["name"],
                           "Field: {} | Value: {} | Requested by: {}".format(
                               row["field_name"], row["value"], row["requested_by"] or "-"),
                           user["role"])
            conn.close()
            pg = page_dropdowns(user,"Value removed/rejected.","ok")
            self.send_html(pg or ""); return

        self.redirect("/dashboard")

# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    init_db()
    schedule_backup()

    print("=" * 64)
    print("  OFFICE MANAGEMENT SYSTEM  v4")
    print("=" * 64)
    print("  Local:   http://localhost:{}".format(PORT))
    print("  Network: http://<server-IP>:{}".format(PORT))
    print()
    print("  Admin login:")
    print("    Email:    admin@office.local")
    print("    Password: Admin@1234")
    print()
    print("  New in v4:")
    print("    1. Change Password (icon in navbar)")
    print("    2. Ticket History (click any Ticket ID)")
    print("    3. Dropdown Approval System (Admin > Dropdowns)")
    print("    4. Draft System (Inventory > Drafts)")
    print("    5. Inventory Lock ({}-min timeout)".format(LOCK_TIMEOUT_MINUTES))
    print("    6. Cybersecurity Verification Checkbox")
    print("    7. Ticket Closure Validation")
    print("    8. Print / Export Single Asset")
    print("    9. Expiry Alerts on Dashboard ({}-day window)".format(EXPIRY_ALERT_DAYS))
    print("   10. CSV Error Report Download")
    print()
    print("  Press Ctrl+C to stop.")
    print("=" * 64)

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("", PORT), Handler) as httpd:
        try:    httpd.serve_forever()
        except KeyboardInterrupt: print("\nServer stopped.")
