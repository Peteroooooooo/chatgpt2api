import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from services.account_keeper import AccountKeeper, DEFAULT_PROMO_COUPON_SLUGS
from services.account_service import AccountService
from test.test_account_export import MemoryStorage, make_jwt


def token(name: str, expires_in: int = 9 * 86400) -> str:
    return make_jwt({"exp": int(time.time()) + expires_in, "iat": int(time.time()), "n": name})


class PatrolService(AccountService):
    """AccountService with OpenAI calls replaced."""

    def __init__(self, accounts, refresh_ok=True, login_ok=True, routed_domain=None, login_error="otp_not_received"):
        super().__init__(MemoryStorage(accounts))
        self.refresh_ok = refresh_ok
        self.login_ok = login_ok
        self.login_error = login_error
        self.routed_domain = routed_domain
        self.logins: list[str] = []
        self.push_waits: list[int] = []
        self.signups: list[tuple[str, str]] = []
        self.signup_result = {"ok": True, "created": True, "password_set": True}
        self.unregistered: set[str] = set()
        self.trial_checks: list[tuple[str, object]] = []
        self.trial_result: dict = {"eligible": False, "promo_campaigns": []}
        self.trial_error: Exception | None = None

    def relogin_credentials(self, account):
        email = str(account.get("email") or "")
        password = str(account.get("password") or "")
        if email and password:
            return email, password
        if email and self.relogin_without_password and self.routed_domain and email.endswith("@" + self.routed_domain):
            return email, ""
        return None

    def has_mailbox_route(self, email):
        return bool(self.routed_domain) and str(email).endswith("@" + self.routed_domain)

    def _request_access_token_refresh(self, refresh_token, account=None):
        if not self.refresh_ok:
            raise RuntimeError("oauth_refresh_http_401: app_session_terminated")
        return {"access_token": token("refreshed-" + refresh_token), "refresh_token": refresh_token + "+", "id_token": ""}

    def _login_with_password(self, email, password, push_wait_seconds=0):
        self.logins.append(email)
        self.push_waits.append(push_wait_seconds)
        if email in self.unregistered:
            return {"ok": False, "error": "account_not_registered"}
        if not self.login_ok:
            return {"ok": False, "error": self.login_error}
        return {"ok": True, "email": email, "access_token": token("login-" + email), "refresh_token": "rt-new", "id_token": ""}

    def _register_if_new(self, email, password):
        self.signups.append((email, password))
        if self.signup_result.get("ok"):
            self.unregistered.discard(email)
        return dict(self.signup_result)

    def refresh_accounts(self, access_tokens, progress_id=None, defer_invalid_removal=True):
        return {"refreshed": 0, "errors": [], "items": self.list_accounts(), "relogined": 0}

    def check_plus_trial_eligibility(self, access_token, *, coupon_slugs=None):
        self.trial_checks.append((access_token, coupon_slugs))
        if self.trial_error is not None:
            raise self.trial_error
        return dict(self.trial_result)


class KeeperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.settings_file = root / "keeper.json"
        self.patrol_dir = root / "patrol"

    def tearDown(self):
        self.tmp.cleanup()

    def keeper(self, service):
        keeper = AccountKeeper(service, self.settings_file, self.patrol_dir)
        keeper._sleep = lambda _: None
        return keeper

    def test_refresh_ok_and_failed_refresh_relogs_in(self):
        good = {"access_token": token("a"), "refresh_token": "rt-a", "email": "a@040601.com", "password": "p"}
        service = PatrolService([good])
        summary = self.keeper(service).run_patrol("test")
        self.assertEqual(summary["counts"], {"ok": 1})
        self.assertEqual(service.logins, [])

        service = PatrolService([dict(good)], refresh_ok=False)
        keeper = self.keeper(service)
        summary = keeper.run_patrol("test")
        self.assertEqual(summary["counts"], {"relogged_in": 1})
        account = service.get_account(service.find_token_by_email("a@040601.com"))
        self.assertEqual(account["refresh_token"], "rt-new")
        self.assertEqual(account["status"], "正常")
        run = keeper.get_run(summary["id"])
        self.assertEqual(run["entries"][0]["actions"], ["refresh", "relogin", "trial_check"])

    def test_failed_relogin_keeps_account_and_password(self):
        service = PatrolService(
            [{"access_token": token("b"), "refresh_token": "rt-b", "email": "b@peter.com", "password": "p", "status": "异常"}],
            login_ok=False,
        )
        summary = self.keeper(service).run_patrol("test")
        self.assertEqual(summary["counts"], {"relogin_failed": 1})
        account = service.get_account(service.list_tokens()[0])
        self.assertEqual(account["password"], "p")
        self.assertEqual(account["status"], "异常")
        self.assertEqual(account["relogin_fail_count"], 1)
        self.assertEqual(account["last_relogin_error"], "otp_not_received")

    def test_auto_relogin_cooldown_but_patrol_forces(self):
        service = PatrolService([{"access_token": token("c"), "email": "c@duck.com", "password": "p"}], login_ok=False)
        tok = service.list_tokens()[0]
        service._password_re_login_thread(tok, "c@duck.com", "p", "refresh_token_keepalive")
        service._password_re_login_thread(tok, "c@duck.com", "p", "refresh_token_keepalive")
        self.assertEqual(len(service.logins), 1)
        service._password_re_login_thread(tok, "c@duck.com", "p", "patrol")
        self.assertEqual(len(service.logins), 2)

    def test_error_that_needs_the_user_stops_at_once(self):
        service = PatrolService(
            [{"access_token": token("h"), "email": "h@gmail.com", "password": "p", "status": "异常"}],
            login_ok=False,
            login_error="google_sign_in_account",
        )
        keeper = self.keeper(service)
        self.assertEqual(keeper.run_patrol("test")["counts"], {"relogin_failed": 1})
        tok = service.list_tokens()[0]
        self.assertTrue(service.get_account(tok)["relogin_paused"])
        summary = keeper.run_patrol("test")
        self.assertEqual(summary["counts"], {"needs_manual": 1})
        self.assertIn("google_sign_in_account", keeper.get_run(summary["id"])["entries"][0]["error"])
        service._password_re_login_thread(tok, "h@gmail.com", "p", "refresh_token_keepalive")
        self.assertEqual(len(service.logins), 1)

        service.login_ok = True
        service._password_re_login_thread(tok, "h@gmail.com", "p", "manual_relogin")
        account = service.get_account(service.find_token_by_email("h@gmail.com"))
        self.assertEqual((account["status"], account["relogin_paused"], account["relogin_fail_count"]), ("正常", False, 0))

    def test_temporary_errors_stop_after_three_in_a_row(self):
        service = PatrolService(
            [{"access_token": token("i"), "email": "i@duck.com", "password": "p", "status": "异常"}], login_ok=False
        )
        keeper = self.keeper(service)
        results = [next(iter(keeper.run_patrol("test")["counts"])) for _ in range(4)]
        self.assertEqual(results, ["relogin_failed"] * 3 + ["needs_manual"])
        self.assertEqual(len(service.logins), 3)

    def test_zero_max_failures_keeps_retrying_temporary_errors(self):
        service = PatrolService(
            [{"access_token": token("j"), "email": "j@duck.com", "password": "p", "status": "异常"}], login_ok=False
        )
        keeper = self.keeper(service)
        keeper.update_settings({"relogin_max_failures": 0})
        for _ in range(4):
            keeper.run_patrol("test")
        self.assertEqual(len(service.logins), 4)

    def test_only_manual_relogin_waits_for_phone_approval(self):
        service = PatrolService([{"access_token": token("g"), "email": "g@duck.com", "password": "p"}], login_ok=False)
        tok = service.list_tokens()[0]
        for event in ("patrol", "manual_relogin", "refresh_token_keepalive"):
            service.update_account(tok, {"relogin_fail_count": 0}, quiet=True)
            service._password_re_login_thread(tok, "g@duck.com", "p", event)
        self.assertEqual(service.push_waits, [0, 120, 0])

    def test_access_token_only_account(self):
        service = PatrolService([
            {"access_token": token("d", expires_in=3600), "email": "d@x.com", "password": "p"},
            {"access_token": token("e", expires_in=3600), "email": "e@x.com"},
            {"access_token": token("f"), "email": "f@x.com", "password": "p"},
        ])
        summary = self.keeper(service).run_patrol("test")
        self.assertEqual(summary["counts"], {"relogged_in": 1, "needs_manual": 1, "ok": 1})
        self.assertEqual(service.logins, ["d@x.com"])

    def test_no_password_relogs_in_with_email_code_when_mailbox_routes(self):
        service = PatrolService([{"access_token": token("g"), "session_token": "st", "email": "g@duck.com", "status": "异常"}], routed_domain="duck.com")
        service.force_renew = lambda tok, event="patrol": (tok, "session_token: 401")
        keeper = self.keeper(service)
        summary = keeper.run_patrol("test")
        self.assertEqual(summary["counts"], {"relogged_in": 1})
        self.assertEqual(service.logins, ["g@duck.com"])
        self.assertEqual(keeper.get_run(summary["id"])["entries"][0]["actions"], ["refresh", "relogin_email_code", "trial_check"])

        service = PatrolService([{"access_token": token("h"), "session_token": "st", "email": "h@other.com", "status": "异常"}], routed_domain="duck.com")
        service.force_renew = lambda tok, event="patrol": (tok, "session_token: 401")
        keeper = self.keeper(service)
        self.assertEqual(keeper.run_patrol("test")["counts"], {"needs_manual": 1})
        self.assertEqual(service.logins, [])

    def test_settings_switch_off_email_code_and_auto_relogin(self):
        service = PatrolService([{"access_token": token("i"), "session_token": "st", "email": "i@duck.com", "status": "异常"}], routed_domain="duck.com")
        service.force_renew = lambda tok, event="patrol": (tok, "session_token: 401")
        keeper = self.keeper(service)
        keeper.update_settings({"relogin_without_password": False, "auto_relogin_enabled": False, "relogin_cooldown_hours": 2})
        self.assertFalse(service.relogin_without_password)
        self.assertEqual(service.relogin_cooldown_seconds, 7200)
        self.assertEqual(keeper.run_patrol("test")["counts"], {"needs_manual": 1})
        tok = service.list_tokens()[0]
        self.assertFalse(service._relogin_allowed(tok, "refresh_token_keepalive"))
        self.assertTrue(service._relogin_allowed(tok, "patrol"))

        fresh = self.keeper(PatrolService([]))
        self.assertFalse(fresh.accounts.auto_relogin_enabled)

    def test_parse_credentials(self):
        text = "a@x.com----p:w1\nb@y.com:pw2\n# skip\nbad line\nc@z.com\tpw 3\na@x.com----dup"
        self.assertEqual(
            AccountKeeper.parse_credentials(text),
            [("a@x.com", "p:w1"), ("b@y.com", "pw2"), ("c@z.com", "pw 3")],
        )

    def test_parse_accepts_email_only_lines(self):
        text = "only@040601.xyz\n  spaced@duck.com  \ntrail@040601.com----\nwith@x.com----pw\nonly@040601.xyz----later\nnot-an-email\n@x.com"
        self.assertEqual(
            AccountKeeper.parse_credentials(text),
            [("only@040601.xyz", ""), ("spaced@duck.com", ""), ("trail@040601.com", ""), ("with@x.com", "pw")],
        )

    def test_parse_keeps_password_spaces(self):
        text = "a@x.com----8KQ=8f_FKBePS8; \r\nb@y.com----pw\n"
        self.assertEqual(
            AccountKeeper.parse_credentials(text),
            [("a@x.com", "8KQ=8f_FKBePS8; "), ("b@y.com", "pw")],
        )

    def test_email_only_login_adds_account_without_password(self):
        service = PatrolService([], routed_domain="040601.xyz")
        service.unregistered = {"new@040601.xyz"}
        result = service.login_and_add_account("new@040601.xyz")
        self.assertTrue(result["ok"])
        self.assertEqual(service.signups, [("new@040601.xyz", "")])
        self.assertEqual(service.logins, ["new@040601.xyz", "new@040601.xyz"])
        account = service.get_account(service.find_token_by_email("new@040601.xyz"))
        self.assertEqual(account.get("password") or "", "")
        self.assertEqual(account["refresh_token"], "rt-new")

    def test_email_only_login_without_mailbox_route_does_not_call_openai(self):
        service = PatrolService([], routed_domain="040601.xyz")
        result = service.login_and_add_account("someone@proton.me")
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"].startswith("no_mailbox_route"))
        self.assertEqual(service.logins, [])

    def test_import_waits_only_after_real_login_attempts(self):
        service = PatrolService([], routed_domain="040601.xyz")
        keeper = self.keeper(service)
        sleeps = []
        keeper._sleep = sleeps.append
        job = keeper.start_import("a@proton.me\nb@040601.xyz\nc@proton.me\nd@040601.xyz")
        for _ in range(100):
            if keeper.get_job(job["id"])["state"] == "finished":
                break
            time.sleep(0.02)
        finished = keeper.get_job(job["id"])
        self.assertEqual([item["ok"] for item in finished["items"]], [False, True, False, True])
        self.assertEqual(service.logins, ["b@040601.xyz", "d@040601.xyz"])
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(all("attempted" not in item for item in finished["items"]))

    def test_email_only_line_for_existing_account_uses_stored_password(self):
        old = token("old")
        service = PatrolService([{"access_token": old, "email": "known@x.com", "password": "saved", "status": "异常"}])
        passwords = []
        original = service._login_with_password

        def spy(email, password, push_wait_seconds=0):
            passwords.append(password)
            return original(email, password, push_wait_seconds)

        service._login_with_password = spy
        result = service.login_and_add_account("known@x.com")
        self.assertTrue(result["ok"])
        self.assertEqual(passwords, ["saved"])

    def test_import_skips_account_already_working_in_pool(self):
        for status in ("正常", "限流", "禁用"):
            service = PatrolService([{"access_token": token("w"), "email": "w@040601.xyz", "status": status}], routed_domain="040601.xyz")
            result = service.login_and_add_account("W@040601.xyz", "pw")
            self.assertTrue(result["ok"])
            self.assertTrue(result["skipped"])
            self.assertFalse(result["attempted"])
            self.assertEqual(service.logins, [])

    def test_login_and_add_new_account(self):
        service = PatrolService([])
        service.unregistered = {"new@040601.com"}
        result = service.login_and_add_account("new@040601.com", "pw ")
        self.assertTrue(result["ok"])
        self.assertTrue(result["registered"])
        self.assertEqual(service.signups, [("new@040601.com", "pw ")])
        account = service.get_account(service.find_token_by_email("new@040601.com"))
        self.assertEqual(account["password"], "pw ")
        self.assertEqual(account["refresh_token"], "rt-new")

    def test_passwordless_signup_drops_the_typed_password(self):
        service = PatrolService([], routed_domain="040601.com")
        service.signup_result = {"ok": True, "created": True, "password_set": False}
        service.unregistered = {"new@040601.com"}
        passwords = []
        original = service._login_with_password
        service._login_with_password = lambda email, password, wait=0: passwords.append(password) or original(email, password, wait)
        result = service.login_and_add_account("new@040601.com", "pw")
        self.assertTrue(result["ok"])
        self.assertEqual(passwords, ["pw", "", ""])
        self.assertEqual(service.signups, [("new@040601.com", "pw")])
        account = service.get_account(service.find_token_by_email("new@040601.com"))
        self.assertEqual(account.get("password") or "", "")

    def test_password_not_set_falls_back_to_email_code(self):
        service = PatrolService([], routed_domain="040601.com")
        passwords = []

        def login(email, password, wait=0):
            passwords.append(password)
            if password:
                return {"ok": False, "error": "password_not_set"}
            return {"ok": True, "email": email, "access_token": token("login-" + email), "refresh_token": "rt-new", "id_token": ""}

        service._login_with_password = login
        result = service.login_and_add_account("old@040601.com", "pw")
        self.assertTrue(result["ok"])
        self.assertEqual(passwords, ["pw", ""])
        account = service.get_account(service.find_token_by_email("old@040601.com"))
        self.assertEqual(account.get("password") or "", "")

    def test_existing_passwordless_account_falls_back_to_email_code(self):
        service = PatrolService([], routed_domain="040601.xyz")
        service.signup_result = {"ok": True, "created": False, "password_set": False}
        passwords = []

        def login(email, password, wait=0):
            passwords.append(password)
            if password:
                return {"ok": False, "error": "account_not_registered"}
            return {"ok": True, "email": email, "access_token": token("login-" + email), "refresh_token": "rt-new", "id_token": ""}

        service._login_with_password = login
        result = service.login_and_add_account("old@040601.xyz", "pw")
        self.assertTrue(result["ok"])
        self.assertEqual(passwords, ["pw", ""])
        self.assertEqual(service.signups, [])
        account = service.get_account(service.find_token_by_email("old@040601.xyz"))
        self.assertEqual(account.get("password") or "", "")

    def test_rejected_password_step_falls_back_to_email_code(self):
        service = PatrolService([], routed_domain="040601.com")
        passwords = []

        def login(email, password, wait=0):
            passwords.append(password)
            if password:
                return {"ok": False, "error": "password_step_rejected"}
            return {"ok": True, "email": email, "access_token": token("login-" + email), "refresh_token": "rt-new", "id_token": ""}

        service._login_with_password = login
        self.assertTrue(service.login_and_add_account("odd@040601.com", "pw")["ok"])
        self.assertEqual(passwords, ["pw", ""])

    def test_failed_signup_stops_before_second_login(self):
        service = PatrolService([])
        service.unregistered = {"new@040601.com"}
        service.signup_result = {"ok": False, "error": "otp_not_received"}
        result = service.login_and_add_account("new@040601.com", "pw")
        self.assertEqual(result["error"], "otp_not_received")
        self.assertEqual(service.logins, ["new@040601.com"])

    def test_existing_email_is_not_registered(self):
        service = PatrolService([])
        result = service.login_and_add_account("old@040601.com", "pw")
        self.assertTrue(result["ok"])
        self.assertEqual(service.signups, [])

    def test_existing_pool_account_is_not_registered_again(self):
        service = PatrolService([{"access_token": token("old"), "email": "known@x.com", "password": "saved", "status": "异常"}])
        service.login_and_add_account("known@x.com")
        self.assertEqual(service.signups, [])

    def test_runs_are_trimmed(self):
        service = PatrolService([])
        keeper = self.keeper(service)
        keeper.update_settings({"keep_runs": 2})
        ids = []
        for _ in range(3):
            ids.append(keeper.run_patrol("test")["id"])
            time.sleep(1.01)
        self.assertEqual([run["id"] for run in keeper.list_runs()], ids[:0:-1])

    def test_auto_generated_signup_password_is_saved_and_used_for_login(self):
        service = PatrolService([], routed_domain="040601.xyz")
        service.unregistered = {"new@040601.xyz"}
        service.signup_result = {"ok": True, "created": True, "password_set": True, "password": "GenPassword!1"}
        passwords = []
        original = service._login_with_password
        service._login_with_password = lambda email, password, wait=0: passwords.append(password) or original(email, password, wait)
        result = service.login_and_add_account("new@040601.xyz")
        self.assertTrue(result["ok"])
        self.assertTrue(result["registered"])
        self.assertEqual(passwords, ["", "GenPassword!1"])
        account = service.get_account(service.find_token_by_email("new@040601.xyz"))
        self.assertEqual(account["password"], "GenPassword!1")

    def test_register_settings_defaults_and_text_preservation(self):
        service = PatrolService([], routed_domain="040601.xyz")
        keeper = self.keeper(service)
        defaults = keeper.get_settings()
        self.assertEqual(defaults["auto_register_interval_minutes"], 60)
        self.assertFalse(defaults["auto_register_enabled"])
        updated = keeper.update_settings({
            "auto_register_enabled": True,
            "auto_register_time": "3:5",
            "auto_register_domain": "040601.xyz, 040601.com",
            "auto_register_prefix": "auto",
            "auto_register_interval_minutes": 45,
        })
        self.assertEqual(updated["auto_register_time"], "03:05")
        self.assertEqual(updated["auto_register_domain"], "040601.xyz, 040601.com")
        self.assertEqual(updated["auto_register_prefix"], "auto")
        self.assertEqual(updated["auto_register_interval_minutes"], 45)

    def test_run_register_respects_normal_account_cap_and_interval(self):
        existing = [
            {"access_token": token("n1"), "email": "n1@040601.xyz", "status": "正常"},
            {"access_token": token("n2"), "email": "n2@040601.xyz", "status": "异常"},
        ]
        service = PatrolService(existing, routed_domain="040601.xyz")
        service.signup_result = {"ok": True, "created": True, "password_set": False}
        original_login = service._login_with_password

        def always_new_then_login(email, password, wait=0):
            if email not in [a.get("email") for a in service.list_accounts()] and not any(s[0] == email for s in service.signups):
                return {"ok": False, "error": "account_not_registered"}
            return original_login(email, password, wait)

        service._login_with_password = always_new_then_login
        keeper = self.keeper(service)
        waits = []
        keeper._register_wait = lambda secs: waits.append(secs) or False
        keeper.update_settings({
            "auto_register_domain": "040601.xyz",
            "auto_register_prefix": "daily",
            "auto_register_daily_count": 3,
            "auto_register_interval_minutes": 60,
            "auto_register_max_normal_accounts": 3,
        })
        summary = keeper.run_register("manual")
        self.assertEqual(summary["state"], "finished")
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["counts"], {"registered": 2})
        self.assertEqual(waits, [3600])
        self.assertTrue(all(email.startswith("daily_") and email.endswith("@040601.xyz") for email, _ in service.signups))

        summary2 = keeper.run_register("manual")
        self.assertEqual(summary2["total"], 0)
        self.assertIn("已达上限", summary2["skip_reason"])

    def test_run_register_fuses_on_rate_limit_and_consecutive_failures(self):
        service = PatrolService([], routed_domain="040601.xyz")
        service._login_with_password = lambda email, pw, wait=0: {"ok": False, "error": "rate_limit_exceeded"}
        keeper = self.keeper(service)
        keeper._register_wait = lambda _: False
        keeper.update_settings({
            "auto_register_domain": "040601.xyz",
            "auto_register_daily_count": 5,
            "auto_register_max_normal_accounts": 0,
        })
        summary = keeper.run_register("manual")
        self.assertEqual(summary["done"], 1)
        self.assertIn("rate_limit_exceeded", summary["stopped_reason"])

        service2 = PatrolService([], routed_domain="040601.xyz")
        service2._login_with_password = lambda email, pw, wait=0: {"ok": False, "error": "otp_not_received"}
        keeper2 = self.keeper(service2)
        keeper2._register_wait = lambda _: False
        keeper2.update_settings({
            "auto_register_domain": "040601.xyz",
            "auto_register_daily_count": 5,
            "auto_register_max_normal_accounts": 0,
        })
        summary2 = keeper2.run_register("manual")
        self.assertEqual(summary2["done"], 2)
        self.assertIn("连续失败 2 次", summary2["stopped_reason"])

    def test_run_register_stops_during_interval_wait(self):
        service = PatrolService([], routed_domain="040601.xyz")
        keeper = self.keeper(service)
        keeper.update_settings({
            "auto_register_domain": "040601.xyz",
            "auto_register_daily_count": 3,
            "auto_register_interval_minutes": 60,
            "auto_register_max_normal_accounts": 0,
        })
        keeper._register_wait = lambda _: True
        summary = keeper.run_register("manual")
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["stopped_reason"], "已手动停止")

    def test_manual_register_overrides_do_not_mutate_schedule_settings(self):
        service = PatrolService([], routed_domain="040601.xyz")
        service.has_mailbox_route = lambda email: email.endswith(("@040601.xyz", "@peteroooooooo.com"))
        service.signup_result = {
            "ok": True,
            "created": True,
            "password_set": False,
            "access_token": token("manual-override"),
            "refresh_token": "rt-override",
            "id_token": "",
        }
        keeper = self.keeper(service)
        keeper.update_settings({
            "auto_register_domain": "040601.xyz",
            "auto_register_daily_count": 3,
            "auto_register_interval_minutes": 60,
        })
        summary = keeper.run_register("manual", overrides={
            "domain": "peteroooooooo.com",
            "prefix": "tmp",
            "count": 1,
            "interval_minutes": 0,
        })
        self.assertEqual(summary["domain"], "peteroooooooo.com")
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["counts"], {"registered": 1})
        self.assertEqual(service.signups[0][0].split("@")[1], "peteroooooooo.com")
        self.assertTrue(service.signups[0][0].startswith("tmp_"))
        saved = keeper.get_settings()
        self.assertEqual(saved["auto_register_domain"], "040601.xyz")
        self.assertEqual(saved["auto_register_daily_count"], 3)
        self.assertEqual(saved["auto_register_interval_minutes"], 60)

    def test_manual_register_with_explicit_emails(self):
        service = PatrolService([], routed_domain="duck.com")
        service.unregistered = {"custom1@duck.com", "custom2@duck.com"}
        keeper = self.keeper(service)
        summary = keeper.run_register("manual", overrides={
            "emails": "custom1@duck.com\ncustom2@duck.com",
            "interval_minutes": 0,
        })
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["counts"], {"registered": 2})
        self.assertEqual(summary["emails"], ["custom1@duck.com", "custom2@duck.com"])
        self.assertEqual([email for email, _ in service.signups], ["custom1@duck.com", "custom2@duck.com"])

    def test_browser_signup_tokens_skip_second_login(self):
        service = PatrolService([], routed_domain="040601.xyz")
        service.unregistered = {"browser@040601.xyz"}
        service.signup_result = {
            "ok": True,
            "created": True,
            "password_set": False,
            "access_token": token("browser@040601.xyz"),
            "refresh_token": "rt-browser",
            "id_token": "id-browser",
            "session_token": "sess-browser",
        }
        result = service.login_and_add_account("browser@040601.xyz")
        self.assertTrue(result["ok"])
        self.assertTrue(result["registered"])
        self.assertEqual(service.logins, ["browser@040601.xyz"])
        account = service.get_account(service.find_token_by_email("browser@040601.xyz"))
        self.assertEqual(account["refresh_token"], "rt-browser")
        self.assertEqual(account["session_token"], "sess-browser")

    def test_promo_coupon_slugs_settings_sanitization_dedupe_and_persistence(self):
        service = PatrolService([])
        keeper = self.keeper(service)
        defaults = keeper.get_settings()
        self.assertTrue(defaults["patrol_check_trials"])
        self.assertTrue(defaults["promo_coupon_probe_enabled"])
        self.assertEqual(defaults["promo_coupon_slugs"], DEFAULT_PROMO_COUPON_SLUGS)
        self.assertEqual(len(defaults["promo_coupon_slugs"]), 8)

        updated = keeper.update_settings({
            "promo_coupon_slugs": [
                {"slug": "  plus-1-month-free  ", "label": "自定义 Plus", "enabled": True},
                {"slug": "PLUS-1-MONTH-FREE", "label": "Duplicate Should Drop", "enabled": False},
                {"slug": "   ", "label": "Empty"},
                {"slug": "bad slug/with spaces", "label": "Invalid"},
                "team_seats_promo",
                {"slug": "go-1-month-free", "label": "", "enabled": False},
                12345,
            ],
        })
        expected = [
            {"slug": "plus-1-month-free", "label": "自定义 Plus", "enabled": True},
            {"slug": "team_seats_promo", "label": "team_seats_promo", "enabled": True},
            {"slug": "go-1-month-free", "label": "go-1-month-free", "enabled": False},
        ]
        self.assertEqual(updated["promo_coupon_slugs"], expected)

        reloaded = self.keeper(PatrolService([])).get_settings()
        self.assertEqual(reloaded["promo_coupon_slugs"], expected)

    def test_get_enabled_promo_coupon_slugs_master_toggle(self):
        keeper = self.keeper(PatrolService([]))
        enabled_default = keeper.get_enabled_promo_coupon_slugs()
        self.assertEqual(
            [item["slug"] for item in enabled_default],
            [
                "plus-1-month-free",
                "team-1-month-free",
                "plus-1-month-50-pct-off",
                "plus-2-months-50-pct-off",
                "plus-3-months-50-pct-off",
            ],
        )

        keeper.update_settings({"promo_coupon_probe_enabled": False})
        self.assertEqual(keeper.get_enabled_promo_coupon_slugs(), [])

        keeper.update_settings({"promo_coupon_probe_enabled": True})
        self.assertEqual(len(keeper.get_enabled_promo_coupon_slugs()), 5)

    def test_patrol_healthy_account_without_rt_runs_trial_check(self):
        tok = token("healthy-no-rt")
        service = PatrolService([{"access_token": tok, "email": "nort@x.com", "status": "正常"}])
        service.trial_result = {
            "eligible": True,
            "promo_campaigns": [{"id": "plus-1-month-free", "key": "plus"}],
        }
        keeper = self.keeper(service)
        entry = keeper.check_account(tok, keeper.get_settings())
        self.assertEqual(entry["result"], "ok")
        self.assertIn("trial_check", entry["actions"])
        self.assertEqual(entry["promo_found"], ["plus-1-month-free"])
        self.assertEqual(len(service.trial_checks), 1)
        called_token, called_slugs = service.trial_checks[0]
        self.assertEqual(called_token, tok)
        self.assertEqual(len(called_slugs), 5)

    def test_patrol_verified_account_with_coupon_probe_off_skips_redundant_call(self):
        tok = token("verified-off")
        service = PatrolService([
            {
                "access_token": tok,
                "refresh_token": "rt-v",
                "email": "v@x.com",
                "status": "正常",
                "promo_campaigns": [{"id": "camp-from-verify", "key": "plus"}],
            }
        ])
        keeper = self.keeper(service)
        settings = keeper.update_settings({"promo_coupon_probe_enabled": False})
        entry = keeper.check_account(tok, settings)
        self.assertEqual(entry["result"], "ok")
        self.assertEqual(entry["actions"], ["refresh", "verify", "trial_check"])
        self.assertEqual(entry["promo_found"], ["camp-from-verify"])
        self.assertEqual(service.trial_checks, [])

    def test_patrol_verified_account_with_coupon_probe_on_passes_enabled_slugs(self):
        tok = token("verified-on")
        service = PatrolService([
            {"access_token": tok, "refresh_token": "rt-v2", "email": "v2@x.com", "status": "正常"}
        ])
        service.trial_result = {
            "eligible": True,
            "promo_campaigns": [{"id": "team-1-month-free", "key": "team"}],
        }
        keeper = self.keeper(service)
        settings = keeper.update_settings({
            "promo_coupon_probe_enabled": True,
            "promo_coupon_slugs": [
                {"slug": "plus-1-month-free", "label": "Plus", "enabled": True},
                {"slug": "go-1-month-free", "label": "Go", "enabled": False},
            ],
        })
        entry = keeper.check_account(tok, settings)
        self.assertEqual(entry["result"], "ok")
        self.assertEqual(entry["actions"], ["refresh", "verify", "trial_check"])
        self.assertEqual(entry["promo_found"], ["team-1-month-free"])
        self.assertEqual(len(service.trial_checks), 1)
        _, called_slugs = service.trial_checks[0]
        self.assertEqual(called_slugs, [{"slug": "plus-1-month-free", "label": "Plus", "enabled": True}])

    def test_patrol_trial_check_exception_is_non_fatal(self):
        tok = token("trial-err")
        service = PatrolService([{"access_token": tok, "email": "err@x.com", "status": "正常"}])
        service.trial_error = RuntimeError("upstream_timeout")
        keeper = self.keeper(service)
        entry = keeper.check_account(tok, keeper.get_settings())
        self.assertEqual(entry["result"], "ok")
        self.assertIn("trial_check", entry["actions"])
        self.assertEqual(entry["trial_check_error"], "upstream_timeout")

    def test_patrol_check_trials_false_skips_trial_check(self):
        tok = token("skip-trial")
        service = PatrolService([{"access_token": tok, "email": "skip@x.com", "status": "正常"}])
        keeper = self.keeper(service)
        settings = keeper.update_settings({"patrol_check_trials": False})
        entry = keeper.check_account(tok, settings)
        self.assertEqual(entry["result"], "ok")
        self.assertNotIn("trial_check", entry["actions"])
        self.assertEqual(service.trial_checks, [])


if __name__ == "__main__":
    unittest.main()


class TokenExpiryTests(unittest.TestCase):
    def test_stored_expiry_follows_the_token(self):
        fresh = token("k", expires_in=10 * 86400)
        service = AccountService(MemoryStorage([{"access_token": fresh, "email": "k@x.com", "access_token_expires_at": "2026-09-22T18:35:43+00:00"}]))
        stored = service.get_account(fresh)["access_token_expires_at"]
        self.assertEqual(stored, datetime.fromtimestamp(AccountService._jwt_exp(fresh), timezone.utc).isoformat())
        service.update_account(fresh, {"access_token_expires_at": "2020-01-01T00:00:00+00:00"}, quiet=True)
        self.assertEqual(service.get_account(fresh)["access_token_expires_at"], stored)
