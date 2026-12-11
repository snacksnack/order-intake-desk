-- RC1-774 (ADR 0031 section 4.2): a retired dataset is never current again. Retirement is set once and never undone,
-- and a dataset row is never deleted, so its id cannot be seeded a second time (the primary key refuses it).

CREATE FUNCTION datasets_retire_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'dataset % is never deleted', OLD.id USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.id, NEW.reference_version, NEW.catalog_version, NEW.price_version, NEW.seeded_at) IS DISTINCT FROM
       (OLD.id, OLD.reference_version, OLD.catalog_version, OLD.price_version, OLD.seeded_at)
       OR (OLD.retired_at IS NOT NULL AND NEW.retired_at IS DISTINCT FROM OLD.retired_at)
       OR (OLD.retired_at IS NULL AND NEW.retired_at IS NULL) THEN
        RAISE EXCEPTION 'dataset %: only its retirement may be recorded, once', OLD.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'datasets_retire_once';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER datasets_retire_once BEFORE UPDATE OR DELETE ON datasets
    FOR EACH ROW EXECUTE FUNCTION datasets_retire_once();
