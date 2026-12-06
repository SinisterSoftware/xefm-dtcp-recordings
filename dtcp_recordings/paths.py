"""Read-only, lazily loaded recorder and folder snapshots."""
import errno
import hashlib
import io
import re
import threading

from pydtcpip.errors import PyDTCPIPError
from xefm.path_base import ReadOnlyPathImpl, UriStatResult
from dtcp_recordings import logic

ENTRIES = {}
DIRECTORIES = {}
CHILDREN = {"": ()}
GENERATIONS = {}
LOCK = threading.RLock()
PREFIX = "dtcprec://"


def _key(path):
    text = str(path)
    return text[len(PREFIX):].strip("/") if text.startswith(PREFIX) else None


def _folder_name(folder):
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", folder.title).strip(" .")
    title = (title or "folder").encode("utf-8")[:150].decode("utf-8", "ignore")
    digest = hashlib.sha256((folder.server + "\n" + folder.object_id).encode()).hexdigest()[:12]
    return f"{title} [{digest}]"


def set_entries(entries):
    with LOCK:
        items = {logic.display_name(entry): entry for entry in entries}
        ENTRIES.update(items)
        CHILDREN[""] = tuple(items)


def set_servers(servers):
    folders = [logic.Folder(url, "0", name) for name, url in servers]
    with LOCK:
        keys = []
        for folder in folders:
            key = _folder_name(folder)
            DIRECTORIES[key] = folder
            keys.append(key)
        CHILDREN[""] = tuple(dict.fromkeys(keys))


def add_server(url):
    folder = logic.Folder(url, "0", url)
    key = _folder_name(folder)
    with LOCK:
        DIRECTORIES[key] = folder
        CHILDREN[""] = tuple(dict.fromkeys((*CHILDREN[""], key)))
    return PREFIX + key


def entry_for_path(path):
    key = _key(path)
    with LOCK:
        return ENTRIES.get(key)


def invalidate(path):
    key = _key(path)
    with LOCK:
        if key not in DIRECTORIES:
            return False
        GENERATIONS[key] = GENERATIONS.get(key, 0) + 1
        CHILDREN.pop(key, None)
        return True


def _children(key):
    while True:
        with LOCK:
            if key in CHILDREN:
                return CHILDREN[key]
            folder = DIRECTORIES.get(key)
            if folder is None:
                raise FileNotFoundError(PREFIX + key)
            generation = GENERATIONS.get(key, 0)
        try:
            folders, entries = logic.run(logic.folder(folder.server, folder.object_id))
        except (PyDTCPIPError, OSError) as error:
            raise OSError(errno.EIO, f"録画機器の一覧取得に失敗しました: {error}") from error
        with LOCK:
            if GENERATIONS.get(key, 0) != generation:
                continue
            child_keys = []
            for child_folder in folders:
                child_key = f"{key}/{_folder_name(child_folder)}"
                DIRECTORIES[child_key] = child_folder
                child_keys.append(child_key)
            for entry in entries:
                child_key = f"{key}/{logic.display_name(entry)}"
                ENTRIES[child_key] = entry
                child_keys.append(child_key)
            CHILDREN[key] = tuple(dict.fromkeys(child_keys))
            return CHILDREN[key]


class RecordingPath(ReadOnlyPathImpl):
    SCHEME = "dtcprec"
    READ_ONLY_MESSAGE = "録画一覧は読み取り専用です。転送には dtcp.move を使用してください。"

    def exists(self):
        with LOCK:
            return not self.key or self.key in DIRECTORIES or self.key in ENTRIES

    def is_dir(self):
        with LOCK:
            return not self.key or self.key in DIRECTORIES

    def iterdir(self):
        if not self.exists():
            raise FileNotFoundError(str(self))
        if not self.is_dir():
            raise NotADirectoryError(str(self))
        for key in _children(self.key):
            yield self.at(key)

    def stat(self):
        if not self.exists():
            raise FileNotFoundError(str(self))
        if self.is_dir():
            return UriStatResult(is_dir=True)
        with LOCK:
            entry = ENTRIES[self.key]
        return UriStatResult(size=len(logic.details(entry).encode("utf-8")))

    def open(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if mode not in ("r", "rt", "rb"):
            raise PermissionError(self.READ_ONLY_MESSAGE)
        if self.is_dir():
            raise IsADirectoryError(str(self))
        entry = entry_for_path(str(self))
        if entry is None:
            raise FileNotFoundError(str(self))
        text = logic.details(entry)
        return io.BytesIO(text.encode(encoding or "utf-8")) if mode == "rb" else io.StringIO(text)


SCHEME = {"class": RecordingPath}
