import os
import io
import csv
import json
import secrets
import hmac
import hashlib
import math
import sqlite3
import re
import unicodedata
import tempfile
import uuid
import time
from urllib.parse import unquote, urlsplit
from datetime import datetime, date, timezone
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, session, jsonify, send_file, g, abort
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from config import Config
from database import get_db, init_db, seed_reference_data
from ai_service import (
    AIProviderError,
    AIUnavailableError,
    answer_officer_question,
    build_panchayat_evidence,
    classify_complaint_ai,
    explain_scheme_matches,
    generate_development_recommendations,
    inspect_infrastructure_image
)
import notification_service
from supabase_service import supabase_service

app = Flask(__name__)
app.config.from_object(Config)

if os.environ.get('FLASK_ENV') == 'production' and not os.environ.get('SECRET_KEY'):
    raise RuntimeError(
        'Set a strong SECRET_KEY environment variable before running SmartGram in production.'
    )

# Ensure upload directory exists
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
app.config['PRIVATE_UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'private_uploads')
os.makedirs(app.config['PRIVATE_UPLOAD_FOLDER'], exist_ok=True)

COMPLAINT_SUBCATEGORIES = {
    'Village Problems': {
        'Roads', 'Streetlights', 'Drainage', 'Water Supply', 'Waste Management',
        'Electricity', 'Canal / Culvert', 'Public Toilet'
    },
    'School Problems': {
        'Drinking Water', 'Classroom & Infrastructure', 'Sanitation / Toilets',
        'Midday Meal', 'Teacher Availability', 'Playground / Sports'
    },
    'Health Problems': {
        'PHC / Dispensary Services', 'Medicine & Supplies', 'Doctor / Staff Availability',
        'Health Camp / Immunization', 'Sanitation & Vector Control'
    }
}

COMPLAINT_STATUS_TRANSITIONS = {
    'Pending': {'Assigned', 'In Progress', 'Rejected'},
    'Assigned': {'Pending', 'In Progress', 'Rejected'},
    'In Progress': {'Assigned', 'Resolved', 'Rejected'},
    'Resolved': {'In Progress'},
    'Rejected': set()
}

def generate_csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(32)
    return session['csrf_token']

# -------------------------------------------------------------
# Database Connection Lifecycle & Helpers
# -------------------------------------------------------------
@app.before_request
def before_request():
    g.db = get_db()
    g.user = None
    if 'user_id' in session:
        cursor = g.db.cursor()
        cursor.execute("""
            SELECT u.*, p.name as panchayat_name, p.district as panchayat_district,
                   p.code as panchayat_code,
                   s.id as location_state_id, s.name as location_state_name,
                   d.id as location_district_id, d.name as location_district_name,
                   t.id as location_taluk_id, t.name as location_taluk_name,
                   gp.id as location_gram_panchayat_id,
                   gp.name as location_gram_panchayat_name
            FROM users u
            LEFT JOIN panchayats p ON u.panchayat_id = p.id
            LEFT JOIN gram_panchayats gp
              ON gp.id = COALESCE(u.gram_panchayat_id, p.code)
            LEFT JOIN taluks t ON gp.taluk_id = t.id
            LEFT JOIN districts d ON t.district_id = d.id
            LEFT JOIN states s ON d.state_id = s.id
            WHERE u.id = ?
        """, (session['user_id'],))
        g.user = cursor.fetchone()
        if g.user and str(g.user['account_status'] or '').lower() != 'active':
            session.clear()
            g.user = None
            flash("This account is inactive. Contact an administrator for assistance.", "warning")
        elif (
            g.user
            and session.get('session_version') != g.user['session_version']
        ):
            session.clear()
            g.user = None
            flash("Your session has expired. Please sign in again.", "warning")

    # Enforce CSRF token protection on unsafe methods unless explicitly disabled
    if app.config.get('WTF_CSRF_ENABLED', True):
        if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
            exempt_paths = ('/api/classify', '/schemes/check')
            if request.path not in exempt_paths:
                token = request.form.get('csrf_token') or request.headers.get('X-CSRFToken') or request.headers.get('X-CSRF-Token')
                expected_token = session.get('csrf_token')
                if not expected_token or not token or not hmac.compare_digest(expected_token, token):
                    if request.path.startswith('/api/offline/'):
                        return jsonify({'error': 'CSRF token validation failed.'}), 400
                    abort(400, description="CSRF token validation failed. Please refresh and try again.")

@app.teardown_request
def teardown_request(exception=None):
    db = getattr(g, 'db', None)
    if db is not None:
        db.close()

@app.after_request
def add_security_headers(response):
    response.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; base-uri 'self'; form-action 'self'; "
        "frame-ancestors 'none'; object-src 'none'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://unpkg.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://unpkg.com; "
        "font-src 'self' https://fonts.gstatic.com https://unpkg.com data:; "
        "img-src 'self' https: data: blob:; "
        "connect-src 'self' https://nominatim.openstreetmap.org https://*.supabase.co "
        "wss://*.supabase.co; worker-src 'self' blob:; media-src 'self' blob:; "
        "frame-src 'none'"
    )
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault(
        'Permissions-Policy',
        'camera=(self), geolocation=(self), microphone=(self)'
    )
    if request.is_secure or app.config.get('SESSION_COOKIE_SECURE'):
        response.headers.setdefault(
            'Strict-Transport-Security',
            'max-age=31536000; includeSubDomains'
        )
    if request.path.startswith('/api/offline/'):
        response.headers['Cache-Control'] = 'no-store, private, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Vary'] = 'Cookie'
    return response

@app.errorhandler(RequestEntityTooLarge)
def handle_request_too_large(error):
    if request.path.startswith('/api/offline/'):
        return offline_json({'error': 'The uploaded request exceeds the permitted size.'}, 413)
    return error.get_response()

@app.errorhandler(sqlite3.DatabaseError)
def handle_database_error(error):
    app.logger.error("Database request failed at %s (%s)", request.path, type(error).__name__)
    g.database_error = True
    return render_template('errors/database_error.html'), 500

@app.context_processor
def inject_global_vars():
    if getattr(g, 'database_error', False):
        return {
            'current_user': None,
            'unread_notifications_count': 0,
            'panchayat_count': None,
            'current_year': datetime.now().year,
            'csrf_token': generate_csrf_token
        }

    unread_count = 0
    if g.user:
        cursor = g.db.cursor()
        cursor.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0", (g.user['id'],))
        unread_count = cursor.fetchone()[0]

    cursor = g.db.cursor()
    cursor.execute("SELECT COUNT(*) FROM panchayats WHERE state = 'Karnataka'")
    panchayat_count = cursor.fetchone()[0]

    return {
        'current_user': g.user,
        'unread_notifications_count': unread_count,
        'panchayat_count': panchayat_count,
        'current_year': datetime.now().year,
        'csrf_token': generate_csrf_token
    }

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in Config.ALLOWED_EXTENSIONS


def store_private_image(upload, prefix):
    if not upload or not upload.filename:
        return None
    extension = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if extension not in {'.jpg', '.jpeg', '.png', '.webp'}:
        raise ValueError("Only JPEG, PNG, and WebP images are allowed.")
    content = upload.stream.read(5 * 1024 * 1024 + 1)
    if len(content) > 5 * 1024 * 1024:
        raise ValueError("Images must be 5 MB or smaller.")
    content_type, verified_extension = detect_offline_image(content)
    valid_extensions = {
        'image/jpeg': {'.jpg', '.jpeg'},
        'image/png': {'.png'},
        'image/webp': {'.webp'}
    }
    if not content_type or extension not in valid_extensions[content_type]:
        raise ValueError("The uploaded file is not a valid JPEG, PNG, or WebP image.")

    filename = f"{prefix}_{secrets.token_hex(16)}{verified_extension}"
    path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
    with open(path, 'xb') as image_file:
        image_file.write(content)
    return filename


def read_validated_private_image(filename):
    if not filename or os.path.basename(filename) != filename:
        raise ValueError('The stored image reference is invalid.')
    paths = (
        os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename),
        os.path.join(app.config['UPLOAD_FOLDER'], filename)
    )
    path = next((candidate for candidate in paths if os.path.isfile(candidate)), None)
    if not path or os.path.getsize(path) > 5 * 1024 * 1024:
        raise ValueError('The stored image is missing or exceeds the analysis size limit.')
    with open(path, 'rb') as image_file:
        content = image_file.read(5 * 1024 * 1024 + 1)
    mime_type, _extension = detect_offline_image(content)
    if not mime_type or len(content) > 5 * 1024 * 1024:
        raise ValueError('The stored image failed format validation.')
    return content, mime_type


def store_private_document(upload, prefix):
    if not upload or not upload.filename:
        return None
    extension = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if extension != '.pdf':
        raise ValueError("Only PDF documents are allowed.")
    content = upload.stream.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise ValueError("Documents must be 10 MB or smaller.")
    if not content.startswith(b'%PDF-'):
        raise ValueError("The uploaded file is not a valid PDF document.")
    filename = f"{prefix}_{secrets.token_hex(16)}.pdf"
    path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
    with open(path, 'xb') as document_file:
        document_file.write(content)
    return filename


