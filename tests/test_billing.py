import json

from ctxmage import billing, savings
from ctxmage.savings import SessionSavings


def _home(tmp_path, claude=None, codex=None):
    if claude is not None:
        (tmp_path / ".claude.json").write_text(json.dumps(claude))
    if codex is not None:
        (tmp_path / ".codex").mkdir()
        (tmp_path / ".codex" / "auth.json").write_text(json.dumps(codex))
    return tmp_path


def test_claude_subscription_login(tmp_path):
    home = _home(tmp_path, {"oauthAccount": {"billingType": "stripe_subscription", "hasExtraUsageEnabled": True}})
    assert billing.detect("auto", "claude", env={}, home=home) == billing.Plan("subscription", extra_usage=True)


def test_api_key_in_environment_means_per_token(tmp_path):
    home = _home(tmp_path, {"oauthAccount": {"billingType": "stripe_subscription"}})
    assert billing.detect("auto", "claude", env={"ANTHROPIC_API_KEY": "k"}, home=home).kind == "api"
    assert billing.detect("auto", "claude", env={"CLAUDE_CODE_USE_BEDROCK": "1"}, home=home).kind == "api"


def test_builder_key_from_ctxmage_env_file_is_not_claude_codes(tmp_path, monkeypatch):
    home = _home(tmp_path, {"oauthAccount": {"billingType": "stripe_subscription"}})
    monkeypatch.setattr(billing, "ENV_FILE_KEYS", {"ANTHROPIC_API_KEY"})
    assert billing.detect("auto", "claude", env={"ANTHROPIC_API_KEY": "k"}, home=home).kind == "subscription"


def test_unreadable_or_unexpected_login_is_unknown(tmp_path):
    assert billing.detect("auto", "claude", env={}, home=tmp_path).kind == "unknown"
    home = _home(tmp_path, {"oauthAccount": {"billingType": "something_new"}})
    assert billing.detect("auto", "claude", env={}, home=home).kind == "unknown"


def test_codex_auth_mode(tmp_path):
    assert billing.detect("auto", "codex", env={}, home=_home(tmp_path, codex={"auth_mode": "chatgpt"})).kind == "subscription"
    (tmp_path / ".codex" / "auth.json").write_text(json.dumps({"auth_mode": "apikey"}))
    assert billing.detect("auto", "codex", env={}, home=tmp_path).kind == "api"


def test_config_overrides_detection(tmp_path):
    home = _home(tmp_path, {"oauthAccount": {"billingType": "stripe_subscription"}})
    assert billing.detect("api", "claude", env={}, home=home).kind == "api"


def test_headline_in_the_users_terms():
    rows = [SessionSavings(session="s", from_session="o", calls=3, usd_actual=10.0, usd_without=15.0)]
    assert savings.headline(rows, "in this session", billing.Plan("api")) == \
        "ctxmage saved $5.00 in this session (33% less than without it)."
    sub = savings.headline(rows, "in this session", billing.Plan("subscription", extra_usage=True))
    assert sub.startswith("ctxmage used about 33% less of your plan's usage in this session, so roughly 1.5x")
    assert "$10.00 instead of $15.00" in sub and "extra usage" in sub
    unknown = savings.headline(rows, "in this session", billing.Plan())
    assert unknown.startswith("ctxmage saved $5.00") and "subscription plan" in unknown
