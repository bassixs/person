"""E040 PostgreSQL outbox, execution state and payment evidence.

Revision ID: 0010
Revises: 0009
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.execute("""CREATE TABLE queue_epochs (
	id UUID NOT NULL,
	opened_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	actor_id UUID NOT NULL,
	reason VARCHAR(500) NOT NULL,
	CONSTRAINT pk_queue_epochs PRIMARY KEY (id)
)""")
    op.execute("""CREATE TABLE queue_control (
	id INTEGER NOT NULL,
	mode VARCHAR(16) DEFAULT 'closed' NOT NULL,
	epoch_id UUID,
	maintenance_at TIMESTAMP WITH TIME ZONE,
	CONSTRAINT pk_queue_control PRIMARY KEY (id),
	CONSTRAINT ck_queue_control_singleton CHECK (id = 1),
	CONSTRAINT ck_queue_control_mode_valid CHECK (mode IN ('closed','open','draining')),
	CONSTRAINT ck_queue_control_open_requires_epoch CHECK (mode = 'closed' OR epoch_id IS NOT NULL),
	CONSTRAINT fk_queue_control_epoch_id_queue_epochs FOREIGN KEY(epoch_id) REFERENCES queue_epochs (id)
)""")
    op.execute("""CREATE TABLE background_jobs (
	id UUID NOT NULL,
	kind VARCHAR(32) NOT NULL,
	domain_id UUID NOT NULL,
	domain_key VARCHAR(256) NOT NULL,
	scope_key VARCHAR(256) NOT NULL,
	input_digest VARCHAR(64) NOT NULL,
	inputs JSONB NOT NULL,
	actor_id UUID,
	trigger VARCHAR(32) NOT NULL,
	admission VARCHAR(32) NOT NULL,
	epoch_id UUID,
	parent_id UUID,
	scheduled_for TIMESTAMP WITH TIME ZONE,
	state VARCHAR(16) NOT NULL,
	revision INTEGER NOT NULL,
	attempt INTEGER NOT NULL,
	max_attempts INTEGER NOT NULL,
	claim_token UUID,
	lock_pid INTEGER,
	lock_backend_start TIMESTAMP WITH TIME ZONE,
	lease_until TIMESTAMP WITH TIME ZONE,
	heartbeat_at TIMESTAMP WITH TIME ZONE,
	queued_at TIMESTAMP WITH TIME ZONE,
	available_at TIMESTAMP WITH TIME ZONE,
	dispatched_at TIMESTAMP WITH TIME ZONE,
	started_at TIMESTAMP WITH TIME ZONE,
	finished_at TIMESTAMP WITH TIME ZONE,
	reason_code VARCHAR(48),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_background_jobs PRIMARY KEY (id),
	CONSTRAINT ck_background_jobs_kind_valid CHECK (kind IN ('validation', 'lab', 'understanding', 'monitor', 'index', 'signal')),
	CONSTRAINT ck_background_jobs_state_valid CHECK (state IN ('held', 'queued', 'running', 'retry', 'unknown', 'done', 'failed')),
	CONSTRAINT ck_background_jobs_limits_valid CHECK (attempt BETWEEN 0 AND max_attempts AND max_attempts BETWEEN 1 AND 10 AND revision > 0),
	CONSTRAINT ck_background_jobs_lease_valid CHECK ((state = 'running') = (claim_token IS NOT NULL AND lease_until IS NOT NULL AND lock_pid IS NOT NULL AND lock_backend_start IS NOT NULL)),
	CONSTRAINT ck_background_jobs_admission_required CHECK (state NOT IN ('queued','running','retry') OR (epoch_id IS NOT NULL AND queued_at IS NOT NULL AND available_at IS NOT NULL)),
	CONSTRAINT ck_background_jobs_schedule_valid CHECK (scheduled_for IS NULL OR (kind = 'monitor' AND trigger = 'schedule')),
	CONSTRAINT ck_background_jobs_monitor_key_valid CHECK (kind <> 'monitor' OR (domain_key = scope_key AND (trigger = 'schedule') = (scheduled_for IS NOT NULL))),
	CONSTRAINT uq_jobs_schedule UNIQUE (kind, scope_key, scheduled_for),
	CONSTRAINT fk_background_jobs_epoch_id_queue_epochs FOREIGN KEY(epoch_id) REFERENCES queue_epochs (id),
	CONSTRAINT uq_background_jobs_parent_id UNIQUE (parent_id),
	CONSTRAINT fk_background_jobs_parent_id_background_jobs FOREIGN KEY(parent_id) REFERENCES background_jobs (id)
)""")
    op.execute("""CREATE INDEX ix_jobs_due ON background_jobs (epoch_id, state, available_at)""")
    op.execute("""CREATE INDEX ix_jobs_lease ON background_jobs (state, lease_until)""")
    op.execute("""CREATE INDEX ix_jobs_scope ON background_jobs (kind, scope_key)""")
    op.execute("""CREATE UNIQUE INDEX uq_jobs_active_key ON background_jobs (kind, domain_key) WHERE state IN ('queued', 'running', 'retry')""")
    op.execute("""CREATE UNIQUE INDEX uq_jobs_domain_run ON background_jobs (kind, domain_id) WHERE kind IN ('validation','lab','understanding','monitor')""")
    op.execute("""CREATE UNIQUE INDEX uq_jobs_generation ON background_jobs (kind, domain_id, domain_key) WHERE kind IN ('index','signal') AND parent_id IS NULL""")
    op.execute("""CREATE TABLE queue_scopes (
	kind VARCHAR(32) NOT NULL,
	scope_key VARCHAR(256) NOT NULL,
	blocked_operation_id UUID,
	CONSTRAINT pk_queue_scopes PRIMARY KEY (kind, scope_key),
	CONSTRAINT fk_queue_scopes_blocked_operation_id_background_jobs FOREIGN KEY(blocked_operation_id) REFERENCES background_jobs (id)
)""")
    op.execute("""CREATE TABLE queue_schedule_slots (
	scope_key VARCHAR(256) NOT NULL,
	scheduled_for TIMESTAMP WITH TIME ZONE NOT NULL,
	operation_id UUID NOT NULL,
	CONSTRAINT pk_queue_schedule_slots PRIMARY KEY (scope_key, scheduled_for),
	CONSTRAINT fk_queue_schedule_slots_operation_id_background_jobs FOREIGN KEY(operation_id) REFERENCES background_jobs (id)
)""")
    op.execute("""CREATE TABLE queue_intents (
	actor_id UUID NOT NULL,
	key UUID NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	operation_id UUID,
	response JSONB,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_intents PRIMARY KEY (actor_id, key),
	CONSTRAINT fk_queue_intents_operation_id_background_jobs FOREIGN KEY(operation_id) REFERENCES background_jobs (id)
)""")
    op.execute("""CREATE TABLE queue_job_events (
	operation_id UUID NOT NULL,
	revision INTEGER NOT NULL,
	state VARCHAR(16) NOT NULL,
	attempt INTEGER NOT NULL,
	reason_code VARCHAR(48),
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_job_events PRIMARY KEY (operation_id, revision),
	CONSTRAINT fk_queue_job_events_operation_id_background_jobs FOREIGN KEY(operation_id) REFERENCES background_jobs (id)
)""")
    op.execute("""CREATE TABLE queue_paid_steps (
	id UUID NOT NULL,
	operation_id UUID NOT NULL,
	stage VARCHAR(64) NOT NULL,
	unit_key VARCHAR(256) NOT NULL,
	input_digest VARCHAR(64) NOT NULL,
	requested_model VARCHAR(200),
	provider VARCHAR(128) NOT NULL,
	request_meta JSONB NOT NULL,
	reused_from_step_id UUID,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_paid_steps PRIMARY KEY (id),
	CONSTRAINT uq_paid_step_input UNIQUE (operation_id, stage, unit_key, input_digest),
	CONSTRAINT fk_queue_paid_steps_operation_id_background_jobs FOREIGN KEY(operation_id) REFERENCES background_jobs (id),
	CONSTRAINT fk_queue_paid_steps_reused_from_step_id_queue_paid_steps FOREIGN KEY(reused_from_step_id) REFERENCES queue_paid_steps (id)
)""")
    op.execute("""CREATE TABLE queue_paid_attempts (
	id UUID NOT NULL,
	step_id UUID NOT NULL,
	attempt_no INTEGER NOT NULL,
	operation_attempt INTEGER NOT NULL,
	reservation_token UUID NOT NULL,
	reservation_epoch_id UUID NOT NULL,
	send_consumed_at TIMESTAMP WITH TIME ZONE,
	client_request_id UUID NOT NULL,
	state VARCHAR(24) NOT NULL,
	evidence JSONB NOT NULL,
	amount NUMERIC(26, 12),
	currency VARCHAR(16),
	cost_kind VARCHAR(64),
	ai_run_id UUID,
	reconcile_required BOOLEAN NOT NULL,
	reason_code VARCHAR(48),
	reserved_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_paid_attempts PRIMARY KEY (id),
	CONSTRAINT uq_paid_attempt_number UNIQUE (step_id, attempt_no),
	CONSTRAINT fk_queue_paid_attempts_reservation_epoch_id_queue_epochs FOREIGN KEY(reservation_epoch_id) REFERENCES queue_epochs (id),
	CONSTRAINT ck_queue_paid_attempts_attempt_limit CHECK (attempt_no BETWEEN 1 AND 3),
	CONSTRAINT ck_queue_paid_attempts_known_cost_valid CHECK (amount IS NULL OR (amount >= 0 AND currency IS NOT NULL AND cost_kind IS NOT NULL)),
	CONSTRAINT ck_queue_paid_attempts_state_valid CHECK (state IN ('possibly_sent','unknown','confirmed_result','confirmed_error')),
	CONSTRAINT fk_queue_paid_attempts_step_id_queue_paid_steps FOREIGN KEY(step_id) REFERENCES queue_paid_steps (id),
	CONSTRAINT uq_queue_paid_attempts_client_request_id UNIQUE (client_request_id),
	CONSTRAINT uq_queue_paid_attempts_ai_run_id UNIQUE (ai_run_id),
	CONSTRAINT fk_queue_paid_attempts_ai_run_id_ai_runs FOREIGN KEY(ai_run_id) REFERENCES ai_runs (id)
)""")
    op.execute("""CREATE UNIQUE INDEX uq_paid_attempt_unresolved ON queue_paid_attempts (step_id) WHERE state = 'possibly_sent'""")
    op.execute("""CREATE TABLE queue_paid_receipts (
	id UUID NOT NULL,
	attempt_id UUID NOT NULL,
	digest VARCHAR(64) NOT NULL,
	outcome VARCHAR(24) NOT NULL,
	evidence JSONB NOT NULL,
	conflict BOOLEAN NOT NULL,
	recorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_paid_receipts PRIMARY KEY (id),
	CONSTRAINT uq_paid_receipt_evidence UNIQUE (attempt_id, digest),
	CONSTRAINT fk_queue_paid_receipts_attempt_id_queue_paid_attempts FOREIGN KEY(attempt_id) REFERENCES queue_paid_attempts (id)
)""")
    op.execute("""CREATE TABLE queue_paid_artifacts (
	id UUID NOT NULL,
	attempt_id UUID NOT NULL,
	digest VARCHAR(64) NOT NULL,
	payload JSONB NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_paid_artifacts PRIMARY KEY (id),
	CONSTRAINT uq_paid_artifact_digest UNIQUE (attempt_id, digest),
	CONSTRAINT fk_queue_paid_artifacts_attempt_id_queue_paid_attempts FOREIGN KEY(attempt_id) REFERENCES queue_paid_attempts (id)
)""")
    op.execute("""CREATE TABLE queue_retry_authorizations (
	parent_id UUID NOT NULL,
	child_id UUID NOT NULL,
	attempt_id UUID,
	actor_id UUID NOT NULL,
	intent_key UUID NOT NULL,
	reason VARCHAR(500) NOT NULL,
	acknowledged BOOLEAN NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_queue_retry_authorizations PRIMARY KEY (parent_id),
	CONSTRAINT ck_queue_retry_authorizations_reason_valid CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
	CONSTRAINT ck_queue_retry_authorizations_risk_acknowledged CHECK (acknowledged),
	CONSTRAINT fk_queue_retry_authorizations_parent_id_background_jobs FOREIGN KEY(parent_id) REFERENCES background_jobs (id),
	CONSTRAINT uq_queue_retry_authorizations_child_id UNIQUE (child_id),
	CONSTRAINT fk_queue_retry_authorizations_child_id_background_jobs FOREIGN KEY(child_id) REFERENCES background_jobs (id),
	CONSTRAINT uq_queue_retry_authorizations_attempt_id UNIQUE (attempt_id),
	CONSTRAINT fk_queue_retry_authorizations_attempt_id_queue_paid_attempts FOREIGN KEY(attempt_id) REFERENCES queue_paid_attempts (id)
)""")
    op.execute("""INSERT INTO queue_control (id, mode) VALUES (1, 'closed')""")
    op.execute("""CREATE FUNCTION e040_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'E040 evidence is append-only' USING ERRCODE = 'check_violation';
