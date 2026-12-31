from datetime import datetime
from typing import Callable, Dict, FrozenSet, Iterable, List, Set

from .cache_proto import ProtoCache
import logging

logger = logging.getLogger(__name__)


class StatsCache(ProtoCache):
    def __init__(self):
        self._games_to_import: Set[str] = set()
        # games whose last import was refused by Steam: "unknown" is not "no achievement"
        self._failed_games: Set[str] = set()
        self._last_update_time: Dict[str, datetime] = {}
        self._update_callbacks: List[Callable[[str], None]] = []
        super(StatsCache, self).__init__()
        self._update_ready_state()

    def start_game_stats_import(self, game_ids: Iterable[str]):
        self._games_to_import |= set(game_ids)
        self._update_ready_state()

    def finish_game_stats_import(self):
        self._games_to_import = set()
        self._update_ready_state()

    @property
    def pending_game_ids(self) -> FrozenSet[str]:
        """Games requested from Steam that have not been answered yet."""
        return frozenset(self._games_to_import)

    @property
    def import_in_progress(self) -> bool:
        return not self._ready_event.is_set()

    def fail_stats(self, game_id: str):
        """Steam refused or never answered: keep what we already knew about this game."""
        self._failed_games.add(game_id)
        self._games_to_import.discard(game_id)
        self._update_ready_state()

    def is_unavailable(self, game_id: str) -> bool:
        """True when the last import failed and nothing is known from a previous one."""
        return game_id in self._failed_games and game_id not in self._info_map

    def _update_ready_state(self):
        # Not the ProtoCache version: _pending_map is never used here, so the cache
        # would always look ready and nobody would wait for Steam's answers.
        if self._games_to_import:
            self._ready_event.clear()
        elif not self._ready_event.is_set():
            logger.info("Setting stats cache state to ready")
            self._ready_event.set()

    def add_update_callback(self, callback: Callable[[str], None]):
        """Add callback to be notified when game stats are updated."""
        self._update_callbacks.append(callback)
    
    def _notify_update(self, game_id: str):
        """Notify all callbacks about a game stats update."""
        for callback in self._update_callbacks:
            try:
                callback(game_id)
            except Exception as e:
                logger.warning(f"Error in stats update callback: {e}")
    
    def update_stats(self, game_id, stats, achievements):
        """Update stats and notify listeners."""
        previous_achievements = self._info_map.get(game_id, {}).get('achievements')
        self._info_map[game_id] = {
            'stats': stats,
            'achievements': achievements
        }
        self._games_to_import.discard(game_id)
        self._failed_games.discard(game_id)
        self._last_update_time[game_id] = datetime.now()
        self._update_ready_state()
        if self._has_new_achievements(previous_achievements, achievements):
            logger.info(f"New achievements detected for {game_id}")
            self._notify_update(game_id)
    
    def _has_new_achievements(self, previous, current):
        if not current:
            return False
        if previous is None:
            return True
        previous_ids = {
            ach.get('id')
            for ach in previous
            if isinstance(ach, dict) and ach.get('id') is not None
        }
        current_ids = {
            ach.get('id')
            for ach in current
            if isinstance(ach, dict) and ach.get('id') is not None
        }
        return bool(current_ids - previous_ids)
    
    def get_achievement_count(self, game_id: str) -> int:
        """Get the number of achievements for a game."""
        game_data = self._info_map.get(game_id, {})
        achievements = game_data.get('achievements', [])
        return len(achievements) if achievements else 0