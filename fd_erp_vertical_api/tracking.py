"""物流轨迹适配器（接口，change storefront-infra-wiring）。

无承运商账号时如实降级：provider 未配置 → 订单读面 tracking_state=not_configured，
只保留承运商+运单号。配置 TRACK_PROVIDER=http + TRACK_API_URL 后，POST
{carrier, tracking_no} 到该地址，期望返回 {"events":[{time,status,desc}]}（或数组）。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class TrackingProvider:
    def query(self, carrier: str, tracking_no: str) -> list[dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError


class HttpTrackingProvider(TrackingProvider):
    def __init__(self, url: str, api_key: str | None = None, timeout: int = 8):
        self._url = url
        self._key = api_key or ""
        self._timeout = timeout

    def query(self, carrier: str, tracking_no: str) -> list[dict[str, Any]]:
        body = json.dumps({"carrier": carrier, "tracking_no": tracking_no}).encode()
        headers = {"content-type": "application/json"}
        if self._key:
            headers["authorization"] = f"Bearer {self._key}"
        req = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self._timeout) as r:
            doc = json.loads(r.read() or b"{}")
        raw = doc.get("events") if isinstance(doc, dict) else doc
        out = []
        for e in (raw or [])[:100]:
            if not isinstance(e, dict):
                continue
            out.append({"time": str(e.get("time") or ""),
                        "status": str(e.get("status") or ""),
                        "desc": str(e.get("desc") or e.get("description") or "")})
        return out


def provider(settings: Any) -> TrackingProvider | None:
    name = (getattr(settings, "track_provider", None) or "").strip().lower()
    url = (getattr(settings, "track_api_url", None) or "").strip()
    if name == "http" and url:
        return HttpTrackingProvider(url, getattr(settings, "track_api_key", None))
    return None
