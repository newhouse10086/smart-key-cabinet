from __future__ import annotations

import json
import urllib.error
import urllib.request


def post_json(url: str, payload: dict | list, timeout: int = 8) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return json.loads(body)
        except Exception as inner:
            raise RuntimeError(f"HTTP {exc.code}: {body}") from inner
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

