"""Model calls made through dcta/llm_client.py are replayed in tests, never sent, whatever the shell or .env says.
A test that needs another mode sets CLAUDE_MODE itself with monkeypatch and passes a fake `send`."""
import os

os.environ["CLAUDE_MODE"] = "replay"
os.environ["DCTA_ID_KEY"] = "test-key-for-the-ids-of-bank-accounts"      # not a secret; no test reads or makes data/id_key
