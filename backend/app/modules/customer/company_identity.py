"""Shared exact company-name check for CRM and distributor imports."""
import unicodedata

from sqlalchemy import text


def company_key(value: str | None) -> str:
    return "".join(unicodedata.normalize("NFKC", value or "").casefold().split())


async def lock_company_keys(session, names) -> None:
    """Serialize these two creation paths when they see the same company name."""
    keys = sorted({key for value in names if (key := company_key(value))})
    if keys and session.get_bind().dialect.name == "postgresql":
        for key in keys:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:domain), hashtext(:name))"),
                {"domain": "crm-company-identity", "name": key},
            )
