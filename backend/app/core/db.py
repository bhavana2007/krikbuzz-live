from collections.abc import Iterator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from app.core.config import settings


def normalize_database_url(url: str) -> str:
    """Normalize Postgres URLs for psycopg v3 while leaving other schemes intact."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


database_url = normalize_database_url(settings.database_url)
engine = create_engine(
    database_url,
    connect_args={"check_same_thread": False}
    if database_url.startswith("sqlite")
    else {},
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


def initialize_database(db_engine: Engine = engine) -> None:
    """Create missing tables and apply safe, additive upgrades to existing databases."""
    Base.metadata.create_all(db_engine)
    inspector = inspect(db_engine)
    match_columns = {column["name"] for column in inspector.get_columns("matches")}
    ball_columns = {column["name"] for column in inspector.get_columns("balls")}
    legacy_ball_numbering = "ball" not in ball_columns

    timestamp_type = (
        "TIMESTAMP WITH TIME ZONE"
        if db_engine.dialect.name == "postgresql"
        else "TIMESTAMP"
    )
    match_additions = {
        "cycle": "INTEGER NOT NULL DEFAULT 1",
        "max_overs": "INTEGER NOT NULL DEFAULT 20",
        "striker_name": "VARCHAR(120)",
        "non_striker_name": "VARCHAR(120)",
        "next_batter_number": "INTEGER NOT NULL DEFAULT 3",
        "next_delivery_at": timestamp_type,
    }
    ball_additions = {
        "cycle": "INTEGER NOT NULL DEFAULT 1",
        "ball": "INTEGER NOT NULL DEFAULT 1",
        "batter_runs": "INTEGER NOT NULL DEFAULT 0",
        "extras": "INTEGER NOT NULL DEFAULT 0",
        "batter_name": "VARCHAR(120)",
    }
    commentary_columns = {
        column["name"] for column in inspector.get_columns("commentary")
    }

    with db_engine.begin() as connection:
        for name, definition in match_additions.items():
            if name not in match_columns:
                connection.execute(text(f"ALTER TABLE matches ADD COLUMN {name} {definition}"))
        for name, definition in ball_additions.items():
            if name not in ball_columns:
                connection.execute(text(f"ALTER TABLE balls ADD COLUMN {name} {definition}"))
        if "source" not in commentary_columns:
            connection.execute(
                text(
                    "ALTER TABLE commentary ADD COLUMN "
                    "source VARCHAR(20) NOT NULL DEFAULT 'unknown'"
                )
            )
        prediction_columns = {
            column["name"] for column in inspector.get_columns("predictions")
        }
        if "cycle" not in prediction_columns:
            connection.execute(
                text("ALTER TABLE predictions ADD COLUMN cycle INTEGER NOT NULL DEFAULT 1")
            )
        if "extras" not in ball_columns:
            connection.execute(
                text(
                    "UPDATE balls SET extras = CASE "
                    "WHEN extras_type IN ('wide', 'no-ball') THEN 1 ELSE 0 END"
                )
            )
        if "batter_runs" not in ball_columns:
            connection.execute(
                text(
                    "UPDATE balls SET batter_runs = CASE "
                    "WHEN runs >= extras THEN runs - extras ELSE 0 END"
                )
            )
        if legacy_ball_numbering:
            legal_counts: dict[tuple[str, int, int], int] = {}
            legacy_balls = connection.execute(
                text(
                    "SELECT id, match_id, cycle, innings, legal FROM balls "
                    "ORDER BY match_id, cycle, innings, seq"
                )
            ).mappings()
            for ball in legacy_balls:
                key = (ball["match_id"], ball["cycle"], ball["innings"])
                legal_count = legal_counts.get(key, 0)
                connection.execute(
                    text(
                        "UPDATE balls SET over = :over, ball = :ball "
                        "WHERE id = :id"
                    ),
                    {
                        "id": ball["id"],
                        "over": legal_count // 6 + 1,
                        "ball": legal_count % 6 + 1,
                    },
                )
                if ball["legal"]:
                    legal_counts[key] = legal_count + 1
        connection.execute(
            text(
                "UPDATE matches SET last_seq = "
                "(SELECT MAX(balls.seq) FROM balls WHERE balls.match_id = matches.id) "
                "WHERE last_seq < COALESCE("
                "(SELECT MAX(balls.seq) FROM balls WHERE balls.match_id = matches.id), 0)"
            )
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_balls_match_cycle_innings_seq "
                "ON balls (match_id, cycle, innings, seq)"
            )
        )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_realtime_events_match_id_id "
                "ON realtime_events (match_id, id)"
            )
        )

    _migrate_prediction_uniqueness(db_engine)


def _migrate_prediction_uniqueness(db_engine: Engine) -> None:
    inspector = inspect(db_engine)
    desired = ["user_id", "match_id", "cycle", "innings", "over"]
    old_columns = ["user_id", "match_id", "innings", "over"]
    old_constraints = [
        item
        for item in inspector.get_unique_constraints("predictions")
        if item.get("column_names") == old_columns
    ]
    desired_constraint_exists = any(
        item.get("column_names") == desired
        for item in inspector.get_unique_constraints("predictions")
    )

    if db_engine.dialect.name == "sqlite" and old_constraints:
        with db_engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE predictions_new ("
                    "id INTEGER PRIMARY KEY, "
                    "user_id INTEGER NOT NULL REFERENCES users(id), "
                    "match_id VARCHAR(64) NOT NULL REFERENCES matches(id), "
                    "cycle INTEGER NOT NULL DEFAULT 1, "
                    'innings INTEGER NOT NULL, "over" INTEGER NOT NULL, '
                    "bucket VARCHAR(8) NOT NULL, points INTEGER, "
                    "CONSTRAINT uq_prediction_fan_match_cycle_innings_over "
                    'UNIQUE(user_id, match_id, cycle, innings, "over"))'
                )
            )
            connection.execute(
                text(
                    "INSERT INTO predictions_new "
                    "(id, user_id, match_id, cycle, innings, over, bucket, points) "
                    "SELECT id, user_id, match_id, cycle, innings, over, bucket, points "
                    "FROM predictions"
                )
            )
            connection.execute(text("DROP TABLE predictions"))
            connection.execute(
                text("ALTER TABLE predictions_new RENAME TO predictions")
            )
    elif db_engine.dialect.name != "sqlite":
        with db_engine.begin() as connection:
            for constraint in old_constraints:
                name = constraint.get("name")
                if name:
                    connection.execute(
                        text(f'ALTER TABLE predictions DROP CONSTRAINT "{name}"')
                    )
            if not desired_constraint_exists:
                connection.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "uq_prediction_fan_match_cycle_innings_over "
                        'ON predictions (user_id, match_id, cycle, innings, "over")'
                    )
                )
