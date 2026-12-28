from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from app.config import settings
from sqlalchemy import text

url = settings.database_url.replace('postgres://', 'postgresql+asyncpg://').replace('postgresql://','postgresql+asyncpg://')
engine = create_async_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10)
Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

async def init_db():
    from app.db.models import Base
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Additive migration for existing PostgreSQL installations.
        await conn.execute(text("ALTER TABLE tg_accounts ADD COLUMN IF NOT EXISTS api_id BIGINT"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS personal_parser_cooldown_exempt BOOLEAN NOT NULL DEFAULT FALSE"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_personal_parser_at TIMESTAMPTZ"))
        await conn.execute(text("ALTER TABLE tg_accounts ADD COLUMN IF NOT EXISTS api_hash_encrypted TEXT"))
        await conn.execute(text("CREATE TABLE IF NOT EXISTS chat_rooms (id SERIAL PRIMARY KEY, name VARCHAR(128) NOT NULL, enabled BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"))
        # Older installations may already have chat_rooms.created_at as NOT NULL
        # without a server-side default. Set the default for future SQL inserts.
        await conn.execute(text("ALTER TABLE chat_rooms ALTER COLUMN created_at SET DEFAULT NOW()"))
        await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS room_id INTEGER REFERENCES chat_rooms(id) ON DELETE SET NULL"))
        # Explicitly provide created_at: this also works with legacy tables that
        # were created before the DEFAULT above was installed.
        await conn.execute(text("INSERT INTO chat_rooms (name, enabled, created_at) SELECT 'Основная', TRUE, NOW() WHERE EXISTS (SELECT 1 FROM chats WHERE room_id IS NULL) AND NOT EXISTS (SELECT 1 FROM chat_rooms)"))
        await conn.execute(text("UPDATE chats SET room_id = (SELECT id FROM chat_rooms ORDER BY id LIMIT 1) WHERE room_id IS NULL AND EXISTS (SELECT 1 FROM chat_rooms)"))
        await conn.execute(text("CREATE TABLE IF NOT EXISTS personal_chats (id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, account_id INTEGER NOT NULL REFERENCES tg_accounts(id) ON DELETE CASCADE, peer_id BIGINT NOT NULL, title VARCHAR(255) NOT NULL, username VARCHAR(64), enabled BOOLEAN NOT NULL DEFAULT TRUE, CONSTRAINT uq_personal_chat UNIQUE(user_id, account_id, peer_id))"))
        await conn.execute(text("CREATE TABLE IF NOT EXISTS participant_seen (telegram_user_id BIGINT PRIMARY KEY, username VARCHAR(64), first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), sightings INTEGER NOT NULL DEFAULT 1)"))
        # Tracks whether a discovered NFT owner notification reached the requesting user.
        # Existing orphaned owner_profiles rows remain eligible for delivery.
        await conn.execute(text("ALTER TABLE owner_profiles ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMPTZ"))
