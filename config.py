import os
import secrets
from datetime import timedelta

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

if os.environ.get('FLASK_ENV') == 'production':
    os.environ['FLASK_DEBUG'] = '0'

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
    DEBUG = (
        os.environ.get('FLASK_DEBUG', '').lower() in {'1', 'true', 'yes'}
        and os.environ.get('FLASK_ENV') != 'production'
    )
    DATABASE = os.path.join(BASE_DIR, 'smartgram.db')
    UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads')
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB max upload
    OFFLINE_MAX_PHOTO_BYTES = 5 * 1024 * 1024
    OFFLINE_MAX_PHOTOS = 3
    ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'pdf', 'mp3', 'wav', 'ogg'}
    SUPABASE_URL = os.environ.get('SUPABASE_URL', '')
    SUPABASE_ANON_KEY = os.environ.get('SUPABASE_ANON_KEY', '')
    SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')
    
    # Session Cookie Security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = os.environ.get('FLASK_ENV') == 'production'
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    WTF_CSRF_TIME_LIMIT = None
    
    # External API Keys (configured via environment; never expose these to the browser)
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
    GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-2.5-flash')
    GEMINI_TIMEOUT_MS = min(60000, max(1000, int(os.environ.get('GEMINI_TIMEOUT_MS', '12000'))))
    GEMINI_MAX_OUTPUT_TOKENS = min(
        8192, max(128, int(os.environ.get('GEMINI_MAX_OUTPUT_TOKENS', '1200')))
    )
