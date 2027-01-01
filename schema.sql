-- PostgreSQL 14+。创建或更新本项目表、约束及索引，保留已有数据。
CREATE TABLE IF NOT EXISTS users (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username VARCHAR(32) NOT NULL,
    password_hash TEXT NOT NULL,
    nickname VARCHAR(40) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT users_username_format CHECK (username ~ '^[A-Za-z0-9_]{3,32}$'),
    CONSTRAINT users_nickname_nonempty CHECK (length(btrim(nickname)) BETWEEN 1 AND 40),
    CONSTRAINT users_password_hash_nonempty CHECK (length(password_hash) > 0),
    CONSTRAINT users_username_unique UNIQUE (username)
);

-- 已建库时仅替换原先限制小写字母的检查约束，保留用户及关联记录。
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'users'::regclass AND conname = 'users_username_format'
          AND strpos(pg_get_constraintdef(oid), '^[a-z0-9_]{3,32}$') > 0
    ) THEN
        ALTER TABLE users DROP CONSTRAINT users_username_format,
            ADD CONSTRAINT users_username_format CHECK (username ~ '^[A-Za-z0-9_]{3,32}$');
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS works (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    douban_id VARCHAR(32) NOT NULL,
    kind VARCHAR(8) NOT NULL DEFAULT 'book',
    title VARCHAR(200) NOT NULL CHECK (length(btrim(title)) > 0),
    year SMALLINT NOT NULL CHECK (year BETWEEN 1 AND 2200),
    creator VARCHAR(300) NOT NULL CHECK (length(btrim(creator)) > 0),
    summary TEXT NOT NULL CHECK (length(btrim(summary)) > 0),
    source_url TEXT NOT NULL,
    source_rating NUMERIC(3,1) NOT NULL CHECK (source_rating BETWEEN 0 AND 10),
    source_rating_count INTEGER NOT NULL CHECK (source_rating_count >= 0),
    collected_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT works_kind CHECK (kind IN ('book', 'movie', 'music')),
    CONSTRAINT works_kind_douban_id UNIQUE (kind, douban_id),
    CONSTRAINT works_id_kind UNIQUE (id, kind)
);

CREATE TABLE IF NOT EXISTS tags (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name VARCHAR(60) NOT NULL UNIQUE CHECK (length(btrim(name)) > 0)
);

CREATE TABLE IF NOT EXISTS work_tags (
    work_id BIGINT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    tag_id BIGINT NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (work_id, tag_id)
);

CREATE TABLE IF NOT EXISTS reviews (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    work_id BIGINT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    rating SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
    body VARCHAR(1000) NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT reviews_one_per_user_work UNIQUE (user_id, work_id)
);

CREATE TABLE IF NOT EXISTS work_statuses (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    work_id BIGINT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    status VARCHAR(8) NOT NULL CHECK (status IN ('wish', 'doing', 'done')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, work_id)
);

CREATE TABLE IF NOT EXISTS lists (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name VARCHAR(80) NOT NULL CHECK (length(btrim(name)) > 0),
    description VARCHAR(1000) NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS list_items (
    list_id BIGINT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    work_id BIGINT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    recommendation VARCHAR(500) NOT NULL CHECK (length(btrim(recommendation)) > 0),
    added_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (list_id, work_id)
);

CREATE TABLE IF NOT EXISTS review_likes (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    review_id BIGINT NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, review_id)
);

CREATE TABLE IF NOT EXISTS follows (
    follower_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    followed_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (follower_id, followed_id),
    CONSTRAINT follows_not_self CHECK (follower_id <> followed_id)
);

