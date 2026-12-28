-- Chem Process Studio: PostgreSQL 15+ / pgvector reference schema
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE cleanup_jobs (
	id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	document_id UUID, 
	kind VARCHAR(20) NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	attempts INTEGER NOT NULL, 
	max_attempts INTEGER NOT NULL, 
	last_error TEXT, 
	scheduled_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	next_attempt_at TIMESTAMP WITHOUT TIME ZONE, 
	completed_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT cleanup_jobs_kind_check CHECK (kind IN ('document','user')), 
	CONSTRAINT cleanup_jobs_status_check CHECK (status IN ('pending','in_progress','completed','failed')), 
	CONSTRAINT cleanup_jobs_attempts_check CHECK (attempts >= 0), 
	CONSTRAINT cleanup_jobs_max_attempts_check CHECK (max_attempts > 0)
);
CREATE INDEX idx_cleanup_jobs_document ON cleanup_jobs (document_id);
CREATE INDEX idx_cleanup_jobs_status ON cleanup_jobs (status, next_attempt_at);
CREATE INDEX idx_cleanup_jobs_user ON cleanup_jobs (user_id);

CREATE TABLE users (
	id UUID NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	hashed_password VARCHAR(255), 
	full_name VARCHAR(255), 
	organization VARCHAR(255), 
	role VARCHAR(50) NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT users_role_check CHECK (role IN ('user','admin','service')), 
	UNIQUE (email)
);

CREATE TABLE api_keys (
	id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	key_prefix VARCHAR(16) NOT NULL, 
	key_hash VARCHAR(255) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	scopes JSONB NOT NULL, 
	expires_at TIMESTAMP WITHOUT TIME ZONE, 
	last_used_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	revoked_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	UNIQUE (key_hash)
);
CREATE INDEX ix_api_keys_key_prefix ON api_keys (key_prefix);
CREATE INDEX ix_api_keys_user_id ON api_keys (user_id);