END
$$""")
    op.execute("""CREATE FUNCTION e040_job_event() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF ROW(NEW.id, NEW.kind, NEW.domain_id, NEW.domain_key, NEW.scope_key, NEW.input_digest,
               NEW.inputs, NEW.actor_id, NEW.trigger, NEW.parent_id, NEW.scheduled_for)
           IS DISTINCT FROM
           ROW(OLD.id, OLD.kind, OLD.domain_id, OLD.domain_key, OLD.scope_key, OLD.input_digest,
               OLD.inputs, OLD.actor_id, OLD.trigger, OLD.parent_id, OLD.scheduled_for) THEN
            RAISE EXCEPTION 'E040 operation identity is immutable' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.state <> OLD.state AND NOT (
            (OLD.state = 'held' AND NEW.state IN ('queued','unknown','done','failed')) OR
            (OLD.state = 'queued' AND NEW.state IN ('running','unknown','failed')) OR
            (OLD.state = 'retry' AND NEW.state IN ('running','unknown','failed')) OR
            (OLD.state = 'running' AND NEW.state IN ('retry','unknown','done','failed'))
        ) THEN
            RAISE EXCEPTION 'Invalid E040 state transition' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.revision < OLD.revision OR (NEW.state <> OLD.state AND NEW.revision = OLD.revision) THEN
            RAISE EXCEPTION 'Invalid E040 revision' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.revision = OLD.revision THEN
            RETURN NEW;
        END IF;
    END IF;
    INSERT INTO queue_job_events (operation_id, revision, state, attempt, reason_code)
    VALUES (NEW.id, NEW.revision, NEW.state, NEW.attempt, NEW.reason_code);
    RETURN NEW;
END
$$""")
    op.execute("""CREATE TRIGGER trg_e040_job_event AFTER INSERT OR UPDATE ON background_jobs
FOR EACH ROW EXECUTE FUNCTION e040_job_event()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_epochs
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_intents
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_schedule_slots
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_job_events
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_paid_receipts
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_paid_artifacts
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")
    op.execute("""CREATE TRIGGER trg_e040_append_only BEFORE UPDATE OR DELETE ON queue_retry_authorizations
FOR EACH ROW EXECUTE FUNCTION e040_append_only()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_e040_job_event ON background_jobs")
    op.execute("DROP FUNCTION e040_job_event()")
    op.drop_table("queue_retry_authorizations")
    op.drop_table("queue_paid_artifacts")
    op.drop_table("queue_paid_receipts")
    op.drop_table("queue_paid_attempts")
    op.drop_table("queue_paid_steps")
    op.drop_table("queue_job_events")
    op.drop_table("queue_intents")
    op.drop_table("queue_schedule_slots")
    op.drop_table("queue_scopes")
    op.drop_table("background_jobs")
    op.drop_table("queue_control")
    op.drop_table("queue_epochs")
    op.execute("DROP FUNCTION e040_append_only()")
