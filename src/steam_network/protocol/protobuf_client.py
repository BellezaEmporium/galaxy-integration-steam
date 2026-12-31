import asyncio
from collections import deque
from contextlib import suppress
import gzip
import json
import logging
import socket as sock
import struct
import ipaddress
from itertools import count
from typing import Awaitable, Callable, Dict, Optional, Any, List, NamedTuple, Iterator

import base64

import vdf

from websockets.client import ClientConnection
from websockets.exceptions import ConnectionClosedOK, ConnectionClosedError

from steam_network.protocol.messages.enums_pb2 import ESessionPersistence

from .consts import EMsg, EResult, EAccountType, EFriendRelationship, EPersonaState
from .messages.steammessages_base_pb2 import (
    CMsgMulti,
    CMsgProtoBufHeader,
)
from .messages.steammessages_clientserver_login_pb2 import (
    CMsgClientHeartBeat,
    CMsgClientHello,
    CMsgClientLoggedOff,
    CMsgClientLogOff,
    CMsgClientLogon,
    CMsgClientLogonResponse,
)
from .messages.steammessages_auth_pb2 import (
    CAuthentication_BeginAuthSessionViaCredentials_Request,
    CAuthentication_BeginAuthSessionViaCredentials_Response,
    CAuthentication_GetPasswordRSAPublicKey_Request,
    CAuthentication_GetPasswordRSAPublicKey_Response,
    CAuthentication_PollAuthSessionStatus_Request,
    CAuthentication_PollAuthSessionStatus_Response,
    CAuthentication_UpdateAuthSessionWithSteamGuardCode_Request,
    CAuthentication_UpdateAuthSessionWithSteamGuardCode_Response,
    EAuthSessionGuardType,
    EAuthTokenPlatformType
)
from .messages.steammessages_player_pb2 import (
    CPlayer_GetLastPlayedTimes_Request,
    CPlayer_GetLastPlayedTimes_Response,
    CPlayer_GetUserAchievements_Request,
    CPlayer_GetUserAchievements_Response,
    CPlayer_GetGameAchievements_Request,
    CPlayer_GetGameAchievements_Response,
)
from .messages.steammessages_clientserver_friends_pb2 import (
    CMsgClientChangeStatus,
    CMsgClientFriendsList,
    CMsgClientPersonaState,
    CMsgClientPlayerNicknameList,
    CMsgClientRequestFriendData,
)
from .messages.steammessages_clientserver_pb2 import (
    CMsgClientLicenseList,
)
from .messages.steammessages_chat_pb2 import (
    CChat_RequestFriendPersonaStates_Request,
)
from .messages.steammessages_clientserver_appinfo_pb2 import (
    CMsgClientPICSProductInfoRequest,
    CMsgClientPICSProductInfoResponse,
)
from .messages.service_cloudconfigstore_pb2 import (
    CCloudConfigStore_Download_Request,
    CCloudConfigStore_Download_Response,
    CCloudConfigStore_NamespaceVersion,
)
from .messages.service_community_pb2 import (
    CCommunity_GetAppRichPresenceLocalization_Request,
    CCommunity_GetAppRichPresenceLocalization_Response,
)

from .steam_types import SteamId, ProtoUserInfo

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
LOG_SENSITIVE_DATA = False


def _eresult_name(eresult: int) -> str:
    try:
        return EResult(eresult).name
    except ValueError:  # code added by Valve since our last update
        return str(eresult)


GET_APP_RICH_PRESENCE = "Community.GetAppRichPresenceLocalization#1"
GET_LAST_PLAYED_TIMES = 'Player.ClientGetLastPlayedTimes#1'
CLOUD_CONFIG_DOWNLOAD = 'CloudConfigStore.Download#1'
REQUEST_FRIEND_PERSONA_STATES = "Chat.RequestFriendPersonaStates#1"
GET_RSA_KEY = "Authentication.GetPasswordRSAPublicKey#1"
LOGIN_CREDENTIALS = "Authentication.BeginAuthSessionViaCredentials#1"
UPDATE_TWO_FACTOR = "Authentication.UpdateAuthSessionWithSteamGuardCode#1"
CHECK_AUTHENTICATION_STATUS = "Authentication.PollAuthSessionStatus#1"
GET_USER_ACHIEVEMENTS = "Player.GetUserAchievements#1"
GET_GAME_ACHIEVEMENTS = "Player.GetGameAchievements#1"


class SteamLicense(NamedTuple):
    # Use Any for the license message since generated protobuf types vary.
    license: Any
    shared: bool


