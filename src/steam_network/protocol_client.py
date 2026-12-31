import asyncio
import logging
import secrets
from typing import Callable, List, Optional, Set, Tuple, Dict, cast

from .steam_public_key import SteamPublicKey
from .steam_auth_polling_data import SteamPollingData
from .local_machine_cache import LocalMachineCache
from .protocol.protobuf_client import ProtobufClient, SteamLicense
from .protocol.consts import EResult, EFriendRelationship, EPersonaState
from .friends_cache import FriendsCache
from .games_cache import GamesCache
from .stats_cache import StatsCache
from .user_info_cache import UserInfoCache
from .times_cache import TimesCache
from .authentication_cache import AuthenticationCache
from .enums import TwoFactorMethod, UserActionRequired, to_TwoFactorWithMessage, to_EAuthSessionGuardType
from .utils import get_os, translate_error

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from asyncio import Future

from .protocol.messages.steammessages_auth_pb2 import (
    CAuthentication_BeginAuthSessionViaCredentials_Response,
    CAuthentication_PollAuthSessionStatus_Response,
)

from .protocol.messages.steammessages_player_pb2 import (
    CPlayer_GetUserAchievements_Response,
    CPlayer_GetGameAchievements_Response,
)

from websockets.exceptions import ConnectionClosedOK, ConnectionClosedError

logger = logging.getLogger(__name__)

