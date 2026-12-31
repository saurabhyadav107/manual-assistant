CREATE TABLE users (
    id INT IDENTITY PRIMARY KEY,
    email NVARCHAR(254) NOT NULL UNIQUE,
    password_hash VARCHAR(100) NOT NULL,
    role VARCHAR(10) NOT NULL CHECK (role IN ('admin', 'user')),
    active BIT NOT NULL DEFAULT 1,
    token_version INT NOT NULL DEFAULT 0,
    created DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE TABLE login_failures (
    id BIGINT IDENTITY PRIMARY KEY,
    email NVARCHAR(254) NOT NULL,
    ip VARCHAR(64) NOT NULL,
    at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_login_failures_at ON login_failures (at) INCLUDE (email, ip);

CREATE TABLE documents (
    id CHAR(16) NOT NULL PRIMARY KEY,
    name NVARCHAR(260) NOT NULL,
    status VARCHAR(12) NOT NULL CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    error NVARCHAR(500) NULL,
    pages INT NOT NULL DEFAULT 0,
    figures INT NOT NULL DEFAULT 0,
    ocr_pages INT NOT NULL DEFAULT 0,
    embed_model VARCHAR(120) NULL,
    attempts INT NOT NULL DEFAULT 0,
    lease_until DATETIME2 NULL,
    uploaded_by INT NULL REFERENCES users(id),
    created DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_documents_status ON documents (status, created);

CREATE TABLE items (
    id BIGINT IDENTITY PRIMARY KEY,
    doc CHAR(16) NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page INT NOT NULL,
    label INT NOT NULL,
    kind VARCHAR(10) NOT NULL CHECK (kind IN ('text', 'table', 'figure')),
    title NVARCHAR(400) NOT NULL,
    text NVARCHAR(MAX) NOT NULL,
    [file] VARCHAR(60) NULL,
    page_image VARCHAR(60) NOT NULL,
    fig INT NULL,
    refs VARCHAR(400) NOT NULL DEFAULT '[]',
    figrefs VARCHAR(400) NOT NULL DEFAULT '[]',
    emb VARBINARY(MAX) NULL
);
CREATE INDEX ix_items_doc ON items (doc, page);

CREATE TABLE specs (
    id INT IDENTITY PRIMARY KEY,
    product NVARCHAR(60) NOT NULL,
    product_key VARCHAR(60) NOT NULL,
    name NVARCHAR(120) NOT NULL,
    value NVARCHAR(400) NOT NULL,
    source NVARCHAR(300) NOT NULL DEFAULT '',
    checked_by INT NULL REFERENCES users(id),
    updated DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
    CONSTRAINT uq_specs UNIQUE (product_key, name)
);

CREATE TABLE conversations (
    id CHAR(32) NOT NULL PRIMARY KEY,
    user_id INT NOT NULL REFERENCES users(id),
    title NVARCHAR(120) NOT NULL,
    created DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_conversations_user ON conversations (user_id, created DESC);

CREATE TABLE messages (
    id BIGINT IDENTITY PRIMARY KEY,
    conversation CHAR(32) NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role VARCHAR(10) NOT NULL CHECK (role IN ('user', 'assistant')),
    content NVARCHAR(MAX) NOT NULL,
    payload NVARCHAR(MAX) NULL,
    rating SMALLINT NULL,
    created DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_messages_conversation ON messages (conversation, id);
CREATE INDEX ix_messages_created ON messages (created) INCLUDE (conversation, role);

CREATE TABLE reviews (
    id BIGINT IDENTITY PRIMARY KEY,
    message_id BIGINT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    reason NVARCHAR(400) NOT NULL,
    status VARCHAR(10) NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    note NVARCHAR(2000) NULL,
    closed_by INT NULL REFERENCES users(id),
    created DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_reviews_status ON reviews (status, created);

CREATE TABLE meta (k VARCHAR(40) NOT NULL PRIMARY KEY, v BIGINT NOT NULL);
INSERT INTO meta VALUES ('index_version', 1);
