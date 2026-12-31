from dataclasses import dataclass, field
from dataclasses_json.api import dataclass_json
from typing import List, Dict, Optional, Set, AsyncGenerator
import logging
import json
import copy
import asyncio

from .cache_proto import ProtoCache
from .protocol.protobuf_client import SteamLicense
from .w3_hack import WITCHER_3_DLCS_APP_IDS


logger = logging.getLogger(__name__)


@dataclass_json
@dataclass
class App:
    appid: str
    title: str
    type: str
    parent: Optional[str]


@dataclass_json
@dataclass
class License:
    package_id: str
    shared: bool
    app_ids: Set[str] = field(default_factory=set)


@dataclass_json
@dataclass
class LicensesCache:
    licenses: List[License] = field(default_factory=list)
    apps: Dict[str, App] = field(default_factory=dict)


@dataclass
class ParsingStatus:
    packages_to_parse: Optional[int] = None
    apps_to_parse: Optional[int] = None


class GamesCache(ProtoCache):

    _VERSION = "1.0.0"

    def __init__(self):
        self._parsing_status = ParsingStatus()
        super(GamesCache, self).__init__()
        self._storing_map: LicensesCache = LicensesCache()
        self._license_by_package: Dict[str, License] = {}
        self._pending_packages: Set[str] = set()
        self._pending_appids: Set[str] = set()
        self._licenses_by_appid: Dict[str, Set[str]] = {}
        self._sent_apps: List[App] = []
        self._apps_added: List[App] = []
        self.add_game_lever: bool = False

    @property
    def version(self):
        return self._VERSION

    def reset_storing_map(self):
        self._storing_map = LicensesCache()
        self._license_by_package = {}
        self._licenses_by_appid = {}
        self._pending_packages.clear()
        self._pending_appids.clear()

        self._parsing_status = ParsingStatus()
        self._update_ready_state()

    def start_packages_import(self, steam_licenses: List[SteamLicense]):
        if self._parsing_status.packages_to_parse is None:
            self._parsing_status.packages_to_parse = 0
        if self._parsing_status.apps_to_parse is None:
            self._parsing_status.apps_to_parse = 0
        for steam_license in steam_licenses:
            pkg_id = str(steam_license.license.package_id)
            if pkg_id in self._pending_packages:
                continue
            lic = self._license_by_package.get(pkg_id)
            if lic is None:
                lic = License(
                    package_id=pkg_id,
                    shared=steam_license.shared
                )
                self._storing_map.licenses.append(lic)
                self._license_by_package[pkg_id] = lic
            if lic.app_ids and all(
                appid in self._storing_map.apps
                for appid in lic.app_ids
            ):
                continue
            self._pending_packages.add(pkg_id)
        self._parsing_status.packages_to_parse = len(
            self._pending_packages
        )
        self._update_ready_state()

    def consume_added_games(self):
        apps = self._apps_added
        self._apps_added = []
        games = []
        for app in apps:
            self._sent_apps.append(app)
            if app.type == "game":
                games.append(app)
        return games

    def get_package_ids(self) -> Set[str]:
        if not self._storing_map.licenses:
            return set()
        return {lic.package_id for lic in self._storing_map.licenses}

    def get_resolved_packages(self) -> Set[str]:
        if not self._storing_map.licenses:
            return set()
        return {
            lic.package_id
            for lic in self._storing_map.licenses
            if lic.app_ids and all(app in self._storing_map.apps for app in lic.app_ids)
        }

    def update_packages(self, package_id):
        package_id = str(package_id)
        self._pending_packages.discard(package_id)
        self._parsing_status.packages_to_parse = len(
            self._pending_packages
        )
        self._update_ready_state()

    async def __consume_resolved_apps(self, shared_licenses: bool, apptype: str):
        storing_map = copy.copy(self._storing_map)
        for license in storing_map.licenses:
            await asyncio.sleep(0.0001)  # do not block event loop; waiting one frame (0) was not enough 78#issuecomment-687140437
            if license.shared != shared_licenses:
                continue
            for appid in license.app_ids:
                if appid not in self._storing_map.apps:
                    logger.warning("Tried to retrieve unresolved app: %s for license: %s!", appid, license.package_id)
                    continue
                app = self._storing_map.apps[appid]
                if app.type == apptype:
                    self._sent_apps.append(app)
                    yield app
                # Necessary for the Witcher 3 => Witcher 3 GOTY import hack
                elif apptype == 'game' and app.type == 'dlc' and appid in WITCHER_3_DLCS_APP_IDS:
                    yield app

    async def get_owned_games(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(False, 'game'):
            yield app

    async def get_dlcs(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(False, 'dlc'):
            yield app

    async def get_shared_games(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(True, 'game'):
            yield app
    
    # Quite recent since Steam now allows EA Play to be purchased from their store.
    async def get_subscription_games(self) -> AsyncGenerator[App, None]:
        async for app in self.__consume_resolved_apps(False, 'subscription'):
            yield app

    def update_license_apps(self, package_id, appid):
        package_id = str(package_id)
        appid = str(appid)
        lic = self._license_by_package.get(package_id)
        if lic is None:
            logger.warning(
                "Received AppID %s for unknown package %s",
                appid,
                package_id
            )
            return
        lic.app_ids.add(appid)
        self._licenses_by_appid.setdefault(
            appid, set()
        ).add(package_id)
        if appid not in self._storing_map.apps:
            self._pending_appids.add(appid)
        self._parsing_status.apps_to_parse = len(
            self._pending_appids
        )

    def update_app_title(self, appid, title, type, parent):
        appid = str(appid)
        self._pending_appids.discard(appid)
        self._parsing_status.apps_to_parse = len(
            self._pending_appids
        )
        new_app = App(
            appid=appid,
            title=title,
            type=type,
            parent=parent
        )
        self._storing_map.apps[appid] = new_app
        if self.add_game_lever and new_app not in self._sent_apps:
            self._apps_added.append(new_app)
        self._update_ready_state()

    def _update_ready_state(self):
        if (
            self._parsing_status.packages_to_parse is not None
            and self._parsing_status.packages_to_parse == 0
            and self._parsing_status.apps_to_parse is not None
            and self._parsing_status.apps_to_parse == 0
        ):
            if not self._ready_event.is_set():
                logger.info("Setting state to ready")
                self._ready_event.set()
        else:
            self._ready_event.clear()

    def dump(self):
        cache_json = {}
        cache_json['licenses'] = self._storing_map.to_json()
        cache_json['version'] = self.version
        return json.dumps(cache_json)

    def loads(self, persistent_cache):
        cache = json.loads(persistent_cache)
        if 'version' not in cache or cache['version'] != self.version:
            logging.error("New plugin version, refreshing cache")
            return
        self._storing_map = LicensesCache.from_json(cache['licenses'])
        self._license_by_package = {}
        self._licenses_by_appid = {}
        self._pending_packages.clear()
        self._pending_appids.clear()
        for lic in self._storing_map.licenses:
            self._license_by_package[lic.package_id] = lic
            for appid in lic.app_ids:
                self._licenses_by_appid.setdefault(
                    str(appid), set()
                ).add(lic.package_id)
        for app in self._storing_map.apps.values():
            if app.parent is not None:
                app.parent = str(app.parent)
        logging.info(f"Loaded games from cache {self._storing_map}")
        self._parsing_status.packages_to_parse = 0
        self._parsing_status.apps_to_parse = 0
        self._update_ready_state()
