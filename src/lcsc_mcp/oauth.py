"""个人自托管 MCP Server 的标准 OAuth 2.1 + PKCE + 动态客户端注册（DCR）授权服务。

面向 Gemini、Claude 等要求标准 MCP OAuth 2.1（RFC 9728 + RFC 8414 + RFC 7591 + PKCE）的客户端：
- 发现端点：`/.well-known/oauth-protected-resource/mcp`、`/.well-known/oauth-protected-resource`、
  `/.well-known/oauth-authorization-server`；
- 动态注册：`/register`；
- 交互式授权：`/authorize` -> 重定向至 `/oauth/consent`，由本人输入本地 `LCSC_MCP_AUTH_TOKEN` 批准后签发一次性授权码；
- 令牌交换与刷新：`/token`（自动由 MCP SDK 校验 S256 PKCE）与 `/revoke`；
- 持久化存储：已注册客户端、Access Token 与 Refresh Token 持久化保存至本地 `.browser_data/oauth_state.json`（权限 0600），
  重启服务后客户端无需重新授权；同时向后兼容使用静态 `LCSC_MCP_AUTH_TOKEN` 作为 Bearer Token。
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

_DEFAULT_ACCESS_TOKEN_TTL = 86400  # 24 小时
_DEFAULT_REFRESH_TOKEN_TTL = 30 * 86400  # 30 天
_AUTH_CODE_TTL = 300  # 5 分钟
_PENDING_AUTH_TTL = 300  # 5 分钟
_MAX_CONSENT_ATTEMPTS = 5


@dataclass
class _PendingAuthorization:
    request_id: str
    client_id: str
    client_name: str
    params: AuthorizationParams
    csrf_token: str
    expires_at: float
    attempts: int = field(default=0)


class PersonalOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """单用户自托管 OAuth 2.1 授权提供者（基于本地共享密钥人工确认授权）。"""

    def __init__(
        self,
        *,
        admin_secret: str,
        issuer_url: str,
        resource_server_url: str,
        state_file: Path | None = None,
        access_token_ttl_sec: int = _DEFAULT_ACCESS_TOKEN_TTL,
        refresh_token_ttl_sec: int = _DEFAULT_REFRESH_TOKEN_TTL,
    ) -> None:
        self.admin_secret = admin_secret.strip()
        self.issuer_url = issuer_url.rstrip("/")
        self.resource_server_url = resource_server_url.rstrip("/")
        self.state_file = state_file
        self.access_token_ttl_sec = max(60, access_token_ttl_sec)
        self.refresh_token_ttl_sec = max(300, refresh_token_ttl_sec)

        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._pending: dict[str, _PendingAuthorization] = {}

        self._load_state()

    def _load_state(self) -> None:
        if not self.state_file or not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return

        now = int(time.time())
        for cid, cdata in (raw.get("clients") or {}).items():
            try:
                self._clients[cid] = OAuthClientInformationFull.model_validate(cdata)
            except ValidationError:
                pass
        for tok, tdata in (raw.get("access_tokens") or {}).items():
            try:
                at = AccessToken.model_validate(tdata)
                if at.expires_at is None or at.expires_at > now:
                    self._access_tokens[tok] = at
            except ValidationError:
                pass
        for rtok, rdata in (raw.get("refresh_tokens") or {}).items():
            try:
                rt = RefreshToken.model_validate(rdata)
                if rt.expires_at is None or rt.expires_at > now:
                    self._refresh_tokens[rtok] = rt
            except ValidationError:
                pass

    def _save_state(self) -> None:
        if not self.state_file:
            return
        now = int(time.time())
        self._access_tokens = {
            k: v
            for k, v in self._access_tokens.items()
            if v.expires_at is None or v.expires_at > now
        }
        self._refresh_tokens = {
            k: v
            for k, v in self._refresh_tokens.items()
            if v.expires_at is None or v.expires_at > now
        }
        payload = {
            "clients": {
                k: v.model_dump(mode="json", exclude_none=True)
                for k, v in self._clients.items()
            },
            "access_tokens": {
                k: v.model_dump(mode="json", exclude_none=True)
                for k, v in self._access_tokens.items()
            },
            "refresh_tokens": {
                k: v.model_dump(mode="json", exclude_none=True)
                for k, v in self._refresh_tokens.items()
            },
        }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_file.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.state_file)

    def _prune_ephemeral(self) -> None:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v.expires_at > now}
        self._auth_codes = {k: v for k, v in self._auth_codes.items() if v.expires_at > now}

    def _normalize_resource(self, requested_resource: str | None) -> str:
        """校验 RFC 8707 resource 参数（若传入则必须指向本服务器域名），并规范化为本资源服务 URL。"""
        if not requested_resource:
            return self.resource_server_url
        req_parsed = urlparse(requested_resource.strip())
        own_parsed = urlparse(self.resource_server_url)
        if (
            req_parsed.scheme.lower() == own_parsed.scheme.lower()
            and req_parsed.netloc.lower() == own_parsed.netloc.lower()
        ):
            return self.resource_server_url
        raise AuthorizeError(
            error="invalid_target",
            error_description=f"Unsupported resource indicator: {requested_resource}",
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            return
        self._clients[client_info.client_id] = client_info
        self._save_state()

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        self._prune_ephemeral()
        self._normalize_resource(params.resource)

        request_id = secrets.token_urlsafe(24)
        csrf_token = secrets.token_urlsafe(24)
        client_name = (client.client_name or client.client_id or "Unknown MCP Client").strip()

        self._pending[request_id] = _PendingAuthorization(
            request_id=request_id,
            client_id=client.client_id or "",
            client_name=client_name,
            params=params,
            csrf_token=csrf_token,
            expires_at=time.time() + _PENDING_AUTH_TTL,
        )
        return f"{self.issuer_url}/oauth/consent?request_id={request_id}"

    def get_pending(self, request_id: str) -> _PendingAuthorization | None:
        self._prune_ephemeral()
        return self._pending.get(request_id)

    def approve_pending(
        self,
        request_id: str,
        *,
        provided_secret: str,
        csrf_token: str,
    ) -> tuple[str | None, str | None]:
        """校验 CSRF 与管理员密码；通过返回 (redirect_url, None)，失败返回 (None, error_msg)。"""
        self._prune_ephemeral()
        pending = self._pending.get(request_id)
        if pending is None:
            return None, "授权请求已过期或不存在，请返回客户端重新发起连接。"
        if not csrf_token or not hmac.compare_digest(csrf_token, pending.csrf_token):
            return None, "页面安全校验（CSRF）失败，请刷新页面后重试。"

        pending.attempts += 1
        if pending.attempts > _MAX_CONSENT_ATTEMPTS:
            self._pending.pop(request_id, None)
            return None, "密码连续错误次数过多，本次授权请求已作废，请重新发起连接。"

        if not self.admin_secret or not hmac.compare_digest(
            (provided_secret or "").strip(), self.admin_secret
        ):
            remaining = _MAX_CONSENT_ATTEMPTS - pending.attempts
            return None, f"访问密码（LCSC_MCP_AUTH_TOKEN）不正确，剩余尝试次数：{remaining}。"

        self._pending.pop(request_id, None)
        code = secrets.token_urlsafe(32)
        scopes = list(pending.params.scopes or [])
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=scopes,
            expires_at=time.time() + _AUTH_CODE_TTL,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=AnyUrl(str(pending.params.redirect_uri)),
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=self.resource_server_url,
            subject="owner",
        )
        redirect_url = construct_redirect_uri(
            str(pending.params.redirect_uri),
            code=code,
            state=pending.params.state,
        )
        return redirect_url, None

    def deny_pending(self, request_id: str, *, csrf_token: str) -> str | None:
        self._prune_ephemeral()
        pending = self._pending.get(request_id)
        if pending is None:
            return None
        if not csrf_token or not hmac.compare_digest(csrf_token, pending.csrf_token):
            return None
        self._pending.pop(request_id, None)
        return construct_redirect_uri(
            str(pending.params.redirect_uri),
            error="access_denied",
            error_description="Owner denied authorization request",
            state=pending.params.state,
        )

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        self._prune_ephemeral()
        stored = self._auth_codes.get(authorization_code)
        if stored is None or stored.client_id != client.client_id:
            return None
        return stored

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        self._auth_codes.pop(authorization_code.code, None)

        now = int(time.time())
        access_tok = f"lcsc_at_{secrets.token_urlsafe(32)}"
        refresh_tok = f"lcsc_rt_{secrets.token_urlsafe(32)}"
        scopes = list(authorization_code.scopes)
        resource = authorization_code.resource or self.resource_server_url

        self._access_tokens[access_tok] = AccessToken(
            token=access_tok,
            client_id=client.client_id or "",
            scopes=scopes,
            expires_at=now + self.access_token_ttl_sec,
            resource=resource,
            subject=authorization_code.subject or "owner",
        )
        self._refresh_tokens[refresh_tok] = RefreshToken(
            token=refresh_tok,
            client_id=client.client_id or "",
            scopes=scopes,
            expires_at=now + self.refresh_token_ttl_sec,
            resource=resource,
            subject=authorization_code.subject or "owner",
        )
        self._save_state()

        return OAuthToken(
            access_token=access_tok,
            token_type="Bearer",
            expires_in=self.access_token_ttl_sec,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_tok,
        )

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        stored = self._refresh_tokens.get(refresh_token)
        if stored is None or stored.client_id != client.client_id:
            return None
        if stored.expires_at is not None and stored.expires_at < int(time.time()):
            self._refresh_tokens.pop(refresh_token, None)
            self._save_state()
            return None
        return stored

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        self._refresh_tokens.pop(refresh_token.token, None)

        now = int(time.time())
        new_access = f"lcsc_at_{secrets.token_urlsafe(32)}"
        new_refresh = f"lcsc_rt_{secrets.token_urlsafe(32)}"
        effective_scopes = list(scopes) if scopes else list(refresh_token.scopes)
        resource = refresh_token.resource or self.resource_server_url

        self._access_tokens[new_access] = AccessToken(
            token=new_access,
            client_id=client.client_id or "",
            scopes=effective_scopes,
            expires_at=now + self.access_token_ttl_sec,
            resource=resource,
            subject=refresh_token.subject or "owner",
        )
        self._refresh_tokens[new_refresh] = RefreshToken(
            token=new_refresh,
            client_id=client.client_id or "",
            scopes=effective_scopes,
            expires_at=now + self.refresh_token_ttl_sec,
            resource=resource,
            subject=refresh_token.subject or "owner",
        )
        self._save_state()

        return OAuthToken(
            access_token=new_access,
            token_type="Bearer",
            expires_in=self.access_token_ttl_sec,
            scope=" ".join(effective_scopes) if effective_scopes else None,
            refresh_token=new_refresh,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        stored = self._access_tokens.get(token)
        if stored is not None:
            if stored.expires_at is not None and stored.expires_at < int(time.time()):
                self._access_tokens.pop(token, None)
                self._save_state()
                return None
            return stored

        # 向后兼容：允许本地脚本/Cursor/curl 继续直接使用静态 LCSC_MCP_AUTH_TOKEN 作为 Bearer Token
        if self.admin_secret and hmac.compare_digest(token.strip(), self.admin_secret):
            return AccessToken(
                token=token,
                client_id="static-owner-token",
                scopes=[],
                expires_at=None,
                resource=self.resource_server_url,
                subject="owner",
            )
        return None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        changed = False
        if token.token in self._access_tokens:
            self._access_tokens.pop(token.token, None)
            changed = True
        if token.token in self._refresh_tokens:
            self._refresh_tokens.pop(token.token, None)
            changed = True
        if changed:
            self._save_state()


def _render_consent_html(
    pending: _PendingAuthorization | None,
    *,
    error_message: str = "",
) -> str:
    if pending is None:
        body = f"""
        <div class="card">
          <h1>授权请求无效或已过期</h1>
          <p class="err">{html.escape(error_message or "未找到有效的 OAuth 授权请求，请回到 Gemini 等客户端重新发起连接。")}</p>
        </div>
        """
    else:
        cname = html.escape(pending.client_name)
        redir = html.escape(str(pending.params.redirect_uri))
        scopes = html.escape(" ".join(pending.params.scopes or []) or "默认全部工具权限")
        err_block = f'<div class="err">{html.escape(error_message)}</div>' if error_message else ""
        body = f"""
        <div class="card">
          <h1>LCSC Auto Selector MCP 授权确认</h1>
          <p class="sub">检测到外部 MCP 客户端请求访问你本地部署的立创商城自动选型与加购服务：</p>
          <dl class="meta">
            <dt>客户端名称</dt><dd>{cname}</dd>
            <dt>回调地址</dt><dd><code>{redir}</code></dd>
            <dt>申请权限范围</dt><dd>{scopes}</dd>
          </dl>
          {err_block}
          <form method="post" action="/oauth/consent">
            <input type="hidden" name="request_id" value="{html.escape(pending.request_id)}" />
            <input type="hidden" name="csrf_token" value="{html.escape(pending.csrf_token)}" />
            <label for="secret">请输入服务器访问密钥（<code>LCSC_MCP_AUTH_TOKEN</code>）以批准授权：</label>
            <input id="secret" name="secret" type="password" autocomplete="current-password" placeholder="lcsc_..." autofocus />
            <div class="actions">
              <button type="submit" name="action" value="approve" class="btn primary">批准授权</button>
              <button type="submit" name="action" value="deny" class="btn secondary">拒绝</button>
            </div>
          </form>
        </div>
        """

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>LCSC MCP OAuth 授权确认</title>
  <style>
    :root {{ color-scheme: light dark; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #0f172a; color: #e2e8f0; padding: 16px;
    }}
    .card {{
      width: 100%; max-width: 480px; background: #1e293b; border: 1px solid #334155;
      border-radius: 14px; padding: 28px; box-shadow: 0 20px 50px rgba(0,0,0,0.45);
    }}
    h1 {{ font-size: 20px; margin: 0 0 10px; color: #f8fafc; }}
    .sub {{ font-size: 14px; color: #94a3b8; margin: 0 0 18px; line-height: 1.5; }}
    .meta {{
      background: #0f172a; border: 1px solid #334155; border-radius: 10px;
      padding: 12px 14px; margin: 0 0 18px; font-size: 13px;
    }}
    .meta dt {{ color: #94a3b8; margin-top: 6px; }}
    .meta dt:first-child {{ margin-top: 0; }}
    .meta dd {{ margin: 2px 0 0; color: #f1f5f9; word-break: break-all; }}
    code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: #38bdf8; }}
    label {{ display: block; font-size: 13px; margin-bottom: 8px; color: #cbd5e1; }}
    input[type="password"] {{
      width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px;
      border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 14px;
    }}
    .err {{
      background: rgba(239, 68, 68, 0.15); border: 1px solid #ef4444; color: #fecaca;
      border-radius: 8px; padding: 10px 12px; font-size: 13px; margin-bottom: 14px;
    }}
    .actions {{ display: flex; gap: 10px; margin-top: 16px; }}
    .btn {{
      flex: 1; padding: 10px 14px; border-radius: 8px; border: none; font-size: 14px;
      font-weight: 600; cursor: pointer;
    }}
    .primary {{ background: #2563eb; color: #fff; }}
    .primary:hover {{ background: #1d4ed8; }}
    .secondary {{ background: #334155; color: #e2e8f0; }}
    .secondary:hover {{ background: #475569; }}
  </style>
</head>
<body>{body}</body>
</html>"""


