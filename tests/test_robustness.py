"""Störfälle: Gerät nicht zurück, Mail schlägt fehl, Datenbank fällt mitten im Vorgang aus."""
from datetime import timedelta
from decimal import Decimal

import pytest

from app import create_app
from app.config import AppConfig
from app.domain.errors import DomainError, NotAvailable
from app.domain.models import Customer, DeviceType, Hub, RentalType, ReservationStatus as S
from app.repository.memory_repo import InMemoryRepository
from app.services.events import RecordingPublisher
from app.services.rentals import RentalService

from .conftest import berlin, make_device

NOW = berlin(2026, 11, 23, 12)
START = berlin(2026, 11, 24, 10)
FAR = berlin(2026, 11, 30, 10)
FOUR = RentalType.FOUR_HOURS


@pytest.fixture
def env(rules):
    repo = InMemoryRepository()
    repo.hubs["h1"] = Hub("h1", "Hub Neukölln", "Karl-Marx-Str. 1, Berlin")
    repo.device_types["t1"] = DeviceType("t1", "Akku-Bohrhammer", "Bohren", Decimal("20.00"))
    repo.devices["d1"] = make_device("d1", "t1", "h1", locker=1)
    repo.customers["c1"] = Customer("c1", "erste@example.com", "Erste Person")
    repo.customers["c2"] = Customer("c2", "zweite@example.com", "Zweite Person", strikes=1, clean_streak=3)
    pub = RecordingPublisher()
    return RentalService(repo, rules, pub), repo, pub


def book(svc, customer, start, now=NOW):
    return svc.book(customer, "t1", "h1", FOUR, start, now, binding_accepted=True).reservation


def overdue_with_next_booking(svc):
    """c1 hat d1 abgeholt und nicht zurückgebracht, c2 hat danach gebucht."""
    first = book(svc, "c1", START)
    second = book(svc, "c2", START + timedelta(hours=6))
    svc.pick_up("h1", first.pin, START)
    return first, second


# --- 1. Gerät nicht zurückgegeben ---------------------------------------------------

def test_overdue_device_is_not_offered_until_returned(env):
    svc, repo, _ = env
    first = book(svc, "c1", START)
    svc.pick_up("h1", first.pin, START)
    late = START + timedelta(hours=7)
    new_start = START + timedelta(hours=9)

    assert svc.quote("t1", "h1", FOUR, new_start, late).free_devices == 0
    assert svc.catalog(late)[0].free_total == 0
    with pytest.raises(NotAvailable):
        book(svc, "c2", new_start, late)

    svc.return_item(first.id, late)
    assert svc.quote("t1", "h1", FOUR, new_start, late).free_devices == 1


def test_rental_in_progress_still_allows_later_booking(env):
    svc, *_ = env
    first = book(svc, "c1", START)
    svc.pick_up("h1", first.pin, START)
    assert svc.quote("t1", "h1", FOUR, START + timedelta(hours=6), START + timedelta(hours=1)).free_devices == 1


def test_pickup_refused_when_locker_is_empty(env):
    svc, repo, _ = env
    _, second = overdue_with_next_booking(svc)
    with pytest.raises(DomainError, match="noch nicht zurück"):
        svc.pick_up("h1", second.pin, second.start_at)
    assert repo.get_reservation(second.id).status is S.CONFIRMED


def test_pickup_switches_to_free_device_of_same_type(env):
    svc, repo, _ = env
    _, second = overdue_with_next_booking(svc)
    repo.devices["d2"] = make_device("d2", "t1", "h1", locker=2)
    res = svc.pick_up("h1", second.pin, second.start_at)
    assert res.extra["locker_number"] == 2
    assert repo.get_reservation(second.id).device_id == "d2"


@pytest.mark.parametrize("returned_during_window", [False, True])
def test_no_strike_when_device_was_missing(env, returned_during_window):
    svc, repo, _ = env
    first, second = overdue_with_next_booking(svc)
    if returned_during_window:
        svc.return_item(first.id, second.start_at + timedelta(hours=1))
    res = svc.mark_no_show(second.id, second.start_at + timedelta(hours=3))
    assert res.changed and res.reservation.status is S.CANCELLED_AUTO
    assert res.extra["event"] == "reservation.unavailable"
    assert repo.customers["c2"].strikes == 1 and repo.fees == []


def test_late_cancel_is_free_while_device_is_missing(env):
    svc, repo, _ = env
    _, second = overdue_with_next_booking(svc)
    late = second.start_at - timedelta(hours=1)
    (item,) = svc.account_overview("c2", late).active
    assert item.cancellation.free_of_charge
    res = svc.cancel_by_customer(second.id, "c2", late)
    assert res.extra["free_of_charge"] and repo.customers["c2"].strikes == 1


def test_no_strike_exemption_after_punctual_return(env):
    svc, repo, _ = env
    first, second = overdue_with_next_booking(svc)
    svc.return_item(first.id, first.end_at)
    res = svc.mark_no_show(second.id, second.start_at + timedelta(hours=3))
    assert res.reservation.status is S.NO_SHOW and repo.customers["c2"].strikes == 2


# --- 2. Erinnerungsmail -------------------------------------------------------------