-- 保留已有作品的站内编号。先更新作品表，再创建或更新引用它的豆瓣短评表。
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'works'::regclass AND attname = 'kind' AND NOT attisdropped
    ) THEN
        ALTER TABLE works ADD COLUMN kind VARCHAR(8) NOT NULL DEFAULT 'book',
            ADD CONSTRAINT works_kind CHECK (kind IN ('book', 'movie', 'music')),
            DROP CONSTRAINT works_douban_id_key,
            ADD CONSTRAINT works_kind_douban_id UNIQUE (kind, douban_id),
            ADD CONSTRAINT works_id_kind UNIQUE (id, kind);
    ELSIF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'works'::regclass AND conname = 'works_kind'
          AND position('music' IN pg_get_constraintdef(oid)) = 0
    ) THEN
        ALTER TABLE works DROP CONSTRAINT works_kind,
            ADD CONSTRAINT works_kind CHECK (kind IN ('book', 'movie', 'music'));
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS source_comments (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    work_id BIGINT NOT NULL,
    kind VARCHAR(8) NOT NULL DEFAULT 'book',
    source_id VARCHAR(100) NOT NULL,
    author VARCHAR(200) NOT NULL,
    body TEXT NOT NULL CHECK (length(btrim(body)) > 0),
    rating SMALLINT CHECK (rating BETWEEN 1 AND 5),
    published_at TIMESTAMPTZ,
    source_url TEXT NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT source_comments_work_kind FOREIGN KEY (work_id, kind)
        REFERENCES works(id, kind) ON DELETE CASCADE
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'source_comments'::regclass AND attname = 'kind' AND NOT attisdropped
    ) THEN
        ALTER TABLE source_comments ADD COLUMN kind VARCHAR(8) NOT NULL DEFAULT 'book',
            DROP CONSTRAINT source_comments_work_id_fkey,
            ADD CONSTRAINT source_comments_work_kind FOREIGN KEY (work_id, kind)
                REFERENCES works(id, kind) ON DELETE CASCADE;
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_index
        WHERE indrelid = 'source_comments'::regclass
          AND indexrelid = to_regclass('source_comments_source_id_idx')
    ) THEN
        DROP INDEX source_comments_source_id_idx;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS works_title_idx ON works(title);
CREATE INDEX IF NOT EXISTS works_year_id_idx ON works(year DESC, id DESC);
CREATE INDEX IF NOT EXISTS work_tags_tag_work_idx ON work_tags(tag_id, work_id);
CREATE INDEX IF NOT EXISTS reviews_work_updated_idx ON reviews(work_id, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS reviews_user_updated_idx ON reviews(user_id, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS work_statuses_work_idx ON work_statuses(work_id);
CREATE INDEX IF NOT EXISTS lists_user_created_idx ON lists(user_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS list_items_work_idx ON list_items(work_id);
CREATE INDEX IF NOT EXISTS review_likes_review_idx ON review_likes(review_id);
CREATE INDEX IF NOT EXISTS follows_followed_idx ON follows(followed_id, follower_id);
CREATE INDEX IF NOT EXISTS source_comments_work_published_idx ON source_comments(work_id, published_at DESC NULLS LAST, id DESC);

CREATE UNIQUE INDEX IF NOT EXISTS source_comments_kind_source_idx ON source_comments(kind, source_id);
-- 联合外键已限定作品品类，品类内的短评编号唯一即可防止同一作品重复收录。
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'source_comments'::regclass AND conname = 'source_comments_identity'
          AND contype = 'u' AND pg_get_constraintdef(oid) = 'UNIQUE (work_id, source_id)'
    ) AND EXISTS (
        SELECT 1 FROM pg_index
        WHERE indrelid = 'source_comments'::regclass
          AND indexrelid = 'source_comments_kind_source_idx'::regclass
          AND indisvalid AND indisunique AND indpred IS NULL AND indnkeyatts = 2
          AND pg_get_indexdef(indexrelid, 1, true) = 'kind'
          AND pg_get_indexdef(indexrelid, 2, true) = 'source_id'
    ) THEN
        ALTER TABLE source_comments DROP CONSTRAINT source_comments_identity;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS works_kind_year_idx ON works(kind, year DESC, id DESC);