def create_consent_routes(provider: PersonalOAuthProvider) -> list[Route]:
    """创建交互式 OAuth 授权确认页面路由（GET/POST /oauth/consent）。"""
    sec_headers = {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "X-Frame-Options": "DENY",
    }

    async def consent_get(request: Request) -> Response:
        req_id = (request.query_params.get("request_id") or "").strip()
        pending = provider.get_pending(req_id) if req_id else None
        status = 200 if pending is not None else 400
        return HTMLResponse(_render_consent_html(pending), status_code=status, headers=sec_headers)

    async def consent_post(request: Request) -> Response:
        raw_body = (await request.body()).decode("utf-8", errors="ignore")
        parsed = parse_qs(raw_body, keep_blank_values=True)
        req_id = (parsed.get("request_id") or [""])[0].strip()
        csrf = (parsed.get("csrf_token") or [""])[0].strip()
        action = (parsed.get("action") or ["approve"])[0].strip()
        secret = (parsed.get("secret") or [""])[0]

        if action == "deny":
            redir = provider.deny_pending(req_id, csrf_token=csrf)
            if redir:
                return RedirectResponse(url=redir, status_code=302, headers=sec_headers)
            return HTMLResponse(
                _render_consent_html(None, error_message="授权请求无效或已过期。"),
                status_code=400,
                headers=sec_headers,
            )

        redir, err = provider.approve_pending(
            req_id,
            provided_secret=secret,
            csrf_token=csrf,
        )
        if redir:
            return RedirectResponse(url=redir, status_code=302, headers=sec_headers)

        pending = provider.get_pending(req_id)
        return HTMLResponse(
            _render_consent_html(pending, error_message=err or "授权失败"),
            status_code=400 if pending is None else 403,
            headers=sec_headers,
        )

    return [
        Route("/oauth/consent", endpoint=consent_get, methods=["GET"]),
        Route("/oauth/consent", endpoint=consent_post, methods=["POST"]),
    ]
