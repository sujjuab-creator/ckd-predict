"""
DATABASE_URL normalisation for MySQL + PyMySQL (e.g. Aiven MySQL).

Aiven's "Service URI" looks like:

    mysql://avnadmin:<password>@<host>:<port>/defaultdb?ssl-mode=REQUIRED

SQLAlchemy forwards every URL query parameter to the DB-API driver as a keyword
argument, and PyMySQL does not understand the MySQL-client option ``ssl-mode``:

    TypeError: Connection.__init__() got an unexpected keyword argument 'ssl-mode'

``normalize_database_url`` therefore:
  * uses the PyMySQL driver for plain ``mysql://`` URLs,
  * removes ``ssl-mode`` (and the ``ssl-ca`` / ``ssl-cert`` / ``ssl-key`` style
    client options) from the URL, and
  * translates them into a proper ``ssl.SSLContext`` passed to PyMySQL through
    SQLAlchemy ``connect_args`` -- SSL is never silently disabled.

ssl-mode semantics (same as the ``mysql`` command-line client):
  REQUIRED / PREFERRED  encrypted connection. Server certificate is verified
                        against a CA when one is configured (DATABASE_SSL_CA or
                        ssl-ca in the URL); otherwise encryption only.
  VERIFY_CA             encrypted + certificate must chain to the CA.
  VERIFY_IDENTITY       VERIFY_CA + the certificate must match the host name.
  DISABLED              no TLS (only when explicitly requested in the URL).

Optional environment variable (no secrets are hard-coded here):
  DATABASE_SSL_CA   Path to the CA certificate file (e.g. Aiven's ca.pem), or the
                    PEM text itself. Enables certificate verification.

Non-MySQL URLs (SQLite for local development/tests) are returned unchanged.
"""
import logging
import os
import re
import ssl
from urllib.parse import quote, unquote

from sqlalchemy.engine import make_url

logger = logging.getLogger('ckd.database')

DEFAULT_CONNECT_TIMEOUT = 10
_MAX_LOGGED_ERROR_CHARS = 300
_URI_CREDENTIAL_RE = re.compile(r'([a-zA-Z][a-zA-Z0-9+.\-]*://)[^/\s@]+@')

SSL_MODES = {'DISABLED', 'PREFERRED', 'REQUIRED', 'VERIFY_CA', 'VERIFY_IDENTITY'}
_MODE_ALIASES = {
    'DISABLE': 'DISABLED', 'FALSE': 'DISABLED', 'OFF': 'DISABLED', '0': 'DISABLED',
    'PREFER': 'PREFERRED',
    'REQUIRE': 'REQUIRED', 'TRUE': 'REQUIRED', 'ON': 'REQUIRED', '1': 'REQUIRED',
    'VERIFY-CA': 'VERIFY_CA', 'VERIFY_FULL': 'VERIFY_IDENTITY', 'VERIFY-FULL': 'VERIFY_IDENTITY',
    'VERIFY-IDENTITY': 'VERIFY_IDENTITY',
}
# URL query keys that belong to the mysql client, not to PyMySQL's Connection()
_SSL_MODE_KEYS = {'ssl-mode', 'ssl_mode', 'sslmode'}
_SSL_FILE_KEYS = {
    'ssl-ca': 'ca', 'ssl_ca': 'ca', 'sslrootcert': 'ca',
    'ssl-cert': 'cert', 'ssl_cert': 'cert', 'sslcert': 'cert',
    'ssl-key': 'key', 'ssl_key': 'key', 'sslkey': 'key',
}


def _first(value):
    if isinstance(value, (tuple, list)):
        return value[0] if value else None
    return value


def normalize_ssl_mode(value):
    mode = str(value or '').strip().upper().replace(' ', '_')
    mode = _MODE_ALIASES.get(mode, mode)
    if mode not in SSL_MODES:
        raise ValueError(f'Unsupported ssl-mode "{value}". Use one of: {", ".join(sorted(SSL_MODES))}.')
    return mode


def build_ssl_context(mode, ca=None, cert=None, key=None):
    """Return an ssl.SSLContext for PyMySQL, or None for ssl-mode=DISABLED."""
    if mode == 'DISABLED':
        return None

    ca_text = None
    ca_file = None
    if ca:
        if '-----BEGIN CERTIFICATE-----' in ca:
            ca_text = ca
        else:
            ca_file = ca

    verify = mode in ('VERIFY_CA', 'VERIFY_IDENTITY') or bool(ca_file or ca_text)
    if verify:
        # Uses the given CA, or the system trust store when no CA is configured.
        ctx = ssl.create_default_context(cafile=ca_file, cadata=ca_text)
        ctx.check_hostname = mode == 'VERIFY_IDENTITY'
        ctx.verify_mode = ssl.CERT_REQUIRED
    else:
        # REQUIRED/PREFERRED without a CA: the connection is still encrypted.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if cert:
        ctx.load_cert_chain(certfile=cert, keyfile=key)
    return ctx


