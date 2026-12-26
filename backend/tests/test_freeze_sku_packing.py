"""同款改为独立维护时的旧数据切换，全部使用隔离内存数据库。"""
import pytest
from sqlalchemy import select

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.product import jst_sync, packing_links as pk
from app.modules.product.model import Sku, SkuFieldAuthority
from scripts import freeze_sku_packing as migration
from test_jst_product_sync import catalog, record
from test_packing_copy import confirm, links
from test_product_bundles import bundle, bundles


INNER = (700, 100, 700)
OUTER = (750, 450, 750)


def test_peer_match_is_symmetric_for_empty_and_maintained_colors():
    def sku(n, name, **fields):
        return Sku(id=n, product_id=5, name=name, specification="70*65", **fields)

    source = sku(1, "折叠浴桶【圆形方管支架一体G版】70#桶身黑色星空", package_type="纸箱")
    peer = sku(2, "折叠浴桶【圆形方管支架一体G版】70号桶身嫩嫩粉", manual_fields={"packing_parent": 1})
    assert pk.batch_peer(source, peer) and pk.batch_peer(peer, source)
    source.bulk_length, source.bulk_width, source.bulk_height = INNER
    peer.carton_qty = 5
    assert pk.batch_peer(source, peer) and pk.batch_peer(peer, source)
    for wrong in ("圆管支架一体G版】70#", "方管支架一体B版】70#", "方管支架一体G版】80#"):
        assert not pk.batch_peer(source, sku(3, "折叠浴桶【圆形" + wrong + "桶身嫩嫩粉"))
    assert not pk.batch_peer(source, sku(4, source.name, package_type="压缩包"))
    assert not pk.batch_peer(source, sku(5, source.name, jst_bundle_code="KIT"))
    assert not pk.batch_peer(source, source)
    a = Sku(id=6, product_id=9, name="折叠浴桶【椭圆】黄色巴鲁狮95*55*55")
    b = Sku(id=7, product_id=9, name="折叠浴桶【椭圆】摩羯绿;95*55*55")
    assert pk.batch_peer(a, b) and pk.batch_peer(b, a)


@pytest.fixture
async def previous(bundles):
    db, session = bundles
    await jst_sync.apply_records(session, [
        record(1, name="圆形浴桶"), record(2, name="圆形浴桶"),
        record(3, name="圆形浴桶"), record(4, name="浴袋"),
        record(5, name="普通商品"), record(6, name="独立商品"),
    ])
    await jst_sync.apply_records(session, [
        bundle("KIT-A", items=[{"src_sku_id": "SKU-3", "qty": 1}, {"src_sku_id": "SKU-4", "qty": 1}]),
        bundle("KIT-B", items=[{"src_sku_id": "SKU-5", "qty": 1}]),
    ], kind="bundle")
    rows = db.scalars(select(Sku).order_by(Sku.id)).all()
    a, b, c, _, single, held, _, orphan = rows
    a.bulk_length, a.bulk_width, a.bulk_height = INNER
    a.carton_length, a.carton_width, a.carton_height = OUTER
    a.carton_qty = 4
    b.manual_fields = {"packing_parent": a.id, "fields": {"unit_net_weight": {"by": 2}}}
    c.manual_fields = {"packing_parent": b.id}
    held.manual_fields = {"packing_hold": {"bulk": ["710", "100", "700"]}}
    held.bulk_length, held.bulk_width, held.bulk_height = (710, 100, 700)
    for row in (single, orphan):
        row.bulk_length, row.bulk_width, row.bulk_height = INNER
    db.commit()
    return db, session, rows


@pytest.mark.anyio
async def test_old_middle_color_can_initiate_clear_and_refill_independently(previous):
    db, session, rows = previous
    black, pink, purple, _, single, _, kit, _ = rows
    plan = await migration.freeze(session)
    await migration.freeze(session, confirm=plan["digest"])
    db.commit()
    db.expire_all()

    # 原来是黑 → 粉 → 紫。由粉色发起，明确勾选原先的来源，跳过原来跟随的紫色。
    clear = dict.fromkeys(pk.FIELDS)
    preview = await links(session, pink, clear)
    assert {i["id"] for i in preview["items"]} == {black.id, purple.id}
    assert await confirm(session, pink, preview, black) == 2
    db.expire_all()
    for row in (black, pink):
        assert pk.values(await pk.view(session, row), pk.FIELDS) == (None,) * 7
    for row in (purple, single, kit):
        assert pk.values(await pk.view(session, row), pk.FIELDS) == INNER + OUTER + (4,)

    # 重新从另一颜色发起，只勾选粉色；紫色的组合应跟随紫色，黑色保持空白。
    refill = await links(session, purple, {"bulk_length": 725})
    assert {i["id"] for i in refill["items"]} == {black.id, pink.id}
    await confirm(session, purple, refill, pink)
    db.expire_all()
    assert pk.values(await pk.view(session, black), pk.FIELDS) == (None,) * 7
    assert pk.values(await pk.view(session, pink), pk.FIELDS) == (725, 100, 700, None, None, None, None)
    assert pk.values(await pk.view(session, kit), pk.FIELDS) == (725, 100, 700) + OUTER + (4,)


