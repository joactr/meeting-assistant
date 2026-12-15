CREATE INDEX search_chunks_freshness ON search_chunks(meeting_id, run_id, source_revision);
CREATE TABLE search_documents(id TEXT PRIMARY KEY,source_type TEXT NOT NULL CHECK(source_type IN('note','action','minutes')),target_id TEXT NOT NULL,meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,section_label TEXT NOT NULL DEFAULT '',text TEXT NOT NULL,anchor_utterance_id TEXT,anchor_ms INTEGER,source_revision INTEGER NOT NULL DEFAULT 0,updated_at INTEGER NOT NULL,UNIQUE(source_type,meeting_id,target_id));
CREATE INDEX search_documents_meeting_source ON search_documents(meeting_id,source_type);
CREATE VIRTUAL TABLE search_doc_fts USING fts5(doc_id UNINDEXED,text,tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER search_documents_insert AFTER INSERT ON search_documents BEGIN
    INSERT INTO search_doc_fts(rowid,doc_id,text) VALUES(new.rowid,new.id,new.text);
END;
CREATE TRIGGER search_documents_delete AFTER DELETE ON search_documents BEGIN
    DELETE FROM search_doc_fts WHERE rowid=old.rowid;
END;

-- The migration and subsequent writes use the same projection. Searches never have to
-- enumerate the workspace or decode historical minutes to detect an edit.
CREATE VIEW search_notes AS
SELECT 'note:'||id AS id, 'note', id AS target_id, meeting_id, trim(coalesce(heading,'')),
       trim(coalesce(heading,'')||char(10)||body_markdown, char(10)||' '),
       anchor_utterance_id, anchor_ms, revision, updated_at FROM notes;
CREATE VIEW search_actions AS
SELECT 'action:'||id AS id, 'action', id AS target_id, meeting_id, '',
       description||coalesce(' · '||nullif(assignee_text,''),'')||coalesce(' · '||coalesce(due_date,deadline_text),''),
       NULL, NULL, revision, updated_at FROM actions;
CREATE VIEW search_minutes AS
SELECT 'minutes:'||d.meeting_id||':'||json_extract(s.value,'$.id'), 'minutes',
       json_extract(s.value,'$.id'), d.meeting_id AS meeting_id, coalesce(json_extract(s.value,'$.title'),''),
       trim(coalesce(json_extract(s.value,'$.title'),'')||char(10)||coalesce(json_extract(s.value,'$.text'),''),char(10)||' '),
       NULL, NULL, d.revision, d.updated_at
FROM workflow_documents d, json_each(d.payload_json,'$.sections') s
WHERE d.collection='minutes_approved' AND json_extract(s.value,'$.id') IS NOT NULL;

INSERT INTO search_documents SELECT * FROM search_notes;
INSERT INTO search_documents SELECT * FROM search_actions;
INSERT INTO search_documents SELECT * FROM search_minutes;

CREATE TRIGGER search_note_insert AFTER INSERT ON notes BEGIN
    INSERT INTO search_documents SELECT * FROM search_notes WHERE target_id=new.id;
END;
CREATE TRIGGER search_note_update AFTER UPDATE ON notes BEGIN
    DELETE FROM search_documents WHERE id='note:'||old.id;
    INSERT INTO search_documents SELECT * FROM search_notes WHERE target_id=new.id;
END;
CREATE TRIGGER search_note_delete AFTER DELETE ON notes BEGIN
    DELETE FROM search_documents WHERE id='note:'||old.id;
END;
CREATE TRIGGER search_action_insert AFTER INSERT ON actions BEGIN
    INSERT INTO search_documents SELECT * FROM search_actions WHERE target_id=new.id;
END;
CREATE TRIGGER search_action_update AFTER UPDATE ON actions BEGIN
    DELETE FROM search_documents WHERE id='action:'||old.id;
    INSERT INTO search_documents SELECT * FROM search_actions WHERE target_id=new.id;
END;
CREATE TRIGGER search_action_delete AFTER DELETE ON actions BEGIN
    DELETE FROM search_documents WHERE id='action:'||old.id;
END;
CREATE TRIGGER search_minutes_insert AFTER INSERT ON workflow_documents WHEN new.collection='minutes_approved' BEGIN
    INSERT INTO search_documents SELECT * FROM search_minutes WHERE meeting_id=new.meeting_id;
END;
CREATE TRIGGER search_minutes_update AFTER UPDATE ON workflow_documents WHEN new.collection='minutes_approved' BEGIN
    DELETE FROM search_documents WHERE meeting_id=old.meeting_id AND source_type='minutes';
    INSERT INTO search_documents SELECT * FROM search_minutes WHERE meeting_id=new.meeting_id;
END;
CREATE TRIGGER search_minutes_delete AFTER DELETE ON workflow_documents WHEN old.collection='minutes_approved' BEGIN
    DELETE FROM search_documents WHERE meeting_id=old.meeting_id AND source_type='minutes';
END;
PRAGMA user_version=9;
