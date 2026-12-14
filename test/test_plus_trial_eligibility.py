from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.accounts import _account_view, create_router
from services.account_service import AccountService
from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI
from services.real_chat_test_prompts import (
    REAL_CHAT_TEST_PROMPTS,
    RealChatTestPrompt,
    choose_real_chat_test_prompt,
)


class MemoryStorage:
    def __init__(self, accounts: list[dict[str, Any]] | None = None) -> None:
        self.accounts = list(accounts or [])

    def load_accounts(self) -> list[dict[str, Any]]:
        return list(self.accounts)

    def save_accounts(self, accounts: list[dict[str, Any]]) -> None:
        self.accounts = list(accounts)

    def load_auth_keys(self) -> list[dict[str, Any]]:
        return []

    def save_auth_keys(self, auth_keys: list[dict[str, Any]]) -> None:
        pass

    def health_check(self) -> dict[str, Any]:
        return {"ok": True}

    def get_backend_info(self) -> dict[str, Any]:
        return {"type": "memory"}


class FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200, text: str = "") -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = text
        self.content = b"{}" if payload else b""

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeSession:
    def __init__(self, response: FakeResponse, post_response: FakeResponse | None = None, trace_text: str = "loc=SG\n") -> None:
        self.response = response
        self.post_response = post_response or response
        self.trace_text = trace_text
        self.last_post: tuple[tuple[Any, ...], dict[str, Any]] | None = None

    def get(self, url: str, *args: Any, **kwargs: Any) -> FakeResponse:
        if "cdn-cgi/trace" in str(url):
            return FakeResponse({}, status_code=200, text=self.trace_text)
        return self.response

    def post(self, *args: Any, **kwargs: Any) -> FakeResponse:
        self.last_post = (args, kwargs)
        return self.post_response


def make_backend(payload: dict[str, Any], post_payload: dict[str, Any] | None = None) -> OpenAIBackendAPI:
    backend = object.__new__(OpenAIBackendAPI)
    backend.access_token = "test-token"
    backend.base_url = "https://chatgpt.com"
    backend.session = FakeSession(
        FakeResponse(payload),
        post_response=FakeResponse(post_payload) if post_payload is not None else None,
    )
    backend._headers = lambda *args, **kwargs: {}
    return backend


