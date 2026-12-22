"""Data source connectors for Deep Research."""

from aegis_core.connectors._stubs import (
    Attachment,
    BaseConnector,
    Document,
    SyncStatus,
)
from aegis_core.connectors.store import KnowledgeStore

__all__ = ["Attachment", "BaseConnector", "Document", "KnowledgeStore", "SyncStatus"]

# Auto-register built-in connectors
import aegis_core.connectors.obsidian  # noqa: F401

try:
    import aegis_core.connectors.gmail  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.gmail_imap  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.gdrive  # noqa: F401
except ImportError:
    pass  # httpx may not be installed

try:
    import aegis_core.connectors.notion  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.granola  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.gcontacts  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.imessage  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.apple_notes  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.apple_music  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.apple_contacts  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.apple_calendar  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.slack_connector  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.outlook  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.imap  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.gcalendar  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.dropbox  # noqa: F401
except ImportError:
    pass  # httpx may not be installed

try:
    import aegis_core.connectors.whatsapp  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.oura  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.apple_health  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.strava  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.spotify  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.google_tasks  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.weather  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.github_notifications  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.hackernews  # noqa: F401
except ImportError:
    pass

try:
    import aegis_core.connectors.news_rss  # noqa: F401
except ImportError:
    pass
