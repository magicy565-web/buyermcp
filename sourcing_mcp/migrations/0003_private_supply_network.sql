-- Private Supply Network v1: one legal party may play several commercial roles.
-- Existing supplier and buyer records are linked without replacing their domain tables.

CREATE TABLE party (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  party_type text NOT NULL CHECK (party_type IN ('company','individual')),
  legal_name text NOT NULL CHECK (length(trim(legal_name)) BETWEEN 1 AND 300),
  display_name text,
  country char(2),
  registration_id text,
  website text,
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','blocked')),
  metadata jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX party_registration_country ON party (country, registration_id)
  WHERE registration_id IS NOT NULL AND country IS NOT NULL;

CREATE TABLE party_role (
  party_id uuid NOT NULL REFERENCES party(id) ON DELETE CASCADE,
  role text NOT NULL CHECK (role IN (
    'platform_operator','owned_factory','authorized_factory','strategic_partner',
    'oem_odm_partner','brand_owner','buyer','importer','distributor','service_provider'
  )),
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','revoked')),
  attributes jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (party_id, role)
);
CREATE INDEX party_role_lookup ON party_role (role, status);

ALTER TABLE supplier ADD COLUMN party_id uuid REFERENCES party(id);
ALTER TABLE buyer_org ADD COLUMN party_id uuid REFERENCES party(id);
CREATE UNIQUE INDEX supplier_party_unique ON supplier (party_id) WHERE party_id IS NOT NULL;
CREATE UNIQUE INDEX buyer_org_party_unique ON buyer_org (party_id) WHERE party_id IS NOT NULL;

WITH inserted AS (
  INSERT INTO party (party_type, legal_name, display_name, country, registration_id, metadata)
  SELECT 'company', legal_name_zh, coalesce(name_en, legal_name_zh), 'CN',
         nullif(trim(uscc), ''), jsonb_build_object('migrated_from', 'supplier', 'supplier_id', id)
  FROM supplier
  RETURNING id, metadata
)
UPDATE supplier s SET party_id = i.id
FROM inserted i WHERE (i.metadata->>'supplier_id')::uuid = s.id;

WITH inserted AS (
  INSERT INTO party (party_type, legal_name, display_name, country, metadata)
  SELECT 'company', legal_name, legal_name, country,
         jsonb_build_object('migrated_from', 'buyer_org', 'buyer_org_id', id)
  FROM buyer_org
  RETURNING id, metadata
)
UPDATE buyer_org b SET party_id = i.id
FROM inserted i WHERE (i.metadata->>'buyer_org_id')::uuid = b.id;

INSERT INTO party_role (party_id, role, attributes)
SELECT party_id,
       CASE WHEN supplier_type = 'factory' THEN 'authorized_factory'
            WHEN supplier_type = 'trader' THEN 'strategic_partner'
            ELSE 'oem_odm_partner' END,
       jsonb_build_object('source', 'legacy_supplier_registry')
FROM supplier WHERE party_id IS NOT NULL
ON CONFLICT (party_id, role) DO NOTHING;

INSERT INTO party_role (party_id, role, attributes)
SELECT party_id, 'buyer', jsonb_build_object('source', 'legacy_buyer_org')
FROM buyer_org WHERE party_id IS NOT NULL
ON CONFLICT (party_id, role) DO NOTHING;

CREATE TABLE network_relationship (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  manager_party_id uuid NOT NULL REFERENCES party(id),
  partner_party_id uuid NOT NULL REFERENCES party(id),
  relationship_type text NOT NULL CHECK (relationship_type IN (
    'owned','authorized','strategic','oem_odm','brand_representation','buyer_service'
  )),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','active','paused','expired','revoked')),
  started_at timestamptz,
  ends_at timestamptz,
  agreement_reference text,
  notes text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (manager_party_id <> partner_party_id),
  CHECK (ends_at IS NULL OR started_at IS NULL OR ends_at > started_at)
);
CREATE INDEX network_relationship_manager ON network_relationship (manager_party_id, status);
CREATE INDEX network_relationship_partner ON network_relationship (partner_party_id, status);

CREATE TABLE authorization_agreement (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  relationship_id uuid NOT NULL REFERENCES network_relationship(id),
  granted_by_party_id uuid NOT NULL REFERENCES party(id),
  grantee_party_id uuid NOT NULL REFERENCES party(id),
  scopes text[] NOT NULL DEFAULT '{}',
  data_sharing jsonb NOT NULL DEFAULT '{}',
  constraints_json jsonb NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','active','suspended','expired','revoked')),
  valid_from timestamptz NOT NULL,
  valid_until timestamptz,
  evidence_id uuid REFERENCES evidence(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  CHECK (valid_until IS NULL OR valid_until > valid_from),
  CHECK (granted_by_party_id <> grantee_party_id),
  CHECK (scopes <@ ARRAY[
    'view_supplier_profile','share_buyer_requirements','contact_supplier',
    'request_quote','follow_up','negotiate_within_policy','request_sample',
    'share_brand_specification'
  ]::text[])
);
CREATE INDEX authorization_active_lookup ON authorization_agreement
  (grantee_party_id, status, valid_from, valid_until);

CREATE TABLE party_contact_permission (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  party_id uuid NOT NULL REFERENCES party(id),
  channel text NOT NULL CHECK (channel IN ('email','phone','wechat','wecom','portal','api')),
  destination_hash bytea NOT NULL,
  purpose text NOT NULL CHECK (purpose IN ('business_inquiry','rfq','follow_up','sample','operations')),
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','revoked')),
  verified_at timestamptz,
  valid_until timestamptz,
  evidence_id uuid REFERENCES evidence(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (party_id, channel, destination_hash, purpose)
);
CREATE INDEX party_contact_permission_lookup ON party_contact_permission (party_id, status, purpose);

CREATE TABLE agent_mandate (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  buyer_org_id uuid NOT NULL REFERENCES buyer_org(id),
  project_id uuid REFERENCES project(id),
  authorized_by uuid REFERENCES buyer_contact(id),
  scopes text[] NOT NULL DEFAULT '{}',
  supplier_limit integer NOT NULL DEFAULT 5 CHECK (supplier_limit BETWEEN 1 AND 50),
  max_negotiation_rounds integer NOT NULL DEFAULT 0 CHECK (max_negotiation_rounds BETWEEN 0 AND 10),
  policy jsonb NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','active','paused','expired','revoked','completed')),
  valid_from timestamptz,
  valid_until timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  CHECK (valid_until IS NULL OR valid_from IS NULL OR valid_until > valid_from),
  CHECK (scopes <@ ARRAY[
    'search_network','view_authorized_supplier_details','share_requirements',
    'send_rfq','follow_up','negotiate_within_policy','prepare_sample_request'
  ]::text[])
);
CREATE INDEX agent_mandate_buyer_status ON agent_mandate (buyer_org_id, status, valid_until);
CREATE INDEX agent_mandate_project ON agent_mandate (project_id, status);

CREATE TABLE agent_mandate_event (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  mandate_id uuid NOT NULL REFERENCES agent_mandate(id),
  event_type text NOT NULL CHECK (event_type IN ('created','activated','paused','resumed','revoked','expired','used')),
  actor_type text NOT NULL CHECK (actor_type IN ('buyer','operator','system','agent')),
  actor_id text,
  details jsonb NOT NULL DEFAULT '{}',
  occurred_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX agent_mandate_event_timeline ON agent_mandate_event (mandate_id, occurred_at);
