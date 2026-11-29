-- Public sites (magazine plugins), anonymous visitor sessions, case drafts, outreach and ops.
-- Additive only: 0001_core stays the domain model.

CREATE TABLE site (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,79}$'),
  name text NOT NULL,
  service_token_hash bytea NOT NULL CHECK (octet_length(service_token_hash) = 32),
  webhook_url text,
  webhook_secret text,
  features text[] NOT NULL DEFAULT '{case-agent}',
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused')),
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Each anonymous visitor gets its own buyer_org + agent so ownership checks stay the core's ones.
CREATE TABLE visitor_session (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  site_id uuid NOT NULL REFERENCES site(id),
  buyer_org_id uuid NOT NULL REFERENCES buyer_org(id),
  agent_id uuid NOT NULL REFERENCES agent(id),
  page_url text,
  locale text,
  pending jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
CREATE INDEX ON visitor_session (expires_at);

ALTER TABLE project
  ADD COLUMN site_id uuid REFERENCES site(id),
  ADD COLUMN session_id uuid REFERENCES visitor_session(id),
  ADD COLUMN source_page_path text,
  ADD COLUMN product_snapshot jsonb,
  ADD COLUMN requirements jsonb,
  ADD COLUMN buyer_reason text;
CREATE INDEX ON project (session_id);

CREATE TABLE case_draft (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  session_id uuid NOT NULL REFERENCES visitor_session(id) ON DELETE CASCADE,
  page_path text NOT NULL,
  product jsonb NOT NULL,
  fields jsonb NOT NULL,
  open_questions jsonb NOT NULL DEFAULT '[]',
  revision int NOT NULL DEFAULT 1,
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','confirming','confirmed','superseded')),
  project_id uuid UNIQUE REFERENCES project(id),
  idempotency_key_hash bytea,
  confirm_started_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
CREATE INDEX ON case_draft (session_id, created_at);
CREATE UNIQUE INDEX case_draft_one_open ON case_draft (session_id) WHERE status = 'open';

CREATE TABLE agent_message (
  seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id uuid NOT NULL REFERENCES visitor_session(id) ON DELETE CASCADE,
  role text NOT NULL CHECK (role IN ('user','assistant')),
  kind text NOT NULL CHECK (kind IN ('text','clarify','draft','case')),
  text text NOT NULL,
  draft_id uuid,
  project_id uuid,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON agent_message (session_id, seq);

-- Supplier registry fields the matching service needs.
ALTER TABLE supplier
  ADD COLUMN public_id text UNIQUE,
  ADD COLUMN categories text[] NOT NULL DEFAULT '{}',
  ADD COLUMN moq_min numeric(20,6),
  ADD COLUMN moq_unit text,
  ADD COLUMN export_regions text[] NOT NULL DEFAULT '{}',
  ADD COLUMN is_fixture boolean NOT NULL DEFAULT false;
CREATE INDEX ON supplier USING gin (categories);

CREATE TABLE category (
  slug text PRIMARY KEY,
  label text NOT NULL,
  keywords text[] NOT NULL
);
INSERT INTO category VALUES
  ('textiles', 'Textiles and fabrics', '{fabric,fabrics,textile,textiles,wool,cotton,linen,silk,upholstery,curtain,drapery,felt,burel,yarn,面料,布料,羊毛,纺织}'),
  ('furniture', 'Furniture', '{furniture,chair,sofa,table,cabinet,家具}'),
  ('lighting', 'Lighting', '{lighting,lamp,luminaire,pendant,灯具,照明}'),
  ('ceramics', 'Ceramics and tiles', '{ceramic,ceramics,tile,tiles,porcelain,陶瓷,瓷砖}'),
  ('packaging', 'Packaging', '{packaging,box,carton,bottle,container,包装}'),
  ('cnc_machining', 'CNC machining', '{cnc,machining,milling,turning,aluminium,aluminum,6061,机加工}'),
  ('small_appliances', 'Small appliances', '{appliance,coffee,espresso,kettle,blender,小家电}');

ALTER TABLE rfq ALTER COLUMN category SET DEFAULT 'general';

-- Why each supplier was proposed, so the operator reviews the same reasons the buyer was given.
ALTER TABLE rfq_approval ADD COLUMN match_details jsonb NOT NULL DEFAULT '[]';

-- Quotes become visible to the buyer only after an operator releases them.
ALTER TABLE quote
  ADD COLUMN released_at timestamptz,
  ADD COLUMN released_by text;

ALTER TABLE rfq_dispatch
  ADD COLUMN reply_token text UNIQUE,
  ADD COLUMN email_subject text,
  ADD COLUMN email_body text,
  ADD COLUMN reminder_sent_at timestamptz,
  ADD COLUMN failure_reason text;

CREATE TABLE outbox_email (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dispatch_id uuid REFERENCES rfq_dispatch(id),
  kind text NOT NULL CHECK (kind IN ('rfq','reminder')),
  to_address text NOT NULL,
  reply_to text,
  subject text NOT NULL,
  body_text text NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sending','sent','failed')),
  provider_id text,
  attempts int NOT NULL DEFAULT 0,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  locked_until timestamptz,
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  sent_at timestamptz,
  UNIQUE (dispatch_id, kind)
);
CREATE INDEX ON outbox_email (status, next_attempt_at);

CREATE TABLE inbound_email (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  provider_id text UNIQUE,
  dispatch_id uuid REFERENCES rfq_dispatch(id),
  from_address text,
  to_address text,
  subject text,
  body_text text,
  triage_status text NOT NULL DEFAULT 'new' CHECK (triage_status IN ('new','attached','ignored')),
  received_at timestamptz NOT NULL DEFAULT now()
);

-- Pushes to the host site's Worker (e.g. "a quote is ready") so it can show an unread badge.
CREATE TABLE site_notification (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  site_id uuid NOT NULL REFERENCES site(id),
  session_id uuid NOT NULL,
  project_id uuid NOT NULL,
  type text NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','delivered','failed')),
  attempts int NOT NULL DEFAULT 0,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz
);
CREATE INDEX ON site_notification (status, next_attempt_at);

CREATE TABLE ops_user (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email text NOT NULL UNIQUE,
  name text NOT NULL,
  password_hash text NOT NULL,
  role text NOT NULL DEFAULT 'operator' CHECK (role IN ('operator','admin')),
  disabled_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops_session (
  token_hash bytea PRIMARY KEY,
  ops_user_id uuid NOT NULL REFERENCES ops_user(id),
  csrf text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
