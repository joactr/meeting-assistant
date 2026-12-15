CREATE INDEX workflow_documents_collection_order ON workflow_documents(collection, created_at, id);
CREATE INDEX workflow_documents_meeting ON workflow_documents(collection, meeting_id, created_at, id);
CREATE INDEX workflow_documents_project ON workflow_documents(collection, project_id, created_at, id);
CREATE INDEX workflow_documents_state ON workflow_documents(collection, state, created_at, id);
CREATE INDEX workflow_documents_status ON workflow_documents(collection, status, created_at, id);
PRAGMA user_version=7;
