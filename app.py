from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, g, jsonify, send_file)
import sqlite3, os, datetime, io, shutil
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from functools import wraps
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

app = Flask(__name__)
app.secret_key = os.urandom(24)

ORIGINAL_DB = os.path.join(os.path.dirname(__file__), "database.db")
if os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'):
    DATABASE = "/tmp/database.db"
    if not os.path.exists(DATABASE):
        try:
            if os.path.exists(ORIGINAL_DB):
                shutil.copy2(ORIGINAL_DB, DATABASE)
        except Exception:
            pass
else:
    DATABASE = ORIGINAL_DB
if os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'):
    UPLOAD_FOLDER = "/tmp/uploads"
else:
    UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "static", "uploads")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ─── DB helpers ───────────────────────────────────────────────────────────────
def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
    return db

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()

def init_db():
    schema = """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('admin','technician','student')),
        email TEXT,
        full_name TEXT,
        phone TEXT,
        department TEXT,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS complaints (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        student_id INTEGER NOT NULL,
        technician_id INTEGER,
        category TEXT NOT NULL,
        location TEXT,
        description TEXT,
        priority TEXT DEFAULT 'Medium' CHECK(priority IN ('Low','Medium','High','Critical')),
        status TEXT DEFAULT 'Pending',
        attachment TEXT,
        sla_hours INTEGER DEFAULT 48,
        resolved_at DATETIME,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(student_id) REFERENCES users(id),
        FOREIGN KEY(technician_id) REFERENCES users(id)
    );
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        message TEXT NOT NULL,
        type TEXT DEFAULT 'info',
        confirmed INTEGER DEFAULT 0,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(user_id) REFERENCES users(id)
    );
    CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        complaint_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        message TEXT NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(complaint_id) REFERENCES complaints(id),
        FOREIGN KEY(user_id) REFERENCES users(id)
    );
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        action TEXT NOT NULL,
        target_type TEXT,
        target_id INTEGER,
        details TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    );
    """
    db = get_db()
    db.executescript(schema)
    db.commit()
    # Automatically migrate database to support feedback and ratings
    cursor = db.cursor()
    cursor.execute("PRAGMA table_info(complaints)")
    columns = [row[1] for row in cursor.fetchall()]
    if 'rating' not in columns:
        db.execute("ALTER TABLE complaints ADD COLUMN rating INTEGER CHECK(rating BETWEEN 1 AND 5)")
    if 'feedback' not in columns:
        db.execute("ALTER TABLE complaints ADD COLUMN feedback TEXT")
    db.commit()
    seed_users()

def seed_users():
    db = get_db()
    if db.execute("SELECT COUNT(*) as c FROM users").fetchone()["c"] == 0:
        users = [
            ('admin',   generate_password_hash('admin123'),  'admin',      'admin@college.edu',   'Admin User',    '', 'Administration'),
            ('tech1',   generate_password_hash('tech123'),   'technician', 'tech1@college.edu',   'Tech One',      '', 'IT'),
            ('tech2',   generate_password_hash('tech123'),   'technician', 'tech2@college.edu',   'Tech Two',      '', 'Maintenance'),
            ('student', generate_password_hash('demo123'),   'student',    'student@college.edu', 'Demo Student',  '', 'Computer Science'),
        ]
        db.executemany(
            "INSERT INTO users (username,password_hash,role,email,full_name,phone,department) VALUES (?,?,?,?,?,?,?)",
            users)
        db.commit()

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.',1)[1].lower() in ALLOWED_EXTENSIONS

