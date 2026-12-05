async def list_opportunities(ctx: ToolContext, status: str = "open", keyword: str = "") -> dict:
    stmt = (
        select(Opportunity, OpportunityStage.name, Customer.name)
        .join(OpportunityStage, OpportunityStage.id == Opportunity.stage_id)
        .join(Customer, Customer.id == Opportunity.customer_id)
        .where(Opportunity.deleted_at.is_(None), Opportunity.status == status)
    )
    if keyword:
        stmt = stmt.where(Opportunity.title.ilike(f"%{keyword}%"))
    stmt = await _scope(stmt.order_by(Opportunity.id.desc()).limit(15), ctx, Opportunity.owner_id)
    rows = (await ctx.session.execute(stmt)).all()
    return {
        "count": len(rows),
        "opportunities": [
            {
                "id": opp.id,
                "title": opp.title,
                "customer": customer_name,
                "stage": stage_name,
                "expected_amount": _money(opp.expected_amount),
                "expected_close_date": opp.expected_close_date.isoformat()
                if opp.expected_close_date
                else None,
                "next_action": opp.next_action,
            }
            for opp, stage_name, customer_name in rows
        ],
    }
