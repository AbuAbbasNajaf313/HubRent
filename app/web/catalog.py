"""Startseite, Gerätekatalog, Detailseite mit Live-Preis und Buchung."""
from __future__ import annotations

from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from wtforms.fields.choices import SelectChoice

from app.domain.errors import DomainError
from app.domain.models import RentalType
from app.domain.pricing import next_possible_start, upcoming_weekend_starts
from app.repository.airtable_schema import CATEGORIES

from . import customer, hubrent, local_day, now
from .forms import BookingForm

bp = Blueprint("catalog", __name__)


@bp.route("/")
def index():
    return render_template("index.html")


@bp.route("/geraete")
def devices():
    hub_id = request.args.get("hub") or None
    category = request.args.get("kategorie") or None
    entries = hubrent().rentals.catalog(now(), hub_id=hub_id, category=category)
    return render_template(
        "catalog/list.html",
        entries=entries,
        hubs=hubrent().repo.list_hubs(),
        categories=CATEGORIES,
        selected_hub=hub_id,
        selected_category=category,
    )


def _booking_form(device_type_id: str, data=None) -> BookingForm:
    """Formular mit Hub-Auswahl, Startvorschlag und den nächsten Wochenenden."""
    rules = hubrent().config.rules
    # Das HTMX-Partial ist ein GET ohne Wirkung und braucht kein CSRF-Token.
    form = BookingForm(formdata=data, meta={"csrf": False} if data is request.args else {})
    form.device_type_id.data = form.device_type_id.data or device_type_id
    form.hub_id.choices = [SelectChoice(h.id, h.name) for h in hubrent().repo.list_hubs() if h.active]
    form.weekend_start.choices = [
        SelectChoice(s.isoformat(), f"{local_day(s)}, 14:00 Uhr bis Mo 10:00 Uhr") for s in upcoming_weekend_starts(now(), rules)
    ]
    if not form.start.data:
        form.start.data = next_possible_start(now(), rules).strftime("%Y-%m-%dT%H:%M")
    return form


SELECTION = ("rental_type", "start", "days", "weekend_start")


def _selection_url(form: BookingForm) -> str:
    """Detailseite mit der bisherigen Auswahl, damit nach einem Fehler nichts neu eingegeben werden muss."""
    selection = {name: form[name].data for name in SELECTION if form[name].data}
    return url_for("catalog.device_detail", type_id=form.device_type_id.data, hub=form.hub_id.data, **selection)


def _apply_selection(form: BookingForm, args, min_start: str) -> None:
    """Übernimmt die Auswahl aus der Adresse. Unbrauchbare Werte fallen auf die Vorgaben zurück."""
    if args.get("hub") in {c.value for c in form.hub_id.choices}:
        form.hub_id.data = args["hub"]
    if args.get("rental_type") in {rt.value for rt in RentalType}:
        form.rental_type.data = args["rental_type"]
    if args.get("weekend_start") in {c.value for c in form.weekend_start.choices}:
        form.weekend_start.data = args["weekend_start"]
    days = args.get("days", type=int)
    if days and 1 <= days <= hubrent().config.rules.max_rental_days:
        form.days.data = days
    try:
        start = datetime.fromisoformat(args.get("start", "")).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return
    if start >= min_start:
        form.start.data = start


@bp.route("/geraete/<type_id>")
def device_detail(type_id: str):
    device_type = hubrent().repo.get_device_type(type_id)
    if device_type is None:
        abort(404)
    form = _booking_form(type_id, data=None)
    entry = next((e for e in hubrent().rentals.catalog(now()) if e.device_type.id == type_id), None)
    rules = hubrent().config.rules
    min_start = next_possible_start(now(), rules).strftime("%Y-%m-%dT%H:%M")
    if entry and entry.free_total:
        # Hub vorauswählen, an dem gerade etwas frei ist (nicht den mit dem Gerät in Wartung)
        form.hub_id.data = max(entry.free_by_hub, key=entry.free_by_hub.get)
    _apply_selection(form, request.args, min_start)
    return render_template(
        "catalog/detail.html",
        device_type=device_type,
        entry=entry,
        form=form,
        min_start=min_start,
        step_seconds=int(rules.start_granularity.total_seconds()),
        high_strikes=current_user.is_authenticated and customer().strikes >= 3,
    )


@bp.route("/api/verfuegbarkeit")
def availability():
    """HTMX-Partial: Preis, Verfügbarkeit und Hinweis auf Verbindlichkeit für die aktuelle Auswahl."""
    form = _booking_form(request.args.get("device_type_id", ""), data=request.args)
    try:
        rental_type = form.rental_type_enum()
        quote = hubrent().rentals.quote(
            form.device_type_id.data,
            form.hub_id.data,
            rental_type,
            form.start_datetime(hubrent().config.rules.timezone),
            now(),
            days=(form.days.data or 1) if rental_type is RentalType.DAY else 1,
        )
    except DomainError as exc:
        return render_template("catalog/_quote.html", error=str(exc), form=form)
    return render_template("catalog/_quote.html", quote=quote, form=form, rental_type=rental_type)


@bp.route("/buchen", methods=["POST"])
def book():
    form = _booking_form(request.form.get("device_type_id", ""), data=request.form)
    type_id = form.device_type_id.data
    if not type_id:
        abort(404)
    if not current_user.is_authenticated:  # statt @login_required: nach dem Login zurück zur Auswahl
        flash("Bitte melde dich an.", "info")
        return redirect(url_for("auth.login", next=_selection_url(form)))
    if not form.validate():
        flash(" ".join(e for errors in form.errors.values() for e in errors), "error")
        return redirect(_selection_url(form))
    try:
        rental_type = form.rental_type_enum()
        result = hubrent().rentals.book(
            customer().id,
            type_id,
            form.hub_id.data,
            rental_type,
            form.start_datetime(hubrent().config.rules.timezone),
            now(),
            days=(form.days.data or 1) if rental_type is RentalType.DAY else 1,
            binding_accepted=form.binding.data,
        )
    except DomainError as exc:  # auch NotAvailable, InvalidBookingTime
        flash(str(exc), "error")
        return redirect(_selection_url(form))
    # Post/Redirect/Get: Neu laden der Erfolgsseite bucht nicht ein zweites Mal.
    return redirect(url_for("account.reservation", reservation_id=result.reservation.id, neu=1))
