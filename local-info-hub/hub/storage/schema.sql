-- Personal IM Data Hub - Multi-Platform SQLite Warehouse Schema
-- Unifies WeChat, DingTalk, and QQ/TIM into a single queryable store.

-- 1. Contacts
CREATE TABLE IF NOT EXISTS contacts (
    platform TEXT NOT NULL DEFAULT 'wechat',
    account_id TEXT NOT NULL,
    username TEXT NOT NULL,
    alias TEXT,
    nickname TEXT,
    remark TEXT,
    display_name TEXT,
    contact_type TEXT,
    extra_info TEXT,
    updated_at INTEGER,
    PRIMARY KEY (platform, username)
);

CREATE INDEX IF NOT EXISTS idx_contacts_display_name ON contacts(display_name);
CREATE INDEX IF NOT EXISTS idx_contacts_platform ON contacts(platform);

-- 2. Sessions
CREATE TABLE IF NOT EXISTS sessions (
    platform TEXT NOT NULL DEFAULT 'wechat',
    account_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    display_name TEXT,
    last_message_time INTEGER,
    summary TEXT,
    unread_count INTEGER DEFAULT 0,
    is_pinned INTEGER DEFAULT 0,
    updated_at INTEGER,
    PRIMARY KEY (platform, session_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_last_time ON sessions(last_message_time DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_platform ON sessions(platform);

-- 3. Media Records
CREATE TABLE IF NOT EXISTS media_records (
    platform TEXT NOT NULL DEFAULT 'wechat',
    account_id TEXT NOT NULL,
    md5 TEXT NOT NULL,
    kind TEXT,
    file_name TEXT,
    file_size INTEGER DEFAULT 0,
    local_path TEXT,
    exists_on_disk INTEGER DEFAULT 0,
    dir1 TEXT,
    dir2 TEXT,
    updated_at INTEGER,
    PRIMARY KEY (platform, md5)
);

CREATE INDEX IF NOT EXISTS idx_media_filename ON media_records(file_name);
CREATE INDEX IF NOT EXISTS idx_media_platform ON media_records(platform);

-- 4. Messages
CREATE TABLE IF NOT EXISTS messages (
    msg_key TEXT PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'wechat',
    account_id TEXT NOT NULL,
    talker TEXT NOT NULL,
    server_id TEXT,
    local_id INTEGER,
    create_time INTEGER NOT NULL,
    is_sender INTEGER DEFAULT 0,
    sender_username TEXT,
    sender_display_name TEXT,
    message_type TEXT NOT NULL,
    raw_content TEXT,
    parsed_content TEXT,
    media_path TEXT,
    media_name TEXT,
    media_size INTEGER,
    extra_info TEXT,
    created_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_messages_platform_talker ON messages(platform, talker, create_time DESC);
CREATE INDEX IF NOT EXISTS idx_messages_platform_time ON messages(platform, create_time DESC);
CREATE INDEX IF NOT EXISTS idx_messages_create_time ON messages(create_time DESC);
CREATE INDEX IF NOT EXISTS idx_messages_type ON messages(message_type);

-- 5. Full-Text Search Virtual Table (FTS5)
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    msg_key UNINDEXED,
    platform,
    talker UNINDEXED,
    sender_display_name,
    parsed_content,
    media_name,
    tokenize = 'unicode61'
);

-- 6. Triggers for Automatic FTS Index Maintenance
CREATE TRIGGER IF NOT EXISTS trg_messages_ai AFTER INSERT ON messages
BEGIN
    INSERT INTO messages_fts (msg_key, platform, talker, sender_display_name, parsed_content, media_name)
    VALUES (new.msg_key, new.platform, new.talker, new.sender_display_name, new.parsed_content, new.media_name);
END;

CREATE TRIGGER IF NOT EXISTS trg_messages_ad AFTER DELETE ON messages
BEGIN
    DELETE FROM messages_fts WHERE msg_key = old.msg_key;
END;

CREATE TRIGGER IF NOT EXISTS trg_messages_au AFTER UPDATE ON messages
BEGIN
    DELETE FROM messages_fts WHERE msg_key = old.msg_key;
    INSERT INTO messages_fts (msg_key, platform, talker, sender_display_name, parsed_content, media_name)
    VALUES (new.msg_key, new.platform, new.talker, new.sender_display_name, new.parsed_content, new.media_name);
END;

-- 7. Sync Checkpoints and History
CREATE TABLE IF NOT EXISTS sync_checkpoints (
    platform TEXT NOT NULL DEFAULT 'wechat',
    account_id TEXT NOT NULL,
    last_sync_time INTEGER NOT NULL,
    newest_msg_time INTEGER,
    messages_count INTEGER DEFAULT 0,
    status TEXT DEFAULT 'ok',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (platform, account_id)
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL DEFAULT 'wechat',
    account_id TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    status TEXT NOT NULL,
    new_messages INTEGER DEFAULT 0,
    elapsed_ms REAL DEFAULT 0,
    detail TEXT,
    created_at INTEGER NOT NULL
);