def parse_camp_datetime(camp, field_name='end_time'):
    try:
        camp_day = datetime.strptime(str(camp['camp_date'])[:10], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None
    raw_time = str(camp[field_name] or '').strip()
    camp_time = None
    for time_format in ('%H:%M', '%H:%M:%S', '%I:%M %p', '%I:%M%p'):
        try:
            camp_time = datetime.strptime(raw_time, time_format).time()
            break
        except ValueError:
            continue
    if camp_time is None:
        return None
    return datetime.combine(camp_day, camp_time)


def camp_accepts_registration(camp, registered_count, now=None):
    now = now or datetime.now()
    camp_end = parse_camp_datetime(camp)
    capacity = camp['max_registrations']
    return (
        camp['status'] == 'Upcoming'
        and camp_end is not None
        and camp_end > now
        and isinstance(capacity, int)
        and capacity > 0
        and registered_count < capacity
    )


def enforce_rate_limit(action, limit, window_seconds, identity=None):
    if identity is None:
        identity = str(g.user['id']) if g.user else (request.remote_addr or 'unknown')
    secret = str(app.config['SECRET_KEY']).encode('utf-8')
    principal_hash = hmac.new(
        secret,
        (action + ':' + str(identity)).encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
    now = int(time.time())

    g.db.execute('BEGIN IMMEDIATE')
    try:
        g.db.execute(
            'DELETE FROM rate_limit_events WHERE occurred_at < ?',
            (now - 86400,)
        )
        count = g.db.execute("""
            SELECT COUNT(*) FROM rate_limit_events
            WHERE action = ? AND principal_hash = ? AND occurred_at > ?
        """, (action, principal_hash, now - window_seconds)).fetchone()[0]
        if count >= limit:
            g.db.rollback()
            return True
        g.db.execute("""
            INSERT INTO rate_limit_events (action, principal_hash, occurred_at)
            VALUES (?, ?, ?)
        """, (action, principal_hash, now))
        g.db.commit()
        return False
    except Exception:
        g.db.rollback()
        raise


def record_audit_log(action, target_type, target_id, previous_values=None,
                     new_values=None, actor_id=None):
    actor_id = actor_id if actor_id is not None else (g.user['id'] if g.user else None)
    g.db.execute("""
        INSERT INTO audit_logs (
            actor_user_id, action, target_type, target_id,
            previous_values, new_values, ip_address, user_agent
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        actor_id,
        action,
        target_type,
        str(target_id) if target_id is not None else None,
        json.dumps(previous_values, sort_keys=True, ensure_ascii=False) if previous_values is not None else None,
        json.dumps(new_values, sort_keys=True, ensure_ascii=False) if new_values is not None else None,
        request.remote_addr,
        request.user_agent.string[:200] if request.user_agent else None
    ))


def record_ai_analysis(analysis_type, status, panchayat_id=None, actor_user_id=None,
                       related_type=None, related_id=None, result=None, confidence=None):
    safe_result = result or {}
    result_json = (
        json.dumps(safe_result, sort_keys=True, ensure_ascii=True, allow_nan=False)
        if safe_result else None
    )
    cursor = g.db.execute("""
        INSERT INTO ai_analysis (
            analysis_type, related_type, related_id, panchayat_id, actor_user_id,
            status, result_json, confidence, model
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        analysis_type, related_type, related_id, panchayat_id, actor_user_id,
        status, result_json, confidence, safe_result.get('model')
    ))
    if status in {'complete', 'unavailable', 'error'}:
        g.db.execute("""
            INSERT INTO ai_usage_logs (
                analysis_type, actor_user_id, panchayat_id, status, model, total_tokens
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (
            analysis_type, actor_user_id, panchayat_id, status,
            safe_result.get('model') or Config.GEMINI_MODEL,
            safe_result.get('total_tokens')
        ))
    return cursor.lastrowid


def valid_person_name(value):
    if not value or len(value) > 100 or value[0] in " '-." or value[-1] in " '-.":
        return False

    letter_count = 0
    previous_separator = False
    previous_character_is_letter = False
    for character in value:
        category = unicodedata.category(character)
        if category.startswith('L'):
            letter_count += 1
            previous_separator = False
            previous_character_is_letter = True
        elif category.startswith('M'):
            if not previous_character_is_letter:
                return False
        elif character in " '-.":
            if previous_separator:
                return False
            previous_separator = True
            previous_character_is_letter = False
        else:
            return False

    return letter_count >= 2


def validate_location_hierarchy(db, state_id, district_id, taluk_id, gram_panchayat_id):
    """Return a validated Karnataka location chain and matching legacy Panchayat."""
    if not all((state_id, district_id, taluk_id, gram_panchayat_id)):
        return None

    row = db.execute("""
        SELECT gp.id AS gram_panchayat_id, gp.name AS gram_panchayat_name,
               gp.lgd_code, t.id AS taluk_id, t.name AS taluk_name,
               d.id AS district_id, d.name AS district_name,
               s.id AS state_id, s.name AS state_name
        FROM gram_panchayats gp
        JOIN taluks t ON t.id = gp.taluk_id
        JOIN districts d ON d.id = t.district_id
        JOIN states s ON s.id = d.state_id
        WHERE gp.id = ? AND gp.active = 1
          AND t.id = ? AND t.active = 1
          AND d.id = ? AND d.active = 1
          AND s.id = ? AND s.active = 1
          AND s.name = 'Karnataka'
    """, (gram_panchayat_id, taluk_id, district_id, state_id)).fetchone()
    if not row:
        return None

    panchayat = db.execute(
        "SELECT * FROM panchayats WHERE code = ?",
        (row['lgd_code'],)
    ).fetchone()
    if not panchayat:
        return None

    result = dict(row)
    result['panchayat'] = panchayat
    result['panchayat_id'] = panchayat['id']
    return result


def valid_location_key(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and not any(
        character.isspace() for character in value
    )


def location_filter_panchayat_ids(db, state_id, district_id, taluk_id, gram_panchayat_id):
    """Resolve an optional location filter to canonical legacy Panchayat IDs."""
    if not any((district_id, taluk_id, gram_panchayat_id)):
        return None
    state_id = state_id or 'karnataka'
    if not valid_location_key(state_id) or not valid_location_key(district_id):
        abort(400, description="A valid state and district are required for location filtering.")
    state = db.execute(
        "SELECT id FROM states WHERE id = ? AND name = 'Karnataka' AND active = 1",
        (state_id,)
    ).fetchone()
    if not state:
        abort(400, description="The selected state is not available.")
    district = db.execute(
        "SELECT id FROM districts WHERE id = ? AND state_id = ? AND active = 1",
        (district_id, state_id)
    ).fetchone()
    if not district:
        abort(400, description="The selected district does not belong to the selected state.")
    if taluk_id and not valid_location_key(taluk_id):
        abort(400, description="A valid taluk is required.")
    if gram_panchayat_id and not valid_location_key(gram_panchayat_id):
        abort(400, description="A valid Gram Panchayat is required.")

    if taluk_id:
        taluk = db.execute(
            "SELECT id FROM taluks WHERE id = ? AND district_id = ? AND active = 1",
            (taluk_id, district_id)
        ).fetchone()
        if not taluk:
            abort(400, description="The selected taluk does not belong to the selected district.")
    elif gram_panchayat_id:
        abort(400, description="Select a taluk before selecting a Gram Panchayat.")

    if gram_panchayat_id:
        location = validate_location_hierarchy(
            db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        if not location:
            abort(400, description="The selected Gram Panchayat does not belong to this taluk.")
        return [location['panchayat_id']]

    rows = db.execute("""
        SELECT p.id
        FROM gram_panchayats gp
        JOIN taluks t ON t.id = gp.taluk_id
        JOIN districts d ON d.id = t.district_id
        JOIN panchayats p ON p.code = gp.lgd_code
        WHERE gp.active = 1 AND t.active = 1 AND d.active = 1
          AND d.state_id = ? AND d.id = ?
          AND (? = '' OR t.id = ?)
        ORDER BY p.id
    """, (state_id, district_id, taluk_id, taluk_id)).fetchall()
    return [row['id'] for row in rows]


def request_panchayat_filter(db, values):
    panchayat_ids = location_filter_panchayat_ids(
        db,
        values.get('state_id', 'karnataka').strip(),
        values.get('district_id', '').strip(),
        values.get('taluk_id', '').strip(),
        values.get('gram_panchayat_id', '').strip()
    )
    legacy_id = values.get('panchayat_id', '').strip()
    if not legacy_id:
        return panchayat_ids
    try:
        legacy_id = int(legacy_id)
    except ValueError:
        abort(400, description="A valid panchayat_id is required.")
    if not db.execute("SELECT id FROM panchayats WHERE id = ?", (legacy_id,)).fetchone():
        abort(400, description="The selected Gram Panchayat does not exist.")
    if panchayat_ids is not None and legacy_id not in panchayat_ids:
        abort(400, description="The selected Gram Panchayat does not match the location hierarchy.")
    return [legacy_id]

OFFLINE_SUBCATEGORIES = {
    'Village Problems': {
        'Roads', 'Streetlights', 'Drainage', 'Water Supply', 'Waste Management',
        'Electricity', 'Canal / Culvert', 'Public Toilet'
    },
    'School Problems': {
        'Drinking Water', 'Classroom & Infrastructure', 'Sanitation / Toilets',
        'Midday Meal', 'Teacher Availability', 'Playground / Sports'
    },
    'Health Problems': {
        'PHC / Dispensary Services', 'Medicine & Supplies', 'Doctor / Staff Availability',
        'Health Camp / Immunization', 'Sanitation & Vector Control'
    }
}
OFFLINE_STATUS_TRANSITIONS = {
    'Pending': {'Assigned', 'In Progress', 'Rejected'},
    'Assigned': {'In Progress', 'Rejected'},
    'In Progress': {'Resolved', 'Rejected'},
    'Resolved': set(),
    'Rejected': set()
}

def offline_json(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    return response

def offline_authorization(roles):
    if not g.user:
        return offline_json({'error': 'Authentication required.'}, 401)
    if g.user['role'] not in roles:
        return offline_json({'error': 'This offline operation is not permitted for your role.'}, 403)
    return None

def offline_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    canonical = str(parsed)
    return canonical if canonical == value.lower() else None

def offline_created_at(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat()

def offline_request_identity_matches(payload):
    user_id = payload.get('user_id')
    panchayat_id = payload.get('panchayat_id')
    return (
        type(user_id) is int
        and type(panchayat_id) is int
        and user_id == g.user['id']
        and panchayat_id == g.user['panchayat_id']
    )

def offline_payload_hash(payload):
    serialized = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(serialized.encode('utf-8')).hexdigest()

def complaint_offline_version(complaint):
    version_data = {
        key: complaint[key]
        for key in (
            'status', 'urgency', 'officer_action_notes', 'resolution_notes',
            'updated_at', 'assigned_officer_id'
        )
    }
    return hashlib.sha256(
        json.dumps(version_data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    ).hexdigest()

def parse_offline_coordinate(value, minimum, maximum):
    if value is None or value == '':
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError('Coordinates must be valid numbers.')
    if not math.isfinite(parsed) or parsed < minimum or parsed > maximum:
        raise ValueError('Coordinates are outside the valid range.')
    return parsed

def cleanup_upload(path):
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass

def detect_offline_image(data):
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg', '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png', '.png'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp', '.webp'
    return None, None

# -------------------------------------------------------------
# Auth Decorators
# -------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not g.user:
            flash("Please sign in to access this page.", "warning")
            return redirect(url_for('login', next=request.full_path))
        return f(*args, **kwargs)
    return decorated_function


def is_safe_local_redirect(target):
    if (
        not target
        or not target.startswith('/')
        or target.startswith('//')
        or '\\' in target
        or any(ord(char) < 32 or ord(char) == 127 for char in target)
    ):
        return False

    decoded_target = unquote(target)
    if decoded_target.startswith('//') or '\\' in decoded_target:
        return False

    parsed = urlsplit(target)
    return not parsed.scheme and not parsed.netloc


def complaint_visibility_filter():
    if not g.user:
        abort(401)
    if g.user['role'] == 'citizen':
        return ' AND c.citizen_id = ?', [g.user['id']]
    if g.user['role'] == 'officer':
        if not g.user['panchayat_id']:
            abort(403)
        return ' AND c.panchayat_id = ?', [g.user['panchayat_id']]
    if g.user['role'] == 'admin':
        return '', []
    abort(403)

def role_required(allowed_roles):
    if isinstance(allowed_roles, str):
        allowed_roles = [allowed_roles]
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not g.user:
                flash("Please sign in to continue.", "warning")
                return redirect(url_for('login', next=request.url))
            if g.user['role'] not in allowed_roles:
                flash("Access denied: You do not have permission for this section.", "danger")
                if g.user['role'] == 'citizen':
                    return redirect(url_for('citizen_dashboard'))
                elif g.user['role'] == 'officer':
                    return redirect(url_for('officer_dashboard'))
                elif g.user['role'] == 'admin':
                    return redirect(url_for('admin_dashboard'))
                return redirect(url_for('index'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# -------------------------------------------------------------
# Public Routes
# -------------------------------------------------------------
@app.route('/')
def index():
    cursor = g.db.cursor()
    # Stats
    cursor.execute("SELECT COUNT(*) FROM complaints")
    total_complaints = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM complaints WHERE status = 'Resolved'")
    resolved_complaints = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM development_projects")
    total_projects = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM health_camps
        WHERE status = 'Upcoming' AND date(camp_date) >= date('now')
    """)
    upcoming_camps = cursor.fetchone()[0]

    # Recent resolved complaints
    cursor.execute("""
        SELECT c.*, p.name as panchayat_name
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        WHERE c.status = 'Resolved'
        ORDER BY c.updated_at DESC
        LIMIT 4
    """)
    recent_resolved = cursor.fetchall()

    # Upcoming health camps
    cursor.execute("""
        SELECT h.*, p.name as panchayat_name
        FROM health_camps h
        JOIN panchayats p ON h.panchayat_id = p.id
        WHERE h.status = 'Upcoming' AND date(h.camp_date) >= date('now')
        ORDER BY h.camp_date ASC
        LIMIT 3
    """)
    featured_camps = cursor.fetchall()

    return render_template(
        'index.html',
        total_complaints=total_complaints,
        resolved_complaints=resolved_complaints,
        resolution_rate=int((resolved_complaints / total_complaints * 100)) if total_complaints else None,
        total_projects=total_projects,
        upcoming_camps=upcoming_camps,
        recent_resolved=recent_resolved,
        featured_camps=featured_camps
    )

@app.route('/track', methods=['GET', 'POST'])
def track_complaint_public():
    complaint = None
    logs = []
    tracking_id = request.args.get('tracking_id') or request.form.get('tracking_id', '').strip()
    if tracking_id:
        cursor = g.db.cursor()
        cursor.execute("""
            SELECT c.id, c.tracking_id, c.title, c.category, c.subcategory,
                   c.status, c.created_at, c.updated_at,
                   p.name as panchayat_name, p.district as panchayat_district
            FROM complaints c
            JOIN panchayats p ON c.panchayat_id = p.id
            WHERE c.tracking_id = ?
        """, (tracking_id,))
        complaint = cursor.fetchone()

        if complaint:
            cursor.execute("""
                SELECT cl.old_status, cl.new_status, cl.created_at
                FROM complaint_logs cl
                WHERE cl.complaint_id = ?
                ORDER BY cl.created_at ASC
            """, (complaint['id'],))
            logs = cursor.fetchall()
        else:
            flash(f"No grievance found with Tracking ID '{tracking_id}'. Please check and try again.", "warning")

    return render_template('track_public.html', complaint=complaint, logs=logs, tracking_id=tracking_id)

@app.route('/map')
@login_required
def public_map():
    cursor = g.db.cursor()
    panchayat_ids = request_panchayat_filter(g.db, request.args)
    category = request.args.get('category', '')
    status = request.args.get('status', '')
    scope_sql, scope_params = complaint_visibility_filter()

    query = """
        SELECT c.id, c.tracking_id, c.title, c.category, c.subcategory,
               c.status, c.urgency, c.latitude, c.longitude,
               c.location_address, c.panchayat_id,
               p.name as panchayat_name
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        WHERE c.latitude IS NOT NULL AND c.longitude IS NOT NULL
    """
    query += scope_sql
    params = list(scope_params)
    if panchayat_ids is not None:
        query += " AND c.panchayat_id IN ({})".format(
            ','.join('?' for _ in panchayat_ids) or 'NULL'
        )
        params.extend(panchayat_ids)
    if category:
        query += " AND c.category = ?"
        params.append(category)
    if status:
        query += " AND c.status = ?"
        params.append(status)

    cursor.execute(query, params)
    complaints = cursor.fetchall()

    return render_template(
        'map.html',
        complaints=complaints,
        selected_panchayat_id=panchayat_ids[0] if panchayat_ids and len(panchayat_ids) == 1 else None,
        selected_category=category,
        selected_status=status
    )

@app.route('/budget')
def public_budget():
    cursor = g.db.cursor()
    panchayat_ids = request_panchayat_filter(g.db, request.args)
    panchayat_id = panchayat_ids[0] if panchayat_ids and len(panchayat_ids) == 1 else None
    search_q = request.args.get('q', '').strip()
    
    if panchayat_ids is not None:
        query = """
            SELECT p.*,
                   (SELECT COUNT(*) FROM development_projects dp WHERE dp.panchayat_id = p.id) as project_count,
                   (SELECT SUM(sanctioned_amount) FROM development_projects dp WHERE dp.panchayat_id = p.id) as actual_sanctioned,
                   (SELECT SUM(expenditure_amount) FROM development_projects dp WHERE dp.panchayat_id = p.id) as actual_expenditure
            FROM panchayats p
            WHERE p.id IN ({})
        """.format(','.join('?' for _ in panchayat_ids) or 'NULL')
        cursor.execute(query, panchayat_ids)
        panchayats_summary = cursor.fetchall()
    elif search_q:
        query = """
            SELECT p.*,
                   (SELECT COUNT(*) FROM development_projects dp WHERE dp.panchayat_id = p.id) as project_count,
                   (SELECT SUM(sanctioned_amount) FROM development_projects dp WHERE dp.panchayat_id = p.id) as actual_sanctioned,
                   (SELECT SUM(expenditure_amount) FROM development_projects dp WHERE dp.panchayat_id = p.id) as actual_expenditure
            FROM panchayats p
            WHERE p.name LIKE ? OR p.code LIKE ? OR p.district LIKE ?
            ORDER BY p.name ASC
            LIMIT 20
        """
        cursor.execute(query, (f"%{search_q}%", f"%{search_q}%", f"%{search_q}%"))
        panchayats_summary = cursor.fetchall()
    else:
        query = """
            SELECT p.*,
                   COUNT(dp.id) as project_count,
                   COALESCE(SUM(dp.sanctioned_amount), 0) as actual_sanctioned,
                   COALESCE(SUM(dp.expenditure_amount), 0) as actual_expenditure
            FROM panchayats p
            JOIN development_projects dp ON dp.panchayat_id = p.id
            GROUP BY p.id
            ORDER BY project_count DESC, actual_sanctioned DESC
            LIMIT 15
        """
        cursor.execute(query)
        panchayats_summary = cursor.fetchall()

    # Get project records
    proj_query = """
        SELECT dp.*, p.name as panchayat_name
        FROM development_projects dp
        JOIN panchayats p ON dp.panchayat_id = p.id
    """
    params = []
    if panchayat_ids is not None:
        proj_query += " WHERE dp.panchayat_id IN ({})".format(
            ','.join('?' for _ in panchayat_ids) or 'NULL'
        )
        params.extend(panchayat_ids)
    proj_query += " ORDER BY dp.progress_percent DESC"
    
    cursor.execute(proj_query, params)
    projects = cursor.fetchall()

    # Category aggregates for Chart.js
    chart_query = """
        SELECT category, SUM(sanctioned_amount) as total_sanctioned, SUM(expenditure_amount) as total_spent
        FROM development_projects
    """
    if panchayat_ids is not None:
        chart_query += " WHERE panchayat_id IN ({})".format(
            ','.join('?' for _ in panchayat_ids) or 'NULL'
        )
    chart_query += " GROUP BY category"
    cursor.execute(chart_query, params)
    category_breakdown = cursor.fetchall()

    return render_template(
        'budget.html',
        panchayats_summary=panchayats_summary,
        projects=projects,
        category_breakdown=category_breakdown,
        selected_panchayat_id=panchayat_id,
        search_q=search_q
    )

@app.route('/schemes')
def public_schemes():
    cursor = g.db.cursor()
    category = request.args.get('category', '')
    search_q = request.args.get('q', '').strip()[:100]
    query = "SELECT * FROM government_schemes"
    params = []
    filters = []
    if category:
        filters.append("category = ?")
        params.append(category)
    if search_q:
        filters.append("scheme_name LIKE ?")
        params.append("%" + search_q + "%")
    if filters:
        query += " WHERE " + " AND ".join(filters)
    query += " ORDER BY scheme_name ASC"
    cursor.execute(query, params)
    schemes = [dict(row) for row in cursor.fetchall()]
    criterion_labels = {
        'min_age': 'Minimum age',
        'max_age': 'Maximum age',
        'occupations': 'Recorded occupations',
        'max_income': 'Maximum annual income',
        'gender': 'Gender',
        'landholding': 'Landholding',
        'housing': 'Housing'
    }
    for scheme in schemes:
        try:
            criteria = json.loads(scheme['eligibility_criteria_json'])
        except (TypeError, ValueError):
            criteria = None
        scheme['eligibility_conditions'] = [
            f"{criterion_labels.get(key, key)}: "
            + (', '.join(map(str, value)) if isinstance(value, list) else str(value))
            for key, value in criteria.items()
        ] if isinstance(criteria, dict) else []

    cursor.execute("SELECT DISTINCT category FROM government_schemes ORDER BY category ASC")
    categories = [r[0] for r in cursor.fetchall()]

    return render_template(
        'schemes.html',
        schemes=schemes,
        categories=categories,
        selected_category=category,
        search_q=search_q
    )

@app.route('/schemes/check', methods=['POST'])
def check_scheme_eligibility():
    if enforce_rate_limit('scheme-check', 20, 60):
        return jsonify({'error': 'Too many eligibility checks. Please try again shortly.'}), 429
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required.'}), 400
    try:
        age = int(data.get('age'))
        annual_income = float(data.get('annual_income'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Enter a valid age and annual household income.'}), 400
    occupation = data.get('occupation')
    gender = data.get('gender')
    landholding = data.get('landholding')
    housing = data.get('housing')
    if (
        age < 0 or age > 120
        or not math.isfinite(annual_income) or annual_income < 0
        or not all(isinstance(value, str) and value.strip() for value in (
            occupation, gender, landholding, housing
        ))
    ):
        return jsonify({'error': 'Complete all eligibility questions with valid values.'}), 400
    gemini_consent = data.get('gemini_consent') is True

    cursor = g.db.cursor()
    cursor.execute("SELECT * FROM government_schemes")
    all_schemes = cursor.fetchall()

    eligible = []
    partially_eligible = []
    supported_criteria = {
        'min_age', 'max_age', 'occupations', 'max_income',
        'gender', 'landholding', 'housing'
    }

    for scheme in all_schemes:
        criteria = json.loads(scheme['eligibility_criteria_json'])
        score = 0
        max_score = 0
        reasons = []
        matched_criteria = []

        if 'min_age' in criteria:
            max_score += 1
            if age >= criteria['min_age']:
                score += 1
                matched_criteria.append('min_age')
            else:
                reasons.append(f"Minimum age is {criteria['min_age']} according to the recorded criteria.")

        if 'max_age' in criteria:
            max_score += 1
            if age <= criteria['max_age']:
                score += 1
                matched_criteria.append('max_age')
            else:
                reasons.append(f"Maximum age is {criteria['max_age']} according to the recorded criteria.")

        if 'occupations' in criteria:
            max_score += 1
            occupations = criteria['occupations']
            if (
                'Any' in occupations
                or occupation.casefold() in {item.casefold() for item in occupations}
            ):
                score += 1
                matched_criteria.append('occupations')
            else:
                reasons.append("Recorded occupations: " + ', '.join(occupations))

        if 'max_income' in criteria:
            max_score += 1
            if annual_income <= criteria['max_income']:
                score += 1
                matched_criteria.append('max_income')
            else:
                reasons.append(
                    f"Income is above the recorded maximum of ₹{criteria['max_income']:,.0f}."
                )

        if 'gender' in criteria:
            max_score += 1
            if criteria['gender'].casefold() == gender.casefold():
                score += 1
                matched_criteria.append('gender')
            else:
                reasons.append("Recorded gender criterion: " + criteria['gender'])

        if 'landholding' in criteria:
            max_score += 1
            landholdings = criteria['landholding']
            if landholding.casefold() in {item.casefold() for item in landholdings}:
                score += 1
                matched_criteria.append('landholding')
            else:
                reasons.append("Recorded landholding criteria: " + ', '.join(landholdings))

        if 'housing' in criteria:
            max_score += 1
            if criteria['housing'].casefold() == housing.casefold():
                score += 1
                matched_criteria.append('housing')
            else:
                reasons.append("Recorded housing criterion: " + criteria['housing'])

        unknown_criteria = sorted(set(criteria) - supported_criteria)
        if unknown_criteria:
            reasons.append(
                "This tool cannot assess recorded criteria: "
                + ', '.join(unknown_criteria)
            )

        match_pct = int((score / max_score) * 100) if max_score else 0
        if not criteria:
            assessment = 'insufficient_recorded_criteria'
            reasons.append("No structured eligibility criteria are recorded.")
        elif unknown_criteria:
            assessment = 'cannot_assess_all_criteria'
        elif score == max_score:
            assessment = 'all_recorded_criteria_match'
        elif score > 0:
            assessment = 'some_recorded_criteria_match'
        else:
            assessment = 'recorded_criteria_do_not_match'

        item = {
            'id': scheme['id'],
            'scheme_name': scheme['scheme_name'],
            'ministry': scheme['ministry'],
            'category': scheme['category'],
            'description': scheme['description'],
            'benefits': scheme['benefits'],
            'documents_required': scheme['documents_required'],
            'apply_url_or_guidance': scheme['apply_url_or_guidance'],
            'match_pct': match_pct,
            'reasons': reasons,
            'matched_criteria': matched_criteria,
            'assessment': assessment,
            'source': None,
            'verified_at': None
        }

        if assessment == 'all_recorded_criteria_match':
            eligible.append(item)
        else:
            partially_eligible.append(item)

    eligible.sort(key=lambda item: item['match_pct'], reverse=True)
    partially_eligible.sort(key=lambda item: item['match_pct'], reverse=True)

    response_data = {
        'eligible': eligible,
        'partially_eligible': partially_eligible,
        'total_evaluated': len(all_schemes),
        'ai_explanation_status': 'not_requested'
    }
    if gemini_consent and not (eligible or partially_eligible):
        response_data['ai_explanation_status'] = 'insufficient_data'
    elif gemini_consent:
        compared_schemes = eligible + partially_eligible
        comparison_summary = [
            {
                'scheme_id': item['id'],
                'matched_criteria': item['matched_criteria'],
                'unmatched_criteria': item['reasons'],
                'assessment': item['assessment']
            }
            for item in compared_schemes
        ]
        scheme_rules = []
        for item, scheme in zip(compared_schemes, all_schemes):
            if item['id'] != scheme['id']:
                scheme = next(row for row in all_schemes if row['id'] == item['id'])
            try:
                criteria = json.loads(scheme['eligibility_criteria_json'])
            except (TypeError, ValueError):
                criteria = {}
            scheme_rules.append({
                'id': item['id'],
                'scheme_name': item['scheme_name'],
                'category': item['category'],
                'recorded_criteria': criteria
            })
        try:
            ai_result = explain_scheme_matches(comparison_summary, scheme_rules)
            explanations = ai_result['explanations']
            for item in compared_schemes:
                item['ai_explanation'] = explanations.get(item['id'])
            response_data['ai_explanation_status'] = 'complete'
            record_ai_analysis(
                'scheme_explanation', 'complete',
                actor_user_id=g.user['id'] if g.user else None,
                panchayat_id=g.user['panchayat_id'] if g.user else None,
                result={'explanations': explanations, 'model': ai_result['model'],
                        'total_tokens': ai_result['total_tokens']}
            )
        except AIUnavailableError:
            response_data['ai_explanation_status'] = 'unavailable'
            record_ai_analysis(
                'scheme_explanation', 'unavailable',
                actor_user_id=g.user['id'] if g.user else None,
                panchayat_id=g.user['panchayat_id'] if g.user else None
            )
        except AIProviderError:
            response_data['ai_explanation_status'] = 'error'
            record_ai_analysis(
                'scheme_explanation', 'error',
                actor_user_id=g.user['id'] if g.user else None,
                panchayat_id=g.user['panchayat_id'] if g.user else None
            )
        g.db.commit()
    return jsonify(response_data)

@app.route('/schools')
def public_schools():
    cursor = g.db.cursor()
    panchayat_ids = request_panchayat_filter(g.db, request.args)
    search_q = request.args.get('q', '').strip()[:100]

    query = """
        SELECT s.*, p.name as panchayat_name,
               (SELECT AVG((f.food_quality_rating + f.cleanliness_rating) / 2.0)
                FROM citizen_school_meal_feedback f
                WHERE f.school_id = s.id) AS citizen_feedback_rating
        FROM schools s
        JOIN panchayats p ON s.panchayat_id = p.id
    """
    school_params = []
    filters = []
    if panchayat_ids is not None:
        filters.append("s.panchayat_id IN ({})".format(
            ','.join('?' for _ in panchayat_ids) or 'NULL'
        ))
        school_params.extend(panchayat_ids)
    if search_q:
        filters.append("s.school_name LIKE ?")
        school_params.append('%' + search_q + '%')
    if filters:
        query += " WHERE " + " AND ".join(filters)
    query += " ORDER BY s.school_name ASC"

    cursor.execute(query, school_params)
    schools = cursor.fetchall()

    meal_query = """
        SELECT m.*, s.school_name, p.name as panchayat_name
        FROM midday_meal_logs m
        JOIN schools s ON m.school_id = s.id
        JOIN panchayats p ON s.panchayat_id = p.id
    """
    meal_filters = []
    meal_params = []
    if panchayat_ids is not None:
        meal_filters.append("s.panchayat_id IN ({})".format(
            ','.join('?' for _ in panchayat_ids) or 'NULL'
        ))
        meal_params.extend(panchayat_ids)
    if search_q:
        meal_filters.append("s.school_name LIKE ?")
        meal_params.append('%' + search_q + '%')
    if meal_filters:
        meal_query += " WHERE " + " AND ".join(meal_filters)
    meal_query += " ORDER BY m.date DESC, m.id DESC LIMIT 10"

    cursor.execute(meal_query, meal_params)
    meals = cursor.fetchall()

    feedback_meals = []
    if g.user and g.user['role'] == 'citizen' and g.user['panchayat_id']:
        cursor.execute("""
            SELECT m.id, m.date, s.id AS school_id, s.school_name
            FROM midday_meal_logs m
            JOIN schools s ON s.id = m.school_id
            WHERE s.panchayat_id = ?
            ORDER BY m.date DESC, m.id DESC
            LIMIT 20
        """, (g.user['panchayat_id'],))
        feedback_meals = cursor.fetchall()

    return render_template(
        'schools.html',
        schools=schools,
        meals=meals,
        feedback_meals=feedback_meals,
        search_q=search_q,
        selected_panchayat_id=panchayat_ids[0] if panchayat_ids and len(panchayat_ids) == 1 else None
    )

@app.route('/health-camps')
def public_health_camps():
    cursor = g.db.cursor()
    panchayat_ids = request_panchayat_filter(g.db, request.args)

    query = """
        SELECT h.*, p.name as panchayat_name,
               (SELECT COUNT(*) FROM health_camp_registrations r
                WHERE r.camp_id = h.id AND r.registration_status = 'Registered') as registered_count,
               (SELECT r.id FROM health_camp_registrations r
                WHERE r.camp_id = h.id AND r.citizen_id = ?
                  AND r.registration_status = 'Registered'
                ORDER BY r.id DESC LIMIT 1) AS my_registration_id
        FROM health_camps h
        JOIN panchayats p ON h.panchayat_id = p.id
        WHERE h.status = 'Upcoming' AND date(h.camp_date) >= date('now')
    """
    params = [
        g.user['id'] if g.user and g.user['role'] == 'citizen' else -1
    ]
    if panchayat_ids is not None:
        query += " AND h.panchayat_id IN ({})".format(
            ','.join('?' for _ in panchayat_ids) or 'NULL'
        )
        params.extend(panchayat_ids)
    query += " ORDER BY h.camp_date ASC"

    cursor.execute(query, params)
    camps = cursor.fetchall()

    return render_template(
        'health_camps.html',
        camps=camps,
        selected_panchayat_id=panchayat_ids[0] if panchayat_ids and len(panchayat_ids) == 1 else None
    )

# -------------------------------------------------------------
# Authentication Routes
# -------------------------------------------------------------
@app.route('/api/health/supabase')
def supabase_health():
    return jsonify(supabase_service.health())


@app.route('/api/locations/states')
def location_states():
    rows = g.db.execute("""
        SELECT id, name
        FROM states
        WHERE active = 1 AND name = 'Karnataka'
        ORDER BY name
    """).fetchall()
    return jsonify([dict(row) for row in rows])


@app.route('/api/locations/districts')
def location_districts():
    state_id = request.args.get('state_id', 'karnataka').strip()
    if not valid_location_key(state_id):
        return jsonify({'error': 'A valid state_id is required.'}), 400
    state = g.db.execute(
        "SELECT id FROM states WHERE id = ? AND active = 1 AND name = 'Karnataka'",
        (state_id,)
    ).fetchone()
    if not state:
        return jsonify({'error': 'State not found.'}), 404
    rows = g.db.execute("""
        SELECT d.id, d.name
        FROM districts d
        WHERE d.active = 1 AND d.state_id = ?
        ORDER BY d.name
    """, (state_id,)).fetchall()
    return jsonify([dict(row) for row in rows])


@app.route('/api/locations/taluks')
def location_taluks():
    district_id = request.args.get('district_id', '').strip()
    if not valid_location_key(district_id):
        return jsonify({'error': 'A valid district_id is required.'}), 400
    district = g.db.execute("""
        SELECT d.id
        FROM districts d JOIN states s ON s.id = d.state_id
        WHERE d.id = ? AND d.active = 1 AND s.active = 1 AND s.name = 'Karnataka'
    """, (district_id,)).fetchone()
    if not district:
        return jsonify({'error': 'District not found.'}), 404
    rows = g.db.execute("""
        SELECT t.id, t.name
        FROM taluks t
        JOIN districts d ON d.id = t.district_id
        WHERE t.active = 1 AND d.active = 1 AND t.district_id = ?
        ORDER BY t.name
    """, (district_id,)).fetchall()
    return jsonify([dict(row) for row in rows])


@app.route('/api/locations/gram-panchayats')
def location_gram_panchayats():
    taluk_id = request.args.get('taluk_id', '').strip()
    if not valid_location_key(taluk_id):
        return jsonify({'error': 'A valid taluk_id is required.'}), 400
    taluk = g.db.execute("""
        SELECT t.id
        FROM taluks t
        JOIN districts d ON d.id = t.district_id
        JOIN states s ON s.id = d.state_id
        WHERE t.id = ? AND t.active = 1 AND d.active = 1
          AND s.active = 1 AND s.name = 'Karnataka'
    """, (taluk_id,)).fetchone()
    if not taluk:
        return jsonify({'error': 'Taluk not found.'}), 404
    rows = g.db.execute("""
        SELECT gp.id, gp.name, gp.lgd_code, p.id AS panchayat_id
        FROM gram_panchayats gp
        JOIN taluks t ON t.id = gp.taluk_id
        JOIN panchayats p ON p.code = gp.lgd_code
        WHERE gp.active = 1 AND t.active = 1 AND gp.taluk_id = ?
        ORDER BY gp.name
    """, (taluk_id,)).fetchall()
    return jsonify([dict(row) for row in rows])


@app.route('/login', methods=['GET', 'POST'])
def login():
    if g.user:
        if g.user['role'] == 'citizen':
            return redirect(url_for('citizen_dashboard'))
        elif g.user['role'] == 'officer':
            return redirect(url_for('officer_dashboard'))
        elif g.user['role'] == 'admin':
            return redirect(url_for('admin_dashboard'))

    if request.method == 'POST':
        if enforce_rate_limit('login', 10, 900):
            flash("Too many sign-in attempts. Please wait before trying again.", "warning")
            return render_template('auth/login.html'), 429
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        cursor = g.db.cursor()
        cursor.execute("SELECT * FROM users WHERE LOWER(email) = ?", (email,))
        user = cursor.fetchone()

        if user and check_password_hash(user['password_hash'], password):
            if str(user['account_status'] or '').lower() != 'active':
                flash("This account is inactive. Contact an administrator for assistance.", "danger")
                return render_template('auth/login.html'), 403
            session.permanent = True
            session['user_id'] = user['id']
            session['role'] = user['role']
            session['session_version'] = user['session_version']
            flash(f"Welcome back, {user['name']}!", "success")
            
            next_page = request.args.get('next')
            if is_safe_local_redirect(next_page):
                return redirect(next_page)

            if user['role'] == 'citizen':
                return redirect(url_for('citizen_dashboard'))
            elif user['role'] == 'officer':
                return redirect(url_for('officer_dashboard'))
            elif user['role'] == 'admin':
                return redirect(url_for('admin_dashboard'))
            return redirect(url_for('index'))
        else:
            flash("Invalid email or password. Please try again.", "danger")

    return render_template('auth/login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    if g.user:
        return redirect(url_for('index'))

    if request.method == 'POST':
        if enforce_rate_limit('registration', 5, 3600):
            flash("Too many registration attempts. Please try again later.", "warning")
            return render_template('auth/register.html'), 429
        name = ' '.join(request.form.get('name', '').split())
        email = request.form.get('email', '').strip().lower()
        phone = request.form.get('phone', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        state_id = request.form.get('state_id', '').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()
        village_name = request.form.get('village_name', '').strip()
        address = request.form.get('address', '').strip()
        terms_accepted = request.form.get('terms') == 'on'

        if not all((name, email, phone, password, confirm_password, state_id, district_id, taluk_id, gram_panchayat_id, village_name, address)):
            flash("Please fill in all required fields.", "warning")
            return redirect(url_for('register'))
        if not valid_person_name(name):
            flash("Enter a valid full name using letters only. Spaces, hyphens, apostrophes, and periods are allowed.", "warning")
            return redirect(url_for('register'))
        if not re.fullmatch(r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$', email):
            flash("Enter a valid email address.", "warning")
            return redirect(url_for('register'))
        if not re.fullmatch(r'[6-9]\d{9}', phone):
            flash("Enter a valid Indian 10-digit mobile number.", "warning")
            return redirect(url_for('register'))
        if len(password) < 8 or not re.search(r'[A-Z]', password) or not re.search(r'[a-z]', password) or not re.search(r'\d', password):
            flash("Password must be at least 8 characters and include uppercase, lowercase, and a number.", "warning")
            return redirect(url_for('register'))
        if password != confirm_password:
            flash("Password and confirm password do not match.", "warning")
            return redirect(url_for('register'))
        if not terms_accepted:
            flash("You must accept the terms and conditions.", "warning")
            return redirect(url_for('register'))

        cursor = g.db.cursor()
        cursor.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,))
        if cursor.fetchone():
            flash("An account with this email address already exists. Please sign in.", "warning")
            return redirect(url_for('login'))
        cursor.execute("SELECT id FROM users WHERE phone = ?", (phone,))
        if cursor.fetchone():
            flash("An account with this mobile number already exists. Please sign in.", "warning")
            return redirect(url_for('login'))

        location = validate_location_hierarchy(
            g.db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        if not location:
            flash("The selected administrative location is invalid or inactive.", "danger")
            return redirect(url_for('register'))

        panchayat_id = location['panchayat_id']

        supabase_result = supabase_service.sign_up_citizen(
            email,
            password,
            {
                "full_name": name,
                "mobile_number": phone,
                "role": "citizen"
            },
        )
        if supabase_result.get("configured") and not supabase_result.get("created"):
            flash("Supabase rejected this registration. " + supabase_result.get("error", "Please verify email settings."), "danger")
            return redirect(url_for('register'))

        pwd_hash = generate_password_hash(password)
        cursor.execute("""
            INSERT INTO users (
                name, email, password_hash, role, phone, panchayat_id, address,
                village_name, residential_address, account_status,
                state_id, district_id, taluk_id, gram_panchayat_id
            )
            VALUES (?, ?, ?, 'citizen', ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
        """, (
            name, email, pwd_hash, phone, panchayat_id, address,
            village_name, address, state_id, district_id, taluk_id, gram_panchayat_id
        ))
        g.db.commit()

        new_user_id = cursor.lastrowid

        # Send welcome notification
        notification_service.send_notification(
            user_id=new_user_id,
            title="Welcome to SmartGram!",
            message="Your citizen account has been created. You can now report village issues, track development, and access schemes.",
            link="/citizen/dashboard",
            notification_type="success"
        )

        if supabase_result.get("configured") and supabase_result.get("created"):
            flash("Registration successful. If email verification is enabled, verify your email before signing in.", "success")
            return redirect(url_for('login'))

        session['user_id'] = new_user_id
        session['role'] = 'citizen'
        session['session_version'] = 0
        flash("Registration successful! Welcome to SmartGram.", "success")
        return redirect(url_for('citizen_dashboard'))

    return render_template('auth/register.html')

@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash("You have been signed out successfully.", "info")
    return redirect(url_for('index'))

# -------------------------------------------------------------
# Citizen Routes
# -------------------------------------------------------------
@app.route('/citizen/dashboard')
@role_required('citizen')
def citizen_dashboard():
    cursor = g.db.cursor()
    citizen_id = g.user['id']
    cursor.execute("""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN status IN ('Pending', 'Assigned') THEN 1 ELSE 0 END) AS pending,
               SUM(CASE WHEN status = 'In Progress' THEN 1 ELSE 0 END) AS in_progress,
               SUM(CASE WHEN status = 'Resolved' THEN 1 ELSE 0 END) AS resolved
        FROM complaints
        WHERE citizen_id = ?
    """, (citizen_id,))
    stats = cursor.fetchone()

    tracking_query = request.args.get('tracking_id', '').strip()[:80]
    status_filter = request.args.get('status', '').strip()
    category_filter = request.args.get('category', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    valid_statuses = {'Pending', 'Assigned', 'In Progress', 'Resolved', 'Rejected'}
    valid_categories = {'Village Problems', 'School Problems', 'Health Problems'}
    if status_filter and status_filter not in valid_statuses:
        flash("The selected complaint status is not valid.", "warning")
        status_filter = ''
    if category_filter and category_filter not in valid_categories:
        flash("The selected complaint category is not valid.", "warning")
        category_filter = ''
    for field_name, value in (('start', date_from), ('end', date_to)):
        if value:
            try:
                datetime.strptime(value, '%Y-%m-%d')
            except ValueError:
                flash("Enter complaint dates in YYYY-MM-DD format.", "warning")
                if field_name == 'start':
                    date_from = ''
                else:
                    date_to = ''

    filters = ['c.citizen_id = ?']
    params = [citizen_id]
    if tracking_query:
        filters.append('c.tracking_id LIKE ?')
        params.append('%' + tracking_query + '%')
    if status_filter:
        filters.append('c.status = ?')
        params.append(status_filter)
    if category_filter:
        filters.append('c.category = ?')
        params.append(category_filter)
    if date_from:
        filters.append("date(c.created_at) >= date(?)")
        params.append(date_from)
    if date_to:
        filters.append("date(c.created_at) <= date(?)")
        params.append(date_to)
    cursor.execute("""
        SELECT r.*, h.camp_title, h.camp_date, h.start_time, h.venue, p.name as panchayat_name
        FROM health_camp_registrations r
        JOIN health_camps h ON r.camp_id = h.id
        JOIN panchayats p ON h.panchayat_id = p.id
        WHERE r.citizen_id = ?
        ORDER BY h.camp_date DESC, r.created_at DESC
        LIMIT 20
    """, (citizen_id,))
    my_camps = cursor.fetchall()

    cursor.execute("""
        SELECT c.*, p.name AS panchayat_name
        FROM complaints c
        JOIN panchayats p ON p.id = c.panchayat_id
        WHERE %s
        ORDER BY c.created_at DESC
        LIMIT 50
    """ % ' AND '.join(filters), params)
    my_complaints = cursor.fetchall()

    cursor.execute("""
        SELECT id, title, message, link, notification_type, is_read, created_at
        FROM notifications
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT 5
    """, (citizen_id,))
    latest_notifications = cursor.fetchall()

    cursor.execute("""
        SELECT h.id, h.camp_title, h.camp_date, h.start_time, h.end_time,
               h.venue, h.max_registrations, p.name AS panchayat_name,
               (SELECT COUNT(*) FROM health_camp_registrations r
                WHERE r.camp_id = h.id AND r.registration_status = 'Registered') AS registered_count
        FROM health_camps h
        JOIN panchayats p ON p.id = h.panchayat_id
        WHERE h.panchayat_id = ? AND h.status = 'Upcoming'
          AND date(h.camp_date) >= date('now')
          AND h.max_registrations > (
              SELECT COUNT(*) FROM health_camp_registrations r
              WHERE r.camp_id = h.id AND r.registration_status = 'Registered'
          )
        ORDER BY h.camp_date ASC
        LIMIT 3
    """, (g.user['panchayat_id'],))
    upcoming_camps = cursor.fetchall()

    return render_template(
        'citizen/dashboard.html',
        my_complaints=my_complaints,
        my_camps=my_camps,
        latest_notifications=latest_notifications,
        upcoming_camps=upcoming_camps,
        total=stats['total'] or 0,
        resolved=stats['resolved'] or 0,
        in_progress=stats['in_progress'] or 0,
        pending=stats['pending'] or 0,
        tracking_query=tracking_query,
        status_filter=status_filter,
        category_filter=category_filter,
        date_from=date_from,
        date_to=date_to
    )

@app.route('/citizen/profile', methods=['GET', 'POST'])
@role_required('citizen')
def citizen_profile():
    if request.method == 'POST':
        if enforce_rate_limit('profile-update', 10, 900):
            flash("Too many profile updates. Please try again later.", "warning")
            return redirect(url_for('citizen_profile'))

        name = ' '.join(request.form.get('name', '').split())
        email = request.form.get('email', '').strip().lower()
        phone = request.form.get('phone', '').strip()
        village_name = request.form.get('village_name', '').strip()
        address = request.form.get('address', '').strip()
        state_id = request.form.get('state_id', '').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()

        if not all((name, email, phone, village_name, address)):
            flash("Name, email, mobile number, village, and address are required.", "warning")
            return redirect(url_for('citizen_profile'))
        if not valid_person_name(name):
            flash("Enter a valid full name.", "warning")
            return redirect(url_for('citizen_profile'))
        if not re.fullmatch(
            r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$',
            email
        ):
            flash("Enter a valid email address.", "warning")
            return redirect(url_for('citizen_profile'))
        if not re.fullmatch(r'[6-9]\d{9}', phone):
            flash("Enter a valid Indian 10-digit mobile number.", "warning")
            return redirect(url_for('citizen_profile'))
        if len(village_name) > 100 or len(address) > 500:
            flash("Village or address text is too long.", "warning")
            return redirect(url_for('citizen_profile'))

        location = validate_location_hierarchy(
            g.db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        if not location:
            flash("Select a valid State, District, Taluk, and Gram Panchayat.", "danger")
            return redirect(url_for('citizen_profile'))

        cursor = g.db.cursor()
        cursor.execute(
            "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?",
            (email, g.user['id'])
        )
        if cursor.fetchone():
            flash("That email address is already associated with another account.", "warning")
            return redirect(url_for('citizen_profile'))
        cursor.execute(
            "SELECT id FROM users WHERE phone = ? AND id != ?",
            (phone, g.user['id'])
        )
        if cursor.fetchone():
            flash("That mobile number is already associated with another account.", "warning")
            return redirect(url_for('citizen_profile'))

        cursor.execute("""
            UPDATE users
            SET name = ?, email = ?, phone = ?, village_name = ?,
                address = ?, residential_address = ?, state_id = ?,
                district_id = ?, taluk_id = ?, gram_panchayat_id = ?,
                panchayat_id = ?
            WHERE id = ? AND role = 'citizen'
        """, (
            name, email, phone, village_name, address, address,
            state_id, district_id, taluk_id, gram_panchayat_id,
            location['panchayat_id'], g.user['id']
        ))
        g.db.commit()
        flash("Your profile and registered location were updated.", "success")
        return redirect(url_for('citizen_profile'))

    return render_template('citizen/profile.html')

@app.route('/citizen/profile/password', methods=['POST'])
@role_required('citizen')
def citizen_change_password():
    if enforce_rate_limit('password-change', 5, 900):
        flash("Too many password change attempts. Please try again later.", "warning")
        return redirect(url_for('citizen_profile'))

    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if not check_password_hash(g.user['password_hash'], current_password):
        flash("Your current password is incorrect.", "danger")
        return redirect(url_for('citizen_profile'))
    if (
        len(new_password) < 8
        or not re.search(r'[A-Z]', new_password)
        or not re.search(r'[a-z]', new_password)
        or not re.search(r'\d', new_password)
    ):
        flash("New password must be at least 8 characters and include uppercase, lowercase, and a number.", "warning")
        return redirect(url_for('citizen_profile'))
    if new_password != confirm_password:
        flash("New password and confirmation do not match.", "warning")
        return redirect(url_for('citizen_profile'))

    g.db.execute(
        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ? AND role = 'citizen'",
        (generate_password_hash(new_password), g.user['id'])
    )
    g.db.commit()
    session['session_version'] = g.user['session_version'] + 1
    flash("Your password was changed successfully.", "success")
    return redirect(url_for('citizen_profile'))

@app.route('/citizen/submit-complaint', methods=['GET', 'POST'])
@role_required('citizen')
def submit_complaint():
    if request.method == 'POST':
        if enforce_rate_limit('complaint-submit', 5, 3600):
            flash("You have reached the complaint submission limit. Please try again later.", "warning")
            return redirect(url_for('submit_complaint'))
        category = request.form.get('category', '').strip()
        subcategory = request.form.get('subcategory', '').strip()
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        panchayat_id = request.form.get('panchayat_id', type=int)
        state_id = request.form.get('state_id', 'karnataka').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()

        if any(key in request.form for key in ('state_id', 'district_id', 'taluk_id', 'gram_panchayat_id')):
            location = validate_location_hierarchy(
                g.db, state_id, district_id, taluk_id, gram_panchayat_id
            )
            if not location:
                flash("The selected district, taluk, and Gram Panchayat combination is invalid.", "danger")
                return redirect(url_for('submit_complaint'))
            if panchayat_id and panchayat_id != location['panchayat_id']:
                flash("The selected Gram Panchayat does not match the location selection.", "danger")
                return redirect(url_for('submit_complaint'))
            panchayat_id = location['panchayat_id']
        elif panchayat_id:
            if not g.db.execute(
                "SELECT id FROM panchayats WHERE id = ?", (panchayat_id,)
            ).fetchone():
                flash("The selected Gram Panchayat is invalid.", "danger")
                return redirect(url_for('submit_complaint'))
        else:
            panchayat_id = g.user['panchayat_id']
        if not g.user['panchayat_id'] or panchayat_id != g.user['panchayat_id']:
            flash("Complaints must be filed under your registered Gram Panchayat.", "danger")
            return redirect(url_for('submit_complaint'))
        village_locality = request.form.get('village_locality', '').strip()
        landmark = request.form.get('location_address', '').strip()
        location_address = ' · '.join(
            value for value in (
                f"Locality: {village_locality}" if village_locality else '',
                f"Landmark: {landmark}" if landmark else ''
            ) if value
        )
        latitude_text = request.form.get('latitude', '').strip()
        longitude_text = request.form.get('longitude', '').strip()
        voice_recorded = 1 if request.form.get('voice_recorded') == 'true' else 0

        if (
            category not in COMPLAINT_SUBCATEGORIES
            or subcategory not in COMPLAINT_SUBCATEGORIES.get(category, set())
            or len(title) < 5
            or len(title) > 160
            or len(description) < 20
            or len(description) > 5000
            or len(village_locality) > 100
            or len(landmark) > 300
            or not panchayat_id
        ):
            flash("Check the complaint category, title, description, and location details.", "danger")
            return redirect(url_for('submit_complaint'))

        if bool(latitude_text) != bool(longitude_text):
            flash("Provide both GPS coordinates or leave both blank.", "warning")
            return redirect(url_for('submit_complaint'))
        latitude = longitude = None
        if latitude_text and longitude_text:
            try:
                latitude, longitude = float(latitude_text), float(longitude_text)
            except ValueError:
                flash("GPS coordinates must be valid numbers.", "warning")
                return redirect(url_for('submit_complaint'))
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                flash("GPS coordinates are outside the valid range.", "warning")
                return redirect(url_for('submit_complaint'))

        photo_filename = None
        if 'photo' in request.files:
            try:
                photo_filename = store_private_image(request.files['photo'], 'complaint')
            except ValueError as error:
                flash(str(error), "warning")
                return redirect(url_for('submit_complaint'))

        ai_requested = request.form.get('ai_analysis_consent') == 'true'
        ai_res = None
        ai_status = 'not_requested'
        if ai_requested:
            try:
                ai_res = classify_complaint_ai(title, description, category)
                ai_status = 'complete'
            except AIUnavailableError:
                ai_status = 'unavailable'
            except AIProviderError:
                ai_status = 'error'

        ai_category = ai_res.get('category') if ai_res else None
        ai_confidence = ai_res.get('confidence') if ai_res else None
        ai_priority_score = ai_res.get('priority_score') if ai_res else None
        ai_summary = ai_res.get('problem_summary') if ai_res else None
        urgency = ai_res.get('urgency') if ai_res else 'Medium'
        urgency_source = 'Gemini' if ai_res else 'Unassessed'

        tracking_id = f"SG-{datetime.now().year}-{uuid.uuid4().hex[:10].upper()}"

        # Assign officer for the panchayat if available
        cursor = g.db.cursor()
        cursor.execute("SELECT id FROM users WHERE role = 'officer' AND panchayat_id = ? LIMIT 1", (panchayat_id,))
        officer = cursor.fetchone()
        assigned_officer_id = officer[0] if officer else None
        initial_status = 'Assigned' if assigned_officer_id else 'Pending'

        try:
            cursor.execute("""
                INSERT INTO complaints (
                    tracking_id, citizen_id, panchayat_id, category, subcategory, title, description,
                    voice_recorded, status, urgency, urgency_source, ai_predicted_category, ai_confidence, ai_priority_score,
                    ai_summary, ai_source, location_address, latitude, longitude, photo_url, assigned_officer_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                tracking_id, g.user['id'], panchayat_id, category, subcategory, title, description,
                voice_recorded, initial_status, urgency, urgency_source, ai_category, ai_confidence,
                ai_priority_score, ai_summary, ai_res.get('source') if ai_res else None,
                location_address, latitude, longitude,
                photo_filename, assigned_officer_id
            ))
            complaint_id = cursor.lastrowid

            cursor.execute("""
                INSERT INTO complaint_logs (complaint_id, action_by_user_id, old_status, new_status, notes)
                VALUES (?, ?, NULL, ?, ?)
            """, (
                complaint_id, g.user['id'], initial_status,
                "Grievance submitted through the SmartGram citizen portal."
                + (" Gemini triage was recorded for officer review." if ai_res else "")
            ))
            record_ai_analysis(
                'complaint_classification', ai_status, panchayat_id=panchayat_id,
                actor_user_id=g.user['id'], related_type='complaint',
                related_id=complaint_id, result=ai_res,
                confidence=ai_confidence
            )
            g.db.commit()
        except sqlite3.DatabaseError:
            g.db.rollback()
            if photo_filename:
                photo_path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], photo_filename)
                if os.path.exists(photo_path):
                    os.remove(photo_path)
            raise

        # Send notifications
        notification_service.notify_complaint_submission(
            citizen_user=g.user,
            complaint_id=complaint_id,
            tracking_id=tracking_id,
            panchayat_id=panchayat_id,
            category=category,
            title=title
        )

        flash(f"Complaint submitted successfully! Your Tracking ID is {tracking_id}.", "success")
        if ai_requested and ai_status != 'complete':
            flash(
                "Gemini analysis is unavailable. Your complaint was saved without an AI classification.",
                "warning"
            )
        return redirect(url_for('view_complaint', complaint_id=complaint_id))

    return render_template('citizen/submit_complaint.html')

@app.route('/complaint/<int:complaint_id>')
@login_required
def view_complaint(complaint_id):
    cursor = g.db.cursor()
    cursor.execute("""
        SELECT c.*, p.name as panchayat_name, p.district as panchayat_district,
               u.name as citizen_name, u.phone as citizen_phone, u.email as citizen_email,
               off.name as officer_name
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        JOIN users u ON c.citizen_id = u.id
        LEFT JOIN users off ON c.assigned_officer_id = off.id
        WHERE c.id = ?
    """, (complaint_id,))
    complaint = cursor.fetchone()

    if not complaint:
        flash("Grievance record not found.", "danger")
        return redirect(url_for('index'))

    # Access control: Citizens can only see their own complaints, Officers can only see their Panchayat's complaints, Admin sees all
    if g.user['role'] == 'citizen' and complaint['citizen_id'] != g.user['id']:
        flash("Access denied: You can only view your own complaints.", "danger")
        return redirect(url_for('citizen_dashboard'))
    elif g.user['role'] == 'officer' and complaint['panchayat_id'] != g.user['panchayat_id']:
        flash("Access denied: This complaint is assigned to another Gram Panchayat.", "danger")
        return redirect(url_for('officer_dashboard'))

    if g.user['role'] == 'citizen':
        cursor.execute("""
            SELECT old_status, new_status, created_at, citizen_response
            FROM complaint_logs
            WHERE complaint_id = ?
            ORDER BY created_at ASC, id ASC
        """, (complaint_id,))
    else:
        cursor.execute("""
            SELECT cl.*, u.name as action_by_name, u.role as action_by_role
            FROM complaint_logs cl
            JOIN users u ON cl.action_by_user_id = u.id
            WHERE cl.complaint_id = ?
            ORDER BY cl.created_at ASC, cl.id ASC
        """, (complaint_id,))
    logs = cursor.fetchall()

    cursor.execute("""
        SELECT id, content_type, file_size
        FROM complaint_attachments
        WHERE complaint_id = ?
        ORDER BY id ASC
    """, (complaint_id,))
    offline_attachments = cursor.fetchall()
    image_analysis = cursor.execute("""
        SELECT result_json, status, created_at
        FROM ai_analysis
        WHERE analysis_type = 'image_inspection'
          AND related_type = 'complaint' AND related_id = ?
        ORDER BY created_at DESC, id DESC LIMIT 1
    """, (complaint_id,)).fetchone()
    if image_analysis and image_analysis['result_json']:
        image_analysis = dict(image_analysis)
        image_analysis['result'] = json.loads(image_analysis['result_json'])
    classification_analysis = cursor.execute("""
        SELECT result_json
        FROM ai_analysis
        WHERE analysis_type = 'complaint_classification'
          AND related_type = 'complaint' AND related_id = ?
          AND status = 'complete'
        ORDER BY created_at DESC, id DESC LIMIT 1
    """, (complaint_id,)).fetchone()
    if classification_analysis and classification_analysis['result_json']:
        classification_analysis = json.loads(classification_analysis['result_json'])

    return render_template(
        'citizen/track_complaint.html',
        complaint=complaint,
        logs=logs,
        offline_attachments=offline_attachments,
        image_analysis=image_analysis,
        classification_analysis=classification_analysis
    )

@app.route('/complaint/<int:complaint_id>/media/<media_type>')
@login_required
def complaint_media(complaint_id, media_type):
    if media_type not in {'photo', 'resolution'}:
        abort(404)
    column = 'photo_url' if media_type == 'photo' else 'resolution_photo_url'
    row = g.db.execute(
        "SELECT citizen_id, panchayat_id, %s AS filename FROM complaints WHERE id = ?" % column,
        (complaint_id,)
    ).fetchone()
    if not row or not row['filename']:
        abort(404)
    if g.user['role'] == 'citizen' and row['citizen_id'] != g.user['id']:
        abort(404)
    if g.user['role'] == 'officer' and row['panchayat_id'] != g.user['panchayat_id']:
        abort(404)

    filename = os.path.basename(row['filename'])
    if filename != row['filename']:
        abort(404)
    private_path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
    legacy_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    path = private_path if os.path.isfile(private_path) else legacy_path
    if not os.path.isfile(path):
        abort(404)
    extension = os.path.splitext(filename)[1].lower()
    content_types = {
        '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
        '.png': 'image/png', '.webp': 'image/webp'
    }
    if extension not in content_types:
        abort(404)
    response = send_file(path, mimetype=content_types[extension], conditional=False)
    response.headers['Cache-Control'] = 'no-store, private, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/complaint/<int:complaint_id>/ai-image-analysis', methods=['POST'])
@role_required(['citizen', 'officer', 'admin'])
def analyze_complaint_image(complaint_id):
    complaint = g.db.execute("""
        SELECT id, citizen_id, panchayat_id, photo_url
        FROM complaints WHERE id = ?
    """, (complaint_id,)).fetchone()
    if not complaint:
        abort(404)
    if (
        (g.user['role'] == 'citizen' and complaint['citizen_id'] != g.user['id'])
        or (g.user['role'] == 'officer'
            and complaint['panchayat_id'] != g.user['panchayat_id'])
    ):
        abort(404)
    if not complaint['photo_url']:
        abort(404)
    if request.form.get('consent') != 'true':
        flash('Explicit consent is required before sending this image to Gemini.', 'warning')
        return redirect(url_for('view_complaint', complaint_id=complaint_id))
    if enforce_rate_limit('ai-image-inspection', 5, 3600):
        flash('Image analysis is rate-limited. Please try again later.', 'warning')
        return redirect(url_for('view_complaint', complaint_id=complaint_id))

    try:
        content, mime_type = read_validated_private_image(complaint['photo_url'])
        result = inspect_infrastructure_image(content, mime_type)
        status = 'complete'
    except AIUnavailableError:
        result, status = None, 'unavailable'
    except ValueError:
        result, status = None, 'invalid_input'
    except AIProviderError:
        result, status = None, 'error'

    record_ai_analysis(
        'image_inspection', status, panchayat_id=complaint['panchayat_id'],
        actor_user_id=g.user['id'], related_type='complaint',
        related_id=complaint_id, result=result,
        confidence=result.get('confidence') if result else None
    )
    g.db.commit()
    if status == 'complete':
        flash('Gemini image observations are ready for human review.', 'success')
    else:
        flash('Image analysis was unavailable or failed validation. No result was generated.', 'warning')
    if g.user['role'] == 'officer':
        return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
    return redirect(url_for('view_complaint', complaint_id=complaint_id))

@app.route('/inspection/<int:inspection_id>/ai-image-analysis', methods=['POST'])
@role_required(['officer', 'admin'])
def analyze_inspection_image(inspection_id):
    inspection = g.db.execute("""
        SELECT i.id, i.photo_url, dp.panchayat_id
        FROM inspections i
        JOIN development_projects dp ON dp.id = i.project_id
        WHERE i.id = ?
    """, (inspection_id,)).fetchone()
    if not inspection:
        abort(404)
    if g.user['role'] == 'officer' and inspection['panchayat_id'] != g.user['panchayat_id']:
        abort(404)
    if not inspection['photo_url']:
        abort(404)
    if request.form.get('consent') != 'true':
        flash('Explicit consent is required before sending this image to Gemini.', 'warning')
        return redirect(url_for('officer_inspections'))
    if enforce_rate_limit('ai-image-inspection', 5, 3600):
        flash('Image analysis is rate-limited. Please try again later.', 'warning')
        return redirect(url_for('officer_inspections'))

    try:
        content, mime_type = read_validated_private_image(inspection['photo_url'])
        result = inspect_infrastructure_image(content, mime_type)
        status = 'complete'
    except AIUnavailableError:
        result, status = None, 'unavailable'
    except ValueError:
        result, status = None, 'invalid_input'
    except AIProviderError:
        result, status = None, 'error'

    record_ai_analysis(
        'image_inspection', status, panchayat_id=inspection['panchayat_id'],
        actor_user_id=g.user['id'], related_type='inspection',
        related_id=inspection_id, result=result,
        confidence=result.get('confidence') if result else None
    )
    record_audit_log(
        'inspection.ai_image_analysis', 'inspection', inspection_id,
        new_values={'status': status, 'consent': True}
    )
    g.db.commit()
    flash(
        'Image observations are available for human review.'
        if status == 'complete'
        else 'Image analysis was unavailable or failed validation. No result was generated.',
        'success' if status == 'complete' else 'warning'
    )
    return redirect(url_for('officer_inspections'))

@app.route('/complaint/<int:complaint_id>/rate', methods=['POST'])
@role_required('citizen')
def rate_complaint(complaint_id):
    rating = request.form.get('rating', type=int)
    feedback = request.form.get('feedback', '').strip()

    if rating is None or rating < 1 or rating > 5:
        flash("Please provide a valid rating between 1 and 5 stars.", "warning")
        return redirect(url_for('view_complaint', complaint_id=complaint_id))

    cursor = g.db.cursor()
    cursor.execute("SELECT * FROM complaints WHERE id = ? AND citizen_id = ?", (complaint_id, g.user['id']))
    complaint = cursor.fetchone()

    if not complaint:
        flash("Complaint not found or unauthorized.", "danger")
        return redirect(url_for('citizen_dashboard'))

    cursor.execute("""
        UPDATE complaints
        SET citizen_rating = ?, citizen_feedback = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
    """, (rating, feedback, complaint_id))
    g.db.commit()

    flash("Thank you for submitting your feedback and resolution rating!", "success")
    return redirect(url_for('view_complaint', complaint_id=complaint_id))

@app.route('/health-camp/<int:camp_id>/register', methods=['POST'])
@role_required('citizen')
def register_health_camp(camp_id):
    if enforce_rate_limit('health-camp-register', 5, 3600):
        flash("Too many health camp registration attempts. Please try again later.", "warning")
        return redirect(url_for('public_health_camps'))
    patient_name = ' '.join(request.form.get('patient_name', '').split())
    patient_age = request.form.get('patient_age', type=int)
    patient_gender = request.form.get('patient_gender', '').strip()
    contact_number = request.form.get('contact_number', '').strip()
    medical_concerns = request.form.get('medical_concerns', '').strip()

    if (
        not valid_person_name(patient_name)
        or patient_age is None or not 0 <= patient_age <= 120
        or patient_gender not in {'Male', 'Female', 'Other'}
        or not re.fullmatch(r'[6-9]\d{9}', contact_number)
        or len(medical_concerns) > 1000
    ):
        flash("Enter a valid patient name, age, gender, mobile number, and medical note.", "warning")
        return redirect(url_for('public_health_camps'))

    g.db.execute('BEGIN IMMEDIATE')
    cursor = g.db.cursor()
    camp = cursor.execute(
        "SELECT * FROM health_camps WHERE id = ?", (camp_id,)
    ).fetchone()
    if not camp:
        g.db.rollback()
        flash("Health camp not found.", "danger")
        return redirect(url_for('public_health_camps'))

    active_registration = cursor.execute("""
        SELECT id FROM health_camp_registrations
        WHERE camp_id = ? AND citizen_id = ? AND registration_status = 'Registered'
    """, (camp_id, g.user['id'])).fetchone()
    if active_registration:
        g.db.rollback()
        flash("You already have an active registration for this camp.", "warning")
        return redirect(url_for('public_health_camps'))

    registered_count = cursor.execute("""
        SELECT COUNT(*) FROM health_camp_registrations
        WHERE camp_id = ? AND registration_status = 'Registered'
    """, (camp_id,)).fetchone()[0]
    if not camp_accepts_registration(camp, registered_count):
        g.db.rollback()
        flash("This camp is no longer accepting registrations or has reached capacity.", "warning")
        return redirect(url_for('public_health_camps'))

    token = f"HC-{camp['id']}-{uuid.uuid4().hex[:8].upper()}"
    try:
        cursor.execute("""
            INSERT INTO health_camp_registrations (
                camp_id, citizen_id, patient_name, patient_age, patient_gender,
                contact_number, medical_concerns, token_number, registration_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Registered')
        """, (
            camp_id, g.user['id'], patient_name, patient_age, patient_gender,
            contact_number, medical_concerns, token
        ))
        g.db.commit()
    except sqlite3.IntegrityError:
        g.db.rollback()
        flash("You already have an active registration for this camp.", "warning")
        return redirect(url_for('public_health_camps'))

    notification_service.send_notification(
        user_id=g.user['id'],
        title=f"Health Camp Registration Confirmed: {token}",
        message=f"Registration confirmed for {patient_name} at '{camp['camp_title']}' on {camp['camp_date']}. Token: {token}",
        link="/citizen/dashboard",
        notification_type="success"
    )

    flash(f"Registration successful! Your appointment Token is {token}. Please show this token at the venue.", "success")
    return redirect(url_for('citizen_dashboard'))

@app.route('/health-camp-registration/<int:registration_id>/cancel', methods=['POST'])
@role_required('citizen')
def cancel_health_camp_registration(registration_id):
    g.db.execute('BEGIN IMMEDIATE')
    registration = g.db.execute("""
        SELECT r.id, r.registration_status, h.status AS camp_status,
               h.camp_date, h.end_time
        FROM health_camp_registrations r
        JOIN health_camps h ON h.id = r.camp_id
        WHERE r.id = ? AND r.citizen_id = ?
    """, (registration_id, g.user['id'])).fetchone()
    if not registration:
        g.db.rollback()
        abort(404)
    if registration['registration_status'] != 'Registered':
        g.db.rollback()
        flash("This registration is already cancelled.", "info")
        return redirect(url_for('citizen_dashboard'))
    camp_end = parse_camp_datetime(registration)
    if (
        registration['camp_status'] != 'Upcoming'
        or camp_end is None
        or camp_end <= datetime.now()
    ):
        g.db.rollback()
        flash("This camp registration can no longer be cancelled.", "warning")
        return redirect(url_for('citizen_dashboard'))

    g.db.execute("""
        UPDATE health_camp_registrations
        SET registration_status = 'Cancelled', cancelled_at = CURRENT_TIMESTAMP
        WHERE id = ? AND citizen_id = ? AND registration_status = 'Registered'
    """, (registration_id, g.user['id']))
    g.db.commit()
    flash("Your health camp registration was cancelled.", "success")
    return redirect(url_for('citizen_dashboard'))

@app.route('/project/<int:project_id>/feedback', methods=['POST'])
@role_required('citizen')
def submit_project_feedback(project_id):
    rating = request.form.get('rating', type=int)
    comment = request.form.get('comment', '').strip()

    if rating is None or rating < 1 or rating > 5:
        flash("Please provide a valid rating between 1 and 5.", "warning")
        return redirect(url_for('public_budget'))

    cursor = g.db.cursor()
    cursor.execute("""
        INSERT INTO citizen_inspections_feedback (project_id, citizen_id, rating, comment)
        VALUES (?, ?, ?, ?)
    """, (project_id, g.user['id'], rating, comment))
    g.db.commit()

    flash("Your public inspection feedback has been recorded. Thank you for participating in village governance!", "success")
    return redirect(url_for('public_budget'))

@app.route('/school/meal-feedback', methods=['POST'])
@app.route('/school/<int:school_id>/meal-feedback', methods=['POST'])
@role_required('citizen')
def submit_school_meal_feedback(school_id=None):
    if enforce_rate_limit('school-meal-feedback', 5, 3600):
        flash("Too many feedback submissions. Please try again later.", "warning")
        return redirect(url_for('public_schools'))
    food_rating = request.form.get('food_quality_rating', type=int)
    cleanliness_rating = request.form.get('cleanliness_rating', type=int)
    meal_log_id = request.form.get('meal_log_id', type=int)
    remarks = request.form.get('remarks', '').strip()
    if (
        food_rating is None or not 1 <= food_rating <= 5
        or cleanliness_rating is None or not 1 <= cleanliness_rating <= 5
        or not remarks or len(remarks) > 2000
        or not meal_log_id
        or not g.user['panchayat_id']
    ):
        flash("Choose an existing meal record, valid ratings, and provide comments.", "warning")
        return redirect(url_for('public_schools'))

    meal = g.db.execute("""
        SELECT m.id, m.school_id, m.date
        FROM midday_meal_logs m
        JOIN schools s ON s.id = m.school_id
        WHERE m.id = ? AND s.panchayat_id = ?
          AND (? IS NULL OR s.id = ?)
    """, (meal_log_id, g.user['panchayat_id'], school_id, school_id)).fetchone()
    if not meal:
        flash("That meal record is not available in your registered Panchayat.", "danger")
        return redirect(url_for('public_schools'))
    try:
        g.db.execute("""
            INSERT INTO citizen_school_meal_feedback (
                school_id, citizen_id, meal_date, food_quality_rating,
                cleanliness_rating, comment
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (
            meal['school_id'], g.user['id'], meal['date'],
            food_rating, cleanliness_rating, remarks
        ))
        g.db.commit()
    except sqlite3.IntegrityError:
        g.db.rollback()
        flash("You have already submitted feedback for this school's meal on that date.", "warning")
        return redirect(url_for('public_schools'))

    flash("Your feedback about the recorded school meal has been saved.", "success")
    return redirect(url_for('public_schools'))

# -------------------------------------------------------------
# Officer Routes (Scoped to Officer's Gram Panchayat)
# -------------------------------------------------------------
@app.route('/officer/dashboard')
@role_required('officer')
def officer_dashboard():
    panchayat_id = g.user['panchayat_id']
    if not panchayat_id:
        abort(403)
    cursor = g.db.cursor()

    cursor.execute("""
        SELECT p.*, gp.name AS gram_panchayat_name,
               d.name AS district_name, t.name AS taluk_name
        FROM panchayats p
        LEFT JOIN gram_panchayats gp ON gp.lgd_code = p.code
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
        WHERE p.id = ?
    """, (panchayat_id,))
    panchayat = cursor.fetchone()
    if not panchayat:
        abort(403)

    cursor.execute("SELECT COUNT(*) FROM complaints WHERE panchayat_id = ?", (panchayat_id,))
    total_complaints = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM complaints
        WHERE panchayat_id = ? AND status IN ('Pending', 'Assigned')
    """, (panchayat_id,))
    pending_complaints = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM complaints WHERE panchayat_id = ? AND status = 'In Progress'", (panchayat_id,))
    in_progress = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM complaints WHERE panchayat_id = ? AND status = 'Resolved'", (panchayat_id,))
    resolved_complaints = cursor.fetchone()[0]

    cursor.execute("""
        SELECT urgency, COUNT(*) FROM complaints
        WHERE panchayat_id = ? AND urgency_source != 'Unassessed'
          AND urgency IN ('High', 'Critical')
        GROUP BY urgency
    """, (panchayat_id,))
    urgency_counts = dict(cursor.fetchall())
    high_priority_count = sum(urgency_counts.values())

    cursor.execute("""
        SELECT c.*, u.name as citizen_name, u.phone as citizen_phone
        FROM complaints c
        JOIN users u ON c.citizen_id = u.id
        WHERE c.panchayat_id = ?
        ORDER BY CASE c.urgency WHEN 'Critical' THEN 1 WHEN 'High' THEN 2 WHEN 'Medium' THEN 3 ELSE 4 END, c.created_at DESC
        LIMIT 6
    """, (panchayat_id,))
    priority_complaints = cursor.fetchall()

    # Ongoing projects in this Panchayat
    cursor.execute("""
        SELECT * FROM development_projects
        WHERE panchayat_id = ?
          AND workflow_status IN ('Approved', 'In Progress', 'On Hold')
        ORDER BY progress_percent DESC
        LIMIT 4
    """, (panchayat_id,))
    projects = cursor.fetchall()

    cursor.execute("""
        SELECT COUNT(*) FROM ai_recommendations
        WHERE panchayat_id = ? AND status = 'Pending'
    """, (panchayat_id,))
    ai_suggestions_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT cl.id, cl.old_status, cl.new_status, cl.created_at, c.id AS complaint_id,
               c.tracking_id, c.title, u.name AS actor_name
        FROM complaint_logs cl
        JOIN complaints c ON c.id = cl.complaint_id
        JOIN users u ON u.id = cl.action_by_user_id
        WHERE c.panchayat_id = ?
        ORDER BY cl.created_at DESC, cl.id DESC
        LIMIT 8
    """, (panchayat_id,))
    recent_activity = cursor.fetchall()

    cursor.execute("""
        SELECT id, title, message, link, is_read, created_at
        FROM notifications
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT 6
    """, (g.user['id'],))
    recent_notifications = cursor.fetchall()

    cursor.execute("""
        SELECT COUNT(*) AS project_count,
               AVG(progress_percent) AS average_progress
        FROM development_projects
        WHERE panchayat_id = ?
          AND workflow_status IN ('Approved', 'In Progress', 'On Hold', 'Completed')
    """, (panchayat_id,))
    project_progress = cursor.fetchone()

    return render_template(
        'officer/dashboard.html',
        panchayat=panchayat,
        total_complaints=total_complaints,
        pending_complaints=pending_complaints,
        in_progress=in_progress,
        resolved_complaints=resolved_complaints,
        urgency_counts=urgency_counts,
        high_priority_count=high_priority_count,
        priority_complaints=priority_complaints,
        projects=projects,
        ai_suggestions_count=ai_suggestions_count,
        recent_activity=recent_activity,
        recent_notifications=recent_notifications,
        project_progress=project_progress,
        overdue_complaints=None
    )

@app.route('/officer/complaints')
@role_required('officer')
def officer_complaints():
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()

    status_filter = request.args.get('status', '')
    category_filter = request.args.get('category', '')
    urgency_filter = request.args.get('urgency', '')
    search_query = request.args.get('q', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    valid_statuses = {'Pending', 'Assigned', 'In Progress', 'Resolved', 'Rejected'}
    valid_categories = {'Village Problems', 'School Problems', 'Health Problems'}
    valid_urgencies = {'Low', 'Medium', 'High', 'Critical'}
    if status_filter and status_filter not in valid_statuses:
        status_filter = ''
    if category_filter and category_filter not in valid_categories:
        category_filter = ''
    if urgency_filter and urgency_filter not in valid_urgencies:
        urgency_filter = ''
    for field_name, value in (('start', date_from), ('end', date_to)):
        if value:
            try:
                datetime.strptime(value, '%Y-%m-%d')
            except ValueError:
                flash("Enter complaint dates in YYYY-MM-DD format.", "warning")
                if field_name == 'start':
                    date_from = ''
                else:
                    date_to = ''

    query = """
        SELECT c.*, u.name as citizen_name, u.phone as citizen_phone
        FROM complaints c
        JOIN users u ON c.citizen_id = u.id
        WHERE c.panchayat_id = ?
    """
    params = [panchayat_id]

    if status_filter:
        query += " AND c.status = ?"
        params.append(status_filter)
    if category_filter:
        query += " AND c.category = ?"
        params.append(category_filter)
    if urgency_filter:
        query += " AND c.urgency = ?"
        params.append(urgency_filter)
    if search_query:
        query += " AND (c.title LIKE ? OR c.tracking_id LIKE ? OR c.description LIKE ?)"
        wildcard = f"%{search_query}%"
        params.extend([wildcard, wildcard, wildcard])
    if date_from:
        query += " AND date(c.created_at) >= date(?)"
        params.append(date_from)
    if date_to:
        query += " AND date(c.created_at) <= date(?)"
        params.append(date_to)

    query += " ORDER BY CASE c.urgency WHEN 'Critical' THEN 1 WHEN 'High' THEN 2 WHEN 'Medium' THEN 3 ELSE 4 END, c.created_at DESC"
    query += " LIMIT 200"

    cursor.execute(query, params)
    complaints = cursor.fetchall()

    return render_template(
        'officer/complaints.html',
        complaints=complaints,
        status_filter=status_filter,
        category_filter=category_filter,
        urgency_filter=urgency_filter,
        search_query=search_query,
        date_from=date_from,
        date_to=date_to
    )

@app.route('/officer/complaint/<int:complaint_id>', methods=['GET', 'POST'])
@role_required('officer')
def officer_complaint_detail(complaint_id):
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()

    cursor.execute("""
        SELECT c.*, p.name as panchayat_name, u.name as citizen_name, u.phone as citizen_phone, u.email as citizen_email
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        JOIN users u ON c.citizen_id = u.id
        WHERE c.id = ? AND c.panchayat_id = ?
    """, (complaint_id, panchayat_id))
    complaint = cursor.fetchone()

    if not complaint:
        flash("Grievance record not found or not in your jurisdiction.", "danger")
        return redirect(url_for('officer_complaints'))

    if request.method == 'POST':
        g.db.execute('BEGIN IMMEDIATE')
        current = g.db.execute("""
            SELECT * FROM complaints WHERE id = ? AND panchayat_id = ?
        """, (complaint_id, panchayat_id)).fetchone()
        if not current:
            g.db.rollback()
            abort(404)

        new_status = request.form.get('status', current['status']).strip()
        officer_notes = request.form.get(
            'internal_notes',
            request.form.get('officer_action_notes', '')
        ).strip()
        citizen_response = request.form.get('citizen_response', '').strip()
        resolution_notes = request.form.get('resolution_notes', '').strip()
        urgency = request.form.get('urgency', current['urgency']).strip()
        priority_override_reason = request.form.get('priority_override_reason', '').strip()
        request_additional_info = request.form.get('request_additional_info') == 'true'
        if (
            new_status not in {'Pending', 'Assigned', 'In Progress', 'Resolved', 'Rejected'}
            or urgency not in {'Low', 'Medium', 'High', 'Critical'}
        ):
            g.db.rollback()
            flash("Select a valid complaint status and urgency.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if new_status != current['status'] and new_status not in COMPLAINT_STATUS_TRANSITIONS[current['status']]:
            g.db.rollback()
            flash("That complaint status transition is not permitted.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if new_status == 'Resolved' and not resolution_notes:
            g.db.rollback()
            flash("Add a resolution report before marking this complaint resolved.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if new_status == 'Rejected' and not citizen_response:
            g.db.rollback()
            flash("Provide a citizen-visible reason before rejecting a complaint.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if request_additional_info and not citizen_response:
            g.db.rollback()
            flash("Add a citizen-visible request explaining what information is needed.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if any(len(value) > 5000 for value in (officer_notes, citizen_response, resolution_notes)):
            g.db.rollback()
            flash("Complaint notes must be 5,000 characters or fewer.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if urgency != current['urgency'] and not priority_override_reason:
            g.db.rollback()
            flash("Provide a reason when changing the AI or unassessed priority.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if len(priority_override_reason) > 1000:
            g.db.rollback()
            flash("The priority override reason must be 1,000 characters or fewer.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if new_status == 'Resolved' and not citizen_response:
            citizen_response = resolution_notes
        if request_additional_info and not citizen_response:
            g.db.rollback()
            flash("Add a citizen-visible request explaining what information is needed.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if not (officer_notes or citizen_response or resolution_notes or new_status != current['status']
                or urgency != current['urgency'] or 'resolution_photo' in request.files):
            g.db.rollback()
            flash("Add an internal remark, citizen response, or valid status update.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
        if len(officer_notes) > 5000:
            g.db.rollback()
            flash("Complaint notes must be 5,000 characters or fewer.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

        if not officer_notes and request_additional_info:
            g.db.rollback()
            flash("Add an internal note explaining the information request.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

        if new_status == 'Rejected' and current['status'] == 'Resolved':
            g.db.rollback()
            flash("Resolved complaints can only be reopened for further work.", "warning")
            return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

        resolution_photo = current['resolution_photo_url']
        new_resolution_photo = None
        if 'resolution_photo' in request.files:
            try:
                new_resolution_photo = store_private_image(request.files['resolution_photo'], 'resolution')
            except ValueError as error:
                g.db.rollback()
                flash(str(error), "warning")
                return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))
            if new_resolution_photo:
                resolution_photo = new_resolution_photo

        old_status = current['status']
        old_urgency = current['urgency']
        urgency_source = (
            'Officer' if urgency != old_urgency else current['urgency_source']
        )
        audit_notes = officer_notes
        if urgency != old_urgency:
            audit_notes = (
                f"{audit_notes}\n" if audit_notes else ""
            ) + f"Priority override reason: {priority_override_reason}"
        old_assigned_officer_id = current['assigned_officer_id']
        assigned_officer_id = old_assigned_officer_id or g.user['id']
        try:
            cursor.execute("""
                UPDATE complaints
                SET status = ?, urgency = ?, urgency_source = ?,
                    officer_action_notes = ?, resolution_notes = ?,
                    resolution_photo_url = ?, assigned_officer_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND panchayat_id = ?
            """, (
                new_status, urgency, urgency_source,
                audit_notes or current['officer_action_notes'],
                resolution_notes or current['resolution_notes'], resolution_photo,
                assigned_officer_id, complaint_id, panchayat_id
            ))

            cursor.execute("""
                INSERT INTO complaint_logs (
                    complaint_id, action_by_user_id, old_status, new_status, notes,
                    visibility, citizen_response, previous_assigned_officer_id,
                    new_assigned_officer_id
                ) VALUES (?, ?, ?, ?, ?, 'internal', ?, ?, ?)
            """, (
                complaint_id, g.user['id'], old_status, new_status, audit_notes,
                citizen_response or None, old_assigned_officer_id, assigned_officer_id
            ))
            record_audit_log(
                'complaint.updated', 'complaint', complaint_id,
                {'status': old_status, 'urgency': old_urgency,
                 'urgency_source': current['urgency_source'],
                 'assigned_officer_id': old_assigned_officer_id},
                {'status': new_status, 'urgency': urgency,
                 'urgency_source': urgency_source,
                 'priority_override_reason': priority_override_reason or None,
                 'assigned_officer_id': assigned_officer_id}
            )
            g.db.commit()
        except sqlite3.DatabaseError:
            g.db.rollback()
            if new_resolution_photo:
                path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], new_resolution_photo)
                if os.path.isfile(path):
                    os.remove(path)
            raise

        if new_status != old_status:
            notification_service.notify_status_update(
                current, new_status,
                citizen_response or ("The complaint was reopened for further work."
                                     if old_status == 'Resolved' and new_status == 'In Progress'
                                     else "")
            )
        if request_additional_info:
            notification_title = f"Additional information requested: {current['tracking_id']}"
            existing_request = g.db.execute("""
                SELECT id FROM notifications
                WHERE user_id = ? AND title = ? AND message = ?
                LIMIT 1
            """, (current['citizen_id'], notification_title, citizen_response)).fetchone()
            if not existing_request:
                notification_service.send_notification(
                    user_id=current['citizen_id'],
                    title=notification_title,
                    message=citizen_response,
                    link=f"/complaint/{complaint_id}",
                    notification_type="warning"
                )

        flash(f"Complaint {current['tracking_id']} updated successfully.", "success")
        return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

    cursor.execute("""
        SELECT cl.*, u.name as action_by_name, u.role as action_by_role
        FROM complaint_logs cl
        JOIN users u ON cl.action_by_user_id = u.id
        WHERE cl.complaint_id = ?
        ORDER BY cl.created_at ASC, cl.id ASC
    """, (complaint_id,))
    logs = cursor.fetchall()

    cursor.execute("""
        SELECT id, content_type, file_size
        FROM complaint_attachments
        WHERE complaint_id = ?
        ORDER BY id ASC
    """, (complaint_id,))
    offline_attachments = cursor.fetchall()
    image_analysis = cursor.execute("""
        SELECT result_json, status, created_at
        FROM ai_analysis
        WHERE analysis_type = 'image_inspection'
          AND related_type = 'complaint' AND related_id = ?
        ORDER BY created_at DESC, id DESC LIMIT 1
    """, (complaint_id,)).fetchone()
    if image_analysis and image_analysis['result_json']:
        image_analysis = dict(image_analysis)
        image_analysis['result'] = json.loads(image_analysis['result_json'])
    classification_analysis = cursor.execute("""
        SELECT result_json
        FROM ai_analysis
        WHERE analysis_type = 'complaint_classification'
          AND related_type = 'complaint' AND related_id = ?
          AND status = 'complete'
        ORDER BY created_at DESC, id DESC LIMIT 1
    """, (complaint_id,)).fetchone()
    if classification_analysis and classification_analysis['result_json']:
        classification_analysis = json.loads(classification_analysis['result_json'])
    status_order = ['Pending', 'Assigned', 'In Progress', 'Resolved', 'Rejected']
    available_statuses = {complaint['status']} | COMPLAINT_STATUS_TRANSITIONS[complaint['status']]
    status_options = [status for status in status_order if status in available_statuses]

    return render_template(
        'officer/complaint_detail.html',
        complaint=complaint,
        logs=logs,
        offline_attachments=offline_attachments,
        image_analysis=image_analysis,
        classification_analysis=classification_analysis,
        status_options=status_options
    )

@app.route('/officer/complaint/<int:complaint_id>/classification', methods=['POST'])
@role_required('officer')
def correct_complaint_classification(complaint_id):
    panchayat_id = g.user['panchayat_id']
    category = request.form.get('category', '').strip()
    subcategory = request.form.get('subcategory', '').strip()
    reason = request.form.get('correction_reason', '').strip()
    if (
        category not in COMPLAINT_SUBCATEGORIES
        or subcategory not in COMPLAINT_SUBCATEGORIES.get(category, set())
        or not reason or len(reason) > 1000
    ):
        flash('Choose a valid category and subcategory and provide a correction reason.', 'warning')
        return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

    current = g.db.execute("""
        SELECT category, subcategory, status
        FROM complaints
        WHERE id = ? AND panchayat_id = ?
    """, (complaint_id, panchayat_id)).fetchone()
    if not current:
        abort(404)
    if category == current['category'] and subcategory == current['subcategory']:
        flash('Choose a different classification before saving a correction.', 'info')
        return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

    g.db.execute('BEGIN IMMEDIATE')
    g.db.execute("""
        UPDATE complaints
        SET category = ?, subcategory = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND panchayat_id = ?
    """, (category, subcategory, complaint_id, panchayat_id))
    g.db.execute("""
        INSERT INTO complaint_logs (
            complaint_id, action_by_user_id, old_status, new_status, notes, visibility
        ) VALUES (?, ?, ?, ?, ?, 'internal')
    """, (
        complaint_id, g.user['id'], current['status'], current['status'],
        f"Classification corrected from {current['category']} / {current['subcategory']} "
        f"to {category} / {subcategory}. Reason: {reason}"
    ))
    record_audit_log(
        'complaint.classification_corrected', 'complaint', complaint_id,
        previous_values={
            'category': current['category'], 'subcategory': current['subcategory']
        },
        new_values={
            'category': category, 'subcategory': subcategory, 'reason': reason
        }
    )
    g.db.commit()
    flash('Complaint classification corrected and recorded for audit.', 'success')
    return redirect(url_for('officer_complaint_detail', complaint_id=complaint_id))

@app.route('/officer/map')
@role_required('officer')
def officer_map():
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()

    cursor.execute("""
        SELECT c.*, p.name as panchayat_name, u.name as citizen_name
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        JOIN users u ON c.citizen_id = u.id
        WHERE c.panchayat_id = ? AND c.latitude IS NOT NULL AND c.longitude IS NOT NULL
    """, (panchayat_id,))
    complaints = cursor.fetchall()

    cursor.execute("SELECT * FROM panchayats WHERE id = ?", (panchayat_id,))
    panchayat = cursor.fetchone()

    return render_template('officer/map.html', complaints=complaints, panchayat=panchayat)

def load_ai_intelligence(panchayat_ids=None):
    panchayat_ids = list(panchayat_ids) if panchayat_ids is not None else None
    placeholders = ','.join('?' for _ in panchayat_ids or []) or 'NULL'
    where_clause = (
        f' WHERE panchayat_id IN ({placeholders})'
        if panchayat_ids is not None else ''
    )
    scoped_params = tuple(panchayat_ids or [])
    recent_where = (
        f' WHERE a.panchayat_id IN ({placeholders})'
        if panchayat_ids is not None else ''
    )
    recommendation_where = (
        f' WHERE r.panchayat_id IN ({placeholders})'
        if panchayat_ids is not None else ''
    )
    related_params = scoped_params
    metrics = g.db.execute("""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN status = 'complete' THEN 1 ELSE 0 END) AS completed,
               AVG(confidence) AS average_confidence
        FROM ai_analysis
    """ + where_clause, scoped_params).fetchone()
    usage = g.db.execute("""
        SELECT COUNT(*) AS request_count, SUM(total_tokens) AS total_tokens
        FROM ai_usage_logs
    """ + where_clause, scoped_params).fetchone()
    analyses = g.db.execute("""
        SELECT analysis_type, status, COUNT(*) AS count
        FROM ai_analysis
    """ + where_clause + """
        GROUP BY analysis_type, status
        ORDER BY analysis_type, status
    """, scoped_params).fetchall()
    recommendations = g.db.execute("""
        SELECT r.*, p.name AS panchayat_name
        FROM ai_recommendations r
        JOIN panchayats p ON p.id = r.panchayat_id
    """ + recommendation_where + """
        ORDER BY CASE r.status WHEN 'Pending' THEN 0 ELSE 1 END,
                 r.created_at DESC, r.id DESC
        LIMIT 100
    """, related_params).fetchall()
    recent = g.db.execute("""
        SELECT a.analysis_type, a.status, a.created_at, a.panchayat_id,
               p.name AS panchayat_name
        FROM ai_analysis a
        LEFT JOIN panchayats p ON p.id = a.panchayat_id
    """ + recent_where + """
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT 20
    """, related_params).fetchall()
    monthly = g.db.execute("""
        SELECT strftime('%Y-%m', created_at) AS month, COUNT(*) AS count
        FROM ai_analysis
    """ + where_clause + """
        GROUP BY strftime('%Y-%m', created_at)
        ORDER BY month
    """, scoped_params).fetchall()
    return {
        'analysis_summary': analyses,
        'ai_metrics': {
            'total': metrics['total'] or 0,
            'completed': metrics['completed'] or 0,
            'average_confidence': metrics['average_confidence'],
            'request_count': usage['request_count'] or 0,
            'total_tokens': usage['total_tokens']
        },
        'ai_month_labels': [row['month'] for row in monthly],
        'ai_month_counts': [row['count'] for row in monthly],
        'recommendations': [
            {**dict(row), 'evidence': json.loads(row['evidence_json'])}
            for row in recommendations
        ],
        'recent_analyses': recent,
        'selected_panchayat_ids': panchayat_ids
    }

@app.route('/officer/ai-intelligence')
@role_required('officer')
def officer_ai_intelligence():
    if not g.user['panchayat_id']:
        abort(403)
    data = load_ai_intelligence([g.user['panchayat_id']])
    data['panchayat'] = g.db.execute(
        'SELECT id, name FROM panchayats WHERE id = ?',
        (g.user['panchayat_id'],)
    ).fetchone()
    data['admin_view'] = False
    return render_template('ai_intelligence.html', **data)

@app.route('/admin/ai-intelligence')
@role_required('admin')
def admin_ai_intelligence():
    selected = {}
    for field in ('district_id', 'taluk_id', 'panchayat_id'):
        raw_value = request.args.get(field, '').strip()
        if field in {'district_id', 'taluk_id'}:
            if raw_value and (
                len(raw_value) > 100 or not re.fullmatch(r'[A-Za-z0-9:_-]+', raw_value)
            ):
                abort(400)
            selected[field] = raw_value or None
        else:
            selected[field] = request.args.get(field, type=int)
            if raw_value and selected[field] is None:
                abort(400)
    if selected['district_id'] and not g.db.execute(
        'SELECT 1 FROM districts WHERE id = ?',
        (str(selected['district_id']),)
    ).fetchone():
        abort(400)
    if selected['taluk_id'] and not g.db.execute("""
        SELECT 1 FROM taluks
        WHERE id = ? AND (? IS NULL OR district_id = ?)
    """, (
        str(selected['taluk_id']),
        str(selected['district_id']) if selected['district_id'] else None,
        str(selected['district_id']) if selected['district_id'] else None
    )).fetchone():
        abort(400)
    if selected['panchayat_id']:
        panchayat_location = g.db.execute("""
            SELECT d.id AS district_id, t.id AS taluk_id
            FROM panchayats p
            LEFT JOIN gram_panchayats gp ON gp.lgd_code = p.code
            LEFT JOIN taluks t ON t.id = gp.taluk_id
            LEFT JOIN districts d ON d.id = t.district_id
            WHERE p.id = ?
        """, (selected['panchayat_id'],)).fetchone()
        if (
            not panchayat_location
            or (selected['district_id']
                and panchayat_location['district_id'] != str(selected['district_id']))
            or (selected['taluk_id']
                and panchayat_location['taluk_id'] != str(selected['taluk_id']))
        ):
            abort(400)

    region_filters = []
    region_params = []
    if selected['district_id']:
        region_filters.append('d.id = ?')
        region_params.append(str(selected['district_id']))
    if selected['taluk_id']:
        region_filters.append('t.id = ?')
        region_params.append(str(selected['taluk_id']))
    if selected['panchayat_id']:
        region_filters.append('p.id = ?')
        region_params.append(selected['panchayat_id'])
    scoped_panchayat_ids = None
    if region_filters:
        rows = g.db.execute("""
            SELECT DISTINCT p.id
            FROM panchayats p
            JOIN gram_panchayats gp ON gp.lgd_code = p.code
            JOIN taluks t ON t.id = gp.taluk_id
            JOIN districts d ON d.id = t.district_id
            WHERE """ + ' AND '.join(region_filters), region_params).fetchall()
        scoped_panchayat_ids = [row['id'] for row in rows]
    data = load_ai_intelligence(scoped_panchayat_ids)
    data.update(selected)
    data['district_options'] = g.db.execute("""
        SELECT id, name FROM districts WHERE state_id = 'karnataka'
        ORDER BY name
    """).fetchall()
    taluk_sql = 'SELECT id, name FROM taluks'
    taluk_params = ()
    if selected['district_id']:
        taluk_sql += ' WHERE district_id = ?'
        taluk_params = (str(selected['district_id']),)
    data['taluk_options'] = g.db.execute(
        taluk_sql + ' ORDER BY name', taluk_params
    ).fetchall()
    panchayat_sql = """
        SELECT p.id, gp.name, t.name AS taluk_name, d.name AS district_name
        FROM panchayats p
        JOIN gram_panchayats gp ON gp.lgd_code = p.code
        JOIN taluks t ON t.id = gp.taluk_id
        JOIN districts d ON d.id = t.district_id
    """
    panchayat_params = []
    panchayat_filters = []
    if selected['district_id']:
        panchayat_filters.append('d.id = ?')
        panchayat_params.append(str(selected['district_id']))
    if selected['taluk_id']:
        panchayat_filters.append('t.id = ?')
        panchayat_params.append(str(selected['taluk_id']))
    if selected['panchayat_id']:
        panchayat_filters.append('p.id = ?')
        panchayat_params.append(selected['panchayat_id'])
    if panchayat_filters:
        panchayat_sql += ' WHERE ' + ' AND '.join(panchayat_filters)
        panchayat_sql += ' ORDER BY d.name, t.name, gp.name'
        data['panchayat_options'] = g.db.execute(
            panchayat_sql, panchayat_params
        ).fetchall()
    else:
        data['panchayat_options'] = []
    data['admin_view'] = True
    return render_template('ai_intelligence.html', **data)

@app.route('/officer/ai-suggestions')
@role_required('officer')
def officer_ai_suggestions():
    panchayat_id = g.user['panchayat_id']
    suggestions = g.db.execute("""
        SELECT * FROM ai_recommendations
        WHERE panchayat_id = ?
        ORDER BY CASE status WHEN 'Pending' THEN 0 ELSE 1 END, created_at DESC, id DESC
    """, (panchayat_id,)).fetchall()
    parsed_suggestions = []
    for suggestion in suggestions:
        item = dict(suggestion)
        item['evidence'] = json.loads(item['evidence_json'])
        parsed_suggestions.append(item)
    return render_template('officer/ai_suggestions.html', suggestions=parsed_suggestions)

@app.route('/officer/ai-suggestions/generate', methods=['POST'])
@role_required('officer')
def officer_generate_ai_suggestions():
    panchayat_id = g.user['panchayat_id']
    if enforce_rate_limit('ai-development-recommendations', 3, 3600):
        flash('Development analysis is rate-limited. Please try again later.', 'warning')
        return redirect(url_for('officer_ai_suggestions'))
    evidence = build_panchayat_evidence(g.db, panchayat_id)
    try:
        analysis = generate_development_recommendations(evidence)
    except AIUnavailableError:
        record_ai_analysis(
            'development_recommendations', 'unavailable',
            panchayat_id=panchayat_id, actor_user_id=g.user['id'],
            related_type='panchayat', related_id=panchayat_id
        )
        g.db.commit()
        flash('Gemini is not configured. No recommendation was generated.', 'warning')
        return redirect(url_for('officer_ai_suggestions'))
    except AIProviderError:
        record_ai_analysis(
            'development_recommendations', 'error',
            panchayat_id=panchayat_id, actor_user_id=g.user['id'],
            related_type='panchayat', related_id=panchayat_id
        )
        g.db.commit()
        flash('Gemini returned an invalid response. No recommendation was saved.', 'warning')
        return redirect(url_for('officer_ai_suggestions'))

    if analysis['status'] == 'insufficient_data':
        record_ai_analysis(
            'development_recommendations', 'insufficient_data',
            panchayat_id=panchayat_id, actor_user_id=g.user['id'],
            related_type='panchayat', related_id=panchayat_id
        )
        g.db.commit()
        flash('There is not enough recorded Panchayat data to generate recommendations.', 'info')
        return redirect(url_for('officer_ai_suggestions'))

    g.db.execute('BEGIN IMMEDIATE')
    analysis_id = record_ai_analysis(
        'development_recommendations', 'complete',
        panchayat_id=panchayat_id, actor_user_id=g.user['id'],
        related_type='panchayat', related_id=panchayat_id,
        result={
            'recommendation_count': len(analysis['recommendations']),
            'model': analysis['model'],
            'total_tokens': analysis['total_tokens']
        }
    )
    for item in analysis['recommendations']:
        g.db.execute("""
            INSERT INTO ai_recommendations (
                analysis_id, panchayat_id, title, problem, suggested_action,
                expected_public_benefit, urgency, confidence, evidence_json,
                resource_requirements, limitations, created_by_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
        """, (
            analysis_id, panchayat_id, item['title'], item['problem'],
            item['suggested_action'], item['expected_public_benefit'],
            item['urgency'], item['confidence'],
            json.dumps(item['evidence'], ensure_ascii=True, allow_nan=False),
            item['limitations'], g.user['id']
        ))
    g.db.commit()
    flash(
        f"Analysis complete. {len(analysis['recommendations'])} advisory recommendation(s) saved for human review; no budget estimate was generated.",
        "success"
    )
    return redirect(url_for('officer_ai_suggestions'))

@app.route('/officer/ai-suggestions/<int:suggestion_id>/convert', methods=['POST'])
@role_required('officer')
def convert_suggestion_to_project(suggestion_id):
    abort(410, description='Legacy budget-bearing recommendations cannot be converted into projects.')

@app.route('/officer/ai-recommendations/<int:recommendation_id>/decision', methods=['POST'])
@role_required(['officer', 'admin'])
def decide_ai_recommendation(recommendation_id):
    decision = request.form.get('decision', '').strip()
    note = request.form.get('decision_note', '').strip()
    if decision not in {'Accepted', 'Rejected', 'Corrected'} or not note or len(note) > 1000:
        flash('Choose a valid decision and provide a reason of 1,000 characters or fewer.', 'warning')
        return redirect(url_for('officer_ai_suggestions'))

    recommendation = g.db.execute("""
        SELECT * FROM ai_recommendations WHERE id = ?
    """, (recommendation_id,)).fetchone()
    if (
        not recommendation
        or (g.user['role'] == 'officer'
            and recommendation['panchayat_id'] != g.user['panchayat_id'])
    ):
        abort(404)

    title = recommendation['title']
    problem = recommendation['problem']
    suggested_action = recommendation['suggested_action']
    if decision == 'Corrected':
        title = request.form.get('corrected_title', '').strip()
        problem = request.form.get('corrected_problem', '').strip()
        suggested_action = request.form.get('corrected_action', '').strip()
        if not title or not problem or not suggested_action or any(
            len(value) > max_length for value, max_length in (
                (title, 160), (problem, 500), (suggested_action, 800)
            )
        ):
            flash('Corrections require a title, problem, and suggested action within the stated limits.', 'warning')
            return redirect(url_for('officer_ai_suggestions'))
        g.db.execute("""
            UPDATE ai_recommendations
            SET title = ?, problem = ?, suggested_action = ?, status = 'Corrected',
                decision_note = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND panchayat_id = ?
        """, (
            title, problem, suggested_action, note,
            recommendation_id, recommendation['panchayat_id']
        ))
    else:
        g.db.execute("""
            UPDATE ai_recommendations
            SET status = ?, decision_note = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND panchayat_id = ?
        """, (decision, note, recommendation_id, recommendation['panchayat_id']))

    record_audit_log(
        'ai_recommendation.' + decision.lower(), 'ai_recommendation',
        recommendation_id,
        previous_values={
            'status': recommendation['status'],
            'title': recommendation['title'],
            'problem': recommendation['problem'],
            'suggested_action': recommendation['suggested_action']
        },
        new_values={
            'status': decision,
            'title': title if decision == 'Corrected' else recommendation['title'],
            'problem': problem if decision == 'Corrected' else recommendation['problem'],
            'suggested_action': (
                suggested_action if decision == 'Corrected'
                else recommendation['suggested_action']
            ),
            'decision_note': note
        }
    )
    g.db.commit()
    flash('Recommendation review decision saved.', 'success')
    if g.user['role'] == 'admin':
        return redirect(url_for('admin_ai_intelligence'))
    return redirect(url_for('officer_ai_suggestions'))

@app.route('/api/officer/ai-assistant', methods=['POST'])
@role_required('officer')
def officer_ai_assistant():
    if not g.user['panchayat_id']:
        abort(403)
    if enforce_rate_limit('officer-ai-assistant', 10, 3600):
        return jsonify({'error': 'AI assistant rate limit reached. Try again later.'}), 429
    payload = request.get_json(silent=True)
    question = payload.get('question') if isinstance(payload, dict) else None
    if not isinstance(question, str) or not question.strip() or len(question) > 1000:
        return jsonify({'error': 'Enter a question of no more than 1,000 characters.'}), 400
    lowered_question = question.casefold()
    topics = []
    if any(term in lowered_question for term in ('complaint', 'grievance', 'pending', 'resolved', 'priority')):
        topics.append('complaints')
    if any(term in lowered_question for term in ('project', 'budget', 'expenditure', 'spending')):
        topics.append('projects and recorded budgets')
    if 'school' in lowered_question:
        topics.append('schools')
    if any(term in lowered_question for term in ('health', 'camp')):
        topics.append('health camps')
    if not topics:
        return jsonify({
            'error': 'Ask about aggregate complaint, project/budget, school, or health-camp records. Personal questions are not supported.'
        }), 400
    evidence = build_panchayat_evidence(g.db, g.user['panchayat_id'])
    try:
        result = answer_officer_question(topics, evidence)
    except AIUnavailableError:
        record_ai_analysis(
            'officer_assistant', 'unavailable',
            panchayat_id=g.user['panchayat_id'], actor_user_id=g.user['id'],
            related_type='panchayat', related_id=g.user['panchayat_id']
        )
        g.db.commit()
        return jsonify({'error': 'Gemini is not configured. No answer was generated.'}), 503
    except AIProviderError:
        record_ai_analysis(
            'officer_assistant', 'error',
            panchayat_id=g.user['panchayat_id'], actor_user_id=g.user['id'],
            related_type='panchayat', related_id=g.user['panchayat_id']
        )
        g.db.commit()
        return jsonify({'error': 'Gemini returned an invalid response. No answer was generated.'}), 502

    record_ai_analysis(
        'officer_assistant', 'complete',
        panchayat_id=g.user['panchayat_id'], actor_user_id=g.user['id'],
        related_type='panchayat', related_id=g.user['panchayat_id'],
        result=result
    )
    g.db.commit()
    return jsonify(result)

@app.route('/officer/inspections', methods=['GET', 'POST'])
@role_required('officer')
def officer_inspections():
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()

    if request.method == 'POST':
        project_id = request.form.get('project_id', type=int)
        stage = request.form.get('stage', '').strip()
        quality_score = request.form.get('quality_score', type=int)
        remarks = request.form.get('remarks', '').strip()
        action_required = request.form.get('action_required', '').strip()
        progress_raw = request.form.get('progress_percent', '').strip()
        progress_update = request.form.get('progress_percent', type=int) if progress_raw else None
        inspection_date = request.form.get('inspection_date', '').strip() or date.today().isoformat()
        schedule_id = request.form.get('schedule_id', type=int)
        project = cursor.execute("""
            SELECT id, project_name, workflow_status, status
            FROM development_projects WHERE id = ? AND panchayat_id = ?
        """, (project_id, panchayat_id)).fetchone()
        if not project:
            flash("Unauthorized: Selected project does not belong to your Gram Panchayat.", "danger")
            return redirect(url_for('officer_inspections'))
        try:
            inspection_day = datetime.strptime(inspection_date, '%Y-%m-%d').date()
            valid_inspection_date = inspection_day <= date.today()
        except ValueError:
            valid_inspection_date = False
        if (
            not valid_inspection_date or not stage or len(stage) > 100
            or quality_score not in range(1, 6)
            or not remarks or len(remarks) > 5000
            or len(action_required) > 2000
            or (progress_update is not None and not 0 <= progress_update <= 100)
        ):
            flash("Provide a valid date, stage, quality score, remarks, and progress value.", "warning")
            return redirect(url_for('officer_inspections'))
        if (
            progress_update is not None
            and project['workflow_status'] != 'In Progress'
            and project['status'] != 'Ongoing'
        ):
            flash("Project progress can only be updated while the project is in progress.", "warning")
            return redirect(url_for('officer_inspections'))
        if schedule_id:
            scheduled = cursor.execute("""
                SELECT id, scheduled_for FROM project_inspection_schedules
                WHERE id = ? AND project_id = ? AND inspector_user_id = ?
                  AND status = 'Scheduled'
            """, (schedule_id, project_id, g.user['id'])).fetchone()
            if not scheduled or scheduled['scheduled_for'] > inspection_date:
                flash("That inspection schedule is unavailable or not assigned to you.", "warning")
                return redirect(url_for('officer_inspections'))

        photo_filename = None
        try:
            photo_filename = store_private_image(
                request.files.get('photo'), 'inspection'
            )
        except ValueError as error:
            flash(str(error), "warning")
            return redirect(url_for('officer_inspections'))
        try:
            cursor.execute("""
                INSERT INTO inspections (
                    project_id, officer_id, inspection_date, stage, quality_score,
                    remarks, photo_url, action_required, is_approved
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
            """, (
                project_id, g.user['id'], inspection_date, stage, quality_score,
                remarks, photo_filename, action_required or None
            ))
            inspection_id = cursor.lastrowid
            if schedule_id:
                cursor.execute("""
                    UPDATE project_inspection_schedules
                    SET status = 'Completed', completed_inspection_id = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = 'Scheduled'
                """, (inspection_id, schedule_id))
            if progress_update is not None:
                cursor.execute("""
                    UPDATE development_projects
                    SET progress_percent = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND panchayat_id = ?
                """, (progress_update, project_id, panchayat_id))
            record_audit_log(
                'project.inspection_recorded', 'inspection', inspection_id,
                new_values={
                    'project_id': project_id, 'inspection_date': inspection_date,
                    'stage': stage, 'quality_score': quality_score,
                    'progress_percent': progress_update,
                    'photo_uploaded': bool(photo_filename)
                }
            )
            g.db.commit()
        except sqlite3.DatabaseError:
            g.db.rollback()
            if photo_filename:
                path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], photo_filename)
                if os.path.isfile(path):
                    os.remove(path)
            raise
        flash("Quality inspection recorded successfully!", "success")
        return redirect(url_for('officer_inspections'))

    # List projects in this panchayat
    cursor.execute("SELECT * FROM development_projects WHERE panchayat_id = ? ORDER BY id DESC", (panchayat_id,))
    projects = cursor.fetchall()

    # List past inspections
    cursor.execute("""
        SELECT i.*, dp.project_name, dp.category, u.name as officer_name,
               (SELECT status FROM ai_analysis a
                WHERE a.analysis_type = 'image_inspection'
                  AND a.related_type = 'inspection' AND a.related_id = i.id
                ORDER BY a.created_at DESC, a.id DESC LIMIT 1) AS ai_image_status,
               (SELECT result_json FROM ai_analysis a
                WHERE a.analysis_type = 'image_inspection'
                  AND a.related_type = 'inspection' AND a.related_id = i.id
                ORDER BY a.created_at DESC, a.id DESC LIMIT 1) AS ai_image_result
        FROM inspections i
        JOIN development_projects dp ON i.project_id = dp.id
        JOIN users u ON i.officer_id = u.id
        WHERE dp.panchayat_id = ?
        ORDER BY i.inspection_date DESC
    """, (panchayat_id,))
    inspections = []
    for row in cursor.fetchall():
        inspection = dict(row)
        inspection['ai_image_result'] = (
            json.loads(inspection['ai_image_result'])
            if inspection['ai_image_result'] else None
        )
        inspections.append(inspection)

    # Citizen feedback on projects
    cursor.execute("""
        SELECT f.*, dp.project_name, u.name as citizen_name
        FROM citizen_inspections_feedback f
        JOIN development_projects dp ON f.project_id = dp.id
        JOIN users u ON f.citizen_id = u.id
        WHERE dp.panchayat_id = ?
        ORDER BY f.created_at DESC
    """, (panchayat_id,))
    citizen_feedbacks = cursor.fetchall()

    schedules = cursor.execute("""
        SELECT s.*, dp.project_name
        FROM project_inspection_schedules s
        JOIN development_projects dp ON dp.id = s.project_id
        WHERE s.inspector_user_id = ? AND s.status = 'Scheduled'
          AND dp.panchayat_id = ?
        ORDER BY s.scheduled_for, s.id
    """, (g.user['id'], panchayat_id)).fetchall()
    selected_schedule = None
    requested_schedule_id = request.args.get('schedule_id', type=int)
    if requested_schedule_id:
        selected_schedule = cursor.execute("""
            SELECT s.id, s.project_id, s.scheduled_for, dp.project_name
            FROM project_inspection_schedules s
            JOIN development_projects dp ON dp.id = s.project_id
            WHERE s.id = ? AND s.inspector_user_id = ? AND s.status = 'Scheduled'
              AND dp.panchayat_id = ?
        """, (requested_schedule_id, g.user['id'], panchayat_id)).fetchone()
        if not selected_schedule:
            abort(404)
    return render_template(
        'officer/inspections.html',
        projects=projects,
        inspections=inspections,
        citizen_feedbacks=citizen_feedbacks,
        schedules=schedules,
        selected_schedule=selected_schedule,
        today=date.today().isoformat()
    )


@app.route('/projects/<int:project_id>/inspections/schedule', methods=['GET', 'POST'])
@role_required(['officer', 'admin'])
def schedule_project_inspection(project_id):
    project = g.db.execute("""
        SELECT id, project_name, panchayat_id
        FROM development_projects WHERE id = ?
    """, (project_id,)).fetchone()
    if not project:
        abort(404)
    if g.user['role'] == 'officer' and project['panchayat_id'] != g.user['panchayat_id']:
        abort(404)

    officers = g.db.execute("""
        SELECT id, name, email FROM users
        WHERE role = 'officer' AND panchayat_id = ?
          AND LOWER(account_status) = 'active'
        ORDER BY name
    """, (project['panchayat_id'],)).fetchall()
    if request.method == 'POST':
        inspector_id = request.form.get('inspector_user_id', type=int)
        scheduled_for = request.form.get('scheduled_for', '').strip()
        notes = request.form.get('notes', '').strip()
        try:
            datetime.strptime(scheduled_for, '%Y-%m-%d')
            valid_date = scheduled_for >= date.today().isoformat()
        except ValueError:
            valid_date = False
        valid_officer = any(officer['id'] == inspector_id for officer in officers)
        if g.user['role'] == 'officer':
            valid_officer = inspector_id == g.user['id']
        if not valid_date or not valid_officer or len(notes) > 2000:
            flash("Choose an active officer assigned to this Panchayat and a valid current or future date.", "warning")
            return redirect(url_for('schedule_project_inspection', project_id=project_id))
        existing = g.db.execute("""
            SELECT id FROM project_inspection_schedules
            WHERE project_id = ? AND inspector_user_id = ? AND scheduled_for = ?
              AND status = 'Scheduled'
        """, (project_id, inspector_id, scheduled_for)).fetchone()
        if existing:
            flash("An inspection is already scheduled for this officer and date.", "warning")
            return redirect(url_for('schedule_project_inspection', project_id=project_id))
        cursor = g.db.execute("""
            INSERT INTO project_inspection_schedules (
                project_id, scheduled_by_user_id, inspector_user_id,
                scheduled_for, notes
            ) VALUES (?, ?, ?, ?, ?)
        """, (project_id, g.user['id'], inspector_id, scheduled_for, notes or None))
        schedule_id = cursor.lastrowid
        record_audit_log(
            'project.inspection_scheduled', 'inspection_schedule', schedule_id,
            new_values={
                'project_id': project_id, 'inspector_user_id': inspector_id,
                'scheduled_for': scheduled_for
            }
        )
        title = 'Project inspection scheduled'
        message = f"An inspection for {project['project_name'][:100]} is scheduled on {scheduled_for}."
        duplicate = g.db.execute("""
            SELECT id FROM notifications
            WHERE user_id = ? AND title = ? AND message = ?
        """, (inspector_id, title, message)).fetchone()
        if not duplicate:
            g.db.execute("""
                INSERT INTO notifications (
                    user_id, title, message, link, notification_type
                ) VALUES (?, ?, ?, '/officer/inspections', 'info')
            """, (inspector_id, title, message))
        g.db.commit()
        flash("Inspection scheduled and the assigned officer notified.", "success")
        return redirect(url_for('admin_projects') if g.user['role'] == 'admin' else url_for('officer_inspections'))

    if g.user['role'] == 'officer':
        officers = [officer for officer in officers if officer['id'] == g.user['id']]
    return render_template(
        'admin/schedule_inspection.html',
        project=project,
        officers=officers,
        today=date.today().isoformat()
    )


@app.route('/inspection/<int:inspection_id>/photo')
@role_required(['officer', 'admin'])
def inspection_photo(inspection_id):
    inspection = g.db.execute("""
        SELECT i.photo_url, dp.panchayat_id
        FROM inspections i
        JOIN development_projects dp ON dp.id = i.project_id
        WHERE i.id = ?
    """, (inspection_id,)).fetchone()
    if not inspection or not inspection['photo_url']:
        abort(404)
    if g.user['role'] == 'officer' and inspection['panchayat_id'] != g.user['panchayat_id']:
        abort(404)
    filename = os.path.basename(inspection['photo_url'])
    if filename != inspection['photo_url']:
        abort(404)
    path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
    if not os.path.isfile(path):
        abort(404)
    extension = os.path.splitext(filename)[1].lower()
    mimetype = {
        '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
        '.png': 'image/png', '.webp': 'image/webp'
    }.get(extension)
    if not mimetype:
        abort(404)
    response = send_file(path, mimetype=mimetype, conditional=False)
    response.headers['Cache-Control'] = 'no-store, private, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/officer/schools', methods=['GET', 'POST'])
@role_required('officer')
def officer_schools():
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()

    if request.method == 'POST' and 'update_school' in request.form:
        school_id = request.form.get('school_id', type=int)
        condition = request.form.get('classroom_condition', 'Good')
        drinking_water = 1 if request.form.get('has_drinking_water') else 0
        boys_toilet = 1 if request.form.get('has_boys_toilet') else 0
        girls_toilet = 1 if request.form.get('has_girls_toilet') else 0
        electricity = 1 if request.form.get('has_electricity') else 0
        computer_lab = 1 if request.form.get('has_computer_lab') else 0

        cursor.execute("""
            UPDATE schools
            SET classroom_condition = ?, has_drinking_water = ?, has_boys_toilet = ?,
                has_girls_toilet = ?, has_electricity = ?, has_computer_lab = ?,
                last_inspection_date = ?
            WHERE id = ? AND panchayat_id = ?
        """, (condition, drinking_water, boys_toilet, girls_toilet, electricity, computer_lab, str(date.today()), school_id, panchayat_id))
        g.db.commit()
        flash("School infrastructure checklist updated!", "success")
        return redirect(url_for('officer_schools'))

    elif request.method == 'POST' and 'record_meal' in request.form:
        school_id = request.form.get('school_id', type=int)
        date_val = request.form.get('date') or str(date.today())
        menu = request.form.get('menu_served', '').strip()
        students_served = request.form.get('students_served', type=int)
        cleanliness = request.form.get('cleanliness_rating', type=int)
        quality = request.form.get('food_quality_rating', type=int)
        remarks = request.form.get('remarks', '').strip()

        cursor.execute("SELECT id FROM schools WHERE id = ? AND panchayat_id = ?", (school_id, panchayat_id))
        if not cursor.fetchone():
            flash("Unauthorized: School is not within your Gram Panchayat jurisdiction.", "danger")
            return redirect(url_for('officer_schools'))

        cursor.execute("""
            INSERT INTO midday_meal_logs (
                school_id, date, menu_served, students_served, cleanliness_rating,
                food_quality_rating, remarks, recorded_by_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (school_id, date_val, menu, students_served, cleanliness, quality, remarks, g.user['id']))
        g.db.commit()
        flash("Midday meal log entry saved!", "success")
        return redirect(url_for('officer_schools'))

    cursor.execute("SELECT * FROM schools WHERE panchayat_id = ? ORDER BY school_name ASC", (panchayat_id,))
    schools = cursor.fetchall()

    cursor.execute("""
        SELECT m.*, s.school_name
        FROM midday_meal_logs m
        JOIN schools s ON m.school_id = s.id
        WHERE s.panchayat_id = ?
        ORDER BY m.date DESC LIMIT 15
    """, (panchayat_id,))
    meals = cursor.fetchall()

    return render_template('officer/schools.html', schools=schools, meals=meals)

@app.route('/officer/health-camps', methods=['GET', 'POST'])
@role_required('officer')
def officer_health_camps():
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()

    if request.method == 'POST':
        title = request.form.get('camp_title', '').strip()
        camp_date = request.form.get('camp_date')
        start_time = request.form.get('start_time', '').strip()
        end_time = request.form.get('end_time', '').strip()
        venue = request.form.get('venue', '').strip()
        doctors_info = request.form.get('doctors_info', '').strip()
        services = request.form.get('services_offered', '').strip()
        max_reg = request.form.get('max_registrations', type=int)
        try:
            camp_day = datetime.strptime(camp_date or '', '%Y-%m-%d').date()
            start_value = datetime.strptime(start_time, '%I:%M %p').time()
            end_value = datetime.strptime(end_time, '%I:%M %p').time()
        except ValueError:
            flash("Enter a future date and valid 12-hour start and end times (for example 09:30 AM).", "warning")
            return redirect(url_for('officer_health_camps'))
        if (
            not title or len(title) > 160
            or camp_day <= date.today()
            or start_value >= end_value
            or not venue or len(venue) > 250
            or not doctors_info or len(doctors_info) > 500
            or not services or len(services) > 2000
            or max_reg is None or not 1 <= max_reg <= 100000
        ):
            flash("Complete all camp details with a future date, valid times, and a positive registration capacity.", "warning")
            return redirect(url_for('officer_health_camps'))

        cursor.execute("""
            INSERT INTO health_camps (
                panchayat_id, camp_title, camp_date, start_time, end_time,
                venue, doctors_info, services_offered, max_registrations, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Upcoming')
        """, (panchayat_id, title, camp_date, start_time, end_time, venue, doctors_info, services, max_reg))
        cursor.execute("""
            INSERT INTO notifications (user_id, title, message, link, notification_type)
            SELECT id, ?, ?, '/health-camps', 'info'
            FROM users
            WHERE role = 'citizen' AND panchayat_id = ?
        """, (
            f"Upcoming health camp: {title}",
            f"A health camp is scheduled for {camp_date} at {venue}.",
            panchayat_id
        ))
        g.db.commit()

        flash("Health camp published and relevant citizens notified.", "success")
        return redirect(url_for('officer_health_camps'))

    cursor.execute("""
        SELECT h.*,
               (SELECT COUNT(*) FROM health_camp_registrations r
                WHERE r.camp_id = h.id AND r.registration_status = 'Registered') as registered_count
        FROM health_camps h
        WHERE h.panchayat_id = ?
        ORDER BY h.camp_date DESC
    """, (panchayat_id,))
    camps = cursor.fetchall()

    # Registrations for this panchayat's camps
    cursor.execute("""
        SELECT r.*, h.camp_title, h.camp_date, u.name as citizen_account_name
        FROM health_camp_registrations r
        JOIN health_camps h ON r.camp_id = h.id
        JOIN users u ON r.citizen_id = u.id
        WHERE h.panchayat_id = ?
        ORDER BY r.id DESC
    """, (panchayat_id,))
    registrations = cursor.fetchall()

    return render_template('officer/health_camps.html', camps=camps, registrations=registrations)

@app.route('/officer/health-camp-reg/<int:reg_id>/toggle-attended', methods=['POST'])
@role_required('officer')
def toggle_camp_attendance(reg_id):
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()
    cursor.execute("""
        SELECT r.id, r.registration_status
        FROM health_camp_registrations r
        JOIN health_camps h ON r.camp_id = h.id
        WHERE r.id = ? AND h.panchayat_id = ?
    """, (reg_id, panchayat_id))
    registration = cursor.fetchone()
    if not registration:
        flash("Unauthorized: Health camp registration does not belong to your Gram Panchayat.", "danger")
        return redirect(url_for('officer_health_camps'))
    if registration['registration_status'] != 'Registered':
        flash("Cancelled registrations cannot be marked as attended.", "warning")
        return redirect(url_for('officer_health_camps'))
    cursor.execute("""
        UPDATE health_camp_registrations
        SET attended = CASE WHEN attended = 1 THEN 0 ELSE 1 END
        WHERE id = ? AND registration_status = 'Registered'
    """, (reg_id,))
    g.db.commit()
    flash("Attendance status toggled.", "info")
    return redirect(url_for('officer_health_camps'))

# -------------------------------------------------------------
# Admin Routes
# -------------------------------------------------------------
@app.route('/admin/dashboard')
@role_required('admin')
def admin_dashboard():
    cursor = g.db.cursor()

    # High-level KPIs
    cursor.execute("SELECT COUNT(*) FROM panchayats")
    panchayats_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'officer'")
    officers_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'citizen'")
    citizens_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM complaints")
    total_complaints = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM complaints WHERE status = 'Resolved'")
    resolved_complaints = cursor.fetchone()[0]

    cursor.execute("""
        SELECT AVG(julianday(resolved.resolved_at) - julianday(c.created_at))
        FROM complaints c
        JOIN (
            SELECT complaint_id, MIN(created_at) AS resolved_at
            FROM complaint_logs
            WHERE new_status = 'Resolved' AND created_at IS NOT NULL
            GROUP BY complaint_id
        ) resolved ON resolved.complaint_id = c.id
        WHERE c.status = 'Resolved'
          AND julianday(resolved.resolved_at) >= julianday(c.created_at)
    """)
    average_resolution_days = cursor.fetchone()[0]

    cursor.execute("SELECT SUM(sanctioned_amount), SUM(expenditure_amount) FROM development_projects")
    b_stats = cursor.fetchone()
    total_sanctioned = b_stats[0]
    total_spent = b_stats[1]

    # Panchayat-level performance: show active panchayats
    cursor.execute("""
        SELECT p.*,
               (SELECT COUNT(*) FROM complaints c WHERE c.panchayat_id = p.id) as complaint_count,
               (SELECT COUNT(*) FROM complaints c WHERE c.panchayat_id = p.id AND c.status = 'Resolved') as resolved_count,
               (SELECT COUNT(*) FROM development_projects dp WHERE dp.panchayat_id = p.id) as project_count,
               COALESCE((SELECT SUM(dp.sanctioned_amount) FROM development_projects dp WHERE dp.panchayat_id = p.id), 0) as project_sanctioned_amount,
               COALESCE((SELECT SUM(dp.expenditure_amount) FROM development_projects dp WHERE dp.panchayat_id = p.id), 0) as project_spent_amount,
               (SELECT u.name FROM users u WHERE u.panchayat_id = p.id AND u.role = 'officer' LIMIT 1) as officer_name
        FROM panchayats p
        WHERE p.id IN (
            SELECT DISTINCT panchayat_id FROM complaints WHERE panchayat_id IS NOT NULL
            UNION
            SELECT DISTINCT panchayat_id FROM users WHERE panchayat_id IS NOT NULL
            UNION
            SELECT DISTINCT panchayat_id FROM development_projects WHERE panchayat_id IS NOT NULL
        )
        ORDER BY complaint_count DESC, p.name ASC
        LIMIT 15
    """)
    panchayats_table = cursor.fetchall()

    # Recent complaints across platform
    cursor.execute("""
        SELECT c.*, p.name as panchayat_name, u.name as citizen_name
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        JOIN users u ON c.citizen_id = u.id
        ORDER BY c.created_at DESC LIMIT 6
    """)
    recent_complaints = cursor.fetchall()

    return render_template(
        'admin/dashboard.html',
        panchayats_count=panchayats_count,
        officers_count=officers_count,
        citizens_count=citizens_count,
        total_complaints=total_complaints,
        resolved_complaints=resolved_complaints,
        resolution_rate=int((resolved_complaints / total_complaints * 100)) if total_complaints else None,
        average_resolution_days=average_resolution_days,
        total_sanctioned=total_sanctioned,
        total_spent=total_spent,
        panchayats_table=panchayats_table,
        recent_complaints=recent_complaints
    )

@app.route('/admin/panchayats', methods=['GET', 'POST'])
@role_required('admin')
def admin_panchayats():
    cursor = g.db.cursor()

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        code = request.form.get('code', '').strip().upper()
        block = request.form.get('block', '').strip()
        district = request.form.get('district', '').strip()
        state = 'Karnataka'
        population = request.form.get('population', type=int) or 0
        total_budget = request.form.get('total_budget', type=float) or 0.0
        latitude = request.form.get('latitude', type=float)
        longitude = request.form.get('longitude', type=float)

        cursor.execute("SELECT id FROM panchayats WHERE code = ?", (code,))
        if cursor.fetchone():
            flash(f"A Gram Panchayat with code '{code}' already exists.", "danger")
            return redirect(url_for('admin_panchayats'))

        cursor.execute("""
            INSERT INTO panchayats (name, code, block, district, state, population, total_budget, allocated_budget, spent_budget, latitude, longitude)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
        """, (name, code, block, district, state, population, total_budget, total_budget, latitude, longitude))
        g.db.commit()

        flash(f"Gram Panchayat '{name}' registered successfully!", "success")
        return redirect(url_for('admin_panchayats'))

    search_q = request.args.get('q', '').strip()
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 30
    offset = (page - 1) * per_page

    where_clause = ""
    params = []
    if search_q:
        where_clause = "WHERE p.name LIKE ? OR p.code LIKE ? OR p.district LIKE ? OR p.block LIKE ?"
        term = f"%{search_q}%"
        params = [term, term, term, term]

    cursor.execute(f"SELECT COUNT(*) FROM panchayats p {where_clause}", params)
    total_count = cursor.fetchone()[0]
    total_pages = max(1, (total_count + per_page - 1) // per_page)

    cursor.execute(f"""
        SELECT p.*,
               (SELECT COUNT(*) FROM complaints c WHERE c.panchayat_id = p.id) as complaint_count,
               (SELECT COUNT(*) FROM users u WHERE u.panchayat_id = p.id AND u.role = 'officer') as officer_count
        FROM panchayats p
        {where_clause}
        ORDER BY p.name ASC
        LIMIT ? OFFSET ?
    """, params + [per_page, offset])
    panchayats = cursor.fetchall()

    return render_template(
        'admin/panchayats.html',
        panchayats=panchayats,
        search_q=search_q,
        page=page,
        total_pages=total_pages,
        total_count=total_count
    )

@app.route('/admin/officers', methods=['GET', 'POST'])
@role_required('admin')
def admin_officers():
    cursor = g.db.cursor()

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        phone = request.form.get('phone', '').strip()
        panchayat_id = request.form.get('panchayat_id', type=int)
        state_id = request.form.get('state_id', 'karnataka').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()
        address = request.form.get('address', '').strip()

        location = validate_location_hierarchy(
            g.db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        if (
            not valid_person_name(name)
            or not re.fullmatch(r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$', email)
            or not re.fullmatch(r'[6-9]\d{9}', phone)
            or len(address) > 500
            or len(password) < 8
            or not re.search(r'[A-Z]', password)
            or not re.search(r'[a-z]', password)
            or not re.search(r'\d', password)
        ):
            flash("Enter valid officer details and a password of at least 8 characters with uppercase, lowercase, and a number.", "danger")
            return redirect(url_for('admin_officers'))
        if not location:
            flash("The selected district, taluk, and Gram Panchayat combination is invalid.", "danger")
            return redirect(url_for('admin_officers'))
        if panchayat_id and panchayat_id != location['panchayat_id']:
            flash("The selected Gram Panchayat does not match the location selection.", "danger")
            return redirect(url_for('admin_officers'))

        cursor.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,))
        if cursor.fetchone():
            flash("An account with this email already exists.", "danger")
            return redirect(url_for('admin_officers'))

        pwd_hash = generate_password_hash(password)
        cursor.execute("""
            INSERT INTO users (
                name, email, password_hash, role, phone, panchayat_id, address,
                state_id, district_id, taluk_id, gram_panchayat_id, account_status
            ) VALUES (?, ?, ?, 'officer', ?, ?, ?, ?, ?, ?, ?, 'active')
        """, (
            name, email, pwd_hash, phone, location['panchayat_id'], address,
            state_id, district_id, taluk_id, gram_panchayat_id
        ))
        officer_id = cursor.lastrowid
        record_audit_log(
            'officer.created', 'user', officer_id,
            new_values={
                'name': name, 'email': email, 'panchayat_id': location['panchayat_id'],
                'role': 'officer', 'account_status': 'active'
            }
        )
        g.db.commit()

        flash(f"Officer '{name}' created and assigned to Gram Panchayat!", "success")
        return redirect(url_for('admin_officers'))

    cursor.execute("""
        SELECT u.id, u.name, u.email, u.phone, u.panchayat_id, u.account_status,
               u.created_at, p.name AS panchayat_name, d.name AS district_name,
               t.name AS taluk_name,
               (SELECT COUNT(*) FROM complaints c WHERE c.assigned_officer_id = u.id) AS assigned_complaints,
               (SELECT MAX(cl.created_at) FROM complaint_logs cl
                WHERE cl.action_by_user_id = u.id) AS last_activity
        FROM users u
        LEFT JOIN panchayats p ON u.panchayat_id = p.id
        LEFT JOIN gram_panchayats gp ON gp.id = COALESCE(u.gram_panchayat_id, p.code)
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
        WHERE u.role = 'officer'
        ORDER BY u.name ASC
    """)
    officers = cursor.fetchall()

    return render_template('admin/officers.html', officers=officers)


@app.route('/admin/officers/<int:officer_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def admin_edit_officer(officer_id):
    officer = g.db.execute("""
        SELECT u.id, u.name, u.email, u.phone, u.address, u.panchayat_id,
               COALESCE(u.state_id, s.id) AS state_id,
               COALESCE(u.district_id, d.id) AS district_id,
               COALESCE(u.taluk_id, t.id) AS taluk_id,
               COALESCE(u.gram_panchayat_id, gp.id) AS gram_panchayat_id,
               u.account_status
        FROM users u LEFT JOIN panchayats p ON p.id = u.panchayat_id
        LEFT JOIN gram_panchayats gp ON gp.id = COALESCE(u.gram_panchayat_id, p.code)
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
        LEFT JOIN states s ON s.id = d.state_id
        WHERE u.id = ? AND u.role = 'officer'
    """, (officer_id,)).fetchone()
    if not officer:
        abort(404)

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        phone = request.form.get('phone', '').strip()
        address = request.form.get('address', '').strip()
        state_id = request.form.get('state_id', '').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()
        location = validate_location_hierarchy(
            g.db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        email_taken = g.db.execute("""
            SELECT id FROM users WHERE LOWER(email) = ? AND id != ?
        """, (email, officer_id)).fetchone()
        if (
            not valid_person_name(name)
            or not re.fullmatch(r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$', email)
            or not re.fullmatch(r'[6-9]\d{9}', phone)
            or len(address) > 500
            or email_taken
            or not location
        ):
            flash("Enter valid officer details and a valid district, taluk, and Gram Panchayat combination.", "danger")
            return redirect(url_for('admin_edit_officer', officer_id=officer_id))

        before = {
            'name': officer['name'], 'email': officer['email'], 'phone': officer['phone'],
            'address': officer['address'], 'panchayat_id': officer['panchayat_id']
        }
        after = {
            'name': name, 'email': email, 'phone': phone,
            'address': address, 'panchayat_id': location['panchayat_id']
        }
        g.db.execute("""
            UPDATE users
            SET name = ?, email = ?, phone = ?, address = ?,
                panchayat_id = ?, state_id = ?, district_id = ?,
                taluk_id = ?, gram_panchayat_id = ?
            WHERE id = ? AND role = 'officer'
        """, (
            name, email, phone, address, location['panchayat_id'],
            state_id, district_id, taluk_id, gram_panchayat_id, officer_id
        ))
        record_audit_log('officer.updated', 'user', officer_id, before, after)
        g.db.commit()
        flash("Officer details and assigned jurisdiction updated.", "success")
        return redirect(url_for('admin_officers'))

    return render_template('admin/officer_edit.html', officer=officer)


@app.route('/admin/officers/<int:officer_id>/status', methods=['POST'])
@role_required('admin')
def admin_set_officer_status(officer_id):
    status = request.form.get('account_status', '').strip().lower()
    if status not in {'active', 'inactive'}:
        abort(400)
    if officer_id == g.user['id']:
        flash("You cannot deactivate your own administrator account as an officer.", "warning")
        return redirect(url_for('admin_officers'))
    officer = g.db.execute("""
        SELECT id, account_status FROM users WHERE id = ? AND role = 'officer'
    """, (officer_id,)).fetchone()
    if not officer:
        abort(404)
    g.db.execute(
        "UPDATE users SET account_status = ? WHERE id = ? AND role = 'officer'",
        (status, officer_id)
    )
    record_audit_log(
        'officer.status_changed', 'user', officer_id,
        {'account_status': officer['account_status']},
        {'account_status': status}
    )
    g.db.commit()
    flash("Officer account status updated.", "success")
    return redirect(url_for('admin_officers'))


@app.route('/admin/officers/<int:officer_id>/reset-password', methods=['POST'])
@role_required('admin')
def admin_reset_officer_password(officer_id):
    if enforce_rate_limit('admin-password-reset', 5, 3600):
        flash("Too many password resets. Try again later.", "warning")
        return redirect(url_for('admin_edit_officer', officer_id=officer_id))
    password = request.form.get('password', '')
    if (
        len(password) < 8 or not re.search(r'[A-Z]', password)
        or not re.search(r'[a-z]', password) or not re.search(r'\d', password)
    ):
        flash("New password must be at least 8 characters and include uppercase, lowercase, and a number.", "danger")
        return redirect(url_for('admin_edit_officer', officer_id=officer_id))
    officer = g.db.execute(
        "SELECT id FROM users WHERE id = ? AND role = 'officer'",
        (officer_id,)
    ).fetchone()
    if not officer:
        abort(404)
    g.db.execute(
        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ? AND role = 'officer'",
        (generate_password_hash(password), officer_id)
    )
    record_audit_log(
        'officer.password_reset', 'user', officer_id,
        new_values={'password_reset': True}
    )
    g.db.commit()
    flash("Officer password reset. The password itself is not recorded.", "success")
    return redirect(url_for('admin_edit_officer', officer_id=officer_id))


@app.route('/admin/officers/<int:officer_id>/activity')
@role_required('admin')
def admin_officer_activity(officer_id):
    officer = g.db.execute(
        "SELECT id, name, email FROM users WHERE id = ? AND role = 'officer'",
        (officer_id,)
    ).fetchone()
    if not officer:
        abort(404)
    activity = g.db.execute("""
        SELECT action, target_type, target_id, previous_values, new_values,
               ip_address, created_at
        FROM audit_logs
        WHERE actor_user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT 100
    """, (officer_id,)).fetchall()
    return render_template(
        'admin/officer_activity.html',
        officer=officer,
        activity=activity
    )


@app.route('/admin/complaints', methods=['GET', 'POST'])
@role_required('admin')
def admin_complaints():
    if request.method == 'POST':
        complaint_id = request.form.get('complaint_id', type=int)
        officer_id = request.form.get('officer_id', type=int)
        complaint = g.db.execute("""
            SELECT id, tracking_id, title, panchayat_id, status, assigned_officer_id
            FROM complaints WHERE id = ?
        """, (complaint_id,)).fetchone()
        officer = g.db.execute("""
            SELECT id, name, panchayat_id FROM users
            WHERE id = ? AND role = 'officer' AND LOWER(account_status) = 'active'
        """, (officer_id,)).fetchone()
        if not complaint or not officer:
            flash("Select an existing complaint and an active officer.", "warning")
            return redirect(url_for('admin_complaints'))
        if complaint['panchayat_id'] != officer['panchayat_id']:
            flash("An officer can only be assigned complaints in their own Gram Panchayat.", "danger")
            return redirect(url_for('admin_complaints'))
        if complaint['assigned_officer_id'] == officer['id']:
            flash("This complaint is already assigned to that officer.", "info")
            return redirect(url_for('admin_complaints'))

        old_officer_id = complaint['assigned_officer_id']
        old_status = complaint['status']
        new_status = 'Assigned' if old_status == 'Pending' else old_status
        cursor = g.db.execute("""
            UPDATE complaints
            SET assigned_officer_id = ?, status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (officer['id'], new_status, complaint['id']))
        if cursor.rowcount != 1:
            abort(409)
        log_cursor = g.db.execute("""
            INSERT INTO complaint_logs (
                complaint_id, action_by_user_id, old_status, new_status, notes,
                visibility, previous_assigned_officer_id, new_assigned_officer_id
            ) VALUES (?, ?, ?, ?, ?, 'internal', ?, ?)
        """, (
            complaint['id'], g.user['id'], old_status, new_status,
            'Complaint assignment changed by an administrator.',
            old_officer_id, officer['id']
        ))
        assignment_event_id = log_cursor.lastrowid
        record_audit_log(
            'complaint.assigned', 'complaint', complaint['id'],
            {'assigned_officer_id': old_officer_id, 'status': old_status},
            {'assigned_officer_id': officer['id'], 'status': new_status}
        )
        notification_title = f"Complaint assigned: {complaint['tracking_id']}"
        notification_message = f"{complaint['title']} has been assigned to you."
        notification_link = (
            f"/officer/complaint/{complaint['id']}?assignment_event={assignment_event_id}"
        )
        duplicate = g.db.execute("""
            SELECT id FROM notifications
            WHERE user_id = ? AND link = ?
        """, (officer['id'], notification_link)).fetchone()
        if not duplicate:
            g.db.execute("""
                INSERT INTO notifications (
                    user_id, title, message, link, notification_type
                ) VALUES (?, ?, ?, ?, 'info')
            """, (
                officer['id'], notification_title, notification_message,
                notification_link
            ))
        if old_officer_id:
            previous_notice = f"Assignment changed: {complaint['tracking_id']}"
            previous_link = (
                f"/officer/complaints?assignment_event={assignment_event_id}"
            )
            g.db.execute("""
                INSERT INTO notifications (
                    user_id, title, message, link, notification_type
                )
                SELECT ?, ?, ?, ?, 'info'
                WHERE NOT EXISTS (
                    SELECT 1 FROM notifications WHERE user_id = ? AND link = ?
                )
            """, (
                old_officer_id, previous_notice,
                f"{complaint['tracking_id']} is now assigned to another officer.",
                previous_link, old_officer_id, previous_link
            ))
        g.db.commit()
        flash(f"Complaint {complaint['tracking_id']} assigned to {officer['name']}.", "success")
        return redirect(url_for('admin_complaints'))

    search = request.args.get('q', '').strip()[:100]
    status_filter = request.args.get('status', '').strip()
    district_filter = request.args.get('district_id', '').strip()
    taluk_filter = request.args.get('taluk_id', '').strip()
    gram_panchayat_filter = request.args.get('gram_panchayat_id', '').strip()
    clauses = []
    params = []
    if search:
        clauses.append('(c.tracking_id LIKE ? OR c.title LIKE ?)')
        params.extend(['%' + search + '%', '%' + search + '%'])
    if status_filter in {'Pending', 'Assigned', 'In Progress', 'Resolved', 'Rejected'}:
        clauses.append('c.status = ?')
        params.append(status_filter)
    if district_filter:
        clauses.append('d.id = ?')
        params.append(district_filter)
    if taluk_filter:
        clauses.append('t.id = ?')
        params.append(taluk_filter)
    if gram_panchayat_filter:
        clauses.append('gp.id = ?')
        params.append(gram_panchayat_filter)
    where_sql = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    complaints = g.db.execute("""
        SELECT c.id, c.tracking_id, c.title, c.category, c.status,
               c.created_at, c.panchayat_id, c.assigned_officer_id,
               p.name AS panchayat_name, u.name AS citizen_name,
               assigned.name AS assigned_officer_name,
               d.name AS district_name, t.name AS taluk_name,
               (SELECT cl.created_at FROM complaint_logs cl
                WHERE cl.complaint_id = c.id
                ORDER BY cl.created_at DESC, cl.id DESC LIMIT 1) AS last_activity
        FROM complaints c
        JOIN panchayats p ON p.id = c.panchayat_id
        JOIN users u ON u.id = c.citizen_id
        LEFT JOIN users assigned ON assigned.id = c.assigned_officer_id
        LEFT JOIN gram_panchayats gp ON gp.lgd_code = p.code
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
        %s
        ORDER BY CASE c.status WHEN 'Pending' THEN 0 WHEN 'Assigned' THEN 1
                               WHEN 'In Progress' THEN 2 ELSE 3 END,
                 c.created_at DESC
        LIMIT 200
    """ % where_sql, params).fetchall()
    officers = g.db.execute("""
        SELECT id, name, panchayat_id FROM users
        WHERE role = 'officer' AND LOWER(account_status) = 'active'
        ORDER BY name
    """).fetchall()
    return render_template(
        'admin/complaints.html',
        complaints=complaints,
        officers=officers,
        search=search,
        status_filter=status_filter,
        district_filter=district_filter,
        taluk_filter=taluk_filter,
        gram_panchayat_filter=gram_panchayat_filter
    )


@app.route('/admin/projects', methods=['GET', 'POST'])
@role_required('admin')
def admin_projects():
    cursor = g.db.cursor()

    if request.method == 'POST':
        panchayat_id = request.form.get('panchayat_id', type=int)
        state_id = request.form.get('state_id', 'karnataka').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()
        project_name = request.form.get('project_name', '').strip()
        category = request.form.get('category', '').strip()
        description = request.form.get('description', '').strip()
        estimated_amount = request.form.get('estimated_amount', type=float)
        village_name = request.form.get('village_name', '').strip()
        department = request.form.get('responsible_department', '').strip()
        contractor_name = request.form.get('contractor_name', '').strip()
        start_date = request.form.get('start_date', '').strip() or None
        target_date = request.form.get('target_date', '').strip() or None
        location = validate_location_hierarchy(
            g.db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        try:
            if start_date:
                datetime.strptime(start_date, '%Y-%m-%d')
            if target_date:
                datetime.strptime(target_date, '%Y-%m-%d')
            valid_dates = not (
                start_date and target_date and target_date < start_date
            )
        except ValueError:
            valid_dates = False
        if (
            not location
            or (panchayat_id and panchayat_id != location['panchayat_id'])
            or not project_name or len(project_name) > 160
            or not category or len(category) > 100
            or not description or len(description) > 10000
            or estimated_amount is None or not math.isfinite(estimated_amount)
            or estimated_amount < 0 or estimated_amount > 1_000_000_000_000
            or len(village_name) > 120 or len(department) > 160
            or len(contractor_name) > 160 or not valid_dates
        ):
            flash("Provide valid project details, a valid location, non-negative estimated budget, and valid dates.", "danger")
            return redirect(url_for('admin_projects'))

        uploaded = []
        try:
            before_photo = store_private_image(request.files.get('before_photo'), 'project_before')
            if before_photo:
                uploaded.append(before_photo)
            after_photo = store_private_image(request.files.get('after_photo'), 'project_after')
            if after_photo:
                uploaded.append(after_photo)
            document = store_private_document(request.files.get('project_document'), 'project_doc')
            if document:
                uploaded.append(document)
        except ValueError as error:
            for filename in uploaded:
                path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
                if os.path.isfile(path):
                    os.remove(path)
            flash(str(error), "warning")
            return redirect(url_for('admin_projects'))

        try:
            cursor.execute("""
                INSERT INTO development_projects (
                    panchayat_id, project_name, category, description,
                    sanctioned_amount, expenditure_amount, contractor_name,
                    start_date, target_date, progress_percent, status,
                    workflow_status, estimated_amount, responsible_department,
                    village_name, before_photo_url, after_photo_url, document_url,
                    updated_at
                ) VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, 0, 'Proposed', 'Draft',
                          ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (
                location['panchayat_id'], project_name, category, description,
                contractor_name or None, start_date, target_date, estimated_amount,
                department or None, village_name or None, before_photo, after_photo,
                document
            ))
            project_id = cursor.lastrowid
            record_audit_log(
                'project.created', 'project', project_id,
                new_values={
                    'project_name': project_name, 'category': category,
                    'panchayat_id': location['panchayat_id'],
                    'estimated_amount': estimated_amount, 'workflow_status': 'Draft'
                }
            )
            g.db.execute("""
                INSERT INTO project_status_events (
                    project_id, actor_user_id, old_status, new_status, remarks
                ) VALUES (?, ?, NULL, 'Draft', 'Project draft created.')
            """, (project_id, g.user['id']))
            g.db.commit()
        except sqlite3.DatabaseError:
            g.db.rollback()
            for filename in uploaded:
                path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
                if os.path.isfile(path):
                    os.remove(path)
            raise

        flash(f"Project '{project_name}' was created as a draft. It is not approved or sanctioned yet.", "success")
        return redirect(url_for('admin_projects'))

    district_filter = request.args.get('district_id', '').strip()
    taluk_filter = request.args.get('taluk_id', '').strip()
    where = []
    params = []
    if district_filter:
        where.append('d.id = ?')
        params.append(district_filter)
    if taluk_filter:
        where.append('t.id = ?')
        params.append(taluk_filter)
    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''
    cursor.execute("""
        SELECT dp.*, p.name AS panchayat_name, d.id AS district_id,
               d.name AS district_name, t.id AS taluk_id, t.name AS taluk_name,
               gp.id AS gram_panchayat_id, gp.name AS gram_panchayat_name
        FROM development_projects dp
        JOIN panchayats p ON dp.panchayat_id = p.id
        LEFT JOIN gram_panchayats gp ON gp.lgd_code = p.code
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
        %s
        ORDER BY dp.id DESC
        LIMIT 200
    """ % where_sql, params)
    projects = cursor.fetchall()

    return render_template(
        'admin/projects.html',
        projects=projects,
        district_filter=district_filter,
        taluk_filter=taluk_filter
    )


PROJECT_WORKFLOW_TRANSITIONS = {
    'Draft': {'Submitted for approval'},
    'Submitted for approval': {'Approved', 'Rejected'},
    'Approved': {'In Progress', 'On Hold'},
    'In Progress': {'On Hold', 'Completed'},
    'On Hold': {'In Progress'},
    'Completed': set(),
    'Rejected': set()
}

PROJECT_LEGACY_STATUS = {
    'Draft': 'Proposed',
    'Submitted for approval': 'Proposed',
    'Approved': 'Approved',
    'In Progress': 'Ongoing',
    'On Hold': 'Halted',
    'Completed': 'Completed',
    'Rejected': 'Proposed'
}


@app.route('/admin/projects/<int:project_id>/workflow', methods=['POST'])
@role_required('admin')
def admin_project_workflow(project_id):
    project = g.db.execute("""
        SELECT id, project_name, panchayat_id, workflow_status, sanctioned_amount
        FROM development_projects WHERE id = ?
    """, (project_id,)).fetchone()
    if not project:
        abort(404)
    new_status = request.form.get('workflow_status', '').strip()
    remarks = request.form.get('remarks', '').strip()
    if new_status not in PROJECT_WORKFLOW_TRANSITIONS.get(project['workflow_status'], set()):
        flash("That project workflow transition is not permitted.", "warning")
        return redirect(url_for('admin_projects'))
    if new_status in {'Rejected', 'On Hold'} and not remarks:
        flash("Provide a reason before rejecting or placing a project on hold.", "warning")
        return redirect(url_for('admin_projects'))
    approved_amount = None
    if new_status == 'Approved':
        approved_amount = request.form.get('approved_amount', type=float)
        if (
            approved_amount is None or not math.isfinite(approved_amount)
            or approved_amount <= 0 or approved_amount > 1_000_000_000_000
        ):
            flash("Enter the approved budget amount to approve this project.", "warning")
            return redirect(url_for('admin_projects'))

    old_status = project['workflow_status']
    if new_status == 'Completed':
        actual_completion_date = request.form.get('actual_completion_date', '').strip()
        try:
            datetime.strptime(actual_completion_date, '%Y-%m-%d')
        except ValueError:
            flash("Enter a valid actual completion date.", "warning")
            return redirect(url_for('admin_projects'))
        g.db.execute("""
            UPDATE development_projects SET actual_completion_date = ?,
                progress_percent = 100 WHERE id = ?
        """, (actual_completion_date, project_id))
    g.db.execute("""
        UPDATE development_projects
        SET workflow_status = ?, status = ?,
            sanctioned_amount = CASE WHEN ? IS NULL THEN sanctioned_amount ELSE ? END,
            approved_by_user_id = CASE WHEN ? = 'Approved' THEN ? ELSE approved_by_user_id END,
            approved_at = CASE WHEN ? = 'Approved' THEN CURRENT_TIMESTAMP ELSE approved_at END,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
    """, (
        new_status, PROJECT_LEGACY_STATUS[new_status],
        approved_amount, approved_amount, new_status, g.user['id'],
        new_status, project_id
    ))
    status_event = g.db.execute("""
        INSERT INTO project_status_events (
            project_id, actor_user_id, old_status, new_status, remarks
        ) VALUES (?, ?, ?, ?, ?)
    """, (project_id, g.user['id'], old_status, new_status, remarks or None))
    status_event_id = status_event.lastrowid
    record_audit_log(
        'project.status_changed', 'project', project_id,
        {'workflow_status': old_status, 'sanctioned_amount': project['sanctioned_amount']},
        {'workflow_status': new_status, 'sanctioned_amount': approved_amount}
        if approved_amount is not None else {'workflow_status': new_status}
    )

    if new_status in {'Approved', 'In Progress', 'On Hold', 'Completed', 'Rejected'}:
        title = f"Village project update: {project['project_name'][:80]}"
        message = f"Project status changed from {old_status} to {new_status}."
        link = f"/budget?project_event={status_event_id}"
        recipients = g.db.execute("""
            SELECT id FROM users
            WHERE panchayat_id = ? AND role IN ('officer', 'citizen')
              AND LOWER(account_status) = 'active'
        """, (project['panchayat_id'],)).fetchall()
        for recipient in recipients:
            duplicate = g.db.execute("""
                SELECT id FROM notifications
                WHERE user_id = ? AND title = ? AND link = ?
                LIMIT 1
            """, (recipient['id'], title, link)).fetchone()
            if not duplicate:
                g.db.execute("""
                    INSERT INTO notifications (
                        user_id, title, message, link, notification_type
                    ) VALUES (?, ?, ?, ?, 'info')
                """, (recipient['id'], title, message, link))
    g.db.commit()
    flash(f"Project workflow updated to {new_status}.", "success")
    return redirect(url_for('admin_projects'))


@app.route('/admin/projects/<int:project_id>/edit', methods=['GET', 'POST'])
@role_required('admin')
def admin_edit_project(project_id):
    project = g.db.execute("""
        SELECT dp.*, p.code AS panchayat_code,
               COALESCE(gp.id, p.code) AS gram_panchayat_id,
               t.id AS taluk_id, d.id AS district_id, s.id AS state_id
        FROM development_projects dp
        JOIN panchayats p ON p.id = dp.panchayat_id
        LEFT JOIN gram_panchayats gp ON gp.lgd_code = p.code
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
        LEFT JOIN states s ON s.id = d.state_id
        WHERE dp.id = ?
    """, (project_id,)).fetchone()
    if not project:
        abort(404)

    if request.method == 'POST':
        name = request.form.get('project_name', '').strip()
        category = request.form.get('category', '').strip()
        description = request.form.get('description', '').strip()
        village_name = request.form.get('village_name', '').strip()
        department = request.form.get('responsible_department', '').strip()
        contractor = request.form.get('contractor_name', '').strip()
        estimated = request.form.get('estimated_amount', type=float)
        start_date = request.form.get('start_date', '').strip() or None
        target_date = request.form.get('target_date', '').strip() or None
        state_id = request.form.get('state_id', '').strip()
        district_id = request.form.get('district_id', '').strip()
        taluk_id = request.form.get('taluk_id', '').strip()
        gram_panchayat_id = request.form.get('gram_panchayat_id', '').strip()
        location = validate_location_hierarchy(
            g.db, state_id, district_id, taluk_id, gram_panchayat_id
        )
        try:
            if start_date:
                datetime.strptime(start_date, '%Y-%m-%d')
            if target_date:
                datetime.strptime(target_date, '%Y-%m-%d')
            valid_dates = not (start_date and target_date and target_date < start_date)
        except ValueError:
            valid_dates = False
        if (
            not name or len(name) > 160 or not category or len(category) > 100
            or not description or len(description) > 10000
            or estimated is None or not math.isfinite(estimated)
            or estimated < 0 or estimated > 1_000_000_000_000
            or len(village_name) > 120 or len(department) > 160
            or len(contractor) > 160 or not valid_dates or not location
        ):
            flash("Provide valid project details, location, budget estimate, and dates.", "danger")
            return redirect(url_for('admin_edit_project', project_id=project_id))

        uploads = {}
        saved_files = []
        try:
            for form_name, column, prefix in (
                ('before_photo', 'before_photo_url', 'project_before'),
                ('after_photo', 'after_photo_url', 'project_after')
            ):
                uploaded_file = store_private_image(request.files.get(form_name), prefix)
                if uploaded_file:
                    uploads[column] = uploaded_file
                    saved_files.append(uploaded_file)
            document = store_private_document(
                request.files.get('project_document'), 'project_doc'
            )
            if document:
                uploads['document_url'] = document
                saved_files.append(document)
        except ValueError as error:
            for filename in saved_files:
                path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
                if os.path.isfile(path):
                    os.remove(path)
            flash(str(error), "warning")
            return redirect(url_for('admin_edit_project', project_id=project_id))

        before = {
            'project_name': project['project_name'], 'category': project['category'],
            'panchayat_id': project['panchayat_id'],
            'estimated_amount': project['estimated_amount'],
            'responsible_department': project['responsible_department']
        }
        after = {
            'project_name': name, 'category': category,
            'panchayat_id': location['panchayat_id'],
            'estimated_amount': estimated, 'responsible_department': department or None
        }
        update_columns = [
            'project_name = ?', 'category = ?', 'description = ?',
            'panchayat_id = ?', 'estimated_amount = ?', 'village_name = ?',
            'responsible_department = ?', 'contractor_name = ?',
            'start_date = ?', 'target_date = ?'
        ]
        values = [
            name, category, description, location['panchayat_id'], estimated,
            village_name or None, department or None, contractor or None,
            start_date, target_date
        ]
        for column, filename in uploads.items():
            update_columns.append(column + ' = ?')
            values.append(filename)
        update_columns.append('updated_at = CURRENT_TIMESTAMP')
        values.append(project_id)
        try:
            g.db.execute(
                'UPDATE development_projects SET ' + ', '.join(update_columns) + ' WHERE id = ?',
                values
            )
            record_audit_log('project.updated', 'project', project_id, before, after)
            g.db.commit()
        except sqlite3.DatabaseError:
            g.db.rollback()
            for filename in saved_files:
                path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
                if os.path.isfile(path):
                    os.remove(path)
            raise
        flash("Project details updated.", "success")
        return redirect(url_for('admin_projects'))

    return render_template('admin/project_edit.html', project=project)


@app.route('/project/<int:project_id>/media/<media_type>')
@role_required(['officer', 'admin'])
def project_media(project_id, media_type):
    columns = {
        'before': ('before_photo_url', False),
        'after': ('after_photo_url', False),
        'document': ('document_url', True)
    }
    if media_type not in columns:
        abort(404)
    column, as_attachment = columns[media_type]
    project = g.db.execute(
        'SELECT panchayat_id, ' + column + ' AS filename '
        'FROM development_projects WHERE id = ?',
        (project_id,)
    ).fetchone()
    if not project or not project['filename']:
        abort(404)
    if g.user['role'] == 'officer' and project['panchayat_id'] != g.user['panchayat_id']:
        abort(404)
    filename = os.path.basename(project['filename'])
    if filename != project['filename']:
        abort(404)
    path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], filename)
    if not os.path.isfile(path):
        abort(404)
    extension = os.path.splitext(filename)[1].lower()
    mimetype = 'application/pdf' if extension == '.pdf' else {
        '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
        '.png': 'image/png', '.webp': 'image/webp'
    }.get(extension)
    if not mimetype:
        abort(404)
    response = send_file(path, mimetype=mimetype, as_attachment=as_attachment, conditional=False)
    response.headers['Cache-Control'] = 'no-store, private, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.route('/admin/audit-logs')
@role_required('admin')
def admin_audit_logs():
    action_filter = request.args.get('action', '').strip()[:100]
    target_filter = request.args.get('target_type', '').strip()[:80]
    actor_filter = request.args.get('actor_id', type=int)
    clauses = []
    params = []
    if action_filter:
        clauses.append('l.action LIKE ?')
        params.append('%' + action_filter + '%')
    if target_filter:
        clauses.append('l.target_type = ?')
        params.append(target_filter)
    if actor_filter:
        clauses.append('l.actor_user_id = ?')
        params.append(actor_filter)
    where_sql = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    logs = g.db.execute("""
        SELECT l.id, l.actor_user_id, l.action, l.target_type, l.target_id,
               l.previous_values, l.new_values, l.ip_address, l.user_agent,
               l.created_at, u.name AS actor_name, u.email AS actor_email
        FROM audit_logs l
        LEFT JOIN users u ON u.id = l.actor_user_id
        %s
        ORDER BY l.created_at DESC, l.id DESC
        LIMIT 200
    """ % where_sql, params).fetchall()
    return render_template(
        'admin/audit_logs.html',
        logs=logs,
        action_filter=action_filter,
        target_filter=target_filter,
        actor_filter=actor_filter
    )


@app.route('/admin/reports')
@role_required('admin')
def admin_reports():
    cursor = g.db.cursor()
    district_filter = request.args.get('district_id', '').strip()
    taluk_filter = request.args.get('taluk_id', '').strip()
    district_conditions = []
    district_params = []
    taluk_conditions = []
    taluk_params = []
    if district_filter:
        district_conditions.append('d.id = ?')
        district_params.append(district_filter)
        taluk_conditions.append('d.id = ?')
        taluk_params.append(district_filter)
    if taluk_filter:
        district_conditions.append(
            'EXISTS (SELECT 1 FROM taluks filter_t WHERE filter_t.district_id = d.id AND filter_t.id = ?)'
        )
        district_params.append(taluk_filter)
        taluk_conditions.append('t.id = ?')
        taluk_params.append(taluk_filter)
    district_where = ('WHERE ' + ' AND '.join(district_conditions)) if district_conditions else ''
    taluk_where = ('WHERE ' + ' AND '.join(taluk_conditions)) if taluk_conditions else ''

    # Category statistics
    cursor.execute("""
        SELECT category, COUNT(*) as count,
               SUM(CASE WHEN status = 'Resolved' THEN 1 ELSE 0 END) as resolved_count
        FROM complaints
        GROUP BY category
    """)
    category_stats = cursor.fetchall()

    # Panchayat performance
    cursor.execute("""
        SELECT p.name,
               COUNT(c.id) as total_complaints,
               SUM(CASE WHEN c.status = 'Resolved' THEN 1 ELSE 0 END) as resolved_count,
               AVG(c.citizen_rating) as avg_rating
        FROM panchayats p
        LEFT JOIN complaints c ON p.id = c.panchayat_id
        GROUP BY p.id
        HAVING COUNT(c.id) > 0
        ORDER BY total_complaints DESC, p.name ASC
    """)
    panchayat_stats = cursor.fetchall()

    cursor.execute("""
        SELECT category, COUNT(*) AS count
        FROM complaints
        GROUP BY category
        ORDER BY category
    """)
    category_chart = [dict(row) for row in cursor.fetchall()]

    cursor.execute("""
        SELECT strftime('%Y-%m', created_at) AS month, COUNT(*) AS count
        FROM complaints
        WHERE created_at IS NOT NULL
          AND date(created_at) >= date('now', 'start of month', '-11 months')
        GROUP BY strftime('%Y-%m', created_at)
        ORDER BY month
    """)
    monthly_complaint_chart = [dict(row) for row in cursor.fetchall()]

    cursor.execute("""
        SELECT status, COUNT(*) AS count
        FROM complaints
        GROUP BY status
        ORDER BY status
    """)
    status_chart = [dict(row) for row in cursor.fetchall()]

    cursor.execute("""
        SELECT category, SUM(sanctioned_amount) AS sanctioned,
               SUM(expenditure_amount) AS spent
        FROM development_projects
        GROUP BY category
        ORDER BY category
    """)
    budget_chart = [dict(row) for row in cursor.fetchall()]

    cursor.execute("""
        SELECT p.name, COUNT(dp.id) AS project_count,
               COALESCE(SUM(dp.sanctioned_amount), 0) AS sanctioned,
               COALESCE(SUM(dp.expenditure_amount), 0) AS spent
        FROM development_projects dp
        JOIN panchayats p ON p.id = dp.panchayat_id
        GROUP BY p.id
        ORDER BY project_count DESC, sanctioned DESC, p.name ASC
        LIMIT 10
    """)
    panchayat_development_chart = [dict(row) for row in cursor.fetchall()]

    cursor.execute("""
        SELECT COUNT(*) AS school_count,
               COALESCE(SUM(CASE WHEN has_drinking_water = 1 THEN 1 ELSE 0 END), 0) AS drinking_water,
               COALESCE(SUM(CASE WHEN has_boys_toilet = 1 THEN 1 ELSE 0 END), 0) AS boys_toilets,
               COALESCE(SUM(CASE WHEN has_girls_toilet = 1 THEN 1 ELSE 0 END), 0) AS girls_toilets,
               COALESCE(SUM(CASE WHEN has_electricity = 1 THEN 1 ELSE 0 END), 0) AS electricity,
               COALESCE(SUM(CASE WHEN has_computer_lab = 1 THEN 1 ELSE 0 END), 0) AS computer_labs,
               COALESCE(SUM(CASE WHEN has_playground = 1 THEN 1 ELSE 0 END), 0) AS playgrounds
        FROM schools
    """)
    school_summary = dict(cursor.fetchone())

    cursor.execute("""
        SELECT h.camp_title, COUNT(r.id) AS registration_count
        FROM health_camps h
        LEFT JOIN health_camp_registrations r ON r.camp_id = h.id
        GROUP BY h.id
        ORDER BY h.camp_date DESC, h.id DESC
        LIMIT 10
    """)
    health_camp_chart = [dict(row) for row in cursor.fetchall()]

    # These are simulated dispatch logs, not proof of a live SMS/email gateway.
    cursor.execute("SELECT * FROM notification_logs ORDER BY created_at DESC LIMIT 20")
    notification_logs = cursor.fetchall()

    cursor.execute("""
        SELECT d.id, d.name, COUNT(DISTINCT gp.id) AS total_panchayats,
               (SELECT COUNT(*) FROM complaints c
                JOIN panchayats p ON p.id = c.panchayat_id
                JOIN gram_panchayats cgp ON cgp.lgd_code = p.code
                JOIN taluks ct ON ct.id = cgp.taluk_id
                WHERE ct.district_id = d.id) AS total_complaints,
               (SELECT COUNT(*) FROM complaints c
                JOIN panchayats p ON p.id = c.panchayat_id
                JOIN gram_panchayats cgp ON cgp.lgd_code = p.code
                JOIN taluks ct ON ct.id = cgp.taluk_id
                WHERE ct.district_id = d.id AND c.status = 'Resolved') AS resolved_complaints,
               (SELECT COUNT(*) FROM development_projects dp
                JOIN panchayats p ON p.id = dp.panchayat_id
                JOIN gram_panchayats pgp ON pgp.lgd_code = p.code
                JOIN taluks pt ON pt.id = pgp.taluk_id
                WHERE pt.district_id = d.id) AS project_count,
               (SELECT COALESCE(SUM(dp.sanctioned_amount), 0)
                FROM development_projects dp
                JOIN panchayats p ON p.id = dp.panchayat_id
                JOIN gram_panchayats pgp ON pgp.lgd_code = p.code
                JOIN taluks pt ON pt.id = pgp.taluk_id
                WHERE pt.district_id = d.id) AS sanctioned_budget,
               (SELECT COALESCE(SUM(dp.expenditure_amount), 0)
                FROM development_projects dp
                JOIN panchayats p ON p.id = dp.panchayat_id
                JOIN gram_panchayats pgp ON pgp.lgd_code = p.code
                JOIN taluks pt ON pt.id = pgp.taluk_id
                WHERE pt.district_id = d.id) AS spent_budget
        FROM districts d
        LEFT JOIN taluks t ON t.district_id = d.id
        LEFT JOIN gram_panchayats gp ON gp.taluk_id = t.id
        %s
        GROUP BY d.id
        ORDER BY d.name
    """ % district_where, district_params)
    district_stats = cursor.fetchall()
    cursor.execute("""
        SELECT t.id, t.name AS taluk_name, d.name AS district_name,
               COUNT(DISTINCT gp.id) AS total_panchayats,
               (SELECT COUNT(*) FROM complaints c
                JOIN panchayats p ON p.id = c.panchayat_id
                JOIN gram_panchayats cgp ON cgp.lgd_code = p.code
                WHERE cgp.taluk_id = t.id AND c.status IN ('Pending', 'Assigned', 'In Progress')) AS pending_complaints,
               (SELECT COUNT(*) FROM complaints c
                JOIN panchayats p ON p.id = c.panchayat_id
                JOIN gram_panchayats cgp ON cgp.lgd_code = p.code
                WHERE cgp.taluk_id = t.id AND c.status = 'Resolved') AS resolved_complaints,
               (SELECT COUNT(*) FROM development_projects dp
                JOIN panchayats p ON p.id = dp.panchayat_id
                JOIN gram_panchayats pgp ON pgp.lgd_code = p.code
                WHERE pgp.taluk_id = t.id) AS project_count,
               (SELECT COALESCE(AVG(dp.progress_percent), 0)
                FROM development_projects dp
                JOIN panchayats p ON p.id = dp.panchayat_id
                JOIN gram_panchayats pgp ON pgp.lgd_code = p.code
                WHERE pgp.taluk_id = t.id) AS average_project_progress
        FROM taluks t
        JOIN districts d ON d.id = t.district_id
        LEFT JOIN gram_panchayats gp ON gp.taluk_id = t.id
        %s
        GROUP BY t.id
        ORDER BY d.name, t.name
    """ % taluk_where, taluk_params)
    taluk_stats = cursor.fetchall()

    return render_template(
        'admin/reports.html',
        category_stats=category_stats,
        panchayat_stats=panchayat_stats,
        notification_logs=notification_logs,
        category_chart=category_chart,
        monthly_complaint_chart=monthly_complaint_chart,
        status_chart=status_chart,
        budget_chart=budget_chart,
        panchayat_development_chart=panchayat_development_chart,
        school_summary=school_summary,
        health_camp_chart=health_camp_chart,
        district_filter=district_filter,
        taluk_filter=taluk_filter,
        district_stats=district_stats,
        taluk_stats=taluk_stats
    )

@app.route('/admin/export/complaints')
@role_required('admin')
def export_complaints_csv():
    cursor = g.db.cursor()
    cursor.execute("""
        SELECT c.tracking_id, c.category, c.subcategory, c.title, c.urgency, c.status,
               p.name as panchayat_name, u.name as citizen_name, c.created_at, c.updated_at
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        JOIN users u ON c.citizen_id = u.id
        ORDER BY c.id DESC
    """)
    rows = cursor.fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Tracking ID', 'Category', 'Subcategory', 'Title', 'Urgency', 'Status', 'Gram Panchayat', 'Citizen Name', 'Filed Date', 'Last Updated'])

    for r in rows:
        writer.writerow([r['tracking_id'], r['category'], r['subcategory'], r['title'], r['urgency'], r['status'], r['panchayat_name'], r['citizen_name'], r['created_at'], r['updated_at']])

    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f"SmartGram_Complaints_{datetime.now().strftime('%Y%m%d')}.csv"
    )

# -------------------------------------------------------------
# Admin Citizen Management
# -------------------------------------------------------------
@app.route('/admin/citizens')
@role_required('admin')
def admin_citizens():
    cursor = g.db.cursor()
    search_q = request.args.get('q', '').strip()
    panchayat_filter = request.args.get('panchayat_id', type=int)
    district_filter = request.args.get('district_id', '').strip()
    taluk_filter = request.args.get('taluk_id', '').strip()
    gram_panchayat_filter = request.args.get('gram_panchayat_id', '').strip()
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 30
    offset = (page - 1) * per_page

    where_clauses = ["u.role = 'citizen'"]
    params = []

    if search_q:
        where_clauses.append("(u.name LIKE ? OR u.email LIKE ? OR u.phone LIKE ? OR p.name LIKE ?)")
        term = f"%{search_q}%"
        params.extend([term, term, term, term])

    if panchayat_filter:
        where_clauses.append("u.panchayat_id = ?")
        params.append(panchayat_filter)
    if district_filter:
        where_clauses.append("d.id = ?")
        params.append(district_filter)
    if taluk_filter:
        where_clauses.append("t.id = ?")
        params.append(taluk_filter)
    if gram_panchayat_filter:
        where_clauses.append("gp.id = ?")
        params.append(gram_panchayat_filter)

    where_sql = " WHERE " + " AND ".join(where_clauses)
    joins = """
        FROM users u
        LEFT JOIN panchayats p ON u.panchayat_id = p.id
        LEFT JOIN gram_panchayats gp ON gp.id = COALESCE(u.gram_panchayat_id, p.code)
        LEFT JOIN taluks t ON t.id = gp.taluk_id
        LEFT JOIN districts d ON d.id = t.district_id
    """

    count_query = f"""
        SELECT COUNT(*)
        {joins}
        {where_sql}
    """
    cursor.execute(count_query, params)
    total_citizens = cursor.fetchone()[0]
    total_pages = max(1, (total_citizens + per_page - 1) // per_page)

    query = f"""
        SELECT u.id, u.name, u.email, u.phone, u.account_status, u.created_at,
               p.id AS panchayat_id, p.name AS panchayat_name,
               d.name AS district_name, t.name AS taluk_name,
               gp.name AS gram_panchayat_name,
               (SELECT COUNT(*) FROM complaints c WHERE c.citizen_id = u.id) as complaint_count,
               (SELECT h.household_number FROM households h
                WHERE h.head_user_id = u.id
                UNION
                SELECT h.household_number FROM households h
                JOIN family_members fm ON fm.household_id = h.id
                WHERE fm.user_id = u.id LIMIT 1) as household_number
        {joins}
        {where_sql}
        ORDER BY u.created_at DESC
        LIMIT ? OFFSET ?
    """
    cursor.execute(query, params + [per_page, offset])
    citizens = cursor.fetchall()

    # KPI counts
    cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'citizen'")
    kpi_total = cursor.fetchone()[0]
    cursor.execute("""
        SELECT COUNT(DISTINCT u.id) FROM users u WHERE u.role = 'citizen' AND (
            u.id IN (SELECT head_user_id FROM households) OR
            u.id IN (SELECT user_id FROM family_members WHERE user_id IS NOT NULL)
        )
    """)
    kpi_in_households = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM complaints")
    kpi_complaints = cursor.fetchone()[0]

    return render_template(
        'admin/citizens.html',
        citizens=citizens,
        search_q=search_q,
        panchayat_filter=panchayat_filter,
        district_filter=district_filter,
        taluk_filter=taluk_filter,
        gram_panchayat_filter=gram_panchayat_filter,
        state_filter=request.args.get('state_id', 'karnataka'),
        page=page,
        total_pages=total_pages,
        total_citizens=total_citizens,
        kpi_total=kpi_total,
        kpi_in_households=kpi_in_households,
        kpi_complaints=kpi_complaints
    )


@app.route('/admin/citizens/<int:citizen_id>/status', methods=['POST'])
@role_required('admin')
def admin_set_citizen_status(citizen_id):
    status = request.form.get('account_status', '').strip().lower()
    if status not in {'active', 'inactive'}:
        abort(400)
    citizen = g.db.execute("""
        SELECT id, account_status FROM users WHERE id = ? AND role = 'citizen'
    """, (citizen_id,)).fetchone()
    if not citizen:
        abort(404)
    g.db.execute(
        "UPDATE users SET account_status = ? WHERE id = ? AND role = 'citizen'",
        (status, citizen_id)
    )
    record_audit_log(
        'citizen.status_changed', 'user', citizen_id,
        {'account_status': citizen['account_status']},
        {'account_status': status}
    )
    g.db.commit()
    flash("Citizen account status updated.", "success")
    return redirect(url_for(
        'admin_citizens',
        q=request.args.get('q', ''),
        district_id=request.args.get('district_id', ''),
        taluk_id=request.args.get('taluk_id', ''),
        gram_panchayat_id=request.args.get('gram_panchayat_id', '')
    ))


@app.route('/admin/citizens/<int:citizen_id>/complaints')
@role_required('admin')
def admin_citizen_complaints(citizen_id):
    citizen = g.db.execute("""
        SELECT id, name, email, phone, account_status
        FROM users WHERE id = ? AND role = 'citizen'
    """, (citizen_id,)).fetchone()
    if not citizen:
        abort(404)
    complaints = g.db.execute("""
        SELECT c.id, c.tracking_id, c.title, c.category, c.status, c.created_at,
               c.updated_at, p.name AS panchayat_name
        FROM complaints c
        JOIN panchayats p ON p.id = c.panchayat_id
        WHERE c.citizen_id = ?
        ORDER BY c.created_at DESC
    """, (citizen_id,)).fetchall()
    return render_template(
        'admin/citizen_complaints.html',
        citizen=citizen,
        complaints=complaints
    )

@app.route('/citizen/household')
@role_required('citizen')
def citizen_household():
    cursor = g.db.cursor()
    cursor.execute("""
        SELECT h.*, u.name as head_name, u.phone as head_phone,
               CASE WHEN h.verification_status = 'Verified' THEN 1 ELSE 0 END as is_verified
        FROM households h
        JOIN users u ON h.head_user_id = u.id
        WHERE h.head_user_id = ? OR h.id IN (
            SELECT fm.household_id FROM family_members fm WHERE fm.user_id = ?
        )
        LIMIT 1
    """, (g.user['id'], g.user['id']))
    household = cursor.fetchone()

    members = []
    if household:
        cursor.execute("""
            SELECT fm.id, fm.household_id, fm.user_id as citizen_user_id,
                   fm.full_name as name, fm.relationship_to_head as relationship,
                   fm.gender, fm.govt_id_masked as masked_id,
                   fm.created_at,
                   (CAST(strftime('%Y', 'now') AS INT) - CAST(strftime('%Y', fm.date_of_birth) AS INT)) as age
            FROM family_members fm
            WHERE fm.household_id = ?
            ORDER BY fm.id ASC
        """, (household['id'],))
        members = cursor.fetchall()

    return render_template('citizen/household.html', household=household, members=members)

@app.route('/citizen/household/register', methods=['POST'])
@role_required('citizen')
def citizen_household_register():
    household_number = request.form.get('household_number', '').strip().upper()
    address = request.form.get('address', '').strip() or g.user['address'] or 'Village Ward'
    ward_number = request.form.get('ward_number', '').strip()
    ration_card_number = request.form.get('ration_card_number', '').strip().upper()
    panchayat_id = g.user['panchayat_id']

    if not household_number:
        flash("Household Number is required.", "danger")
        return redirect(url_for('citizen_household'))

    cursor = g.db.cursor()
    cursor.execute("SELECT id FROM households WHERE panchayat_id = ? AND household_number = ?", (panchayat_id, household_number))
    if cursor.fetchone():
        flash(f"A household with number '{household_number}' is already registered in your Gram Panchayat.", "warning")
        return redirect(url_for('citizen_household'))

    cursor.execute("""
        INSERT INTO households (household_number, panchayat_id, head_user_id, ration_card_number, address, ward_number, verification_status)
        VALUES (?, ?, ?, ?, ?, ?, 'Verified')
    """, (household_number, panchayat_id, g.user['id'], ration_card_number, address, ward_number))
    household_id = cursor.lastrowid

    cursor.execute("""
        INSERT INTO family_members (
            household_id, user_id, full_name, relationship_to_head,
            date_of_birth, gender, govt_id_type, govt_id_masked
        ) VALUES (?, ?, ?, 'Head / Self', '1990-01-01', 'Unspecified', 'Other ID', 'XXXX-XXXX-AUTO')
    """, (household_id, g.user['id'], g.user['name']))

    g.db.commit()
    flash(f"Household #{household_number} registered successfully! You can now add family members.", "success")
    return redirect(url_for('citizen_household'))

@app.route('/citizen/household/add-member', methods=['POST'])
@role_required('citizen')
def citizen_add_family_member():
    name = request.form.get('name', '').strip()
    relationship = request.form.get('relationship', 'Family Member').strip()
    age = request.form.get('age', type=int) or 18
    gender = request.form.get('gender', 'Other').strip()
    raw_id = request.form.get('masked_id', '').strip()

    if len(raw_id) > 4:
        masked_id = f"XXXX-XXXX-{raw_id[-4:]}"
    elif raw_id:
        masked_id = f"XXXX-XXXX-{raw_id}"
    else:
        masked_id = f"DOC-{secrets.token_hex(3).upper()}"

    cursor = g.db.cursor()
    cursor.execute("""
        SELECT h.id
        FROM households h
        WHERE h.head_user_id = ? OR h.id IN (
            SELECT fm.household_id FROM family_members fm WHERE fm.user_id = ?
        )
        LIMIT 1
    """, (g.user['id'], g.user['id']))
    household = cursor.fetchone()

    if not household:
        flash("Please register your household first before adding family members.", "warning")
        return redirect(url_for('citizen_household'))

    birth_year = max(1920, datetime.now().year - age)
    dob = f"{birth_year}-01-01"

    cursor.execute("""
        INSERT INTO family_members (
            household_id, full_name, relationship_to_head, date_of_birth,
            gender, govt_id_type, govt_id_masked
        ) VALUES (?, ?, ?, ?, ?, 'Other ID', ?)
    """, (household['id'], name, relationship, dob, gender, masked_id))
    g.db.commit()

    flash(f"Family member '{name}' added successfully to household!", "success")
    return redirect(url_for('citizen_household'))

@app.route('/officer/households')
@role_required('officer')
def officer_households():
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()
    search_q = request.args.get('q', '').strip()

    query = """
        SELECT h.*, u.name as head_name, u.phone as head_phone,
               CASE WHEN h.verification_status = 'Verified' THEN 1 ELSE 0 END as is_verified,
               (SELECT COUNT(*) FROM family_members fm WHERE fm.household_id = h.id) as total_members
        FROM households h
        JOIN users u ON h.head_user_id = u.id
        WHERE h.panchayat_id = ?
    """
    params = [panchayat_id]
    if search_q:
        query += " AND (h.household_number LIKE ? OR u.name LIKE ? OR h.ration_card_number LIKE ?)"
        term = f"%{search_q}%"
        params.extend([term, term, term])

    query += " ORDER BY h.household_number ASC"
    cursor.execute(query, params)
    households = cursor.fetchall()

    return render_template('officer/households.html', households=households, search_q=search_q)

@app.route('/officer/household/<int:hh_id>/verify', methods=['POST'])
@role_required('officer')
def officer_verify_household(hh_id):
    panchayat_id = g.user['panchayat_id']
    cursor = g.db.cursor()
    cursor.execute("SELECT id, verification_status FROM households WHERE id = ? AND panchayat_id = ?", (hh_id, panchayat_id))
    hh = cursor.fetchone()
    if not hh:
        flash("Household record not found or not in your jurisdiction.", "danger")
        return redirect(url_for('officer_households'))

    new_status = 'Pending' if hh['verification_status'] == 'Verified' else 'Verified'
    cursor.execute("""
        UPDATE households
        SET verification_status = ?, verified_by_officer_id = ?, verified_at = CURRENT_TIMESTAMP
        WHERE id = ?
    """, (new_status, g.user['id'], hh_id))
    g.db.commit()

    flash("Household verification status updated.", "info")
    return redirect(url_for('officer_households'))

# -------------------------------------------------------------
# Common In-App Notifications Drawer
# -------------------------------------------------------------
@app.route('/notifications')
@login_required
def view_notifications():
    cursor = g.db.cursor()
    cursor.execute("""
        SELECT * FROM notifications
        WHERE user_id = ?
        ORDER BY created_at DESC
    """, (g.user['id'],))
    user_notifications = cursor.fetchall()

    return render_template('notifications.html', notifications=user_notifications)

@app.route('/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
def mark_notification_read(notification_id):
    cursor = g.db.cursor()
    cursor.execute(
        "UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?",
        (notification_id, g.user['id'])
    )
    if cursor.rowcount == 0:
        abort(404)
    g.db.commit()
    return redirect(url_for('view_notifications'))

@app.route('/notifications/read-all', methods=['POST'])
@login_required
def mark_all_notifications_read():
    g.db.execute(
        "UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0",
        (g.user['id'],)
    )
    g.db.commit()
    flash("All your notifications are marked as read.", "success")
    return redirect(url_for('view_notifications'))

@app.route('/api/offline/bootstrap')
def offline_bootstrap():
    denied = offline_authorization(('citizen', 'officer'))
    if denied:
        return denied
    if g.user['panchayat_id'] is None:
        return offline_json({'error': 'Your account is not assigned to a Gram Panchayat.'}, 403)

    cursor = g.db.cursor()
    cursor.execute("SELECT id, name FROM panchayats WHERE id = ?", (g.user['panchayat_id'],))
    panchayat = cursor.fetchone()
    if not panchayat:
        return offline_json({'error': 'Your Gram Panchayat assignment is unavailable.'}, 403)

    assigned_complaints = []
    if g.user['role'] == 'officer':
        cursor.execute("""
            SELECT id, tracking_id, category, subcategory, title, description,
                   location_address, latitude, longitude, status, urgency,
                   officer_action_notes, resolution_notes, updated_at, assigned_officer_id
            FROM complaints
            WHERE panchayat_id = ? AND assigned_officer_id = ?
              AND status IN ('Pending', 'Assigned', 'In Progress')
            ORDER BY CASE urgency WHEN 'Critical' THEN 1 WHEN 'High' THEN 2
                                  WHEN 'Medium' THEN 3 ELSE 4 END, created_at DESC
            LIMIT 200
        """, (panchayat['id'], g.user['id']))
        for row in cursor.fetchall():
            complaint = dict(row)
            complaint['offline_version'] = complaint_offline_version(row)
            assigned_complaints.append(complaint)

    return offline_json({
        'identity': {
            'user_id': g.user['id'],
            'role': g.user['role'],
            'panchayat_id': panchayat['id'],
            'panchayat_name': panchayat['name']
        },
        'csrf_token': generate_csrf_token(),
        'categories': {
            category: sorted(subcategories)
            for category, subcategories in OFFLINE_SUBCATEGORIES.items()
        },
        'assigned_complaints': assigned_complaints
    })

@app.route('/api/offline/sync-status')
def offline_sync_status():
    denied = offline_authorization(('citizen', 'officer'))
    if denied:
        return denied

    cursor = g.db.cursor()
    cursor.execute("""
        SELECT record_type, COUNT(*) AS count
        FROM offline_sync_records
        WHERE user_id = ? AND panchayat_id = ?
        GROUP BY record_type
    """, (g.user['id'], g.user['panchayat_id']))
    records = {row['record_type']: row['count'] for row in cursor.fetchall()}
    cursor.execute("""
        SELECT COUNT(*) FROM complaint_attachments
        WHERE user_id = ? AND panchayat_id = ?
    """, (g.user['id'], g.user['panchayat_id']))
    attachment_count = cursor.fetchone()[0]
    cursor.execute("""
        SELECT MAX(synced_at) FROM offline_sync_records
        WHERE user_id = ? AND panchayat_id = ?
    """, (g.user['id'], g.user['panchayat_id']))
    last_sync = cursor.fetchone()[0]
    return offline_json({
        'synced_complaints': records.get('complaint', 0),
        'synced_actions': records.get('action', 0),
        'uploaded_attachments': attachment_count,
        'last_successful_sync': last_sync
    })

@app.route('/api/offline/pending')
def offline_pending():
    denied = offline_authorization(('citizen', 'officer'))
    if denied:
        return denied

    client_uuids = request.args.getlist('client_uuid')
    if len(client_uuids) > 100:
        return offline_json({'error': 'Request no more than 100 client IDs at a time.'}, 400)
    if not client_uuids:
        return offline_json({'records': []})

    canonical_uuids = [offline_uuid(value) for value in client_uuids]
    if any(value is None for value in canonical_uuids):
        return offline_json({'error': 'A client ID is not a valid UUID.'}, 400)

    placeholders = ','.join('?' for _ in canonical_uuids)
    cursor = g.db.cursor()
    cursor.execute(f"""
        SELECT sync.client_uuid, sync.record_type, sync.complaint_id,
               complaint.tracking_id
        FROM offline_sync_records AS sync
        JOIN complaints AS complaint ON complaint.id = sync.complaint_id
        WHERE sync.user_id = ? AND sync.panchayat_id = ?
          AND sync.client_uuid IN ({placeholders})
    """, [g.user['id'], g.user['panchayat_id'], *canonical_uuids])
    return offline_json({'records': [dict(row) for row in cursor.fetchall()]})

@app.route('/api/offline/sync', methods=['POST'])
def offline_sync_complaint():
    denied = offline_authorization(('citizen',))
    if denied:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return offline_json({'error': 'A JSON complaint record is required.'}, 400)
    if not offline_request_identity_matches(payload):
        return offline_json({'error': 'The saved account or Panchayat does not match your current session.'}, 403)

    client_uuid = offline_uuid(payload.get('client_uuid'))
    created_at = offline_created_at(payload.get('created_at'))
    category = payload.get('category')
    subcategory = payload.get('subcategory')
    title = payload.get('title')
    description = payload.get('description')
    location_address = payload.get('location_address', '')
    if not client_uuid or not created_at:
        return offline_json({'error': 'A valid client UUID and creation timestamp are required.'}, 400)
    if (
        not isinstance(category, str)
        or category not in OFFLINE_SUBCATEGORIES
        or not isinstance(subcategory, str)
        or subcategory not in OFFLINE_SUBCATEGORIES[category]
    ):
        return offline_json({'error': 'Select a valid complaint category and subcategory.'}, 400)
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200:
        return offline_json({'error': 'Complaint title is required and must be at most 200 characters.'}, 400)
    if not isinstance(description, str) or not description.strip() or len(description.strip()) > 5000:
        return offline_json({'error': 'Complaint description is required and must be at most 5000 characters.'}, 400)
    if not isinstance(location_address, str) or len(location_address.strip()) > 300:
        return offline_json({'error': 'Location must be at most 300 characters.'}, 400)
    try:
        latitude = parse_offline_coordinate(payload.get('latitude'), -90, 90)
        longitude = parse_offline_coordinate(payload.get('longitude'), -180, 180)
    except ValueError as error:
        return offline_json({'error': str(error)}, 400)
    if (latitude is None) != (longitude is None):
        return offline_json({'error': 'Latitude and longitude must both be provided or both be empty.'}, 400)

    normalized = {
        'client_uuid': client_uuid,
        'user_id': g.user['id'],
        'panchayat_id': g.user['panchayat_id'],
        'record_type': 'complaint',
        'created_at': created_at,
        'category': category,
        'subcategory': subcategory,
        'title': title.strip(),
        'description': description.strip(),
        'location_address': location_address.strip(),
        'latitude': latitude,
        'longitude': longitude
    }
    payload_hash = offline_payload_hash(normalized)
    cursor = g.db.cursor()
    g.db.execute('BEGIN IMMEDIATE')
    cursor.execute("""
        SELECT sync.user_id, sync.panchayat_id, sync.record_type, sync.payload_hash,
               sync.complaint_id, complaint.tracking_id
        FROM offline_sync_records AS sync
        JOIN complaints AS complaint ON complaint.id = sync.complaint_id
        WHERE sync.client_uuid = ?
    """, (client_uuid,))
    existing = cursor.fetchone()
    if existing:
        g.db.commit()
        if (
            existing['user_id'] == g.user['id']
            and existing['panchayat_id'] == g.user['panchayat_id']
            and existing['record_type'] == 'complaint'
            and existing['payload_hash'] == payload_hash
        ):
            return offline_json({
                'client_uuid': client_uuid,
                'complaint_id': existing['complaint_id'],
                'tracking_id': existing['tracking_id'],
                'status': 'synced',
                'duplicate': True,
                'confirmation': 'This complaint was already synchronized.'
            })
        return offline_json({'error': 'This client ID has already been used.'}, 409)

    cursor.execute(
        "SELECT id FROM users WHERE role = 'officer' AND panchayat_id = ? ORDER BY id LIMIT 1",
        (g.user['panchayat_id'],)
    )
    assigned_officer = cursor.fetchone()
    assigned_officer_id = assigned_officer['id'] if assigned_officer else None
    status = 'Assigned' if assigned_officer_id else 'Pending'
    while True:
        tracking_id = f"SG-{datetime.now().year}-{secrets.token_hex(3).upper()}"
        cursor.execute("SELECT 1 FROM complaints WHERE tracking_id = ?", (tracking_id,))
        if not cursor.fetchone():
            break

    cursor.execute("""
        INSERT INTO complaints (
            tracking_id, citizen_id, panchayat_id, category, subcategory, title, description,
            status, urgency, urgency_source, ai_predicted_category, ai_confidence, ai_priority_score,
            ai_summary, location_address, latitude, longitude, assigned_officer_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        tracking_id, g.user['id'], g.user['panchayat_id'], category, subcategory,
        normalized['title'], normalized['description'], status, 'Medium', 'Unassessed',
        None, None, None, None, normalized['location_address'], latitude, longitude,
        assigned_officer_id
    ))
    complaint_id = cursor.lastrowid
    cursor.execute("""
        INSERT INTO complaint_logs (complaint_id, action_by_user_id, old_status, new_status, notes)
        VALUES (?, ?, NULL, ?, ?)
    """, (
        complaint_id, g.user['id'], status,
        f"Complaint submitted offline and synchronized from SmartGram. Client record: {client_uuid}."
    ))
    record_ai_analysis(
        'complaint_classification', 'not_requested',
        panchayat_id=g.user['panchayat_id'], actor_user_id=g.user['id'],
        related_type='complaint', related_id=complaint_id
    )
    cursor.execute("""
        INSERT INTO offline_sync_records (
            client_uuid, user_id, panchayat_id, record_type, complaint_id,
            payload_hash, client_created_at
        ) VALUES (?, ?, ?, 'complaint', ?, ?, ?)
    """, (
        client_uuid, g.user['id'], g.user['panchayat_id'], complaint_id,
        payload_hash, created_at
    ))
    g.db.commit()

    notification_service.notify_complaint_submission(
        citizen_user=g.user,
        complaint_id=complaint_id,
        tracking_id=tracking_id,
        panchayat_id=g.user['panchayat_id'],
        category=category,
        title=normalized['title']
    )
    return offline_json({
        'client_uuid': client_uuid,
        'complaint_id': complaint_id,
        'tracking_id': tracking_id,
        'status': 'synced',
        'duplicate': False,
        'confirmation': f'Complaint synchronized. Tracking ID: {tracking_id}.'
    }, 201)

@app.route('/api/offline/sync-action', methods=['POST'])
def offline_sync_action():
    denied = offline_authorization(('officer',))
    if denied:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return offline_json({'error': 'A JSON officer action is required.'}, 400)
    if not offline_request_identity_matches(payload):
        return offline_json({'error': 'The saved account or Panchayat does not match your current session.'}, 403)

    client_uuid = offline_uuid(payload.get('client_uuid'))
    created_at = offline_created_at(payload.get('created_at'))
    complaint_id = payload.get('server_record_id')
    base_version = payload.get('base_version')
    requested_status = payload.get('status')
    notes = payload.get('notes', '')
    resolution_notes = payload.get('resolution_notes', '')
    if not client_uuid or not created_at or type(complaint_id) is not int or complaint_id < 1:
        return offline_json({'error': 'Valid action, complaint, and creation IDs are required.'}, 400)
    if not isinstance(base_version, str) or len(base_version) != 64:
        return offline_json({'error': 'The action is missing its server version.'}, 400)
    if requested_status is not None and (
        not isinstance(requested_status, str)
        or requested_status not in OFFLINE_STATUS_TRANSITIONS
    ):
        return offline_json({'error': 'Select a valid complaint status.'}, 400)
    if not isinstance(notes, str) or len(notes.strip()) > 2000:
        return offline_json({'error': 'Inspection notes must be at most 2000 characters.'}, 400)
    if not isinstance(resolution_notes, str) or len(resolution_notes.strip()) > 2000:
        return offline_json({'error': 'Resolution notes must be at most 2000 characters.'}, 400)
    notes = notes.strip()
    resolution_notes = resolution_notes.strip()
    if requested_status is None and not notes:
        return offline_json({'error': 'Add inspection notes or a status update.'}, 400)

    normalized = {
        'client_uuid': client_uuid,
        'user_id': g.user['id'],
        'panchayat_id': g.user['panchayat_id'],
        'record_type': 'action',
        'created_at': created_at,
        'complaint_id': complaint_id,
        'base_version': base_version,
        'status': requested_status,
        'notes': notes,
        'resolution_notes': resolution_notes
    }
    payload_hash = offline_payload_hash(normalized)
    cursor = g.db.cursor()
    g.db.execute('BEGIN IMMEDIATE')
    cursor.execute("""
        SELECT user_id, panchayat_id, record_type, payload_hash, complaint_id
        FROM offline_sync_records
        WHERE client_uuid = ?
    """, (client_uuid,))
    existing = cursor.fetchone()
    if existing:
        g.db.commit()
        if (
            existing['user_id'] == g.user['id']
            and existing['panchayat_id'] == g.user['panchayat_id']
            and existing['record_type'] == 'action'
            and existing['payload_hash'] == payload_hash
        ):
            return offline_json({
                'client_uuid': client_uuid,
                'server_record_id': existing['complaint_id'],
                'status': 'synced',
                'duplicate': True,
                'confirmation': 'This officer action was already synchronized.'
            })
        return offline_json({'error': 'This client ID has already been used.'}, 409)

    cursor.execute("""
        SELECT id, tracking_id, status, urgency, officer_action_notes, resolution_notes,
               updated_at, assigned_officer_id, citizen_id
        FROM complaints
        WHERE id = ? AND panchayat_id = ? AND assigned_officer_id = ?
    """, (complaint_id, g.user['panchayat_id'], g.user['id']))
    complaint = cursor.fetchone()
    if not complaint:
        g.db.rollback()
        return offline_json({'error': 'Complaint is no longer assigned to you or is outside your Panchayat.'}, 404)

    current_version = complaint_offline_version(complaint)
    if current_version != base_version:
        g.db.rollback()
        return offline_json({
            'error': 'The complaint changed on the server after it was downloaded.',
            'conflict': True,
            'current': {
                'server_record_id': complaint['id'],
                'tracking_id': complaint['tracking_id'],
                'status': complaint['status'],
                'urgency': complaint['urgency'],
                'officer_action_notes': complaint['officer_action_notes'],
                'resolution_notes': complaint['resolution_notes'],
                'updated_at': complaint['updated_at'],
                'offline_version': current_version
            }
        }, 409)

    new_status = requested_status or complaint['status']
    if new_status != complaint['status'] and new_status not in OFFLINE_STATUS_TRANSITIONS[complaint['status']]:
        g.db.rollback()
        return offline_json({
            'error': f"Status cannot move from {complaint['status']} to {new_status} while offline."
        }, 400)
    if new_status == 'Resolved' and not resolution_notes:
        g.db.rollback()
        return offline_json({'error': 'A resolution report is required before resolving this complaint.'}, 400)
    updated_notes = complaint['officer_action_notes'] or ''
    if notes:
        timestamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        entry = f"[Offline {timestamp}] {notes}"
        updated_notes = f"{updated_notes}\n{entry}".strip()
    updated_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
    updated_resolution = resolution_notes if new_status == 'Resolved' else complaint['resolution_notes']
    cursor.execute("""
        UPDATE complaints
        SET status = ?, officer_action_notes = ?, resolution_notes = ?, updated_at = ?
        WHERE id = ? AND panchayat_id = ? AND assigned_officer_id = ?
    """, (
        new_status, updated_notes, updated_resolution, updated_at, complaint_id,
        g.user['panchayat_id'], g.user['id']
    ))
    cursor.execute("""
        INSERT INTO complaint_logs (complaint_id, action_by_user_id, old_status, new_status, notes)
        VALUES (?, ?, ?, ?, ?)
    """, (
        complaint_id, g.user['id'], complaint['status'], new_status,
        notes or resolution_notes or f"Status updated to {new_status} offline."
    ))
    cursor.execute("""
        INSERT INTO offline_sync_records (
            client_uuid, user_id, panchayat_id, record_type, complaint_id,
            payload_hash, client_created_at
        ) VALUES (?, ?, ?, 'action', ?, ?, ?)
    """, (
        client_uuid, g.user['id'], g.user['panchayat_id'], complaint_id,
        payload_hash, created_at
    ))
    cursor.execute("""
        SELECT id, tracking_id, status, urgency, officer_action_notes,
               resolution_notes, updated_at, assigned_officer_id
        FROM complaints WHERE id = ?
    """, (complaint_id,))
    updated_complaint = cursor.fetchone()
    new_version = complaint_offline_version(updated_complaint)
    g.db.commit()

    if new_status != complaint['status']:
        notification_service.notify_status_update(
            complaint, new_status, resolution_notes if new_status == 'Resolved' else ""
        )
    return offline_json({
        'client_uuid': client_uuid,
        'server_record_id': complaint_id,
        'tracking_id': complaint['tracking_id'],
        'status_value': new_status,
        'status': 'synced',
        'duplicate': False,
        'offline_version': new_version,
        'confirmation': 'Officer action synchronized.'
    }, 201)

@app.route('/api/offline/complaint/<int:complaint_id>/attachments', methods=['POST'])
def offline_upload_attachment(complaint_id):
    denied = offline_authorization(('citizen',))
    if denied:
        return denied
    try:
        form_user_id = int(request.form.get('user_id', ''))
        form_panchayat_id = int(request.form.get('panchayat_id', ''))
    except ValueError:
        return offline_json({'error': 'Saved account and Panchayat references are required.'}, 400)
    if form_user_id != g.user['id'] or form_panchayat_id != g.user['panchayat_id']:
        return offline_json({'error': 'The saved account or Panchayat does not match your current session.'}, 403)

    client_uuid = offline_uuid(request.form.get('client_uuid'))
    uploaded_file = request.files.get('file')
    if not client_uuid or not uploaded_file or not uploaded_file.filename:
        return offline_json({'error': 'A valid attachment ID and photo are required.'}, 400)
    content = uploaded_file.stream.read(Config.OFFLINE_MAX_PHOTO_BYTES + 1)
    if not content or len(content) > Config.OFFLINE_MAX_PHOTO_BYTES:
        return offline_json({'error': 'Each offline photo must be between 1 byte and 5 MB.'}, 413)
    content_type, extension = detect_offline_image(content)
    if not content_type:
        return offline_json({'error': 'Only valid JPEG, PNG, and WebP image files are accepted.'}, 415)
    if uploaded_file.mimetype not in (content_type, 'application/octet-stream'):
        return offline_json({'error': 'The photo MIME type does not match its file contents.'}, 415)
    content_hash = hashlib.sha256(content).hexdigest()

    cursor = g.db.cursor()
    transaction_active = False
    temporary_path = None
    stored_path = None
    committed = False
    try:
        g.db.execute('BEGIN IMMEDIATE')
        transaction_active = True
        cursor.execute("""
            SELECT id, complaint_id, user_id, panchayat_id, sha256
            FROM complaint_attachments WHERE client_uuid = ?
        """, (client_uuid,))
        existing = cursor.fetchone()
        if existing:
            g.db.commit()
            transaction_active = False
            if (
                existing['complaint_id'] == complaint_id
                and existing['user_id'] == g.user['id']
                and existing['panchayat_id'] == g.user['panchayat_id']
                and existing['sha256'] == content_hash
            ):
                return offline_json({
                    'client_uuid': client_uuid,
                    'attachment_id': existing['id'],
                    'complaint_id': complaint_id,
                    'status': 'synced',
                    'duplicate': True,
                    'url': url_for(
                        'complaint_attachment',
                        complaint_id=complaint_id,
                        attachment_id=existing['id']
                    )
                })
            return offline_json({'error': 'This attachment ID has already been used.'}, 409)

        cursor.execute("""
            SELECT id FROM complaints
            WHERE id = ? AND citizen_id = ? AND panchayat_id = ?
        """, (complaint_id, g.user['id'], g.user['panchayat_id']))
        if not cursor.fetchone():
            g.db.rollback()
            transaction_active = False
            return offline_json({'error': 'Complaint not found for this citizen and Panchayat.'}, 404)

        safe_filename = secure_filename(f"{uuid.uuid4().hex}{extension}")
        temporary_file = tempfile.NamedTemporaryFile(
            mode='wb',
            prefix='.smartgram-upload-',
            suffix='.tmp',
            dir=app.config['UPLOAD_FOLDER'],
            delete=False
        )
        temporary_path = temporary_file.name
        with temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        stored_path = os.path.join(app.config['UPLOAD_FOLDER'], safe_filename)
        os.replace(temporary_path, stored_path)
        temporary_path = None

        cursor.execute("""
            INSERT INTO complaint_attachments (
                client_uuid, complaint_id, user_id, panchayat_id, stored_filename,
                content_type, file_size, sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            client_uuid, complaint_id, g.user['id'], g.user['panchayat_id'],
            safe_filename, content_type, len(content), content_hash
        ))
        attachment_id = cursor.lastrowid
        g.db.commit()
        transaction_active = False
        committed = True
    finally:
        if transaction_active:
            g.db.rollback()
        if temporary_path:
            cleanup_upload(temporary_path)
        if not committed:
            cleanup_upload(stored_path)

    return offline_json({
        'client_uuid': client_uuid,
        'attachment_id': attachment_id,
        'complaint_id': complaint_id,
        'status': 'synced',
        'duplicate': False,
        'url': url_for(
            'complaint_attachment',
            complaint_id=complaint_id,
            attachment_id=attachment_id
        )
    }, 201)

@app.route('/complaint/<int:complaint_id>/attachments/<int:attachment_id>')
@login_required
def complaint_attachment(complaint_id, attachment_id):
    cursor = g.db.cursor()
    cursor.execute("""
        SELECT attachment.stored_filename, attachment.content_type,
               complaint.citizen_id, complaint.panchayat_id
        FROM complaint_attachments AS attachment
        JOIN complaints AS complaint ON complaint.id = attachment.complaint_id
        WHERE attachment.id = ? AND complaint.id = ?
    """, (attachment_id, complaint_id))
    attachment = cursor.fetchone()
    if not attachment:
        abort(404)
    if g.user['role'] == 'citizen' and attachment['citizen_id'] != g.user['id']:
        abort(404)
    if g.user['role'] == 'officer' and attachment['panchayat_id'] != g.user['panchayat_id']:
        abort(404)

    path = os.path.join(app.config['UPLOAD_FOLDER'], attachment['stored_filename'])
    if not os.path.isfile(path):
        abort(404)
    response = send_file(path, mimetype=attachment['content_type'], conditional=False)
    response.headers['Cache-Control'] = 'no-store, private, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

# -------------------------------------------------------------
# AJAX & REST APIs
# -------------------------------------------------------------
@app.route('/api/classify', methods=['POST'])
def api_classify():
    if enforce_rate_limit('complaint-classify', 20, 60):
        return jsonify({'error': 'Too many classification requests. Please try again shortly.'}), 429
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required.'}), 400
    if data.get('consent') is not True:
        return jsonify({'error': 'Explicit consent is required before sending complaint text to Gemini.'}), 400
    title = data.get('title', '')
    description = data.get('description', '')
    if not isinstance(title, str) or not isinstance(description, str):
        return jsonify({'error': 'Title and description must be text.'}), 400
    title = title.strip()[:160]
    description = description.strip()[:5000]
    selected_category = data.get('category', None)

    if not title and not description:
        return jsonify({'error': 'Title or description required.'}), 400
    if selected_category and (
        not isinstance(selected_category, str)
        or selected_category not in COMPLAINT_SUBCATEGORIES
    ):
        return jsonify({'error': 'The selected complaint category is invalid.'}), 400

    try:
        result = classify_complaint_ai(title, description, selected_category)
    except AIUnavailableError:
        record_ai_analysis(
            'complaint_classification', 'unavailable',
            panchayat_id=g.user['panchayat_id'] if g.user else None,
            actor_user_id=g.user['id'] if g.user else None
        )
        g.db.commit()
        return jsonify({'error': 'Gemini analysis is not configured. No classification was generated.'}), 503
    except AIProviderError:
        record_ai_analysis(
            'complaint_classification', 'error',
            panchayat_id=g.user['panchayat_id'] if g.user else None,
            actor_user_id=g.user['id'] if g.user else None
        )
        g.db.commit()
        return jsonify({'error': 'Gemini analysis failed validation. No classification was generated.'}), 502

    record_ai_analysis(
        'complaint_classification', 'complete',
        panchayat_id=g.user['panchayat_id'] if g.user else None,
        actor_user_id=g.user['id'] if g.user else None,
        result=result, confidence=result['confidence']
    )
    g.db.commit()
    return jsonify(result)

@app.route('/api/complaints/geojson')
@login_required
def api_complaints_geojson():
    panchayat_id = request.args.get('panchayat_id', type=int)
    category = request.args.get('category', '')
    status = request.args.get('status', '')

    cursor = g.db.cursor()
    query = """
        SELECT c.id, c.tracking_id, c.title, c.category, c.subcategory, c.status,
               c.urgency, c.latitude, c.longitude, c.location_address, p.name as panchayat_name
        FROM complaints c
        JOIN panchayats p ON c.panchayat_id = p.id
        WHERE c.latitude IS NOT NULL AND c.longitude IS NOT NULL
    """
    scope_sql, params = complaint_visibility_filter()
    query += scope_sql
    if panchayat_id:
        query += " AND c.panchayat_id = ?"
        params.append(panchayat_id)
    if category:
        query += " AND c.category = ?"
        params.append(category)
    if status:
        query += " AND c.status = ?"
        params.append(status)

    cursor.execute(query, params)
    rows = cursor.fetchall()

    features = []
    for r in rows:
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [r['longitude'], r['latitude']]
            },
            "properties": {
                "id": r['id'],
                "tracking_id": r['tracking_id'],
                "title": r['title'],
                "category": r['category'],
                "subcategory": r['subcategory'],
                "status": r['status'],
                "urgency": r['urgency'],
                "location_address": r['location_address'] or '',
                "panchayat_name": r['panchayat_name'],
                "url": url_for('view_complaint', complaint_id=r['id'])
            }
        })

    return jsonify({
        "type": "FeatureCollection",
        "features": features
    })

@app.route('/offline')
def offline_page():
    return render_template('offline.html')

@app.route('/service-worker.js')
def service_worker():
    response = send_file(
        os.path.join(app.static_folder, 'service-worker.js'),
        mimetype='application/javascript'
    )
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response

if __name__ == '__main__':
    init_db()
    seed_reference_data()
    app.run(debug=app.config['DEBUG'], host='0.0.0.0', port=5000)
