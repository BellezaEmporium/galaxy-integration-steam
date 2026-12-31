from io import BytesIO
import os
import sys
import json
import tempfile
from shutil import rmtree, which, copytree, copy2

from urllib.request import urlopen #used to retrieve the proto files from github.
from http.client import HTTPResponse
import zipfile

from invoke.tasks import task
from galaxy.tools import zip_folder_to_file
import requests

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
PROTOC_DIR = os.path.join(BASE_DIR, "protoc")

with open(os.path.join(BASE_DIR, "src", "manifest.json"), "r") as f:
    MANIFEST = json.load(f)

# Certain deps do not have any macOS universal wheel.
PLATFORMS = {
    "windows": "win_amd64",
    "mac_silicon": "macosx_11_0_arm64",
    "mac_classic": "macosx_10_15_x86_64"
}

if sys.platform == 'win32':
    DIST_DIR = os.environ['localappdata'] + '\\GOG.com\\Galaxy\\plugins\\installed'
    
    if which("py"):
        PYTHON_EXE = "py -3.13"
    else:
        PYTHON_EXE = "python"

    PROTOC_EXE = os.path.join(PROTOC_DIR, "bin", "protoc.exe")
    PROTOC_INCLUDE_DIR = os.path.join(PROTOC_DIR, "include")
    PROTOC_DOWNLOAD_URL = "https://github.com/protocolbuffers/protobuf/releases/download/v35.1/protoc-35.1-win64.zip"

elif sys.platform == 'darwin':
    DIST_DIR = os.path.realpath(os.path.expanduser("~/Library/Application Support/GOG.com/Galaxy/plugins/installed"))
    PYTHON_EXE = "python"

    PROTOC_EXE = os.path.join(PROTOC_DIR, "bin", "protoc")
    PROTOC_INCLUDE_DIR = os.path.join(PROTOC_DIR, "include")
    PROTOC_DOWNLOAD_URL = "https://github.com/protocolbuffers/protobuf/releases/download/v35.1/protoc-35.1-osx-x86_64.zip"


@task
def build(c, output='output', ziparchive=None, platform=None):
    if platform is None:
        if sys.platform == "win32":
            platform = PLATFORMS["windows"]
        elif sys.platform == "darwin":
            platform = PLATFORMS["macos"]
        else:
            raise RuntimeError(f"Unsupported host platform: {sys.platform}")

    if platform not in PLATFORMS.values():
        raise ValueError(f"Unsupported target platform: {platform}")
    
    if os.path.exists(output):
        print('--> Removing {} directory'.format(output))
        rmtree(output)

    # Firstly dependencies need to be "flattened" with pip-compile,
    # as pip requires --no-deps if --platform is used.
    print('--> Flattening dependencies to temporary requirements file')
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as tmp:
        c.run(
            f'"{sys.executable}" -m piptools compile '
            'requirements/app.txt --resolver=backtracking --output-file=-',
            out_stream=tmp
        )

    if platform == PLATFORMS["mac_classic"]:
        with open(tmp.name, "r+", encoding="utf-8") as requirements:
            content = requirements.read()
            content = content.replace(
                'cryptography==51.0.1 ; sys_platform != "darwin" or platform_machine != "x86_64"',
                'cryptography==48.0.1',
            )
            requirements.seek(0)
            requirements.write(content)
            requirements.truncate()
    # Then install all stuff with pip to output folder
    print('--> Installing with pip for specific version')
    args = [
        sys.executable, '-m', 'pip', 'install',
        '-r', tmp.name,
        '--python-version', '313',
        '--implementation', 'cp',
        '--abi', 'cp313',
        '--platform', platform,
        '--only-binary=:all:',
        '--target', output,
        '--no-compile',
        '--no-deps',
    ]
    c.run(" ".join(
        f'"{arg}"' if " " in str(arg) else str(arg)
        for arg in args
    ), echo=True)
    os.unlink(tmp.name)

    print('--> Copying source files')
    copytree("src", output, dirs_exist_ok=True)

    if ziparchive is not None:
        print('--> Compressing to {}'.format(ziparchive))
        zip_folder_to_file(output, ziparchive)

def _read_url(response :HTTPResponse) -> str:
    charset = response.headers.get_content_charset('utf-8')
    raw_data = response.read()
    return raw_data.decode(charset)


def _get_filename_from_url(url: str) -> str:
    return url.split("/")[-1]


def _remove_top_level_message_block(source_text: str, message_name: str) -> str:
    start_marker = f"message {message_name} {{"
    start_index = source_text.find(start_marker)

    if start_index == -1:
        return source_text

    open_brace_index = source_text.find("{", start_index)
    if open_brace_index == -1:
        return source_text

    depth = 0
    end_index = open_brace_index

    for index in range(open_brace_index, len(source_text)):
        character = source_text[index]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                end_index = index + 1
                break

    while end_index < len(source_text) and source_text[end_index] in "\r\n":
        end_index += 1

    return source_text[:start_index] + source_text[end_index:]