class ProtobufClient:
    _PROTO_MASK = 0x80000000
    _ACCOUNT_ID_MASK = 0x0110000100000000
    _IP_OBFUSCATION_MASK = 0x606573A4
    _MSG_PROTOCOL_VERSION = 65580
    _MSG_CLIENT_PACKAGE_VERSION = 1561159470
    _RECV_TIMEOUT = 2  # seconds; new jobs are picked up at least this often

    def __init__(self, set_socket : ClientConnection):
        self._socket :                      ClientConnection = set_socket
        #new auth flow
        self.rsa_handler:                   Optional[Callable[[EResult, int, int, int], Awaitable[None]]] = None
        self.login_handler:                 Optional[Callable[[EResult, object], Awaitable[None]]] = None  # object instead of the complex type
        self.two_factor_update_handler:     Optional[Callable[[EResult, str], Awaitable[None]]] = None
        self.poll_status_handler:           Optional[Callable[[EResult, object], Awaitable[None]]] = None  # object instead of the complex type
        #old auth flow. Used to confirm login and repeat logins using the refresh token.
        self.log_on_token_handler:          Optional[Callable[[EResult, Optional[int], Optional[int], Optional[int]], Awaitable[None]]] = None # can also get the cell id
        self._heartbeat_task:               Optional[asyncio.Task] = None #keeps our connection alive, essentially, by pinging the steam server.
        self.log_off_handler:               Optional[Callable[[EResult], Awaitable[None]]] = None
        #retrive information
        self.relationship_handler:          Optional[Callable[[bool, Dict[int, EFriendRelationship]], Awaitable[None]]] = None
        self.user_info_handler:             Optional[Callable[[int, ProtoUserInfo], Awaitable[None]]] = None
        self.user_nicknames_handler:        Optional[Callable[[dict], Awaitable[None]]] = None
        self.license_import_handler:        Optional[Callable[[Any], Awaitable[None]]] = None
        self.app_info_handler:              Optional[Callable] = None
        self.package_info_handler:          Optional[Callable[[str], None]] = None
        self.translations_handler:          Optional[Callable[[int, Any], Awaitable[None]]] = None
        self.user_achievements_handler:     Optional[Callable[[Any, Any], Any]] = None
        self.game_achievements_handler:     Optional[Callable[[Any, Any], Any]] = None
        self._job_context_map:              Dict[int, tuple] = {}
        self.confirmed_steam_id:            Optional[int] = None #this should only be set when the steam id is confirmed. this occurs when we actually complete the login. before then, it will cause errors.
        self.times_handler:                 Optional[Callable[[int, int, int], Awaitable[None]]] = None
        self.times_import_finished_handler: Optional[Callable[[bool], Awaitable[None]]] = None
        self._session_id:                   Optional[int] = None
        self._job_id_iterator:              Iterator[int] = count(1) #this is actually clever. A lazy iterator that increments every time you call next.
        self._run_finished:                 Optional[asyncio.Future] = None
        self.job_list: deque = deque()

        self.collections = {'event': asyncio.Event(),
                            'collections': dict()}
        self._recv_task: Optional[asyncio.Task[Any]] = None

    async def close(self, send_log_off):
        if (self._recv_task is not None):
            self._recv_task.cancel()
        if send_log_off:
            await self.send_log_off_message()
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()

    async def wait_closed(self):
        if self._run_finished is not None:
            await self._run_finished

    async def run(self):
        self._run_finished = asyncio.get_running_loop().create_future()
        try:
            while True:
                jobs_dispatched = 0
                for _ in range(min(5, len(self.job_list))):
                    job = self.job_list.popleft()
                    job_name = job['job_name']
                    if job_name == "import_game_stats":
                        await self._import_game_stats(job['game_id'])
                        jobs_dispatched += 1
                        if jobs_dispatched % 5 == 0:
                            await asyncio.sleep(0.2)
                    elif job_name == "import_collections":
                        await self._import_collections()
                    elif job_name == "import_game_times":
                        await self._import_game_time()

                try:
                    self._recv_task = asyncio.create_task(self._socket.recv())
                    packet = await asyncio.wait_for(self._recv_task, self._RECV_TIMEOUT)
                    self._recv_task = None
                    await self._process_packet(packet)
                except asyncio.TimeoutError:
                    recv_task = self._recv_task
                    if recv_task is not None:
                        recv_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await recv_task
                except asyncio.CancelledError:
                    break
                except (ConnectionClosedOK, ConnectionClosedError) as e:
                    logger.info("Websocket connection closed: %s", repr(e))
                    raise
                except Exception as e:
                    logger.exception("Unexpected error in protobuf client run loop: %s", e)
                    raise
                finally:
                    self._recv_task = None
        finally:
            if self._run_finished is not None and not self._run_finished.done():
                self._run_finished.set_result(None)

    async def _send_service_method_with_name(self, message, target_job_name: str):
        emsg = EMsg.ServiceMethodCallFromClientNonAuthed if self.confirmed_steam_id is None else EMsg.ServiceMethodCallFromClient;
        job_id = next(self._job_id_iterator)
        await self._send(emsg, message, source_job_id=job_id, target_job_name= target_job_name)

    #new workflow:  say hello -> get rsa public key -> log on with password -> handle steam guard -> confirm login
    #unlike how websocket client does this (currently), these functions are written separately for clarity and sanity.

    async def say_hello(self):
        """Say Hello to the server. Necessary before sending non-authed calls.

            If we don't do this, they will just shut down the websocket connection gracefully with "OK", which is most definitely not "OK"
        """
        message = CMsgClientHello()
        message.protocol_version = self._MSG_PROTOCOL_VERSION
        await self._send(EMsg.ClientHello,message)

    #send the get rsa key request
    async def get_rsa_public_key(self, account_name: str):
        """ Send a request to steam's servers for them to generate a public key for the account name provided. 
        
        Each request generates a unique key for each login attempt, so this cannot be cached. It's also not vulnerable to replay attacks. 
        """
        message = CAuthentication_GetPasswordRSAPublicKey_Request()
        message.account_name = account_name
        await self._send_service_method_with_name(message, GET_RSA_KEY) #parsed from SteamKit's gobbledygook

    #process the received the rsa key response. Because we will need all the information about this process, we send the entire message up the chain.
    async def _process_rsa(self, result, body):
        """ Receive the response to the RSA request sent in get_rsa_public_key
        
        parses the message and retrieves the data from it, then sends this along to the handler so it can further process it.
        """
        message = CAuthentication_GetPasswordRSAPublicKey_Response()
        message.ParseFromString(body)
        logger.info("Received RSA KEY")
        if (self.rsa_handler is not None):
            await self.rsa_handler(result, int(message.publickey_mod, 16), int(message.publickey_exp, 16), message.timestamp)
        else:
            logger.warning("NO RSA HANDLER SET!")

    async def log_on_password(self, account_name, enciphered_password: bytes, timestamp: int, os_value):
        """Send a request to begin authentication using a user name and enciphered password. """
        friendly_name: str = sock.gethostname() + " (GOG Galaxy)"

        message = CAuthentication_BeginAuthSessionViaCredentials_Request()

        message.account_name = account_name 
        message.encrypted_password = base64.b64encode(enciphered_password).decode('ascii')
        message.website_id = "Client" 
        message.device_friendly_name = friendly_name
        message.encryption_timestamp = timestamp 
        message.platform_type = EAuthTokenPlatformType.k_EAuthTokenPlatformType_SteamClient
        message.persistence = ESessionPersistence.k_ESessionPersistence_Persistent # this is the default value and i have no idea how reflected enums work in python.

        #device details is readonly. So we can't do this the easy way by creating a new instance and populating it directly. 
        #so let's do it the hard way.
        message.device_details.device_friendly_name = friendly_name 
        message.device_details.os_type = os_value if os_value >= 0 else 0 
        message.device_details.platform_type= EAuthTokenPlatformType.k_EAuthTokenPlatformType_SteamClient
        
        logger.info("Sending log on message using credentials in new authorization workflow")

        await self._send_service_method_with_name(message, LOGIN_CREDENTIALS)

    async def _process_login(self, result, body):
        message = CAuthentication_BeginAuthSessionViaCredentials_Response()
        message.ParseFromString(body) 
        logger.info("Processing Login Response!")
        """
        client_id : int #the id assigned to us.
        steamid : int #the id of the user that signed in
        request_id : bytes #unique request id. needed for the polling function.
        interval : float #interval to poll on.
        allowed_confirmations : List[CAuthentication_AllowedConfirmation] #possible ways to authenticate for 2FA if needed.
        #    Note: Possible values:
        #       k_EAuthSessionGuardType_Unknown, k_EAuthSessionGuardType_None, k_EAuthSessionGuardType_EmailCode = 2, k_EAuthSessionGuardType_DeviceCode = 3,
        #       k_EAuthSessionGuardType_DeviceConfirmation = 4, k_EAuthSessionGuardType_EmailConfirmation = 5, k_EAuthSessionGuardType_MachineToken = 6,
        #   For the sake of copypasta, we're only supporting EmailCode, DeviceCode, and None. Unknown is expected, somewhat, but it's an error.
        weak_token : string #ignored
        agreement_session_url: string #ignored?
        extended_error_message : string #used for errors.
        """
        # Build a lightweight dict with the important fields and normalized types for the login handler.
        login_info = {
            "client_id": int(message.client_id) if getattr(message, "client_id", None) else None,
            "steamid": int(message.steamid) if getattr(message, "steamid", None) else None,
            "request_id": bytes(message.request_id) if getattr(message, "request_id", None) else None,
            "interval": float(message.interval) if getattr(message, "interval", None) else None,
            "allowed_confirmations": [],
            "weak_token": getattr(message, "weak_token", None),
            "agreement_session_url": getattr(message, "agreement_session_url", None),
            "extended_error_message": getattr(message, "extended_error_message", None),
        }

        for ac in getattr(message, "allowed_confirmations", []):
            login_info["allowed_confirmations"].append({
            "type": EAuthSessionGuardType(ac.type) if getattr(ac, "type", None) is not None else None,
            "platform_type": EAuthTokenPlatformType(ac.platform_type) if getattr(ac, "platform_type", None) is not None else None,
            "device_friendly_name": getattr(ac, "device_friendly_name", None),
            "email_domain": getattr(ac, "email_domain", None),
            "prompt_text": getattr(ac, "prompt_text", None),
            })

        # Pass the parsed protobuf message to the registered login handler.
        # The higher-level handler expects the protobuf message type so it can
        # access fields like .steamid, .client_id, and .allowed_confirmations.
        if self.login_handler is not None:
            await self.login_handler(EResult(result), message)
        else:
            logger.warning("NO LOGIN HANDLER SET!")

    async def update_steamguard_data(self, client_id: int, steam_id:int, code:str, code_type: int):
        message = CAuthentication_UpdateAuthSessionWithSteamGuardCode_Request()

        message.client_id = client_id 
        message.steamid= steam_id 
        message.code = code 
        message.code_type = code_type 

        await self._send_service_method_with_name(message, UPDATE_TWO_FACTOR)

    async def _process_steamguard_update(self, result, body):
        message = CAuthentication_UpdateAuthSessionWithSteamGuardCode_Response()
        message.ParseFromString(body) 
        logger.info("Processing Two Factor Response!")
        #this gives us a confirm url, but as of this writing we can ignore it. so, just the result is necessary.

        if (self.two_factor_update_handler is not None):
            await self.two_factor_update_handler(result, message.agreement_session_url) 
        else:
            logger.warning("NO TWO-FACTOR HANDLER SET!")

    async def poll_auth_status(self, client_id:int, request_id:bytes):
        message = CAuthentication_PollAuthSessionStatus_Request()
        message.client_id = client_id 
        message.request_id = request_id 

        await self._send_service_method_with_name(message, CHECK_AUTHENTICATION_STATUS)

    async def _process_auth_poll_status(self, result, body):
        message = CAuthentication_PollAuthSessionStatus_Response()
        message.ParseFromString(body) 

        if (self.poll_status_handler is not None):
            await self.poll_status_handler(result, message)
        else:
            logger.warning("NO POLL STATUS HANDLER SET!")

    #old auth flow. Still necessary for remaining logged in and confirming after doing the new auth flow. 
    async def _get_obfuscated_private_ip(self) -> int:
        # Log websocket state if available (some websocket versions expose an enum-like state)
        try:
            socket_state = getattr(self._socket, 'state', None)
            logger.info('Websocket state is: %s', str(socket_state))
        except Exception:
            # best-effort logging only
            pass

        # Try multiple approaches to obtain the local socket address because the
        # websockets library changed internals across versions. If we can't find
        # a usable IPv4 address, return 0 as a safe fallback.
        address_info = None
        try:
            # Prefer an explicit attribute if present
            address_info = getattr(self._socket, 'local_address', None)

            # Fallback: try to extract address from the transport
            if not address_info:
                transport = getattr(self._socket, 'transport', None) or getattr(self._socket, '_transport', None)
                if transport is not None:
                    address_info = transport.get_extra_info('sockname')

            # Another fallback used by some implementations
            if not address_info:
                writer = getattr(self._socket, 'writer', None)
                if writer is not None:
                    address_info = writer.get_extra_info('sockname')

            if not address_info or not isinstance(address_info, (tuple, list)):
                return 0

            host = address_info[0]
            ip = int(ipaddress.IPv4Address(host))
        except Exception as e:
            logger.error(f"Error getting obfuscated private IP: {e}")
            # Fallback if host is not a valid IPv4 address (e.g., IPv6)
            # or if address unpacking fails for any other reason.
            return 0
        obfuscated_ip = ip ^ self._IP_OBFUSCATION_MASK
        logger.debug(f"Local obfuscated IP: {obfuscated_ip}")
        return obfuscated_ip

    async def send_log_on_token_message(self, account_name: str, steam_id:int, access_token: str, cell_id: int, machine_id: bytes, os_value: int):
        
        resetSteamIDAfterThisCall : bool = False
        if (self.confirmed_steam_id is None):
            resetSteamIDAfterThisCall = True
            self.confirmed_steam_id = steam_id

        message = CMsgClientLogon()
        message.client_supplied_steam_id = steam_id 
        message.protocol_version = self._MSG_PROTOCOL_VERSION 
        message.client_package_version = self._MSG_CLIENT_PACKAGE_VERSION 
        message.cell_id = cell_id 
        message.client_language = "english" 
        message.client_os_type = os_value if os_value >= 0 else 0 
        message.obfuscated_private_ip.v4 = await self._get_obfuscated_private_ip() 
        message.qos_level = 3 
        message.machine_id = machine_id 
        message.account_name = account_name 
        message.should_remember_password = True #even though we don't use a password, this must be true or the refresh token is automatically revoked when we log out. 
        message.eresult_sentryfile = EResult.FileNotFound 
        message.machine_name = sock.gethostname() 
        message.access_token = access_token 
        logger.info("Sending log on message using access token")
        try:
            await self._send(EMsg.ClientLogon, message)
        finally:
            if resetSteamIDAfterThisCall:
                self.confirmed_steam_id = None


    async def _heartbeat(self, interval):
        message = CMsgClientHeartBeat()
        while True:
            await asyncio.sleep(interval)
            await self._send(EMsg.ClientHeartBeat, message)

    async def _process_client_log_on_response(self, body):
        logger.debug("Processing message ClientLogOnResponse")
        message = CMsgClientLogonResponse()
        message.ParseFromString(body) 
        result = message.eresult 
        interval = message.heartbeat_seconds 
        if result == EResult.OK:
            self.confirmed_steam_id = message.client_supplied_steamid 
            self._heartbeat_task = asyncio.create_task(self._heartbeat(interval))
        else:
            logger.info(f"Failed to log on, reason : {message}")
            logger.info(f"Extended info : {message.eresult_extended}") 

        if self.log_on_token_handler is not None:
            steamid_val = int(message.client_supplied_steamid) if message.client_supplied_steamid else None
            account_id = int(message.client_supplied_steamid - self._ACCOUNT_ID_MASK) if message.client_supplied_steamid else None
            cell_id = int(message.cell_id) if message.cell_id else None
            await self.log_on_token_handler(EResult(result), steamid_val, account_id, cell_id)
        else:
            logger.warning("NO LOGIN TOKEN HANDLER SET!")

    async def send_log_off_message(self):
        message = CMsgClientLogOff()
        logger.info("Sending log off message")
        try:
            await self._send(EMsg.ClientLogOff, message)
        except Exception as e:
            logger.error(f"Unable to send logoff message {repr(e)}")

    #retrieve info

    async def _import_game_stats(self, game_id):
        logger.info(f"Importing game stats for {game_id} via service methods")
        await self._import_user_achievements(game_id)
        await self._import_game_achievements_schema(game_id)

    async def _import_user_achievements(self, game_id):
        logger.info(f"Importing user achievements for {game_id}")
        job_id = next(self._job_id_iterator)
        self._job_context_map[job_id] = (game_id, "user")
        
        message = CPlayer_GetUserAchievements_Request()
        message.steamid = self.confirmed_steam_id
        message.appid = int(game_id)
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, GET_USER_ACHIEVEMENTS)

    async def _import_game_achievements_schema(self, game_id):
        logger.info(f"Importing game achievements schema for {game_id}")
        job_id = next(self._job_id_iterator)
        self._job_context_map[job_id] = (game_id, "schema")
        
        message = CPlayer_GetGameAchievements_Request()
        message.appid = int(game_id)
        message.language = "english"
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, GET_GAME_ACHIEVEMENTS)

    async def _import_game_time(self):
        logger.info("Importing game times")
        job_id = next(self._job_id_iterator)
        message = CPlayer_GetLastPlayedTimes_Request()
        message.min_last_played = 0 
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, GET_LAST_PLAYED_TIMES)

    async def set_persona_state(self, state):
        message = CMsgClientChangeStatus()
        message.persona_state = state 
        await self._send(EMsg.ClientChangeStatus, message)

    async def get_friends_statuses(self):
        job_id = next(self._job_id_iterator)
        message = CChat_RequestFriendPersonaStates_Request()
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, REQUEST_FRIEND_PERSONA_STATES)

    async def get_user_infos(self, users, flags):
        message = CMsgClientRequestFriendData()
        message.friends.extend(users) 
        message.persona_state_requested = flags 
        await self._send(EMsg.ClientRequestFriendData, message)

    async def _import_collections(self):
        job_id = next(self._job_id_iterator)
        message = CCloudConfigStore_Download_Request()
        message_inside = CCloudConfigStore_NamespaceVersion()
        message_inside.enamespace = 1 
        message.versions.append(message_inside) 
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None, CLOUD_CONFIG_DOWNLOAD)

    async def get_packages_info(self, steam_licenses: List[SteamLicense]):
        logger.info("Sending call %s with %d package_ids", repr(EMsg.ClientPICSProductInfoRequest), len(steam_licenses))
        message = CMsgClientPICSProductInfoRequest()

        for steam_license in steam_licenses:
            info = message.packages.add() 
            info.packageid = steam_license.license.package_id
            info.access_token = steam_license.license.access_token

        await self._send(EMsg.ClientPICSProductInfoRequest, message)

    async def get_apps_info(self, app_ids):
        app_ids = list(dict.fromkeys(app_ids))
        if not app_ids:
            return
        logger.info("Sending call %s with %d app_ids", repr(EMsg.ClientPICSProductInfoRequest), len(app_ids))
        message = CMsgClientPICSProductInfoRequest()
        for app_id in app_ids:
            info = message.apps.add()
            info.appid = int(app_id)
        await self._send(EMsg.ClientPICSProductInfoRequest, message)

    async def get_presence_localization(self, appid, language='english'):
        logger.info(f"Sending call for rich presence localization with {appid}, {language}")
        message = CCommunity_GetAppRichPresenceLocalization_Request()

        message.appid = appid 
        message.language = language 

        job_id = next(self._job_id_iterator)
        await self._send(EMsg.ServiceMethodCallFromClient, message, job_id, None,
                         target_job_name= GET_APP_RICH_PRESENCE)

    async def accept_update_machine_auth(self, jobid_target, sha_hash, offset, filename, cubtowrite):
        """
        Legacy stub for handling machine auth responses.

        The old protobuf type CMsgClientUpdateMachineAuthResponse is not present in the
        current protobuf set. Keep a safe no-op implementation so callers won't fail,
        and log a warning so this can be revisited if you add/restore the message
        type or find the new equivalent.
        """
        logger.warning(
            "accept_update_machine_auth called but CMsgClientUpdateMachineAuthResponse "
            "is not available in the current protobufs. Ignoring request for %s (job %s).",
            filename, jobid_target
        )
        # Intentionally do nothing. If you find the new protobuf equivalent,
        # replace this stub with code that builds and sends the proper response.
        return None

    async def _send(
        self,
        emsg,
        message,
        source_job_id=None,
        target_job_id=None,
        target_job_name=None
    ):
        proto_header = CMsgProtoBufHeader()
        if self.confirmed_steam_id is not None:
            proto_header.steamid = self.confirmed_steam_id 
        else:
            proto_header.steamid = 0 + self._ACCOUNT_ID_MASK 
        if self._session_id is not None:
            proto_header.client_sessionid = self._session_id 
        if source_job_id is not None:
            proto_header.jobid_source = source_job_id 
        if target_job_id is not None:
            proto_header.jobid_target = target_job_id 
        if target_job_name is not None:
            proto_header.target_job_name = target_job_name 

        header = proto_header.SerializeToString() 

        body = message.SerializeToString() 
        data = struct.pack("<2I", emsg | self._PROTO_MASK, len(header))
        data = data + header + body

        if LOG_SENSITIVE_DATA:
            logger.info("[Out] %s (%dB), params:\n", repr(emsg), len(data), repr(message))
        else:
            logger.info("[Out] %s (%dB)", repr(emsg), len(data))
        await self._socket.send(data)

    async def _process_packet(self, packet):
        package_size = len(packet)
        logger.debug("Processing packet of %d bytes", package_size)
        if package_size < 8:
            logger.warning("Package too small, ignoring...")
            return
        raw_emsg = struct.unpack("<I", packet[:4])[0]
        emsg: int = raw_emsg & ~self._PROTO_MASK
        if raw_emsg & self._PROTO_MASK != 0:
            header_len = struct.unpack("<I", packet[4:8])[0]
            header = CMsgProtoBufHeader()
            header.ParseFromString(packet[8:8 + header_len]) 
            if header.client_sessionid != 0: 
                if self._session_id is None:
                    logger.info("New session id: %d", header.client_sessionid) 
                    self._session_id = header.client_sessionid 
                if self._session_id != header.client_sessionid: 
                    logger.warning('Received session_id %s while client one is %s', header.client_sessionid, self._session_id) 
            await self._process_message(emsg, header, packet[8 + header_len:])
        elif emsg == EMsg.DestJobFailed and package_size >= 15:
            # extended header: emsg u32, header size u8, header version u16, target job id u64
            await self._process_dest_job_failed(struct.unpack_from("<Q", packet, 7)[0])
        else:
            logger.warning("Packet for %d -> EMsg.%s with extended header - ignoring", emsg, EMsg(emsg).name)

    async def _process_message(self, emsg: int, header, body):
        logger.info("[In] %d -> EMsg.%s", emsg, EMsg(emsg).name)
        if emsg == EMsg.Multi:
            await self._process_multi(body)
        elif emsg == EMsg.ClientLogOnResponse:
            await self._process_client_log_on_response(body)
        elif emsg == EMsg.ClientLoggedOff:
            await self._process_client_logged_off(body)
        elif emsg == EMsg.ClientFriendsList:
            await self._process_client_friend_list(body)
        elif emsg == EMsg.ClientPersonaState:
            await self._process_client_persona_state(body)
        elif emsg == EMsg.ClientLicenseList:
            await self._process_license_list(body)
        elif emsg == EMsg.ClientPICSProductInfoResponse:
            await self._process_product_info_response(body)
        elif emsg == EMsg.ClientAccountInfo:
            await self._process_account_info(body)
        elif emsg == EMsg.ClientPlayerNicknameList:
            await self._process_user_nicknames(body)
        elif emsg == EMsg.ServiceMethod:
            await self._process_service_method_response(header.target_job_name, header.jobid_target, header.eresult, body) 
        elif emsg == EMsg.ServiceMethodResponse:
            await self._process_service_method_response(header.target_job_name, header.jobid_target, header.eresult, body) 
        else:
            logger.warning("Ignored message %d", emsg)

    async def _process_multi(self, body):
        logger.debug("Processing message Multi")
        message = CMsgMulti()
        message.ParseFromString(body) 
        if message.size_unzipped > 0: 
            loop = asyncio.get_running_loop()
            data = await loop.run_in_executor(None, gzip.decompress, message.message_body) 
        else:
            data = message.message_body 

        data_size = len(data)
        offset = 0
        size_bytes = 4
        while offset + size_bytes <= data_size:
            size = struct.unpack("<I", data[offset:offset + size_bytes])[0]
            await self._process_packet(data[offset + size_bytes:offset + size_bytes + size])
            offset += size_bytes + size
        logger.debug("Finished processing message Multi")

    async def _process_account_info(self, body):
        logger.debug("Processing message ClientAccountInfo")
        #message = CMsgClientAccountInfo()
        #message.ParseFromString(body)
        logger.info("Client Account Info Message currently unused. It it redundant")

    async def _process_client_logged_off(self, body):
        logger.debug("Processing message ClientLoggedOff")
        message = CMsgClientLoggedOff()
        message.ParseFromString(body) 
        result = message.eresult 

        if self._heartbeat_task is None:
            logger.error("Logged off but heartbeat task was never started")
            return
        self._heartbeat_task.cancel()

        if self.log_off_handler is not None:
            await self.log_off_handler(EResult(result))

    async def _process_user_nicknames(self, body):
        logger.debug("Processing message ClientPlayerNicknameList")
        message = CMsgClientPlayerNicknameList()
        message.ParseFromString(body) 
        nicknames = {}
        for player_nickname in message.nicknames: 
            nicknames[str(player_nickname.steamid)] = player_nickname.nickname

        await self.user_nicknames_handler(nicknames) if self.user_nicknames_handler else None

    async def _process_client_friend_list(self, body):
        logger.debug("Processing message ClientFriendsList")
        if self.relationship_handler is None:
            return

        message = CMsgClientFriendsList()
        message.ParseFromString(body) 
        friends = {}
        for relationship in message.friends: 
            steam_id = int(relationship.ulfriendid)
            details = SteamId.parse(steam_id)
            if details.type_ == EAccountType.Individual:
                friends[steam_id] = EFriendRelationship(relationship.efriendrelationship)

        await self.relationship_handler(message.bincremental, friends) 

    async def _process_client_persona_state(self, body):
        logger.debug("Processing message ClientPersonaState")
        if self.user_info_handler is None:
            return

        message = CMsgClientPersonaState()
        message.ParseFromString(body) 

        translation_appids = set()
        for user in message.friends: 
            user_id = user.friendid
            if user_id == self.confirmed_steam_id and int(user.game_played_app_id) != 0:
                await self.get_apps_info([int(user.game_played_app_id)])
            user_info = ProtoUserInfo()
            if user.HasField("player_name"):
                user_info.name = user.player_name
            if user.HasField("avatar_hash"):
                user_info.avatar_hash = user.avatar_hash
            if user.HasField("persona_state"):
                user_info.state = EPersonaState(user.persona_state)
            if user.HasField("gameid"):
                user_info.game_id = user.gameid
                rich_presence: Dict[str, str] = {}
                for element in user.rich_presence:
                    rich_presence[element.key] = element.value
                    if element.key in ('status', 'steam_display') and "#" in element.value:
                        translation_appids.add(int(user.gameid))
                user_info.rich_presence = rich_presence
                if translation_appids and self.translations_handler:
                    await asyncio.gather(*(self.translations_handler(appid, None) for appid in translation_appids))
            if user.HasField("game_name"):
                user_info.game_name = user.game_name

            await self.user_info_handler(int(user_id), user_info)

    async def _process_license_list(self, body):
        logger.debug("Processing message ClientLicenseList")
        if self.license_import_handler is None:
            return

        message = CMsgClientLicenseList()
        message.ParseFromString(body) 

        licenses_to_check = []

        for license in message.licenses: 
            # license.type 1024 = free games
            # license.flags 520 = unidentified trash entries (games which are not owned nor are free)
            if int(license.flags) == 520:
                continue

            if license.package_id == 0:
                # Packageid 0 contains trash entries for every user
                logger.debug("Skipping packageid 0 ")
                continue

            if int(license.owner_id) == int((self.confirmed_steam_id or 0) - self._ACCOUNT_ID_MASK):
                licenses_to_check.append(SteamLicense(license=license, shared=False))
            else:
                if any(steam_license.license.package_id == license.package_id for steam_license in licenses_to_check):
                    continue
                licenses_to_check.append(SteamLicense(license=license, shared=True))

        await self.license_import_handler(licenses_to_check)

    async def _process_product_info_response(self, body):
        logger.debug("Processing message ClientPICSProductInfoResponse")
        message = CMsgClientPICSProductInfoResponse()
        message.ParseFromString(body) 
        apps_to_parse = []

        def product_info_handler(packages, apps):
            for info in packages:
                package_id = str(info.packageid)
                if self.package_info_handler:
                    self.package_info_handler(package_id)

                package_id = str(info.packageid)
                package_content = vdf.binary_loads(info.buffer[4:])
                package = package_content.get(package_id)
                if package is None:
                    continue

                for app in package['appids'].values():
                    appid = str(app)
                    if self.app_info_handler:
                        self.app_info_handler(package_id=package_id, appid=appid)
                    apps_to_parse.append(app)

            for info in apps:
                app_content = vdf.loads(info.buffer[:-1].decode('utf-8', 'replace'))
                appid = None
                try:
                    appinfo = app_content['appinfo']
                    appid = str(appinfo['appid'])

                    if 'common' in appinfo:
                        type_ = appinfo['common']['type'].lower()
                        title = appinfo['common']['name']
                        parent = None

                        if type_ == 'dlc':
                            logger.debug(f"Example DLC response: {appinfo}")
                            parent = appinfo.get('extended', {}).get('dlcforappid')
                            logger.debug(f"Retrieved dlc {title!r}, parent={parent}")
                        elif type_ == 'game':
                            logger.debug(f"Retrieved game {title!r}")

                        if self.app_info_handler:
                            self.app_info_handler(appid=appid, title=title, type=type_, parent=parent)

                    elif 'public_only' in appinfo:
                        logger.debug(
                            'AppID %s found with no specific structure (limited public info)',
                            appid
                        )

                        if self.app_info_handler:
                            self.app_info_handler(
                                appid=appid,
                                title='unknown',
                                type='unknown',
                                parent=None
                            )

                except KeyError:
                    logger.warning(f"Unrecognized app structure {app_content}")
                    if self.app_info_handler:
                        self.app_info_handler(appid=appid, title='unknown', type='unknown', parent=None)

        product_info_handler(message.packages, message.apps)

        if len(apps_to_parse) > 0:
            logger.debug("Apps to parse: %s", str(apps_to_parse))
            await self.get_apps_info(apps_to_parse)

    async def _process_rich_presence_translations(self, body):
        message = CCommunity_GetAppRichPresenceLocalization_Response()
        message.ParseFromString(body) 

        # keeping info log for further rich presence improvements
        logger.info(f"Received information about rich presence translations for {message.appid}") 
        if self.translations_handler:
            await self.translations_handler(message.appid, message.token_lists)
        else:
            logger.debug("No translations_handler set; skipping rich presence translations processing")

    async def _process_user_time_response(self, body):
        message = CPlayer_GetLastPlayedTimes_Response()
        message.ParseFromString(body) 
        for game in message.games: 
            logger.debug(f"Processing game times for game {game.appid}, playtime: {game.playtime_forever} last time played: {game.last_playtime}")
            if self.times_handler:
                await self.times_handler(game.appid, game.playtime_forever, game.last_playtime)
        if self.times_import_finished_handler:
            await self.times_import_finished_handler(True)

    async def _process_collections_response(self, body):
        message = CCloudConfigStore_Download_Response()
        message.ParseFromString(body) 

        for data in message.data: 
            for entry in data.entries:
                try:
                    loaded_val = json.loads(entry.value)
                    self.collections['collections'][loaded_val['name']] = loaded_val['added']
                except Exception:
                    logger.debug("Failed to parse collection entry", exc_info=True)
        self.collections['event'].set()

    @staticmethod
    def _parse_achievements(message, method, game_id, eresult, body):
        """Return the parsed message (empty if the game has no achievements) or None if Steam refused."""
        if eresult == EResult.OK:
            message.ParseFromString(body)
        elif eresult != EResult.NoMatch:  # NoMatch: this app simply has no achievements
            logger.warning("%s failed for %s: %s", method, game_id, _eresult_name(eresult))
            return None
        return message

    async def _process_dest_job_failed(self, job_id: int):
        """Steam could not route one of our requests: no other answer will come for it."""
        _, kind = self._job_context_map.get(job_id, (None, None))
        if kind == "user":
            await self._process_user_achievements_response(job_id, EResult.Fail, b"")
        elif kind == "schema":
            await self._process_game_achievements_response(job_id, EResult.Fail, b"")
        else:
            logger.warning("Steam failed to deliver job %d", job_id)

    async def _process_user_achievements_response(self, target_job_id, eresult, body):
        logger.info("Processing GetUserAchievements response")
        ctx = self._job_context_map.pop(target_job_id, None)
        if ctx is None:
            logger.warning("Unmapped job ID for user achievements")
            return
        game_id, _ = ctx
        message = self._parse_achievements(CPlayer_GetUserAchievements_Response(), "GetUserAchievements", game_id, eresult, body)
        if self.user_achievements_handler:
            result = self.user_achievements_handler(game_id, message)
            if asyncio.iscoroutine(result):
                await result

    async def _process_game_achievements_response(self, target_job_id, eresult, body):
        logger.info("Processing GetGameAchievements response")
        ctx = self._job_context_map.pop(target_job_id, None)
        if ctx is None:
            logger.warning("Unmapped job ID for game achievements")
            return
        game_id, _ = ctx
        message = self._parse_achievements(CPlayer_GetGameAchievements_Response(), "GetGameAchievements", game_id, eresult, body)
        if self.game_achievements_handler:
            result = self.game_achievements_handler(game_id, message)
            if asyncio.iscoroutine(result):
                await result

    async def _process_service_method_response(self, target_job_name, target_job_id, eresult, body):
        logger.info("Processing message ServiceMethodResponse %s", target_job_name)
        if target_job_name == GET_APP_RICH_PRESENCE:
            await self._process_rich_presence_translations(body)
        elif target_job_name == GET_LAST_PLAYED_TIMES:
            await self._process_user_time_response(body)
        elif target_job_name == CLOUD_CONFIG_DOWNLOAD:
            await self._process_collections_response(body)
        elif target_job_name == GET_USER_ACHIEVEMENTS:
            await self._process_user_achievements_response(target_job_id, eresult, body)
        elif target_job_name == GET_GAME_ACHIEVEMENTS:
            await self._process_game_achievements_response(target_job_id, eresult, body)
        #elif target_job_name == REQUEST_FRIEND_PERSONA_STATES:
            #pass #no idea what to do here. for now, having it error will let me know when it's called so i can see wtf to do with it.
        elif target_job_name == GET_RSA_KEY:
            await self._process_rsa(eresult, body)
        elif target_job_name == LOGIN_CREDENTIALS:
            await self._process_login(eresult, body)
        elif target_job_name == UPDATE_TWO_FACTOR:
            await self._process_steamguard_update(eresult, body)
        elif target_job_name == CHECK_AUTHENTICATION_STATUS:
            await self._process_auth_poll_status(eresult, body)
        else:
            logger.warning("Unparsed message, no idea what it is. Tell me")
            logger.warning("job name: \"" + target_job_name + "\"")
