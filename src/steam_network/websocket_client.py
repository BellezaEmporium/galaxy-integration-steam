import asyncio
from datetime import datetime
import logging
from asyncio import Future
from pathlib import Path
import ssl
from contextlib import suppress
from typing import Callable, List, Optional, Any, Dict, Set

import websockets
import websockets.exceptions
from typing import Any
from websockets.client import ClientConnection
from galaxy.api.errors import BackendNotAvailable, BackendTimeout, BackendError, InvalidCredentials, NetworkError, AccessDenied, AuthenticationRequired

from cryptography.hazmat.primitives.asymmetric import padding

from .authentication_cache import AuthenticationCache

from .websocket_list import WebSocketList
from .friends_cache import FriendsCache
from .games_cache import GamesCache
from .local_machine_cache import LocalMachineCache
from .protocol_client import ProtocolClient
from .stats_cache import StatsCache
from .times_cache import TimesCache
from .user_info_cache import UserInfoCache

from .enums import AuthCall, TwoFactorMethod, UserActionRequired, to_helpful_string, to_UserAction

from .steam_auth_polling_data import SteamPollingData

from traceback import format_exc

logger = logging.getLogger(__name__)
# do not log low level events from websockets
logging.getLogger("websockets").setLevel(logging.WARNING)


RECONNECT_INTERVAL_SECONDS = 20
MAX_INCOMING_MESSAGE_SIZE = 2**24
BLACKLISTED_CM_EXPIRATION_SEC = 300


async def sleep(seconds: int):
    await asyncio.sleep(seconds)


def asyncio_future() -> Future:
    loop = asyncio.get_running_loop()
    return loop.create_future()