def test_reminder_is_repeated_until_delivery_is_reported(env):
    svc, repo, _ = env
    rid = svc.book("c1", "t1", "h1", FOUR, FAR, NOW).reservation.id
    t = FAR - timedelta(hours=47)
    assert svc.send_reminder(rid, t).changed
    assert repo.get_reservation(rid).reminder_sent_at is None  # nur vorbereitet
    assert not svc.send_reminder(rid, t + timedelta(minutes=1)).changed  # Versand läuft noch

    retry = svc.send_reminder(rid, t + timedelta(minutes=10))
    assert retry.changed and retry.token

    done = t + timedelta(minutes=11)
    assert svc.reminder_delivered(rid, done).changed
    assert repo.get_reservation(rid).reminder_sent_at == done
    assert not svc.reminder_delivered(rid, done).changed
    assert not svc.send_reminder(rid, t + timedelta(hours=2)).changed


def test_delivery_report_without_prepared_reminder_changes_nothing(env):
    svc, repo, _ = env
    rid = svc.book("c1", "t1", "h1", FOUR, FAR, NOW).reservation.id
    assert not svc.reminder_delivered(rid, NOW).changed
    assert repo.get_reservation(rid).reminder_sent_at is None


# --- 3. Ausfall mitten im Verstoß ---------------------------------------------------

def fail_once(repo, name, after_write):
    original = getattr(repo, name)

    def broken(*args):
        setattr(repo, name, original)
        if after_write:
            original(*args)
        raise ConnectionError("Airtable nicht erreichbar")

    setattr(repo, name, broken)


@pytest.mark.parametrize("after_write", [False, True])
@pytest.mark.parametrize("step", ["add_strike_event", "update_customer", "add_fee"])
@pytest.mark.parametrize("action", ["no_show", "late_cancel"])
def test_violation_is_completed_exactly_once_after_failure(env, action, step, after_write):
    svc, repo, _ = env
    r = book(svc, "c2", START)

    def run():
        if action == "no_show":
            return svc.mark_no_show(r.id, START + timedelta(hours=3))
        return svc.cancel_by_customer(r.id, "c2", START - timedelta(hours=1))

    fail_once(repo, step, after_write)
    with pytest.raises(ConnectionError):
        run()
    assert repo.get_reservation(r.id).status is S.CONFIRMED  # der nächste Lauf findet sie wieder

    res = run()
    assert res.changed and res.fee == Decimal("10.00")
    assert repo.customers["c2"].strikes == 2 and repo.customers["c2"].clean_streak == 0
    assert len(repo.strike_events) == 1 and [f.amount for f in repo.fees] == [Decimal("10.00")]


def test_one_reservation_never_gives_two_strikes(env):
    svc, repo, _ = env
    r = book(svc, "c2", START)
    fail_once(repo, "update_reservation", after_write=False)
    with pytest.raises(ConnectionError):
        svc.cancel_by_customer(r.id, "c2", START - timedelta(hours=1))
    svc.mark_no_show(r.id, START + timedelta(hours=3))  # Kunde hat es nicht noch einmal versucht
    assert repo.customers["c2"].strikes == 2 and len(repo.strike_events) == len(repo.fees) == 1


def test_failing_event_log_does_not_lose_the_result(env):
    svc, repo, _ = env
    r = book(svc, "c2", START)

    def broken(_):
        raise ConnectionError("Airtable nicht erreichbar")

    repo.add_event_log = broken
    assert svc.mark_no_show(r.id, START + timedelta(hours=3)).changed


# --- 4. Login-Sperre ----------------------------------------------------------------

@pytest.fixture
def web():
    repo, t = InMemoryRepository(), [NOW]
    app = create_app(AppConfig(secret_key="t"), repo=repo, publisher=RecordingPublisher(), clock=lambda: t[0])
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    hub = app.extensions["hubrent"]
    for name in ("a", "b"):
        hub.accounts.register(f"{name}@example.com", name, "richtig-lang", True, NOW)
    return app.test_client(), t


def login(client, email, password="falsch", ip="10.0.0.1"):
    return client.post("/login", data={"email": email, "password": password}, environ_base={"REMOTE_ADDR": ip})


def test_login_locks_after_five_failures_and_recovers(web):
    client, t = web
    assert [login(client, "a@example.com").status_code for _ in range(5)] == [400] * 5
    blocked = login(client, " A@example.com ", "richtig-lang")
    assert blocked.status_code == 429 and "Zu viele Fehlversuche" in blocked.get_data(as_text=True)

    t[0] += timedelta(minutes=5)
    assert login(client, "a@example.com", "richtig-lang").status_code == 302


def test_login_lock_does_not_hit_other_accounts_or_addresses(web):
    client, _ = web
    for _ in range(5):
        login(client, "a@example.com")
    assert login(client, "a@example.com", ip="10.0.0.2").status_code == 400
    assert login(client, "b@example.com", "richtig-lang").status_code == 302


def test_login_limits_one_address_trying_many_accounts(web):
    client, _ = web
    codes = [login(client, f"kunde{i}@example.com").status_code for i in range(21)]
    assert codes == [400] * 20 + [429]


def test_terminal_promise_of_free_cancellation_holds_immediately(env):
    svc, repo, _ = env
    first = book(svc, "c1", START)
    second = book(svc, "c2", first.end_at + timedelta(hours=1))
    svc.pick_up("h1", first.pin, START)
    second.start_at = first.end_at + timedelta(minutes=30)  # dichtester erlaubter Abstand: nur der Puffer
    repo.update_reservation(second)
    early = first.end_at + timedelta(minutes=5)
    with pytest.raises(DomainError, match="kostenlos stornieren"):
        svc.pick_up("h1", second.pin, early)
    assert svc.cancel_by_customer(second.id, "c2", early).extra["free_of_charge"]
