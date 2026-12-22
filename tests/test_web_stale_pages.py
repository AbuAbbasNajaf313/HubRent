"""Fehler, die erst im echten Browser auffallen: offene Seiten, abgelaufene Sitzungen, Doppelklicks.

Das Verhalten der Skripte selbst lässt sich hier nicht ausführen. Dafür wird geprüft,
dass die nötigen Bausteine in den Seiten stehen.
"""
from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from app.domain.models import ReservationStatus as S
from app.seed_data import DEMO_PASSWORD
from tests.conftest import berlin
from tests.test_web import book, booked_token, client, ctx, lena, login, type_and_hub  # noqa: F401


# --- Abgelaufene Sitzung: nie auf Adressen umleiten, die nur POST können ------------------

@pytest.mark.parametrize("path", ["/konto/reservierung/x/stornieren", "/konto/reservierung/x/bestaetigen", "/logout"])
def test_login_after_expired_session_lands_on_a_real_page(client, ctx, path):
    r = client.post(path)
    target = parse_qs(urlsplit(r.headers["Location"]).query).get("next", [""])[0]
    r = client.post("/login", data={"email": lena(ctx), "password": DEMO_PASSWORD, "next": target})
    assert client.get(r.headers["Location"]).status_code == 200


def test_expired_session_while_booking_returns_to_device_with_selection(client, ctx):
    type_id, hub_id = type_and_hub(ctx[1])
    r = book(client, ctx[1], rental_type="DAY", days="3")
    target = parse_qs(urlsplit(r.headers["Location"]).query)["next"][0]
    r = client.post("/login", data={"email": lena(ctx), "password": DEMO_PASSWORD, "next": target})
    assert r.headers["Location"].startswith(f"/geraete/{type_id}?")
    html = client.get(r.headers["Location"]).get_data(as_text=True)
    assert re.search(r'<input checked[^>]*value="DAY"', html) and 'value="2026-11-30T10:00"' in html


@pytest.mark.parametrize("path", ["/buchen", "/konto/reservierung/x/stornieren", "/logout"])
def test_csrf_error_returns_to_the_page_the_form_was_on(ctx, path):
    ctx[0].config["WTF_CSRF_ENABLED"] = True
    c = ctx[0].test_client()
    r = c.post(path, headers={"Referer": "http://localhost/geraete/type-BH?hub=hub-NK"})
    assert r.headers["Location"] == "/geraete/type-BH?hub=hub-NK"
    r = c.post(path, headers={"Referer": "https://boese.example/geraete"})
    assert r.headers["Location"] == "/"


def test_terminal_stays_on_terminal_after_csrf_error(ctx):
    ctx[0].config["WTF_CSRF_ENABLED"] = True
    r = ctx[0].test_client().post("/terminal/hub-NK/abholen", data={"pin": "123456"})
    assert r.status_code == 400 and "Sitzung abgelaufen" in r.get_data(as_text=True)


# --- Eingaben nicht verlieren ---------------------------------------------------------------

def test_failed_booking_keeps_the_selection(client, ctx):
    login(client, lena(ctx))
    r = book(client, ctx[1], rental_type="DAY", days="3", start="2026-11-24T10:00")  # Haken fehlt
    html = client.get(r.headers["Location"]).get_data(as_text=True)
    assert re.search(r'<input checked[^>]*value="DAY"', html)
    assert 'value="2026-11-24T10:00"' in html and re.search(r'name="days"[^>]*value="3"', html)


def test_selection_from_url_is_checked(client, ctx):
    html = client.get("/geraete/type-BH?rental_type=QUATSCH&days=abc&start=2020-01-01T10:00&hub=weg").get_data(as_text=True)
    assert re.search(r'<input checked[^>]*value="FOUR_HOURS"', html)
    assert 'value="2020-01-01T10:00"' not in html and 'value="abc"' not in html


# --- Stornieren: Es gilt, was die Seite versprochen hat --------------------------------------

def confirmed_reservation(client, ctx):
    login(client, lena(ctx))
    book(client, ctx[1])
    rid = next(iter(ctx[1].reservations))
    client.post(f"/konto/reservierung/{rid}/bestaetigen")
    return rid


def test_free_cancel_button_never_causes_a_strike_later(client, ctx):
    rid = confirmed_reservation(client, ctx)
    for page in ("/konto", f"/konto/reservierung/{rid}"):
        assert 'name="kostenlos"' in client.get(page).get_data(as_text=True)
    ctx[2].t = berlin(2026, 11, 30, 2)  # Seite blieb offen, Frist ist vorbei
    assert 'name="kostenlos"' not in client.get("/konto").get_data(as_text=True)

    r = client.post(f"/konto/reservierung/{rid}/stornieren", data={"kostenlos": "1"}, follow_redirects=True)
    assert "nicht mehr kostenlos" in r.get_data(as_text=True)
    assert ctx[1].reservations[rid].status is S.CONFIRMED and not ctx[1].strike_events

    client.post(f"/konto/reservierung/{rid}/stornieren")  # jetzt bewusst mit Strike
    assert ctx[1].reservations[rid].status is S.CANCELLED_BY_CUSTOMER and len(ctx[1].strike_events) == 1


def test_free_cancel_link_never_causes_a_strike_later(client, ctx):
    token = booked_token(client, ctx)
    client.post(f"/r/{token}/bestaetigen")
    assert 'name="kostenlos"' in client.get(f"/r/{token}/stornieren").get_data(as_text=True)
    ctx[2].t = berlin(2026, 11, 30, 2)
    html = client.post(f"/r/{token}/stornieren", data={"kostenlos": "1"}).get_data(as_text=True)
    assert "Trotzdem stornieren" in html and 'name="kostenlos"' not in html
    assert not ctx[1].strike_events
    client.post(f"/r/{token}/stornieren")
    assert len(ctx[1].strike_events) == 1


# --- Skripte im Formular und Terminal ----------------------------------------------------------

def test_quote_is_loaded_after_the_browser_restored_the_form(client):
    html = client.get("/geraete/type-BH").get_data(as_text=True)
    trigger = re.search(r'hx-trigger="([^"]*)"', html).group(1)
    assert trigger.startswith("pageshow from:window,")  # auch nach "Zurück"
    assert "'days'" in trigger  # Tage laden nur bei "input" neu, sonst ginge der Haken verloren
    assert "control.disabled = el.hidden" in html  # versteckte Felder blockieren das Absenden nicht


@pytest.mark.parametrize("path", ["/geraete/type-BH", "/terminal/hub-NK"])
def test_forms_can_only_be_sent_once(client, path):
    assert "data-submit-once" in client.get(path).get_data(as_text=True)


def test_locked_terminal_unlocks_itself(client, ctx):
    for _ in range(5):
        client.post("/terminal/hub-NK/abholen", data={"pin": "000000"})
    ctx[2].t += timedelta(seconds=20)
    r = client.post("/terminal/hub-NK/abholen", data={"pin": "000000"})
    assert r.status_code == 429
    assert '<meta http-equiv="refresh" content="40;url=/terminal/hub-NK?modus=abholen">' in r.get_data(as_text=True)


def test_terminal_clock_shows_hub_time(client):
    """Die Zeiten der Buchung sind Berliner Zeit, auch wenn der Rechner anders eingestellt ist."""
    assert 'timeZone: "Europe/Berlin"' in client.get("/terminal/hub-NK").get_data(as_text=True)


def test_quote_request_does_not_put_csrf_token_into_the_url(client):
    assert 'hx-params="not csrf_token"' in client.get("/geraete/type-BH").get_data(as_text=True)