class WebSocketClient:
    def __init__(
        self,
        websocket_list: WebSocketList,
        ssl_context: ssl.SSLContext,
        friends_cache: FriendsCache,
        games_cache: GamesCache,
        translations_cache: Dict[int, str],
        stats_cache: StatsCache,
        times_cache: TimesCache,
        authentication_cache: AuthenticationCache,
        user_info_cache: UserInfoCache,
        local_machine_cache: LocalMachineCache,
        cell_id_file: Optional[Path] = None,
    ):
        self._ssl_context : ssl.SSLContext = ssl_context
        # Use a tolerant typing for the websocket protocol to work across websockets versions
        self._websocket: Optional[ClientConnection] = None
        self._protocol_client: Optional[ProtocolClient] = None
        self._websocket_list : WebSocketList = websocket_list

        self._friends_cache : FriendsCache = friends_cache
        self._games_cache : GamesCache = games_cache
        self._translations_cache : Dict[int, Optional[str]] = translations_cache
        self._stats_cache : StatsCache = stats_cache
        self._authentication_cache : AuthenticationCache = authentication_cache
        self._user_info_cache : UserInfoCache = user_info_cache
        self._local_machine_cache : LocalMachineCache = local_machine_cache
        self._times_cache : TimesCache = times_cache
        self._cell_id_file: Path = cell_id_file or Path("user/cell_id.txt")
        self._load_cell_id_from_file()
        
        self.communication_queues : Dict[str, asyncio.Queue] = {'plugin': asyncio.Queue(), 'websocket': asyncio.Queue(),}
        self.used_server_cell_id: int = 0
        self._sync_cell_id_from_cache()
        self._current_ws_address: Optional[str] = None

        self._steam_polling_data : Optional[SteamPollingData] = None
        self._achievement_monitor = AchievementMonitor(self)

    async def run(self, create_future_factory: Callable[[], Future]=asyncio_future):
        #this loop lets us recover from certain errors by restarting the tasks that handle logging in and receiving information from Steam.
        #we expect it to run once, close down normally, then break the while loop. But when we hit an error we can recover from, we need to start over. 
        while True:
            pending = None  # read in `finally`, even when connecting fails
            try:
                await self._ensure_connected()

                if self._protocol_client is None:
                    raise RuntimeError("Protocol client was not initialized after ensuring connection.")

                run_task = asyncio.create_task(self._protocol_client.run())
                auth_lost = create_future_factory()
                auth_task = asyncio.create_task(self._all_auth_calls(auth_lost))
                try:
                    done, pending = await asyncio.wait({run_task, auth_task}, return_when=asyncio.FIRST_COMPLETED)
                    if auth_task in done:
                        await auth_task

                    done, pending = await asyncio.wait({run_task, auth_lost}, return_when=asyncio.FIRST_COMPLETED)
                    if auth_lost in done:
                        try:
                            await auth_lost
                        except (InvalidCredentials, AccessDenied) as e:
                            logger.warning(f"Auth lost by a reason: {repr(e)}")
                            await self._close_socket()
                            await self._close_protocol_client()
                            run_task.cancel()
                            run_task = None
                            break

                    assert run_task in done
                    await run_task
                    break
                except BaseException:
                    with suppress(asyncio.CancelledError):
                        for task in (run_task, auth_task):
                            if task is not None and not task.done():
                                task.cancel()
                                await task
                    raise
            except asyncio.CancelledError as e:
                logger.warning(f"Websocket task cancelled {repr(e)}")
                raise
            except websockets.exceptions.ConnectionClosedOK as e:
                logger.debug(format_exc())
                logger.debug("Expected WebSocket disconnection")
            except websockets.exceptions.ConnectionClosedError as error:
                logger.warning("WebSocket disconnected (%d: %s), reconnecting...", error.code, error.reason)
            except websockets.exceptions.InvalidState as error:
                logger.warning(f"WebSocket is trying to connect... {repr(error)}")
            except (BackendNotAvailable, BackendTimeout, BackendError) as error:
                logger.warning(f"{repr(error)}. Trying with different CM...")
                if self._current_ws_address is not None:
                    self._websocket_list.add_server_to_ignored(self._current_ws_address, timeout_sec=BLACKLISTED_CM_EXPIRATION_SEC)
            except NetworkError as error:
                logger.error(
                    f"Failed to establish authenticated WebSocket connection: {repr(error)}, retrying after %d seconds",
                    RECONNECT_INTERVAL_SECONDS
                )
                await sleep(RECONNECT_INTERVAL_SECONDS)
                continue
            #lost authorization mid-run. We need to propegate this error to gog so it knows to notify the user and get them to log back in.
            except AuthenticationRequired:
                logger.error("Authentication lost mid use. resetting the run and auth tasks so they are ready for the user to log in again.")
                #all calls from the gog client check the user info cache before running. by clearing it here, these calls will realize 
                #we are not authenticated. They will throw an error, which gog will handle by notifying the user authentication was lost.
                self._user_info_cache.Clear() 
            except Exception as e:
                logger.error(f"Failed to establish authenticated WebSocket connection {repr(e)}")
                logger.error(format_exc())
                raise

            finally:
                with suppress(asyncio.CancelledError):
                    if pending is not None:
                        for task in pending:
                            task.cancel()
                            await task
                await self._close_socket()
                await self._close_protocol_client()

    async def _close_socket(self):
        if self._websocket is not None:
            logger.info("Closing websocket")
            await self._websocket.close()
            await self._websocket.wait_closed()
            self._websocket = None

    async def _close_protocol_client(self):
        is_socket_connected = True if self._websocket else False
        if self._protocol_client is not None:
            logger.info("Closing protocol client")
            await self._protocol_client.close(send_log_off=is_socket_connected)
            await self._protocol_client.wait_closed()
            self._protocol_client = None

    async def close(self):
        is_socket_connected = True if self._websocket else False
        if self._protocol_client is not None:
            await self._protocol_client.close(send_log_off=is_socket_connected)
        if self._websocket is not None:
            await self._websocket.close()

    async def wait_closed(self):
        if self._protocol_client is not None:
            await self._protocol_client.wait_closed()
        if self._websocket is not None:
            await self._websocket.wait_closed()

    async def get_friends(self):
        await self._friends_cache.wait_ready()
        return [str(user_id) for user_id in self._friends_cache.get_keys()]

    async def get_friends_nicknames(self):
        await self._friends_cache.wait_nicknames_ready()
        return self._friends_cache.get_nicknames()

    async def get_friends_info(self, users):
        await self._friends_cache.wait_ready()
        result = {}
        for user_id in users:
            int_user_id = int(user_id)
            user_info = self._friends_cache.get(int_user_id)
            if user_info is not None:
                result[user_id] = user_info
        return result

    async def refresh_game_stats(self, game_ids):
        if self._protocol_client is None:
            raise RuntimeError("Protocol client is not initialized.")
        self._stats_cache.start_game_stats_import(game_ids)
        await self._protocol_client.import_game_stats(game_ids)

    async def refresh_game_times(self):
        self._times_cache.start_game_times_import()
        if self._protocol_client is None:
            raise RuntimeError("Protocol client is not initialized.")
        await self._protocol_client.import_game_times()

    async def retrieve_collections(self):
        if self._protocol_client is None:
            raise RuntimeError("Protocol client is not initialized.")
        return await self._protocol_client.retrieve_collections()

    async def start_achievement_monitor(self):
        await self._achievement_monitor.start()
    
    async def stop_achievement_monitor(self):
        await self._achievement_monitor.stop()
    
    def update_running_games(self, running_game_ids: List[str]):
        current = set(running_game_ids)
        
        # Add new running games
        for game_id in current - self._achievement_monitor._running_games:
            self._achievement_monitor.add_running_game(game_id)
        
        # Remove stopped games
        for game_id in self._achievement_monitor._running_games - current:
            self._achievement_monitor.remove_running_game(game_id)

    def _load_cell_id_from_file(self) -> None:
        try:
            if self._cell_id_file.exists():
                content = self._cell_id_file.read_text(encoding='utf-8').strip()
                if content.isdigit():
                    self.used_server_cell_id = int(content)
                    logger.info(f"Loaded cell_id from file : {self.used_server_cell_id}")
                else:
                    logger.warning(f"Invalid data found in {self._cell_id_file} : '{content}'")
            else:
                logger.info("No cell_id file found, first time ? Using default cell_id 0")
        except OSError as e:
            logger.warning(f"Error reading {self._cell_id_file} : {e}")

    def _save_cell_id_to_file(self, cell_id: int) -> None:
        try:
            self._cell_id_file.parent.mkdir(parents=True, exist_ok=True)
            
            temp_file = self._cell_id_file.with_suffix('.tmp')
            temp_file.write_text(str(cell_id), encoding='utf-8')
            temp_file.replace(self._cell_id_file)
            
            logger.debug(f"Saved {cell_id} to {self._cell_id_file}")
            
        except OSError as e:
            logger.warning(f"Error saving {self._cell_id_file} : {e}")

    def _update_used_server_cell_id(self, cell_id: int) -> None:
        old_cell_id = self.used_server_cell_id
        self.used_server_cell_id = cell_id
        
        self._save_cell_id_to_file(cell_id)
        
        if old_cell_id != cell_id:
            logger.info(f"Cell_id updated : {old_cell_id} → {cell_id} (file updated)")

    def _sync_cell_id_from_cache(self) -> None:
        if hasattr(self._user_info_cache, 'cell_id') and self._user_info_cache.cell_id:
            self.used_server_cell_id = self._user_info_cache.cell_id
            logger.info(
                f"cell_id found in stored credentials, using : {self.used_server_cell_id}"
            )

    async def _ensure_connected(self):
        if self._protocol_client is not None:
            return  # already connected

        self._sync_cell_id_from_cache()

        while True:
            async for ws_address in self._websocket_list.get(self.used_server_cell_id):
                self._current_ws_address = ws_address
                try:
                    # Use the top-level connect API which is stable across recent versions
                    self._websocket = await asyncio.wait_for(websockets.connect(ws_address, ssl=self._ssl_context, proxy=None, max_size=MAX_INCOMING_MESSAGE_SIZE, open_timeout=15), 25)
                    self._protocol_client = ProtocolClient(
                        self._websocket,
                        self._friends_cache,
                        self._games_cache,
                        self._translations_cache,
                        self._stats_cache,
                        self._times_cache,
                        self._authentication_cache,
                        self._user_info_cache,
                        self._local_machine_cache,
                        self.used_server_cell_id,
                        cell_id_updated_handler=self._update_used_server_cell_id,
                    )
                    logger.info(f'Connected to Steam on CM {ws_address} on cell_id {self.used_server_cell_id}. Sending Hello')
                    await self._protocol_client.say_hello()
                    return
                except (asyncio.TimeoutError, OSError, websockets.exceptions.InvalidURI, websockets.exceptions.InvalidHandshake) as e:
                    logger.warning(f"Connection to {ws_address} failed: {type(e).__name__}: {e}")
                    self._websocket_list.add_server_to_ignored(self._current_ws_address, timeout_sec=BLACKLISTED_CM_EXPIRATION_SEC)
                    continue

            logger.exception(
                "Failed to connect to any server, reconnecting in %d seconds...",
                RECONNECT_INTERVAL_SECONDS
            )
            await sleep(RECONNECT_INTERVAL_SECONDS)

    async def _all_auth_calls(self, auth_lost_future):
        async def auth_lost_handler(error):
            logger.warning("WebSocket client authentication lost")
            auth_lost_future.set_exception(error)

        try:
            ret_code : Optional[UserActionRequired] = None
            while ret_code != UserActionRequired.NoActionRequired:
                if ret_code != None:
                    await self.communication_queues['plugin'].put({'auth_result': ret_code})
                    logger.info(f"Put {ret_code} in the queue, waiting for other side to receive")

                ret_code = None
                response : Dict[str,Any] = await self.communication_queues['websocket'].get()
                logger.info(f" Got {response.keys()} from queue")

                #auth flow changes (version 1.0.4+): Now, instead of just using the client login call, we need to do a few more steps. 
                #Each of these steps is represented by an AuthCall enum value, and the backend sends us this value along with what they want us to do.

                mode = response.get('mode', AuthCall.RSA_AND_LOGIN)
                if (mode == AuthCall.RSA_AND_LOGIN):
                    ret_code = UserActionRequired.InvalidAuthData

                    username : Optional[str] = response.get('username', None)
                    password : Optional[str] = response.get('password', None)

                    if (username is not None and username and password is not None and password):
                        if self._protocol_client is None:
                            logger.error("Protocol client is not initialized before RSA public key request.")
                            ret_code = UserActionRequired.InvalidAuthData
                        else:
                            logger.info("Retrieving a uniquely generated RSA public key from steam")
                            (successful, key) = await self._protocol_client.get_rsa_public_key(username, auth_lost_handler)
                            if (successful and key is not None and hasattr(key, "rsa_public_key") and key.rsa_public_key is not None):
                                enciphered = key.rsa_public_key.encrypt(
                                    password.encode('utf-8', errors="ignore"),
                                    padding.PKCS1v15()
                                )
                                logger.info(f'Authenticating with user credentials (user password is encrpyted)')
                                self._steam_polling_data = await self._protocol_client.authenticate_password(username, enciphered, key.timestamp, auth_lost_handler)
                                if (self._steam_polling_data is not None and self._steam_polling_data.has_valid_confirmation_method()):
                                    
                                    self._user_info_cache.account_username = username
                                    self._authentication_cache.update_authentication_cache(self._steam_polling_data.allowed_confirmations, self._steam_polling_data.extended_error_message)

                                    if (
                                        self._authentication_cache.two_factor_allowed_methods is not None
                                        and len(self._authentication_cache.two_factor_allowed_methods) > 0
                                        and isinstance(self._authentication_cache.two_factor_allowed_methods[0], tuple)
                                    ):
                                        two_factor_method = self._authentication_cache.two_factor_allowed_methods[0][0]
                                        ret_code = to_UserAction(two_factor_method)
                                    else:
                                        ret_code = UserActionRequired.InvalidAuthData

                                if (ret_code != UserActionRequired.InvalidAuthData):
                                    logger.info("GOT THE LOGIN DONE! ON TO 2FA")
                                else:
                                    logger.info("LOGIN FAILED :( But hey, at least you're here!")
                            else:
                                logger.error("Failed to retrieve a valid RSA public key for encryption.")
                                ret_code = UserActionRequired.InvalidAuthData

                elif (mode == AuthCall.UPDATE_TWO_FACTOR):
                    code : Optional[UserActionRequired] = response.get('two-factor-code', None)
                    method : Optional[UserActionRequired] = response.get('two-factor-method', None)
                    if (
                        self._steam_polling_data is None
                        or not self._steam_polling_data.has_valid_confirmation_method()
                        or not code
                        or not method
                        or self._protocol_client is None
                    ):
                        ret_code = UserActionRequired.InvalidAuthData
                    else:
                        # Convert method to TwoFactorMethod before passing
                        two_factor_method = TwoFactorMethod(method)
                        logger.info(f'Updating two-factor with provided ' + to_helpful_string(two_factor_method))
                        ret_code = await self._protocol_client.update_two_factor(self._steam_polling_data.client_id, self._steam_polling_data.steam_id, str(code), two_factor_method, auth_lost_handler)
                elif (mode == AuthCall.POLL_TWO_FACTOR):
                    is_confirm : bool = response.get('is-confirm', False)
                    logger.info("Polling to see if the user has completed any steam-guard related stuff")
                    if (
                        self._steam_polling_data is None
                        or self._protocol_client is None
                    ):
                        ret_code = UserActionRequired.InvalidAuthData
                    else:
                        (ret_code, new_client_id) = await self._protocol_client.check_auth_status(self._steam_polling_data.client_id, self._steam_polling_data.request_id, is_confirm, auth_lost_handler)
                        if (new_client_id is not None):
                            self._steam_polling_data.client_id = new_client_id
                elif (mode == AuthCall.TOKEN):
                    logger.info("Finalizing Log in using the new auth refresh token and the classic login call")
                    if (
                        self._protocol_client is not None
                        and self._user_info_cache.account_username is not None
                        and self._user_info_cache.steam_id is not None
                        and self._user_info_cache.refresh_token is not None
                    ):
                        ret_code = await self._protocol_client.finalize_login(
                            self._user_info_cache.account_username,
                            self._user_info_cache.steam_id,
                            self._user_info_cache.refresh_token,
                            auth_lost_handler
                        )
                    else:
                        logger.error("Protocol client or required user info is not initialized before finalize_login call.")
                        ret_code = UserActionRequired.InvalidAuthData
                else:
                    ret_code = UserActionRequired.InvalidAuthData

                logger.info(f"Response from auth {ret_code}")

            logger.info("Finished authentication")

            await self.communication_queues['plugin'].put({'auth_result': ret_code})
        except (websockets.exceptions.ConnectionClosedOK, websockets.exceptions.ConnectionClosedError) as e:
            logger.warning(f"WebSocket connection closed during authentication: {e}")
            # Signal auth lost so the main loop can handle reconnection
            if not auth_lost_future.done():
                auth_lost_future.set_exception(AuthenticationRequired())

