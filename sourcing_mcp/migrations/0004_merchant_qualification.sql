-- Attach qualification to the canonical Postgres project/RFQ. No second case or quote store.
ALTER TABLE site ADD COLUMN network_manager_party_id uuid REFERENCES party(id);

CREATE TABLE merchant_qualification (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id uuid NOT NULL REFERENCES project(id),
    rfq_id uuid NOT NULL REFERENCES rfq(id),
    rfq_version integer NOT NULL CHECK (rfq_version > 0),
    supplier_id uuid NOT NULL REFERENCES supplier(id),
    mandate_id uuid NOT NULL REFERENCES agent_mandate(id),
    agreement_id uuid NOT NULL REFERENCES authorization_agreement(id),
    permission_id uuid NOT NULL REFERENCES party_contact_permission(id),
    agent_id text NOT NULL,
    endpoint_hash text NOT NULL CHECK (endpoint_hash ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL,
    binding_hash text NOT NULL CHECK (binding_hash ~ '^[0-9a-f]{64}$'),
    confirmation_nonce uuid NOT NULL DEFAULT gen_random_uuid(),
    confirmation_hash text NOT NULL CHECK (confirmation_hash ~ '^[0-9a-f]{64}$'),
    state text NOT NULL DEFAULT 'prepared' CHECK (state IN
        ('prepared','sending','match','no_match','needs_details','delivery_unknown','stale')),
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    attempted_at timestamptz,
    finished_at timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX merchant_qualification_case ON merchant_qualification(project_id, created_at);
CREATE INDEX merchant_qualification_mandate ON merchant_qualification(mandate_id, supplier_id);
-- One disclosure attempt for a frozen binding. An expired unexecuted preview
-- may renew only its confirmation nonce/expiry; uncertain requests are never resent.
CREATE UNIQUE INDEX merchant_qualification_binding
    ON merchant_qualification(project_id, rfq_id, rfq_version, supplier_id, mandate_id, binding_hash);

CREATE FUNCTION merchant_qualification_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.project_id,NEW.rfq_id,NEW.rfq_version,NEW.supplier_id,NEW.mandate_id,
        NEW.agreement_id,NEW.permission_id,NEW.agent_id,NEW.endpoint_hash,NEW.payload,NEW.binding_hash)
       IS DISTINCT FROM
       (OLD.project_id,OLD.rfq_id,OLD.rfq_version,OLD.supplier_id,OLD.mandate_id,
        OLD.agreement_id,OLD.permission_id,OLD.agent_id,OLD.endpoint_hash,OLD.payload,OLD.binding_hash) THEN
        RAISE EXCEPTION 'qualification identity and disclosure are immutable';
    END IF;
    IF (NEW.confirmation_nonce,NEW.confirmation_hash,NEW.expires_at) IS DISTINCT FROM
       (OLD.confirmation_nonce,OLD.confirmation_hash,OLD.expires_at)
       AND (OLD.state <> 'prepared' OR OLD.attempted_at IS NOT NULL) THEN
        RAISE EXCEPTION 'attempted qualification confirmation cannot be renewed';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER merchant_qualification_frozen_guard BEFORE UPDATE ON merchant_qualification
    FOR EACH ROW EXECUTE FUNCTION merchant_qualification_frozen();
