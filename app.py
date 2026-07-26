"""
Cognitive Stimulation Application
Version: 3.4.0
Release Date: June 22, 2026
Author: Timothy Subroto
Description: Professional cognitive assessment platform with Go/No-Go, Color Stroop, and Emoji Matching tests
"""

from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from collections import defaultdict
import sqlalchemy
import random
import os
import re
import datetime
import time

# Set Timezone to UTC+8 (Indonesia/Jakarta)
os.environ["TZ"] = "Asia/Makassar"
try:
    time.tzset()
except AttributeError:
    pass  # time.tzset() is Unix-only, this allows local Windows development to continue working

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


# Load version dynamically from VERSION file
def load_version():
    version_file = os.path.join(BASE_DIR, 'VERSION')
    try:
        with open(version_file, 'r', encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        return "3.3.0"


__version__ = load_version()

app = Flask(__name__)
app.config['SECRET_KEY'] = 'your_secret_key'
app.config.setdefault('ADMIN_API_KEY', 'cogstim-admin-secret-key-2026')

# ── Test Configuration ─────────────────────────────────────────────

TEST_TYPES = ('go_no_go', 'stroop', 'emoji')

# Order in which tests are chained when the user runs the full sequence
TEST_SEQUENCE = {'go_no_go': 'stroop', 'stroop': 'emoji'}

TRIAL_COUNT = 10
PRACTICE_TRIAL_COUNT = 3

# Go/No-Go Test Configuration
GO_SHAPES = ["JALAN"]  # Text button for GO action
NO_GO_SHAPES = ["DIAM"]  # Text button for NO-GO action

# Color Stroop Test Configuration
COLORS = ["red", "blue", "green", "yellow", "purple"]
COLOR_DISPLAY_NAMES = {
    "red": "MERAH",
    "blue": "BIRU",
    "green": "HIJAU",
    "yellow": "KUNING",
    "purple": "UNGU"
}
COLOR_HEX = {
    "red": "#FF0000",
    "blue": "#0000FF",
    "green": "#00AA00",
    "yellow": "#FFFF00",
    "purple": "#AA00AA"
}


# Emoji Matching Test Configuration — loaded from emoji_names.js (single source of truth)
def load_emoji_set():
    """Load emoji data from static/emoji_names.js so it remains the single source of truth."""
    js_path = os.path.join(BASE_DIR, 'static', 'emoji_names.js')
    with open(js_path, 'r', encoding='utf-8') as f:
        content = f.read()
    pairs = re.findall(r"'([^']+)':\s*'([^']+)'", content)
    return [{"emoji": emoji, "description": name} for emoji, name in pairs]


EMOJI_SET = load_emoji_set()

# Use absolute path for PythonAnywhere compatibility
# On PythonAnywhere, use home directory to avoid I/O issues
DB_PATH = os.path.expanduser('~/cogstim_data/database.db')
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{DB_PATH}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)


# ── Models ─────────────────────────────────────────────────────────

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    full_name = db.Column(db.String(100), nullable=True)  # filled by admin, used in reminders
    password_hash = db.Column(db.String(255), nullable=False)
    phone_number = db.Column(db.String(20), nullable=True)  # e.g. +6281234567890
    is_admin = db.Column(db.Boolean, default=False)
    last_reminder_sent = db.Column(db.DateTime, nullable=True)
    admin_notes = db.Column(db.Text, nullable=True)

    scores = db.relationship('Score', backref='user', lazy=True)


class Score(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    score = db.Column(db.Integer, nullable=False)
    test_type = db.Column(db.String(50), default="emoji")  # 'emoji', 'go_no_go', 'stroop'
    reaction_time = db.Column(db.Float, nullable=True)  # in milliseconds
    accuracy = db.Column(db.Float, nullable=True)  # percentage
    timestamp = db.Column(db.DateTime, default=db.func.current_timestamp())
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)


# ── Helpers & Decorators ───────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper


def valid_test_type_required(f):
    @wraps(f)
    def wrapper(test_type, *args, **kwargs):
        if test_type not in TEST_TYPES:
            flash("Invalid test type")
            return redirect(url_for('dashboard'))
        return f(test_type, *args, **kwargs)
    return wrapper


def _has_valid_api_key():
    api_key = request.headers.get('X-API-Key') or request.args.get('api_key')
    return api_key == app.config['ADMIN_API_KEY']


