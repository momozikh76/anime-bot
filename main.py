from app.backup import restore as restore_db

# Restore the saved database before app.db opens the sqlite file.
restore_db()

from app.health import start_health_server  # noqa: E402
from app.bot import main  # noqa: E402

if __name__ == "__main__":
    start_health_server()
    main()
