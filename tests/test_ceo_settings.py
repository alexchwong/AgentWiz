"""CEO settings: the private .env store, the bulk API, persistence across restart and role-aware dispatch."""
from __future__ import annotations

import stat

import pytest

from agentwiz import ceo_settings, server_config
from agentwiz.tutorial_support import backend
from conftest import failure_of
from test_company import company_client, create, settled  # noqa: F401,F811

KEY = "OPENROUTER_API_KEY=sk-or-v1-synthetic-key\n"


def rows(model="vendor/model", source="openrouter", cls="Standard"):
    return [{"role": role, "source": source, "model": f"{model}-{role}", "class": cls} for role in ceo_settings.ROLES]


def private(tmp_path, text):
    path = tmp_path / ".env"
    path.write_bytes(text.encode())
    path.chmod(0o600)
    return path


def config(**kwargs):
    return ceo_settings.validate_rows(rows(**kwargs), 7, 120)


def test_save_keeps_key_comments_and_defaults_byte_for_byte(tmp_path):
    text = (KEY + "# my notes\nEXTRA=1\r\nAGENTWIZ_CEO_DEFAULT_FAST_SOURCE=openrouter\n"
            "AGENTWIZ_CEO_DEFAULT_FAST_MODEL=\"my model\"\nAGENTWIZ_CEO_DEFAULT_FAST_CLASS=Strong\n")
    path = private(tmp_path, text)
    store = ceo_settings.Store(path)
    before = store.read()
    revision = store.write(config(), before.revision)
    data = path.read_bytes().decode()
    assert data.startswith(text) and revision == store.read().revision
    assert "AGENTWIZ_CEO_SAVED_FAST_MODEL=vendor/model-fast\n" in data
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # A second save rewrites SAVED lines in place and never touches the DEFAULT lines.
    after = store.read()
    store.write(ceo_settings.validate_rows(rows("other/model"), 3, 60), after.revision)
    again = path.read_bytes().decode()
    assert again.count("AGENTWIZ_CEO_SAVED_FAST_MODEL") == 1 and "other/model-fast" in again
    assert again.startswith(text)
    assert server_config.openrouter_file_key(path) == "sk-or-v1-synthetic-key"


def test_resolution_saved_then_default_then_shipped(tmp_path):
    path = private(tmp_path, KEY + "AGENTWIZ_CEO_DEFAULT_FAST_SOURCE=lmstudio\n"
                   "AGENTWIZ_CEO_DEFAULT_FAST_MODEL=\"a b\"\nAGENTWIZ_CEO_DEFAULT_FAST_CLASS=Limited\n"
                   "AGENTWIZ_CEO_DEFAULT_SECONDS=42\n")
    store = ceo_settings.Store(path)
    shipped = {role: ("openrouter", f"ship/{role}") for role in ceo_settings.ROLES}
    effective, defaults = ceo_settings.resolve(store.read(), shipped)
    assert effective.rows[0].model == "a b" and effective.rows[0].source == "lmstudio" and effective.seconds == 42
    assert effective.rows[1].model == "ship/chat_reader" and effective.attempts == 12
    store.write(config(), store.read().revision)
    effective, defaults = ceo_settings.resolve(store.read(), shipped)
    assert effective.rows[0].model == "vendor/model-fast" and effective.seconds == 120
    assert defaults.rows[0].model == "a b" and defaults.seconds == 42       # Save never changed the defaults


@pytest.mark.parametrize("text, detail", [
    ("AGENTWIZ_CEO_SAVED_FAST_SOURCE=openrouter\nAGENTWIZ_CEO_SAVED_FAST_SOURCE=openrouter\n", "repeats"),
    ("AGENTWIZ_CEO_SAVED_FAST_SOURCE=nowhere\n", "invalid value"),
    ("AGENTWIZ_CEO_SAVED_FAST_EXTRA=1\n", "unknown"),
    ("AGENTWIZ_CEO_SAVED_ATTEMPTS=99\n", "invalid value"),
    ("rm -rf /\n", "NAME=value"),
])
def test_invalid_file_refuses_save_without_changes(tmp_path, text, detail):
    path = private(tmp_path, KEY + text)
    store = ceo_settings.Store(path)
    loaded = store.read()
    assert loaded.problem == "env_invalid" and detail in loaded.detail
    with pytest.raises(ceo_settings.EnvError) as refused:
        store.write(config(), loaded.revision)
    assert refused.value.code == "env_invalid" and path.read_text() == KEY + text


def test_permissions_symlinks_and_external_edits(tmp_path):
    path = private(tmp_path, KEY)
    store = ceo_settings.Store(path)
    path.chmod(0o644)
    assert store.read().problem == "env_not_private"
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    assert ceo_settings.Store(link).read().problem == "env_not_private"
    assert ceo_settings.Store(path, forbidden_roots=(tmp_path,)).read().problem == "env_forbidden_location"
    stale = store.read().revision
    path.write_text(KEY + "# edited elsewhere\n")
    with pytest.raises(ceo_settings.EnvError) as changed:
        store.write(config(), stale)
    assert changed.value.code == "ceo_settings_changed" and "edited elsewhere" in path.read_text()


def test_missing_file_is_created_private_and_key_still_loads(tmp_path):
    path = tmp_path / "agentwiz" / ".env"
    store = ceo_settings.Store(path)
    store.write(config(), store.read().revision)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert server_config.openrouter_file_key(path) is None            # no key line: nothing is invented
    assert not [item for item in path.parent.iterdir() if item.name != ".env"]


