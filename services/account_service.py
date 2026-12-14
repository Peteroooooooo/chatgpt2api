from __future__ import annotations

import base64
import json
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Condition, Lock, Thread
from typing import Any
from urllib.parse import urlencode

from services.config import config
from services.log_service import (
    LOG_TYPE_ACCOUNT,
    log_service,
)
from services.storage.base import StorageBackend
from services.real_chat_test_prompts import (
    REAL_CHAT_TEST_PROMPT_HISTORY_LIMIT,
    choose_real_chat_test_prompt,
)
from utils import browser_profile
from utils.helper import anonymize_token


def _url_path(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(str(url)).path.rstrip("/")


class ImageAccountsBusyError(RuntimeError):
    """Every eligible image account stayed at image_account_concurrency for the whole wait."""


class AccountService:
    """账号池服务，使用 token -> account 的 dict 保存账号。"""

    _NEW_ACCOUNT_INVALID_GRACE_SECONDS = 10 * 60
    _INVALID_CONFIRM_SECONDS = 30
    _ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 24 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_SECONDS = 3 * 24 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_ERROR_BACKOFF_SECONDS = 6 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_BATCH_SIZE = 3
    _TOKEN_REFRESH_ERROR_BACKOFF_SECONDS = 5 * 60
    _OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
    _OAUTH_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
    _OAUTH_USER_AGENT = browser_profile.USER_AGENT
    _CONVERSATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,200}$")

    # 刷新进度追踪
    _refresh_progress: dict[str, dict] = {}
    _refresh_progress_lock = Lock()
    # 重新登录进度追踪
    _relogin_progress: dict[str, dict] = {}
    _relogin_progress_lock = Lock()

    def __init__(self, storage_backend: StorageBackend):
        self.storage = storage_backend
        self._lock = Lock()
        self._token_refresh_lock = Lock()
        self._image_slot_condition = Condition(self._lock)
        self._accounts = self._load_accounts()
        self._image_inflight: dict[str, int] = {}
        # Image picks: sequence number of each account's last pick, for round-robin among equally loaded accounts.
        self._image_last_pick: dict[str, int] = {}
        self._image_pick_seq = 0
        # Text picks (chat, responses, messages, search): the account picked longest ago goes next.
        # Keyed by access token like _image_last_pick and moved with it on renewal and merge.
        self._text_last_pick: dict[str, int] = {}
        self._text_pick_seq = 0
        self._seed_text_last_pick()
        self._token_aliases: dict[str, str] = {}
        self._real_chat_test_active_tokens: set[str] = set()
        self._cumulative_total = self._load_cumulative_total()

    def _get_cumulative_file(self) -> Path:
        from services.config import DATA_DIR
        return DATA_DIR / ".cumulative_total"

    def _load_cumulative_total(self) -> int:
        try:
            f = self._get_cumulative_file()
            if f.exists():
                return int(f.read_text().strip())
        except Exception:
            pass
        return len(self._accounts)

    def _save_cumulative_total(self) -> None:
        try:
            self._get_cumulative_file().write_text(str(self._cumulative_total))
        except Exception:
            pass

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _decode_jwt_payload(token: str) -> dict:
        try:
            payload = str(token or "").split(".")[1]
            payload += "=" * ((4 - len(payload) % 4) % 4)
            import base64
            import json
            data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _parse_time(value: object) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            try:
                parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _timestamp_to_iso(value: object) -> str:
        try:
            ts = int(value)
        except (TypeError, ValueError):
            return ""
        tz = timezone(timedelta(hours=8))
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).isoformat()

    def _load_accounts(self) -> dict[str, dict]:
        accounts = self.storage.load_accounts()
        return {
            normalized["access_token"]: normalized
            for item in accounts
            if (normalized := self._normalize_account(item)) is not None
        }

    def _save_accounts(self) -> None:
        self.storage.save_accounts(list(self._accounts.values()))

    def _seed_text_last_pick(self) -> None:
        """Start the text rotation from each account's stored last_used_at.

        Without this a restart would send the next requests to the head of the list.
        Accounts never used stay out of the map and so go first.
        """
        used = sorted(
            (
                (used_at, token)
                for token, account in self._accounts.items()
                if (used_at := self._parse_time(account.get("last_used_at"))) is not None
            ),
            key=lambda item: item[0],
        )
        self._text_last_pick = {token: seq for seq, (_, token) in enumerate(used, start=1)}
        self._text_pick_seq = len(used)

    def _move_pick_records_locked(self, old_token: str, new_token: str) -> None:
        """Carry an account's in-memory pick history over to its new access token.

        When several records end on one token (a merge), the most recent pick wins so the
        merged account does not jump the queue.
        """
        for picks in (self._image_last_pick, self._text_last_pick):
            if old_token in picks:
                seq = picks.pop(old_token)
                picks[new_token] = max(seq, picks.get(new_token, seq))

    @staticmethod
    def _image_cooldown_until(account: dict) -> datetime | None:
        return AccountService._parse_time(account.get("image_limited_until"))

    @staticmethod
    def _is_image_account_available(account: dict) -> bool:
        if not isinstance(account, dict):
            return False
        status = account.get("status")
        if status in {"禁用", "异常"}:
            return False
        if status == "限流":
            # An account put on an image cooldown after an upstream limit comes back as a
            # candidate once the cooldown is over; the live quota check before use decides.
            until = AccountService._image_cooldown_until(account)
            if until is None or until > datetime.now(timezone.utc):
                return False
        return int(account.get("quota") or 0) > 0

    @staticmethod
    def _drop_image_cooldown_unless_limited(account: dict) -> dict:
        if account.get("status") != "限流":
            account.pop("image_limited_until", None)
            account.pop("image_limited_reason", None)
        return account

    @classmethod
    def _account_matches_plan_type(cls, account: dict, plan_type: str | None = None) -> bool:
        if not plan_type:
            return True
        normalized_plan = cls._normalize_account_type(plan_type)
        normalized_account = cls._normalize_account_type(account.get("type"))
        if not normalized_plan or not normalized_account:
            return False
        return normalized_plan.lower() == normalized_account.lower()

    @classmethod
    def _account_matches_source_type(cls, account: dict, source_type: str | None = None) -> bool:
        if not source_type:
            return True
        return cls._normalize_source_type(account.get("source_type")) == cls._normalize_source_type(source_type)

    @classmethod
    def _account_matches_any_plan_type(cls, account: dict, plan_types: set[str] | tuple[str, ...] | None = None) -> bool:
        if not plan_types:
            return True
        normalized_account = cls._normalize_account_type(account.get("type"))
        normalized_plans = {
            normalized
            for plan_type in plan_types
            if (normalized := cls._normalize_account_type(plan_type))
        }
        return bool(normalized_account and normalized_account in normalized_plans)

    @staticmethod
    def _normalize_source_type(value: object) -> str:
        return str(value or "web").strip().lower() or "web"

    @staticmethod
    def _normalize_account_type(value: object) -> str | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        key = raw.lower().replace("-", "_").replace(" ", "_")
        compact = key.replace("_", "")
        aliases = {
            "free": "free",
            "plus": "Plus",
            "pro": "Pro",
            "prolite": "ProLite",
            "team": "Team",
            "business": "Team",
            "enterprise": "Enterprise",
        }
        return aliases.get(compact) or aliases.get(key) or raw

    def _search_account_type(self, payload: object) -> str | None:
        if isinstance(payload, dict):
            for key in ("plan_type", "account_plan", "account_type", "subscription_type", "type"):
                plan = self._normalize_account_type(payload.get(key))
                if plan:
                    return plan
            for value in payload.values():
                plan = self._search_account_type(value)
                if plan:
                    return plan
        elif isinstance(payload, list):
            for value in payload:
                plan = self._search_account_type(value)
                if plan:
                    return plan
        return None

    def _normalize_account(self, item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        access_token = item.get("access_token") or item.get("accessToken") or ""
        if not access_token:
            return None
        normalized = dict(item)
        normalized.pop("accessToken", None)
        normalized["access_token"] = access_token
        # The token's own exp is the truth; a stored copy goes stale when a relogin swaps the token.
        exp = self._jwt_exp(access_token)
        if exp > 0:
            normalized["access_token_expires_at"] = datetime.fromtimestamp(exp, timezone.utc).isoformat()
        if str(normalized.get("type") or "").strip().lower() == "codex":
            normalized["export_type"] = "codex"
            normalized.pop("type", None)
        normalized["type"] = normalized.get("type") or "free"
        normalized["status"] = normalized.get("status") or "正常"
        normalized["quota"] = max(0, int(normalized.get("quota") if normalized.get("quota") is not None else 0))
        normalized["email"] = normalized.get("email") or None
        normalized["user_id"] = normalized.get("user_id") or None
        normalized["proxy"] = str(normalized.get("proxy") or "").strip()
        source_type = normalized.get("source_type")
        if not source_type and str(normalized.get("export_type") or "").strip().lower() == "codex":
            source_type = "codex"
        normalized["source_type"] = self._normalize_source_type(source_type)
        limits_progress = normalized.get("limits_progress")
        normalized["limits_progress"] = limits_progress if isinstance(limits_progress, list) else []
        normalized["default_model_slug"] = normalized.get("default_model_slug") or None
        normalized["restore_at"] = normalized.get("restore_at") or None
        normalized["success"] = int(normalized.get("success") or 0)
        normalized["fail"] = int(normalized.get("fail") or 0)
        normalized["invalid_count"] = int(normalized.get("invalid_count") or 0)
        # Checks in a row where a renewal worked but ChatGPT still rejected the token.
        normalized["invalid_after_renewal_count"] = int(normalized.get("invalid_after_renewal_count") or 0)
        normalized["invalid_after_renewal_since"] = normalized.get("invalid_after_renewal_since") or None
        normalized["last_used_at"] = normalized.get("last_used_at")
        normalized["last_invalid_at"] = normalized.get("last_invalid_at") or None
        normalized["last_refresh_error"] = normalized.get("last_refresh_error") or None
        normalized["last_refresh_error_at"] = normalized.get("last_refresh_error_at") or None
        normalized["last_token_refresh_at"] = normalized.get("last_token_refresh_at") or None
        normalized["last_token_refresh_error"] = normalized.get("last_token_refresh_error") or None
        normalized["last_token_refresh_error_at"] = normalized.get("last_token_refresh_error_at") or None
        session_token = normalized.get("session_token") or normalized.get("sessionToken")
        normalized.pop("sessionToken", None)
        normalized["session_token"] = str(session_token).strip() if session_token else None
        if "has_plus_promo" in item:
            normalized["has_plus_promo"] = bool(item.get("has_plus_promo"))
        if "promo_title" in item:
            normalized["promo_title"] = str(item.get("promo_title") or "")
        if "has_team_promo" in item:
            normalized["has_team_promo"] = bool(item.get("has_team_promo"))
        if "team_promo_title" in item:
            normalized["team_promo_title"] = str(item.get("team_promo_title") or "")
        if "team_promo_campaign_id" in item:
            normalized["team_promo_campaign_id"] = str(item.get("team_promo_campaign_id") or "")
        if "has_pro_lite_promo" in item:
            normalized["has_pro_lite_promo"] = bool(item.get("has_pro_lite_promo"))
        if "pro_lite_promo_title" in item:
            normalized["pro_lite_promo_title"] = str(item.get("pro_lite_promo_title") or "")
        if "pro_lite_promo_campaign_id" in item:
            normalized["pro_lite_promo_campaign_id"] = str(item.get("pro_lite_promo_campaign_id") or "")
        if "promo_campaigns" in item:
            raw_campaigns = item.get("promo_campaigns")
            normalized["promo_campaigns"] = (
                [dict(c) for c in raw_campaigns if isinstance(c, dict)]
                if isinstance(raw_campaigns, list)
                else []
            )
        if "promo_checked_at" in item:
            normalized["promo_checked_at"] = item.get("promo_checked_at") or None
        chat_test_status = str(normalized.get("chat_test_status") or "未测试").strip()
        if chat_test_status not in {"未测试", "可用", "不可用", "测试失败"}:
            chat_test_status = "未测试"
        normalized["chat_test_status"] = chat_test_status
        normalized["chat_test_checked_at"] = normalized.get("chat_test_checked_at") or None
        normalized["chat_test_error"] = str(normalized.get("chat_test_error") or "")
        real_chat_test_status = str(normalized.get("real_chat_test_status") or "未测试").strip()
        if real_chat_test_status not in {"未测试", "可用", "不可用", "测试失败"}:
            real_chat_test_status = "未测试"
        normalized["real_chat_test_status"] = real_chat_test_status
        normalized["real_chat_test_checked_at"] = normalized.get("real_chat_test_checked_at") or None
        normalized["real_chat_test_error"] = str(normalized.get("real_chat_test_error") or "")
        normalized["real_chat_test_prompt_id"] = str(normalized.get("real_chat_test_prompt_id") or "").strip()
        normalized["real_chat_test_prompt"] = str(normalized.get("real_chat_test_prompt") or "").strip()
        conversation_id = str(normalized.get("real_chat_test_conversation_id") or "").strip()
        if not self._CONVERSATION_ID_PATTERN.fullmatch(conversation_id):
            conversation_id = ""
        normalized["real_chat_test_conversation_id"] = conversation_id
        normalized["real_chat_test_conversation_url"] = (
            f"https://chatgpt.com/c/{conversation_id}" if conversation_id else ""
        )
        prompt_history = normalized.get("real_chat_test_prompt_history")
        if not isinstance(prompt_history, list):
            prompt_history = []
        normalized["real_chat_test_prompt_history"] = [
            str(item).strip()
            for item in prompt_history
            if str(item or "").strip()
        ][-REAL_CHAT_TEST_PROMPT_HISTORY_LIMIT:]
        normalized["created_at"] = normalized.get("created_at") or AccountService._now()
        return normalized

    @staticmethod
    def _jwt_exp(access_token: str) -> int:
        try:
            return int(AccountService._decode_jwt_payload(access_token).get("exp") or 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _token_expires_in(cls, access_token: str) -> int | None:
        exp = cls._jwt_exp(access_token)
        if exp <= 0:
            return None
        return exp - int(time.time())

    @classmethod
    def _token_needs_refresh(cls, access_token: str, *, force: bool = False) -> bool:
        if force:
            return True
        remaining = cls._token_expires_in(access_token)
        return remaining is not None and remaining <= cls._ACCESS_TOKEN_REFRESH_SKEW_SECONDS

    @classmethod
    def _token_issued_at(cls, access_token: str) -> datetime | None:
        try:
            iat = int(cls._decode_jwt_payload(access_token).get("iat") or 0)
        except (TypeError, ValueError):
            return None
        if iat <= 0:
            return None
        return datetime.fromtimestamp(iat, tz=timezone.utc)

    @staticmethod
    def _safe_response_text(response: object, limit: int = 300) -> str:
        try:
            return str(getattr(response, "text", "") or "")[:limit]
        except Exception:
            return ""

    def _resolve_access_token_locked(self, access_token: str) -> str:
        token = str(access_token or "").strip()
        seen: set[str] = set()
        while token and token not in self._accounts and token in self._token_aliases and token not in seen:
            seen.add(token)
            token = self._token_aliases.get(token, token)
        return token

    def resolve_access_token(self, access_token: str) -> str:
        if not access_token:
            return ""
        with self._lock:
            return self._resolve_access_token_locked(access_token)

    def _get_account_for_token(self, access_token: str) -> tuple[str, dict | None]:
        with self._lock:
            resolved = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(resolved)
            return resolved, dict(account) if account else None

    def _record_token_refresh_error(self, access_token: str, event: str, error: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            resolved = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(resolved)
            if current is None:
                return
            next_item = dict(current)
            next_item["last_token_refresh_error"] = str(error or "refresh token failed")
            next_item["last_token_refresh_error_at"] = now
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[resolved] = account
                self._save_accounts()
        log_service.add(
            LOG_TYPE_ACCOUNT,
            "refresh_token 刷新 access_token 失败",
            {"source": event, "token": anonymize_token(access_token), "error": str(error or "")},
        )

    def _recent_token_refresh_error(self, account: dict) -> bool:
        last_error_at = self._parse_time(account.get("last_token_refresh_error_at"))
        if last_error_at is None:
            return False
        return (datetime.now(timezone.utc) - last_error_at).total_seconds() < self._TOKEN_REFRESH_ERROR_BACKOFF_SECONDS

    def _recent_refresh_token_keepalive_error(self, account: dict, now: datetime) -> bool:
        last_error_at = self._parse_time(account.get("last_token_refresh_error_at"))
        if last_error_at is None:
            return False
        return (now - last_error_at).total_seconds() < self._REFRESH_TOKEN_KEEPALIVE_ERROR_BACKOFF_SECONDS

    def _refresh_token_keepalive_anchor(self, account: dict) -> datetime | None:
        return (
            self._parse_time(account.get("last_token_refresh_at"))
            or self._token_issued_at(str(account.get("access_token") or ""))
            or self._parse_time(account.get("created_at"))
        )

    def _refresh_token_keepalive_due_at(self, account: dict, now: datetime) -> datetime | None:
        if not str(account.get("refresh_token") or "").strip():
            return None
        if account.get("status") == "禁用":
            return None
        if self._recent_refresh_token_keepalive_error(account, now):
            return None
        anchor = self._refresh_token_keepalive_anchor(account)
        if anchor is None:
            return now
        due_at = anchor + timedelta(seconds=self._REFRESH_TOKEN_KEEPALIVE_SECONDS)
        return due_at if due_at <= now else None

    def _request_access_token_refresh(self, refresh_token: str, account: dict | None = None) -> dict[str, str]:
        from curl_cffi import requests
        from services.proxy_service import proxy_settings

        session = requests.Session(**proxy_settings.build_session_kwargs(
            account=account, impersonate=browser_profile.IMPERSONATE, verify=True, headers=browser_profile.base_headers()
        ))
        try:
            response = session.post(
                self._OAUTH_TOKEN_URL,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": self._OAUTH_USER_AGENT,
                },
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self._OAUTH_CLIENT_ID,
                },
                timeout=60,
            )
            data = response.json() if response.text else {}
            if response.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
                detail = ""
                if isinstance(data, dict):
                    detail = str(data.get("error_description") or data.get("error") or data.get("message") or "")
                detail = detail or self._safe_response_text(response)
                raise RuntimeError(f"oauth_refresh_http_{response.status_code}{': ' + detail if detail else ''}")
            return {
                "access_token": str(data.get("access_token") or "").strip(),
                "refresh_token": str(data.get("refresh_token") or refresh_token).strip(),
                "id_token": str(data.get("id_token") or "").strip(),
            }
        finally:
            session.close()

    def _apply_refreshed_tokens(self, old_access_token: str, token_data: dict, event: str) -> str:
        now = datetime.now(timezone.utc).isoformat()
        with self._image_slot_condition:
            old_token = self._resolve_access_token_locked(old_access_token)
            current = self._accounts.get(old_token)
            if current is None:
                return old_token
            new_token = str(token_data.get("access_token") or old_token).strip()
            if not new_token:
                return old_token

            next_item = dict(current)
            next_item["access_token"] = new_token
            if token_data.get("refresh_token"):
                next_item["refresh_token"] = str(token_data.get("refresh_token") or "").strip()
            if token_data.get("id_token"):
                next_item["id_token"] = str(token_data.get("id_token") or "").strip()
            for key in (
                "session_token",
                "access_token_expires_at",
                "auth_session_expires_at",
                "email",
                "user_id",
                "type",
            ):
                if token_data.get(key) is not None:
                    next_item[key] = token_data[key]
            next_item["last_token_refresh_at"] = now
            next_item["last_token_refresh_error"] = None
            next_item["last_token_refresh_error_at"] = None
            rotated = new_token != old_token
            if rotated:
                # Only a new token clears the invalid-token record. A renewal that hands back
                # the token ChatGPT just rejected proves nothing, so the count keeps going.
                next_item["invalid_count"] = 0
                next_item["last_invalid_at"] = None
                next_item["last_refresh_error"] = None
                next_item["last_refresh_error_at"] = None

            account = self._normalize_account(next_item)
            if account is None:
                return old_token

            if rotated:
                self._accounts.pop(old_token, None)
                self._token_aliases[old_token] = new_token
                old_inflight = int(self._image_inflight.pop(old_token, 0))
                if old_inflight:
                    self._image_inflight[new_token] = int(self._image_inflight.get(new_token, 0)) + old_inflight
                self._move_pick_records_locked(old_token, new_token)
            self._accounts[new_token] = account
            self._save_accounts()
            self._image_slot_condition.notify_all()

        mechanism = "session_token" if token_data.get("session_token") else "refresh_token"
        log_service.add(
            LOG_TYPE_ACCOUNT,
            "自动续期已刷新 access_token",
            {
                "source": event,
                "mechanism": mechanism,
                "token": anonymize_token(new_token),
                "rotated": rotated,
            },
        )
        return new_token

    def refresh_access_token(self, access_token: str, *, force: bool = False, event: str = "refresh_access_token") -> str:
        if not access_token:
            return ""
        with self._token_refresh_lock:
            resolved_token, account = self._get_account_for_token(access_token)
            if not account:
                return access_token
            active_token = str(account.get("access_token") or resolved_token or access_token)
            if not self._token_needs_refresh(active_token, force=force):
                return active_token
            refresh_token = str(account.get("refresh_token") or "").strip()
            session_token = str(account.get("session_token") or account.get("sessionToken") or "").strip()
            if not refresh_token and not session_token:
                return active_token
            if not force and self._recent_token_refresh_error(account):
                return active_token

            if session_token:
                try:
                    from services.openai_session_service import refresh_chatgpt_session

                    token_data = refresh_chatgpt_session(account)
                    if token_data.get("access_token"):
                        return self._apply_refreshed_tokens(active_token, token_data, event)
                except Exception as exc:
                    self._record_token_refresh_error(active_token, event, str(exc))
                    if not refresh_token:
                        return active_token
            try:
                token_data = self._request_access_token_refresh(refresh_token, account)
            except Exception as exc:
                error_str = str(exc or "")
                self._record_token_refresh_error(active_token, event, error_str)
                # 如果是 app_session_terminated 错误，尝试密码重新登录
                if "app_session_terminated" in error_str.lower():
                    creds = self.relogin_credentials(account)
                    if creds:
                        email, password = creds
                        t = Thread(
                            target=self._password_re_login_thread,
                            args=(active_token, email, password, event),
                            daemon=True,
                        )
                        t.start()
                return active_token
            return self._apply_refreshed_tokens(active_token, token_data, event)

    def force_renew(self, access_token: str, event: str = "patrol") -> tuple[str, str]:
        """Renew now via session_token, then refresh_token. Returns (token, error); never starts a relogin."""
        with self._token_refresh_lock:
            resolved_token, account = self._get_account_for_token(access_token)
            if not account:
                return access_token, "account not found"
            active_token = str(account.get("access_token") or resolved_token or access_token)
            refresh_token = str(account.get("refresh_token") or "").strip()
            session_token = str(account.get("session_token") or account.get("sessionToken") or "").strip()
            if not refresh_token and not session_token:
                return active_token, "no refresh_token or session_token"
            errors: list[str] = []
            if session_token:
                try:
                    from services.openai_session_service import refresh_chatgpt_session

                    token_data = refresh_chatgpt_session(account)
                    if token_data.get("access_token"):
                        return self._apply_refreshed_tokens(active_token, token_data, event), ""
                    errors.append("session_token: no access_token returned")
                except Exception as exc:
                    errors.append(f"session_token: {exc}")
            if refresh_token:
                try:
                    token_data = self._request_access_token_refresh(refresh_token, account)
                    return self._apply_refreshed_tokens(active_token, token_data, event), ""
                except Exception as exc:
                    errors.append(f"refresh_token: {exc}")
            error = "; ".join(errors)
            self._record_token_refresh_error(active_token, event, error)
            return active_token, error

    relogin_cooldown_seconds = 6 * 60 * 60
    auto_relogin_enabled = True
    relogin_without_password = True
    push_auth_wait_seconds = 120
    relogin_max_failures = 3
    # Retrying cannot fix these; the account waits for the user after the first one.
    RELOGIN_NEEDS_USER_ERRORS = frozenset({
        "google_sign_in_account",
        "invalid_password",
        "push_auth_denied",
        "push_auth_timeout",
        "need_verification_code",
        "password_required",
        "account_not_registered",
        "password_not_set",
        "account_deactivated",
    })
    _RELOGIN_FORCED_EVENTS = {"manual_relogin", "patrol"}
    _relogin_inflight: set[str] = set()
    _relogin_inflight_lock = Lock()

    def apply_relogin_policy(self, settings: dict) -> None:
        self.relogin_cooldown_seconds = max(0, int(settings.get("relogin_cooldown_hours", 6))) * 3600
        self.auto_relogin_enabled = bool(settings.get("auto_relogin_enabled", True))
        self.relogin_without_password = bool(settings.get("relogin_without_password", True))
        # OpenAI drops an unanswered approval prompt after about 10 minutes.
        self.push_auth_wait_seconds = min(600, max(0, int(settings.get("push_auth_wait_seconds", 120))))
        self.relogin_max_failures = max(0, int(settings.get("relogin_max_failures", 3)))

    def relogin_credentials(self, account: dict) -> tuple[str, str] | None:
        """(email, password) to log in with; password is "" for an email-code login. None if impossible."""
        email = str(account.get("email") or "").strip()
        password = str(account.get("password") or "")
        if not email:
            return None
        if password.strip():
            return email, password
        if not self.relogin_without_password:
            return None
        try:
            from services.mailbox.service import mailbox_service

            return (email, "") if mailbox_service.resolve(email) is not None else None
        except Exception:
            return None

    def _relogin_allowed(self, access_token: str, event: str) -> bool:
        if event == "manual_relogin":
            return True
        account = self.get_account(access_token) or {}
        if account.get("relogin_paused"):
            return False
        if event in self._RELOGIN_FORCED_EVENTS:
            return True
        if not self.auto_relogin_enabled:
            return False
        if not int(account.get("relogin_fail_count") or 0):
            return True
        last = self._parse_time(account.get("last_relogin_at"))
        return last is None or (datetime.now(timezone.utc) - last).total_seconds() >= self.relogin_cooldown_seconds

    def _mark_relogin_failed(self, access_token: str, error: str) -> None:
        """Keep the account (and its stored password). Automatic retries stop once the
        error needs the user or temporary failures reach relogin_max_failures in a row."""
        account = self.get_account(access_token) or {}
        error = str(error or "unknown")
        count = int(account.get("relogin_fail_count") or 0) + 1
        paused = error in self.RELOGIN_NEEDS_USER_ERRORS or (0 < self.relogin_max_failures <= count)
        self.update_account(access_token, {
            "status": "异常",
            "quota": 0,
            "last_relogin_at": datetime.now(timezone.utc).isoformat(),
            "last_relogin_error": error[:300],
            "relogin_fail_count": count,
            "relogin_paused": paused,
        }, quiet=True)

    def _password_re_login_thread(self, access_token: str, email: str, password: str, event: str, progress_id: str | None = None) -> None:
        """密码重新登录线程入口：同一邮箱同时只跑一个登录，自动触发的失败重试有冷却。"""
        key = str(email or "").strip().lower()
        if not self._relogin_allowed(access_token, event):
            if progress_id:
                self.update_relogin_progress(progress_id, access_token, "跳过", "上次重登失败，冷却中")
            return
        with self._relogin_inflight_lock:
            if key in self._relogin_inflight:
                if progress_id:
                    self.update_relogin_progress(progress_id, access_token, "跳过", "该邮箱正在登录")
                return
            self._relogin_inflight.add(key)
        try:
            self._password_re_login_body(access_token, email, password, event, progress_id)
        finally:
            with self._relogin_inflight_lock:
                self._relogin_inflight.discard(key)

    def _password_re_login_body(self, access_token: str, email: str, password: str, event: str, progress_id: str | None = None) -> None:
        try:
            # Only a relogin the user started themselves waits for the phone; they are there to tap it.
            push_wait = self.push_auth_wait_seconds if event == "manual_relogin" else 0
            result = self._login_with_password(email, password, push_wait)
            if result.get("ok"):
                # 登录成功，更新账号
                new_access_token = result.get("access_token", "")
                new_refresh_token = result.get("refresh_token", "")
                new_id_token = result.get("id_token", "")
                new_expires_at = result.get("expires_at")

                # 构建 token_data 供 _apply_refreshed_tokens 使用
                token_data = {
                    "access_token": new_access_token,
                    "refresh_token": new_refresh_token,
                    "id_token": new_id_token,
                }

                # 使用 _apply_refreshed_tokens 更新账号（处理 token 别名）
                new_token = self._apply_refreshed_tokens(access_token, token_data, f"{event}:password_relogin")

                # 额外更新 source_type 和 status（静默，避免重复日志）
                self.update_account(new_token, {
                    "source_type": result.get("source_type", "password"),
                    "status": "正常",
                    "last_relogin_at": datetime.now(timezone.utc).isoformat(),
                    "last_relogin_error": None,
                    "relogin_fail_count": 0,
                    "relogin_paused": False,
                    "invalid_after_renewal_count": 0,
                    "invalid_after_renewal_since": None,
                }, quiet=True)

                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "更新账号",
                    {
                        "source": event,
                        "old_token": anonymize_token(access_token),
                        "new_token": anonymize_token(new_access_token),
                        "email": email,
                        "status": "成功",
                        "via": result.get("login_via"),
                    },
                )
                if progress_id:
                    self.update_relogin_progress(progress_id, access_token, "成功")
            else:
                # 登录失败
                error_type = result.get("error", "")
                if error_type == "password_verify_failed_403" and isinstance(result.get("detail"), dict):
                    log_service.add(
                        LOG_TYPE_ACCOUNT,
                        "更新账号",
                        {
                            "source": event,
                            "token": anonymize_token(access_token),
                            "email": email,
                            "status": "失败",
                            "error": error_type,
                            "detail": result.get("detail", {}),
                        },
                    )
                    detail_error = result["detail"].get("error", {})
                    if isinstance(detail_error, dict) and detail_error.get("code") == "account_deactivated":
                        # 账号已删除/停用 → 标记为禁用
                        self.update_account(access_token, {"status": "禁用", "quota": 0}, quiet=True)
                        account = self.get_account(access_token) or {}
                        log_service.add(
                            LOG_TYPE_ACCOUNT,
                            "账号已停用-标记禁用",
                            {
                                "source": event,
                                "token": anonymize_token(access_token),
                                "email": email,
                                "detail": result.get("detail", {}),
                            },
                        )
                        if progress_id:
                            self.update_relogin_progress(progress_id, access_token, "禁用")
                    else:
                        # 永久故障：将账号标记为异常（或自动移除）
                        self._mark_relogin_failed(access_token, error_type)
                        if progress_id:
                            self.update_relogin_progress(progress_id, access_token, "异常", error_type)
                else:
                    log_service.add(
                        LOG_TYPE_ACCOUNT,
                        "更新账号",
                        {
                            "source": event,
                            "token": anonymize_token(access_token),
                            "email": email,
                            "status": "失败",
                            "error": error_type,
                            "detail": result.get("detail", {}),
                        },
                    )
                    # 永久故障：将账号标记为异常（或自动移除）
                    self._mark_relogin_failed(access_token, error_type)
                    if progress_id:
                        self.update_relogin_progress(progress_id, access_token, "异常", error_type)
        except Exception as exc:
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "更新账号",
                {
                    "source": event,
                    "token": anonymize_token(access_token),
                    "email": email,
                    "status": "异常",
                    "error": str(exc),
                },
            )
            # 将账号标记为异常（或自动移除）
            self._mark_relogin_failed(access_token, str(exc))
            if progress_id:
                self.update_relogin_progress(progress_id, access_token, "异常", str(exc))

    @staticmethod
    def _start_passwordless_login(session, email: str, device_id: str, login_headers: dict):
        """Submit the email on the log-in screen. For accounts without a password OpenAI
        answers with page.type=email_otp_verification and mails a code itself."""
        headers = {**login_headers, "referer": "https://auth.openai.com/log-in"}
        headers.pop("openai-sentinel-token", None)
        try:
            from utils.sentinel import build_sentinel_token

            sentinel_val, oai_sc_val = build_sentinel_token(session, device_id, "authorize_continue")
            headers["openai-sentinel-token"] = sentinel_val
            if oai_sc_val:
                session.cookies.set("oai-sc", oai_sc_val, domain=".openai.com")
        except Exception:
            pass
        return session.post(
            "https://auth.openai.com/api/accounts/authorize/continue",
            headers=headers,
            json={"username": {"value": email, "kind": "email"}, "screen_hint": "login"},
            timeout=30,
        )

    def _login_with_password(self, email: str, password: str, push_wait_seconds: int = 0) -> dict:
        """通过邮箱+密码登录，返回 {access_token, refresh_token, id_token, ...}"""
        from curl_cffi import requests
        
        # 常量
        auth_base = "https://auth.openai.com"
        platform_oauth_audience = "https://api.openai.com/v1"
        platform_auth0_client = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
        platform_oauth_client_id = self._OAUTH_CLIENT_ID
        platform_oauth_redirect_uri = "https://platform.openai.com/auth/callback"
        user_agent = self._OAUTH_USER_AGENT
        
        # 创建 session（与上游请求走同一出口：账号代理 > 运行时代理 > 全局代理）
        from services.proxy_service import proxy_settings

        session = requests.Session(**proxy_settings.build_session_kwargs(
            impersonate=browser_profile.IMPERSONATE, verify=False, upstream=True, headers=browser_profile.base_headers()
        ))

        try:
            device_id = str(uuid.uuid4())
            
            # ─── 方式2: OAuth authorize 流程 ──────────────────────────
            # 使用 Platform Client + PKCE
            
            from utils.pkce import generate_pkce
            code_verifier, code_challenge = generate_pkce()
            
            # ② 发起 OAuth authorize 请求 (使用 Platform Client + PKCE)
            session.cookies.set("oai-did", device_id, domain=".auth.openai.com")
            session.cookies.set("oai-did", device_id, domain="auth.openai.com")
            params = {
                "issuer": auth_base,
                "client_id": platform_oauth_client_id,
                "audience": platform_oauth_audience,
                "redirect_uri": platform_oauth_redirect_uri,
                "device_id": device_id,
                # Without a password, a login_hint lands on the sign-up email check (code accepted,
                # then "about you" + registration_disallowed). Plain login + submitting the email works.
                # New emails are registered beforehand through chatgpt.com (services/signup.py).
                "screen_hint": "login_or_signup" if password else "login",
                "max_age": "0",
                **({"login_hint": email} if password else {}),
                "scope": "openid profile email offline_access",
                "response_type": "code",
                "response_mode": "query",
                "state": secrets.token_urlsafe(32),
                "nonce": secrets.token_urlsafe(32),
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "auth0Client": platform_auth0_client,
            }
            authorize_url = f"{auth_base}/api/accounts/authorize?{urlencode(params)}"
            resp = session.get(
                authorize_url,
                headers={
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "user-agent": user_agent,
                    "sec-ch-ua": browser_profile.SEC_CH_UA,
                    "sec-ch-ua-mobile": browser_profile.SEC_CH_UA_MOBILE,
                    "sec-ch-ua-platform": browser_profile.SEC_CH_UA_PLATFORM,
                    "sec-fetch-dest": "document",
                    "sec-fetch-mode": "navigate",
                    "sec-fetch-site": "cross-site",
                    "sec-fetch-user": "?1",
                    "upgrade-insecure-requests": "1",
                    "referer": "https://platform.openai.com/",
                },
                allow_redirects=True,
                timeout=30,
            )
            
            if resp.status_code not in (200, 302):
                return {"ok": False, "error": f"authorize_failed_{resp.status_code}", "detail": {"url": resp.url, "text": resp.text[:500]}}
            
            # 检测最终 URL 是否指向错误页面
            final_url = str(resp.url)
            if password and _url_path(final_url) == "/email-verification":
                # With login_hint an existing account lands on /log-in/password; a new email lands
                # on the passwordless sign-up check, whose code this client never gets mailed.
                return {"ok": False, "error": "account_not_registered", "detail": {"url": final_url[:200]}}
            if "/error" in final_url and "payload=" in final_url:
                from urllib.parse import parse_qs, urlparse
                try:
                    parsed_query = parse_qs(urlparse(final_url).query)
                    error_payload_b64 = parsed_query.get("payload", [""])[0]
                    error_payload_b64 += "=" * ((4 - len(error_payload_b64) % 4) % 4)
                    error_payload = json.loads(base64.b64decode(error_payload_b64))
                    error_code = error_payload.get("errorCode", "")
                    if error_code == "rate_limit_exceeded":
                        return {"ok": False, "error": "rate_limit_exceeded", "detail": error_payload}
                    else:
                        return {"ok": False, "error": f"authorize_error_{error_code}", "detail": error_payload}
                except Exception as e:
                    return {"ok": False, "error": "authorize_redirect_error", "detail": {"url": final_url, "parse_error": str(e)}}
            
            # ③ 提交密码验证
            login_headers = {
                "accept": "application/json",
                "accept-language": "zh-CN,zh;q=0.9",
                "content-type": "application/json",
                "origin": auth_base,
                "priority": "u=1, i",
                "user-agent": user_agent,
                "sec-ch-ua": browser_profile.SEC_CH_UA,
                "sec-ch-ua-mobile": browser_profile.SEC_CH_UA_MOBILE,
                "sec-ch-ua-platform": browser_profile.SEC_CH_UA_PLATFORM,
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
                "referer": f"{auth_base}/email-verification",
                "oai-device-id": device_id,
            }
            
            # 添加 sentinel token
            try:
                from utils.sentinel import build_sentinel_token
                sentinel_val, oai_sc_val = build_sentinel_token(session, device_id, "password_verify")
                login_headers["openai-sentinel-token"] = sentinel_val
                if oai_sc_val:
                    session.cookies.set("oai-sc", oai_sc_val, domain=".openai.com")
            except Exception:
                pass
            
            login_started_at = datetime.now(timezone.utc)
            login_via = "password" if password else "email_code"
            if password:
                login_resp = session.post(
                    f"{auth_base}/api/accounts/password/verify",
                    headers=login_headers,
                    json={"password": password},
                    timeout=30,
                )
            else:
                login_resp = self._start_passwordless_login(session, email, device_id, login_headers)
                if login_resp.status_code == 200:
                    try:
                        page = (login_resp.json() or {}).get("page") or {}
                    except Exception:
                        page = {}
                    payload = page.get("payload") if isinstance(page.get("payload"), dict) else {}
                    if payload.get("email_verification_mode") == "passwordless_signup":
                        return {"ok": False, "error": "account_not_registered", "detail": {"page": page.get("type")}}
                    if str(page.get("type") or "") == "login_password":
                        # Open the password page like a browser before asking for a one-time code.
                        try:
                            session.get(
                                f"{auth_base}/log-in/password",
                                headers={**login_headers, "accept": "text/html,application/xhtml+xml,*/*;q=0.8", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document", "referer": f"{auth_base}/log-in"},
                                timeout=30,
                            )
                        except Exception:
                            pass
                        login_started_at = datetime.now(timezone.utc)
                        otp_headers = {k: v for k, v in login_headers.items() if k != "openai-sentinel-token"}
                        login_resp = session.post(
                            f"{auth_base}/api/accounts/passwordless/send-otp",
                            headers={**otp_headers, "referer": f"{auth_base}/log-in/password"},
                            timeout=30,
                        )
                        if login_resp.status_code != 200:
                            # An email with no OpenAI account gets the password page, then 409 invalid_state here.
                            if login_resp.status_code == 409:
                                return {"ok": False, "error": "account_not_registered", "detail": {"send_otp_status": 409}}
                            return {"ok": False, "error": "password_required", "detail": {"send_otp_status": login_resp.status_code, "text": login_resp.text[:300]}}
            
            login_data = {}
            try:
                login_data = login_resp.json() if login_resp.text else {}
            except Exception:
                pass
            if not password and login_resp.status_code == 200 and not (login_data.get("page") or {}).get("type"):
                login_data = {
                    "continue_url": login_data.get("continue_url") or f"{auth_base}/email-verification",
                    "page": {"type": "email_otp_verification"},
                }

            if login_resp.status_code != 200:
                error_code = login_data.get("error", {}).get("code", "")
                error_msg = login_data.get("error", {}).get("message", "")
                if error_code == "unsupported_country_region_territory":
                    return {"ok": False, "error": "unsupported_country_region_territory", "detail": login_data}
                elif error_code == "invalid_state":
                    return {"ok": False, "error": "invalid_state", "detail": login_data}
                elif error_code == "password_reset_required" and password:
                    # The account has no password (created by email code); log in with a code instead.
                    return {"ok": False, "error": "password_not_set", "detail": login_data}
                elif "Invalid credentials" in error_msg or "wrong password" in error_msg.lower():
                    return {"ok": False, "error": "invalid_password", "detail": login_data}
                elif error_code == "invalid_auth_step" and password:
                    # Seen for an email with no account that was still shown the password page.
                    return {"ok": False, "error": "password_step_rejected", "detail": login_data}
                return {"ok": False, "error": f"password_verify_failed_{login_resp.status_code}", "detail": login_data}
            
            # 获取 authorization code
            continue_url = str(login_data.get("continue_url") or "").strip()
            auth_code = ""
            if continue_url:
                from urllib.parse import parse_qs, urlparse
                parsed_params = parse_qs(urlparse(continue_url).query)
                auth_code = str((parsed_params.get("code") or [""])[0]).strip()
            
            # ─── 处理邮箱 OTP 验证 ──────────────────────────
            if not auth_code:
                page_type = ""
                page_info = login_data.get("page")
                if isinstance(page_info, dict):
                    page_type = str(page_info.get("type") or "")
                
                if page_type == "external_url" and "accounts.google.com" in continue_url:
                    return {"ok": False, "error": "google_sign_in_account", "detail": {"page": page_type}}
                if page_type == "push_auth_verification":
                    from services.login_otp import complete_push_auth
                    from services.mailbox.service import mailbox_service
                    from utils.sentinel import build_sentinel_token

                    def mfa_sentinel() -> dict:
                        token, oai_sc = build_sentinel_token(session, device_id, "verify_mfa")
                        if oai_sc:
                            session.cookies.set("oai-sc", oai_sc, domain=".openai.com")
                        return {"openai-sentinel-token": token}

                    push_result = complete_push_auth(
                        session, email, login_data, login_headers, mailbox_service, push_wait_seconds, mfa_sentinel
                    )
                    if not push_result.get("ok"):
                        return push_result
                    auth_code = str(push_result.get("code") or "")
                    login_via = str(push_result.get("via") or "")
                elif page_type == "email_otp_verification":
                    from services.login_otp import complete_email_otp
                    from services.mailbox.service import mailbox_service

                    otp_result = complete_email_otp(
                        session, email, login_data, login_headers, login_started_at, mailbox_service
                    )
                    if not otp_result.get("ok"):
                        return otp_result
                    auth_code = str(otp_result.get("code") or "")
                    login_via = "email_code"
                elif continue_url:
                    from services.login_otp import follow_to_auth_code
                    from services.login_profile import complete_about_you, is_about_you_url

                    auth_code, last_url = follow_to_auth_code(session, continue_url, login_headers)
                    if not auth_code and is_about_you_url(last_url):
                        profile_result = complete_about_you(session, login_headers)
                        if not profile_result.get("ok"):
                            return profile_result
                        auth_code, last_url = follow_to_auth_code(session, profile_result["continue_url"], login_headers)
                    if not auth_code:
                        return {"ok": False, "error": "no_auth_code", "detail": {**login_data, "last_url": last_url[:300]}}
                else:
                    return {"ok": False, "error": "no_auth_code", "detail": login_data}
            
            # ④ 用 code 换 token (使用 Platform Client + code_verifier)
            platform_base = "https://platform.openai.com"
            token_resp = session.post(
                f"{auth_base}/api/accounts/oauth/token",
                headers={
                    "accept": "*/*",
                    "accept-language": "zh-CN,zh;q=0.9",
                    "auth0-client": platform_auth0_client,
                    "cache-control": "no-cache",
                    "content-type": "application/json",
                    "origin": platform_base,
                    "pragma": "no-cache",
                    "priority": "u=1, i",
                    "referer": f"{platform_base}/",
                    "sec-ch-ua": browser_profile.SEC_CH_UA,
                    "sec-ch-ua-mobile": browser_profile.SEC_CH_UA_MOBILE,
                    "sec-ch-ua-platform": browser_profile.SEC_CH_UA_PLATFORM,
                    "sec-fetch-dest": "empty",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-site": "same-site",
                    "user-agent": user_agent,
                },
                json={
                    "client_id": platform_oauth_client_id,
                    "code_verifier": code_verifier,
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": platform_oauth_redirect_uri,
                },
                verify=False,
                timeout=60,
            )
            
            token_data = {}
            try:
                token_data = token_resp.json() if token_resp.text else {}
            except Exception:
                pass
            
            if token_resp.status_code != 200 or not token_data.get("access_token"):
                return {"ok": False, "error": "token_exchange_failed", "detail": token_data}
            
            access_token = str(token_data.get("access_token") or "").strip()
            refresh_token = str(token_data.get("refresh_token") or "").strip()
            id_token = str(token_data.get("id_token") or "").strip()
            
            # ⑤ 用 access_token 获取用户信息
            user_info = {}
            try:
                me_resp = session.get(
                    "https://chatgpt.com/backend-api/me",
                    headers={
                        "accept": "application/json",
                        "authorization": f"Bearer {access_token}",
                        "user-agent": user_agent,
                    },
                    timeout=30,
                )
                if me_resp.status_code == 200:
                    user_info = me_resp.json() if me_resp.text else {}
            except Exception:
                pass
            
            # 解析 JWT payload
            jwt_payload = self._decode_jwt_payload(access_token)
            
            email_from_jwt = str(jwt_payload.get("https://api.openai.com/profile", {}).get("email") or "").strip()
            account_id_from_jwt = str(
                jwt_payload.get("https://api.openai.com/auth", {}).get("chatgpt_account_id") or ""
            ).strip()
            
            account_info = user_info.get("account") if isinstance(user_info.get("account"), dict) else {}
            result = {
                "ok": True,
                "email": email_from_jwt or email,
                "account_id": account_id_from_jwt or account_info.get("account_id", ""),
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expires_at": jwt_payload.get("exp"),
                "source_type": "password",
                "login_via": login_via,
            }
            
            return result
        
        finally:
            session.close()

    def list_expiring_access_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for account in self._accounts.values()
                if str(account.get("refresh_token") or "").strip()
                and not self._is_dead_after_renewal(account)
                and (token := str(account.get("access_token") or "").strip())
                and self._token_needs_refresh(token)
            ]

    def list_refresh_token_keepalive_tokens(self) -> list[str]:
        now = datetime.now(timezone.utc)
        due_items: list[tuple[datetime, str]] = []
        with self._lock:
            for account in self._accounts.values():
                due_at = self._refresh_token_keepalive_due_at(account, now)
                token = str(account.get("access_token") or "").strip()
                if due_at is not None and token:
                    due_items.append((due_at, token))
        due_items.sort(key=lambda item: item[0])
        return [token for _, token in due_items[: self._REFRESH_TOKEN_KEEPALIVE_BATCH_SIZE]]

    def keepalive_refresh_tokens(self, access_tokens: list[str]) -> dict[str, Any]:
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            return {"refreshed": 0, "errors": [], "items": self.list_accounts()}

        refreshed = 0
        errors = []
        for access_token in access_tokens:
            before = self.resolve_access_token(access_token)
            after = self.refresh_access_token(before, force=True, event="refresh_token_keepalive")
            account = self.get_account(after)
            if account and str(account.get("last_token_refresh_error") or "").strip():
                errors.append({
                    "token": anonymize_token(before),
                    "error": str(account.get("last_token_refresh_error") or "refresh token failed"),
                })
                continue
            if account:
                refreshed += 1

        return {
            "refreshed": refreshed,
            "errors": errors,
            "items": self.list_accounts(),
            "relogined": 0,
        }

    def list_tokens(self) -> list[str]:
        with self._lock:
            return list(self._accounts)

    def _resolve_excluded_tokens_locked(self, tokens: set[str] | None) -> set[str]:
        """The given tokens plus their current tokens, so an account renewed since it was
        tried still counts as tried."""
        excluded = set(tokens or set())
        return excluded | {self._resolve_access_token_locked(token) for token in excluded if token}

    def _list_ready_candidate_tokens(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        excluded = self._resolve_excluded_tokens_locked(excluded_tokens)
        return [
            token
            for item in self._accounts.values()
            if self._is_image_account_available(item)
               and self._account_matches_plan_type(item, plan_type)
               and self._account_matches_any_plan_type(item, plan_types)
               and self._account_matches_source_type(item, source_type)
               and (token := item.get("access_token") or "")
               and token not in excluded
        ]

    def _acquire_next_candidate_token(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            deadline: float | None = None,
            avoid_tokens: set[str] | None = None,
    ) -> str:
        """Take an image slot on the least busy eligible account.

        Order: fewest images in flight first (an account only gets a 2nd job when every
        eligible account already has one), then accounts not in avoid_tokens (the ones a
        retry just failed on), then the one picked longest ago (round-robin among ties).
        image_account_concurrency stays the hard cap per account. When every eligible
        account is at the cap, waits until `deadline` (time.monotonic()) and then raises
        ImageAccountsBusyError.
        """
        avoid = set(avoid_tokens or set())
        max_concurrency = max(1, int(config.image_account_concurrency or 1))
        with self._image_slot_condition:
            avoid = self._resolve_excluded_tokens_locked(avoid)
            while True:
                ready = self._list_ready_candidate_tokens(excluded_tokens, plan_type, source_type, plan_types)
                if not ready:
                    raise RuntimeError(
                        f"no available {plan_type or source_type or ''} image quota".replace("  ", " ").strip()
                        if plan_type or source_type else "no available image quota"
                    )
                free = [token for token in ready if int(self._image_inflight.get(token, 0)) < max_concurrency]
                if free:
                    access_token = min(
                        free,
                        key=lambda token: (
                            int(self._image_inflight.get(token, 0)),
                            token in avoid,
                            self._image_last_pick.get(token, -1),
                        ),
                    )
                    self._image_pick_seq += 1
                    self._image_last_pick[access_token] = self._image_pick_seq
                    self._image_inflight[access_token] = int(self._image_inflight.get(access_token, 0)) + 1
                    return access_token
                wait_for = 1.0
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ImageAccountsBusyError(
                            f"all image accounts are busy: each of the {len(ready)} available accounts already has "
                            f"{max_concurrency} images in progress; please retry shortly"
                        )
                    wait_for = min(wait_for, remaining)
                self._image_slot_condition.wait(timeout=wait_for)

    def release_image_slot(self, access_token: str) -> None:
        if not access_token:
            return
        with self._image_slot_condition:
            access_token = self._resolve_access_token_locked(access_token)
            current_inflight = int(self._image_inflight.get(access_token, 0))
            if current_inflight <= 1:
                self._image_inflight.pop(access_token, None)
            else:
                self._image_inflight[access_token] = current_inflight - 1
            self._image_slot_condition.notify_all()

    def get_available_access_token(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            avoid_tokens: set[str] | None = None,
    ) -> str:
        """从候选池中获取一个可用的图片生图 token。

        基于本地缓存做初筛，然后通过 fetch_remote_info 做远程验证（token 有效性、配额等）。
        限制最大尝试次数防止 token rotation 导致无限循环。
        所有账号都满载时最多等 image_account_wait_timeout_secs 秒，之后抛 ImageAccountsBusyError。
        """
        max_attempts = 20  # 防止无限循环
        attempted_tokens: set[str] = set()
        deadline = time.monotonic() + float(config.image_account_wait_timeout_secs)
        for _attempt in range(max_attempts):
            access_token = self._acquire_next_candidate_token(
                excluded_tokens=attempted_tokens,
                plan_type=plan_type,
                source_type=source_type,
                plan_types=plan_types,
                deadline=deadline,
                avoid_tokens=avoid_tokens,
            )
            attempted_tokens.add(access_token)
            try:
                account = self.fetch_remote_info(access_token, "get_available_access_token")
            except Exception:
                self.release_image_slot(access_token)
                continue
            # fetch_remote_info 内部可能因 token rotation 导致 access_token 变化，
            # 把新 token 也加入排除列表，防止重复尝试
            resolved = str((account or {}).get("access_token") or "")
            if resolved and resolved != access_token:
                attempted_tokens.add(resolved)
            if (
                    self._is_image_account_available(account or {})
                    and self._account_matches_plan_type(account or {}, plan_type)
                    and self._account_matches_any_plan_type(account or {}, plan_types)
                    and self._account_matches_source_type(account or {}, source_type)
            ):
                return str((account or {}).get("access_token") or access_token)
            self.release_image_slot(access_token)
        raise RuntimeError(
            f"no available {plan_type or source_type or ''} image quota (tried {len(attempted_tokens)} tokens)".replace("  ", " ").strip()
            if plan_type or source_type else f"no available image quota (tried {len(attempted_tokens)} tokens)"
        )

    def get_text_access_token(
            self,
            excluded_tokens: set[str] | None = None,
            model: str = "auto",
            internal: bool = False,
    ) -> str:
        """Pick an account for a text request under the model rules.

        The eligible account picked longest ago goes next (never-picked accounts first);
        excluded_tokens are the accounts this request already tried.
        internal=True is for built-in features (search, tests): the model's exposed switch
        does not apply, and a model no account type lists runs on any account.
        Raises ModelUnavailableError when the model is hidden or no allowed account can run it.
        """
        requested_model = str(model or "auto").strip() or "auto"
        from services.model_service import ModelUnavailableError, model_catalog_service

        route = model_catalog_service.resolve_route(requested_model, internal=internal)
        with self._lock:
            excluded = self._resolve_excluded_tokens_locked(excluded_tokens)
            candidates = [
                token
                for account in self._accounts.values()
                if account.get("status") not in {"禁用", "异常"}
                   and (
                       route.any_account
                       or self._normalize_account_type(account.get("type")) in route.account_types
                   )
                   and (token := account.get("access_token") or "")
                   and token not in excluded
            ]
            if not candidates:
                if route.any_account or route.allow_anonymous:
                    return ""
                raise ModelUnavailableError(
                    f"模型 {requested_model} 现在没有账号能跑：允许接它的账号类型里没有可用账号",
                    status_code=403,
                    code="model_no_account",
                )
            access_token = min(candidates, key=lambda token: self._text_last_pick.get(token, 0))
            self._text_pick_seq += 1
            self._text_last_pick[access_token] = self._text_pick_seq
        return self.refresh_access_token(access_token, event="get_text_access_token") or access_token

    def mark_text_used(self, access_token: str) -> None:
        if not access_token:
            return
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return
            next_item = dict(current)
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            account = self._normalize_account(next_item)
            if account is None:
                return
            self._accounts[access_token] = account
            self._save_accounts()

    def remove_invalid_token(self, access_token: str, event: str, quiet: bool = False) -> bool:
        if not config.auto_remove_invalid_accounts:
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
            return False
        removed = bool(self.delete_accounts([access_token])["removed"])
        if removed:
            log_service.add(LOG_TYPE_ACCOUNT, "自动移除异常账号",
                            {"source": event, "token": anonymize_token(access_token)})
        elif access_token:
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
        return removed

    def get_account(self, access_token: str) -> dict | None:
        if not access_token:
            return None
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(access_token)
            return dict(account) if account else None

    def list_accounts(self) -> list[dict]:
        """返回所有账号的副本，并为每个账号附加当前图片在途数 image_inflight。

        image_inflight 为内存态并发计数(账号正在生成、尚未结束的图片数)。号池空闲时
        若某账号该值持续 > 0，说明其并发槽位泄漏、已被静默排除出调度，可借此在 UI 上诊断。
        """
        with self._lock:
            result = []
            for item in self._accounts.values():
                account = dict(item)
                token = account.get("access_token") or ""
                account["image_inflight"] = int(self._image_inflight.get(token, 0))
                account["has_auto_renewal"] = bool(
                    account.get("session_token")
                    or account.get("sessionToken")
                    or account.get("refresh_token")
                )
                result.append(account)
            return result

    def list_limited_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for item in self._accounts.values()
                if item.get("status") == "限流"
                   and (token := item.get("access_token") or "")
            ]

    def list_normal_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for item in self._accounts.values()
                if item.get("status") == "正常"
                   and (token := item.get("access_token") or "")
            ]

    @staticmethod
    def _account_payload_token(item: dict) -> str:
        return str(item.get("access_token") or item.get("accessToken") or "").strip()

    @staticmethod
    def _account_payload_user_id(item: dict) -> str:
        return str(item.get("user_id") or item.get("userId") or "").strip()

    @staticmethod
    def _prepare_account_payload(item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        access_token = AccountService._account_payload_token(item)
        if not access_token:
            return None
        payload = dict(item)
        payload.pop("accessToken", None)
        payload["access_token"] = access_token
        user_id = AccountService._account_payload_user_id(payload)
        payload.pop("userId", None)
        if user_id:
            payload["user_id"] = user_id
        else:
            payload.pop("user_id", None)
        # 只有 Session JSON 导入会携带这个一次性标记；它不会写入账号文件。
        merge_by_user_id = bool(payload.pop("merge_by_user_id", False))
        if merge_by_user_id and user_id:
            payload["_merge_by_user_id"] = True
        # CPA/Codex 导出文件里的 `type=codex` 是导出格式，不是号池套餐类型。
        if str(payload.get("type") or "").strip().lower() == "codex":
            payload["export_type"] = "codex"
            payload["source_type"] = "codex"
            payload.pop("type", None)
        if str(payload.get("export_type") or "").strip().lower() == "codex":
            payload["source_type"] = "codex"
        if payload.get("plan_type") and not payload.get("type"):
            payload["type"] = str(payload.get("plan_type") or "").strip()
        return payload

    def add_account_items(self, items: list[dict]) -> dict:
        payloads = [
            payload
            for item in items
            if (payload := self._prepare_account_payload(item)) is not None
        ]
        return self._add_account_payloads(payloads)

    def add_accounts(self, tokens: list[str], source_type: str = "web") -> dict:
        tokens = list(dict.fromkeys(token for token in tokens if token))
        if not tokens:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}
        return self._add_account_payloads([
            {"access_token": token, "source_type": self._normalize_source_type(source_type)}
            for token in tokens
        ])

    def _add_account_payloads(self, payloads: list[dict]) -> dict:
        deduped: dict[str, dict] = {}
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            access_token = self._account_payload_token(payload)
            if not access_token:
                continue
            current = deduped.get(access_token, {})
            deduped[access_token] = {**current, **payload, "access_token": access_token}

        if not deduped:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}

        with self._image_slot_condition:
            added = 0
            skipped = 0
            merged = 0
            for access_token, payload in deduped.items():
                incoming = dict(payload)
                merge_by_user_id = bool(incoming.pop("_merge_by_user_id", False))
                user_id = self._account_payload_user_id(incoming)
                same_user_tokens = [
                    token
                    for token, account in self._accounts.items()
                    if (
                        merge_by_user_id
                        and user_id
                        and token != access_token
                        and self._account_payload_user_id(account) == user_id
                    )
                ]
                current = self._accounts.get(access_token)
                if same_user_tokens:
                    # 新 Session JSON 的 access_token 可能已轮换。以最早的旧记录为
                    # 状态基底，将新凭据写入新 Token，避免同一 ChatGPT 身份留下两行。
                    existing_current = current
                    current = dict(self._accounts[same_user_tokens[0]])
                    if existing_current:
                        # 同一新 Token 已存在时，保留它已获得的 OAuth 续期后备凭据；
                        # 随后的 incoming session_token 仍会以刚导入的值为准。
                        for key in (
                            "refresh_token",
                            "id_token",
                            "access_token_expires_at",
                            "auth_session_expires_at",
                        ):
                            if existing_current.get(key):
                                current[key] = existing_current[key]
                    for old_token in same_user_tokens:
                        self._accounts.pop(old_token, None)
                        self._token_aliases[old_token] = access_token
                        old_inflight = int(self._image_inflight.pop(old_token, 0))
                        if old_inflight:
                            self._image_inflight[access_token] = (
                                int(self._image_inflight.get(access_token, 0)) + old_inflight
                            )
                        self._move_pick_records_locked(old_token, access_token)
                    skipped += 1
                    merged += len(same_user_tokens)
                elif current is None:
                    added += 1
                    self._cumulative_total += 1
                    self._save_cumulative_total()
                    current = {"created_at": self._now()}
                else:
                    skipped += 1
                if not incoming.get("created_at"):
                    incoming.pop("created_at", None)
                account = self._normalize_account(
                    {
                        **current,
                        **incoming,
                        "access_token": access_token,
                        "type": str(incoming.get("type") or current.get("type") or "free"),
                    }
                )
                if account is not None:
                    self._accounts[access_token] = account
            self._save_accounts()
            self._image_slot_condition.notify_all()
            items = [dict(item) for item in self._accounts.values()]
            log_service.add(
                LOG_TYPE_ACCOUNT,
                f"新增 {added} 个账号，跳过 {skipped} 个，合并 {merged} 个同账号旧记录",
                {"added": added, "skipped": skipped, "merged": merged},
            )
        return {"added": added, "skipped": skipped, "merged": merged, "items": items}

    def delete_accounts(self, tokens: list[str]) -> dict:
        target_set = set(token for token in tokens if token)
        if not target_set:
            return {"removed": 0, "items": self.list_accounts()}
        with self._lock:
            target_set = {self._resolve_access_token_locked(token) for token in target_set if token}
            removed = sum(self._accounts.pop(token, None) is not None for token in target_set)
            for token in target_set:
                self._image_inflight.pop(token, None)
                self._image_last_pick.pop(token, None)
                self._text_last_pick.pop(token, None)
            self._token_aliases = {
                old: new
                for old, new in self._token_aliases.items()
                if old not in target_set and new not in target_set
            }
            if removed:
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, f"删除 {removed} 个账号", {"removed": removed})
            items = [dict(item) for item in self._accounts.values()]
        return {"removed": removed, "items": items}

    def update_account(self, access_token: str, updates: dict, quiet: bool = False) -> dict | None:
        if not access_token:
            return None
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return None
            account = self._normalize_account({**current, **updates, "access_token": access_token})
            if account is None:
                return None
            self._drop_image_cooldown_unless_limited(account)
            if account.get("status") == "限流" and config.auto_remove_rate_limited_accounts:
                self._accounts.pop(access_token, None)
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, "自动移除限流账号", {"token": anonymize_token(access_token)})
                return None
            self._accounts[access_token] = account
            self._save_accounts()
            if not quiet:
                log_service.add(LOG_TYPE_ACCOUNT, "更新账号",
                                {"token": anonymize_token(access_token), "status": account.get("status")})
            return dict(account)
        return None

    def _record_refresh_success(self, access_token: str) -> None:
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return
            next_item = dict(current)
            next_item["invalid_count"] = 0
            next_item["last_invalid_at"] = None
            next_item["last_refresh_error"] = None
            next_item["last_refresh_error_at"] = None
            next_item["invalid_after_renewal_count"] = 0
            next_item["invalid_after_renewal_since"] = None
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[access_token] = account

    def _should_defer_invalid_token(self, account: dict | None, now: datetime) -> bool:
        if not isinstance(account, dict):
            return False
        created_at = self._parse_time(account.get("created_at"))
        if created_at is not None and (now - created_at).total_seconds() < self._NEW_ACCOUNT_INVALID_GRACE_SECONDS:
            return True
        last_invalid_at = self._parse_time(account.get("last_invalid_at"))
        invalid_count = int(account.get("invalid_count") or 0)
        if invalid_count <= 1:
            return True
        if last_invalid_at is not None and (now - last_invalid_at).total_seconds() < self._INVALID_CONFIRM_SECONDS:
            return True
        return False

    def _record_invalid_token_seen(
        self,
        access_token: str,
        event: str,
        error: str,
        defer_invalid_removal: bool = True,
        after_renewal: bool = False,
    ) -> bool:
        """Note a token ChatGPT rejected. Returns True when the account should be marked 异常 now.

        after_renewal=True means a renewal had just succeeded and ChatGPT rejected the token
        it handed back. invalid_after_renewal_checks such checks in a row (spread over at
        least _INVALID_CONFIRM_SECONDS) end the deferral, since renewing again would only
        hand back the same dead token.
        """
        now = datetime.now(timezone.utc)
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return True
            should_defer = defer_invalid_removal and self._should_defer_invalid_token(current, now)
            next_item = dict(current)
            next_item["invalid_count"] = int(next_item.get("invalid_count") or 0) + 1
            next_item["last_invalid_at"] = now.isoformat()
            next_item["last_refresh_error"] = str(error or "invalid access token")
            next_item["last_refresh_error_at"] = now.isoformat()
            dead_after_renewal = False
            if after_renewal:
                streak = int(current.get("invalid_after_renewal_count") or 0) + 1
                since = self._parse_time(current.get("invalid_after_renewal_since")) or now
                next_item["invalid_after_renewal_count"] = streak
                next_item["invalid_after_renewal_since"] = since.isoformat()
                dead_after_renewal = self._invalid_after_renewal_confirmed(current, streak, since, now)
                if dead_after_renewal:
                    should_defer = False
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[access_token] = account
                self._save_accounts()
            if should_defer:
                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "暂缓标记异常账号",
                    {"source": event, "token": anonymize_token(access_token), "error": str(error or "")},
                )
                return False
            if dead_after_renewal:
                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "续期后 token 仍被拒绝，标记异常账号",
                    {
                        "source": event,
                        "token": anonymize_token(access_token),
                        "error": str(error or ""),
                        "checks": int(next_item["invalid_after_renewal_count"]),
                    },
                )
        return True

    def _invalid_after_renewal_confirmed(self, account: dict, streak: int, since: datetime, now: datetime) -> bool:
        if streak < config.invalid_after_renewal_checks:
            return False
        if (now - since).total_seconds() < self._INVALID_CONFIRM_SECONDS:
            return False
        created_at = self._parse_time(account.get("created_at"))
        return created_at is None or (now - created_at).total_seconds() >= self._NEW_ACCOUNT_INVALID_GRACE_SECONDS

    @staticmethod
    def _is_dead_after_renewal(account: dict) -> bool:
        """异常 because renewals kept handing back a rejected token: renewing it again is pointless."""
        return (
            account.get("status") == "异常"
            and int(account.get("invalid_after_renewal_count") or 0) >= config.invalid_after_renewal_checks
        )

    def mark_image_result(self, access_token: str, success: bool) -> dict | None:
        if not access_token:
            return None
        self.release_image_slot(access_token)
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return None
            next_item = dict(current)
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if success:
                next_item["success"] = int(next_item.get("success") or 0) + 1
                next_item["quota"] = max(0, int(next_item.get("quota") or 0) - 1)
                if next_item["quota"] == 0:
                    next_item["status"] = "限流"
                    next_item["restore_at"] = next_item.get("restore_at") or None
                elif next_item.get("status") == "限流":
                    next_item["status"] = "正常"
            else:
                next_item["fail"] = int(next_item.get("fail") or 0) + 1
            account = self._normalize_account(next_item)
            if account is None:
                return None
            self._drop_image_cooldown_unless_limited(account)
            if account.get("status") == "限流" and config.auto_remove_rate_limited_accounts:
                self._accounts.pop(access_token, None)
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, "自动移除限流账号", {"token": anonymize_token(access_token)})
                return None
            self._accounts[access_token] = account
            self._save_accounts()
            return dict(account)
        return None

    # Longest an upstream "limit reached" answer may keep an account out of image rotation.
    _IMAGE_COOLDOWN_MAX_SECONDS = 24 * 60 * 60

    def mark_image_rate_limited(
        self,
        access_token: str,
        *,
        reason: str,
        restore_at: datetime | None = None,
        quota_exhausted: bool = False,
    ) -> dict | None:
        """Take an account out of image rotation after ChatGPT said it hit a limit.

        Status becomes 限流 until `restore_at` (the upstream reset time when it gave one,
        otherwise now + image_rate_limit_cooldown_secs; at most 24 h). The account watcher
        keeps it 限流 until then even if the quota check looks fine; afterwards it is
        a candidate again and the live check before use decides.
        """
        if not access_token:
            return None
        now = datetime.now(timezone.utc)
        until = restore_at if restore_at is not None and restore_at > now else (
            now + timedelta(seconds=config.image_rate_limit_cooldown_secs)
        )
        until = min(until, now + timedelta(seconds=self._IMAGE_COOLDOWN_MAX_SECONDS))
        updates: dict[str, Any] = {
            "status": "限流",
            "restore_at": until.isoformat(),
            "image_limited_until": until.isoformat(),
            "image_limited_reason": str(reason or "upstream rate limit")[:200],
        }
        if quota_exhausted:
            updates["quota"] = 0
        account = self.update_account(access_token, updates, quiet=True)
        log_service.add(
            LOG_TYPE_ACCOUNT,
            "生图被上游限流，暂停使用该账号",
            {
                "token": anonymize_token(access_token),
                "until": until.isoformat(),
                "reason": updates["image_limited_reason"],
            },
        )
        return account

    def _hold_image_cooldown(self, access_token: str, result: dict | None) -> dict | None:
        """Keep an image cooldown in force when a quota refresh reports the account as fine."""
        if not isinstance(result, dict) or result.get("status") != "正常":
            return result
        current = self.get_account(access_token) or {}
        until = self._image_cooldown_until(current)
        if current.get("status") != "限流" or until is None or until <= datetime.now(timezone.utc):
            return result
        return {**result, "status": "限流", "restore_at": current.get("image_limited_until")}

    # Phrases the OAuth token endpoint uses when the refresh_token itself is gone.
    _SESSION_ENDED_REFRESH_MARKERS = (
        "session has ended",
        "refresh_token_invalidated",
        "refresh_token_expired",
        "refresh_token_reused",
        "invalid_grant",
    )

    @classmethod
    def _is_session_ended_refresh_error(cls, error: str) -> bool:
        text = str(error or "").lower()
        return "oauth_refresh_http_401" in text and any(marker in text for marker in cls._SESSION_ENDED_REFRESH_MARKERS)

    def _refresh_failed_with_session_ended(self, access_token: str, error_at_before: Any) -> bool:
        """Whether the refresh attempt just made failed because the session ended."""
        account = self.get_account(access_token) or {}
        error_at = account.get("last_token_refresh_error_at")
        if not error_at or error_at == error_at_before:
            return False
        return self._is_session_ended_refresh_error(str(account.get("last_token_refresh_error") or ""))

    @staticmethod
    def _promo_campaign_title(item: dict[str, Any], default_title: str) -> str:
        return str(
            item.get("title")
            or item.get("promotion_type_label")
            or item.get("summary")
            or item.get("id")
            or item.get("key")
            or default_title
        ).strip()

    def _build_piggyback_promo_updates(
        self,
        current_account: dict[str, Any],
        promo_eligibility: dict[str, Any],
    ) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        raw_fresh = promo_eligibility.get("promo_campaigns")
        merged: list[dict[str, Any]] = (
            [dict(c) for c in raw_fresh if isinstance(c, dict)]
            if isinstance(raw_fresh, list)
            else []
        )
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for item in merged:
            cid = str(item.get("id") or "").strip().lower()
            ckey = str(item.get("key") or "").strip().lower()
            if cid:
                seen_ids.add(cid)
            if ckey:
                seen_keys.add(ckey)

        existing_campaigns = current_account.get("promo_campaigns")
        if isinstance(existing_campaigns, list):
            for item in existing_campaigns:
                if not isinstance(item, dict) or item.get("source") != "check_coupon":
                    continue
                expires_at = self._parse_time(item.get("expires_at"))
                if expires_at is not None and expires_at < now_utc:
                    continue
                cid = str(item.get("id") or "").strip().lower()
                ckey = str(item.get("key") or "").strip().lower()
                if (cid and cid in seen_ids) or (ckey and ckey in seen_keys):
                    continue
                if cid:
                    seen_ids.add(cid)
                if ckey:
                    seen_keys.add(ckey)
                merged.append(dict(item))

        plus_item = next((c for c in merged if c.get("category") == "plus"), None)
        plus_eligible = plus_item is not None
        plus_title = self._promo_campaign_title(plus_item, "1-month free trial") if plus_item else ""

        team_item = next((c for c in merged if c.get("category") == "team"), None)
        team_eligible = team_item is not None
        team_title = self._promo_campaign_title(team_item, "Try Business free for 1 month") if team_item else ""
        team_campaign_id = str(team_item.get("id") or "") if team_item else ""

        pro_lite_item = next((c for c in merged if c.get("category") == "pro_lite"), None)
        pro_lite_eligible = pro_lite_item is not None
        pro_lite_title = self._promo_campaign_title(pro_lite_item, "Pro 100 promo") if pro_lite_item else ""
        pro_lite_campaign_id = str(pro_lite_item.get("id") or "") if pro_lite_item else ""

        return {
            "has_plus_promo": plus_eligible,
            "promo_title": plus_title,
            "has_team_promo": team_eligible,
            "team_promo_title": team_title,
            "team_promo_campaign_id": team_campaign_id,
            "has_pro_lite_promo": pro_lite_eligible,
            "pro_lite_promo_title": pro_lite_title,
            "pro_lite_promo_campaign_id": pro_lite_campaign_id,
            "promo_campaigns": merged,
            "promo_checked_at": self._now(),
        }

    def fetch_remote_info(
        self,
        access_token: str,
        event: str = "fetch_remote_info",
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any] | None:
        if not access_token:
            raise ValueError("access_token is required")

        active_token = self.refresh_access_token(access_token, event=f"{event}:preflight") or access_token
        try:
            from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI
            backend = OpenAIBackendAPI(active_token)
            try:
                result = backend.get_user_info()
            finally:
                backend.close()
        except InvalidAccessTokenError as exc:
            before = self.get_account(active_token) or {}
            refresh_error_before = before.get("last_token_refresh_error_at")
            renewed_at_before = before.get("last_token_refresh_at")
            refreshed_token = self.refresh_access_token(active_token, force=True, event=f"{event}:invalid_access_token")
            renewed = bool(
                (renewed_at := (self.get_account(refreshed_token or active_token) or {}).get("last_token_refresh_at"))
                and renewed_at != renewed_at_before
            )
            if refreshed_token and refreshed_token != active_token:
                try:
                    backend = OpenAIBackendAPI(refreshed_token)
                    try:
                        result = backend.get_user_info()
                    finally:
                        backend.close()
                except InvalidAccessTokenError as retry_exc:
                    if self._record_invalid_token_seen(
                        refreshed_token,
                        event,
                        str(retry_exc),
                        defer_invalid_removal=defer_invalid_removal,
                        after_renewal=True,
                    ):
                        self.remove_invalid_token(refreshed_token, event)
                    raise
                active_token = refreshed_token
            else:
                # A rejected access token plus a refresh_token the auth server
                # says is dead (HTTP 401, session ended) is definitive: skip the
                # 3-strike deferral. Other refresh failures stay deferred.
                session_ended = self._refresh_failed_with_session_ended(active_token, refresh_error_before)
                if self._record_invalid_token_seen(
                    active_token,
                    event,
                    str(exc),
                    defer_invalid_removal=defer_invalid_removal and not session_ended,
                    after_renewal=renewed,
                ):
                    self.remove_invalid_token(active_token, event)
                raise
        self._record_refresh_success(active_token)
        updates = dict(result) if isinstance(result, dict) else {}
        promo_eligibility = updates.pop("promo_eligibility", None)
        if isinstance(promo_eligibility, dict):
            current_account = self.get_account(active_token) or {}
            updates.update(self._build_piggyback_promo_updates(current_account, promo_eligibility))
        return self.update_account(active_token, self._hold_image_cooldown(active_token, updates))

    def check_plus_trial_eligibility(
        self,
        access_token: str,
        *,
        coupon_slugs: list[dict[str, Any]] | list[str] | None = None,
    ) -> dict[str, Any]:
        """Check and persist definitive Plus and Team trial eligibility results.

        Upstream failures are allowed to propagate. In that case this method does
        not update eligibility fields, preserving the last confirmed result.
        """
        if not access_token:
            raise ValueError("access_token is required")

        active_token = self.refresh_access_token(
            access_token,
            event="plus_trial_eligibility:preflight",
        ) or access_token
        from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI

        def _fetch(token: str) -> dict[str, Any]:
            backend = OpenAIBackendAPI(token)
            try:
                return backend.get_trial_eligibilities(coupon_slugs=coupon_slugs)
            finally:
                backend.close()

        try:
            result = _fetch(active_token)
        except InvalidAccessTokenError:
            refreshed_token = self.refresh_access_token(
                active_token,
                force=True,
                event="plus_trial_eligibility:invalid_access_token",
            )
            if refreshed_token and refreshed_token != active_token:
                active_token = refreshed_token
                result = _fetch(active_token)
            else:
                raise

        plus_eligible = bool(result.get("eligible"))
        plus_title = str(result.get("title") or "") if plus_eligible else ""
        team_eligible = bool(result.get("team_eligible"))
        team_title = str(result.get("team_title") or "") if team_eligible else ""
        team_campaign_id = str(result.get("team_campaign_id") or "") if team_eligible else ""
        pro_lite_eligible = bool(result.get("pro_lite_eligible"))
        pro_lite_title = str(result.get("pro_lite_title") or "") if pro_lite_eligible else ""
        pro_lite_campaign_id = str(result.get("pro_lite_campaign_id") or "") if pro_lite_eligible else ""
        raw_campaigns = result.get("promo_campaigns")
        promo_campaigns = [dict(c) for c in raw_campaigns if isinstance(c, dict)] if isinstance(raw_campaigns, list) else []
        any_eligible = plus_eligible or team_eligible or pro_lite_eligible or bool(promo_campaigns)
        checked_at = self._now()
        account = self.update_account(
            active_token,
            {
                "has_plus_promo": plus_eligible,
                "promo_title": plus_title,
                "has_team_promo": team_eligible,
                "team_promo_title": team_title,
                "team_promo_campaign_id": team_campaign_id,
                "has_pro_lite_promo": pro_lite_eligible,
                "pro_lite_promo_title": pro_lite_title,
                "pro_lite_promo_campaign_id": pro_lite_campaign_id,
                "promo_campaigns": promo_campaigns,
                "promo_checked_at": checked_at,
            },
            quiet=True,
        )
        if account is None:
            raise ValueError("account not found")

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "检查试用资格",
            {
                "token": anonymize_token(active_token),
                "plus_eligible": plus_eligible,
                "team_eligible": team_eligible,
                "pro_lite_eligible": pro_lite_eligible,
                "promo_keys": [str(c.get("key") or "") for c in promo_campaigns],
            },
        )
        return {
            "access_token": active_token,
            "eligible": any_eligible,
            "plus_eligible": plus_eligible,
            "promo_title": plus_title,
            "team_eligible": team_eligible,
            "team_promo_title": team_title,
            "team_promo_campaign_id": team_campaign_id,
            "pro_lite_eligible": pro_lite_eligible,
            "pro_lite_promo_title": pro_lite_title,
            "pro_lite_promo_campaign_id": pro_lite_campaign_id,
            "promo_campaigns": promo_campaigns,
            "checked_at": checked_at,
        }

    def create_team_trial_checkout(
        self,
        access_token: str,
        *,
        workspace_name: str = "MyTeam",
        seat_quantity: int = 5,
        currency: str = "USD",
    ) -> dict[str, Any]:
        if not access_token:
            raise ValueError("access_token is required")
        account = self.get_account(access_token)
        if account is None:
            raise ValueError("account not found")

        active_token = self.refresh_access_token(
            access_token,
            event="team_trial_checkout:preflight",
        ) or access_token
        current_account = self.get_account(active_token) or account
        promo_campaign_id = str(current_account.get("team_promo_campaign_id") or "").strip() or "team-1-month-free"

        from services.openai_backend_api import OpenAIBackendAPI

        backend = OpenAIBackendAPI(active_token)
        try:
            checkout = backend.create_team_trial_checkout(
                workspace_name=workspace_name,
                seat_quantity=seat_quantity,
                currency=currency,
                promo_campaign_id=promo_campaign_id,
            )
        finally:
            backend.close()

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "生成 Team 试用结账链接",
            {
                "token": anonymize_token(active_token),
                "country": checkout.get("country"),
                "currency": checkout.get("currency"),
                "promo_campaign_id": checkout.get("promo_campaign_id"),
            },
        )
        return {
            "access_token": active_token,
            "url": checkout["url"],
            "checkout_session_id": checkout.get("checkout_session_id") or "",
            "country": checkout.get("country") or "",
            "currency": checkout.get("currency") or "",
            "promo_campaign_id": checkout.get("promo_campaign_id") or promo_campaign_id,
        }

    @staticmethod
    def _chat_test_failure_status(exc: Exception) -> str:
        """区分账号明确不可用与网络/上游暂时无法判断。"""
        from services.openai_backend_api import InvalidAccessTokenError

        if isinstance(exc, InvalidAccessTokenError):
            return "不可用"
        message = str(exc or "").lower()
        if any(marker in message for marker in (
            "token invalid",
            "unauthorized",
            "http 401",
            "http 403",
            "http 429",
        )):
            return "不可用"
        return "测试失败"

    def test_chat_usability(self, access_token: str) -> dict[str, Any]:
        """Send one minimal real conversation and persist only its usability status."""
        if not access_token:
            raise ValueError("access_token is required")

        active_token = self.refresh_access_token(
            access_token,
            event="chat_usability_test:preflight",
        ) or access_token
        from services.openai_backend_api import OpenAIBackendAPI
        from services.protocol.conversation import conversation_events

        backend = OpenAIBackendAPI(active_token)
        conversation_id = ""
        response_text = ""
        status = "测试失败"
        error = ""
        try:
            for event in conversation_events(
                backend,
                messages=[{"role": "user", "content": "Reply with OK only."}],
                model="auto",
            ):
                conversation_id = str(event.get("conversation_id") or conversation_id)
                if event.get("type") == "conversation.delta":
                    response_text = str(event.get("text") or response_text).strip()
            if response_text:
                status = "可用"
            else:
                status = "不可用"
                error = "账号没有返回有效的对话内容"
        except Exception as exc:
            status = self._chat_test_failure_status(exc)
            error = str(exc or "账号对话测试失败")[:200]
        finally:
            if conversation_id:
                try:
                    backend.delete_conversation(conversation_id)
                except Exception:
                    pass
            backend.close()

        checked_at = self._now()
        account = self.update_account(
            active_token,
            {
                "chat_test_status": status,
                "chat_test_checked_at": checked_at,
                "chat_test_error": error,
            },
            quiet=True,
        )
        if account is None:
            raise ValueError("account not found")

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "实时测试账号对话可用性",
            {
                "token": anonymize_token(active_token),
                "status": status,
            },
        )
        return {
            "access_token": active_token,
            "usable": True if status == "可用" else False if status == "不可用" else None,
            "status": status,
            "checked_at": checked_at,
            "error": error or None,
        }

    def test_real_chat(self, access_token: str, model: str | None = None) -> dict[str, Any]:
        """Send a varied real conversation and intentionally keep it visible upstream.

        model defaults to the real-chat test model from the model management settings.
        """
        if not access_token:
            raise ValueError("access_token is required")
        if not str(model or "").strip():
            from services.model_rules import model_rules_store

            model = model_rules_store.feature_model("real_chat_model")
        model = str(model).strip()

        active_token = self.refresh_access_token(
            access_token,
            event="real_chat_test:preflight",
        ) or access_token
        try:
            with self._lock:
                active_token = self._resolve_access_token_locked(active_token)
                account = self._accounts.get(active_token)
                if account is None:
                    raise ValueError("account not found")
                if active_token in self._real_chat_test_active_tokens:
                    raise RuntimeError("该账号正在进行真实对话测试")
                self._real_chat_test_active_tokens.add(active_token)

            recent_prompt_ids = account.get("real_chat_test_prompt_history")
            recent_prompt_ids = recent_prompt_ids if isinstance(recent_prompt_ids, list) else []
            prompt = choose_real_chat_test_prompt(recent_prompt_ids)
            prompt_history = [
                *[str(item).strip() for item in recent_prompt_ids if str(item or "").strip()],
                prompt.id,
            ][-REAL_CHAT_TEST_PROMPT_HISTORY_LIMIT:]

            from services.openai_backend_api import OpenAIBackendAPI
            from services.protocol.conversation import conversation_events

            backend = None
            conversation_id = ""
            response_text = ""
            status = "测试失败"
            error = ""
            try:
                backend = OpenAIBackendAPI(active_token)
                for event in conversation_events(
                    backend,
                    messages=[{"role": "user", "content": prompt.text}],
                    model=model,
                    persist_conversation=True,
                ):
                    conversation_id = str(event.get("conversation_id") or conversation_id)
                    if event.get("type") in {"conversation.delta", "conversation.done"}:
                        response_text = str(event.get("text") or response_text).strip()
                if response_text:
                    status = "可用"
                else:
                    status = "不可用"
                    error = "账号没有返回有效的对话内容"
            except Exception as exc:
                status = self._chat_test_failure_status(exc)
                error = str(exc or "真实对话测试失败")[:200]
            finally:
                # 与快速播放测试不同：真实对话测试不调用 delete_conversation，
                # 并且请求体使用 persist_conversation=True 以保留上游历史记录。
                if backend is not None:
                    backend.close()

            checked_at = self._now()
            updates = {
                "real_chat_test_status": status,
                "real_chat_test_checked_at": checked_at,
                "real_chat_test_error": error,
                "real_chat_test_prompt_id": prompt.id,
                "real_chat_test_prompt": prompt.text,
                "real_chat_test_prompt_history": prompt_history,
            }
            if conversation_id:
                updates["real_chat_test_conversation_id"] = conversation_id

            account = self.update_account(active_token, updates, quiet=True)
            if account is None:
                raise ValueError("account not found")

            log_service.add(
                LOG_TYPE_ACCOUNT,
                "真实对话测试账号可用性",
                {
                    "token": anonymize_token(active_token),
                    "status": status,
                    "prompt_id": prompt.id,
                    "model": model,
                    "conversation_id": conversation_id,
                    "conversation_kept": True,
                },
            )
            return {
                "access_token": active_token,
                "usable": True if status == "可用" else False if status == "不可用" else None,
                "status": status,
                "checked_at": checked_at,
                "error": error or None,
                "model": model,
                "prompt_id": prompt.id,
                "prompt": prompt.text,
                "conversation_id": conversation_id or None,
                "conversation_url": f"https://chatgpt.com/c/{conversation_id}" if conversation_id else None,
            }
        finally:
            with self._lock:
                self._real_chat_test_active_tokens.discard(active_token)

    # ---- 刷新进度追踪 ----

    def init_refresh_progress(self, progress_id: str, total: int) -> None:
        """初始化刷新进度记录。"""
        with self._refresh_progress_lock:
            self._refresh_progress[progress_id] = {
                "total": total,
                "processed": 0,
                "done": False,
                "error": None,
                "status_counts": {"正常": 0, "限流": 0, "异常": 0, "禁用": 0},
                "total_quota": 0,
            }

    def update_refresh_progress(self, progress_id: str, token: str) -> None:
        """刷新单个账号后，更新进度计数。"""
        account = self.get_account(token)
        status = str(account.get("status") or "正常").strip() if account else "正常"
        quota = max(0, int(account.get("quota") or 0)) if account else 0

        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            if progress is None:
                return
            progress["processed"] += 1
            progress["status_counts"][status] = progress["status_counts"].get(status, 0) + 1
            progress["total_quota"] += quota

    def finish_refresh_progress(self, progress_id: str, result: dict | None = None, error: str | None = None) -> None:
        """标记刷新完成。"""
        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            if progress is None:
                return
            progress["done"] = True
            progress["result"] = result
            if error:
                progress["error"] = error

    def get_refresh_progress(self, progress_id: str) -> dict | None:
        """查询刷新进度。"""
        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            return dict(progress) if progress else None

    def clean_refresh_progress(self, progress_id: str) -> None:
        """清理过期进度记录。"""
        with self._refresh_progress_lock:
            self._refresh_progress.pop(progress_id, None)

    # ---- 重新登录进度追踪 ----

    def init_relogin_progress(self, progress_id: str, total: int) -> None:
        """初始化重新登录进度记录。"""
        with self._relogin_progress_lock:
            self._relogin_progress[progress_id] = {
                "total": total,
                "processed": 0,
                "done": False,
                "error": None,
                "results": [],
            }

    def update_relogin_progress(self, progress_id: str, token: str, status: str, error: str | None = None) -> None:
        """更新单个重新登录进度。当所有账号处理完毕时自动标记完成。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            if progress is None:
                return
            progress["processed"] += 1
            progress["results"].append({
                "token": anonymize_token(token),
                "status": status,
                "error": error,
            })
            if progress["processed"] >= progress["total"]:
                progress["done"] = True

    def finish_relogin_progress(self, progress_id: str, result: dict | None = None, error: str | None = None) -> None:
        """标记重新登录完成。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            if progress is None:
                return
            progress["done"] = True
            progress["result"] = result
            if error:
                progress["error"] = error

    def get_relogin_progress(self, progress_id: str) -> dict | None:
        """查询重新登录进度。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            return dict(progress) if progress else None

    def clean_relogin_progress(self, progress_id: str) -> None:
        """清理过期进度记录。"""
        with self._relogin_progress_lock:
            self._relogin_progress.pop(progress_id, None)

    def refresh_accounts(
        self,
        access_tokens: list[str],
        progress_id: str | None = None,
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any]:
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            items = self.list_accounts()
            result = {"refreshed": 0, "errors": [], "items": items, "relogined": 0}
            if progress_id:
                self.finish_refresh_progress(progress_id, result)
            return result

        refreshed = 0
        errors = []
        max_workers = min(10, len(access_tokens))

        if progress_id:
            self.init_refresh_progress(progress_id, len(access_tokens))

        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = {
                executor.submit(self.fetch_remote_info, token, "refresh_accounts", defer_invalid_removal): token
                for token in access_tokens
            }
            for future in as_completed(futures):
                token = futures[future]
                try:
                    account = future.result()
                except (KeyboardInterrupt, SystemExit):
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
                except Exception as exc:
                    error_str = str(exc)
                    # TLS/代理连接错误是网络问题，不计入账号失败
                    from services.protocol.conversation import is_tls_connection_error
                    if not is_tls_connection_error(error_str):
                        errors.append({"token": anonymize_token(token), "error": error_str})
                else:
                    if account is not None:
                        refreshed += 1

                if progress_id:
                    self.update_refresh_progress(progress_id, token)
        except (KeyboardInterrupt, SystemExit):
            if progress_id:
                self.finish_refresh_progress(progress_id, error="cancelled")
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True, cancel_futures=True)

        # 自动重新登录异常账号（仅当配置开启时）
        relogined = 0
        if config.auto_relogin_after_refresh:
            for token in access_tokens:
                account = self.get_account(token)
                if not account:
                    continue
                status = str(account.get("status") or "").strip()
                if status != "异常":
                    continue
                creds = self.relogin_credentials(account)
                if not creds:
                    continue
                email, password = creds
                t = Thread(
                    target=self._password_re_login_thread,
                    args=(token, email, password, "auto_relogin_after_refresh"),
                    daemon=True,
                )
                t.start()
                relogined += 1

        result = {
            "refreshed": refreshed,
            "errors": errors,
            "items": self.list_accounts(),
            "relogined": relogined,
        }

        if progress_id:
            self.finish_refresh_progress(progress_id, result)

        return result

    def find_token_by_email(self, email: str) -> str:
        target = str(email or "").strip().lower()
        if not target:
            return ""
        with self._lock:
            for token, account in self._accounts.items():
                if str(account.get("email") or "").strip().lower() == target:
                    return token
        return ""

    def has_mailbox_route(self, email: str) -> bool:
        try:
            from services.mailbox.service import mailbox_service

            return mailbox_service.resolve(email) is not None
        except Exception:
            return False

    def login_and_add_account(self, email: str, password: str = "", *, prefer_browser: bool = False) -> dict:
        """Log in and add or update the account. Without a password the login uses an email code."""
        email = str(email or "").strip()
        # Passwords are kept exactly as typed: leading or trailing spaces can be part of them.
        password = str(password or "")
        if not password.strip():
            password = ""
        if not email or "@" not in email:
            return {"ok": False, "email": email, "error": "email is required", "attempted": False}
        existing = self.find_token_by_email(email)
        if existing:
            status = str((self.get_account(existing) or {}).get("status") or "")
            if status != "异常":
                # Already in the pool and working: importing it again is a mistake, don't log in twice.
                return {"ok": True, "email": email, "skipped": True, "error": f"已在号池（{status or '正常'}），跳过", "attempted": False}
        if existing and not password:
            password = str((self.get_account(existing) or {}).get("password") or "")
            if not password.strip():
                password = ""
        if not password and not self.has_mailbox_route(email):
            return {"ok": False, "email": email, "error": "no_mailbox_route: 这个域名没有配置收件，收不到验证码", "attempted": False}
        if existing:
            if password:
                self.update_account(existing, {"password": password}, quiet=True)
            self._password_re_login_thread(existing, email, password, "manual_relogin")
            account = self.get_account(self.find_token_by_email(email) or existing) or {}
            ok = account.get("status") == "正常" and not account.get("last_relogin_error")
            return {"ok": ok, "email": email, "updated": True, "error": account.get("last_relogin_error")}
        typed_password = password
        if prefer_browser:
            from services.browser_signup import is_browser_signup_available

            if is_browser_signup_available():
                result: dict = {"ok": False, "error": "account_not_registered"}
            else:
                result = self._login_with_password(email, password, self.push_auth_wait_seconds)
        else:
            result = self._login_with_password(email, password, self.push_auth_wait_seconds)
            # An account created without a password answers a password login like a new email
            # (account_not_registered) or with password_not_set; an email code logs it in. For a
            # really new email the code login stops at the sign-up page before any mail is sent.
            fallback_errors = ("password_not_set", "account_not_registered", "password_step_rejected")
            if password and not result.get("ok") and result.get("error") in fallback_errors and self.has_mailbox_route(email):
                password = ""
                result = self._login_with_password(email, "", self.push_auth_wait_seconds)
        signup: dict = {}
        if result.get("error") == "account_not_registered":
            # Only a new email reaches this: register via real browser (or fallback), then reuse returned tokens if present.
            signup = self._register_if_new(email, typed_password)
            if not signup.get("ok"):
                return {"ok": False, "email": email, "error": signup.get("error"), "detail": signup.get("detail")}
            # OpenAI decides whether sign-up asks for a password; without one a stored password would only fail later.
            password = str(signup.get("password") or typed_password) if signup.get("password_set") else ""
            if signup.get("access_token"):
                result = signup
            else:
                result = self._login_with_password(email, password, self.push_auth_wait_seconds)
        if not result.get("ok"):
            return {"ok": False, "email": email, "error": result.get("error"), "detail": result.get("detail"), "registered": bool(signup.get("created"))}
        token = str(result.get("access_token") or "")
        item_payload = {
            "access_token": token,
            "refresh_token": result.get("refresh_token") or "",
            "id_token": result.get("id_token") or "",
            "email": result.get("email") or email,
            "password": password,
            "source_type": "password",
        }
        if result.get("session_token"):
            item_payload["session_token"] = result["session_token"]
        self.add_account_items([item_payload])
        self.refresh_accounts([token])
        return {"ok": True, "email": email, "added": True, "registered": bool(signup.get("created"))}

    def _register_if_new(self, email: str, password: str) -> dict:
        """Create the ChatGPT account through real browser first, falling back to protocol signup."""
        from services.browser_signup import is_browser_signup_available, register_via_browser
        from services.mailbox.service import mailbox_service
        from services.proxy_service import proxy_settings

        if is_browser_signup_available():
            session_kwargs = proxy_settings.build_session_kwargs(upstream=True)
            proxy_url = str(session_kwargs.get("proxy") or "").strip()
            return register_via_browser(email, password, mailbox_service, proxy_url=proxy_url)

        from curl_cffi import requests

        from services.signup import register_account
        from utils.sentinel import build_sentinel_token

        session = requests.Session(**proxy_settings.build_session_kwargs(
            impersonate=browser_profile.IMPERSONATE, verify=False, upstream=True, headers=browser_profile.base_headers()
        ))
        try:
            return register_account(
                session,
                email,
                password,
                mailbox_service,
                sentinel=lambda device_id, flow: build_sentinel_token(session, device_id, flow, solve_turnstile=True),
                clearance=proxy_settings,
            )
        except Exception as exc:
            return {"ok": False, "error": "signup_failed", "detail": {"reason": str(exc)}}
        finally:
            session.close()

    def re_login_accounts(self, access_tokens: list[str], progress_id: str | None = None) -> dict[str, Any]:
        """对选中账号执行密码重新登录流程。

        仅对包含 email + password 的账号有效。
        登录成功后自动将状态设为"正常"。
        """
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            result = {"relogined": 0, "skipped": 0, "errors": [], "items": self.list_accounts()}
            if progress_id:
                self.finish_relogin_progress(progress_id, result)
            return result

        if progress_id:
            self.init_relogin_progress(progress_id, len(access_tokens))

        relogined = 0
        skipped = 0
        errors = []

        for token in access_tokens:
            account = self.get_account(token)
            if not account:
                errors.append({"token": anonymize_token(token), "error": "账号不存在"})
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "账号不存在")
                continue

            creds = self.relogin_credentials(account)
            if not creds:
                skipped += 1
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "无密码且邮箱没有配置路由")
                continue
            email, password = creds

            # 在新线程中执行密码重新登录
            t = Thread(
                target=self._password_re_login_thread,
                args=(token, email, password, "manual_relogin", progress_id),
                daemon=True,
            )
            t.start()
            relogined += 1

        result = {
            "relogined": relogined,
            "skipped": skipped,
            "errors": errors,
            "items": self.list_accounts(),
        }
        if progress_id:
            # 如果所有账号都已同步处理完毕（没有启动线程），直接标记完成
            if relogined == 0:
                self.finish_relogin_progress(progress_id, result)
            else:
                # 有线程在运行，等线程结束后再完成
                pass
        return result

    def build_export_items(self, access_tokens: list[str] | None = None) -> list[dict[str, str]]:
        target_tokens = set(token for token in (access_tokens or []) if token)
        with self._lock:
            accounts = [
                dict(item)
                for item in self._accounts.values()
                if not target_tokens or str(item.get("access_token") or "") in target_tokens
            ]

        items: list[dict[str, str]] = []
        for account in accounts:
            access_token = str(account.get("access_token") or "").strip()
            refresh_token = str(account.get("refresh_token") or "").strip()
            id_token = str(account.get("id_token") or "").strip()
            if not access_token or not refresh_token or not id_token:
                continue

            access_payload = self._decode_jwt_payload(access_token)
            id_payload = self._decode_jwt_payload(id_token)
            auth_claim = access_payload.get("https://api.openai.com/auth")
            auth_claim = auth_claim if isinstance(auth_claim, dict) else {}
            profile_claim = access_payload.get("https://api.openai.com/profile")
            profile_claim = profile_claim if isinstance(profile_claim, dict) else {}

            email = (
                str(account.get("email") or "").strip()
                or str(profile_claim.get("email") or "").strip()
                or str(id_payload.get("email") or "").strip()
            )
            account_id = (
                str(account.get("account_id") or "").strip()
                or str(auth_claim.get("chatgpt_account_id") or "").strip()
                or str(account.get("user_id") or "").strip()
            )
            item = {
                "type": str(account.get("export_type") or "codex"),
                "email": email,
                "account_id": account_id,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expired": self._timestamp_to_iso(access_payload.get("exp")),
                "last_refresh": self._timestamp_to_iso(access_payload.get("iat")),
            }
            password = str(account.get("password") or "")
            if password.strip():
                item["password"] = password
            items.append(item)
        return items

    def get_stats(self) -> dict:
        with self._lock:
            items = list(self._accounts.values())
        total = len(items)
        active = sum(1 for a in items if a.get("status") == "正常")
        limited = sum(1 for a in items if a.get("status") == "限流")
        abnormal = sum(1 for a in items if a.get("status") == "异常")
        disabled = sum(1 for a in items if a.get("status") == "禁用")
        total_quota = sum(max(0, int(a.get("quota") or 0)) for a in items if a.get("status") == "正常")
        total_success = sum(int(a.get("success") or 0) for a in items)
        total_fail = sum(int(a.get("fail") or 0) for a in items)
        by_type = {}
        for a in items:
            t = a.get("type", "unknown")
            by_type[t] = by_type.get(t, 0) + 1
        return {
            "total": total,
            "cumulative_total": self._cumulative_total,
            "active": active,
            "limited": limited,
            "abnormal": abnormal,
            "disabled": disabled,
            "total_quota": total_quota,
            "total_success": total_success,
            "total_fail": total_fail,
            "by_type": by_type,
        }

    def account_health(self) -> dict:
        stats = self.get_stats()
        return {
            "healthy": stats["active"] > 0,
            "status": "ok" if stats["active"] > 0 else "degraded",
            **stats,
        }


account_service = AccountService(config.get_storage_backend())
