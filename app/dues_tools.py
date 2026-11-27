from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from datetime import date
import calendar
import io

from reportlab.pdfgen import canvas
from reportlab.lib.units import mm

from .database import get_db, SessionLocal
from .models import ClubSetting, MonthlyCharge, Payment, PaymentAudit, PoolPass
from .core import can_access_member, member_billing_type, period_label, normalize_pool_accounting_passes

router = APIRouter()

REGULAR_BREAKDOWN = [
    ("Cuota", 500.00),
    ("Rifa y servicios", 30.00),
    ("Cuota Damas", 40.00),
    ("Cuota Internacional", 150.00),
    ("Servicios sociales", 40.00),
    ("Cuota Alberca", 150.00),
    ("Cuota Lote 50", 10.00),
]

JUBILADO_BREAKDOWN = [
    ("Cuota", 250.00),
    ("Cuota Internacional", 150.00),
    ("Alberca", 50.00),
    ("Cuota Lote 50", 10.00),
]

REGULAR_TOTAL = round(sum(v for _, v in REGULAR_BREAKDOWN), 2)  # 920
JUBILADO_TOTAL = round(sum(v for _, v in JUBILADO_BREAKDOWN), 2)  # 460
MIGRATION_KEY = "dues_breakdown_2026_v1"


def _set_setting(db: Session, key: str, value: str):
    row = db.query(ClubSetting).filter(ClubSetting.key == key).first()
    if row:
        row.value = value
    else:
        db.add(ClubSetting(key=key, value=value))


def apply_dues_structure_once():
    """Apply the photographed 2026 dues structure only once.

    Existing paid charges are never changed. For the current month, only an
    unpaid charge is aligned to the new fixed monthly amount.
    """
    db = SessionLocal()
    try:
        if db.query(ClubSetting).filter(ClubSetting.key == MIGRATION_KEY).first():
            return

        _set_setting(db, "monthly_fee_amount", f"{REGULAR_TOTAL:.2f}")
        _set_setting(db, "monthly_fee_pensionado_amount", f"{JUBILADO_TOTAL:.2f}")
        _set_setting(db, MIGRATION_KEY, "1")

        today = date.today()
        current_period = f"{today.year:04d}-{today.month:02d}"
        charges = db.query(MonthlyCharge).filter(MonthlyCharge.period == current_period).all()
        for charge in charges:
            if round(charge.paid_amount or 0, 2) != 0:
                continue
            kind = member_billing_type(db, charge.member_id)
            charge.base_amount = JUBILADO_TOTAL if kind == "Pensionado" else REGULAR_TOTAL
            if today <= charge.due_date:
                charge.late_fee = 0
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# app.main imports this module after app.core has finished loading.
apply_dues_structure_once()


def _wrap(text: str, limit: int = 37):
    words = str(text or "—").replace("·", " · ").split()
    lines, current = [], ""
    for word in words:
        candidate = word if not current else f"{current} {word}"
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                lines.append(current)
            while len(word) > limit:
                lines.append(word[:limit])
                word = word[limit:]
            current = word
    if current:
        lines.append(current)
    return lines or ["—"]


def _plan_from_payment(payment: Payment):
    text = f"{payment.concept or ''} {payment.reference or ''}".lower()
    if "pensionado anual 2 parcialidades" in text:
        return "Pensionado anual 2 parcialidades", 6
    if "trimestral anual" in text:
        return "Trimestral anual", 4
    if "anual" in text:
        return "Anual", 12
    if "trimestral" in text:
        return "Trimestral", 3
    return "Mensual", 1


def _special_monthly_fee_from_payment(payment: Payment):
    for piece in (payment.concept or "").split("·"):
        item = piece.strip()
        prefix = "Cuota especial $"
        if item.startswith(prefix):
            try:
                amount = round(float(item[len(prefix):].strip()), 2)
            except (TypeError, ValueError):
                return None
            return amount if amount > 0 else None
    return None


def _regular_plan_amount_from_payment(payment: Payment):
    for piece in (payment.concept or "").split("·"):
        item = piece.strip()
        for prefix in ("Plan regular $", "Plan pensionado $"):
            if item.startswith(prefix):
                try:
                    return max(0.0, round(float(item[len(prefix):].strip()), 2))
                except (TypeError, ValueError):
                    return None
    return None


