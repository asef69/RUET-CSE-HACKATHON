"""Load KEY=VALUE pairs from a local .env file into os.environ (never overriding).

No third-party dependency. On a host, set real environment variables instead;
those always win over the file.
"""
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(path=None):
    path = path or os.getenv("NW_ENV_FILE") or os.path.join(_ROOT, ".env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip()
            if val[:1] in ("'", '"') and val[-1:] == val[:1] and len(val) >= 2:
                val = val[1:-1]
            elif " #" in val:  # inline comment on an unquoted value
                val = val.split(" #", 1)[0].rstrip()
            if key and key not in os.environ:
                os.environ[key] = val
