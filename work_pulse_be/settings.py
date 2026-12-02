import os
from datetime import timedelta

from decouple import config, Csv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SECRET_KEY = config('SECRET_KEY')

DEBUG = config('DEBUG', default=False, cast=bool)
# DEBUG = True
# No "*" fallback: a missing ALLOWED_HOSTS must fail closed (Host-header spoofing), not accept every host.
ALLOWED_HOSTS = [h.strip() for h in config("ALLOWED_HOSTS", default="localhost,127.0.0.1").split(",") if h.strip()]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'core',
    'users',
    'workspaces',
    'clients',
    'projects',
    'tasks',
    'time_entries',
    'approvals',
    'time_off',
    'tags',
    'organization_asset',
    'reports',
    'user_permissions',
    'notifications',
    'purchase_orders',
    'corsheaders',
    'msgraphbackend',

]

MIDDLEWARE = [
    # Must come before any middleware that reads/writes the response body,
    # so compression is applied last (Django's own recommended placement) —
    # otherwise every dashboard/report JSON response ships uncompressed.
    'django.middleware.gzip.GZipMiddleware',
    # A per-request memo for data one request reads many times (stat holidays); see core.utils.request_cache.
    'core.middleware.request_cache_middleware.RequestCacheMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'core.middleware.activity_middleware.ActivityLoggingMiddleware',
    'core.middleware.error_logging_middleware.ErrorLoggingMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'work_pulse_be.urls'

TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [],
    'APP_DIRS': True,
    'OPTIONS': {'context_processors': [
        'django.template.context_processors.debug',
        'django.template.context_processors.request',
        'django.contrib.auth.context_processors.auth',
        'django.contrib.messages.context_processors.messages',
    ]},
}]

WSGI_APPLICATION = 'work_pulse_be.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('DB_NAME'),
        'USER': config('DB_USER'),
        'PASSWORD': config('DB_PASSWORD'),
        'HOST': config('DB_HOST'),
        'PORT': config('DB_PORT'),
        'CONN_MAX_AGE': config('CONN_MAX_AGE', default=60, cast=int),

    }
}

AUTH_USER_MODEL = "users.User"

# Ensure Django uses email for authentication everywhere
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
]

# Django's own default (when this isn't set at all) is an empty list — i.e. no password
# strength rules whatsoever. Set explicitly so validate_password() (used by the
# forgot/reset/change-password endpoints) actually rejects weak passwords.
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {'min_length': 8},
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

LANGUAGE_CODE = 'en-us'
# Every time in the app is Alberta (Mountain) time, whoever enters it and wherever they are: MST in winter,
# MDT in summer. Times are stored in UTC; dates, days and times given without an offset are Mountain time.
TIME_ZONE = 'America/Edmonton'
# TIME_ZONE = 'America/Vancouver'
USE_I18N = True
USE_TZ = True
STATIC_URL = '/static/'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PAGINATION_CLASS': 'core.utils.pagination.StandardPagination',
    'PAGE_SIZE': 20,
    # users/throttles.py. Counted in the shared cache below, per client IP and per email.
    'DEFAULT_THROTTLE_RATES': {
        'login_ip': config('THROTTLE_LOGIN_IP', default='30/min'),
        'login_email': config('THROTTLE_LOGIN_EMAIL', default='15/hour'),
        'forgot_password': '5/hour',
        'forgot_password_email': '3/hour',
    },
    # nginx is the one proxy in front of the app: the client IP is the X-Forwarded-For entry nginx adds, not what
    # the client sends in that header (which would let anyone reset their rate limit by faking it).
    'NUM_PROXIES': 1,
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.MultiPartParser',
        'rest_framework.parsers.FormParser',
    ],
    'EXCEPTION_HANDLER': 'core.utils.exception_handler.custom_exception_handler',
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=60),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=1),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Your Azure AD application keys
MSGRAPH_CLIENT_ID = config('MSGRAPH_CLIENT_ID')
MSGRAPH_TENANT_ID = config('MSGRAPH_TENANT_ID')
MSGRAPH_CLIENT_SECRET = config('MSGRAPH_CLIENT_SECRET')