class PlusTrialEligibilityParsingTests(unittest.TestCase):
    def test_parses_eligible_plus_campaign(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "plus": {"metadata": {"title": "One month free"}}
                        }
                    }
                }
            }
        )

        result = backend.get_plus_trial_eligibility()

        self.assertEqual(result, {"eligible": True, "title": "One month free"})

    def test_parses_eligible_team_and_plus_campaigns(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "plus": {"id": "plus-1-month-free", "metadata": {"title": "Try Plus free for 1 month"}},
                            "team": {
                                "id": "team-1-month-free",
                                "metadata": {
                                    "title": "Try Business free for 1 month",
                                    "promo_campaign_id": "team-1-month-free",
                                },
                            },
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertTrue(result["eligible"])
        self.assertEqual(result["title"], "Try Plus free for 1 month")
        self.assertTrue(result["team_eligible"])
        self.assertEqual(result["team_title"], "Try Business free for 1 month")
        self.assertEqual(result["team_campaign_id"], "team-1-month-free")
        self.assertFalse(result["pro_lite_eligible"])
        self.assertEqual(result["pro_lite_title"], "")
        self.assertEqual(result["pro_lite_campaign_id"], "")
        self.assertEqual([c["category"] for c in result["promo_campaigns"]], ["plus", "team"])

    def test_parses_pro_lite_go_and_unknown_campaigns(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "pro_lite": {
                                "id": "pro-lite-1-month-80-pct-off",
                                "metadata": {
                                    "plan_name": "chatgptprolite",
                                    "title": "Get Pro 100 for $20",
                                    "summary": "80% off Pro 100 for 1 month",
                                    "discount": {"percentage": 80},
                                    "duration": {"num_periods": 1, "period": "month"},
                                    "promo_campaign_id": "pro-lite-1-month-80-pct-off",
                                },
                                "offer_eligibility_expires_at": "2026-12-31T00:00:00Z",
                            },
                            "go": {
                                "id": "go-2-months-50-pct-off",
                                "metadata": {
                                    "plan_name": "chatgptgoplan",
                                    "title": "Get a 50% discount on Go for 2 months",
                                    "discount": {"percentage": 50},
                                    "duration": {"num_periods": 2, "period": "month"},
                                },
                            },
                            "future_bundle": {
                                "id": "future-promo-1",
                                "metadata": {"promotion_type_label": "Future Special"},
                            },
                            "empty_slot": {},
                            "null_slot": None,
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertFalse(result["eligible"])
        self.assertFalse(result["team_eligible"])
        self.assertTrue(result["pro_lite_eligible"])
        self.assertEqual(result["pro_lite_title"], "Get Pro 100 for $20")
        self.assertEqual(result["pro_lite_campaign_id"], "pro-lite-1-month-80-pct-off")
        self.assertEqual(len(result["promo_campaigns"]), 3)
        by_key = {c["key"]: c for c in result["promo_campaigns"]}
        self.assertEqual(by_key["pro_lite"]["category"], "pro_lite")
        self.assertEqual(by_key["pro_lite"]["discount_percentage"], 80)
        self.assertEqual(by_key["pro_lite"]["duration_num_periods"], 1)
        self.assertEqual(by_key["pro_lite"]["expires_at"], "2026-12-31T00:00:00Z")
        self.assertEqual(by_key["go"]["category"], "go")
        self.assertEqual(by_key["future_bundle"]["category"], "other")
        self.assertEqual(by_key["future_bundle"]["title"], "Future Special")

    def test_parses_pro_lite_when_keyed_under_pro_with_chatgptprolite_plan(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "pro": {
                                "id": "pro100-20-usd",
                                "metadata": {
                                    "plan_name": "chatgptprolite",
                                    "title": "Try Pro 100 for $20",
                                    "discount": {"percentage": "not-a-number"},
                                    "duration": {"num_periods": "bad", "period": "month"},
                                },
                            }
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertTrue(result["pro_lite_eligible"])
        self.assertEqual(result["pro_lite_campaign_id"], "pro100-20-usd")
        self.assertIsNone(result["promo_campaigns"][0]["discount_percentage"])
        self.assertIsNone(result["promo_campaigns"][0]["duration_num_periods"])

    def test_malformed_single_campaign_entry_is_skipped_while_valid_siblings_parse(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "pro_lite": "unexpected-string",
                            "plus": {"id": "plus-1-month-free", "metadata": {"title": "One month free"}},
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertTrue(result["eligible"])
        self.assertEqual(result["title"], "One month free")
        self.assertFalse(result["pro_lite_eligible"])
        self.assertEqual(len(result["promo_campaigns"]), 1)

    def test_non_dict_eligible_promo_campaigns_still_raises_runtime_error(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": "not-a-dict"
                    }
                }
            }
        )

        with self.assertRaisesRegex(RuntimeError, "eligible_promo_campaigns is not an object"):
            backend.get_trial_eligibilities()

    def test_multi_workspace_promo_merging_prefers_default_workspace(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "account": {"account_id": "acct-default", "structure": "personal"},
                        "eligible_promo_campaigns": {
                            "plus": {
                                "id": "plus-1-month-free",
                                "metadata": {"title": "Default Plus Offer"},
                            }
                        },
                    },
                    "ws-team-1": {
                        "account": {"account_id": "acct-ws-1", "structure": "workspace"},
                        "eligible_promo_campaigns": {
                            "plus": {
                                "id": "plus-1-month-free",
                                "metadata": {"title": "Workspace Duplicate Plus"},
                            },
                            "team": {
                                "id": "team-1-month-free",
                                "metadata": {"title": "Workspace Team Offer"},
                            },
                        },
                    },
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertTrue(result["eligible"])
        self.assertEqual(result["title"], "Default Plus Offer")
        self.assertTrue(result["team_eligible"])
        self.assertEqual(result["team_title"], "Workspace Team Offer")
        self.assertEqual(result["team_campaign_id"], "team-1-month-free")
        self.assertEqual(len(result["promo_campaigns"]), 2)
        self.assertTrue(all(c["source"] == "accounts_check" for c in result["promo_campaigns"]))

    def test_category_based_flags_detect_business_and_chatgptteamplan_keys(self) -> None:
        backend_business = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "business": {
                                "id": "team-business-promo",
                                "metadata": {"promotion_type_label": "Business 1-month trial"},
                            }
                        }
                    }
                }
            }
        )
        res_business = backend_business.get_trial_eligibilities()
        self.assertTrue(res_business["team_eligible"])
        self.assertEqual(res_business["team_title"], "Business 1-month trial")
        self.assertEqual(res_business["team_campaign_id"], "team-business-promo")

        backend_plan_key = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "chatgptteamplan": {
                                "id": "team-plan-promo",
                                "metadata": {"summary": "Save on Team plan"},
                            },
                            "chatgptplusplan": {
                                "id": "plus-plan-promo",
                                "metadata": {},
                            },
                        }
                    }
                }
            }
        )
        res_plan_key = backend_plan_key.get_trial_eligibilities()
        self.assertTrue(res_plan_key["team_eligible"])
        self.assertEqual(res_plan_key["team_title"], "Save on Team plan")
        self.assertEqual(res_plan_key["team_campaign_id"], "team-plan-promo")
        self.assertTrue(res_plan_key["eligible"])
        self.assertEqual(res_plan_key["title"], "plus-plan-promo")

    def test_expired_offers_are_filtered_out(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "plus": {
                                "id": "plus-expired",
                                "metadata": {"title": "Expired Plus"},
                                "offer_eligibility_expires_at": "2020-01-01T00:00:00Z",
                            },
                            "team": {
                                "id": "team-future",
                                "metadata": {"title": "Active Team"},
                                "offer_eligibility_expires_at": "2099-01-01T00:00:00Z",
                            },
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertFalse(result["eligible"])
        self.assertEqual(result["title"], "")
        self.assertTrue(result["team_eligible"])
        self.assertEqual(result["team_title"], "Active Team")
        self.assertEqual([c["id"] for c in result["promo_campaigns"]], ["team-future"])

    def test_extracts_fixed_discount_and_credit_grant_metadata(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "plus": {
                                "id": "plus-10-off",
                                "metadata": {
                                    "title": "$10 off Plus",
                                    "discount": {"value": 10.0, "currency": "USD"},
                                    "credit_grant": {"amount": 25, "currency": "USD"},
                                },
                            },
                            "team": {
                                "id": "team-amount-off",
                                "metadata": {
                                    "title": "Team Fixed Discount",
                                    "discount": {"amount": 15.5, "currency": "EUR"},
                                },
                                "credit_grant": 50,
                            },
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()
        by_key = {c["key"]: c for c in result["promo_campaigns"]}

        self.assertEqual(by_key["plus"]["discount_amount"], 10)
        self.assertEqual(by_key["plus"]["discount_currency"], "USD")
        self.assertEqual(by_key["plus"]["credit_grant"], {"amount": 25, "currency": "USD"})
        self.assertEqual(by_key["plus"]["source"], "accounts_check")

        self.assertEqual(by_key["team"]["discount_amount"], 15.5)
        self.assertEqual(by_key["team"]["discount_currency"], "EUR")
        self.assertEqual(by_key["team"]["credit_grant"], 50)

    def test_check_coupon_probing_states_and_skip_known_ids(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        class RoutingSession:
            def get(self, url: str, *args: Any, **kwargs: Any) -> FakeResponse:
                calls.append((str(url), dict(kwargs.get("headers") or {})))
                if "/accounts/check/" in str(url):
                    return FakeResponse(
                        {
                            "accounts": {
                                "default": {
                                    "account": {"account_id": "acct-ws", "structure": "workspace"},
                                    "eligible_promo_campaigns": {
                                        "plus": {
                                            "id": "plus-1-month-free",
                                            "metadata": {"title": "Already Known Plus"},
                                        }
                                    },
                                },
                                "personal_ws": {
                                    "account": {"account_id": "acct-personal-123", "structure": "personal"},
                                    "eligible_promo_campaigns": {},
                                },
                            }
                        }
                    )
                if "coupon=team-1-month-free" in str(url):
                    return FakeResponse(
                        {
                            "state": "eligible",
                            "redemption": {
                                "redeemed": False,
                                "redeemed_by_user": False,
                                "redeemed_by_workspace": False,
                                "expires_at": "2099-06-01T00:00:00Z",
                            },
                        }
                    )
                if "coupon=plus-1-month-50-pct-off" in str(url):
                    return FakeResponse({"state": "not_eligible"})
                if "coupon=plus-2-months-50-pct-off" in str(url):
                    return FakeResponse(
                        {
                            "state": "eligible",
                            "redemption": {"redeemed_by_user": True},
                        }
                    )
                if "coupon=plus-3-months-50-pct-off" in str(url):
                    return FakeResponse({"state": "temporary_disabled"}, status_code=503)
                raise AssertionError(f"unexpected url: {url}")

        backend = object.__new__(OpenAIBackendAPI)
        backend.access_token = "test-token"
        backend.base_url = "https://chatgpt.com"
        backend.session = RoutingSession()
        backend._headers = lambda *args, **kwargs: {}

        result = backend.get_trial_eligibilities(
            coupon_slugs=[
                {"slug": "plus-1-month-free", "label": "Plus 1个月免费", "enabled": True},
                {"slug": "team-1-month-free", "label": "Team 1个月免费", "enabled": True},
                {"slug": "plus-1-month-50-pct-off", "label": "Plus 1个月半价", "enabled": True},
                {"slug": "plus-2-months-50-pct-off", "label": "Plus 2个月半价", "enabled": True},
                {"slug": "plus-3-months-50-pct-off", "label": "Plus 3个月半价", "enabled": True},
                {"slug": "go-1-month-free", "label": "Go 1个月免费", "enabled": False},
            ]
        )

        self.assertTrue(result["eligible"])
        self.assertEqual(result["title"], "Already Known Plus")
        self.assertTrue(result["team_eligible"])
        self.assertEqual(result["team_title"], "Team 1个月免费")
        self.assertEqual(result["team_campaign_id"], "team-1-month-free")
        self.assertEqual(len(result["promo_campaigns"]), 2)

        coupon_calls = [(u, h) for u, h in calls if "check_coupon" in u]
        self.assertEqual(len(coupon_calls), 4)
        self.assertFalse(any("plus-1-month-free" in u for u, _ in coupon_calls))
        self.assertFalse(any("go-1-month-free" in u for u, _ in coupon_calls))
        self.assertTrue(all(h.get("ChatGPT-Account-Id") == "acct-personal-123" for _, h in coupon_calls))
        team_hit = next(c for c in result["promo_campaigns"] if c["id"] == "team-1-month-free")
        self.assertEqual(team_hit["source"], "check_coupon")
        self.assertEqual(team_hit["expires_at"], "2099-06-01T00:00:00Z")

    def test_check_promo_coupon_raises_invalid_token_on_401(self) -> None:
        backend = make_backend({})
        backend.session = FakeSession(FakeResponse({}, status_code=401))

        with self.assertRaises(InvalidAccessTokenError):
            backend.check_promo_coupon("plus-1-month-free", account_id="acct-1")

    def test_get_user_info_piggybacks_promo_eligibility_without_extra_http_call(self) -> None:
        check_calls = 0

        class UserInfoSession:
            def get(self, url: str, *args: Any, **kwargs: Any) -> FakeResponse:
                nonlocal check_calls
                if url.endswith("/backend-api/me"):
                    return FakeResponse({"email": "u@example.com", "id": "user-1"})
                if "/accounts/check/" in url:
                    check_calls += 1
                    return FakeResponse(
                        {
                            "accounts": {
                                "default": {
                                    "account": {"plan_type": "free", "account_id": "acct-1"},
                                    "entitlement": {"has_active_subscription": False},
                                    "eligible_promo_campaigns": {
                                        "plus": {
                                            "id": "plus-1-month-free",
                                            "metadata": {"title": "Try Plus free"},
                                        }
                                    },
                                }
                            }
                        }
                    )
                raise AssertionError(f"unexpected GET {url}")

            def post(self, url: str, *args: Any, **kwargs: Any) -> FakeResponse:
                if url.endswith("/backend-api/conversation/init"):
                    return FakeResponse(
                        {
                            "default_model_slug": "auto",
                            "limits_progress": [{"feature_name": "image_gen", "remaining": 3}],
                        }
                    )
                raise AssertionError(f"unexpected POST {url}")

        backend = object.__new__(OpenAIBackendAPI)
        backend.access_token = "test-token"
        backend.base_url = "https://chatgpt.com"
        backend.session = UserInfoSession()
        backend._headers = lambda *args, **kwargs: {}

        info = backend.get_user_info()

        self.assertEqual(check_calls, 1)
        self.assertEqual(info["email"], "u@example.com")
        self.assertIn("promo_eligibility", info)
        self.assertTrue(info["promo_eligibility"]["eligible"])
        self.assertEqual(info["promo_eligibility"]["title"], "Try Plus free")

    def test_get_user_info_omits_promo_eligibility_when_missing_or_malformed(self) -> None:
        class MissingPromoSession:
            def get(self, url: str, *args: Any, **kwargs: Any) -> FakeResponse:
                if url.endswith("/backend-api/me"):
                    return FakeResponse({"email": "u@example.com", "id": "user-1"})
                if "/accounts/check/" in url:
                    return FakeResponse(
                        {
                            "accounts": {
                                "default": {
                                    "account": {"plan_type": "free"},
                                    "eligible_promo_campaigns": "bad-type",
                                }
                            }
                        }
                    )
                raise AssertionError(f"unexpected GET {url}")

            def post(self, url: str, *args: Any, **kwargs: Any) -> FakeResponse:
                return FakeResponse({"default_model_slug": "auto", "limits_progress": []})

        backend = object.__new__(OpenAIBackendAPI)
        backend.access_token = "test-token"
        backend.base_url = "https://chatgpt.com"
        backend.session = MissingPromoSession()
        backend._headers = lambda *args, **kwargs: {}

        info = backend.get_user_info()

        self.assertEqual(info["email"], "u@example.com")
        self.assertNotIn("promo_eligibility", info)

    def test_parses_team_only_campaign(self) -> None:
        backend = make_backend(
            {
                "accounts": {
                    "default": {
                        "eligible_promo_campaigns": {
                            "team": {"id": "team-1-month-free", "metadata": {"title": "Try Business free for 1 month"}}
                        }
                    }
                }
            }
        )

        result = backend.get_trial_eligibilities()

        self.assertFalse(result["eligible"])
        self.assertTrue(result["team_eligible"])
        self.assertEqual(result["team_title"], "Try Business free for 1 month")
        self.assertEqual(result["team_campaign_id"], "team-1-month-free")

    def test_parses_empty_campaigns_as_ineligible(self) -> None:
        backend = make_backend(
            {"accounts": {"default": {"eligible_promo_campaigns": {}}}}
        )

        result = backend.get_plus_trial_eligibility()

        self.assertEqual(result, {"eligible": False, "title": ""})

    def test_missing_campaigns_is_detection_failure(self) -> None:
        backend = make_backend({"accounts": {"default": {}}})

        with self.assertRaisesRegex(RuntimeError, "missing eligible_promo_campaigns"):
            backend.get_plus_trial_eligibility()

    def test_create_team_trial_checkout_detects_country_and_returns_url(self) -> None:
        backend = make_backend(
            {},
            post_payload={
                "tag": "hosted_checkout_session",
                "checkout_session_id": "cs_live_123",
                "url": "https://pay.openai.com/c/pay/cs_live_123",
            },
        )

        result = backend.create_team_trial_checkout(workspace_name="AcmeTeam", seat_quantity=5, currency="USD")

        self.assertEqual(result["url"], "https://pay.openai.com/c/pay/cs_live_123")
        self.assertEqual(result["country"], "SG")
        self.assertEqual(result["currency"], "USD")
        posted_json = backend.session.last_post[1]["json"]
        self.assertEqual(posted_json["plan_name"], "chatgptteamplan")
        self.assertEqual(posted_json["team_plan_data"]["workspace_name"], "AcmeTeam")
        self.assertEqual(posted_json["billing_details"], {"country": "SG", "currency": "USD"})
        self.assertEqual(posted_json["promo_campaign"]["promo_campaign_id"], "team-1-month-free")

    def test_create_team_trial_checkout_requires_hosted_url(self) -> None:
        backend = make_backend({}, post_payload={"tag": "custom_checkout_session", "url": None})

        with self.assertRaisesRegex(RuntimeError, "did not include a hosted url"):
            backend.create_team_trial_checkout()


class ConversationPersistenceTests(unittest.TestCase):
    def test_real_chat_payload_keeps_history_but_quick_payload_does_not(self) -> None:
        backend = object.__new__(OpenAIBackendAPI)
        backend._api_messages_to_conversation_messages = lambda messages: messages

        quick_payload = backend._conversation_payload(
            [{"role": "user", "content": "quick"}],
            "auto",
            "Asia/Shanghai",
        )
        real_payload = backend._conversation_payload(
            [{"role": "user", "content": "real"}],
            "auto",
            "Asia/Shanghai",
            persist_conversation=True,
        )

        self.assertTrue(quick_payload["history_and_training_disabled"])
        self.assertFalse(real_payload["history_and_training_disabled"])


class RealChatTestPromptTests(unittest.TestCase):
    def test_prompt_picker_avoids_recent_prompts_when_alternatives_exist(self) -> None:
        recent_ids = [item.id for item in REAL_CHAT_TEST_PROMPTS[:8]]

        picked = choose_real_chat_test_prompt(recent_ids)

        self.assertNotIn(picked.id, recent_ids)

    def test_prompt_picker_falls_back_when_every_prompt_is_recent(self) -> None:
        all_ids = [item.id for item in REAL_CHAT_TEST_PROMPTS]

        with patch("random.SystemRandom.choices", return_value=["fixed"]):
            picked = choose_real_chat_test_prompt(all_ids)

        self.assertIn(picked, REAL_CHAT_TEST_PROMPTS)


class PlusTrialEligibilityPersistenceTests(unittest.TestCase):
    def test_successful_check_updates_only_promo_fields(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "sessionToken": "session-secret",
                    "has_plus_promo": False,
                    "promo_title": "",
                }
            ]
        )
        service = AccountService(storage)

        with patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class:
            backend_class.return_value.get_trial_eligibilities.return_value = {
                "eligible": True,
                "title": "One month free",
                "team_eligible": True,
                "team_title": "Try Business free for 1 month",
                "team_campaign_id": "team-1-month-free",
            }
            result = service.check_plus_trial_eligibility("test-token")

        account = service.get_account("test-token")
        self.assertTrue(result["eligible"])
        self.assertTrue(result["team_eligible"])
        self.assertEqual(account["session_token"], "session-secret")
        self.assertNotIn("sessionToken", account)
        self.assertTrue(account["has_plus_promo"])
        self.assertEqual(account["promo_title"], "One month free")
        self.assertTrue(account["has_team_promo"])
        self.assertEqual(account["team_promo_title"], "Try Business free for 1 month")
        self.assertEqual(account["team_promo_campaign_id"], "team-1-month-free")

    def test_failed_check_preserves_last_confirmed_result(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "refresh_token": "refresh-secret",
                    "has_plus_promo": True,
                    "promo_title": "Confirmed title",
                    "has_team_promo": True,
                    "team_promo_title": "Confirmed team title",
                }
            ]
        )
        service = AccountService(storage)

        with patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class:
            backend_class.return_value.get_trial_eligibilities.side_effect = TimeoutError(
                "upstream timeout"
            )
            with self.assertRaises(TimeoutError):
                service.check_plus_trial_eligibility("test-token")

        account = service.get_account("test-token")
        self.assertTrue(account["has_plus_promo"])
        self.assertEqual(account["promo_title"], "Confirmed title")
        self.assertTrue(account["has_team_promo"])
        self.assertEqual(account["team_promo_title"], "Confirmed team title")
        backend_class.return_value.close.assert_called_once()

    def test_successful_check_persists_pro_lite_and_generic_campaigns(self) -> None:
        storage = MemoryStorage([{"access_token": "test-token"}])
        service = AccountService(storage)

        with patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class:
            backend_class.return_value.get_trial_eligibilities.return_value = {
                "eligible": False,
                "title": "",
                "team_eligible": False,
                "team_title": "",
                "team_campaign_id": "",
                "pro_lite_eligible": True,
                "pro_lite_title": "Get Pro 100 for $20",
                "pro_lite_campaign_id": "pro-lite-20",
                "promo_campaigns": [
                    {
                        "key": "pro_lite",
                        "category": "pro_lite",
                        "id": "pro-lite-20",
                        "plan_name": "chatgptprolite",
                        "title": "Get Pro 100 for $20",
                    },
                    {
                        "key": "go",
                        "category": "go",
                        "id": "go-1-month-50-pct-off",
                        "plan_name": "chatgptgoplan",
                        "title": "Get a 50% discount on Go for 1 month",
                    },
                ],
            }
            result = service.check_plus_trial_eligibility("test-token")

        account = service.get_account("test-token")
        self.assertTrue(result["eligible"])
        self.assertFalse(result["plus_eligible"])
        self.assertTrue(result["pro_lite_eligible"])
        self.assertEqual(result["pro_lite_promo_campaign_id"], "pro-lite-20")
        self.assertTrue(account["has_pro_lite_promo"])
        self.assertEqual(account["pro_lite_promo_title"], "Get Pro 100 for $20")
        self.assertEqual(account["pro_lite_promo_campaign_id"], "pro-lite-20")
        self.assertEqual(len(account["promo_campaigns"]), 2)

    def test_fetch_remote_info_merges_piggyback_promos_and_preserves_non_expired_coupons(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "has_team_promo": True,
                    "team_promo_title": "Team 1个月免费",
                    "team_promo_campaign_id": "team-1-month-free",
                    "promo_campaigns": [
                        {
                            "key": "team-1-month-free",
                            "category": "team",
                            "id": "team-1-month-free",
                            "title": "Team 1个月免费",
                            "source": "check_coupon",
                            "expires_at": "2099-01-01T00:00:00Z",
                        },
                        {
                            "key": "plus-expired-coupon",
                            "category": "plus",
                            "id": "plus-expired-coupon",
                            "title": "Expired Coupon",
                            "source": "check_coupon",
                            "expires_at": "2020-01-01T00:00:00Z",
                        },
                        {
                            "key": "old-accounts-check",
                            "category": "go",
                            "id": "old-go",
                            "title": "Old Go",
                            "source": "accounts_check",
                        },
                    ],
                }
            ]
        )
        service = AccountService(storage)

        with patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class:
            backend_class.return_value.get_user_info.return_value = {
                "email": "user@example.com",
                "user_id": "user-1",
                "type": "free",
                "quota": 5,
                "limits_progress": [],
                "default_model_slug": "auto",
                "restore_at": None,
                "status": "正常",
                "promo_eligibility": {
                    "eligible": True,
                    "title": "Plus 1-month free",
                    "team_eligible": False,
                    "team_title": "",
                    "team_campaign_id": "",
                    "pro_lite_eligible": False,
                    "pro_lite_title": "",
                    "pro_lite_campaign_id": "",
                    "promo_campaigns": [
                        {
                            "key": "plus",
                            "category": "plus",
                            "id": "plus-1-month-free",
                            "title": "Plus 1-month free",
                            "source": "accounts_check",
                        }
                    ],
                },
            }
            updated = service.fetch_remote_info("test-token")

        self.assertIsNotNone(updated)
        self.assertNotIn("promo_eligibility", updated)
        self.assertTrue(updated["has_plus_promo"])
        self.assertEqual(updated["promo_title"], "Plus 1-month free")
        self.assertTrue(updated["has_team_promo"])
        self.assertEqual(updated["team_promo_title"], "Team 1个月免费")
        self.assertEqual(updated["team_promo_campaign_id"], "team-1-month-free")
        self.assertIsNotNone(updated["promo_checked_at"])
        ids = [c["id"] for c in updated["promo_campaigns"]]
        self.assertEqual(ids, ["plus-1-month-free", "team-1-month-free"])

    def test_check_plus_trial_eligibility_retries_once_after_401_force_refresh(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "expired-token",
                    "refresh_token": "refresh-secret",
                }
            ]
        )
        service = AccountService(storage)
        slugs = [{"slug": "plus-1-month-free", "label": "Plus 1个月免费", "enabled": True}]

        def fake_refresh(token: str, *, force: bool = False, event: str = "") -> str:
            if force:
                return service._apply_refreshed_tokens(
                    token,
                    {"access_token": "fresh-token", "refresh_token": "refresh-secret"},
                    event,
                )
            return token

        call_tokens: list[str] = []

        def make_fake_backend(token: str):
            call_tokens.append(token)
            instance = unittest.mock.MagicMock()
            if token == "expired-token":
                instance.get_trial_eligibilities.side_effect = InvalidAccessTokenError("401")
            else:
                instance.get_trial_eligibilities.return_value = {
                    "eligible": True,
                    "title": "Plus 1个月免费",
                    "team_eligible": False,
                    "team_title": "",
                    "team_campaign_id": "",
                    "pro_lite_eligible": False,
                    "pro_lite_title": "",
                    "pro_lite_campaign_id": "",
                    "promo_campaigns": [
                        {
                            "key": "plus-1-month-free",
                            "category": "plus",
                            "id": "plus-1-month-free",
                            "title": "Plus 1个月免费",
                            "source": "check_coupon",
                        }
                    ],
                }
            return instance

        with (
            patch.object(service, "refresh_access_token", side_effect=fake_refresh),
            patch("services.openai_backend_api.OpenAIBackendAPI", side_effect=make_fake_backend),
        ):
            result = service.check_plus_trial_eligibility("expired-token", coupon_slugs=slugs)

        self.assertEqual(call_tokens, ["expired-token", "fresh-token"])
        self.assertEqual(result["access_token"], "fresh-token")
        self.assertTrue(result["plus_eligible"])
        account = service.get_account("fresh-token")
        self.assertIsNotNone(account)
        self.assertTrue(account["has_plus_promo"])
        self.assertEqual(account["promo_title"], "Plus 1个月免费")

    def test_create_team_trial_checkout_uses_saved_campaign_id(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "has_team_promo": True,
                    "team_promo_campaign_id": "team-custom-promo",
                }
            ]
        )
        service = AccountService(storage)

        with patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class:
            backend_class.return_value.create_team_trial_checkout.return_value = {
                "url": "https://pay.openai.com/c/pay/cs_live_abc",
                "checkout_session_id": "cs_live_abc",
                "country": "SG",
                "currency": "USD",
                "promo_campaign_id": "team-custom-promo",
            }
            result = service.create_team_trial_checkout("test-token", workspace_name="TeamA", seat_quantity=5)

        self.assertEqual(result["url"], "https://pay.openai.com/c/pay/cs_live_abc")
        backend_class.return_value.create_team_trial_checkout.assert_called_once_with(
            workspace_name="TeamA",
            seat_quantity=5,
            currency="USD",
            promo_campaign_id="team-custom-promo",
        )
        backend_class.return_value.close.assert_called_once()

    def test_chat_usability_test_persists_independent_status(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "has_plus_promo": True,
                    "promo_title": "Confirmed title",
                    "chat_test_status": "未测试",
                }
            ]
        )
        service = AccountService(storage)

        with (
            patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class,
            patch("services.protocol.conversation.conversation_events", return_value=iter([
                {"type": "conversation.delta", "conversation_id": "conversation-1", "text": "OK"},
                {"type": "conversation.done", "conversation_id": "conversation-1", "text": "OK"},
            ])),
        ):
            result = service.test_chat_usability("test-token")

        account = service.get_account("test-token")
        self.assertEqual(result["status"], "可用")
        self.assertTrue(result["usable"])
        self.assertEqual(account["chat_test_status"], "可用")
        self.assertTrue(account["has_plus_promo"])
        self.assertEqual(account["promo_title"], "Confirmed title")
        backend_class.return_value.delete_conversation.assert_called_once_with("conversation-1")
        backend_class.return_value.close.assert_called_once()

    def test_chat_usability_failure_is_not_reported_as_usable(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "has_plus_promo": True,
                    "promo_title": "Confirmed title",
                    "chat_test_status": "可用",
                }
            ]
        )
        service = AccountService(storage)

        with (
            patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class,
            patch(
                "services.protocol.conversation.conversation_events",
                side_effect=TimeoutError("upstream timeout"),
            ),
        ):
            result = service.test_chat_usability("test-token")

        account = service.get_account("test-token")
        self.assertEqual(result["status"], "测试失败")
        self.assertIsNone(result["usable"])
        self.assertEqual(account["chat_test_status"], "测试失败")
        self.assertTrue(account["has_plus_promo"])
        self.assertEqual(account["promo_title"], "Confirmed title")
        backend_class.return_value.close.assert_called_once()

    def test_real_chat_test_keeps_conversation_and_persists_separate_status(self) -> None:
        storage = MemoryStorage(
            [
                {
                    "access_token": "test-token",
                    "has_plus_promo": True,
                    "promo_title": "Confirmed title",
                    "chat_test_status": "可用",
                    "real_chat_test_prompt_history": ["basic-01"],
                }
            ]
        )
        service = AccountService(storage)
        prompt = RealChatTestPrompt("math-01", "请计算 17 × 6，并只给出结果。")

        with (
            patch("services.account_service.choose_real_chat_test_prompt", return_value=prompt),
            patch("services.openai_backend_api.OpenAIBackendAPI") as backend_class,
            patch("services.protocol.conversation.conversation_events", return_value=iter([
                {"type": "conversation.delta", "conversation_id": "conversation-real-1", "text": "102"},
                {"type": "conversation.done", "conversation_id": "conversation-real-1", "text": "102"},
            ])) as events,
        ):
            result = service.test_real_chat("test-token")

        account = service.get_account("test-token")
        self.assertEqual(result["status"], "可用")
        self.assertTrue(result["usable"])
        self.assertEqual(result["prompt"], prompt.text)
        self.assertEqual(result["conversation_id"], "conversation-real-1")
        self.assertEqual(result["conversation_url"], "https://chatgpt.com/c/conversation-real-1")
        self.assertEqual(account["chat_test_status"], "可用")
        self.assertEqual(account["real_chat_test_status"], "可用")
        self.assertEqual(account["real_chat_test_prompt"], prompt.text)
        self.assertEqual(account["real_chat_test_prompt_history"], ["basic-01", "math-01"])
        self.assertEqual(account["real_chat_test_conversation_id"], "conversation-real-1")
        self.assertTrue(account["has_plus_promo"])
        self.assertEqual(account["promo_title"], "Confirmed title")
        events.assert_called_once()
        self.assertTrue(events.call_args.kwargs["persist_conversation"])
        backend_class.return_value.delete_conversation.assert_not_called()
        backend_class.return_value.close.assert_called_once()

    def test_real_chat_link_is_derived_from_a_safe_conversation_id(self) -> None:
        service = AccountService(
            MemoryStorage(
                [
                    {
                        "access_token": "test-token",
                        "real_chat_test_conversation_id": "conversation-safe_1",
                        "real_chat_test_conversation_url": "https://example.invalid/not-used",
                    }
                ]
            )
        )

        account = service.get_account("test-token")

        self.assertEqual(account["real_chat_test_conversation_id"], "conversation-safe_1")
        self.assertEqual(
            account["real_chat_test_conversation_url"],
            "https://chatgpt.com/c/conversation-safe_1",
        )

    def test_account_view_exposes_indicator_without_renewal_secrets(self) -> None:
        view = _account_view(
            {
                "access_token": "test-token",
                "password": "password-secret",
                "refresh_token": "refresh-secret",
                "session_token": "session-secret",
                "real_chat_test_prompt_history": ["basic-01"],
                "real_chat_test_conversation_id": "conversation-private",
                "real_chat_test_conversation_url": "https://chatgpt.com/c/conversation-private",
            }
        )

        self.assertTrue(view["has_auto_renewal"])
        self.assertNotIn("password", view)
        self.assertNotIn("refresh_token", view)
        self.assertNotIn("session_token", view)
        self.assertNotIn("real_chat_test_prompt_history", view)
        self.assertNotIn("real_chat_test_conversation_id", view)
        self.assertEqual(view["real_chat_test_conversation_url"], "https://chatgpt.com/c/conversation-private")

    def test_session_import_payload_adds_renewal_credential_to_existing_account(self) -> None:
        service = AccountService(MemoryStorage([{"access_token": "test-token"}]))

        result = service.add_account_items(
            [{"access_token": "test-token", "session_token": "session-secret"}]
        )

        account = service.get_account("test-token")
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(account["session_token"], "session-secret")
        self.assertTrue(_account_view(account)["has_auto_renewal"])

    def test_session_import_merges_rotated_token_for_same_user(self) -> None:
        service = AccountService(
            MemoryStorage(
                [
                    {
                        "access_token": "old-token",
                        "user_id": "user-123",
                        "email": "person@example.com",
                        "quota": 9,
                        "success": 4,
                        "has_plus_promo": True,
                        "promo_title": "Confirmed trial",
                        "chat_test_status": "可用",
                        "created_at": "2025-01-02 03:04:05",
                    }
                ]
            )
        )

        result = service.add_account_items(
            [
                {
                    "access_token": "rotated-token",
                    "session_token": "new-session-secret",
                    "user_id": "user-123",
                    "email": "person@example.com",
                    "merge_by_user_id": True,
                }
            ]
        )

        accounts = service.list_accounts()
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["merged"], 1)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["access_token"], "rotated-token")
        self.assertEqual(accounts[0]["session_token"], "new-session-secret")
        self.assertEqual(accounts[0]["quota"], 9)
        self.assertTrue(accounts[0]["has_plus_promo"])
        self.assertEqual(accounts[0]["promo_title"], "Confirmed trial")
        self.assertEqual(accounts[0]["chat_test_status"], "可用")
        self.assertTrue(_account_view(accounts[0])["has_auto_renewal"])

    def test_same_user_id_is_not_merged_without_session_import_marker(self) -> None:
        service = AccountService(
            MemoryStorage([{"access_token": "old-token", "user_id": "user-123"}])
        )

        result = service.add_account_items(
            [{"access_token": "second-token", "user_id": "user-123"}]
        )

        self.assertEqual(result["added"], 1)
        self.assertEqual(result["merged"], 0)
        self.assertEqual(len(service.list_accounts()), 2)

    def test_session_reimport_consolidates_existing_same_user_duplicate(self) -> None:
        service = AccountService(
            MemoryStorage(
                [
                    {
                        "access_token": "old-token",
                        "user_id": "user-123",
                        "quota": 7,
                        "has_plus_promo": True,
                    },
                    {
                        "access_token": "rotated-token",
                        "user_id": "user-123",
                        "session_token": "previous-session-secret",
                        "refresh_token": "refresh-secret",
                    },
                ]
            )
        )

        result = service.add_account_items(
            [
                {
                    "access_token": "rotated-token",
                    "session_token": "new-session-secret",
                    "user_id": "user-123",
                    "merge_by_user_id": True,
                }
            ]
        )

        accounts = service.list_accounts()
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["merged"], 1)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["access_token"], "rotated-token")
        self.assertEqual(accounts[0]["session_token"], "new-session-secret")
        self.assertEqual(accounts[0]["refresh_token"], "refresh-secret")
        self.assertEqual(accounts[0]["quota"], 7)
        self.assertTrue(accounts[0]["has_plus_promo"])


class AccountRouteAuthenticationTests(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()
        app.include_router(create_router())
        self.client = TestClient(app)

    def test_account_list_rejects_unauthenticated_requests(self) -> None:
        response = self.client.get("/api/accounts")

        self.assertEqual(response.status_code, 401)

    def test_eligibility_check_rejects_unauthenticated_requests(self) -> None:
        response = self.client.post(
            "/api/accounts/plus-trial-eligibility",
            json={"access_tokens": ["test-token"]},
        )

        self.assertEqual(response.status_code, 401)

    def test_chat_usability_check_rejects_unauthenticated_requests(self) -> None:
        response = self.client.post(
            "/api/accounts/chat-usability",
            json={"access_tokens": ["test-token"]},
        )

        self.assertEqual(response.status_code, 401)

    def test_real_chat_test_rejects_unauthenticated_requests(self) -> None:
        response = self.client.post(
            "/api/accounts/real-chat-test",
            json={"access_tokens": ["test-token"]},
        )

        self.assertEqual(response.status_code, 401)

    def test_team_trial_checkout_rejects_unauthenticated_requests(self) -> None:
        response = self.client.post(
            "/api/accounts/team-trial-checkout",
            json={"access_token": "test-token"},
        )

        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