def _pull_protobufs_internal(selection: str, silent: bool = False, clear_directory: bool = False):
    target_dir = os.path.join(BASE_DIR, "protobuf_files", "proto")
    list_file = os.path.join(BASE_DIR, "protobuf_files", f"protobuf_{selection}.txt")

    # Only clear the directory if explicitly requested
    if clear_directory and os.path.exists(target_dir):
        try:
            rmtree(target_dir)
        except Exception:
            pass

    os.makedirs(target_dir, exist_ok=True)

    with open(list_file, "r") as file:
        urls = filter(None, file.read().split("\n"))

    for url in urls:
        if not silent:
            print("Retrieving: " + url)

        file_name = _get_filename_from_url(url)

        response = urlopen(url)
        data = _read_url(response)

        # needed to avoid packages of the form ...steam_auth.steamclient_pb2
        if ".steamclient.proto" in file_name:
            file_name = file_name.replace(".steamclient.proto", ".proto")
        if ".steamclient.proto" in data:
            data = data.replace(".steamclient.proto", ".proto")

        if "cc_generic_services" in data:
            data = data.replace("cc_generic_services", "py_generic_services")

        if selection == "webui":
            # lil' hack to avoid name collisions; the definitions are (almost) identical so this shouldn't break anything
            data = data.replace("common_base.proto", "steammessages_unified_base.proto")
            data = data.replace("common.proto", "steammessages_base.proto")

        # force proto2 syntax if not yet enforced
        if "proto2" not in data:
            data = f'syntax = "proto2";\n' + data

        with open(os.path.join(target_dir, file_name), "w") as dest:
            dest.write(data)


@task
def InstallProtoc(c):
    if os.path.exists(PROTOC_DIR) and os.path.isdir(PROTOC_DIR):
        print("protoc directory already exists, remove it if you want to reinstall protoc")
        return

    os.makedirs(PROTOC_DIR)

    resp = requests.get(PROTOC_DOWNLOAD_URL, stream=True)
    resp.raise_for_status()

    with zipfile.PyZipFile(BytesIO(resp.content)) as zipf:
        zipf.extractall(PROTOC_DIR)

    print("protoc successfully installed")

@task
def PullProtobufSteamMessages(c, silent=False):
   _pull_protobufs_internal("steammessages", silent)

@task
def PullProtobufWebui(c, silent=False):
   _pull_protobufs_internal("webui", silent)

@task
def PullAllProtobufFiles(c, silent=False):
    target_dir = os.path.join(BASE_DIR, "protobuf_files", "proto")
    if os.path.exists(target_dir):
        rmtree(target_dir)
    
    _pull_protobufs_internal("steammessages", silent, clear_directory=False)
    _pull_protobufs_internal("webui", silent, clear_directory=False)

@task
def ClearProtobufFiles(c):
    filelist = [ f for f in os.listdir("protobuf_files/proto") if f.endswith(".proto") ]
    for f in filelist:
        os.remove(os.path.join("protobuf_files/proto", f))



@task
def GenerateProtobufMessages(c):
    proto_files_dir = os.path.join(BASE_DIR, "protobuf_files", "proto")

    out_dir = os.path.join(BASE_DIR, "src", "steam_network", "protocol", "messages")

    try:
        rmtree(os.path.join(out_dir))
    except Exception:
        pass  # directory probably just didn't exist

    os.makedirs(os.path.join(out_dir), exist_ok=True)

    # make sure __init__.py is there
    with open(os.path.join(out_dir, "__init__.py"), "wb") as fp:
        fp.write(b"")

    # The last protobuf updates actually contained duplicate areas. 
    # To avoid the issue of protoc generating multiple files with the same name, 
    # we will remove the duplicate message definitions before running protoc. 
    # This is not ideal, but it is a lot easier than trying to rename the messages 
    # and then update all the references to them.
    with tempfile.TemporaryDirectory() as temp_proto_dir:
        duplicate_message_names = (
            "CCDDBAppDetailCommon",
            "CClanEventUserNewsTuple",
            "CClanMatchEventByRange",
        )

        for file_name in os.listdir(proto_files_dir):
            source_path = os.path.join(proto_files_dir, file_name)
            temp_path = os.path.join(temp_proto_dir, file_name)

            if file_name == "service_community.proto":
                with open(source_path, "r", encoding="utf-8") as source_file:
                    source_text = source_file.read()

                for message_name in duplicate_message_names:
                    source_text = _remove_top_level_message_block(source_text, message_name)

                with open(temp_path, "w", encoding="utf-8") as temp_file:
                    temp_file.write(source_text)
            else:
                copy2(source_path, temp_path)

        all_files = " ".join(map(lambda x: '"' + os.path.join(temp_proto_dir, x) + '"', os.listdir(temp_proto_dir)))
        print(f'"{PROTOC_EXE}" -I "{temp_proto_dir}" --python_out="{out_dir}" {all_files}')
        c.run(f'"{PROTOC_EXE}" -I "{temp_proto_dir}" --python_out="{out_dir}" {all_files}')


@task
def ClearGeneratedProtobufs(c, genFile = True):
    out_dir = "./protobuf_files/gen/" if genFile else "src/steam_network/protocol/messages"
    filelist = [ f for f in os.listdir(out_dir) if f.endswith(".py") ]
    for f in filelist:
        os.remove(os.path.join(out_dir, f))

@task
def test(c):
    c.run('pytest')


@task
def install(c):
    dist_path = os.path.join(DIST_DIR, "steam_" + MANIFEST['guid'])
    build(c, output=dist_path)


@task
def pack(c):
    for name, platform in PLATFORMS.items():
        print(f"--> Building {name} ({platform})")
        build(
            c,
            output=f"steam_{name}",
            ziparchive=f"{platform}.zip",
            platform=platform,
        )
        print(f"--> Removing steam_{name}")
        rmtree(f"steam_{name}")