EMAIL_BACKEND = "msgraphbackend.MSGraphBackend"

# The specific M365 mailbox you want the reset links to come from
MSGRAPH_USER_ID = config('MSGRAPH_USER_ID')
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL')

# Backend's own domain (also used for CSRF_TRUSTED_ORIGINS below) — NOT the frontend.
domain = config('domain', default=None)

# Base URL of the frontend SPA (a different domain from the backend above), used to build
# links inside emails (password reset, etc.).
FRONTEND_URL = config('FRONTEND_URL', default='https://boss.workpulse.ca')

# First number handed out for blank Daily Tickets (paper LEMs) each year; the counter restarts at this
# number every January 1.
DAILY_TICKET_START_NUMBER = config('DAILY_TICKET_START_NUMBER', default=1, cast=int)
PASSWORD_RESET_TIMEOUT_MINUTES = config('PASSWORD_RESET_TIMEOUT_MINUTES', default=60, cast=int)

# CORS settings
CORS_ALLOWED_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://localhost:5173",
    "http://localhost:5174",
    "https://boss.workpulse.ca",
    "https://sysboss.workpulse.ca",
]

# Security settings for HTTPS
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
if domain:
    CSRF_TRUSTED_ORIGINS = [f'https://{domain}']
else:
    CSRF_TRUSTED_ORIGINS = ["https://sysboss.workpulse.ca", "https://boss.workpulse.ca", "http://127.0.0.1:8000",
                            "http://localhost:5173", "http://localhost:5174", "http://localhost:8000"]

CORS_ALLOW_CREDENTIALS = True

# Cookies (Django admin session, CSRF) only over HTTPS outside local development. HSTS is sent by nginx.
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# One cache every app server shares (a database table, created by `python manage.py createcachetable`, which
# entrypoint.sh runs on start): the sign-in rate limits must count across servers and worker restarts.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "django_cache",
    }
}

USE_X_FORWARDED_HOST = True
CORS_ALLOW_HEADERS = [  # Set the headers allowed in the requests
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'Cache-Control',
    'Last-Event-ID'
]

STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

MEDIA_URL = '/media/'
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')

# ── Documents: field ticket PDFs, verification documents, invoices (reports.storage.DocumentStorage) ──
# Stored in this S3 bucket (private; the app serves downloads after checking access). With no bucket set they're
# kept on this server's disk under MEDIA_ROOT/documents instead, so the app works before the keys are added.
AWS_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID', default='')
AWS_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY', default='')
AWS_STORAGE_BUCKET_NAME = config('AWS_STORAGE_BUCKET_NAME', default='')
# Only for S3-compatible services (MinIO, DigitalOcean Spaces...); leave empty for AWS. For Spaces it's the region's
# endpoint, e.g. https://tor1.digitaloceanspaces.com, with AWS_S3_REGION_NAME=tor1.
AWS_S3_ENDPOINT_URL = config('AWS_S3_ENDPOINT_URL', default='') or None
if AWS_S3_ENDPOINT_URL and AWS_STORAGE_BUCKET_NAME:
    # The Spaces dashboard shows the bucket's own address (https://<bucket>.tor1.digitaloceanspaces.com); used as the
    # endpoint it puts every file under an extra <bucket>/ folder, so take the bucket name off the front.
    AWS_S3_ENDPOINT_URL = AWS_S3_ENDPOINT_URL.replace(f'://{AWS_STORAGE_BUCKET_NAME}.', '://', 1).rstrip('/')
AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', default='') or None
# Folder inside the bucket every document goes under.
AWS_DOCUMENTS_PREFIX = config('AWS_DOCUMENTS_PREFIX', default='boss_workpulse')
# Largest verification / invoice file people can upload, in MB.
DOCUMENT_MAX_UPLOAD_MB = config('DOCUMENT_MAX_UPLOAD_MB', default=20, cast=int)
DATA_UPLOAD_MAX_MEMORY_SIZE = (DOCUMENT_MAX_UPLOAD_MB + 1) * 1024 * 1024