def _plan_discount_from_payment(payment: Payment):
    for piece in (payment.concept or "").split("·"):
        item = piece.strip()
        prefix = "Descuento de plan $"
        if item.startswith(prefix):
            try:
                return max(0.0, round(float(item[len(prefix):].strip()), 2))
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _annual_plan_amount_from_payment(payment: Payment):
    for piece in (payment.concept or "").split("·"):
        item = piece.strip()
        prefix = "Anualidad base $"
        if item.startswith(prefix):
            try:
                return max(0.0, round(float(item[len(prefix):].strip()), 2))
            except (TypeError, ValueError):
                return None
    return None


def _installment_from_payment(payment: Payment):
    for piece in (payment.concept or "").split("·"):
        item = piece.strip()
        if item.startswith("Parcialidad ") and ("/3" in item or "/2" in item):
            return item
    return ""


def _optional_charges_from_payment(payment: Payment):
    charges = []
    for piece in (payment.concept or "").split("·"):
        item = piece.strip()
        for label in ("Coronación", "Posada", "Comisión meses sin intereses"):
            prefix = f"{label} $"
            if item.startswith(prefix):
                try:
                    amount = round(float(item[len(prefix):].strip()), 2)
                except (TypeError, ValueError):
                    amount = 0.0
                if amount > 0:
                    charges.append((label, amount))
    return charges


POOL_ACCESS_MIGRATION_KEY = "dues_pool_access_v1"


def backfill_dues_pool_access_once():
    """Convierte cuotas ya pagadas en vigencias de alberca sin cobrar de nuevo."""
    db = SessionLocal()
    try:
        if db.query(ClubSetting).filter(ClubSetting.key == POOL_ACCESS_MIGRATION_KEY).first():
            return

        payments = db.query(Payment).filter(Payment.concept.like("Cuota de socio%")).all()
        for payment in payments:
            if db.query(PoolPass).filter(PoolPass.payment_id == payment.id).first():
                continue

            periods = []
            for allocation in payment.debt_allocations or []:
                if allocation.target_type != "monthly":
                    continue
                charge = db.get(MonthlyCharge, allocation.target_id)
                if charge and charge.period:
                    periods.append(charge.period)

            periods = sorted(set(periods))
            if not periods:
                continue

            first_year, first_month = [int(x) for x in periods[0].split("-")]
            last_year, last_month = [int(x) for x in periods[-1].split("-")]
            start = date(first_year, first_month, 1)
            end = date(last_year, last_month, calendar.monthrange(last_year, last_month)[1])
            plan_name, _ = _plan_from_payment(payment)

            db.add(PoolPass(
                member_id=payment.member_id,
                payment_id=payment.id,
                plan_type=plan_name,
                start_date=start,
                end_date=end,
                amount=0,
            ))

        _set_setting(db, POOL_ACCESS_MIGRATION_KEY, "1")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


backfill_dues_pool_access_once()


def normalize_pool_accounting_passes_on_startup():
    db = SessionLocal()
    try:
        if normalize_pool_accounting_passes(db):
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


normalize_pool_accounting_passes_on_startup()


