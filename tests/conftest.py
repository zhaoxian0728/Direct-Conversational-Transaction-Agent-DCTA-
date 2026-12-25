"""Model calls made through backend/pipeline/llm_client.py are replayed in tests, never sent, whatever the shell or .env says.
A test that needs another mode sets CLAUDE_MODE itself with monkeypatch and passes a fake `send`."""
import os

os.environ["CLAUDE_MODE"] = "replay"
os.environ["DCTA_ID_KEY"] = "test-key-for-the-ids-of-bank-accounts"      # not a secret; no test reads or makes data/id_key

from sqlalchemy import event      # noqa: E402
from sqlalchemy.engine import Engine      # noqa: E402


@event.listens_for(Engine, "connect")
def _do_not_wait_for_the_disk(dbapi_conn, _record):
    """Test databases are thrown away, so SQLite need not wait until every write is on the disk. That wait made the tests take 15 minutes
    on GitHub's Windows machines. The app itself keeps SQLite's safe default."""
    dbapi_conn.execute("PRAGMA synchronous=OFF")
