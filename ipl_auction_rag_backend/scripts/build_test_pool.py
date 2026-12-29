"""
build_test_pool.py
The player table the tests read, from the committed spreadsheet.

The usual ingestion without its second half: the vector index needs a large
model download, and no test asks for it. Refuses to touch a table that already
has players, so it cannot replace a developer's own.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import get_settings  # noqa: E402

get_settings().DATABASE_URL = ""

from db import get_player_db  # noqa: E402
from ingestion import data_loader  # noqa: E402
from ingestion.jersey_numbers import sync_jersey_numbers  # noqa: E402


class NoVectors:
    def reset_collection(self) -> None: ...

    def add_documents(self, texts, metadatas, ids) -> int:
        return 0


if __name__ == "__main__":
    path = Path(get_settings().SQLITE_DB_PATH)
    if path.exists():
        sys.exit(f"{path} already exists; not touching it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    data_loader.ChromaManager = NoVectors
    print(data_loader.run_ingestion())
    db = get_player_db()
    if hasattr(db, "migrate"):
        db.migrate()
    sync_jersey_numbers()
