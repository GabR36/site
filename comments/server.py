#!/usr/bin/env python3
"""
Servidor de comentários anônimos para o site Hugo.

- Só biblioteca padrão do Python (sem pip), SQLite como banco.
- Roda atrás do nginx, escutando em 127.0.0.1.
- Sem conta e sem moderação prévia: o comentário é publicado na hora,
  mas passa por várias barreiras anti-spam (veja `validate_post`).

Uso:
    python3 server.py serve              # inicia o servidor
    python3 server.py list [slug]        # lista comentários recentes
    python3 server.py delete <id>        # apaga um comentário
"""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# --------------------------------------------------------------------------
# Configuração (via variáveis de ambiente)
# --------------------------------------------------------------------------
HOST = os.environ.get("COMMENTS_HOST", "127.0.0.1")
PORT = int(os.environ.get("COMMENTS_PORT", "8081"))
DATA_DIR = os.environ.get("COMMENTS_DATA_DIR", "/var/lib/comments")
# Origem permitida para POST (protege contra CSRF / envio de outros sites)
ALLOWED_ORIGINS = set(
    o.strip()
    for o in os.environ.get(
        "COMMENTS_ALLOWED_ORIGINS", "https://mentolog.top,https://www.mentolog.top"
    ).split(",")
    if o.strip()
)
# Raiz do site publicado; se definida, só aceita comentários em posts que existem
SITE_ROOT = os.environ.get("COMMENTS_SITE_ROOT", "/var/www/gabch")
# Só confia em X-Real-IP quando a conexão vem do proxy local
TRUSTED_PROXIES = {"127.0.0.1", "::1"}

# Limites
MAX_BODY_BYTES = 8 * 1024        # tamanho máximo da requisição
MAX_NAME_LEN = 40
MIN_TEXT_LEN = 2
MAX_TEXT_LEN = 2000
MAX_LINKS = 2                    # mais que isso = rejeitado
MIN_FILL_SECONDS = 3             # tempo mínimo entre carregar a página e enviar
MAX_TOKEN_AGE = 6 * 3600         # token do formulário expira em 6h
MIN_INTERVAL_PER_IP = 30         # segundos entre comentários do mesmo IP
MAX_PER_IP_PER_DAY = 10
MAX_GLOBAL_PER_HOUR = 60         # trava geral contra ataque distribuído
MAX_LIST = 500                   # máximo de comentários retornados por post

SLUG_RE = re.compile(r"^/posts/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/$")
LINK_RE = re.compile(r"(https?://|www\.)", re.IGNORECASE)

DB_PATH = os.path.join(DATA_DIR, "comments.db")
SECRET_PATH = os.path.join(DATA_DIR, "secret.key")


