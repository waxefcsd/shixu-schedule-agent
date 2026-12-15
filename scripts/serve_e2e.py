"""Isolated browser-test server. Never reuses the user's preview or database."""
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import uvicorn
from backend.app.config import load_settings, LLMConfig
from backend.app.main import create_app

if __name__ == '__main__':
    settings = load_settings()
    if os.environ.get('SCHEDULE_E2E_LIVE') != '1':
        settings.llm = LLMConfig()
    elif not settings.ready:
        raise SystemExit('Live browser tests require configured LLM credentials.')
    with tempfile.TemporaryDirectory(prefix='shixu-e2e-') as directory:
        settings.database_path = str(Path(directory) / 'browser.db')
        app = create_app(settings)
        app.state.store.clock = lambda: datetime(2026, 9, 4, 1, tzinfo=timezone.utc)

        # This route exists ONLY in this temporary test server, never the product.
        # Repeated trials must not inherit events left by a previous trial.
        @app.post('/__test/reset')
        def reset():
            with app.state.store.db(True) as db:
                for table in ['reversals', 'run_events', 'runs', 'operations', 'requests', 'messages', 'events', 'conversations']:
                    db.execute(f'DELETE FROM {table}')
            return {'status': 'reset'}

        uvicorn.run(app, host='127.0.0.1', port=8001)
