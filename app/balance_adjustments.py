from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func, or_
from pathlib import Path
import json

from .database import get_db
from .models import Member, MonthlyCharge, ManualDebt, BalanceAdjustment
from .core import (
    require_primary_admin,
    member_debt_total,
    monthly_charge_balance,
    manual_debt_balance,
    period_label,
)

BASE_DIR = Path(__file__).resolve().parent
router = APIRouter()
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _reason(value: str):
    reason = (value or "").strip()
    if len(reason) < 5:
        raise HTTPException(400, "Captura un motivo de al menos 5 caracteres.")
    return reason[:500]


def _monthly_snapshot(charge: MonthlyCharge):
    return {
        "base_amount": round(float(charge.base_amount or 0), 2),
        "late_fee": round(float(charge.late_fee or 0), 2),
        "paid_amount": round(float(charge.paid_amount or 0), 2),
        "balance": monthly_charge_balance(charge),
        "period": charge.period,
    }


def _manual_snapshot(debt: ManualDebt):
    return {
        "concept": debt.concept,
        "amount": round(float(debt.amount or 0), 2),
        "paid_amount": round(float(debt.paid_amount or 0), 2),
        "balance": manual_debt_balance(debt),
    }


def _audit(
    db: Session,
    member_id: int,
    target_type: str,
    target_id: int,
    action: str,
    reason: str,
    before: dict,
    after: dict,
    admin_id: int,
):
    db.add(BalanceAdjustment(
        member_id=member_id,
        target_type=target_type,
        target_id=target_id,
        action=action,
        reason=reason,
        before_data=json.dumps(before, ensure_ascii=False, sort_keys=True),
        after_data=json.dumps(after, ensure_ascii=False, sort_keys=True),
        admin_user_id=admin_id,
    ))


@router.get("/admin/ajustes-saldo", response_class=HTMLResponse)
def balance_adjustments_page(
    request: Request,
    q: str = "",
    member_id: int = 0,
    db: Session = Depends(get_db),
):
    admin = require_primary_admin(request, db)
    search = (q or "").strip()
    query = db.query(Member)
    if search:
        like = f"%{search.lower()}%"
        query = query.filter(or_(
            func.lower(Member.member_number).like(like),
            func.lower(Member.first_name).like(like),
            func.lower(Member.last_name).like(like),
            func.lower(Member.email).like(like),
        ))
    members = query.order_by(Member.last_name.asc(), Member.first_name.asc()).all()

    member_rows = []
    for member in members:
        balance = member_debt_total(db, member.id)
        if search or balance > 0:
            member_rows.append((member, balance))

    selected = db.get(Member, member_id) if member_id else None
    if member_id and not selected:
        raise HTTPException(404, "Socio no encontrado.")

    monthly = []
    manual = []
    adjustments = []
    selected_balance = 0.0
    if selected:
        monthly = db.query(MonthlyCharge).filter(
            MonthlyCharge.member_id == selected.id
        ).order_by(MonthlyCharge.period.desc()).all()
        manual = db.query(ManualDebt).filter(
            ManualDebt.member_id == selected.id
        ).order_by(ManualDebt.created_at.desc()).all()
        adjustments = db.query(BalanceAdjustment).filter(
            BalanceAdjustment.member_id == selected.id
        ).order_by(BalanceAdjustment.created_at.desc()).limit(50).all()
        selected_balance = member_debt_total(db, selected.id)

    return templates.TemplateResponse(request, "balance_adjustments.html", {
        "request": request,
        "admin": admin,
        "member_rows": member_rows,
        "selected": selected,
        "selected_balance": selected_balance,
        "monthly": monthly,
        "manual": manual,
        "adjustments": adjustments,
        "monthly_balance": monthly_charge_balance,
        "manual_balance": manual_debt_balance,
        "period_label": period_label,
        "search": search,
        "saved": request.query_params.get("guardado") == "1",
    })


@router.post("/admin/ajustes-saldo/{member_id}/mensualidad/{charge_id}")
def adjust_monthly_balance(
    member_id: int,
    charge_id: int,
    request: Request,
    mode: str = Form("adjust"),
    new_base_amount: float = Form(0),
    new_late_fee: float = Form(0),
    reason: str = Form(...),
    db: Session = Depends(get_db),
):
    admin = require_primary_admin(request, db)
    charge = db.query(MonthlyCharge).filter(
        MonthlyCharge.id == charge_id,
        MonthlyCharge.member_id == member_id,
    ).first()
    if not charge:
        raise HTTPException(404, "Mensualidad no encontrada.")
    if monthly_charge_balance(charge) <= 0:
        raise HTTPException(400, "La mensualidad ya no tiene saldo pendiente.")

    reason = _reason(reason)
    before = _monthly_snapshot(charge)
    action = "cleared" if mode == "clear" else "adjusted"

    if mode == "clear":
        charge.base_amount = round(max(0.0, float(charge.paid_amount or 0)), 2)
        charge.late_fee = 0.0
    else:
        new_base_amount = round(max(0.0, float(new_base_amount or 0)), 2)
        new_late_fee = round(max(0.0, float(new_late_fee or 0)), 2)
        paid = round(float(charge.paid_amount or 0), 2)
        if round(new_base_amount + new_late_fee, 2) < paid:
            raise HTTPException(
                400,
                "El nuevo total no puede ser menor que lo ya pagado. No se modifican pagos históricos desde esta función."
            )
        charge.base_amount = new_base_amount
        charge.late_fee = new_late_fee

    after = _monthly_snapshot(charge)
    _audit(db, member_id, "monthly", charge.id, action, reason, before, after, admin.id)
    db.commit()
    return RedirectResponse(f"/admin/ajustes-saldo?member_id={member_id}&guardado=1", 303)


@router.post("/admin/ajustes-saldo/{member_id}/otro-adeudo/{debt_id}")
def adjust_manual_balance(
    member_id: int,
    debt_id: int,
    request: Request,
    mode: str = Form("adjust"),
    new_amount: float = Form(0),
    reason: str = Form(...),
    db: Session = Depends(get_db),
):
    admin = require_primary_admin(request, db)
    debt = db.query(ManualDebt).filter(
        ManualDebt.id == debt_id,
        ManualDebt.member_id == member_id,
    ).first()
    if not debt:
        raise HTTPException(404, "Adeudo no encontrado.")
    if debt.cancellation:
        raise HTTPException(400, "Este adeudo ya fue cancelado.")
    if manual_debt_balance(debt) <= 0:
        raise HTTPException(400, "Este adeudo ya no tiene saldo pendiente.")

    reason = _reason(reason)
    before = _manual_snapshot(debt)
    action = "cleared" if mode == "clear" else "adjusted"
    paid = round(float(debt.paid_amount or 0), 2)

    if mode == "clear":
        debt.amount = paid
    else:
        new_amount = round(max(0.0, float(new_amount or 0)), 2)
        if new_amount < paid:
            raise HTTPException(
                400,
                "El nuevo importe no puede ser menor que lo ya pagado. No se modifican pagos históricos desde esta función."
            )
        debt.amount = new_amount

    after = _manual_snapshot(debt)
    _audit(db, member_id, "manual", debt.id, action, reason, before, after, admin.id)
    db.commit()
    return RedirectResponse(f"/admin/ajustes-saldo?member_id={member_id}&guardado=1", 303)
