"""Protection au plus près du serveur (ASGI), avant toute route.

TrustedProxy : derrière un proxy HTTPS (Railway, Caddy), l'adresse du visiteur est lue dans
X-Forwarded-For, mais seulement la valeur ajoutée par NOTRE proxy, la plus à droite. Les valeurs
de gauche viennent du visiteur lui-même : les croire permettrait à un robot de changer d'adresse à
chaque requête et d'échapper à toutes les limites par adresse IP.

La taille des requêtes est bornée par FastAPI lui-même, pendant leur lecture (max_body_size).
"""


class TrustedProxy:
    def __init__(self, app, hops: int = 1):
        self.app, self.hops = app, hops

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and self.hops > 0:
            headers = dict(scope["headers"])
            forwarded = [ip.strip() for ip in headers.get(b"x-forwarded-for", b"").decode("latin-1").split(",") if ip.strip()]
            if len(forwarded) >= self.hops:
                # Chaque proxy de confiance ajoute une adresse à droite : le visiteur est celle
                # que le premier d'entre eux a vue.
                scope = {**scope, "client": (forwarded[-self.hops], 0)}
            proto = headers.get(b"x-forwarded-proto", b"").decode("latin-1").split(",")[-1].strip()
            if proto in ("http", "https"):
                scope = {**scope, "scheme": proto if scope["type"] == "http" else ("wss" if proto == "https" else "ws")}
        await self.app(scope, receive, send)

