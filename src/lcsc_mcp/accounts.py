"""立创商城多账号隔离管理模块。

设计原则：
1. 100% 向后兼容：内置 `default` 账号直接映射至根 `browser_data_dir`（默认 `./.browser_data`），
   完整保留现有登录态与 `oauth_state.json`；
2. 强隔离与零明文密码：新增账号分别拥有独立的 Playwright 持久化目录
   `<browser_data_dir>/accounts/<account_id>`，不存储任何账号密码；
3. 原子持久化与安全权限：账号元数据保存至 `<browser_data_dir>/accounts.json`（权限 0600），
   支持跨进程 mtime 感知热加载，所有路径操作均做严格防路径穿越校验。
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from lcsc_mcp.models import AccountProfile

DEFAULT_ACCOUNT_ID = "default"
_ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RESERVED_NEW_IDS = frozenset({"default", "all", "accounts"})
_ALLOWED_COOKIE_DOMAIN_SUFFIXES = ("szlcsc.com", "jlc.com")


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_account_id(account_id: str) -> str:
    """规范化并校验账号 ID 格式。"""
    clean = (account_id or "").strip().lower()
    if not clean or not _ACCOUNT_ID_RE.match(clean):
        raise ValueError(
            f"非法的账号标识 {account_id!r}：仅支持 1~32 位小写字母、数字、下划线或连字符，且须以字母或数字开头。"
        )
    return clean


def _is_allowed_cookie_domain(domain: str) -> bool:
    host = (domain or "").strip().lower().lstrip(".")
    if not host:
        return False
    return any(
        host == suffix or host.endswith(f".{suffix}")
        for suffix in _ALLOWED_COOKIE_DOMAIN_SUFFIXES
    )


def parse_cookies_input(
    *,
    cookies: list[dict[str, Any]] | None = None,
    cookies_json: str = "",
    cookie_header: str = "",
    default_domain: str = ".szlcsc.com",
) -> tuple[list[dict[str, Any]], int]:
    """解析并规范化用户提供的 Cookie（支持 Playwright/浏览器扩展 JSON 与 Cookie 请求头字符串）。

    仅保留 `szlcsc.com` 与 `jlc.com` 相关域名的 Cookie，防止从整浏览器导出时混入无关站点 Cookie。

    Returns:
        (normalized_cookies, skipped_other_domains_count)
    """
    raw_items: list[dict[str, Any]] = []

    if cookies is not None:
        if not isinstance(cookies, list):
            raise ValueError("cookies 必须为对象列表。")
        raw_items.extend(item for item in cookies if isinstance(item, dict))

    if cookies_json and cookies_json.strip():
        try:
            loaded = json.loads(cookies_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"cookies_json 不是合法的 JSON 格式：{exc}") from exc
        if isinstance(loaded, dict) and isinstance(loaded.get("cookies"), list):
            loaded = loaded["cookies"]
        if not isinstance(loaded, list):
            raise ValueError("cookies_json 必须为 Cookie JSON 数组或包含 cookies 数组的 storage_state 对象。")
        raw_items.extend(item for item in loaded if isinstance(item, dict))

    if cookie_header and cookie_header.strip():
        header_val = cookie_header.strip()
        if header_val.lower().startswith("cookie:"):
            header_val = header_val[7:].strip()
        if not _is_allowed_cookie_domain(default_domain):
            raise ValueError(
                f"default_domain ({default_domain!r}) 必须属于 szlcsc.com 或 jlc.com 域名。"
            )
        for part in header_val.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, val = part.split("=", 1)
            name = name.strip()
            val = val.strip()
            if name:
                raw_items.append(
                    {
                        "name": name,
                        "value": val,
                        "domain": default_domain,
                        "path": "/",
                    }
                )

    if not raw_items:
        raise ValueError("未解析到任何有效 Cookie，请传入 cookies_json 或 cookie_header。")

    normalized: list[dict[str, Any]] = []
    skipped_other_domains = 0
    same_site_map = {
        "lax": "Lax",
        "strict": "Strict",
        "none": "None",
        "no_restriction": "None",
    }

    for item in raw_items:
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") if item.get("value") is not None else "")
        if not name:
            continue

        domain = str(item.get("domain") or "").strip()
        if not domain and item.get("url"):
            parsed_url = urlparse(str(item["url"]))
            domain = parsed_url.hostname or ""
        if not domain:
            domain = default_domain

        if not _is_allowed_cookie_domain(domain):
            skipped_other_domains += 1
            continue

        entry: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(item.get("path") or "/").strip() or "/",
        }

        raw_exp = item.get("expires")
        if raw_exp is None:
            raw_exp = item.get("expirationDate")
        if raw_exp is not None and not item.get("session", False):
            try:
                exp_val = float(raw_exp)
                if exp_val > 0:
                    entry["expires"] = exp_val
            except (TypeError, ValueError):
                pass

        if "httpOnly" in item:
            entry["httpOnly"] = bool(item["httpOnly"])
        if "secure" in item:
            entry["secure"] = bool(item["secure"])

        raw_ss = str(item.get("sameSite") or "").strip().lower()
        if raw_ss in same_site_map:
            mapped_ss = same_site_map[raw_ss]
            entry["sameSite"] = mapped_ss
            if mapped_ss == "None":
                entry["secure"] = True

        normalized.append(entry)

    if not normalized:
        raise ValueError(
            "解析后的 Cookie 中不包含任何 szlcsc.com 或 jlc.com 域名的条目"
            + (f"（已跳过 {skipped_other_domains} 条其他站点 Cookie）" if skipped_other_domains else "")
            + "。"
        )

    return normalized, skipped_other_domains


class AccountManager:
    """立创商城多账号配置注册表与隔离浏览器目录管理器。"""

    def __init__(
        self,
        browser_data_dir: Path,
        default_account: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        self.root_dir = Path(browser_data_dir)
        self.accounts_dir = self.root_dir / "accounts"
        self.state_file = self.root_dir / "accounts.json"
        self._env_default_account = (default_account or DEFAULT_ACCOUNT_ID).strip().lower()
        self._active_account: str = DEFAULT_ACCOUNT_ID
        self._accounts: dict[str, dict[str, Any]] = {}
        self._loaded_mtime_ns: int | None = None
        self._load_state()

    def _ensure_default_entry(self) -> None:
        if DEFAULT_ACCOUNT_ID not in self._accounts:
            self._accounts[DEFAULT_ACCOUNT_ID] = {
                "account_id": DEFAULT_ACCOUNT_ID,
                "label": "默认账号",
                "notes": "内置默认立创商城账号（复用根 .browser_data 目录）",
                "created_at": _utc_now_iso(),
                "last_checked_at": "",
                "last_login_status": "unknown",
                "lcsc_account_name": "",
            }

    def _load_state(self) -> None:
        self._accounts = {}
        self._active_account = DEFAULT_ACCOUNT_ID
        self._loaded_mtime_ns = None

        if self.state_file.is_file():
            try:
                stat = self.state_file.stat()
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                self._loaded_mtime_ns = stat.st_mtime_ns
            except (OSError, json.JSONDecodeError):
                raw = {}

            raw_accounts = raw.get("accounts")
            if isinstance(raw_accounts, dict):
                for aid, meta in raw_accounts.items():
                    if not isinstance(meta, dict):
                        continue
                    try:
                        norm_id = normalize_account_id(str(aid))
                    except ValueError:
                        continue
                    self._accounts[norm_id] = {
                        "account_id": norm_id,
                        "label": str(meta.get("label") or ""),
                        "notes": str(meta.get("notes") or ""),
                        "created_at": str(meta.get("created_at") or ""),
                        "last_checked_at": str(meta.get("last_checked_at") or ""),
                        "last_login_status": str(meta.get("last_login_status") or "unknown"),
                        "lcsc_account_name": str(meta.get("lcsc_account_name") or ""),
                    }

            self._ensure_default_entry()
            saved_active = str(raw.get("active_account") or "").strip().lower()
            if saved_active in self._accounts:
                self._active_account = saved_active
            elif self._env_default_account in self._accounts:
                self._active_account = self._env_default_account
        else:
            self._ensure_default_entry()
            if self._env_default_account in self._accounts:
                self._active_account = self._env_default_account

    def _reload_if_changed(self) -> None:
        if self.state_file.is_file():
            try:
                current_mtime = self.state_file.stat().st_mtime_ns
            except OSError:
                return
            if current_mtime != self._loaded_mtime_ns:
                self._load_state()
        elif self._loaded_mtime_ns is not None:
            self._load_state()

    def _save_state(self) -> None:
        self._ensure_default_entry()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "active_account": self._active_account,
            "accounts": self._accounts,
        }
        tmp_path = self.state_file.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.state_file)
        try:
            self._loaded_mtime_ns = self.state_file.stat().st_mtime_ns
        except OSError:
            self._loaded_mtime_ns = None

    def _profile_dir_for(self, account_id: str) -> Path:
        if account_id == DEFAULT_ACCOUNT_ID:
            return self.root_dir
        return self.accounts_dir / account_id

    def _to_profile(self, account_id: str) -> AccountProfile:
        meta = self._accounts[account_id]
        return AccountProfile(
            account_id=account_id,
            label=str(meta.get("label") or ""),
            notes=str(meta.get("notes") or ""),
            browser_data_dir=str(self._profile_dir_for(account_id)),
            is_active=(account_id == self._active_account),
            is_default_builtin=(account_id == DEFAULT_ACCOUNT_ID),
            created_at=str(meta.get("created_at") or ""),
            last_checked_at=str(meta.get("last_checked_at") or ""),
            last_login_status=str(meta.get("last_login_status") or "unknown"),
            lcsc_account_name=str(meta.get("lcsc_account_name") or ""),
        )

    @property
    def active_account_id(self) -> str:
        self._reload_if_changed()
        return self._active_account

    def resolve_account_id(self, account_id: str | None = None) -> str:
        """解析目标账号 ID（传入 None 或空字符串时返回当前激活账号）。"""
        self._reload_if_changed()
        if account_id is None or not str(account_id).strip():
            return self._active_account
        norm_id = normalize_account_id(str(account_id))
        if norm_id not in self._accounts:
            available = ", ".join(sorted(self._accounts.keys()))
            raise ValueError(
                f"未找到账号 {norm_id!r}。当前可用账号：{available}（可先调用 add_account 新增）。"
            )
        return norm_id

    def get_account(self, account_id: str | None = None) -> AccountProfile:
        resolved = self.resolve_account_id(account_id)
        return self._to_profile(resolved)

    def get_browser_dir(self, account_id: str | None = None) -> Path:
        resolved = self.resolve_account_id(account_id)
        return self._profile_dir_for(resolved)

    def list_accounts(self) -> list[AccountProfile]:
        self._reload_if_changed()
        ordered_ids = sorted(
            self._accounts.keys(),
            key=lambda aid: (
                0 if aid == DEFAULT_ACCOUNT_ID else 1,
                0 if aid == self._active_account else 1,
                str(self._accounts[aid].get("created_at") or ""),
                aid,
            ),
        )
        return [self._to_profile(aid) for aid in ordered_ids]

    def add_account(
        self,
        account_id: str,
        *,
        label: str = "",
        notes: str = "",
        set_active: bool = False,
    ) -> AccountProfile:
        self._reload_if_changed()
        norm_id = normalize_account_id(account_id)
        if norm_id in _RESERVED_NEW_IDS:
            raise ValueError(f"账号标识 {norm_id!r} 为系统保留名称，请换用其他名称（如 work、alt1）。")
        if norm_id in self._accounts:
            raise ValueError(f"账号 {norm_id!r} 已存在，如需修改备注请调用 update_account。")

        profile_dir = self._profile_dir_for(norm_id)
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.accounts_dir, 0o700)
            os.chmod(profile_dir, 0o700)
        except OSError:
            pass

        self._accounts[norm_id] = {
            "account_id": norm_id,
            "label": (label or "").strip() or norm_id,
            "notes": (notes or "").strip(),
            "created_at": _utc_now_iso(),
            "last_checked_at": "",
            "last_login_status": "unknown",
            "lcsc_account_name": "",
        }
        if set_active:
            self._active_account = norm_id
        self._save_state()
        return self._to_profile(norm_id)

    def update_account(
        self,
        account_id: str,
        *,
        label: str | None = None,
        notes: str | None = None,
    ) -> AccountProfile:
        resolved = self.resolve_account_id(account_id)
        meta = self._accounts[resolved]
        if label is not None:
            meta["label"] = label.strip()
        if notes is not None:
            meta["notes"] = notes.strip()
        self._save_state()
        return self._to_profile(resolved)

    def switch_account(self, account_id: str) -> AccountProfile:
        resolved = self.resolve_account_id(account_id)
        self._active_account = resolved
        self._save_state()
        return self._to_profile(resolved)

    def remove_account(
        self,
        account_id: str,
        *,
        delete_browser_data: bool = False,
    ) -> dict[str, Any]:
        resolved = self.resolve_account_id(account_id)
        if resolved == DEFAULT_ACCOUNT_ID:
            raise ValueError("内置 default 账号受保护不可删除，仅支持通过 update_account 修改备注。")

        was_active = self._active_account == resolved
        profile_dir = self._profile_dir_for(resolved)
        self._accounts.pop(resolved, None)
        if was_active:
            self._active_account = DEFAULT_ACCOUNT_ID
        self._save_state()

        deleted_dir = False
        if delete_browser_data and profile_dir.exists():
            # 严格校验目标目录位于 accounts_dir 内部，绝不误删根 .browser_data
            accounts_root_resolved = self.accounts_dir.resolve()
            target_resolved = profile_dir.resolve()
            if accounts_root_resolved in target_resolved.parents:
                shutil.rmtree(target_resolved)
                deleted_dir = True

        return {
            "removed_account": resolved,
            "was_active": was_active,
            "active_account": self._active_account,
            "deleted_browser_data": deleted_dir,
            "browser_data_dir": str(profile_dir),
        }

    def record_login_check(
        self,
        account_id: str,
        *,
        status: str,
        lcsc_account_name: str = "",
    ) -> None:
        self._reload_if_changed()
        norm_id = normalize_account_id(account_id)
        if norm_id not in self._accounts:
            return
        meta = self._accounts[norm_id]
        meta["last_checked_at"] = _utc_now_iso()
        meta["last_login_status"] = status
        if lcsc_account_name:
            meta["lcsc_account_name"] = lcsc_account_name.strip()
        elif status == "not_logged_in":
            meta["lcsc_account_name"] = ""
        self._save_state()
