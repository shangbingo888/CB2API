"""
Usage Statistics Manager - Tracks usage stats for models and credentials.
Data is persisted to a JSON file to survive server restarts.
"""
import os
import json
import threading
import logging
from datetime import datetime, timezone
from collections import defaultdict

logger = logging.getLogger(__name__)

# File path for persisting usage stats (same directory as config.json)
_STATS_FILE_PATH = "config/usage_stats.json"


class UsageStatsManager:
    _instance = None
    # Use RLock (Re-entrant Lock) to prevent deadlocks when one locked function calls another.
    _lock = threading.RLock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(UsageStatsManager, cls).__new__(cls)
                    cls._instance.model_usage = defaultdict(int)
                    cls._instance.credential_usage = defaultdict(int)
                    cls._instance.last_updated = None
                    cls._instance._load_from_file()
        return cls._instance

    def _load_from_file(self):
        """Load persisted stats from JSON file on startup."""
        if not os.path.exists(_STATS_FILE_PATH):
            logger.info("No existing usage stats file found, starting fresh.")
            return

        try:
            with open(_STATS_FILE_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
                model_data = data.get("model_usage", {})
                cred_data = data.get("credential_usage", {})
                self.last_updated = data.get("last_updated", None)

                # Restore to defaultdict
                self.model_usage.update(model_data)
                self.credential_usage.update(cred_data)

                total_calls = sum(model_data.values())
                logger.info(
                    f"Loaded usage stats from file: "
                    f"{len(model_data)} models, {len(cred_data)} credentials, "
                    f"{total_calls} total calls"
                )
        except Exception as e:
            logger.error(f"Failed to load usage stats from {_STATS_FILE_PATH}: {e}")

    def _save_to_file(self):
        """Persist current stats to JSON file."""
        try:
            # Ensure directory exists
            config_dir = os.path.dirname(_STATS_FILE_PATH)
            if config_dir and not os.path.exists(config_dir):
                os.makedirs(config_dir)

            self.last_updated = datetime.now(timezone.utc).isoformat()

            with open(_STATS_FILE_PATH, 'w', encoding='utf-8') as f:
                json.dump({
                    "model_usage": dict(self.model_usage),
                    "credential_usage": dict(self.credential_usage),
                    "last_updated": self.last_updated
                }, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Failed to save usage stats to {_STATS_FILE_PATH}: {e}")

    def record_model_usage(self, model_name: str):
        """Records the usage of a specific model."""
        with self._lock:
            self.model_usage[model_name] += 1
            self._save_to_file()

    def record_credential_usage(self, credential_id: str):
        """Records the usage of a specific credential."""
        with self._lock:
            self.credential_usage[credential_id] += 1
            self._save_to_file()

    def get_stats(self):
        """Returns all current usage statistics."""
        with self._lock:
            return {
                "model_usage": dict(self.model_usage),
                "credential_usage": dict(self.credential_usage),
                "last_updated": self.last_updated
            }

    def reset_stats(self):
        """Resets all usage statistics to zero."""
        with self._lock:
            self.model_usage.clear()
            self.credential_usage.clear()
            self.last_updated = None
            self._save_to_file()
            logger.info("Usage statistics have been reset.")

# Global instance of the stats manager
usage_stats_manager = UsageStatsManager()