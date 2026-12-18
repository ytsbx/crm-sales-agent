"""Incremental distribution order facts, daily totals and correction history."""
from alembic import op

revision = "121dec18a002"
down_revision = "121dec18a001"
branch_labels = depends_on = None

SOURCES = ("jst_orders", "jst_shipments", "jst_freight_bills", "external_records")


def upgrade():
    op.execute("""CREATE TABLE drp_recalc (
        id bigserial PRIMARY KEY, oid bigint NOT NULL)""")
    op.execute("""CREATE TABLE drp_fact (
        root bigint PRIMARY KEY, first_at timestamptz NOT NULL, day date NOT NULL, code text NOT NULL, label text NOT NULL,
        batches integer NOT NULL, net numeric, refund numeric NOT NULL, cost numeric,
        freight numeric, gross numeric)""")
    op.execute("CREATE INDEX ix_drp_fact_day ON drp_fact(day, code)")
    op.execute("CREATE INDEX ix_drp_fact_partner ON drp_fact(code, first_at DESC, root DESC)")
    op.execute("""CREATE TABLE drp_daily (
        day date NOT NULL, code text NOT NULL, label text NOT NULL, last_root bigint NOT NULL, latest_at timestamptz NOT NULL,
        orders bigint NOT NULL, net numeric, refund numeric NOT NULL, gross numeric,
        PRIMARY KEY(day, code))""")
    op.execute("""CREATE TABLE drp_history (
        id bigserial PRIMARY KEY, root bigint NOT NULL, changed_at timestamptz NOT NULL DEFAULT now(),
        previous jsonb, replacement jsonb)""")
    op.execute("CREATE INDEX ix_drp_history_root ON drp_history(root, changed_at)")
    # Append events in the same transaction as their sources. Preserve both sides of reassignments.
    op.execute("""CREATE FUNCTION drp_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE r record; k text; ref text;
    BEGIN
      IF TG_OP='UPDATE' THEN
        IF TG_TABLE_NAME='jst_orders' THEN
          IF OLD.order_id=NEW.order_id AND OLD.payload::text=NEW.payload::text
             AND OLD.quote_version_id IS NOT DISTINCT FROM NEW.quote_version_id THEN RETURN NULL; END IF;
        ELSIF TG_TABLE_NAME='jst_freight_bills' THEN
          IF (to_jsonb(OLD)-'checked_at')=(to_jsonb(NEW)-'checked_at') THEN RETURN NULL; END IF;
        ELSIF TG_TABLE_NAME='jst_shipments' THEN
          IF (OLD.o_id,OLD.io_id,OLD.shop_id,OLD.io_date,OLD.status,OLD.order_type,OLD.drp_co_id_from,
              OLD.labels,OLD.pay_amount,OLD.raw::text) IS NOT DISTINCT FROM
             (NEW.o_id,NEW.io_id,NEW.shop_id,NEW.io_date,NEW.status,NEW.order_type,NEW.drp_co_id_from,
              NEW.labels,NEW.pay_amount,NEW.raw::text) THEN RETURN NULL; END IF;
        END IF;
      END IF;
      FOR i IN 1..2 LOOP
        IF i=1 THEN
          IF TG_OP='INSERT' THEN CONTINUE; END IF;
          r := OLD;
        ELSE
          IF TG_OP='DELETE' THEN CONTINUE; END IF;
          r := NEW;
        END IF;
        IF TG_TABLE_NAME='jst_orders' THEN
          INSERT INTO drp_recalc(oid) VALUES (r.order_id);
          FOREACH k IN ARRAY ARRAY[r.payload->>'original_order_id',r.payload->>'service_parent_id'] LOOP
            IF k ~ '^[0-9]{1,18}$' THEN INSERT INTO drp_recalc(oid) VALUES(k::bigint); END IF;
          END LOOP;
          ref := r.payload->'sales_review'->>'ref';
          IF ref IS NOT NULL THEN
            INSERT INTO drp_recalc(oid) SELECT order_id FROM jst_orders
              WHERE payload->'sales_review'->>'ref'=ref;
          END IF;
        ELSIF TG_TABLE_NAME='external_records' THEN
          IF r.system_type='jushuitan' AND r.object_type IN
             ('order_after_sale','supply_order_paid_export','pending_supply_due') THEN
            k := CASE WHEN r.object_type='order_after_sale' THEN r.order_key ELSE r.external_id END;
            IF k ~ '^[0-9]{1,18}$' THEN INSERT INTO drp_recalc(oid) VALUES(k::bigint); END IF;
          END IF;
        ELSIF r.o_id IS NOT NULL THEN
          INSERT INTO drp_recalc(oid) VALUES(r.o_id);
        END IF;
      END LOOP;
      RETURN NULL;
    END $$""")
    for table in SOURCES:
        op.execute(f"""CREATE TRIGGER drp_change AFTER INSERT OR UPDATE OR DELETE ON {table}
                       FOR EACH ROW EXECUTE FUNCTION drp_enqueue()""")
    op.execute("INSERT INTO drp_recalc(oid) SELECT DISTINCT o_id FROM jst_shipments WHERE o_id IS NOT NULL")


def downgrade():
    for table in SOURCES:
        op.execute(f"DROP TRIGGER drp_change ON {table}")
    op.execute("DROP FUNCTION drp_enqueue()")
    for table in ("drp_history", "drp_daily", "drp_fact", "drp_recalc"):
        op.execute(f"DROP TABLE {table}")