class AchievementMonitor:    
    def __init__(self, websocket_client: 'WebSocketClient'):
        self._websocket_client = websocket_client
        self._running_games: Set[str] = set()
        self._monitor_task: Optional[asyncio.Task] = None
        self._last_achievement_check: Dict[str, datetime] = {}
        self._poll_interval = 30  # seconds
        self._is_running = False
    
    def add_running_game(self, game_id: str):
        self._running_games.add(game_id)
        logger.info(f"Monitoring achievements for running game: {game_id}")
    
    def remove_running_game(self, game_id: str):
        self._running_games.discard(game_id)
        self._last_achievement_check.pop(game_id, None)
        logger.info(f"Stopped monitoring game: {game_id}")
    
    async def start(self):
        if self._is_running:
            return
        
        self._is_running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info("Achievement monitor started")
    
    async def stop(self):
        self._is_running = False
        if self._monitor_task:
            self._monitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._monitor_task
        logger.info("Achievement monitor stopped")
    
    async def _monitor_loop(self):
        while self._is_running:
            try:
                await asyncio.sleep(self._poll_interval)
                
                if not self._running_games:
                    continue
                
                logger.debug(f"Checking achievements for {len(self._running_games)} running games")
                
                # Fetch achievements for running games
                game_ids = list(self._running_games)
                
                # Also include DLCs for running games
                expanded_ids = self._expand_with_dlcs(game_ids)
                
                # Trigger stats refresh
                await self._websocket_client.refresh_game_stats(expanded_ids)
                
                # Update last check times
                now = datetime.now()
                for game_id in expanded_ids:
                    self._last_achievement_check[game_id] = now
                
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in achievement monitor: {e}")
                await asyncio.sleep(5)  # Brief pause before retrying
    
    def _expand_with_dlcs(self, game_ids: List[str]) -> List[str]:
        expanded = set(game_ids)
        
        # Get DLCs from games cache if available
        games_cache = self._websocket_client._games_cache
        if games_cache:
            for game_id in game_ids:
                try:
                    # This assumes your GamesCache has a method to get DLCs
                    # You may need to adjust based on your actual implementation
                    dlcs = games_cache.get_dlcs_for_game(game_id)
                    if dlcs:
                        expanded.update(dlcs)
                except Exception as e:
                    logger.warning(f"Failed to get DLCs for {game_id}: {e}")
        
        return list(expanded)
    
    def get_stats(self) -> Dict[str, any]: # type: ignore
        """Get monitoring statistics."""
        return {
            "running_games": len(self._running_games),
            "monitored_games": len(self._last_achievement_check),
            "poll_interval": self._poll_interval,
            "is_running": self._is_running
        }
