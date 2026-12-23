"""Model calls made through dcta/llm_client.py are replayed in tests, never sent, whatever the shell or .env says.
A test that needs another mode sets CLAUDE_MODE itself with monkeypatch and passes a fake `send`."""
import os

os.environ["CLAUDE_MODE"] = "replay"
