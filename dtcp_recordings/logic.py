"""Network operations for the recording browser."""
import asyncio
import hashlib
import re
import shutil
import socket
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe

from aiohttp import ClientPayloadError
from pydtcpip import Container, DLNAClient, DTCPClient, DeviceStore, Recording, Resource
from pydtcpip.errors import DLNAError, MoveInitiationRejectedError
from pydtcpip.operations import (
    collect_move_metadata,
    existing_move_outputs,
    is_broadcast,
    is_protected,
    recording_output_path,
    run_move,
    save_stream,
)


@dataclass(frozen=True)
class Entry:
    server: str
    object_id: str
    title: str
    date: str
    duration: str
    count: str
    quality: str
    protected: bool
    resource_url: str
    channel: str = ""


@dataclass(frozen=True)
class Folder:
    server: str
    object_id: str
    title: str


@dataclass(frozen=True)
class StreamTarget:
    executable: str
    url: str
    listener: socket.socket
    token: str


@dataclass(frozen=True)
class MoveRejected:
    reason: str
    stream_resource: Resource | None


class _PlayerDisconnected(Exception):
    pass


def describe(server, recording):
    resource = recording.original_move_resource
    count = recording.copy_count_for(resource) if resource else recording.protection.remaining_copy_count
    value = str(count.value) if count.status == "known" and count.value is not None else "不明"
    return Entry(server, recording.id, recording.title, recording.date or "不明",
                 recording.duration or "不明", value,
                 resource.quality_label if resource else "既定の Move 画質なし",
                 is_protected(recording), resource.url if resource else "",
                 recording.channel_name or "")


def display_name(entry):
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", entry.title).strip(" .")
    title = (title or "recording").encode("utf-8")[:150].decode("utf-8", "ignore")
    digest = hashlib.sha256((entry.server + "\n" + entry.object_id).encode()).hexdigest()[:12]
    return f"{title} [{digest}].txt"


def details(entry):
    return (f"番組: {entry.title}\nチャンネル: {entry.channel or '不明'}\n"
            f"録画日時: {entry.date}\n長さ: {entry.duration}\n"
            f"コピー残数（最後の Move を除く）: {entry.count}\n画質: {entry.quality}\n"
            f"保護: {'あり' if entry.protected else 'なし／不明'}\n"
            "転送は dtcp.move を使用してください。\n")


def _duplicate(item, seen_ids, seen_resources):
    ids = {identity for identity in (item.id, item.reference_id) if identity}
    resource = item.original_move_resource
    key = None
    if resource and resource.url and item.title and item.date:
        key = (resource.url, item.title, item.date, item.channel_name, item.duration)
    duplicate = bool(ids.intersection(seen_ids) or (key is not None and key in seen_resources))
    seen_ids.update(ids)
    if key is not None and not duplicate:
        seen_resources.add(key)
    return duplicate


async def discover():
    async with DLNAClient() as client:
        servers = await client.discover()
        seen = set()
        result = []
        for server in servers:
            description = server.description
            identity = ("udn", description.udn) if description.udn else ("url", description.location)
            if identity not in seen:
                seen.add(identity)
                result.append((description.friendly_name, description.location))
        return result


def _caused_by(error, error_type):
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, error_type):
            return True
        pending.extend(cause for cause in (current.__cause__, current.__context__) if cause is not None)
    return False


async def recordings(url):
    return await _retry_timeout(_recordings, url)


async def folder(url, object_id):
    return await _retry_timeout(_folder, url, object_id)


async def _retry_timeout(operation, *args):
    for timeout in (10.0, 60.0):
        try:
            return await operation(*args, timeout)
        except DLNAError as error:
            if not _caused_by(error, TimeoutError):
                raise
            if timeout == 60.0:
                raise TimeoutError("録画機器の一覧取得がタイムアウトしました。機器の接続や状態を確認してください。") from error


async def _folder(url, object_id, timeout):
    async with DLNAClient(timeout=timeout) as client:
        server = await client.get_server(url)
        objects = []
        size = 100
        while True:
            page, size = await _browse_page(server, object_id, len(objects), size)
            objects.extend(page.objects)
            if page.number_returned == 0 or len(objects) >= page.total_matches:
                break
            if not page.objects:
                raise DLNAError("録画一覧のページに項目がなく、取得を続行できません。")

        folders = []
        entries = []
        seen_ids = set()
        seen_resources = set()
        for item in objects:
            if isinstance(item, Container):
                folders.append(Folder(url, item.id, item.title))
            elif item.upnp_class.startswith("object.item.videoItem") and not is_broadcast(item):
                if not _duplicate(item, seen_ids, seen_resources):
                    entries.append(describe(url, item))
        return folders, entries