def normalize_database_url(raw_url, environ=None):
    """
    Returns (sqlalchemy_url_string, connect_args).

    connect_args contains {'ssl': SSLContext} for MySQL URLs that request TLS.
    """
    environ = os.environ if environ is None else environ
    raw_url = (raw_url or '').strip()
    if not raw_url:
        return raw_url, {}

    url = make_url(raw_url)
    backend = url.get_backend_name()
    if backend != 'mysql':
        return raw_url, {}

    # Plain "mysql://" (Aiven Service URI) -> use the PyMySQL driver
    if url.drivername == 'mysql':
        url = url.set(drivername='mysql+pymysql')

    query = dict(url.query)
    mode = None
    files = {}
    for key in list(query.keys()):
        lowered = key.lower()
        if lowered in _SSL_MODE_KEYS:
            mode = normalize_ssl_mode(_first(query.pop(key)))
        elif lowered in _SSL_FILE_KEYS:
            files[_SSL_FILE_KEYS[lowered]] = _first(query.pop(key))
    url = url.set(query=query)

    env_ca = (environ.get('DATABASE_SSL_CA') or '').strip()
    if env_ca and 'ca' not in files:
        files['ca'] = env_ca

    if mode is None:
        # No ssl-mode in the URL: keep plain local MySQL unchanged unless a CA is configured.
        if not files:
            return url.render_as_string(hide_password=False), {}
        mode = 'VERIFY_CA' if files.get('ca') else 'REQUIRED'

    ctx = build_ssl_context(mode, ca=files.get('ca'), cert=files.get('cert'), key=files.get('key'))
    connect_args = {'ssl': ctx} if ctx is not None else {}
    return url.render_as_string(hide_password=False), connect_args


def _connect_timeout(environ=None):
    """Return a safe MySQL connect timeout in seconds (1..120, default 10)."""
    environ = os.environ if environ is None else environ
    raw = (environ.get('DB_CONNECT_TIMEOUT') or '').strip()
    if not raw:
        return DEFAULT_CONNECT_TIMEOUT
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CONNECT_TIMEOUT
    return max(1, min(120, value))


def mysql_engine_options(connect_args, connect_timeout=None):
    """SQLAlchemy engine options for a (possibly remote) MySQL server."""
    merged_connect_args = dict(connect_args or {})
    merged_connect_args.setdefault(
        'connect_timeout',
        _connect_timeout() if connect_timeout is None else int(connect_timeout),
    )
    return {
        'pool_pre_ping': True,   # drop connections closed by the server while idle
        'pool_recycle': 280,     # recycle before typical server-side idle timeouts
        'connect_args': merged_connect_args,
    }


def describe_url(url_string):
    """Safe description for logs (never includes the password)."""
    try:
        return make_url(url_string).render_as_string(hide_password=True)
    except Exception:
        return '<unparseable DATABASE_URL>'


def describe_connection(url_string, connect_args=None):
    """Safe masked destination for logs (host:port/database and TLS state; never credentials)."""
    if not url_string:
        return '<unset>'
    try:
        url = make_url(url_string)
        backend = url.get_backend_name()
        if backend == 'sqlite':
            return f'sqlite:{url.database or ":memory:"}'
        host = url.host or '<unknown-host>'
        port = url.port or (3306 if backend == 'mysql' else '')
        db_name = url.database or '<no-db>'
        tls = 'TLS on' if (connect_args or {}).get('ssl') is not None else 'TLS off'
        port_part = f':{port}' if port else ''
        return f'{backend}://{host}{port_part}/{db_name} ({tls})'
    except Exception:
        return '<unparseable DATABASE_URL>'


def redact_db_secrets(text, uri=None):
    """Strip credentials, passwords and full URIs from database error messages."""
    cleaned = str(text or '')
    cleaned = _URI_CREDENTIAL_RE.sub(r'\1[REDACTED]@', cleaned)
    candidates = []
    for raw_url in (uri, os.environ.get('DATABASE_URL')):
        if not raw_url:
            continue
        try:
            parsed = make_url(raw_url)
            if parsed.password:
                candidates.extend([
                    parsed.password,
                    quote(parsed.password, safe=''),
                    unquote(parsed.password),
                ])
        except Exception:
            pass
    for secret in sorted({s for s in candidates if s}, key=len, reverse=True):
        cleaned = cleaned.replace(secret, '[REDACTED]')
    cleaned = ' '.join(cleaned.split())
    return cleaned[:_MAX_LOGGED_ERROR_CHARS]


def safe_db_error_info(err, uri=None):
    """Extract non-secret diagnostic details from a SQLAlchemy/PyMySQL error."""
    error_type = err.__class__.__name__
    orig = getattr(err, 'orig', None)
    code = None
    message = ''
    if orig is not None and getattr(orig, 'args', None):
        first = orig.args[0]
        if isinstance(first, int):
            code = first
            message = ' '.join(str(a) for a in orig.args[1:])
        else:
            message = ' '.join(str(a) for a in orig.args)
    else:
        message = str(err)
    return {
        'error_type': error_type,
        'code': code,
        'detail': redact_db_secrets(message, uri=uri),
    }


def log_db_error(context, err, uri=None, connect_args=None, log=None):
    """Log safe database connection diagnostics without exposing passwords or secrets."""
    target = describe_connection(uri, connect_args)
    info = safe_db_error_info(err, uri=uri)
    code_str = info['code'] if info['code'] is not None else 'n/a'
    msg = (
        f"Database error [{context}] target={target} "
        f"type={info['error_type']} code={code_str} detail={info['detail'] or 'n/a'}"
    )
    (log or logger).warning(msg)
    return msg
