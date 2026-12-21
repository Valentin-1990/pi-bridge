"""HTTP до IP-камери: Digest або Basic, пароль — рівно одна спроба на запит."""
import base64
import hashlib
import re
import secrets
import urllib.error
import urllib.request

TIMEOUT = 4.0


class ControlError(Exception):
    pass


class Http:
    """HTTP до камери з Digest або Basic (що попросить камера). Пароль пробуємо рівно один раз на запит:
    камери блокують обліковий запис після кількох невдалих спроб."""

    def __init__(self, host: str, port: int, user: str, password: str):
        h = f"[{host}]" if ":" in host else host
        self.base = f"http://{h}:{port}"
        self.host, self.port, self.user, self.password = host, port, user, password
        self._opener = urllib.request.build_opener()  # без обробників 401: повтори робимо самі
        self._nc = 0

    def _authorization(self, method: str, path: str, challenge: str) -> str | None:
        scheme, _, rest = challenge.partition(" ")
        if scheme.lower() == "basic":
            return "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        if scheme.lower() != "digest":
            return None
        f = {k.lower(): v1 or v2 for k, v1, v2 in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]*))', rest)}
        algo = f.get("algorithm", "MD5").upper()
        hf = {"MD5": hashlib.md5, "MD5-SESS": hashlib.md5, "SHA-256": hashlib.sha256, "SHA-256-SESS": hashlib.sha256}.get(algo)
        if hf is None:
            return None
        H = lambda x: hf(x.encode()).hexdigest()
        realm, nonce = f.get("realm", ""), f.get("nonce", "")
        cnonce = secrets.token_hex(8)
        self._nc += 1
        nc = f"{self._nc:08x}"
        ha1 = H(f"{self.user}:{realm}:{self.password}")
        if algo.endswith("-SESS"):
            ha1 = H(f"{ha1}:{nonce}:{cnonce}")
        ha2 = H(f"{method}:{path}")
        qops = [q.strip() for q in f.get("qop", "").split(",") if q.strip()]
        if "auth" in qops:
            resp = H(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
            extra = f', qop=auth, nc={nc}, cnonce="{cnonce}"'
        else:
            resp, extra = H(f"{ha1}:{nonce}:{ha2}"), ""
        opaque = f', opaque="{f["opaque"]}"' if "opaque" in f else ""
        return (f'Digest username="{self.user}", realm="{realm}", nonce="{nonce}", uri="{path}", '
                f'algorithm={algo}, response="{resp}"{opaque}{extra}')

    def _once(self, method: str, path: str, data: bytes | None, ctype: str, auth_header: str = "") -> tuple[int, dict, bytes]:
        headers = {"Content-Type": ctype} if ctype else {}
        if auth_header:
            headers["Authorization"] = auth_header
        req = urllib.request.Request(self.base + path, data, headers, method=method)
        try:
            with self._opener.open(req, timeout=TIMEOUT) as r:
                return r.status, dict(r.headers), r.read(1 << 20)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), e.read(1 << 20)
        except (urllib.error.URLError, OSError) as e:
            raise ControlError(f"Немає зв'язку з камерою ({self.host}:{self.port}): {getattr(e, 'reason', e)}")

    def request(self, method: str, path: str, data: bytes | None = None, ctype: str = "", auth: bool = True) -> tuple[int, bytes]:
        code, headers, body = self._once(method, path, data, ctype)
        if code == 401 and auth and self.user:
            challenges = [v for k, v in headers.items() if k.lower() == "www-authenticate"]
            # Digest надійніший за Basic: беремо його, якщо камера пропонує обидва
            challenges.sort(key=lambda c: not c.lower().startswith("digest"))
            header = next((h for h in (self._authorization(method, path, c) for c in challenges) if h), None)
            if header:
                code, _, body = self._once(method, path, data, ctype, header)
        return code, body

    def ok(self, method: str, path: str, data: bytes | None = None, ctype: str = "") -> bytes:
        code, body = self.request(method, path, data, ctype)
        if code == 401:
            raise ControlError("Камера не прийняла логін або пароль")
        if code >= 400:
            raise ControlError(f"Камера відповіла HTTP {code} на {path.split('?')[0]}")
        return body