def admin_api_required(f):
    """Allow access via admin session OR API key (used by the desktop app)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        is_admin_session = 'user_id' in session and session.get('is_admin', False)
        if not is_admin_session and not _has_valid_api_key():
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


def api_key_required(f):
    """Allow access via API key only (endpoints polled by the desktop app)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not _has_valid_api_key():
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


def normalize_phone(phone_number):
    """Normalize a phone number to +62 format; returns None for empty input."""
    phone_number = (phone_number or '').strip()
    if not phone_number:
        return None
    return '+62' + phone_number.lstrip('0').lstrip('+').lstrip('62')


def fmt_dt(dt, fmt='%Y-%m-%d %H:%M'):
    return dt.strftime(fmt) if dt else None


# ── Trial Generation ───────────────────────────────────────────────

def generate_go_no_go_trials(num_trials):
    """Generate random Go/No-Go trials with max 5 consecutive same type"""
    trials = []
    max_consecutive = 5
    consecutive_count = 0
    last_was_go = None

    for _ in range(num_trials):
        # If we've hit the max consecutive, force the opposite
        if consecutive_count >= max_consecutive:
            is_go = not last_was_go
            consecutive_count = 1
        else:
            is_go = random.choice([True, False])
            if is_go == last_was_go:
                consecutive_count += 1
            else:
                consecutive_count = 1

        last_was_go = is_go
        shape = random.choice(GO_SHAPES if is_go else NO_GO_SHAPES)
        trials.append({
            "shape": shape,
            "is_go": is_go
        })
    return trials


def generate_stroop_trials(num_trials):
    """Generate Stroop color word trials - word color doesn't match word meaning"""
    trials = []
    for _ in range(num_trials):
        word_color = random.choice(COLORS)  # What color the word is displayed in
        word_meaning = random.choice([c for c in COLORS if c != word_color])  # The word itself (mismatched)
        trials.append({
            "word": COLOR_DISPLAY_NAMES[word_meaning],
            "display_color": COLOR_HEX[word_color],
            "correct_answer": word_color  # User should respond to color, not word meaning
        })
    return trials


def generate_emoji_trials(num_trials):
    """Generate Emoji matching trials"""
    trials = []
    for _ in range(num_trials):
        correct_emoji = random.choice(EMOJI_SET)

        # Decide if the pairing is correct or incorrect
        is_correct = random.choice([True, False])

        if is_correct:
            description = correct_emoji["description"]
        else:
            # Choose a wrong description from a different emoji
            wrong_emoji = random.choice([e for e in EMOJI_SET if e["emoji"] != correct_emoji["emoji"]])
            description = wrong_emoji["description"]

        trials.append({
            "emoji": correct_emoji["emoji"],
            "description": description,
            "is_correct": is_correct
        })
    return trials


TRIAL_GENERATORS = {
    'go_no_go': generate_go_no_go_trials,
    'stroop': generate_stroop_trials,
    'emoji': generate_emoji_trials,
}

# Fields of a trial that are safe to expose to the client via /next
TRIAL_PUBLIC_FIELDS = {
    'go_no_go': ('shape', 'is_go'),
    'stroop': ('word', 'display_color', 'correct_answer'),
    'emoji': ('emoji', 'description'),
}


# ── Trial Evaluation ───────────────────────────────────────────────
# Each evaluator returns (is_correct, extra_feedback_fields)

def evaluate_go_no_go(trial, data):
    user_action = data.get("action")  # "go", "nogo", or "nogo_timeout"
    # Handle timeout (no response = nogo)
    if user_action == "nogo_timeout":
        user_action = "nogo"
    expected_action = "go" if trial["is_go"] else "nogo"
    return user_action == expected_action, {}


def evaluate_stroop(trial, data):
    user_answer = data.get("answer")  # The color user selected
    correct_answer = trial["correct_answer"]
    is_correct = user_answer != "timeout" and user_answer == correct_answer
    # Include answers in feedback; for timeout, don't include user_answer
    extras = {"correct_answer": correct_answer}
    if user_answer != "timeout":
        extras["user_answer"] = user_answer
    return is_correct, extras


def evaluate_emoji(trial, data):
    user_choice = data.get("user_choice")  # True or False from user
    return user_choice == trial["is_correct"], {}


TRIAL_EVALUATORS = {
    'go_no_go': evaluate_go_no_go,
    'stroop': evaluate_stroop,
    'emoji': evaluate_emoji,
}


