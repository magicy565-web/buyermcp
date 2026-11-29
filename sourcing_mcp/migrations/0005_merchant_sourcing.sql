-- Merchant execution extends the existing RFQ/dispatch/quote records.
ALTER TABLE project ADD COLUMN sourcing_mode text NOT NULL DEFAULT 'legacy'
    CHECK (sourcing_mode IN ('legacy', 'merchant_agent'));

ALTER TABLE rfq_dispatch
    ADD COLUMN qualification_id uuid REFERENCES merchant_qualification(id),
    ADD COLUMN mandate_id uuid REFERENCES agent_mandate(id),
    ADD COLUMN merchant_agent_id text,
    ADD COLUMN merchant_endpoint_hash text,
    ADD COLUMN merchant_payload jsonb,
    ADD COLUMN merchant_binding jsonb,
    ADD COLUMN confirmation_nonce uuid NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN confirmation_hash text,
    ADD COLUMN preview_expires_at timestamptz,
    ADD COLUMN merchant_state text CHECK (merchant_state IN
        ('prepared','sending','pending','needs_details','quoted','declined',
         'delivery_unknown','not_found','stale','conflict')),
    ADD COLUMN merchant_attempts integer NOT NULL DEFAULT 0 CHECK (merchant_attempts >= 0),
    ADD COLUMN merchant_revision integer CHECK (merchant_revision >= 0),
    ADD COLUMN merchant_snapshot jsonb,
    ADD COLUMN merchant_snapshot_hash text,
    ADD COLUMN merchant_track_token uuid,
    ADD COLUMN merchant_track_started_at timestamptz,
    ADD COLUMN merchant_updated_at timestamptz;
CREATE UNIQUE INDEX rfq_dispatch_merchant_binding
    ON rfq_dispatch(rfq_id, rfq_version, supplier_id) WHERE qualification_id IS NOT NULL;
ALTER TABLE rfq_dispatch ADD CONSTRAINT merchant_dispatch_complete CHECK
    (qualification_id IS NULL OR (channel='api' AND mandate_id IS NOT NULL
     AND merchant_agent_id IS NOT NULL AND merchant_endpoint_hash ~ '^[0-9a-f]{64}$'
     AND merchant_payload IS NOT NULL AND merchant_binding IS NOT NULL
     AND confirmation_hash ~ '^[0-9a-f]{64}$' AND preview_expires_at IS NOT NULL
     AND merchant_state IS NOT NULL));

-- An absent tax statement or named representative is unknown, never invented.
ALTER TABLE quote ALTER COLUMN tax_included DROP NOT NULL;
ALTER TABLE quote ALTER COLUMN quoted_by_name DROP NOT NULL;
ALTER TABLE quote
    ADD COLUMN rfq_version integer NOT NULL DEFAULT 1 CHECK (rfq_version > 0),
    ADD COLUMN merchant_quote_id text,
    ADD COLUMN merchant_revision integer CHECK (merchant_revision >= 0),
    ADD COLUMN merchant_payload jsonb;
UPDATE quote q SET rfq_version=d.rfq_version FROM rfq_dispatch d WHERE d.id=q.dispatch_id;
CREATE UNIQUE INDEX quote_merchant_revision
    ON quote(dispatch_id, merchant_revision, merchant_quote_id)
    WHERE merchant_quote_id IS NOT NULL;

-- RFQ terms can be revised only before any dispatch attempt. The application
-- invalidates earlier approvals/previews in the same transaction.
INSERT INTO rfq_transition(from_status,to_status) VALUES
    ('approved','pending_approval'),('sent','pending_approval'),('quoted','pending_approval');

CREATE TABLE rfq_revision (
    rfq_id uuid NOT NULL REFERENCES rfq(id),
    version integer NOT NULL CHECK (version > 0),
    snapshot jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(rfq_id,version)
);
INSERT INTO rfq_revision(rfq_id,version,snapshot)
    SELECT r.id,r.version,jsonb_build_object('title',p.title,'product',p.product_snapshot,
           'requirements',p.requirements,'items',(SELECT jsonb_agg(to_jsonb(i)) FROM rfq_item i WHERE i.rfq_id=r.id))
    FROM rfq r JOIN project p ON p.id=r.project_id;

CREATE FUNCTION rfq_revision_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'RFQ revision snapshots are immutable'; END $$;
CREATE TRIGGER rfq_revision_guard BEFORE UPDATE OR DELETE ON rfq_revision
    FOR EACH ROW EXECUTE FUNCTION rfq_revision_immutable();

CREATE FUNCTION rfq_reapproval_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status='pending_approval' AND OLD.status IN ('approved','sent','quoted')
       AND NEW.version <> OLD.version+1 THEN
        RAISE EXCEPTION 'reapproval requires a new RFQ revision';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER rfq_reapproval_guard BEFORE UPDATE ON rfq
    FOR EACH ROW EXECUTE FUNCTION rfq_reapproval_revision();

CREATE FUNCTION merchant_dispatch_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.qualification_id IS NOT NULL AND
       (NEW.rfq_id,NEW.rfq_version,NEW.supplier_id,NEW.approval_id,NEW.channel,
        NEW.qualification_id,NEW.mandate_id,NEW.merchant_agent_id,
        NEW.merchant_endpoint_hash,NEW.merchant_payload,NEW.merchant_binding)
       IS DISTINCT FROM
       (OLD.rfq_id,OLD.rfq_version,OLD.supplier_id,OLD.approval_id,OLD.channel,
        OLD.qualification_id,OLD.mandate_id,OLD.merchant_agent_id,
        OLD.merchant_endpoint_hash,OLD.merchant_payload,OLD.merchant_binding) THEN
        RAISE EXCEPTION 'merchant dispatch identity and disclosure are immutable';
    END IF;
    IF OLD.qualification_id IS NOT NULL AND
       (NEW.confirmation_hash,NEW.confirmation_nonce) IS DISTINCT FROM (OLD.confirmation_hash,OLD.confirmation_nonce)
       AND OLD.merchant_state NOT IN ('prepared','not_found') THEN
        RAISE EXCEPTION 'only an unattempted or positively absent request can renew confirmation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER merchant_dispatch_frozen_guard BEFORE UPDATE ON rfq_dispatch
    FOR EACH ROW EXECUTE FUNCTION merchant_dispatch_frozen();

CREATE FUNCTION quote_terms_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (to_jsonb(NEW) - ARRAY['status','released_at','released_by']) IS DISTINCT FROM
       (to_jsonb(OLD) - ARRAY['status','released_at','released_by']) THEN
        RAISE EXCEPTION 'quote terms are immutable; submit a new version';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER quote_terms_guard BEFORE UPDATE ON quote
    FOR EACH ROW EXECUTE FUNCTION quote_terms_immutable();