CREATE TABLE documents (
	id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	filename VARCHAR(512) NOT NULL, 
	object_key VARCHAR(1024) NOT NULL, 
	file_size_bytes BIGINT NOT NULL, 
	mime_type VARCHAR(100), 
	total_pages INTEGER, 
	chunk_count INTEGER NOT NULL, 
	ingestion_status VARCHAR(30) NOT NULL, 
	ingestion_error TEXT, 
	checksum_sha256 VARCHAR(64) NOT NULL, 
	indexing_version VARCHAR(64), 
	indexing_fingerprint VARCHAR(64), 
	indexing_status VARCHAR(30) NOT NULL, 
	embedding_model VARCHAR(255), 
	embedding_model_revision VARCHAR(100), 
	embedding_dimension INTEGER, 
	chroma_collection VARCHAR(255), 
	bm25_indexed BOOLEAN NOT NULL, 
	deletion_status VARCHAR(30) NOT NULL, 
	metadata JSONB NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	deleted_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT documents_ingestion_status_check CHECK (ingestion_status IN ('pending','processing','completed','failed','repair_required')), 
	CONSTRAINT documents_indexing_status_check CHECK (indexing_status IN ('pending','indexing','indexed','failed','repair_required')), 
	CONSTRAINT documents_deletion_status_check CHECK (deletion_status IN ('active','deletion_pending','cleanup_in_progress','deleted','cleanup_failed')), 
	CONSTRAINT documents_file_size_check CHECK (file_size_bytes >= 0), 
	CONSTRAINT documents_total_pages_check CHECK (total_pages >= 0), 
	CONSTRAINT documents_chunk_count_check CHECK (chunk_count >= 0), 
	CONSTRAINT uq_documents_id_user UNIQUE (id, user_id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	UNIQUE (object_key)
);
CREATE INDEX idx_documents_checksum ON documents (checksum_sha256);
CREATE INDEX idx_documents_indexing_version ON documents (user_id, indexing_version);
CREATE INDEX idx_documents_user ON documents (user_id) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX uq_documents_user_checksum_active ON documents (user_id, checksum_sha256) WHERE deleted_at IS NULL;

CREATE TABLE workflow_runs (
	id UUID NOT NULL, 
	user_id UUID, 
	session_id VARCHAR(64), 
	task_type VARCHAR(50) NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	current_agent VARCHAR(50), 
	current_step INTEGER, 
	smiles TEXT NOT NULL, 
	canonical_smiles TEXT, 
	conditions JSONB NOT NULL, 
	mechanism VARCHAR(255), 
	user_query TEXT, 
	state_snapshot JSONB NOT NULL, 
	started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	completed_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT runs_task_type_check CHECK (task_type IN ('prediction','validation','explanation')), 
	CONSTRAINT runs_status_check CHECK (status IN ('initialized','running','human_review','completed','failed','cancelled')), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE SET NULL
);
CREATE INDEX idx_runs_session ON workflow_runs (session_id);
CREATE INDEX idx_runs_user_history ON workflow_runs (user_id, created_at DESC);

CREATE TABLE audit_logs (
	id UUID NOT NULL, 
	user_id UUID, 
	workflow_run_id UUID, 
	action VARCHAR(100) NOT NULL, 
	resource_type VARCHAR(50), 
	resource_id UUID, 
	details JSONB NOT NULL, 
	ip_address INET, 
	user_agent TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(workflow_run_id) REFERENCES workflow_runs (id) ON DELETE SET NULL
);
CREATE INDEX idx_audit_user_time ON audit_logs (user_id, created_at DESC);

CREATE TABLE document_chunks (
	id UUID NOT NULL, 
	document_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	chunk_id VARCHAR(128) NOT NULL, 
	chunk_text TEXT NOT NULL, 
	page_number INTEGER NOT NULL, 
	chunk_index INTEGER NOT NULL, 
	section_heading VARCHAR(512), 
	char_start INTEGER, 
	char_end INTEGER, 
	token_count INTEGER, 
	content_hash VARCHAR(64), 
	indexing_version VARCHAR(64) NOT NULL, 
	chroma_indexed BOOLEAN NOT NULL, 
	bm25_indexed BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_document_chunks_document_user FOREIGN KEY(document_id, user_id) REFERENCES documents (id, user_id) ON DELETE CASCADE, 
	CONSTRAINT uq_chunks_chunk_id UNIQUE (chunk_id), 
	CONSTRAINT uq_chunks_id_document_user UNIQUE (chunk_id, document_id, user_id), 
	CONSTRAINT uq_chunks_document_version_index UNIQUE (document_id, indexing_version, chunk_index), 
	CONSTRAINT chunks_page_number_check CHECK (page_number > 0), 
	CONSTRAINT chunks_chunk_index_check CHECK (chunk_index >= 0), 
	CONSTRAINT chunks_char_start_check CHECK (char_start >= 0), 
	CONSTRAINT chunks_char_end_check CHECK (char_end >= char_start), 
	CONSTRAINT chunks_token_count_check CHECK (token_count >= 0)
);
CREATE INDEX idx_chunks_document ON document_chunks (document_id);
CREATE INDEX idx_chunks_indexing_version ON document_chunks (user_id, indexing_version);
CREATE INDEX idx_chunks_user ON document_chunks (user_id);

CREATE TABLE document_pages (
	id UUID NOT NULL, 
	document_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	page_number INTEGER NOT NULL, 
	page_text TEXT NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_document_pages_document_user FOREIGN KEY(document_id, user_id) REFERENCES documents (id, user_id) ON DELETE CASCADE, 
	CONSTRAINT uq_document_pages_document_page UNIQUE (document_id, page_number), 
	CONSTRAINT document_pages_page_number_check CHECK (page_number > 0)
);
CREATE INDEX idx_document_pages_document ON document_pages (document_id);
CREATE INDEX idx_document_pages_user ON document_pages (user_id);

CREATE TABLE index_manifests (
	id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	document_id UUID NOT NULL, 
	indexing_version VARCHAR(64) NOT NULL, 
	indexing_fingerprint VARCHAR(64) NOT NULL, 
	expected_chunk_count INTEGER NOT NULL, 
	embedding_model VARCHAR(255) NOT NULL, 
	embedding_model_revision VARCHAR(100) NOT NULL, 
	embedding_dimension INTEGER NOT NULL, 
	configuration JSONB NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	last_verified_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_index_manifests_document_user FOREIGN KEY(document_id, user_id) REFERENCES documents (id, user_id) ON DELETE CASCADE, 
	CONSTRAINT uq_manifest_document_version UNIQUE (document_id, indexing_version), 
	CONSTRAINT index_manifests_status_check CHECK (status IN ('pending','indexing','complete','failed','repair_required','superseded')), 
	CONSTRAINT index_manifests_expected_chunks_check CHECK (expected_chunk_count >= 0), 
	CONSTRAINT index_manifests_dimension_check CHECK (embedding_dimension > 0)
);
CREATE INDEX idx_manifests_status ON index_manifests (status);
CREATE INDEX idx_manifests_user_document ON index_manifests (user_id, document_id);

CREATE TABLE predictions (
	id UUID NOT NULL, 
	workflow_run_id UUID NOT NULL, 
	attempt_no INTEGER NOT NULL, 
	prediction TEXT NOT NULL, 
	confidence FLOAT, 
	prediction_mechanism TEXT, 
	prediction_metadata JSONB NOT NULL, 
	validation_results JSONB NOT NULL, 
	validation_score FLOAT, 
	warnings JSONB NOT NULL, 
	model_name VARCHAR(255), 
	model_version VARCHAR(255), 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	completed_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT predictions_attempt_no_check CHECK (attempt_no > 0), 
	CONSTRAINT predictions_confidence_check CHECK (confidence BETWEEN 0 AND 1), 
	CONSTRAINT predictions_validation_score_check CHECK (validation_score BETWEEN 0 AND 1), 
	CONSTRAINT uq_predictions_run_attempt UNIQUE (workflow_run_id, attempt_no), 
	FOREIGN KEY(workflow_run_id) REFERENCES workflow_runs (id) ON DELETE CASCADE
);
CREATE INDEX idx_predictions_run ON predictions (workflow_run_id, created_at DESC);

CREATE TABLE workflow_run_documents (
	workflow_run_id UUID NOT NULL, 
	document_id UUID NOT NULL, 
	role VARCHAR(20) NOT NULL, 
	retrieval_score FLOAT, 
	PRIMARY KEY (workflow_run_id, document_id), 
	CONSTRAINT run_docs_role_check CHECK (role IN ('selected','retrieved','citation')), 
	FOREIGN KEY(workflow_run_id) REFERENCES workflow_runs (id) ON DELETE CASCADE, 
	FOREIGN KEY(document_id) REFERENCES documents (id) ON DELETE RESTRICT
);

CREATE TABLE workflow_steps (
	id UUID NOT NULL, 
	workflow_run_id UUID NOT NULL, 
	step_number INTEGER NOT NULL, 
	attempt_no INTEGER NOT NULL, 
	agent_name VARCHAR(50) NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	input_state JSONB, 
	output_state JSONB, 
	error_message TEXT, 
	middleware_results JSONB NOT NULL, 
	started_at TIMESTAMP WITHOUT TIME ZONE, 
	completed_at TIMESTAMP WITHOUT TIME ZONE, 
	duration_ms INTEGER, 
	PRIMARY KEY (id), 
	CONSTRAINT steps_step_number_check CHECK (step_number >= 0), 
	CONSTRAINT steps_attempt_no_check CHECK (attempt_no > 0), 
	CONSTRAINT steps_status_check CHECK (status IN ('pending','running','completed','failed','skipped')), 
	CONSTRAINT steps_duration_check CHECK (duration_ms >= 0), 
	CONSTRAINT uq_steps_run_step_attempt UNIQUE (workflow_run_id, step_number, attempt_no), 
	FOREIGN KEY(workflow_run_id) REFERENCES workflow_runs (id) ON DELETE CASCADE
);
CREATE INDEX idx_steps_run ON workflow_steps (workflow_run_id, step_number);

CREATE TABLE document_embeddings (
	id UUID NOT NULL, 
	chunk_id VARCHAR(128) NOT NULL, 
	document_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	embedding VECTOR(384) NOT NULL, 
	embedding_model VARCHAR(255) NOT NULL, 
	embedding_model_revision VARCHAR(100) NOT NULL, 
	indexing_version VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_embeddings_chunk_owner FOREIGN KEY(chunk_id, document_id, user_id) REFERENCES document_chunks (chunk_id, document_id, user_id) ON DELETE CASCADE, 
	CONSTRAINT uq_embeddings_chunk_id UNIQUE (chunk_id), 
	CONSTRAINT embeddings_model_not_empty_check CHECK (embedding_model <> '')
);
CREATE INDEX idx_embeddings_document ON document_embeddings (document_id);
CREATE INDEX idx_embeddings_user ON document_embeddings (user_id);
CREATE INDEX idx_embeddings_user_document_version ON document_embeddings (user_id, document_id, indexing_version);
CREATE INDEX ix_document_embeddings_vector_hnsw ON document_embeddings USING hnsw (embedding vector_cosine_ops);

CREATE TABLE human_reviews (
	id UUID NOT NULL, 
	workflow_run_id UUID NOT NULL, 
	prediction_id UUID, 
	reviewer_id UUID, 
	mode VARCHAR(30) NOT NULL, 
	decision VARCHAR(20) NOT NULL, 
	comment TEXT, 
	edited_fields JSONB NOT NULL, 
	payload_snapshot JSONB NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	resolved_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT reviews_mode_check CHECK (mode IN ('pre_prediction','post_prediction')), 
	CONSTRAINT reviews_decision_check CHECK (decision IN ('approve','reject','retry','modify')), 
	FOREIGN KEY(workflow_run_id) REFERENCES workflow_runs (id) ON DELETE CASCADE, 
	FOREIGN KEY(prediction_id) REFERENCES predictions (id) ON DELETE SET NULL, 
	FOREIGN KEY(reviewer_id) REFERENCES users (id) ON DELETE SET NULL
);
CREATE INDEX idx_reviews_run ON human_reviews (workflow_run_id, created_at DESC);

CREATE TABLE index_manifest_chunks (
	id UUID NOT NULL, 
	manifest_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	document_id UUID NOT NULL, 
	chunk_id VARCHAR(128) NOT NULL, 
	chunk_index INTEGER NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	page_number INTEGER NOT NULL, 
	token_count INTEGER NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_manifest_chunks_index UNIQUE (manifest_id, chunk_index), 
	CONSTRAINT uq_manifest_chunks_chunk UNIQUE (manifest_id, chunk_id), 
	FOREIGN KEY(manifest_id) REFERENCES index_manifests (id) ON DELETE CASCADE
);
CREATE INDEX idx_manifest_chunks_document ON index_manifest_chunks (document_id);
CREATE INDEX idx_manifest_chunks_manifest ON index_manifest_chunks (manifest_id);
CREATE INDEX idx_manifest_chunks_user ON index_manifest_chunks (user_id);

CREATE TABLE idempotency_records (
	id UUID NOT NULL,
	user_id UUID NOT NULL,
	endpoint VARCHAR(100) NOT NULL,
	idempotency_key VARCHAR(255) NOT NULL,
	request_hash VARCHAR(64) NOT NULL,
	status VARCHAR(20) NOT NULL,
	response_status_code INTEGER,
	response_body JSONB,
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_idempotency_user_endpoint_key UNIQUE (user_id, endpoint, idempotency_key),
	CONSTRAINT idempotency_records_status_check CHECK (status IN ('processing','completed')),
	CONSTRAINT idempotency_records_response_status_check CHECK (response_status_code IS NULL OR (response_status_code >= 100 AND response_status_code < 600)),
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE INDEX idx_idempotency_expires_at ON idempotency_records (expires_at);
CREATE INDEX idx_idempotency_user_endpoint ON idempotency_records (user_id, endpoint);