@pytest.mark.parametrize("bad", [
    {"rows": rows()[:5]}, {"attempts": 0}, {"attempts": 21}, {"seconds": 1801}, {"seconds": True},
])
def test_validation_rejects_incomplete_drafts(bad):
    body = {"rows": rows(), "attempts": 5, "seconds": 5, **bad}
    with pytest.raises(ceo_settings.EnvError):
        ceo_settings.validate_rows(body["rows"], body["attempts"], body["seconds"])
    mixed = rows()
    mixed[1] = {**mixed[0], "role": "chat_reader", "class": "Strong"}
    with pytest.raises(ceo_settings.EnvError) as conflict:
        ceo_settings.validate_rows(mixed, 5, 5)
    assert conflict.value.code == "class_conflict"


def env_file(child):
    return child.state.env_path


def save(company, settings, rows_, **limits):
    return company("settings", {"expected_revision": settings["revision"], "rows": rows_,
                                "attempts": limits.get("attempts", settings["attempts"]),
                                "seconds": limits.get("seconds", settings["seconds"])})


def test_bulk_save_persists_across_restart_and_defaults_stay_separate(company_client):
    child, company = company_client
    child.state.env_path.write_text("")
    child.state.env_path.chmod(0o600)
    first = company("settings")
    assert [row["role"] for row in first["rows"]] == list(ceo_settings.ROLES) and first["read_only"] is None
    draft = rows("tutorial", cls="Strong")
    draft[0]["model"] = "tutorial/company"
    saved = save(company, first, draft, attempts=9, seconds=90)
    assert saved["attempts"] == 9 and saved["seconds"] == 90 and saved["rows"][3]["model"] == "tutorial-reasoning"
    assert saved["defaults"]["attempts"] == 12                     # defaults come from the file, not from Save
    text = env_file(child).read_text()
    assert "AGENTWIZ_CEO_SAVED_REASONING_MODEL=tutorial-reasoning" in text and "SAVED_ATTEMPTS=9" in text
    assert "AGENTWIZ_CEO_DEFAULT" not in text
    # A new process reads the same values from the file.
    from agentwiz.company import Company
    reborn = Company(child.state)
    assert reborn.settings()["rows"] == saved["rows"] and reborn.settings()["seconds"] == 90


def test_consecutive_saves_and_genuine_conflict(company_client):
    child, company = company_client
    current = company("settings")
    plain = [{k: row[k] for k in ("role", "source", "model", "class")} for row in current["rows"]]
    for cls in ("Strong", "Limited", "Standard"):
        plain = [{**row, "class": cls} for row in plain]
        updated = save(company, current, plain)
        assert updated["revision"] != current["revision"]
        current = updated                                           # no stale_revision between saves
    again = failure_of(lambda: company("settings", {"expected_revision": "ceo-" + "0" * 24, "rows": plain,
                                                    "attempts": 12, "seconds": 300}))
    assert again.status == 409 and again.body["code"] == "ceo_settings_changed"
    assert company("settings")["revision"] == current["revision"]   # nothing overwritten


def test_local_rows_are_stored_but_never_dispatched(company_client):
    child, company = company_client
    current = company("settings")
    draft = [{k: row[k] for k in ("role", "source", "model", "class")} for row in current["rows"]]
    draft[4] = {**draft[4], "source": "lmstudio", "model": "local-coder", "class": "Limited"}
    saved = save(company, current, draft)
    assert saved["eligibility"]["chat_code"] == {"eligible": False, "reason": "local_route_unavailable", "route": None}
    assert saved["eligibility"]["fast"]["eligible"] is True
    intake = company("intakes", {"conversation": company.conversation(), "policy": "E"})
    assert intake["id"]


def test_plan_and_report_use_their_role_models(company_client, monkeypatch):
    child, company = company_client
    current = company("settings")
    draft = [{**{k: row[k] for k in ("role", "source", "class")}, "model": "tutorial/company"} for row in current["rows"]]
    save(company, current, draft)
    seen = []
    real = child.state.ceo_snapshot

    def spy(role, model):
        seen.append(role)
        return real(role, model)

    monkeypatch.setattr(child.state, "ceo_snapshot", spy)
    body = create(company, "E")
    run = company("runs", body)
    assert settled(company, run)["outcome"] == "complete"
    assert {"fast", "reasoning", "chat_writer"} <= set(seen)


def test_save_is_refused_while_a_run_is_active_and_after_start_settings_change(company_client, monkeypatch):
    import threading
    child, company = company_client
    hold = threading.Event()
    real = backend.company_reply
    monkeypatch.setattr(backend, "company_reply", lambda messages: (hold.wait(10), real(messages))[1])
    body = create(company)
    current = company("settings")
    plain = [{k: row[k] for k in ("role", "source", "model", "class")} for row in current["rows"]]
    run = company("runs", body)
    try:
        refused = failure_of(lambda: save(company, current, plain))
        assert refused.body["code"] == "ceo_settings_busy"
    finally:
        hold.set()
    settled(company, run)
    stale = create(company)
    updated = save(company, current, plain, attempts=3)
    assert updated["attempts"] == 3
    assert failure_of(lambda: company("runs", stale)).body["code"] in ("not_found", "intake_unavailable")
    assert create(company)["intake_id"] != stale["intake_id"]