class ProtocolClient:
    _STATUS_FLAG = 1106
    _STATS_SWEEP_INTERVAL = 15   # seconds between sweeper checks
    _STATS_GRACE_PERIOD = 30     # grace period after the job queue drains
    _STATS_MAX_RETRIES = 2       # Steam drops excess requests without answering
    _STATS_BATCH_SIZE = 4        # games (2 requests each)...
    _STATS_BATCH_DELAY = 0.5     # ...per delay: 16 requests/s, Steam sustains about 20

    def __init__(self,
        socket,
        friends_cache: FriendsCache,
        games_cache: GamesCache,
        translations_cache: Dict[int, Optional[str]],
        stats_cache: StatsCache,
        times_cache: TimesCache,
        authentication_cache: AuthenticationCache,
        user_info_cache: UserInfoCache,
        local_machine_cache: LocalMachineCache,
        used_server_cell_id : int,
        cell_id_updated_handler: Optional[Callable[[int], None]] = None,
    ):
        # Create protobuf client and wire handlers in a compact way
        self._protobuf_client = ProtobufClient(socket)

        handlers = {
            # new auth
            "rsa_handler": self._rsa_handler,
            "login_handler": self._login_handler,
            "two_factor_update_handler": self._two_factor_update_handler,
            "poll_status_handler": self._poll_handler,
            # old auth
            "log_on_token_handler": self._login_token_handler,
            "log_off_handler": self._log_off_handler,
            # retrieve data
            "relationship_handler": self._relationship_handler,
            "user_info_handler": self._user_info_handler,
            "user_nicknames_handler": self._user_nicknames_handler,
            "app_info_handler": self._app_info_handler,
            "package_info_handler": self._package_info_handler,
            "license_import_handler": self._license_import_handler,
            "translations_handler": self._translations_handler,
            "times_handler": self._times_handler,
            "user_authentication_handler": self._user_authentication_handler,
            "times_import_finished_handler": self._times_import_finished_handler,
            "user_achievements_handler": self._user_achievements_handler,
            "game_achievements_handler": self._game_achievements_handler,
        }

        for name, handler in handlers.items():
            setattr(self._protobuf_client, name, handler)

        # caches and state
        self._friends_cache: FriendsCache = friends_cache
        self._games_cache: GamesCache = games_cache
        self._translations_cache: Dict[int, Optional[str]] = translations_cache
        self._stats_cache: StatsCache = stats_cache
        self._authentication_cache: AuthenticationCache = authentication_cache
        self._user_info_cache: UserInfoCache = user_info_cache
        self._times_cache: TimesCache = times_cache

        # temp storage for achievements data
        self._temp_user_achievements = {}
        self._temp_game_achievements = {}
        self._stats_sweeper_task: Optional[asyncio.Task] = None

        # auth/connection state
        self._auth_lost_handler = None

        # pending futures used by async handlers
        self._rsa_future: Optional[Future] = None
        self._login_future: Optional[Future] = None
        self._two_factor_future: Optional[Future] = None
        self._poll_future: Optional[Future] = None
        self._token_login_future: Optional[Future] = None

        # other state
        self._used_server_cell_id: int = used_server_cell_id
        self._cell_id_updated_handler = cell_id_updated_handler
        self._local_machine_cache: LocalMachineCache = local_machine_cache
        self._pending_translations: Set[int] = set()

        if not self._local_machine_cache.machine_id:
            self._local_machine_cache.machine_id = self._generate_machine_id()
        self._machine_id: bytes = self._local_machine_cache.machine_id

    # Helper utilities for consistent future lifecycle management
    def _create_future(self, attr_name: str) -> Future:
        """Create a future and assign it to self.<attr_name>.

        Returns the Future so callers can await it.
        """
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        setattr(self, attr_name, fut)
        return fut

    def _complete_future(self, attr_name: str, value) -> None:
        fut: Optional[Future] = getattr(self, attr_name, None)
        if fut is not None:
            # guard against completed futures
            if not fut.done():
                fut.set_result(value)
        else:
            logger.warning("NO %s SET", attr_name.upper())

    @staticmethod
    def _generate_machine_id():
        return secrets.token_bytes()

    async def close(self, send_log_off):
        if self._stats_sweeper_task is not None:
            self._stats_sweeper_task.cancel()
            self._stats_sweeper_task = None
        # answers to the requests sent on this connection will never come
        for game_id in self._stats_cache.pending_game_ids:
            self._stats_cache.fail_stats(game_id)
        await self._protobuf_client.close(send_log_off)

    async def wait_closed(self):
        await self._protobuf_client.wait_closed()

    async def run(self):
        await self._protobuf_client.run()

    async def register_auth_ticket_with_cm(self, ticket: bytes):
        await self._protobuf_client.register_auth_ticket_with_cm(ticket)

    async def say_hello(self):
        """Send ClientHello to the server. Required before authentication."""
        await self._protobuf_client.say_hello()

    async def get_rsa_public_key(self, username:str, auth_lost_handler) -> Tuple[bool, SteamPublicKey]:
        loop = asyncio.get_running_loop()
        self._rsa_future = loop.create_future()
        await self._protobuf_client.get_rsa_public_key(username)

        key:Optional[SteamPublicKey]
        result: EResult
        (result, key) = await self._rsa_future
        self._rsa_future = None
        logger.info("GOT RSA KEY IN PROTOCOL_CLIENT")
        # If you provide a bad username, it still returns "OK" and gives you rsa key data.
        # so we have no reliable way to determine bad login from this response.
        if result == EResult.OK:
            self._auth_lost_handler = auth_lost_handler
            if key is not None:
                return (True, key)
            else:
                # Defensive: shouldn't happen, but ensures type safety
                raise RuntimeError("Expected SteamPublicKey, got None")
        else:
            # the only way we get here afaik is if steam is down or busy or something network related.
            logger.warning(f"Received unknown error, code: {result}")
            # For error case, return a dummy SteamPublicKey or raise, to match type
            # Here, raising is safer to avoid returning None
            raise translate_error(result)

    async def _rsa_handler(self, result: EResult, mod: int, exp: int, timestamp: int) -> None:
        logger.info("In Protocol_Client RSA Handler")
        spk = None
        if result == EResult.OK:
            spk = SteamPublicKey(
                RSAPublicNumbers(exp, mod).public_key(),
                timestamp
            )
        else:
            pass
        self._complete_future('_rsa_future', (result, spk))

    async def authenticate_password(self, account_name :str, enciphered_password : bytes, timestamp: int, auth_lost_handler:Callable) ->  Optional[SteamPollingData]:
        # create and await login future
        login_future = self._create_future('_login_future')
        os_value = get_os()

        # log_on_password expects a str; encode bytes to base64 string
        await self._protobuf_client.log_on_password(account_name, enciphered_password, timestamp, os_value)
        (result, data) = await login_future
        self._login_future = None
        if result == EResult.OK:
            self._auth_lost_handler = auth_lost_handler
        elif result in (
            EResult.InvalidPassword,
            EResult.InvalidParam,
            EResult.InvalidSteamID,
            EResult.AccountNotFound,
            EResult.InvalidLoginAuthCode,
        ):
            self._auth_lost_handler = auth_lost_handler
            # Known client-side auth failures (bad password/params/account).
            # Keep current behavior but make the event explicit in logs so it's
            # easier to triage in the wild.
            logger.info("Authentication failed for account '%s' with code: %s", account_name, result)
        else:  # ServiceUnavailable, RateLimitExceeded
            logger.warning(f"Received unknown error, code: {result}")
            raise translate_error(result)

        return data

    async def _login_handler(self, result: EResult, message : CAuthentication_BeginAuthSessionViaCredentials_Response):
        data : Optional[SteamPollingData] = None
        if (result == EResult.OK):
            if self._user_info_cache.steam_id != message.steamid:
                self._user_info_cache.steam_id = message.steamid

            # Build a mapping TwoFactorMethod -> associated message.
            # Use explicit iteration so we can normalize empty messages and
            # preserve the first-seen message for each method (low-risk change).
            allowables_with_message: dict[TwoFactorMethod, str] = {}
            for allowed in message.allowed_confirmations:
                method, msg = to_TwoFactorWithMessage(allowed)
                # normalize None/empty to an empty string for UI convenience
                if msg is None:
                    msg = ''
                # preserve first occurrence to avoid overwriting with duplicate entries
                if method not in allowables_with_message:
                    allowables_with_message[method] = msg

            data = SteamPollingData(
                message.client_id,
                message.steamid,
                message.request_id,
                message.interval,
                allowables_with_message,
                message.extended_error_message,
            )
        self._complete_future('_login_future', (result, data))

    async def update_two_factor(self, client_id: int, steam_id:int, code: str, method: TwoFactorMethod, auth_lost_handler:Callable) -> UserActionRequired:
        # create and await two-factor future
        two_factor_future = self._create_future('_two_factor_future')
        converted_meth = to_EAuthSessionGuardType(method)
        await self._protobuf_client.update_steamguard_data(client_id, steam_id, code, converted_meth)
        result = await two_factor_future
        self._two_factor_future = None
        logger.info("GOT TWO FACTOR UPDATE RESULT IN PROTOCOL CLIENT")
        # Observed results can be OK, InvalidLoginAuthCode, TwoFactorCodeMismatch, Expired, DuplicateRequest.
        ret_code = UserActionRequired.InvalidAuthData
        if result == EResult.OK or result == EResult.DuplicateRequest:
            ret_code = UserActionRequired.NoActionConfirmLogin
            self._auth_lost_handler = auth_lost_handler
        elif result == EResult.Expired:
            ret_code = UserActionRequired.TwoFactorExpired
            self._auth_lost_handler = auth_lost_handler
        elif result == EResult.InvalidLoginAuthCode or result == EResult.TwoFactorCodeMismatch:
            ret_code = UserActionRequired.InvalidAuthData
            self._auth_lost_handler = auth_lost_handler
        else:
            raise translate_error(result)
        return ret_code

    async def _two_factor_update_handler(self, result: EResult, agreement_session_url:str):
        self._complete_future('_two_factor_future', result)

    async def check_auth_status(self, client_id:int, request_id:bytes, two_factor_is_confirm: bool, auth_lost_handler:Callable) -> Tuple[UserActionRequired, Optional[int]]:
        # create and await poll future
        poll_future = self._create_future('_poll_future')

        await self._protobuf_client.poll_auth_status(client_id, request_id)
        result: EResult
        data: CAuthentication_PollAuthSessionStatus_Response
        (result, data) = await poll_future
        self._poll_future = None # we may have to redo the poll so reset this value to null.
        # eresult can be OK, Expired, FileNotFound, Fail
        if result == EResult.OK:
            #ok just means the poll was successful. it doesn't tell us if we logged in. The only way i know of to check that is the refresh token having data. 
            if (data.refresh_token):
                self._auth_lost_handler = auth_lost_handler
                #uint64 new_client_id = 1 [(description) = "if challenge is old, this is the new client id"];
                #string new_challenge_url = 2 [(description) = "if challenge is old, this is the new challenge ID to re-render for mobile confirmation"];
                #string refresh_token = 3 [(description) = "if login has been confirmed, this is the requestor's new refresh token"];
                #string access_token = 4 [(description) = "if login has been confirmed, this is a new token subordinate to refresh_token"];
                #bool had_remote_interaction = 5 [(description) = "whether or not the auth session appears to have had remote interaction from a potential confirmer"];
                #string account_name = 6 [(description) = "account name of authenticating account, for use by UI layer"];
                #string new_guard_data = 7 [(description) = "if login has been confirmed, may contain remembered machine ID for future login"];
                #string agreement_session_url = 8 [(description) = "agreement the user needs to agree to"];

                self._user_info_cache.refresh_token = data.refresh_token
                self._user_info_cache.persona_name = data.account_name or self._user_info_cache.account_username
                self._user_info_cache.access_token = data.access_token
                #self._user_info_cache.guard_data = data.new_guard_data #seems to not be required.
                
                return (UserActionRequired.NoActionConfirmToken, data.new_client_id)
            else:
                return (UserActionRequired.NoActionConfirmLogin, data.new_client_id)
        elif result == EResult.Expired:
            self._auth_lost_handler = auth_lost_handler
            return (UserActionRequired.TwoFactorExpired, data.new_client_id)
        elif result == EResult.FileNotFound: #confirmed occurs with mobile confirm if you don't confirm it. May occur elsewhere, but that is unknown/unexpected.
            self._auth_lost_handler = auth_lost_handler
            if (two_factor_is_confirm):
                return (UserActionRequired.NoActionConfirmLogin, data.new_client_id)
            else:
                logger.warning("Received a file not found but were not using mobile confirm. This is unexpected, but seems to occur when you time out a 2FA code.")
                return (UserActionRequired.TwoFactorExpired, data.new_client_id)
        # Defensive error handling: translate to exception for unexpected results.
        else:
            logger.error("Unexpected poll_auth_status result: %s", result)
            raise translate_error(result)

    async def _poll_handler(self, result: EResult, message : CAuthentication_PollAuthSessionStatus_Response):
        self._complete_future('_poll_future', (result, message))

    async def finalize_login(self, username:str, steam_id:int, refresh_token:str, auth_lost_handler : Callable) -> UserActionRequired:
        # create and await token login future
        token_future = self._create_future('_token_login_future')

        os_value = get_os()

        await self._protobuf_client.send_log_on_token_message(username, steam_id, refresh_token, self._used_server_cell_id, self._machine_id, os_value)
        (result, steam_id) = await token_future
        self._token_login_future = None

        if (steam_id is not None and self._user_info_cache.steam_id != steam_id):
            self._user_info_cache.steam_id = steam_id

        if result == EResult.OK:
            self._auth_lost_handler = auth_lost_handler
        elif result == EResult.AccessDenied:
            return UserActionRequired.InvalidAuthData
        elif result == EResult.Expired:
            return UserActionRequired.InvalidAuthData
        else:
            logger.warning(f"authenticate_token failed with code: {result}")
            raise translate_error(result)

        return UserActionRequired.NoActionRequired

    async def _login_token_handler(self, result: EResult, steam_id : Optional[int], account_id: Optional[int], cell_id: Optional[int] = None):
        # Sometimes Steam sends LogOnResponse message even if plugin didn't send LogOnRequest
        # known example is LogOnResponse with result=EResult.TryAnotherCM
        if cell_id is not None:
            self._used_server_cell_id = cell_id
            self._user_info_cache.cell_id = cell_id
            if self._cell_id_updated_handler is not None:
                self._cell_id_updated_handler(cell_id)

        fut: Optional[Future] = getattr(self, '_token_login_future', None)
        if fut is not None:
            if not fut.done():
                fut.set_result((result, steam_id))
        else:
            raise translate_error(result)

    async def import_game_stats(self, game_ids):
        if self._stats_sweeper_task is None or self._stats_sweeper_task.done():
            self._stats_sweeper_task = asyncio.create_task(self._stats_sweeper())
        await self._queue_game_stats(game_ids)

    async def _queue_game_stats(self, game_ids):
        game_ids = list(game_ids)
        for i in range(0, len(game_ids), self._STATS_BATCH_SIZE):
            if not self._stats_cache.pending_game_ids:
                return  # connection lost: nobody is waiting anymore
            for game_id in game_ids[i:i + self._STATS_BATCH_SIZE]:
                self._protobuf_client.job_list.append({"job_name": "import_game_stats", "game_id": game_id})
            await asyncio.sleep(self._STATS_BATCH_DELAY)

    async def _stats_sweeper(self):
        queue_empty_since = None
        last_pending_count = 0
        retries = 0
        while True:
            await asyncio.sleep(self._STATS_SWEEP_INTERVAL)
            if any(job.get("job_name") == "import_game_stats" for job in self._protobuf_client.job_list):
                queue_empty_since = None
                continue
            pending = self._stats_cache.pending_game_ids
            if not pending:
                return
            if queue_empty_since is None or len(pending) < last_pending_count:
                # still receiving answers: restart the grace period
                last_pending_count = len(pending)
                queue_empty_since = asyncio.get_running_loop().time()
                continue
            if asyncio.get_running_loop().time() - queue_empty_since < self._STATS_GRACE_PERIOD:
                continue
            if retries < self._STATS_MAX_RETRIES:
                retries += 1
                logger.warning("No answer for %d games, retry %d/%d", len(pending), retries, self._STATS_MAX_RETRIES)
                await self._queue_game_stats(pending)
                queue_empty_since = None
                last_pending_count = 0
                continue
            for game_id in pending:
                logger.warning("Force-completing stats for %s (response pair never arrived)", game_id)
                self._temp_user_achievements.pop(game_id, None)
                self._temp_game_achievements.pop(game_id, None)
                self._stats_cache.fail_stats(game_id)
            return

    async def import_game_times(self):
        self._protobuf_client.job_list.append({"job_name": "import_game_times"})
        #pass

    async def retrieve_collections(self):
        self._protobuf_client.job_list.append({"job_name": "import_collections"})
        await self._protobuf_client.collections['event'].wait()
        collections = self._protobuf_client.collections['collections'].copy()
        self._protobuf_client.collections['event'].clear()
        self._protobuf_client.collections['collections'] = dict()
        return collections
        #return {}


    async def _log_off_handler(self, result):
        logger.warning("Logged off, result: %d", result)
        if self._auth_lost_handler is not None:
            await self._auth_lost_handler(translate_error(result))

    async def _relationship_handler(self, incremental, friends):
        logger.info(f"Received relationships: incremental={incremental}, friends={friends}")
        initial_friends = []
        new_friends = []
        for user_id, relationship in friends.items():
            if relationship == EFriendRelationship.Friend:
                if incremental:
                    self._friends_cache.add(user_id)
                    new_friends.append(user_id)
                else:
                    initial_friends.append(user_id)
            elif relationship == EFriendRelationship.None_:
                assert incremental
                self._friends_cache.remove(user_id)

        if not incremental:
            self._friends_cache.reset(initial_friends)
            # set online state to get friends statuses
            await self._protobuf_client.set_persona_state(EPersonaState.Invisible)
            await self._protobuf_client.get_friends_statuses()
            await self._protobuf_client.get_user_infos(initial_friends, self._STATUS_FLAG)

        if new_friends:
            await self._protobuf_client.get_friends_statuses()
            await self._protobuf_client.get_user_infos(new_friends, self._STATUS_FLAG)

    async def _user_info_handler(self, user_id, user_info):
        logger.info(f"Received user info: user_id={user_id}, user_info={user_info}")
        await self._friends_cache.update(user_id, user_info)

    async def _user_nicknames_handler(self, nicknames):
        logger.info(f"Received user nicknames {nicknames}")
        self._friends_cache.update_nicknames(nicknames)

    async def _license_import_handler(self, steam_licenses: List[SteamLicense]):
        logger.info('Handling %d user licenses', len(steam_licenses))
        # Gather resolved set (cheap) and then decide strategy based on payload size.
        resolved_packages = self._games_cache.get_resolved_packages()

        total = len(steam_licenses)
        # threshold tuned to avoid large in-memory set allocations
        LARGE_PAYLOAD_THRESHOLD = 12000

        if total < LARGE_PAYLOAD_THRESHOLD:
            # small payload: previous behavior (build set, compare, decide full reset or incremental)
            package_ids = set(str(steam_license.license.package_id) for steam_license in steam_licenses)
            not_resolved_licenses = [steam_license for steam_license in steam_licenses if str(steam_license.license.package_id) not in resolved_packages]

            if package_ids != self._games_cache.get_package_ids():
                logger.info(
                    "Licenses list different than last time (cached packages: %d, new packages: %d). Reseting cache.",
                    len(self._games_cache.get_package_ids()),
                    len(package_ids)
                )
                self._games_cache.reset_storing_map()
                # full import path
                self._games_cache.start_packages_import(steam_licenses)
                return await self._protobuf_client.get_packages_info(steam_licenses)

            # incremental path for small payload: import only unresolved
            logger.info("Starting license import for %d packages, skipping %d already resolved.",
                len(package_ids - resolved_packages),
                len(resolved_packages)
            )
            self._games_cache.start_packages_import(not_resolved_licenses)
            await self._protobuf_client.get_packages_info(not_resolved_licenses)
            return

        # Large payload: stream in deduplicated batches to avoid big allocations and O(n) compares.
        logger.info("Large license payload (%d entries). Using streamed batched import.", total)

        BATCH_SIZE = 1000
        seen_packages = set()
        batch: List[SteamLicense] = []

        async def flush_batch():
            if not batch:
                return
            # notify cache import start for this batch
            self._games_cache.start_packages_import(batch.copy())
            await self._protobuf_client.get_packages_info(batch.copy())
            batch.clear()

        for lic in steam_licenses:
            pkg_id = str(lic.license.package_id)
            # skip packages already resolved or already queued
            if pkg_id in resolved_packages or pkg_id in seen_packages:
                continue
            seen_packages.add(pkg_id)
            batch.append(lic)
            if len(batch) >= BATCH_SIZE:
                await flush_batch()

        # flush remainder
        await flush_batch()

        logger.info("Streamed license import finished; processed %d distinct new packages.", len(seen_packages))

    def _app_info_handler(self, appid, package_id=None, title=None, type=None, parent=None):
        if package_id:
            self._games_cache.update_license_apps(package_id, appid)
        if title and type:
            self._games_cache.update_app_title(appid, title, type, parent)

    def _package_info_handler(self, package_id):
        self._games_cache.update_packages(package_id)

    async def _translations_handler(self, appid, translations=None):
        if appid and translations:
            self._translations_cache[appid] = translations[0]
            self._pending_translations.discard(appid)
        elif appid not in self._translations_cache and appid not in self._pending_translations:
            self._pending_translations.add(appid)
            self._translations_cache[appid] = None
            await self._protobuf_client.get_presence_localization(appid)

    # `response` is None when Steam refused the request
    def _user_achievements_handler(self, game_id: str, response: Optional[CPlayer_GetUserAchievements_Response]):
        logger.debug(f"Received user achievements list for {game_id}")
        self._temp_user_achievements[game_id] = response
        self._merge_and_update_stats(game_id)

    def _game_achievements_handler(self, game_id: str, response: Optional[CPlayer_GetGameAchievements_Response]):
        logger.debug(f"Received game achievements schema for {game_id}")
        self._temp_game_achievements[game_id] = response
        self._merge_and_update_stats(game_id)

    def _merge_and_update_stats(self, game_id: str):
        if game_id not in self._temp_user_achievements or game_id not in self._temp_game_achievements:
            return  # Wait until we have both responses before processing
            
        user_response = self._temp_user_achievements.pop(game_id)
        game_response = self._temp_game_achievements.pop(game_id)

        if game_response is not None and not game_response.achievements:
            # nothing to unlock in this game, whatever Steam said about the player
            self._stats_cache.update_stats(game_id, None, [])
            return
        if game_response is None or user_response is None:
            self._stats_cache.fail_stats(game_id)
            return
        
        # link internal_key -> localized_name
        schema_map = {}
        for ach in game_response.achievements:
            name = ach.localized_name or ach.internal_name
            if name:
                schema_map[ach.internal_key] = name
                
        achievements_unlocked = []
        for ach in user_response.achievements:
            if ach.unlocked and ach.unlock_time > 0:
                name = schema_map.get(ach.internal_key)
                if name is not None:
                    achievements_unlocked.append({
                        'id': ach.internal_key,
                        'unlock_time': ach.unlock_time,
                        'name': name.strip() or name
                    })
                    
        # Update stats cache with merged achievement data. 
        # Stats data is not available in this flow, so we pass None.
        self._stats_cache.update_stats(game_id, None, achievements_unlocked)

    async def _user_authentication_handler(self, key, value):
        logger.info(f"Updating user info cache with new {key}")
        if key == 'token':
            self._user_info_cache.token = value
        if key == 'steam_id':
            self._user_info_cache.steam_id = value
        if key == 'account_id':
            self._user_info_cache.account_id = value
        if key == 'account_username':
            self._user_info_cache.account_username = value
        if key == 'persona_name':
            self._user_info_cache.persona_name = value
        if key == 'two_step':
            self._user_info_cache.two_step = value
        if key == 'sentry':
            self._user_info_cache.sentry = value

    async def _get_sentry(self):
        return self._user_info_cache.sentry

    async def _times_handler(self, game_id, time_played, last_played):
        self._times_cache.update_time(str(game_id), time_played, last_played)

    async def _times_import_finished_handler(self, finished):
        self._times_cache.times_import_finished(finished)
