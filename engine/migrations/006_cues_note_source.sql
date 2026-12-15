CREATE TABLE cues_new(id TEXT PRIMARY KEY,meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,kind TEXT NOT NULL,text TEXT NOT NULL,source_utterance_id TEXT REFERENCES utterances(id) ON DELETE CASCADE,source_note_id TEXT REFERENCES notes(id) ON DELETE CASCADE,expires_at INTEGER,dismissed_at INTEGER,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,revision INTEGER NOT NULL DEFAULT 1,extensions_json TEXT NOT NULL DEFAULT '{}',CHECK((source_utterance_id IS NOT NULL)+(source_note_id IS NOT NULL)=1));
INSERT INTO cues_new(id,meeting_id,kind,text,source_utterance_id,source_note_id,expires_at,dismissed_at,created_at,updated_at,revision,extensions_json) SELECT id,meeting_id,kind,text,source_utterance_id,NULL,expires_at,dismissed_at,created_at,updated_at,revision,extensions_json FROM cues;
DROP TABLE cues;
ALTER TABLE cues_new RENAME TO cues;
PRAGMA user_version=6;