# --------------------------------------------------------------------------
# Banco / segredo
# --------------------------------------------------------------------------
def load_secret() -> bytes:
    env = os.environ.get("COMMENTS_SECRET")
    if env:
        return env.encode()
    if not os.path.exists(SECRET_PATH):
        old = os.umask(0o077)
        try:
            with open(SECRET_PATH, "w") as f:
                f.write(secrets.token_hex(32))
        finally:
            os.umask(old)
    with open(SECRET_PATH) as f:
        return f.read().strip().encode()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS comments (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                slug       TEXT    NOT NULL,
                name       TEXT    NOT NULL,
                text       TEXT    NOT NULL,
                created_at INTEGER NOT NULL,
                ip_hash    TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_comments_slug ON comments(slug, created_at);
            CREATE INDEX IF NOT EXISTS idx_comments_ip   ON comments(ip_hash, created_at);
            CREATE INDEX IF NOT EXISTS idx_comments_time ON comments(created_at);
            """
        )


SECRET = b""
# serializa checagem de limites + insert (evita corrida entre threads)
WRITE_LOCK = threading.Lock()


def sign(data: str) -> str:
    return hmac.new(SECRET, data.encode(), hashlib.sha256).hexdigest()[:32]


def make_token(slug: str) -> str:
    ts = str(int(time.time()))
    return f"{ts}.{sign(ts + ':' + slug)}"


def check_token(token: str, slug: str) -> str | None:
    """Retorna None se ok, ou a mensagem de erro."""
    try:
        ts_s, sig = token.split(".", 1)
        ts = int(ts_s)
    except (ValueError, AttributeError):
        return "Formulário inválido, recarregue a página."
    if not hmac.compare_digest(sig, sign(ts_s + ":" + slug)):
        return "Formulário inválido, recarregue a página."
    age = time.time() - ts
    if age < MIN_FILL_SECONDS:
        return "Calma! Espere alguns segundos antes de enviar."
    if age > MAX_TOKEN_AGE:
        return "O formulário expirou, recarregue a página."
    return None


def ip_hash(ip: str) -> str:
    # IPv6: limita por /64, já que cada cliente costuma ter um bloco inteiro
    try:
        addr = ipaddress.ip_address(ip)
        if addr.version == 6:
            ip = str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)
    except ValueError:
        pass
    # guarda só o hash (com segredo), nunca o IP puro
    return sign("ip:" + ip)


# --------------------------------------------------------------------------
# Validação
# --------------------------------------------------------------------------
def clean_text(s: str) -> str:
    s = unicodedata.normalize("NFC", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    # remove caracteres de controle (exceto \n e \t) e invisíveis de formatação
    s = "".join(
        ch for ch in s
        if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs")
    )
    s = re.sub(r"\n{3,}", "\n\n", s)  # no máximo uma linha em branco seguida
    return s.strip()


def post_exists(slug: str) -> bool:
    if not SITE_ROOT or not os.path.isdir(SITE_ROOT):
        return True  # ambiente de desenvolvimento: não verifica
    path = os.path.realpath(os.path.join(SITE_ROOT, slug.strip("/"), "index.html"))
    root = os.path.realpath(SITE_ROOT)
    return path.startswith(root + os.sep) and os.path.isfile(path)


def validate_post(data: dict, ip: str) -> tuple[dict | None, str | None, int]:
    """Retorna (comentário limpo, erro, status http)."""
    if not isinstance(data, dict):
        return None, "Requisição inválida.", 400

    # 1. honeypot: campo invisível que só bot preenche
    if data.get("website"):
        return None, "Spam detectado.", 400

    slug = data.get("slug")
    if not isinstance(slug, str) or not SLUG_RE.match(slug) or ".." in slug:
        return None, "Post inválido.", 400
    if not post_exists(slug):
        return None, "Post não encontrado.", 404

    # 2. token assinado com tempo mínimo de preenchimento
    err = check_token(data.get("token", ""), slug)
    if err:
        return None, err, 400

    name = data.get("name") or ""
    text = data.get("text") or ""
    if not isinstance(name, str) or not isinstance(text, str):
        return None, "Requisição inválida.", 400

    name = clean_text(name).replace("\n", " ") or "Anônimo"
    text = clean_text(text)

    # 3. limites de conteúdo
    if len(name) > MAX_NAME_LEN:
        return None, f"Nome muito longo (máx. {MAX_NAME_LEN} caracteres).", 400
    if LINK_RE.search(name):
        return None, "Links não são permitidos no nome.", 400
    if len(text) < MIN_TEXT_LEN:
        return None, "Comentário muito curto.", 400
    if len(text) > MAX_TEXT_LEN:
        return None, f"Comentário muito longo (máx. {MAX_TEXT_LEN} caracteres).", 400
    if len(LINK_RE.findall(text)) > MAX_LINKS:
        return None, f"Máximo de {MAX_LINKS} links por comentário.", 400

    # 4. limites de frequência
    h = ip_hash(ip)
    now = int(time.time())
    with db() as conn:
        last = conn.execute(
            "SELECT MAX(created_at) FROM comments WHERE ip_hash = ?", (h,)
        ).fetchone()[0]
        if last and now - last < MIN_INTERVAL_PER_IP:
            return None, "Você está comentando rápido demais, espere um pouco.", 429
        day_count = conn.execute(
            "SELECT COUNT(*) FROM comments WHERE ip_hash = ? AND created_at > ?",
            (h, now - 86400),
        ).fetchone()[0]
        if day_count >= MAX_PER_IP_PER_DAY:
            return None, "Limite diário de comentários atingido.", 429
        hour_count = conn.execute(
            "SELECT COUNT(*) FROM comments WHERE created_at > ?", (now - 3600,)
        ).fetchone()[0]
        if hour_count >= MAX_GLOBAL_PER_HOUR:
            return None, "Muitos comentários no momento, tente mais tarde.", 429
        # 5. comentário duplicado no mesmo post
        dup = conn.execute(
            "SELECT 1 FROM comments WHERE slug = ? AND text = ? LIMIT 1", (slug, text)
        ).fetchone()
        if dup:
            return None, "Esse comentário já foi enviado.", 409

    return {"slug": slug, "name": name, "text": text, "created_at": now, "ip_hash": h}, None, 201


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "comments"
    sys_version = ""
    timeout = 10  # evita conexões presas (slowloris)

    def client_ip(self) -> str:
        peer = self.client_address[0]
        if peer in TRUSTED_PROXIES:
            real = self.headers.get("X-Real-IP")
            if real:
                return real.strip()
        return peer

    def send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.client_ip()} {fmt % args}\n")

    def do_GET(self):
        url = urlparse(self.path)
        if url.path != "/api/comments":
            return self.send_json(404, {"error": "Não encontrado."})
        slug = parse_qs(url.query).get("slug", [""])[0]
        if not SLUG_RE.match(slug) or ".." in slug:
            return self.send_json(400, {"error": "Post inválido."})
        with db() as conn:
            rows = conn.execute(
                "SELECT id, name, text, created_at FROM comments "
                "WHERE slug = ? ORDER BY created_at ASC LIMIT ?",
                (slug, MAX_LIST),
            ).fetchall()
        self.send_json(200, {
            "comments": [dict(r) for r in rows],
            "token": make_token(slug),
        })

    def do_POST(self):
        if urlparse(self.path).path != "/api/comments":
            return self.send_json(404, {"error": "Não encontrado."})

        origin = self.headers.get("Origin", "")
        if ALLOWED_ORIGINS and origin not in ALLOWED_ORIGINS:
            return self.send_json(403, {"error": "Origem não permitida."})
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.send_json(415, {"error": "Use JSON."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY_BYTES:
            return self.send_json(413, {"error": "Requisição muito grande."})

        try:
            data = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.send_json(400, {"error": "JSON inválido."})

        ip = self.client_ip()
        with WRITE_LOCK:
            comment, err, status = validate_post(data, ip)
            if not err:
                with db() as conn:
                    cur = conn.execute(
                        "INSERT INTO comments (slug, name, text, created_at, ip_hash) "
                        "VALUES (:slug, :name, :text, :created_at, :ip_hash)",
                        comment,
                    )
                    comment_id = cur.lastrowid
        if err:
            sys.stderr.write(f"{ip} REJECT {status} {err}\n")  # útil para fail2ban
            return self.send_json(status, {"error": err})
        self.send_json(201, {
            "id": comment_id,
            "name": comment["name"],
            "text": comment["text"],
            "created_at": comment["created_at"],
        })

    def do_PUT(self):
        self.send_json(405, {"error": "Método não permitido."})

    do_DELETE = do_PATCH = do_PUT


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main() -> None:
    global SECRET
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    init_db()
    SECRET = load_secret()

    if cmd == "serve":
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
        srv.daemon_threads = True
        print(f"comentários em http://{HOST}:{PORT} (db: {DB_PATH})", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
    elif cmd == "list":
        slug = sys.argv[2] if len(sys.argv) > 2 else None
        with db() as conn:
            if slug:
                rows = conn.execute(
                    "SELECT * FROM comments WHERE slug = ? ORDER BY id DESC LIMIT 50", (slug,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM comments ORDER BY id DESC LIMIT 50"
                ).fetchall()
        for r in rows:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"]))
            print(f"[{r['id']}] {when} {r['slug']} <{r['name']}> ip={r['ip_hash'][:8]}")
            print("    " + r["text"].replace("\n", "\n    "))
    elif cmd == "delete" and len(sys.argv) > 2:
        with db() as conn:
            n = conn.execute("DELETE FROM comments WHERE id = ?", (int(sys.argv[2]),)).rowcount
        print("apagado" if n else "id não encontrado")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