async def _recordings(url, timeout):
    async with DLNAClient(timeout=timeout) as client:
        server = await client.get_server(url)
        result = []
        seen_ids = set()
        seen_resources = set()
        async for item in _iter_recordings(server):
            if is_broadcast(item):
                continue
            if not _duplicate(item, seen_ids, seen_resources):
                result.append(describe(url, item))
        return result


async def _browse_page(server, container_id, start, page_size):
    sizes = [page_size, page_size]
    while sizes[-1] > 10:
        sizes.append(max(10, sizes[-1] // 2))
    for index, count in enumerate(sizes):
        try:
            return await server.browse(container_id, start=start, count=count), count
        except DLNAError as error:
            if not _caused_by(error, ClientPayloadError):
                raise
            if index == len(sizes) - 1:
                raise DLNAError(
                    "録画一覧の応答を完全に受信できませんでした。再取得しても改善しません。"
                    "機器の状態やネットワーク接続を確認してください。"
                ) from error


async def _iter_recordings(server):
    pending = deque(server.profile.resolve_recording_roots())
    visited = set()
    recordings = set()
    page_size = 100
    while pending:
        container_id = pending.popleft()
        if container_id in visited:
            continue
        visited.add(container_id)
        start = 0
        while True:
            page, page_size = await _browse_page(server, container_id, start, page_size)
            for item in page.objects:
                if isinstance(item, Container):
                    pending.append(item.id)
                elif item.upnp_class.startswith("object.item.videoItem"):
                    identity = item.reference_id or item.id
                    if identity not in recordings:
                        recordings.add(identity)
                        yield item
            start += len(page.objects)
            if page.number_returned == 0 or start >= page.total_matches:
                break
            if not page.objects:
                raise DLNAError("録画一覧のページに項目がなく、取得を続行できません。")


async def inspect(url, object_id, directory):
    async with DLNAClient() as client:
        server = await client.get_server(url)
        item = await server.get_metadata(object_id)
        if not isinstance(item, Recording) or is_broadcast(item):
            raise ValueError("録画が見つからないか、ライブ放送です。")
        entry = describe(url, item)
        if entry.protected:
            raise ValueError("録画が保護されています。機器側で保護を解除してください。")
        if not entry.resource_url:
            if item.original_move_resource is not None:
                raise ValueError(
                    "既定の Move 用リソースの URL が空です。録画機器の報告を確認してください。"
                )
            if any(resource.protocol_info.is_dtcp for resource in item.resources):
                raise ValueError(
                    "保存画質の Move 用リソースを自動選択できません。変換済みなど別の DTCP-IP 画質が"
                    "報告されています。pydtcpip info --basic で確認してください。"
                )
            raise ValueError(
                "録画情報に DTCP-IP リソースが報告されていません。pydtcpip info --basic で確認してください。"
                "機器によっては送り出しが必要ですが、この情報だけでは判定できません。"
            )
        output = recording_output_path(directory, server.description.udn, item)
        if existing_move_outputs(output) or output.with_name(f".{output.name}.part").exists():
            raise FileExistsError(f"保存先または関連ファイルが既に存在します: {output}")
        return entry, output


async def transfer(expected, output, job):
    async with DLNAClient() as dlna:
        server = await dlna.get_server(expected.server)
        item = await server.get_metadata(expected.object_id)
        if not isinstance(item, Recording) or is_broadcast(item) or describe(expected.server, item) != expected:
            raise ValueError("確認後に録画情報が変わりました。一覧から再度確認してください。")
        if is_protected(item) or item.original_move_resource is None:
            raise ValueError("保護された録画または Move 非対応の録画です。")
        if existing_move_outputs(output) or output.with_name(f".{output.name}.part").exists():
            raise FileExistsError(f"保存先または関連ファイルが既に存在します: {output}")
        store = DeviceStore()
        credentials = store.load_credentials()
        job.checkpoint()
        async with DTCPClient(credentials, srm=store.load_srm(), on_srm_update=store.save_srm) as client:
            _, sidecar = await collect_move_metadata(server, item, output)
            job.checkpoint()

            try:
                return await run_move(client, item.original_move_resource, output,
                                      media_server=server, sidecar=sidecar, on_event=_progress(job))
            except MoveInitiationRejectedError as error:
                resource = item.original_resource
                if resource is None or resource.is_original_quality is not True or not resource.url:
                    resource = None
                return MoveRejected(str(error), resource)


def _progress(job):
    total = 0

    def progress(event):
        nonlocal total
        if event.type == "transfer_started":
            total = event.total_content_bytes or 0
        if event.type == "transfer_progressed":
            job.item_progress(event.written_bytes, total)
        if event.type in ("transfer_started", "transfer_progressed", "transfer_received", "sink_persisted"):
            job.checkpoint()

    return progress


async def save_via_stream(expected, resource, output, job):
    async with DLNAClient() as dlna:
        server = await dlna.get_server(expected.server)
        item = await server.get_metadata(expected.object_id)
        if (not isinstance(item, Recording) or is_broadcast(item)
                or describe(expected.server, item) != expected or item.original_resource != resource
                or resource.is_original_quality is not True or not resource.url):
            raise ValueError("確認後に録画情報またはストリーミング画質が変わりました。一覧から再度確認してください。")
        if existing_move_outputs(output) or output.with_name(f".{output.name}.part").exists():
            raise FileExistsError(f"保存先または関連ファイルが既に存在します: {output}")
        store = DeviceStore()
        credentials = store.load_credentials()
        job.checkpoint()
        async with DTCPClient(credentials, srm=store.load_srm(), on_srm_update=store.save_srm) as client:
            _, sidecar = await collect_move_metadata(server, item, output)
            job.checkpoint()
            return await save_stream(client, resource, output, sidecar=sidecar, on_event=_progress(job))


def run(coroutine):
    return asyncio.run(coroutine)


def prepare_stream():
    executable = shutil.which("mpv.exe") or shutil.which("mpv") or shutil.which("mpv.com")
    if executable is None:
        raise FileNotFoundError("mpv が PATH に見つかりません。mpv をインストールしてください。")
    token = token_urlsafe(24)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
    except BaseException:
        listener.close()
        raise
    port = listener.getsockname()[1]
    return StreamTarget(executable, f"http://127.0.0.1:{port}/{token}", listener, token)


async def stream_to_mpv(client, resource, job, listener, token):
    connected = asyncio.Event()
    server_task = None
    total = resource.cleartext_size or 0

    async def serve(reader, writer):
        async def send(data):
            try:
                writer.write(data)
                await writer.drain()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as exc:
                raise _PlayerDisconnected from exc

        async def wait_for_disconnect():
            while await reader.read(4096):
                pass

        try:
            request = await asyncio.wait_for(reader.readline(), timeout=10)
            method, path, _version = request.decode("ascii").strip().split(" ", 2)
            while await asyncio.wait_for(reader.readline(), timeout=10) not in (b"\r\n", b"\n", b""):
                pass
            if method != "GET" or path != f"/{token}":
                writer.write(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                raise ValueError("mpv からのストリーム要求が不正です。")

            await send(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: video/mp2t\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Cache-Control: no-store\r\n"
                b"Connection: close\r\n\r\n"
            )
            connected.set()

            async def send_chunk(data):
                job.checkpoint()
                await send(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
                job.item_progress(bytes_sent[0] + len(data), total)
                bytes_sent[0] += len(data)

            bytes_sent = [0]
            stream_task = asyncio.create_task(client.stream(resource, send_chunk))
            disconnect_task = asyncio.create_task(wait_for_disconnect())
            try:
                done, _ = await asyncio.wait((stream_task, disconnect_task), return_when=asyncio.FIRST_COMPLETED)
                if stream_task in done:
                    received = await stream_task
                else:
                    try:
                        await disconnect_task
                    except (ConnectionResetError, ConnectionAbortedError):
                        pass
                    return None
            finally:
                for task in (stream_task, disconnect_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(stream_task, disconnect_task, return_exceptions=True)
            if received == 0:
                raise RuntimeError("録画機器から映像データを受信できませんでした。")
            await send(b"0\r\n\r\n")
            return received
        except _PlayerDisconnected:
            return None
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    def accept(reader, writer):
        nonlocal server_task
        if server_task is None:
            server_task = asyncio.create_task(serve(reader, writer))
        else:
            writer.close()

    server = await asyncio.start_server(accept, sock=listener)
    try:
        for _ in range(200):
            job.checkpoint()
            if connected.is_set():
                break
            if server_task is not None and server_task.done():
                return await server_task
            await asyncio.sleep(0.1)
        else:
            raise TimeoutError("mpv がストリームに接続しませんでした。mpv が起動しているか確認してください。")

        if server_task is None:
            raise RuntimeError("mpv からストリーム接続がありませんでした。")
        while not server_task.done():
            job.checkpoint()
            await asyncio.wait((server_task,), timeout=0.1)
        return await server_task
    finally:
        server.close()
        if server_task is not None and not server_task.done():
            server_task.cancel()
            await asyncio.gather(server_task, return_exceptions=True)
        await server.wait_closed()


async def stream_recording(url, object_id, job, listener, token):
    async with DLNAClient() as dlna:
        server = await dlna.get_server(url)
        item = await server.get_metadata(object_id)
        if not isinstance(item, Recording) or is_broadcast(item):
            raise ValueError("録画が見つからないか、ライブ放送です。")
        resource = item.original_resource
        if resource is None:
            raise ValueError("保存済み画質のストリーミング用リソースがありません。")
        store = DeviceStore()
        credentials = store.load_credentials()
        job.checkpoint()
        async with DTCPClient(credentials, srm=store.load_srm(), on_srm_update=store.save_srm) as client:
            return await stream_to_mpv(client, resource, job, listener, token)
