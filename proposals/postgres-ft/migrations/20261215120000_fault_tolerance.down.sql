-- LAB PROPOSAL (postgres-ft): reverts 20261215120000_fault_tolerance.up.sql to the definitions of
-- 20261116120000_sensor_entity (copied verbatim below) and removes ingest_id, row_seq and the unique index.
-- Note: the minimal-fix prototype writes ingest_id, so run this only together with going back to official SensBee.

DO $$
DECLARE
    v_tbl text;
BEGIN
    FOR v_tbl IN SELECT entity_table_name(id, kind) FROM sensor_entity ORDER BY 1 LOOP
        CONTINUE WHEN to_regclass(quote_ident(v_tbl)) IS NULL;
        EXECUTE format('ALTER TABLE %I DROP COLUMN IF EXISTS ingest_id, DROP COLUMN IF EXISTS row_seq', v_tbl);  -- drops the index too
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION create_sensor_column_ingest_incremental(tbl character varying, col character varying) RETURNS void
    LANGUAGE plpgsql
    AS $_$
DECLARE
    hash_val text := hashed_col_name(tbl, col, 8);
BEGIN
EXECUTE format('create or replace function %I()
    returns trigger language plpgsql as
    $$
    begin
        new.%I := add_values((select %I from %I where data_key = new.data_key order by created_at desc limit 1), new.%I);
        return new;
    end;
    $$;',
   'incr_sdata_ingest_' || hash_val, col, col, tbl, col);

EXECUTE format('create or replace trigger %I before insert on %I
                for each row
                execute function %I()',
               '_' || hash_val || '_ingest', tbl, 'incr_sdata_ingest_' || hash_val);
END;
$_$;

-- Recreate the incremental ingest functions of all existing columns (group variants referenced sensor_id)

DO $$
DECLARE
    v_col record;
BEGIN
    FOR v_col IN
        SELECT entity_table_name(e.id, e.kind) AS tbl,
               s.col_name
        FROM   sensor_entity_schema s
        JOIN   sensor_entity e ON e.id = s.entity_id
        WHERE  s.col_ingest = 1
    LOOP
        CONTINUE WHEN to_regclass(quote_ident(v_col.tbl)) IS NULL;
        PERFORM create_sensor_column_ingest_incremental(v_col.tbl, v_col.col_name);
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION trigger_enforce_storage_mode() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    v_key int4;
BEGIN
    FOR v_key IN SELECT DISTINCT data_key FROM inserted LOOP
        PERFORM enforce_storage_mode_for(TG_TABLE_NAME::regclass, v_key);
    END LOOP;

    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION ensure_ring_buffer_count_storage(tbl regclass, p_key int4, num bigint) RETURNS void
    LANGUAGE plpgsql
    AS $$
BEGIN
    EXECUTE format(
        'DELETE FROM %s
         WHERE ctid IN (
             SELECT ctid FROM (
                 SELECT ctid, row_number() OVER (ORDER BY created_at DESC) AS rn
                 FROM %s
                 WHERE data_key = $1
             ) sub
             WHERE rn > $2
         )',
        tbl, tbl)
    USING p_key, num;
END;
$$;

DROP FUNCTION IF EXISTS ft_prepare_data_table(text);
DROP FUNCTION IF EXISTS ft_lock_sensor(regclass, int4);
DROP FUNCTION IF EXISTS ft_has_row_seq(regclass);
