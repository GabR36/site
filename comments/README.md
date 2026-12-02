# Comentários anônimos

Servidor pequeno em Python (só biblioteca padrão) + SQLite. Os posts
carregam os comentários via `static/js/comments.js`, que conversa com
`/api/comments`. Não precisa de conta e não tem moderação prévia.

## Proteções

| Camada | Onde |
|---|---|
| Rate limit por IP (4 POST/min, 60 GET/min) | nginx |
| Honeypot (campo invisível `website`) | server.py |
| Token assinado (HMAC): mínimo 3 s para preencher, expira em 6 h | server.py |
| 1 comentário a cada 30 s e no máximo 10/dia por IP (IPv6 agrupado por /64) | server.py |
| Trava global: 60 comentários/hora no site inteiro | server.py |
| Nome ≤ 40 sem links, texto 2–2000 caracteres, máximo 2 links | server.py |
| Comentário duplicado no mesmo post é rejeitado | server.py |
| Só aceita posts que existem em `/var/www/gabch` | server.py |
| POST só com `Origin` do site e `Content-Type: application/json` (CSRF) | server.py |
| Texto renderizado com `textContent` (sem XSS) | comments.js |
| IP salvo só como hash HMAC, nunca em claro | server.py |
| Limite de memória/CPU e sandbox | comments.service |

## Instalação no VPS (uma vez)

```sh
sudo mkdir -p /opt/comments
sudo cp server.py /opt/comments/
sudo cp comments.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now comments
```

Depois junte o `nginx.conf.example` à configuração do nginx e rode
`sudo nginx -t && sudo systemctl reload nginx`.

## Administração

```sh
# o banco fica em /var/lib/comments (systemd StateDirectory)
sudo COMMENTS_DATA_DIR=/var/lib/comments python3 /opt/comments/server.py list
sudo COMMENTS_DATA_DIR=/var/lib/comments python3 /opt/comments/server.py list /posts/teclado/
sudo COMMENTS_DATA_DIR=/var/lib/comments python3 /opt/comments/server.py delete 42
```

Backup: copie `/var/lib/comments/comments.db` (por exemplo com
`sqlite3 comments.db ".backup copia.db"` num cron).

Para desativar os comentários num post, coloque `comments = false` no
cabeçalho do post.

## Teste local

```sh
COMMENTS_DATA_DIR=/tmp/comments COMMENTS_SITE_ROOT= \
COMMENTS_ALLOWED_ORIGINS=http://localhost:1313 python3 comments/server.py
```