@pytest.mark.anyio
async def test_preview_apply_and_repeat(previous):
    db, session, rows = previous
    a, b, c, _, single, held, kit, orphan = rows
    before = await pk.overlays(session, rows, legacy=True)
    expected = {r.id: migration._display(r, before[r.id]) for r in rows}
    assert before[orphan.id]["packing_sources"]["carton"] == "同内箱"
    assert before[c.id]["bulk_length"] == 700
    assert not (await pk.overlays(session, [b]))[b.id]
    assert (await pk.view(session, single)).packing_choices == [OUTER + (4,)]
    assert (await pk.view(session, single)).carton_qty is None
    preview = await migration.freeze(session)
    assert preview["status"] == "preview" and preview["changed"] == 5
    assert not db.dirty and not db.new
    assert b.bulk_length is None and single.carton_qty is None
    report = await migration.freeze(session, confirm=preview["digest"])
    assert report["status"] == "verified"
    db.commit()
    db.expire_all()
    now = await pk.overlays(session, rows)
    assert expected == {r.id: migration._display(r, now[r.id]) for r in rows}
    assert held.bulk_length == 710 and not held.manual_fields.get("packing_hold")
    assert b.manual_fields["fields"]["unit_net_weight"] == {"by": 2}
    assert not b.manual_fields.get("packing_parent") and not c.manual_fields.get("packing_parent")
    assert single.carton_qty == 4 and orphan.carton_qty == 4
    assert kit.bulk_length is None and kit.carton_qty is None
    assert now[kit.id]["packing_sources"]["bulk"] == c.sku_code
    assert len(db.scalars(select(AuditLog).where(AuditLog.action == migration._ACTION)).all()) == 6
    a.bulk_length = 715
    c.bulk_length = 720
    c.carton_qty = 3
    db.commit()
    assert (await pk.view(session, kit)).bulk_length == 720
    assert (await pk.view(session, kit)).carton_qty == 3
    assert (await pk.view(session, b)).bulk_length == 700
    assert (await pk.view(session, orphan)).carton_qty == 4
    assert [r.id for r in await pk.dependents(session, c)] == [kit.id]
    assert not await pk.dependents(session, a)
    single.carton_length = single.carton_width = single.carton_height = single.carton_qty = None
    pk.release_empty_groups(single, pk.FIELDS[3:])
    db.commit()
    # 其他固化值不会变成新的方案。重复运行也不能重新填入之后主动清除的字段。
    assert not single.manual_fields.get("packing_frozen")
    assert not (await pk.overlays(session, [single]))[single.id]
    assert (await migration.freeze(session, confirm=preview["digest"]))["status"] == "already_applied"
    assert single.carton_qty is None


@pytest.mark.anyio
async def test_stale_preview_rejected_and_foreign_authority_protected(previous):
    db, session, rows = previous
    a, b, *_ = rows
    preview = await migration.freeze(session)
    a.carton_qty = 3
    db.commit()
    with pytest.raises(ValueError, match="摘要"):
        await migration.freeze(session, confirm=preview["digest"])
    assert b.bulk_length is None and b.manual_fields["packing_parent"] == a.id
    db.add(SkuFieldAuthority(sku_id=b.id, field_name="carton_qty", source_verified=True,
                             source_system="JUSHUITAN", authority="JUSHUITAN"))
    db.commit()
    with pytest.raises(AppError):
        await migration.freeze(session)
    assert not db.dirty and not db.new


@pytest.mark.anyio
async def test_preview_rejects_new_automatic_quantity_for_kit(previous):
    db, session, rows = previous
    _, _, main, _, _, _, kit, _ = rows
    # 旧版组合优先取主品自填外箱，缺少装箱数时不会从其他方案拼接。
    # 若固化主品后组合会新增装箱数，预览必须拒绝，不能改变历史展示。
    main.bulk_length, main.bulk_width, main.bulk_height = INNER
    main.carton_length, main.carton_width, main.carton_height = OUTER
    db.commit()
    old = await pk.overlays(session, rows, legacy=True)
    assert old[main.id]["carton_qty"] == 4 and "carton_qty" not in old[kit.id]
    with pytest.raises(ValueError, match=kit.sku_code):
        await migration.freeze(session)
    assert main.carton_qty is None and not db.dirty


@pytest.mark.anyio
async def test_final_readback_mismatch_rolls_back_all_writes(previous, monkeypatch):
    db, session, rows = previous
    a, b, *_ = rows
    preview = await migration.freeze(session)
    read = migration._read

    async def mismatch(session, rows, *, legacy):
        result = await read(session, rows, legacy=legacy)
        if not legacy:
            result[b.id]["carton_qty"] = 800
        return result

    monkeypatch.setattr(migration, "_read", mismatch)
    with pytest.raises(ValueError, match="核对未通过"):
        await migration.freeze(session, confirm=preview["digest"])
    db.expire_all()
    assert b.bulk_length is None and b.manual_fields["packing_parent"] == a.id
    assert not db.scalars(select(AuditLog).where(AuditLog.action == migration._ACTION)).all()