@router.get("/recibo-cuota/{payment_id}.pdf")
def dues_receipt(payment_id: int, request: Request, db: Session = Depends(get_db)):
    payment = db.get(Payment, payment_id)
    if not payment:
        raise HTTPException(404)
    if not can_access_member(request, db, payment.member_id):
        raise HTTPException(403)
    if db.query(PaymentAudit).filter(
        PaymentAudit.payment_kind == "member",
        PaymentAudit.payment_id == payment.id,
        PaymentAudit.action == "cancelled",
    ).first():
        raise HTTPException(410, "Este pago fue anulado y ya no tiene un recibo válido.")
    if not (payment.concept or "").startswith("Cuota de socio"):
        raise HTTPException(400, "Este recibo especial sólo corresponde a cuotas de socio.")

    member = payment.member
    kind = member_billing_type(db, member.id)
    is_retired = kind == "Pensionado"
    standard_breakdown = JUBILADO_BREAKDOWN if is_retired else REGULAR_BREAKDOWN
    standard_monthly_total = JUBILADO_TOTAL if is_retired else REGULAR_TOTAL
    special_monthly_fee = _special_monthly_fee_from_payment(payment)
    if special_monthly_fee is not None:
        breakdown = [("Cuota mensual especial", special_monthly_fee)]
        monthly_total = special_monthly_fee
    else:
        breakdown = standard_breakdown
        monthly_total = standard_monthly_total
    member_label = "Socio jubilado" if is_retired else "Socio normal"
    plan_name, inferred_months = _plan_from_payment(payment)

    monthly_allocations = [a for a in (payment.debt_allocations or []) if a.target_type == "monthly"]
    months = len(monthly_allocations) or inferred_months
    months = max(1, months)

    standard_expected = round(monthly_total * months, 2)
    plan_base_amount = _regular_plan_amount_from_payment(payment)
    plan_discount = _plan_discount_from_payment(payment)
    annual_plan_amount = _annual_plan_amount_from_payment(payment)
    installment_text = _installment_from_payment(payment)
    expected = plan_base_amount if plan_base_amount is not None else standard_expected
    optional_charges = _optional_charges_from_payment(payment)
    optional_total = round(sum(amount for _, amount in optional_charges), 2)
    adjustment = round(payment.amount - expected - optional_total, 2)

    period_lines = []
    if monthly_allocations:
        labels = []
        for alloc in monthly_allocations:
            target = db.get(MonthlyCharge, alloc.target_id)
            if target:
                labels.append(period_label(target.period))
        if labels:
            if len(labels) == 1:
                period_lines = [labels[0]]
            else:
                period_lines = [f"{labels[0]} a {labels[-1]}"]

    ticket_width = 80 * mm
    margin = 5 * mm
    extra_lines = len(breakdown) + len(optional_charges) + (2 if installment_text else 0) + (1 if plan_discount > 0 else 0) + (1 if abs(adjustment) >= 0.01 else 0)
    ticket_height = max(175 * mm, (145 + extra_lines * 14 + len(period_lines) * 10) * 1.0)

    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=(ticket_width, ticket_height))
    c.setTitle(f"Recibo cuota {payment.folio}")
    w, h = ticket_width, ticket_height
    y = h - 8 * mm

    c.setFont("Helvetica-Bold", 12)
    c.drawCentredString(w / 2, y, "CLUB DE LEONES")
    y -= 12
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(w / 2, y, "DE SABINAS")
    y -= 12
    c.setFont("Helvetica", 8)
    c.drawCentredString(w / 2, y, "RECIBO DE CUOTA DE SOCIO")
    y -= 11
    c.line(margin, y, w - margin, y)
    y -= 14

    c.setFont("Helvetica-Bold", 9)
    c.drawCentredString(w / 2, y, f"Folio: {payment.folio}")
    y -= 15

    periodicity_text = plan_name
    if installment_text:
        periodicity_text += f" · {installment_text}"
    elif plan_name != "Mensual":
        periodicity_text += f" · {months} mes(es)"

    details = [
        ("Fecha", payment.paid_at.strftime("%d/%m/%Y %H:%M")),
        ("Socio", f"{member.first_name} {member.last_name}"),
        ("Número", member.member_number),
        ("Tipo", member_label),
        ("Periodicidad", periodicity_text),
    ]
    if installment_text:
        details.append(("Cobertura parcialidad", f"{months} meses"))
    if period_lines:
        details.append(("Periodo cubierto", period_lines[0]))
    if special_monthly_fee is not None:
        details.append(("Cuota especial", "$" + f"{special_monthly_fee:,.2f} por mes"))
    if plan_base_amount is not None:
        details.append(("Importe base plan", "$" + f"{plan_base_amount:,.2f}"))
        if annual_plan_amount is not None:
            details.append(("Anualidad base", "$" + f"{annual_plan_amount:,.2f}"))
        if plan_discount > 0:
            benefit_label = "Beneficio en parcialidad" if installment_text else (
                "1 mes condonado" if "1 mes condonado" in (payment.concept or "") else "Beneficio del plan"
            )
            details.append((benefit_label, "-$" + f"{plan_discount:,.2f}"))
        if "1 mes condonado anual" in (payment.concept or ""):
            details.append(("Beneficio anual", "1 mes condonado al completar las 3 parcialidades"))
    if payment.reference:
        details.append(("Referencia", payment.reference))

    for label, value in details:
        c.setFont("Helvetica-Bold", 7.2)
        c.drawString(margin, y, label.upper())
        y -= 9
        c.setFont("Helvetica", 8)
        for line in _wrap(value):
            c.drawString(margin, y, line)
            y -= 9
        y -= 3

    c.line(margin, y, w - margin, y)
    y -= 12
    c.setFont("Helvetica-Bold", 8)
    c.drawString(margin, y, "CUOTA MENSUAL ESPECIAL" if special_monthly_fee is not None else "DESGLOSE DE CUOTA MENSUAL")
    y -= 12

    c.setFont("Helvetica", 7.7)
    for label, unit in breakdown:
        if months == 1:
            c.drawString(margin, y, label[:27])
            c.drawRightString(w - margin, y, f"${unit:,.2f}")
        else:
            c.drawString(margin, y, label[:23])
            c.drawRightString(w - margin, y, f"${unit:,.2f} x{months} = ${unit * months:,.2f}")
        y -= 11

    y -= 2
    if plan_base_amount is not None:
        if plan_discount > 0:
            c.setFont("Helvetica", 7.7)
            c.drawString(margin, y, "Beneficio / condonación")
            c.drawRightString(w - margin, y, f"-${plan_discount:,.2f}")
            y -= 11
        c.setFont("Helvetica-Bold", 8)
        c.drawString(margin, y, "IMPORTE BASE DEL PLAN")
        c.drawRightString(w - margin, y, f"${plan_base_amount:,.2f}")
        y -= 12
    else:
        c.setFont("Helvetica-Bold", 8)
        c.drawString(margin, y, "BASE MENSUAL")
        c.drawRightString(w - margin, y, f"${monthly_total:,.2f}")
        y -= 12

    if optional_charges:
        y -= 2
        c.setFont("Helvetica-Bold", 8)
        c.drawString(margin, y, "CARGOS OPCIONALES")
        y -= 11
        c.setFont("Helvetica", 7.7)
        for label, amount in optional_charges:
            c.drawString(margin, y, label)
            c.drawRightString(w - margin, y, f"${amount:,.2f}")
            y -= 11
        y -= 1

    if abs(adjustment) >= 0.01:
        c.setFont("Helvetica", 7.3)
        label = "Recargos / ajustes" if adjustment > 0 else "Abonos previos / ajuste"
        c.drawString(margin, y, label)
        c.drawRightString(w - margin, y, f"${adjustment:,.2f}")
        y -= 12

    c.line(margin, y, w - margin, y)
    y -= 13
    c.setFont("Helvetica-Bold", 9)
    c.drawString(margin, y, "TOTAL PAGADO")
    c.setFont("Helvetica-Bold", 15)
    c.drawRightString(w - margin, y - 1, f"${payment.amount:,.2f}")
    y -= 18
    c.line(margin, y, w - margin, y)

    y -= 18
    half = w / 2
    c.setLineWidth(0.6)
    c.line(margin, y, half - 5 * mm, y)
    c.line(half + 5 * mm, y, w - margin, y)
    y -= 10
    c.setFont("Helvetica", 6.5)
    c.drawCentredString((margin + half - 5 * mm) / 2, y, "Caja")
    c.drawCentredString((half + 5 * mm + w - margin) / 2, y, "Socio")
    y -= 18
    c.setFont("Helvetica", 6.2)
    c.drawCentredString(w / 2, y, "Comprobante generado por el sistema")
    y -= 8
    c.drawCentredString(w / 2, y, "Club de Leones de Sabinas")
    y -= 8
    c.setFont("Helvetica-Bold", 6)
    c.drawCentredString(w / 2, y, "Conserve este ticket como comprobante")

    c.showPage()
    c.save()
    out.seek(0)
    return StreamingResponse(
        out,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="recibo_cuota_{payment.folio}.pdf"'},
    )
