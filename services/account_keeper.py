from __future__ import annotations

import json
import random
import re
import secrets
import string
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

from services.account_service import AccountService, account_service
from services.config import DATA_DIR
from utils.helper import anonymize_token

CN_TZ = timezone(timedelta(hours=8))
CREDENTIAL_LINE = re.compile(r"^([^\s:|]+@[^\s:|]+?)(?:----|[\t|:]|\s+)(.+)$")
EMAIL_ONLY_LINE = re.compile(r"^([^\s:|@]+@[^\s:|@]+\.[^\s:|@-]+)$")
SETTINGS_FILE = DATA_DIR / "keeper.json"
PATROL_DIR = DATA_DIR / "patrol"
TIME_SETTINGS = {"patrol_time", "auto_register_time"}
TEXT_SETTINGS = {"auto_register_domain", "auto_register_prefix"}
REGISTER_FUSE_ERRORS = {"rate_limit_exceeded", "unsupported_country_region_territory", "signup_csrf_failed_403"}
PROMO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
DEFAULT_PROMO_COUPON_SLUGS: list[dict[str, Any]] = [
    {"slug": "plus-1-month-free", "label": "Plus 1个月免费", "enabled": True},
    {"slug": "team-1-month-free", "label": "Team 1个月免费", "enabled": True},
    {"slug": "plus-1-month-50-pct-off", "label": "Plus 1个月半价", "enabled": True},
    {"slug": "plus-2-months-50-pct-off", "label": "Plus 2个月半价", "enabled": True},
    {"slug": "plus-3-months-50-pct-off", "label": "Plus 3个月半价", "enabled": True},
    {"slug": "team_seats_promo", "label": "Team 席位优惠", "enabled": False},
    {"slug": "go-1-month-free", "label": "Go 1个月免费", "enabled": False},
    {"slug": "plus-1-month-free-for-go", "label": "Go 升 Plus 1个月免费", "enabled": False},
]
DEFAULT_SETTINGS = {
    "patrol_enabled": True,
    "patrol_time": "04:30",
    "patrol_check_trials": True,
    "promo_coupon_probe_enabled": True,
    "promo_coupon_slugs": [dict(item) for item in DEFAULT_PROMO_COUPON_SLUGS],
    "auto_relogin_enabled": True,
    "relogin_without_password": True,
    "relogin_cooldown_hours": 6,
    "push_auth_wait_seconds": 120,
    "relogin_max_failures": 3,
    "relogin_delay_min_seconds": 20,
    "relogin_delay_max_seconds": 60,
    "relogin_when_access_token_expires_within_hours": 48,
    "keep_runs": 60,
    "auto_register_enabled": False,
    "auto_register_time": "03:00",
    "auto_register_domain": "",
    "auto_register_prefix": "",
    "auto_register_daily_count": 2,
    "auto_register_interval_minutes": 60,
    "auto_register_max_normal_accounts": 50,
}