# ── Auth Routes ────────────────────────────────────────────────────

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        user = User.query.filter_by(username=username).first()
        if not user:
            flash("Pengguna tidak ditemukan, silakan daftar.")
        elif check_password_hash(user.password_hash, password):
            session["user_id"] = user.id
            session["is_admin"] = user.is_admin
            return redirect(url_for("dashboard"))
        else:
            flash("Username atau password salah.")
    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        phone_number = normalize_phone(request.form.get("phone_number"))
        if User.query.filter_by(username=username).first():
            flash("Username sudah digunakan.")
            return render_template("register.html")
        new_user = User(
            username=username,
            password_hash=generate_password_hash(password),
            phone_number=phone_number
        )
        db.session.add(new_user)
        db.session.commit()
        # Auto sign-in after registration
        session["user_id"] = new_user.id
        session["is_admin"] = new_user.is_admin
        return redirect(url_for("dashboard"))
    return render_template("register.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ── Game Flow Routes ───────────────────────────────────────────────

@app.route("/")
def index():
    return redirect(url_for("dashboard"))


@app.route("/reference")
def reference():
    return render_template("reference.html")


@app.route("/test_instructions/<test_type>")
@login_required
@valid_test_type_required
def test_instructions(test_type):
    return render_template('test_instructions.html', test_type=test_type)


@app.route("/select_test")
@login_required
def select_test():
    # Initialize test sequence — user plays as themselves
    session["completed_tests"] = []
    session["test_scores"] = {}
    return redirect(url_for("test_instructions", test_type="go_no_go"))


@app.route("/ready/<test_type>")
@login_required
@valid_test_type_required
def ready(test_type):
    return render_template('ready.html', test_type=test_type)


def start_test(test_type, num_trials, is_practice):
    """Reset per-test session state and render the game page."""
    session.update({
        "test_type": test_type,
        "score": 0,
        "correct_count": 0,
        "total_count": 0,
        "trial_index": 0,
        "total_reaction_time": 0,
        "is_practice": is_practice,
        "trials": TRIAL_GENERATORS[test_type](num_trials),
    })
    return render_template('game.html', test_type=test_type, total_trials=num_trials)


@app.route("/game/<test_type>")
@login_required
@valid_test_type_required
def game(test_type):
    return start_test(test_type, TRIAL_COUNT, is_practice=False)


@app.route("/practice/<test_type>")
@login_required
@valid_test_type_required
def practice(test_type):
    return start_test(test_type, PRACTICE_TRIAL_COUNT, is_practice=True)


@app.route("/test_results")
@login_required
def test_results():
    return render_template('test_results.html')


# ── Trial API ──────────────────────────────────────────────────────

def _avg_latency():
    total = session.get("total_count", 0)
    return round(session.get("total_reaction_time", 0) / total) if total > 0 else 0


@app.route("/next")
def next_trial():
    """Get next trial for the current test"""
    test_type = session.get("test_type")
    if test_type not in TEST_TYPES:
        return jsonify({"finished": True, "error": "Invalid test type"})

    trials = session.get("trials", [])
    trial_index = session.get("trial_index", 0)

    if trial_index >= len(trials):
        return jsonify({
            "finished": True,
            "score": session["score"],
            "correct": session["correct_count"],
            "total": session["total_count"],
            "avg_latency": _avg_latency()
        })

    trial = trials[trial_index]
    payload = {field: trial[field] for field in TRIAL_PUBLIC_FIELDS[test_type]}
    payload["finished"] = False
    return jsonify(payload)


def finish_test(test_type, is_correct, result_message):
    """Persist the finished test's score and route the user to the next step."""
    total_count = session["total_count"]
    avg_latency = session.get("total_reaction_time", 0) / total_count if total_count > 0 else 0

    test_scores = session.get("test_scores", {})
    test_scores[test_type] = {
        "score": session["score"],
        "correct_count": session["correct_count"],
        "total_count": total_count,
        "avg_latency": round(avg_latency)
    }
    session["test_scores"] = test_scores

    accuracy = (session["correct_count"] / total_count * 100) if total_count > 0 else 0
    db.session.add(Score(
        score=session["score"],
        test_type=test_type,
        accuracy=accuracy,
        reaction_time=avg_latency,
        user_id=session["user_id"]
    ))
    db.session.commit()

    completed_tests = session.get("completed_tests", [])
    completed_tests.append(test_type)
    session["completed_tests"] = completed_tests

    next_test = TEST_SEQUENCE.get(test_type)
    if next_test and next_test not in completed_tests:
        return jsonify({
            "finished": True,
            "is_correct": is_correct,
            "message": result_message,
            "next_test": next_test,
            "redirect_url": f"/test_instructions/{next_test}"
        })

    # All tests finished, show final results
    return jsonify({
        "finished": True,
        "is_correct": is_correct,
        "message": result_message,
        "final_results": True,
        "all_scores": test_scores
    })


@app.route("/submit", methods=["POST"])
def submit():
    if "user_id" not in session:
        return redirect(url_for("login"))

    data = request.get_json()
    test_type = session.get("test_type")
    session["total_reaction_time"] = session.get("total_reaction_time", 0) + data.get("latency", 0)

    if test_type not in TEST_TYPES:
        return jsonify({"error": "Invalid test type"})

    trials = session.get("trials", [])
    trial_index = session.get("trial_index", 0)
    if trial_index >= len(trials):
        return jsonify({"finished": True})

    is_correct, feedback_extras = TRIAL_EVALUATORS[test_type](trials[trial_index], data)

    session["total_count"] += 1
    if is_correct:
        session["correct_count"] += 1
        session["score"] += 10
    result_message = "✅ Benar!" if is_correct else "❌ Salah!"

    session["trial_index"] += 1

    if session["trial_index"] >= len(trials):
        if session.get("is_practice", False):
            # Practice test finished, will show message on next /next call
            return jsonify({
                "practice_finished": True,
                "message": "Praktik selesai!"
            })
        return finish_test(test_type, is_correct, result_message)

    return jsonify({
        "message": result_message,
        "is_correct": is_correct,
        **feedback_extras
    })


# ── Dashboard ──────────────────────────────────────────────────────

@app.route("/dashboard")
@login_required
def dashboard():
    user = User.query.get(session["user_id"])
    now = datetime.datetime.now()
    username = user.username if user else ""
    is_admin = session.get("is_admin", False)

    raw_scores = Score.query.filter_by(user_id=user.id).order_by(Score.timestamp.asc()).all() if user else []

    # Group scores/latencies by date: {date: {test_type: {'score': ..., 'latency': ...}}}
    grouped_by_date = defaultdict(lambda: {tt: {'score': None, 'latency': None} for tt in TEST_TYPES})
    for s in raw_scores:
        if s.timestamp and s.test_type in TEST_TYPES:
            entry = grouped_by_date[s.timestamp.date()][s.test_type]
            entry['score'] = s.score
            entry['latency'] = round(s.reaction_time) if s.reaction_time else None

    # Table data (descending), missing values shown as '-'
    table_data = []
    for d in sorted(grouped_by_date.keys(), reverse=True):
        row = {'date': d.strftime('%d/%m/%Y')}
        for tt in TEST_TYPES:
            score = grouped_by_date[d][tt]['score']
            latency = grouped_by_date[d][tt]['latency']
            row[tt] = score if score is not None else '-'
            row[tt + '_latency'] = latency if latency is not None else '-'
        table_data.append(row)

    # Chart data (ascending), missing values as None (gaps in the chart)
    dates_asc = sorted(grouped_by_date.keys())
    chart_data = {'labels': [d.strftime('%d/%m/%Y') for d in dates_asc]}
    for tt in TEST_TYPES:
        chart_data[tt] = [grouped_by_date[d][tt]['score'] for d in dates_asc]
        chart_data[tt + '_latency'] = [grouped_by_date[d][tt]['latency'] for d in dates_asc]

    return render_template("dashboard.html", scores=table_data, chart_data=chart_data, now=now, username=username, is_admin=is_admin)


# ── Admin Panel (Web) ──────────────────────────────────────────────

@app.route("/admin")
def admin_panel():
    """Web admin panel – shows all users and their info"""
    if 'user_id' not in session or not session.get('is_admin', False):
        flash("Akses ditolak. Hanya admin.")
        return redirect(url_for('login'))
    return render_template('admin.html')


def _last_score(user_id, test_type=None):
    query = Score.query.filter_by(user_id=user_id)
    if test_type:
        query = query.filter_by(test_type=test_type)
    return query.order_by(Score.timestamp.desc()).first()


@app.route("/admin/api/users")
@admin_api_required
def admin_api_users():
    """JSON endpoint – user table data (consumed by both web admin & desktop app)"""
    today = datetime.datetime.utcnow().date()
    users = User.query.filter_by(is_admin=False).all()
    result = []
    for u in users:
        # Latest scores per test type
        latest_scores = {}
        latest_latencies = {}
        for tt in TEST_TYPES:
            s = _last_score(u.id, tt)
            latest_scores[tt] = s.score if s else None
            latest_latencies[tt] = round(s.reaction_time) if s and s.reaction_time else None

        # Last execution = most recent score timestamp
        last_score = _last_score(u.id)

        # Did the user complete at least one test today?
        today_done = bool(last_score and last_score.timestamp and last_score.timestamp.date() == today)

        # Off time = days since last execution
        if last_score and last_score.timestamp:
            delta = datetime.datetime.utcnow() - last_score.timestamp
            off_time = f"{delta.days}d {delta.seconds // 3600}h"
        else:
            off_time = "Never"

        result.append({
            'id': u.id,
            'username': u.username,
            'full_name': u.full_name or '',
            'phone_number': u.phone_number or '',
            'last_exec': fmt_dt(last_score.timestamp if last_score else None),
            'off_time': off_time,
            'score_go_nogo': latest_scores['go_no_go'],
            'score_stroop': latest_scores['stroop'],
            'score_emoji': latest_scores['emoji'],
            'latency_go_nogo': latest_latencies['go_no_go'],
            'latency_stroop': latest_latencies['stroop'],
            'latency_emoji': latest_latencies['emoji'],
            'today_done': today_done,
            'last_reminder_sent': fmt_dt(u.last_reminder_sent),
            'admin_notes': u.admin_notes or ''
        })
    return jsonify(result)


@app.route("/admin/api/user/<int:user_id>")
@admin_api_required
def admin_api_user_detail(user_id):
    """JSON endpoint – detailed user data including score history for graphs"""
    user = User.query.get_or_404(user_id)
    scores = Score.query.filter_by(user_id=user.id).order_by(Score.timestamp.asc()).all()

    score_history = {}
    for tt in TEST_TYPES:
        entries = [s for s in scores if s.test_type == tt]
        score_history[tt] = {
            'labels': [fmt_dt(s.timestamp, '%d/%m %H:%M') or '' for s in entries],
            'scores': [s.score for s in entries],
            'accuracy': [round(s.accuracy, 1) if s.accuracy else 0 for s in entries],
            'reaction_time': [round(s.reaction_time) if s.reaction_time else 0 for s in entries]
        }

    last_score = _last_score(user.id)

    return jsonify({
        'id': user.id,
        'username': user.username,
        'full_name': user.full_name or '',
        'phone_number': user.phone_number or '',
        'last_exec': fmt_dt(last_score.timestamp if last_score else None),
        'last_reminder_sent': fmt_dt(user.last_reminder_sent),
        'admin_notes': user.admin_notes or '',
        'score_history': score_history
    })


@app.route("/admin/api/send_reminder/<int:user_id>", methods=["POST"])
@admin_api_required
def admin_send_reminder(user_id):
    """Record that a reminder was sent (actual WhatsApp sending is done by desktop app)"""
    user = User.query.get_or_404(user_id)
    user.last_reminder_sent = datetime.datetime.utcnow()
    db.session.commit()
    return jsonify({"success": True, "message": f"Reminder recorded for {user.username}"})


@app.route("/admin/api/check_pending")
@api_key_required
def admin_api_check_pending():
    """Return users due for an auto-reminder.

    A user is skipped (no reminder) when either:
    - they have been active within the last `days` days (inactivity <= days), or
    - a reminder was already sent within the last `days` days.
    """
    try:
        days = max(int(request.args.get('days', 2)), 0)
    except (TypeError, ValueError):
        days = 2
    today = datetime.datetime.utcnow().date()
    users = User.query.filter_by(is_admin=False).all()
    pending = []
    for u in users:
        if not u.phone_number:
            continue
        # Skip if the user has been active within the last `days` days.
        last_score = _last_score(u.id)
        if last_score and last_score.timestamp and (today - last_score.timestamp.date()).days <= days:
            continue
        # Skip if a reminder was already sent within the last `days` days.
        if u.last_reminder_sent and (today - u.last_reminder_sent.date()).days <= days:
            continue
        pending.append({
            'id': u.id,
            'username': u.username,
            'full_name': u.full_name or '',
            'phone_number': u.phone_number
        })
    return jsonify(pending)


@app.route("/admin/api/users/create", methods=["POST"])
@admin_api_required
def admin_api_create_user():
    """Create a new user account from admin panel"""
    data = request.get_json()
    username = (data.get('username') or '').strip()
    full_name = (data.get('full_name') or '').strip()
    password = (data.get('password') or '').strip()

    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400

    if User.query.filter_by(username=username).first():
        return jsonify({"error": "Username already exists"}), 409

    new_user = User(
        username=username,
        full_name=full_name if full_name else None,
        password_hash=generate_password_hash(password),
        phone_number=normalize_phone(data.get('phone_number'))
    )
    db.session.add(new_user)
    db.session.commit()
    return jsonify({"success": True, "message": f"User '{username}' created", "id": new_user.id}), 201


@app.route("/admin/api/users/<int:user_id>/edit", methods=["PUT"])
@admin_api_required
def admin_api_edit_user(user_id):
    """Edit an existing user account"""
    user = User.query.get_or_404(user_id)
    data = request.get_json()

    new_username = (data.get('username') or '').strip()
    new_full_name = (data.get('full_name') or '').strip()
    new_password = (data.get('password') or '').strip()

    if new_username and new_username != user.username:
        if User.query.filter_by(username=new_username).first():
            return jsonify({"error": "Username already exists"}), 409
        user.username = new_username

    user.full_name = new_full_name if new_full_name else None
    user.phone_number = normalize_phone(data.get('phone_number'))

    if new_password:
        user.password_hash = generate_password_hash(new_password)

    db.session.commit()
    return jsonify({"success": True, "message": f"User '{user.username}' updated"})


@app.route("/admin/api/users/<int:user_id>/delete", methods=["DELETE"])
@admin_api_required
def admin_api_delete_user(user_id):
    """Delete a user account and all associated scores"""
    user = User.query.get_or_404(user_id)
    if user.is_admin:
        return jsonify({"error": "Cannot delete admin accounts"}), 403

    username = user.username
    Score.query.filter_by(user_id=user.id).delete()
    db.session.delete(user)
    db.session.commit()
    return jsonify({"success": True, "message": f"User '{username}' deleted"})


@app.route("/admin/api/users/<int:user_id>/notes", methods=["PUT"])
@admin_api_required
def admin_api_update_notes(user_id):
    """Update admin notes for a user"""
    user = User.query.get_or_404(user_id)
    data = request.get_json()
    user.admin_notes = (data.get('notes') or '').strip() or None
    db.session.commit()
    return jsonify({"success": True, "message": f"Notes updated for {user.username}"})


@app.route("/admin/api/scores/export")
@admin_api_required
def admin_api_scores_export():
    """Return all scores for all users in a flat list for CSV export."""
    users = User.query.filter_by(is_admin=False).all()
    user_map = {u.id: u for u in users}
    scores = Score.query.filter(Score.user_id.in_(user_map)).order_by(Score.timestamp.asc()).all()

    result = []
    for s in scores:
        u = user_map.get(s.user_id)
        result.append({
            'username': u.username if u else '',
            'phone_number': u.phone_number or '' if u else '',
            'test_type': s.test_type,
            'score': s.score,
            'accuracy': round(s.accuracy, 1) if s.accuracy else None,
            'reaction_time': round(s.reaction_time) if s.reaction_time else None,
            'timestamp': fmt_dt(s.timestamp, '%Y-%m-%d %H:%M:%S') or '',
        })
    return jsonify(result)


# ── Database Setup & Migrations ────────────────────────────────────

# Columns added after the initial release (migration for existing databases)
USER_TABLE_MIGRATIONS = {
    'phone_number': 'VARCHAR(20)',
    'last_reminder_sent': 'DATETIME',
    'admin_notes': 'TEXT',
    'full_name': 'VARCHAR(100)',
}

with app.app_context():
    db.create_all()  # Create database tables if they don't exist
    inspector = sqlalchemy.inspect(db.engine)
    existing_columns = {col['name'] for col in inspector.get_columns('user')}
    missing = {name: ddl for name, ddl in USER_TABLE_MIGRATIONS.items() if name not in existing_columns}
    if missing:
        with db.engine.connect() as conn:
            for name, ddl in missing.items():
                conn.execute(sqlalchemy.text(f'ALTER TABLE user ADD COLUMN {name} {ddl}'))
            conn.commit()

# Run the application for development
if __name__ == "__main__":
    app.run(debug=True)
