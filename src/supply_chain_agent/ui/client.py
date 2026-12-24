"""HTTP client for the FastAPI service. The UI never touches MongoDB directly."""

import os
from typing import Any

import httpx


class APIError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


class APIClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, timeout: float = 180.0):
        self.base_url = (base_url or os.getenv("API_URL", "http://localhost:8000")).rstrip("/")
        key = api_key if api_key is not None else os.getenv("API_KEY", "")
        headers = {"X-API-Key": key} if key and not key.startswith("<") else {}
        self._http = httpx.Client(base_url=self.base_url, headers=headers, timeout=timeout)

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise APIError(0, f"API unreachable at {self.base_url} ({exc.__class__.__name__})") from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            raise APIError(response.status_code, str(detail))
        return response.json()

    def get(self, path: str, **params: Any) -> Any:
        return self._call("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path: str, json: Any = None, **params: Any) -> Any:
        return self._call("POST", path, json=json, params={k: v for k, v in params.items() if v is not None})

    # convenience
    def decide(self, approval_id: str, approved: bool, decided_by: str, note: str = "") -> Any:
        return self.post(f"/approvals/{approval_id}/decision",
                         {"approved": approved, "decided_by": decided_by, "note": note})