def _normalize_promo_coupon_slugs(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            slug = str(item.get("slug") or "").strip()
            label = str(item.get("label") or "").strip() or slug
            enabled = bool(item.get("enabled", True))
        elif isinstance(item, str):
            slug = item.strip()
            label = slug
            enabled = True
        else:
            continue
        if not slug or not PROMO_SLUG_RE.match(slug):
            continue
        key = slug.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append({"slug": slug, "label": label, "enabled": enabled})
    return result


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_hhmm(value: str, default_hour: int = 4, default_minute: int = 30) -> tuple[int, int]:
    try:
        hour, minute = (int(part) for part in str(value).split(":", 1))
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour, minute
    except Exception:
        pass
    return default_hour, default_minute


class AccountKeeper:
    """Daily patrol: refresh every account, re-login the ones that dropped, log the outcome."""

    def __init__(self, accounts: AccountService, settings_file: Path = SETTINGS_FILE, patrol_dir: Path = PATROL_DIR):
        self.accounts = accounts
        self.settings_file = settings_file
        self.patrol_dir = patrol_dir
        self._lock = Lock()
        self._running: dict[str, Any] | None = None
        self._register_running: dict[str, Any] | None = None
        self._register_stop = Event()
        self._wake_scheduler = Event()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._latest_job_id: str | None = None
        self._sleep = Event().wait
        self._register_wait = self._register_stop.wait
        self._apply_policy(self.get_settings())

    def _apply_policy(self, settings: dict[str, Any]) -> None:
        apply = getattr(self.accounts, "apply_relogin_policy", None)
        if apply:
            apply(settings)

    # ── settings ─────────────────────────────────────────────
    def get_settings(self) -> dict[str, Any]:
        try:
            data = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        merged = dict(DEFAULT_SETTINGS)
        merged["promo_coupon_slugs"] = [dict(item) for item in DEFAULT_PROMO_COUPON_SLUGS]
        if isinstance(data, dict):
            for k, v in data.items():
                if k not in DEFAULT_SETTINGS:
                    continue
                if k == "promo_coupon_slugs":
                    if isinstance(v, (list, tuple)):
                        merged[k] = _normalize_promo_coupon_slugs(v)
                else:
                    merged[k] = v
        return merged

    def get_enabled_promo_coupon_slugs(self) -> list[dict[str, Any]]:
        settings = self.get_settings()
        if not settings.get("promo_coupon_probe_enabled", True):
            return []
        return [dict(item) for item in settings.get("promo_coupon_slugs", []) if item.get("enabled")]

    def update_settings(self, incoming: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings()
        for key, default in DEFAULT_SETTINGS.items():
            if key not in incoming:
                continue
            value = incoming[key]
            if isinstance(default, bool):
                current[key] = bool(value)
            elif isinstance(default, int):
                current[key] = max(0, int(value))
            elif key in TIME_SETTINGS:
                dh, dm = _parse_hhmm(str(default))
                hour, minute = _parse_hhmm(str(value), dh, dm)
                current[key] = f"{hour:02d}:{minute:02d}"
            elif key in TEXT_SETTINGS:
                current[key] = str(value or "").strip()
            elif key == "promo_coupon_slugs":
                current[key] = (
                    [dict(item) for item in DEFAULT_PROMO_COUPON_SLUGS]
                    if value is None
                    else _normalize_promo_coupon_slugs(value)
                )
            else:
                current[key] = str(value or "")
        if current["relogin_delay_max_seconds"] < current["relogin_delay_min_seconds"]:
            current["relogin_delay_max_seconds"] = current["relogin_delay_min_seconds"]
        current["push_auth_wait_seconds"] = min(600, current["push_auth_wait_seconds"])
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._apply_policy(current)
        self._wake_scheduler.set()
        return current

    def _next_run_for_time(self, hhmm: str, default_hhmm: str, now: datetime | None = None) -> datetime:
        now = (now or _now()).astimezone(CN_TZ)
        dh, dm = _parse_hhmm(default_hhmm)
        hour, minute = _parse_hhmm(hhmm, dh, dm)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target.astimezone(timezone.utc)

    def next_run_at(self, now: datetime | None = None) -> datetime:
        return self._next_run_for_time(self.get_settings()["patrol_time"], "04:30", now)

    def next_register_run_at(self, now: datetime | None = None) -> datetime:
        return self._next_run_for_time(self.get_settings()["auto_register_time"], "03:00", now)

    # ── one account ──────────────────────────────────────────
    def _needs_relogin_without_rt(self, account: dict, hours: int) -> bool:
        remaining = AccountService._token_expires_in(str(account.get("access_token") or ""))
        return remaining is not None and remaining <= hours * 3600

    def _refresh(self, token: str, account: dict) -> tuple[str, str]:
        """Force a session_token / refresh_token renewal. Returns (new_token, error)."""
        return self.accounts.force_renew(token, "patrol")

    def _relogin(self, token: str, account: dict) -> tuple[str, str]:
        email = str(account.get("email") or "").strip()
        before = self.accounts.get_account(token) or {}
        self.accounts._password_re_login_thread(token, email, str(account.get("password") or ""), "patrol")
        new_token = self.accounts.find_token_by_email(email) or self.accounts.resolve_access_token(token)
        after = self.accounts.get_account(new_token) or {}
        if after.get("last_relogin_error"):
            return new_token, str(after["last_relogin_error"])
        if after.get("status") != "正常" or after.get("access_token") == before.get("access_token"):
            return new_token, "relogin finished without new token"
        return new_token, ""

    def check_account(self, token: str, settings: dict) -> dict[str, Any]:
        account = self.accounts.get_account(token) or {}
        email = str(account.get("email") or "").strip()
        has_password = bool(str(account.get("password") or "").strip())
        has_rt = bool(str(account.get("refresh_token") or "").strip() or str(account.get("session_token") or "").strip())
        entry: dict[str, Any] = {
            "at": _now().isoformat(),
            "email": email,
            "token": anonymize_token(token),
            "status_before": account.get("status"),
            "has_refresh_token": has_rt,
            "has_password": has_password,
            "actions": [],
            "result": "ok",
            "error": "",
        }
        if account.get("status") == "禁用":
            entry["result"] = "skipped"
            entry["error"] = "account disabled"
            return entry

        need_relogin = False
        if has_rt:
            entry["actions"].append("refresh")
            token, error = self._refresh(token, account)
            if error:
                entry["refresh_error"] = error[:300]
                need_relogin = True
            else:
                entry["actions"].append("verify")
                self.accounts.refresh_accounts([token], defer_invalid_removal=True)
                token = self.accounts.resolve_access_token(token)
                if (self.accounts.get_account(token) or {}).get("status") == "异常":
                    entry["refresh_error"] = "renewed token still rejected by ChatGPT"
                    need_relogin = True
        else:
            need_relogin = account.get("status") == "异常" or self._needs_relogin_without_rt(
                account, int(settings["relogin_when_access_token_expires_within_hours"])
            )

        if need_relogin and (self.accounts.get_account(token) or account).get("relogin_paused"):
            last_error = (self.accounts.get_account(token) or account).get("last_relogin_error") or "unknown"
            entry["result"] = "needs_manual"
            entry["error"] = f"auto re-login stopped after: {last_error}; re-login manually"[:300]
            return entry
        if need_relogin:
            creds = self.accounts.relogin_credentials(account) if email else None
            if not creds:
                entry["result"] = "needs_manual"
                reason = "no password and email-code login is off" if not self.accounts.relogin_without_password else "no password and no mailbox route"
                entry["error"] = entry.get("refresh_error") or f"{reason}, cannot re-login"
                return entry
            entry["actions"].append("relogin" if creds[1] else "relogin_email_code")
            token, error = self._relogin(token, self.accounts.get_account(token) or account)
            entry["result"] = "relogin_failed" if error else "relogged_in"
            entry["error"] = error[:300]
        entry["status_after"] = (self.accounts.get_account(token) or {}).get("status")
        if (
            settings.get("patrol_check_trials", True)
            and entry["result"] != "skipped"
            and entry.get("status_after") in {"正常", "限流"}
        ):
            self._run_patrol_trial_check(token, settings, entry)
        return entry

    def _run_patrol_trial_check(self, token: str, settings: dict[str, Any], entry: dict[str, Any]) -> None:
        resolve = getattr(self.accounts, "resolve_access_token", None)
        current_token = resolve(token) if callable(resolve) else token
        if settings.get("promo_coupon_probe_enabled", True):
            enabled_slugs = [
                dict(s)
                for s in (settings.get("promo_coupon_slugs") or [])
                if isinstance(s, dict) and s.get("enabled")
            ]
        else:
            enabled_slugs = []

        if (
            "verify" in entry["actions"]
            and entry.get("result") == "ok"
            and not entry.get("refresh_error")
            and not enabled_slugs
        ):
            acct = self.accounts.get_account(current_token) or {}
            campaigns = acct.get("promo_campaigns") or []
            promo_found = [
                c.get("id") or c.get("key")
                for c in campaigns
                if isinstance(c, dict) and (c.get("id") or c.get("key"))
            ]
            if promo_found:
                entry["promo_found"] = promo_found
            entry["actions"].append("trial_check")
            return

        check_fn = getattr(self.accounts, "check_plus_trial_eligibility", None)
        if not callable(check_fn):
            return
        entry["actions"].append("trial_check")
        try:
            res = check_fn(current_token, coupon_slugs=enabled_slugs)
            campaigns = (res or {}).get("promo_campaigns") or []
            promo_found = [
                c.get("id") or c.get("key")
                for c in campaigns
                if isinstance(c, dict) and (c.get("id") or c.get("key"))
            ]
            if promo_found:
                entry["promo_found"] = promo_found
        except Exception as exc:
            entry["trial_check_error"] = str(exc)[:300]

    # ── patrol run ───────────────────────────────────────────
    def _runs_index(self) -> Path:
        return self.patrol_dir / "runs.json"

    def list_runs(self) -> list[dict[str, Any]]:
        try:
            runs = json.loads(self._runs_index().read_text(encoding="utf-8"))
        except Exception:
            runs = []
        if self._running:
            runs = [dict(self._running), *runs]
        return runs

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        summary = next((run for run in self.list_runs() if run.get("id") == run_id), None)
        if summary is None:
            return None
        path = self.patrol_dir / f"{run_id}.jsonl"
        entries = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    entries.append(json.loads(line))
                except Exception:
                    continue
        return {**summary, "entries": entries}

    def _save_run(self, summary: dict[str, Any]) -> None:
        keep = int(self.get_settings()["keep_runs"]) or 60
        runs = [run for run in self.list_runs() if run.get("id") != summary["id"] and run.get("state") != "running"]
        runs = [summary, *runs]
        for stale in runs[keep:]:
            (self.patrol_dir / f"{stale.get('id')}.jsonl").unlink(missing_ok=True)
        self.patrol_dir.mkdir(parents=True, exist_ok=True)
        self._runs_index().write_text(json.dumps(runs[:keep], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def run_patrol(self, trigger: str = "manual") -> dict[str, Any]:
        with self._lock:
            if self._running:
                return dict(self._running)
            run_id = _now().astimezone(CN_TZ).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
            summary: dict[str, Any] = {
                "id": run_id,
                "trigger": trigger,
                "state": "running",
                "started_at": _now().isoformat(),
                "finished_at": None,
                "total": 0,
                "done": 0,
                "counts": {},
            }
            self._running = summary
        settings = self.get_settings()
        self.patrol_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.patrol_dir / f"{run_id}.jsonl"
        try:
            tokens = self.accounts.list_tokens()
            summary["total"] = len(tokens)
            for token in tokens:
                try:
                    entry = self.check_account(token, settings)
                except Exception as exc:
                    entry = {"at": _now().isoformat(), "token": anonymize_token(token), "result": "error", "error": str(exc)[:300]}
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                counts = summary["counts"]
                counts[entry["result"]] = int(counts.get(entry["result"], 0)) + 1
                summary["done"] += 1
                if "relogin" in entry.get("actions", []):
                    low = int(settings["relogin_delay_min_seconds"])
                    high = int(settings["relogin_delay_max_seconds"])
                    self._sleep(random.uniform(low, max(low, high)))
            summary["state"] = "finished"
        except Exception as exc:
            summary["state"] = "failed"
            summary["error"] = str(exc)[:300]
        finally:
            summary["finished_at"] = _now().isoformat()
            with self._lock:
                self._running = None
                self._save_run(summary)
        return summary

    def start_patrol(self, trigger: str = "manual") -> dict[str, Any]:
        if self._running:
            return dict(self._running)
        Thread(target=self.run_patrol, args=(trigger,), name="account-patrol", daemon=True).start()
        for _ in range(20):
            if self._running:
                return dict(self._running)
            Event().wait(0.05)
        return {"state": "starting"}

    def start_scheduler(self, stop_event: Event) -> Thread:
        def worker() -> None:
            next_patrol = self.next_run_at()
            next_register = self.next_register_run_at()
            while not stop_event.is_set():
                if self._wake_scheduler.is_set():
                    self._wake_scheduler.clear()
                    next_patrol = self.next_run_at()
                    next_register = self.next_register_run_at()
                now = _now()
                if now >= next_patrol:
                    if self.get_settings()["patrol_enabled"]:
                        try:
                            self.run_patrol("schedule")
                        except Exception as exc:
                            print(f"[account-patrol] failed: {exc}")
                    next_patrol = self.next_run_at(_now() + timedelta(seconds=61))
                if now >= next_register:
                    if self.get_settings()["auto_register_enabled"]:
                        try:
                            self.start_register("schedule")
                        except Exception as exc:
                            print(f"[account-register] failed: {exc}")
                    next_register = self.next_register_run_at(_now() + timedelta(seconds=61))
                due = min(next_patrol, next_register)
                wait_secs = min(5.0, max(0.5, (due - _now()).total_seconds()))
                stop_event.wait(wait_secs)

        thread = Thread(target=worker, name="account-patrol-scheduler", daemon=True)
        thread.start()
        return thread

    # ── scheduled / manual batch registration ────────────────
    @staticmethod
    def parse_register_domains(raw: str) -> list[str]:
        domains: list[str] = []
        seen: set[str] = set()
        for part in re.split(r"[\s,;]+", str(raw or "").strip()):
            domain = part.strip().lstrip("@").lower()
            if not domain or "@" in domain or "." not in domain:
                continue
            if domain not in seen:
                seen.add(domain)
                domains.append(domain)
        return domains

    def _generate_register_email(self, domain: str, prefix: str, used: set[str]) -> str:
        clean_prefix = re.sub(r"[^a-z0-9._-]", "", str(prefix or "").strip().lower()).strip("._-")
        alphabet = string.ascii_lowercase + string.digits
        for _ in range(20):
            if clean_prefix:
                local = f"{clean_prefix}_{''.join(secrets.choice(alphabet) for _ in range(6))}"
            else:
                local = secrets.choice(string.ascii_lowercase) + "".join(secrets.choice(alphabet) for _ in range(7))
            candidate = f"{local}@{domain}"
            if candidate not in used and not self.accounts.find_token_by_email(candidate):
                used.add(candidate)
                return candidate
        raise RuntimeError(f"failed to generate unique email for {domain}")

    def _register_runs_index(self) -> Path:
        return self.patrol_dir / "register_runs.json"

    def list_register_runs(self) -> list[dict[str, Any]]:
        try:
            runs = json.loads(self._register_runs_index().read_text(encoding="utf-8"))
        except Exception:
            runs = []
        if self._register_running:
            runs = [dict(self._register_running), *runs]
        for run in runs:
            if "emails" in run or not run.get("id"):
                continue
            path = self.patrol_dir / f"{run['id']}.jsonl"
            emails: list[str] = []
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        item = json.loads(line)
                    except Exception:
                        continue
                    email = str(item.get("email") or "").strip()
                    if email:
                        emails.append(email)
            run["emails"] = emails
        return runs

    def get_register_run(self, run_id: str) -> dict[str, Any] | None:
        summary = next((run for run in self.list_register_runs() if run.get("id") == run_id), None)
        if summary is None:
            return None
        path = self.patrol_dir / f"{run_id}.jsonl"
        entries = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    entries.append(json.loads(line))
                except Exception:
                    continue
        return {**summary, "entries": entries}

    def _save_register_run(self, summary: dict[str, Any]) -> None:
        keep = int(self.get_settings()["keep_runs"]) or 60
        runs = [run for run in self.list_register_runs() if run.get("id") != summary["id"] and run.get("state") != "running"]
        runs = [summary, *runs]
        for stale in runs[keep:]:
            (self.patrol_dir / f"{stale.get('id')}.jsonl").unlink(missing_ok=True)
        self.patrol_dir.mkdir(parents=True, exist_ok=True)
        self._register_runs_index().write_text(json.dumps(runs[:keep], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _count_normal_accounts(self) -> int:
        count = 0
        for token in self.accounts.list_tokens():
            account = self.accounts.get_account(token) or {}
            if account.get("status") == "正常":
                count += 1
        return count

    @staticmethod
    def parse_register_emails(raw: Any) -> list[str]:
        items: list[str] = []
        seen: set[str] = set()
        if isinstance(raw, (list, tuple)):
            lines = [str(item or "") for item in raw]
        else:
            lines = re.split(r"[\r\n,;]+", str(raw or ""))
        for line in lines:
            candidate = line.strip()
            if not candidate or candidate.startswith("#"):
                continue
            match = EMAIL_ONLY_LINE.match(candidate)
            if not match:
                continue
            email = match.group(1)
            key = email.lower()
            if key in seen:
                continue
            seen.add(key)
            items.append(email)
        return items

    def run_register(self, trigger: str = "manual", overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        settings = self.get_settings()
        overrides = overrides or {}
        has_explicit_emails = overrides.get("emails") is not None and (
            bool(overrides.get("emails")) if isinstance(overrides.get("emails"), (list, tuple)) else bool(str(overrides.get("emails") or "").strip())
        )
        explicit_emails = self.parse_register_emails(overrides.get("emails")) if has_explicit_emails else []
        domain_setting = str(overrides["domain"] if overrides.get("domain") is not None else settings.get("auto_register_domain") or "")
        prefix = str(overrides["prefix"] if overrides.get("prefix") is not None else settings.get("auto_register_prefix") or "")
        raw_interval = overrides.get("interval_minutes")
        interval_minutes = max(0, int(raw_interval)) if raw_interval is not None else int(settings.get("auto_register_interval_minutes") or 0)
        raw_count = overrides.get("count")
        daily_count = max(0, int(raw_count)) if raw_count is not None else int(settings.get("auto_register_daily_count") or 0)

        summary_domain = ", ".join(dict.fromkeys(e.rsplit("@", 1)[1].lower() for e in explicit_emails)) if explicit_emails else domain_setting

        with self._lock:
            if self._register_running:
                return dict(self._register_running)
            self._register_stop.clear()
            run_id = "reg-" + _now().astimezone(CN_TZ).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
            summary: dict[str, Any] = {
                "id": run_id,
                "trigger": trigger,
                "state": "running",
                "started_at": _now().isoformat(),
                "finished_at": None,
                "total": 0,
                "done": 0,
                "counts": {},
                "domain": summary_domain,
                "interval_minutes": interval_minutes,
                "emails": [],
                "current_email": None,
                "next_attempt_at": None,
                "skip_reason": "",
                "stopped_reason": "",
                "error": "",
            }
            self._register_running = summary

        self.patrol_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.patrol_dir / f"{run_id}.jsonl"
        try:
            max_normal = int(settings["auto_register_max_normal_accounts"])
            normal_count = self._count_normal_accounts()

            if has_explicit_emails:
                if not explicit_emails:
                    summary["skip_reason"] = "未识别到有效的完整邮箱地址"
                    summary["state"] = "finished"
                    return summary
                if not any(self.accounts.has_mailbox_route(email) for email in explicit_emails):
                    summary["skip_reason"] = f"以下邮箱未配置收件路由：{', '.join(explicit_emails)}"
                    summary["state"] = "finished"
                    return summary
                target_emails = explicit_emails
                if max_normal > 0:
                    remaining = max(0, max_normal - normal_count)
                    if remaining <= 0:
                        summary["skip_reason"] = f"号池正常账号已达上限（{normal_count}/{max_normal}）"
                        summary["state"] = "finished"
                        return summary
                    target_emails = explicit_emails[:remaining]
                emails = target_emails
            else:
                domains = self.parse_register_domains(domain_setting)
                if not domains:
                    summary["skip_reason"] = "未配置注册邮箱域名"
                    summary["state"] = "finished"
                    return summary
                routed_domains = [d for d in domains if self.accounts.has_mailbox_route(f"probe@{d}")]
                if not routed_domains:
                    summary["skip_reason"] = f"以下域名未配置收件路由：{', '.join(domains)}"
                    summary["state"] = "finished"
                    return summary

                if daily_count <= 0:
                    summary["skip_reason"] = "注册数量为 0"
                    summary["state"] = "finished"
                    return summary
                if max_normal > 0:
                    remaining = max(0, max_normal - normal_count)
                    target_count = min(daily_count, remaining)
                    if target_count <= 0:
                        summary["skip_reason"] = f"号池正常账号已达上限（{normal_count}/{max_normal}）"
                        summary["state"] = "finished"
                        return summary
                else:
                    target_count = daily_count

                used_emails: set[str] = set()
                emails = [
                    self._generate_register_email(routed_domains[i % len(routed_domains)], prefix, used_emails)
                    for i in range(target_count)
                ]

            summary["total"] = len(emails)
            consecutive_failures = 0

            for index, email in enumerate(emails):
                if self._register_stop.is_set():
                    summary["stopped_reason"] = "已手动停止"
                    break
                summary["current_email"] = email
                summary["next_attempt_at"] = None
                try:
                    try:
                        result = self.accounts.login_and_add_account(email, "", prefer_browser=True)
                    except TypeError:
                        result = self.accounts.login_and_add_account(email, "")
                except Exception as exc:
                    result = {"ok": False, "email": email, "error": str(exc)}
                ok = bool(result.get("ok"))
                registered = bool(result.get("registered"))
                skipped = bool(result.get("skipped"))
                error = str(result.get("error") or "")
                detail = str(result.get("detail") or "")[:300]
                outcome = "skipped" if skipped else ("registered" if ok and registered else ("existing_added" if ok else "failed"))
                entry = {
                    "at": _now().isoformat(),
                    "email": email,
                    "ok": ok,
                    "registered": registered,
                    "outcome": outcome,
                    "error": error,
                    "detail": detail,
                }
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                counts = summary["counts"]
                counts[outcome] = int(counts.get(outcome, 0)) + 1
                summary["done"] += 1
                summary.setdefault("emails", []).append(email)
                summary["current_email"] = None

                if ok:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if error in REGISTER_FUSE_ERRORS:
                        summary["stopped_reason"] = f"触发风控熔断（{error}），停止剩余名额"
                        break
                    if consecutive_failures >= 2:
                        summary["stopped_reason"] = f"连续失败 {consecutive_failures} 次（最后错误：{error or 'unknown'}），停止剩余名额"
                        break

                if index < len(emails) - 1:
                    if interval_minutes > 0:
                        wait_seconds = interval_minutes * 60
                        summary["next_attempt_at"] = (_now() + timedelta(seconds=wait_seconds)).isoformat()
                        interrupted = self._register_wait(wait_seconds)
                        summary["next_attempt_at"] = None
                        if interrupted or self._register_stop.is_set():
                            summary["stopped_reason"] = "已手动停止"
                            break
                    else:
                        low = int(settings["relogin_delay_min_seconds"])
                        high = int(settings["relogin_delay_max_seconds"])
                        self._sleep(random.uniform(low, max(low, high)))
            summary["state"] = "finished"
        except Exception as exc:
            summary["state"] = "failed"
            summary["error"] = str(exc)[:300]
        finally:
            summary["current_email"] = None
            summary["next_attempt_at"] = None
            summary["finished_at"] = _now().isoformat()
            with self._lock:
                self._register_running = None
                self._save_register_run(summary)
        return summary

    def start_register(self, trigger: str = "manual", overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._register_running:
            return dict(self._register_running)
        Thread(target=self.run_register, args=(trigger, overrides), name="account-auto-register", daemon=True).start()
        for _ in range(20):
            if self._register_running:
                return dict(self._register_running)
            Event().wait(0.05)
        return {"state": "starting"}

    def stop_register(self) -> dict[str, Any]:
        running = self._register_running
        if not running:
            return {"stopped": False, "running": False}
        self._register_stop.set()
        return {"stopped": True, "running": True, "id": running.get("id")}

    # ── email (+ optional password) import ───────────────────
    @staticmethod
    def parse_credentials(text: str) -> list[tuple[str, str]]:
        """One account per line: email----password, email:password, email|password, tab/space separated,
        or just the email (password "" = log in with an email code)."""
        result: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in str(text or "").splitlines():
            # Only leading whitespace is dropped: trailing spaces can belong to the password.
            line = raw.lstrip()
            if not line.strip() or line.startswith("#"):
                continue
            match = CREDENTIAL_LINE.match(line)
            if match and match.group(2).strip():
                email, password = match.group(1).strip(), match.group(2)
            else:
                bare = EMAIL_ONLY_LINE.match(line.rstrip().rstrip("-:|\t "))
                if not bare:
                    continue
                email, password = bare.group(1), ""
            if email.lower() in seen:
                continue
            seen.add(email.lower())
            result.append((email, password))
        return result

    def start_import(self, text: str) -> dict[str, Any]:
        credentials = self.parse_credentials(text)
        job_id = uuid.uuid4().hex
        job = {"id": job_id, "state": "running", "total": len(credentials), "done": 0, "items": []}
        self._jobs[job_id] = job
        self._latest_job_id = job_id
        settings = self.get_settings()

        def worker() -> None:
            for index, (email, password) in enumerate(credentials):
                try:
                    result = self.accounts.login_and_add_account(email, password)
                except Exception as exc:
                    result = {"ok": False, "email": email, "error": str(exc)}
                if "detail" in result:
                    result["detail"] = str(result["detail"])[:300]
                job["items"].append(result)
                job["done"] += 1
                # Pause only after a real login attempt; a line rejected locally costs OpenAI nothing.
                if index < len(credentials) - 1 and result.pop("attempted", True):
                    low = int(settings["relogin_delay_min_seconds"])
                    self._sleep(random.uniform(low, max(low, int(settings["relogin_delay_max_seconds"]))))
            job["state"] = "finished"

        if credentials:
            Thread(target=worker, name="password-import", daemon=True).start()
        else:
            job["state"] = "finished"
        return dict(job)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        return dict(job) if job else None

    def get_latest_job(self) -> dict[str, Any] | None:
        if not self._latest_job_id:
            return None
        return self.get_job(self._latest_job_id)


account_keeper = AccountKeeper(account_service)