def process_complaint_sla(c):
    c_dict = dict(c)
    created_str = c_dict['created_at']
    try:
        created_time = datetime.datetime.strptime(created_str, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        try:
            created_time = datetime.datetime.strptime(created_str, '%Y-%m-%d %H:%M:%S.%f')
        except ValueError:
            c_dict['sla_status'] = 'normal'
            c_dict['sla_display'] = 'N/A'
            return c_dict
            
    sla_hours = c_dict.get('sla_hours', 48) or 48
    sla_limit = created_time + datetime.timedelta(hours=sla_hours)
    
    if c_dict['status'] in ('Solved', 'Resolved') and c_dict.get('resolved_at'):
        try:
            resolved_time = datetime.datetime.strptime(c_dict['resolved_at'], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            try:
                resolved_time = datetime.datetime.strptime(c_dict['resolved_at'], '%Y-%m-%d %H:%M:%S.%f')
            except ValueError:
                resolved_time = datetime.datetime.now()
        
        if resolved_time <= sla_limit:
            c_dict['sla_status'] = 'resolved_within'
            c_dict['sla_display'] = 'Met SLA'
        else:
            diff = resolved_time - sla_limit
            hours = int(diff.total_seconds() // 3600)
            c_dict['sla_status'] = 'resolved_breached'
            c_dict['sla_display'] = f'Breached by {hours}h'
    else:
        now = datetime.datetime.now()
        if now <= sla_limit:
            diff = sla_limit - now
            hours = int(diff.total_seconds() // 3600)
            mins = int((diff.total_seconds() % 3600) // 60)
            c_dict['sla_status'] = 'active'
            c_dict['sla_display'] = f'{hours}h {mins}m left'
        else:
            diff = now - sla_limit
            hours = int(diff.total_seconds() // 3600)
            c_dict['sla_status'] = 'breached'
            c_dict['sla_display'] = f'Breached by {hours}h'
    return c_dict

def log_audit(action, target_type=None, target_id=None, details=None):
    db = get_db()
    uid = session.get('user')
    db.execute("INSERT INTO audit_log (user_id,action,target_type,target_id,details) VALUES (?,?,?,?,?)",
               (uid, action, target_type, target_id, details))
    db.commit()

# ─── Auth decorator ───────────────────────────────────────────────────────────
def login_required(role=None):
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if 'user' not in session:
                return redirect(url_for('login'))
            if role and session.get('role') != role:
                flash("Unauthorized access", "danger")
                return redirect(url_for('login'))
            return f(*args, **kwargs)
        return wrapped
    return decorator

# ─── Routes: Auth ─────────────────────────────────────────────────────────────
@app.route('/')
def index():
    return redirect(url_for('login'))

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password'].strip()
        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE username=? AND is_active=1", (username,)).fetchone()
        if user and check_password_hash(user['password_hash'], password):
            session.update({'user': user['id'], 'username': user['username'],
                            'role': user['role'], 'full_name': user['full_name'] or user['username']})
            log_audit("LOGIN")
            role_map = {'admin':'admin_dashboard','technician':'technician_dashboard','student':'student_dashboard'}
            return redirect(url_for(role_map[user['role']]))
        flash("Invalid credentials", "danger")
    return render_template('login.html')

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        regno    = request.form['regno'].strip()
        password = request.form['password'].strip()
        email    = request.form.get('email','').strip()
        fullname = request.form.get('fullname','').strip()
        dept     = request.form.get('department','').strip()
        db = get_db()
        if db.execute("SELECT id FROM users WHERE username=?", (regno,)).fetchone():
            flash("Registration number already exists.", "warning")
            return redirect(url_for('register'))
        db.execute(
            "INSERT INTO users (username,password_hash,role,email,full_name,department) VALUES (?,?,?,?,?,?)",
            (regno, generate_password_hash(password), 'student', email, fullname, dept))
        db.commit()
        flash("Registered successfully. Please login.", "success")
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/logout')
def logout():
    log_audit("LOGOUT")
    session.clear()
    flash("Logged out", "info")
    return redirect(url_for('login'))

# ─── Student ──────────────────────────────────────────────────────────────────
@app.route('/student/dashboard')
@login_required(role='student')
def student_dashboard():
    db = get_db()
    uid = session['user']
    status_filter = request.args.get('status','')
    q = request.args.get('q','')
    query = """SELECT c.*,u.username as student_username,t.username as technician_username
               FROM complaints c
               LEFT JOIN users u ON u.id=c.student_id
               LEFT JOIN users t ON t.id=c.technician_id
               WHERE c.student_id=?"""
    params = [uid]
    if status_filter:
        query += " AND c.status=?"; params.append(status_filter)
    if q:
        query += " AND (c.category LIKE ? OR c.description LIKE ? OR c.location LIKE ?)"
        params += [f'%{q}%', f'%{q}%', f'%{q}%']
    query += " ORDER BY c.created_at DESC"
    complaints_raw  = db.execute(query, params).fetchall()
    complaints = [process_complaint_sla(c) for c in complaints_raw]
    notifications = db.execute(
        "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC", (uid,)).fetchall()
    stats = {
        'total':    db.execute("SELECT COUNT(*) as c FROM complaints WHERE student_id=?", (uid,)).fetchone()['c'],
        'pending':  db.execute("SELECT COUNT(*) as c FROM complaints WHERE student_id=? AND status='Pending'", (uid,)).fetchone()['c'],
        'progress': db.execute("SELECT COUNT(*) as c FROM complaints WHERE student_id=? AND status='In Progress'", (uid,)).fetchone()['c'],
        'resolved': db.execute("SELECT COUNT(*) as c FROM complaints WHERE student_id=? AND status IN ('Solved','Resolved')", (uid,)).fetchone()['c'],
    }
    user_info = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return render_template('student_dashboard.html',
                           complaints=complaints, notifications=notifications,
                           stats=stats, status_filter=status_filter, q=q, user_info=user_info)

@app.route('/submit_complaint', methods=['POST'])
@login_required(role='student')
def submit_complaint():
    category    = request.form['category']
    location    = request.form['location']
    description = request.form['description']
    priority    = request.form.get('priority','Medium')
    sla_map     = {'Low':72,'Medium':48,'High':24,'Critical':4}
    sla_hours   = sla_map.get(priority, 48)
    attachment  = None
    if 'attachment' in request.files:
        f = request.files['attachment']
        if f and f.filename and allowed_file(f.filename):
            fname = secure_filename(f.filename)
            fname = f"{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}_{fname}"
            f.save(os.path.join(UPLOAD_FOLDER, fname))
            attachment = fname
    db = get_db()
    db.execute(
        "INSERT INTO complaints (student_id,category,location,description,priority,status,attachment,sla_hours) VALUES (?,?,?,?,?,?,?,?)",
        (session['user'], category, location, description, priority, 'Pending', attachment, sla_hours))
    db.commit()
    cid = db.execute("SELECT last_insert_rowid() as id").fetchone()['id']
    log_audit("SUBMIT_COMPLAINT", "complaint", cid, f"Category:{category} Priority:{priority}")
    flash("Complaint submitted successfully!", "success")
    return redirect(url_for('student_dashboard'))

@app.route('/confirm_notification/<int:noti_id>', methods=['POST'])
@login_required(role='student')
def confirm_notification(noti_id):
    db = get_db()
    db.execute("UPDATE notifications SET confirmed=1 WHERE id=? AND user_id=?", (noti_id, session['user']))
    db.commit()
    flash("Notification confirmed.", "success")
    return redirect(url_for('student_dashboard'))

# ─── Admin ────────────────────────────────────────────────────────────────────
@app.route('/admin/dashboard')
@login_required(role='admin')
def admin_dashboard():
    db = get_db()
    uid = session['user']
    status_filter   = request.args.get('status','')
    priority_filter = request.args.get('priority','')
    q = request.args.get('q','')
    query = """SELECT c.*,u.username as student_username,t.username as technician_username
               FROM complaints c
               LEFT JOIN users u ON u.id=c.student_id
               LEFT JOIN users t ON t.id=c.technician_id WHERE 1=1"""
    params = []
    if status_filter:
        query += " AND c.status=?"; params.append(status_filter)
    if priority_filter:
        query += " AND c.priority=?"; params.append(priority_filter)
    if q:
        query += " AND (c.category LIKE ? OR u.username LIKE ? OR c.location LIKE ?)"
        params += [f'%{q}%', f'%{q}%', f'%{q}%']
    query += " ORDER BY CASE c.priority WHEN 'Critical' THEN 1 WHEN 'High' THEN 2 WHEN 'Medium' THEN 3 ELSE 4 END, c.created_at DESC"
    complaints_raw = db.execute(query, params).fetchall()
    complaints = [process_complaint_sla(c) for c in complaints_raw]
    
    # Query technicians with active load count and average rating
    techs = db.execute("""
        SELECT u.id, u.username, u.full_name,
               (SELECT COUNT(*) FROM complaints c WHERE c.technician_id=u.id AND c.status IN ('Pending', 'In Progress')) as active_load,
               (SELECT AVG(c.rating) FROM complaints c WHERE c.technician_id=u.id AND c.rating IS NOT NULL) as avg_rating
        FROM users u
        WHERE u.role='technician' AND u.is_active=1
    """).fetchall()
    
    stats = {
        'total':     db.execute("SELECT COUNT(*) as c FROM complaints").fetchone()['c'],
        'pending':   db.execute("SELECT COUNT(*) as c FROM complaints WHERE status='Pending'").fetchone()['c'],
        'progress':  db.execute("SELECT COUNT(*) as c FROM complaints WHERE status='In Progress'").fetchone()['c'],
        'resolved':  db.execute("SELECT COUNT(*) as c FROM complaints WHERE status IN ('Solved','Resolved')").fetchone()['c'],
        'critical':  db.execute("SELECT COUNT(*) as c FROM complaints WHERE priority='Critical' AND status='Pending'").fetchone()['c'],
    }
    # chart data
    by_category = db.execute("SELECT category, COUNT(*) as cnt FROM complaints GROUP BY category").fetchall()
    by_status   = db.execute("SELECT status,   COUNT(*) as cnt FROM complaints GROUP BY status").fetchall()
    by_priority = db.execute("SELECT priority, COUNT(*) as cnt FROM complaints GROUP BY priority").fetchall()
    monthly     = db.execute("""SELECT strftime('%Y-%m',created_at) as month, COUNT(*) as cnt
                                FROM complaints GROUP BY month ORDER BY month DESC LIMIT 6""").fetchall()
    audit_logs  = db.execute("""SELECT al.*,u.username FROM audit_log al
                                LEFT JOIN users u ON u.id=al.user_id
                                ORDER BY al.created_at DESC LIMIT 50""").fetchall()
    all_users   = db.execute("SELECT * FROM users ORDER BY role,username").fetchall()
    user_info   = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    
    # Query technician performance workload, ratings, SLA met rate
    tech_performance = db.execute("""
        SELECT u.id, u.username, u.full_name,
               COUNT(c.id) as total_assigned,
               SUM(CASE WHEN c.status IN ('Pending', 'In Progress') THEN 1 ELSE 0 END) as active_count,
               SUM(CASE WHEN c.status IN ('Solved', 'Resolved') THEN 1 ELSE 0 END) as resolved_count,
               AVG(c.rating) as avg_rating,
               SUM(CASE WHEN c.status IN ('Solved', 'Resolved') AND datetime(c.resolved_at) <= datetime(c.created_at, '+' || c.sla_hours || ' hours') THEN 1 ELSE 0 END) as met_sla_count
        FROM users u
        LEFT JOIN complaints c ON c.technician_id = u.id
        WHERE u.role = 'technician' AND u.is_active = 1
        GROUP BY u.id
    """).fetchall()

    return render_template('admin_dashboard.html',
        complaints=complaints, techs=techs, stats=stats,
        by_category=list(by_category), by_status=list(by_status),
        by_priority=list(by_priority), monthly=list(monthly),
        audit_logs=audit_logs, all_users=all_users,
        status_filter=status_filter, priority_filter=priority_filter, q=q,
        user_info=user_info, tech_performance=list(tech_performance))

@app.route('/assign_technician', methods=['POST'])
@login_required(role='admin')
def assign_technician():
    cid  = request.form['complaint_id']
    tid  = request.form['technician_id']
    db = get_db()
    db.execute("UPDATE complaints SET technician_id=? WHERE id=?", (tid, cid))
    # notify technician
    tech = db.execute("SELECT username FROM users WHERE id=?", (tid,)).fetchone()
    db.execute("INSERT INTO notifications (user_id,message,type) VALUES (?,?,?)",
               (tid, f"Complaint #{cid} has been assigned to you.", "warning"))
    db.commit()
    log_audit("ASSIGN_TECHNICIAN","complaint",cid,f"tech_id:{tid}")
    flash("Technician assigned!", "success")
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/add_user', methods=['POST'])
@login_required(role='admin')
def add_user():
    uname = request.form['username'].strip()
    pwd   = request.form['password'].strip()
    role  = request.form['role']
    email = request.form.get('email','').strip()
    fname = request.form.get('full_name','').strip()
    dept  = request.form.get('department','').strip()
    db = get_db()
    if db.execute("SELECT id FROM users WHERE username=?", (uname,)).fetchone():
        flash("Username already exists.", "warning")
        return redirect(url_for('admin_dashboard'))
    db.execute("INSERT INTO users (username,password_hash,role,email,full_name,department) VALUES (?,?,?,?,?,?)",
               (uname, generate_password_hash(pwd), role, email, fname, dept))
    db.commit()
    log_audit("ADD_USER","user",None,f"username:{uname} role:{role}")
    flash(f"User '{uname}' created!", "success")
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/toggle_user/<int:uid>', methods=['POST'])
@login_required(role='admin')
def toggle_user(uid):
    db = get_db()
    user = db.execute("SELECT is_active,username FROM users WHERE id=?", (uid,)).fetchone()
    if user:
        new_state = 0 if user['is_active'] else 1
        db.execute("UPDATE users SET is_active=? WHERE id=?", (new_state, uid))
        db.commit()
        log_audit("TOGGLE_USER","user",uid,f"active:{new_state}")
        flash(f"User '{user['username']}' {'activated' if new_state else 'deactivated'}.", "success")
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/export_pdf')
@login_required(role='admin')
def export_pdf():
    db = get_db()
    complaints = db.execute("""SELECT c.id,c.category,c.location,c.priority,c.status,
                                      c.created_at,u.username as student,t.username as tech
                               FROM complaints c
                               LEFT JOIN users u ON u.id=c.student_id
                               LEFT JOIN users t ON t.id=c.technician_id
                               ORDER BY c.created_at DESC""").fetchall()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    styles = getSampleStyleSheet()
    elems  = []
    elems.append(Paragraph("Student Complaint System – Full Report", styles['Title']))
    elems.append(Paragraph(f"Generated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}", styles['Normal']))
    elems.append(Spacer(1,12))
    data = [["#","Category","Location","Priority","Status","Student","Technician","Date"]]
    for c in complaints:
        data.append([c['id'],c['category'],c['location'] or '',c['priority'],
                     c['status'], c['student'],c['tech'] or 'N/A',
                     str(c['created_at'])[:10]])
    t = Table(data, repeatRows=1)
    t.setStyle(TableStyle([
        ('BACKGROUND',(0,0),(-1,0), colors.HexColor('#1e293b')),
        ('TEXTCOLOR',(0,0),(-1,0), colors.white),
        ('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),
        ('FONTSIZE',(0,0),(-1,0),9),
        ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white, colors.HexColor('#f1f5f9')]),
        ('GRID',(0,0),(-1,-1),0.5,colors.grey),
        ('FONTSIZE',(0,1),(-1,-1),8),
    ]))
    elems.append(t)
    doc.build(elems)
    buf.seek(0)
    log_audit("EXPORT_PDF")
    return send_file(buf, as_attachment=True,
                     download_name=f"complaints_report_{datetime.date.today()}.pdf",
                     mimetype='application/pdf')

# ─── Technician ───────────────────────────────────────────────────────────────
@app.route('/technician/dashboard')
@login_required(role='technician')
def technician_dashboard():
    db  = get_db()
    tid = session['user']
    status_filter = request.args.get('status','')
    q = request.args.get('q','')
    query = """SELECT c.*,u.username as student_username
               FROM complaints c
               LEFT JOIN users u ON u.id=c.student_id
               WHERE c.technician_id=?"""
    params = [tid]
    if status_filter:
        query += " AND c.status=?"; params.append(status_filter)
    if q:
        query += " AND (c.category LIKE ? OR c.description LIKE ?)"
        params += [f'%{q}%', f'%{q}%']
    query += " ORDER BY CASE c.priority WHEN 'Critical' THEN 1 WHEN 'High' THEN 2 WHEN 'Medium' THEN 3 ELSE 4 END, c.created_at DESC"
    complaints_raw = db.execute(query, params).fetchall()
    complaints = [process_complaint_sla(c) for c in complaints_raw]
    stats = {
        'total':    len(complaints),
        'pending':  sum(1 for c in complaints if c['status']=='Pending'),
        'progress': sum(1 for c in complaints if c['status']=='In Progress'),
        'resolved': sum(1 for c in complaints if c['status'] in ('Solved','Resolved')),
    }
    user_info = db.execute("SELECT * FROM users WHERE id=?", (tid,)).fetchone()
    return render_template('technician_dashboard.html',
                           complaints=complaints, stats=stats,
                           status_filter=status_filter, q=q, user_info=user_info)

@app.route('/update_status', methods=['POST'])
@login_required(role='technician')
def update_status():
    cid    = request.form['complaint_id']
    status = request.form['status']
    db = get_db()
    resolved_at = None
    if status in ('Solved','Resolved'):
        resolved_at = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        db.execute("UPDATE complaints SET status=?,resolved_at=? WHERE id=?", (status,resolved_at,cid))
        row = db.execute("SELECT student_id FROM complaints WHERE id=?", (cid,)).fetchone()
        if row:
            db.execute("INSERT INTO notifications (user_id,message,type) VALUES (?,?,?)",
                       (row['student_id'],
                        f"✅ Your complaint #{cid} has been marked as '{status}'. Please confirm.",
                        "success"))
    else:
        db.execute("UPDATE complaints SET status=? WHERE id=?", (status,cid))
    db.commit()
    log_audit("UPDATE_STATUS","complaint",cid,f"status:{status}")
    flash("Status updated!", "success")
    return redirect(url_for('technician_dashboard'))

# ─── Comments (shared) ────────────────────────────────────────────────────────
@app.route('/complaint/<int:cid>/comments', methods=['GET'])
@login_required()
def get_comments(cid):
    db = get_db()
    rows = db.execute("""SELECT cm.*,u.username,u.role FROM comments cm
                         JOIN users u ON u.id=cm.user_id
                         WHERE cm.complaint_id=? ORDER BY cm.created_at ASC""", (cid,)).fetchall()
    return jsonify([dict(r) for r in rows])

@app.route('/complaint/<int:cid>/comment', methods=['POST'])
@login_required()
def add_comment(cid):
    msg = request.json.get('message','').strip()
    if not msg:
        return jsonify({'error':'Empty message'}), 400
    db = get_db()
    db.execute("INSERT INTO comments (complaint_id,user_id,message) VALUES (?,?,?)",
               (cid, session['user'], msg))
    db.commit()
    return jsonify({'ok': True})

# ─── Complaint detail API ─────────────────────────────────────────────────────
@app.route('/complaint/<int:cid>')
@login_required()
def complaint_detail(cid):
    db = get_db()
    c = db.execute("""SELECT c.*,u.username as student_username,t.username as technician_username
                      FROM complaints c
                      LEFT JOIN users u ON u.id=c.student_id
                      LEFT JOIN users t ON t.id=c.technician_id
                      WHERE c.id=?""", (cid,)).fetchone()
    if not c:
        return jsonify({'error':'Not found'}), 404
    return jsonify(process_complaint_sla(c))

# ─── Notifications API ────────────────────────────────────────────────────────
@app.route('/api/notifications')
@login_required()
def api_notifications():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM notifications WHERE user_id=? AND confirmed=0 ORDER BY created_at DESC",
        (session['user'],)).fetchall()
    return jsonify([dict(r) for r in rows])

# ─── Analytics API ────────────────────────────────────────────────────────────
@app.route('/api/analytics')
@login_required(role='admin')
def api_analytics():
    db = get_db()
    return jsonify({
        'by_category': [dict(r) for r in db.execute("SELECT category,COUNT(*) as cnt FROM complaints GROUP BY category").fetchall()],
        'by_status':   [dict(r) for r in db.execute("SELECT status,COUNT(*) as cnt FROM complaints GROUP BY status").fetchall()],
        'by_priority': [dict(r) for r in db.execute("SELECT priority,COUNT(*) as cnt FROM complaints GROUP BY priority").fetchall()],
        'monthly':     [dict(r) for r in db.execute("SELECT strftime('%Y-%m',created_at) as month,COUNT(*) as cnt FROM complaints GROUP BY month ORDER BY month DESC LIMIT 6").fetchall()],
    })

# ─── Feedback & Resolution routes ─────────────────────────────────────────────
@app.route('/complaint/<int:cid>/resolve', methods=['POST'])
@login_required(role='student')
def resolve_complaint(cid):
    rating = request.json.get('rating')
    feedback = request.json.get('feedback', '').strip()
    if not rating or not (1 <= int(rating) <= 5):
        return jsonify({'error': 'Invalid rating. Must be between 1 and 5.'}), 400
    
    db = get_db()
    complaint = db.execute("SELECT student_id, technician_id FROM complaints WHERE id=?", (cid,)).fetchone()
    if not complaint or complaint['student_id'] != session['user']:
        return jsonify({'error': 'Unauthorized or not found.'}), 403
        
    db.execute("""
        UPDATE complaints 
        SET status='Resolved', rating=?, feedback=?, resolved_at=COALESCE(resolved_at, CURRENT_TIMESTAMP)
        WHERE id=?
    """, (rating, feedback, cid))
    
    if complaint['technician_id']:
        db.execute("INSERT INTO notifications (user_id,message,type) VALUES (?,?,?)",
                   (complaint['technician_id'], f"⭐️ Student rated complaint #{cid} with {rating} stars.", "info"))
    
    db.execute("UPDATE notifications SET confirmed=1 WHERE user_id=? AND message LIKE ?", (session['user'], f"%#{cid}%"))
    db.commit()
    log_audit("RESOLVE_COMPLAINT", "complaint", cid, f"Rating:{rating} Feedback:{feedback[:30]}")
    return jsonify({'ok': True})

@app.route('/complaint/<int:cid>/reopen', methods=['POST'])
@login_required(role='student')
def reopen_complaint(cid):
    reason = request.json.get('reason', '').strip()
    if not reason:
        return jsonify({'error': 'Reason is required to reopen.'}), 400
        
    db = get_db()
    complaint = db.execute("SELECT student_id, technician_id FROM complaints WHERE id=?", (cid,)).fetchone()
    if not complaint or complaint['student_id'] != session['user']:
        return jsonify({'error': 'Unauthorized or not found.'}), 403
        
    new_status = 'In Progress' if complaint['technician_id'] else 'Pending'
    db.execute("""
        UPDATE complaints 
        SET status=?, resolved_at=NULL, rating=NULL, feedback=NULL
        WHERE id=?
    """, (new_status, cid))
    
    db.execute("""
        INSERT INTO comments (complaint_id, user_id, message)
        VALUES (?, ?, ?)
    """, (cid, session['user'], f"🔄 [Complaint Reopened] Reason: {reason}"))
    
    if complaint['technician_id']:
        db.execute("INSERT INTO notifications (user_id,message,type) VALUES (?,?,?)",
                   (complaint['technician_id'], f"⚠️ Complaint #{cid} has been reopened by the student.", "danger"))
                   
    db.execute("UPDATE notifications SET confirmed=1 WHERE user_id=? AND message LIKE ?", (session['user'], f"%#{cid}%"))
    db.commit()
    log_audit("REOPEN_COMPLAINT", "complaint", cid, f"Reason: {reason[:30]}")
    return jsonify({'ok': True})

@app.route('/api/profile/update', methods=['POST'])
@login_required()
def profile_update():
    data = request.json
    fullname = data.get('full_name', '').strip()
    email = data.get('email', '').strip()
    phone = data.get('phone', '').strip()
    department = data.get('department', '').strip()
    curr_pwd = data.get('current_password', '').strip()
    new_pwd = data.get('new_password', '').strip()
    
    db = get_db()
    uid = session['user']
    user = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    
    if new_pwd:
        if not curr_pwd or not check_password_hash(user['password_hash'], curr_pwd):
            return jsonify({'error': 'Incorrect current password.'}), 400
        pwd_hash = generate_password_hash(new_pwd)
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (pwd_hash, uid))
        
    db.execute("""
        UPDATE users 
        SET full_name=?, email=?, phone=?, department=?
        WHERE id=?
    """, (fullname, email, phone, department, uid))
    db.commit()
    
    session['full_name'] = fullname or user['username']
    log_audit("UPDATE_PROFILE")
    return jsonify({'ok': True})

# ─── Run ──────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    with app.app_context():
        init_db()
    app.run(host='0.0.0.0', port=5000, debug=True)
