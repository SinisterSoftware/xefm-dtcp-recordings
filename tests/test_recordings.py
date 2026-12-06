import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

from dtcp_recordings import actions, layout, logic, paths


def entry(count="不明", title="News"):
    return logic.Entry("http://server/description", "id/1", title, "today", "30m",
                       count, "DR", False, "http://server/video")


class Job:
    def checkpoint(self):
        pass

    def item_progress(self, done, total):
        pass


class FakeContext:
    def __init__(self, directory):
        self.pane = SimpleNamespace(focused=SimpleNamespace(path="dtcprec://" + logic.display_name(entry())))
        self.other = SimpleNamespace(path=directory, refresh=lambda: None)
        self.messages = []
        self.tasks = []
        self.confirmation = None
        self.input_callback = None
        self.programs = []

    def message(self, text):
        self.messages.append(text)

    def run_task(self, title, work, **kwargs):
        self.tasks.append((work, kwargs["on_done"]))

    def confirm(self, prompt, **kwargs):
        self.confirmation = (prompt, kwargs["on_result"])

    def input(self, prompt, **kwargs):
        self.input_callback = kwargs["on_accept"]

    def run_program(self, command, **kwargs):
        self.programs.append((command, kwargs))

    def finish(self, value):
        _, done = self.tasks.pop(0)
        done(self, SimpleNamespace(ok=True, status="done", value=value))


class RecordingsTests(unittest.TestCase):
    def setUp(self):
        paths.set_entries([entry()])

    def test_virtual_listing_and_duplicates(self):
        second = logic.Entry("http://server/description", "id/2", "News", "today", "30m",
                             "0", "DR", False, "http://server/video2")
        paths.set_entries([entry(), second])
        root = paths.RecordingPath("dtcprec://")
        children = list(root.iterdir())
        self.assertEqual(len(children), 2)
        self.assertNotEqual(children[0].name, children[1].name)
        self.assertEqual(paths.entry_for_path(str(children[0])), entry())
        self.assertIn("不明", children[0].open().read())
        with self.assertRaises(PermissionError):
            children[0].open("w")

    def test_device_folder_navigation_and_refresh(self):
        paths.set_servers([("Recorder A", "http://a"), ("Recorder B", "http://b")])
        root = paths.RecordingPath("dtcprec://")
        devices = list(root.iterdir())
        self.assertEqual(len(devices), 2)
        first = paths.RecordingPath(str(devices[0]))
        second = paths.RecordingPath(str(devices[1]))
        folder = logic.Folder("http://a", "child/id", "Shows/Drama")
        first_entry = entry()
        second_entry = logic.Entry("http://b", "id/2", "Second", "today", "30m",
                                   "1", "DR", False, "http://b/video")

        async def list_folder(url, object_id):
            if url == "http://a" and object_id == "0":
                return [folder], []
            if url == "http://a" and object_id == "child/id":
                return [], [first_entry]
            if url == "http://b" and object_id == "0":
                return [], [second_entry]
            raise AssertionError("unexpected folder")

        with patch.object(logic, "folder", side_effect=list_folder) as load:
            subfolder = list(first.iterdir())[0]
            self.assertTrue(subfolder.is_dir())
            self.assertEqual(str(subfolder.parent), str(devices[0]))
            recording = list(paths.RecordingPath(str(subfolder)).iterdir())[0]
            self.assertEqual(paths.entry_for_path(recording), first_entry)
            self.assertEqual(paths.entry_for_path(list(second.iterdir())[0]), second_entry)
            list(first.iterdir())
            self.assertEqual(load.call_count, 3)
            self.assertTrue(paths.invalidate(str(subfolder)))
            self.assertEqual(paths.entry_for_path(list(paths.RecordingPath(str(subfolder)).iterdir())[0]),
                             first_entry)
            self.assertEqual(load.call_count, 4)
            list(second.iterdir())
            self.assertEqual(load.call_count, 4)

    def test_folder_failure_is_not_cached_as_empty(self):
        paths.set_servers([("Recorder", "http://fail")])
        device = paths.RecordingPath(str(next(paths.RecordingPath("dtcprec://").iterdir())))
        with patch.object(logic, "folder", side_effect=[logic.DLNAError("incomplete"), ([], [])]) as load:
            with self.assertRaisesRegex(OSError, "incomplete"):
                list(device.iterdir())
            self.assertEqual(list(device.iterdir()), [])
            self.assertEqual(load.call_count, 2)

    def test_refresh_discards_an_older_inflight_listing(self):
        paths.set_servers([("Recorder", "http://race")])
        device = paths.RecordingPath(str(next(paths.RecordingPath("dtcprec://").iterdir())))
        started = threading.Event()
        release = threading.Event()
        old = entry(title="Old")
        new = entry(title="New")
        attempts = 0

        async def fetch(url, object_id):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                if not release.wait(5):
                    raise TimeoutError("test timed out")
                return [], [old]
            return [], [new]

        found = []
        with patch.object(logic, "folder", side_effect=fetch):
            thread = threading.Thread(target=lambda: found.extend(device.iterdir()))
            thread.start()
            self.assertTrue(started.wait(5))
            self.assertTrue(paths.invalidate(str(device)))
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual([paths.entry_for_path(item).title for item in found], ["New"])
        self.assertEqual(attempts, 2)

    def test_discovery_puts_devices_in_original_pane(self):
        pane = SimpleNamespace(path="C:\\", cd=MagicMock(), refresh=MagicMock())
        ctx = FakeContext(".")
        ctx.pane = pane
        actions.browse(ctx)
        ctx.pane = SimpleNamespace(path="D:\\", cd=MagicMock())
        ctx.finish([("Recorder", "http://a")])
        pane.cd.assert_called_once_with("dtcprec://")
        self.assertEqual(len(list(paths.RecordingPath("dtcprec://").iterdir())), 1)

    def test_open_server_and_refresh_only_current_folder(self):
        pane = SimpleNamespace(path="C:\\", cd=MagicMock(), refresh=MagicMock())
        ctx = FakeContext(".")
        ctx.pane = pane
        actions.open_server(ctx)
        ctx.input_callback("http://recorder/device.xml")
        device_uri = pane.cd.call_args.args[0]
        self.assertTrue(device_uri.startswith("dtcprec://"))
        pane.path = device_uri
        with patch.object(paths, "invalidate", return_value=True) as invalidate:
            actions.refresh(ctx)
        invalidate.assert_called_once_with(device_uri)
        pane.refresh.assert_called_once()

    def test_confirmation_required_for_unknown_and_final_move(self):
        with tempfile.TemporaryDirectory() as directory:
            for count in ("不明", "0", "2"):
                ctx = FakeContext(directory)
                actions.move(ctx)
                ctx.finish((entry(count), Path(directory) / "show.m2ts"))
                prompt, answer = ctx.confirmation
                self.assertIn(count, prompt)
                self.assertIn("削除", prompt)
                answer(False)
                self.assertEqual(len(ctx.tasks), 0)
                answer(True)
                self.assertEqual(len(ctx.tasks), 1)
                self.assertIsNone(ctx.input_callback)

    def test_nonlocal_destination_refused(self):
        ctx = FakeContext("ssh://host/folder")
        actions.move(ctx)
        self.assertEqual(ctx.tasks, [])
        self.assertIn("ローカル", ctx.messages[0])

    def test_move_rejection_requires_separate_stream_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = FakeContext(directory)
            actions.move(ctx)
            ctx.finish((entry(), Path(directory) / "show.m2ts"))
            ctx.confirmation[1](True)
            resource = object()
            ctx.finish(logic.MoveRejected("rejected", resource))
            self.assertIn("Move 開始を拒否", ctx.messages[0])
            prompt, confirm = ctx.confirmation
            self.assertIn("show-stream.m2ts", prompt)
            self.assertIn("コピー残数は変更されません", prompt)
            confirm(False)
            self.assertEqual(len(ctx.tasks), 0)
            confirm(True)
            self.assertEqual(len(ctx.tasks), 1)
            work, done = ctx.tasks.pop(0)
            with patch.object(logic, "save_via_stream", new=AsyncMock(return_value=123)) as save:
                self.assertEqual(work(Job()), 123)
            self.assertEqual(save.await_args.args[:3],
                             (entry(), resource, Path(directory) / "show-stream.m2ts"))
            done(ctx, SimpleNamespace(ok=True, status="done", value=123))
            self.assertIn("ストリーミング保存完了", ctx.messages[-1])
            self.assertNotIn("resume", " ".join(ctx.messages))

    def test_move_rejection_without_original_stream_offers_no_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = FakeContext(directory)
            actions.move(ctx)
            ctx.finish((entry(), Path(directory) / "show.m2ts"))
            ctx.confirmation[1](True)
            ctx.confirmation = None
            ctx.finish(logic.MoveRejected("rejected", None))
            self.assertIsNone(ctx.confirmation)
            self.assertEqual(ctx.tasks, [])
            self.assertIn("選択できません", ctx.messages[-1])

    def test_other_move_failure_retains_resume_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = FakeContext(directory)
            actions.move(ctx)
            ctx.finish((entry(), Path(directory) / "show.m2ts"))
            ctx.confirmation[1](True)
            _, done = ctx.tasks.pop(0)
            done(ctx, SimpleNamespace(ok=False, status="failed", error=RuntimeError("network error")))
            self.assertIn("network error", ctx.messages[0])
            self.assertIn("resume", ctx.messages[1])

    def test_changed_metadata_blocks_transfer_before_credentials(self):
        class FakeServer:
            async def get_metadata(self, object_id):
                return object()

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get_server(self, url):
                return FakeServer()

        with patch.object(logic, "DLNAClient", FakeClient), patch.object(logic, "DeviceStore") as store:
            with self.assertRaisesRegex(ValueError, "変わりました"):
                asyncio.run(logic.transfer(entry(), Path("unused.m2ts"), Job()))
            store.assert_not_called()

    def test_move_inspection_distinguishes_unselectable_resources(self):
        from pydtcpip.models import ProtocolInfo, ProtectionValue, Recording, RecordingProtection, Resource

        def resource(content_type, converted, url="http://server/video", flags=None):
            return Resource(
                url=url, raw_xml="", attributes={},
                protocol_info=ProtocolInfo(
                    raw="", protocol="http-get", network="*", content_type=content_type,
                    parameters={"DLNA.ORG_CI": "1" if converted else "0",
                                **({"DTCP.COM_FLAGS": flags} if flags is not None else {})},
                    content_type_parameters={},
                ),
            )

        protection = RecordingProtection(
            remaining_copy_count=ProtectionValue[int](status="omitted", source="metadata"),
            is_move_supported=ProtectionValue[bool](status="omitted", source="metadata"),
            is_transaction_move_supported=ProtectionValue[bool](status="omitted", source="metadata"),
        )

        async def inspect(resources):
            recording = Recording(
                id="1", parent_id="0", title="News", upnp_class="object.item.videoItem",
                description=None, long_description=None, channel_name=None, genres=(),
                date=None, duration=None, resources=resources, protection=protection, raw_xml="",
            )
            server = SimpleNamespace(get_metadata=AsyncMock(return_value=recording),
                                     description=SimpleNamespace(udn="uuid:test"))
            client = MagicMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=None)
            client.get_server = AsyncMock(return_value=server)
            with (patch.object(logic, "DLNAClient", return_value=client),
                  patch.object(logic, "DeviceStore") as store,
                  patch.object(logic, "recording_output_path", return_value=Path("unused.m2ts")),
                  patch.object(logic, "existing_move_outputs", return_value=[])):
                try:
                    return await logic.inspect("http://server", "1", Path("."))
                finally:
                    store.assert_not_called()

        with self.assertRaisesRegex(ValueError, "別の DTCP-IP 画質"):
            asyncio.run(inspect((resource("application/x-dtcp1", True),)))
        with self.assertRaisesRegex(ValueError, "DTCP-IP リソースが報告されていません"):
            asyncio.run(inspect((resource("video/mpeg", False),)))
        with self.assertRaisesRegex(ValueError, "URL が空"):
            asyncio.run(inspect((resource("application/x-dtcp1", False, flags="00000000"),
                                 resource("application/x-dtcp1", False, url="", flags="80000000"))))
        selected, _ = asyncio.run(inspect((resource("application/x-dtcp1", False),)))
        self.assertEqual(selected.resource_url, "http://server/video")

    def test_move_rechecks_and_uses_pydtcpip_move(self):
        recording = MagicMock(spec=logic.Recording)
        resource = object()
        recording.original_move_resource = resource

        class FakeServer:
            async def get_metadata(self, object_id):
                return recording

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get_server(self, url):
                return FakeServer()

        class FakeDTCP:
            def __init__(self, credentials, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        fake_store = MagicMock()
        output = Path("unused.m2ts")
        with (patch.object(logic, "DLNAClient", FakeClient),
              patch.object(logic, "DTCPClient", FakeDTCP),
              patch.object(logic, "DeviceStore", return_value=fake_store),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "is_protected", return_value=False),
              patch.object(logic, "describe", return_value=entry()),
              patch.object(logic, "existing_move_outputs", return_value=[]),
              patch.object(logic, "collect_move_metadata", new=AsyncMock(return_value=(None, "sidecar"))),
              patch.object(logic, "run_move", new=AsyncMock(return_value=123)) as run_move):
            self.assertEqual(asyncio.run(logic.transfer(entry(), output, Job())), 123)
            self.assertIs(run_move.await_args.args[1], resource)
            self.assertEqual(run_move.await_args.args[2], output)
            self.assertEqual(run_move.await_args.kwargs["sidecar"], "sidecar")

    def test_only_move_initiation_rejection_offers_proven_original_resource(self):
        from pydtcpip.errors import MoveInitiationRejectedError

        recording = MagicMock(spec=logic.Recording)
        recording.original_move_resource = object()
        resource = SimpleNamespace(is_original_quality=True, url="http://server/stream")
        recording.original_resource = resource
        server = SimpleNamespace(get_metadata=AsyncMock(return_value=recording))
        dlna = MagicMock()
        dlna.__aenter__ = AsyncMock(return_value=dlna)
        dlna.__aexit__ = AsyncMock(return_value=False)
        dlna.get_server = AsyncMock(return_value=server)
        dtcp = MagicMock()
        dtcp.__aenter__ = AsyncMock(return_value=dtcp)
        dtcp.__aexit__ = AsyncMock(return_value=False)
        with (patch.object(logic, "DLNAClient", return_value=dlna),
              patch.object(logic, "DTCPClient", return_value=dtcp),
              patch.object(logic, "DeviceStore"),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "is_protected", return_value=False),
              patch.object(logic, "describe", return_value=entry()),
              patch.object(logic, "existing_move_outputs", return_value=[]),
              patch.object(logic, "collect_move_metadata", new=AsyncMock(return_value=(None, None))),
              patch.object(logic, "run_move", new=AsyncMock(side_effect=MoveInitiationRejectedError("rejected")))):
            result = asyncio.run(logic.transfer(entry(), Path("unused.m2ts"), Job()))
            self.assertIs(result.stream_resource, resource)
            for quality in (False, None):
                resource.is_original_quality = quality
                result = asyncio.run(logic.transfer(entry(), Path("unused.m2ts"), Job()))
                self.assertIsNone(result.stream_resource)
            resource.is_original_quality = True
            resource.url = ""
            self.assertIsNone(asyncio.run(logic.transfer(entry(), Path("unused.m2ts"), Job())).stream_resource)

    def test_stream_save_rechecks_identity_and_writes_without_move(self):
        from pydtcpip.models import ProtocolInfo, Resource

        resource = Resource(url="http://server/stream", raw_xml="", attributes={},
                            protocol_info=ProtocolInfo(raw="", protocol="http-get", network="*",
                                                       content_type="application/x-dtcp1",
                                                       parameters={"DLNA.ORG_CI": "0"},
                                                       content_type_parameters={}))
        recording = MagicMock(spec=logic.Recording)
        recording.original_resource = resource
        server = SimpleNamespace(get_metadata=AsyncMock(return_value=recording))
        dlna = MagicMock()
        dlna.__aenter__ = AsyncMock(return_value=dlna)
        dlna.__aexit__ = AsyncMock(return_value=False)
        dlna.get_server = AsyncMock(return_value=server)
        dtcp = MagicMock()
        dtcp.__aenter__ = AsyncMock(return_value=dtcp)
        dtcp.__aexit__ = AsyncMock(return_value=False)

        async def receive(target, on_data, *, on_event):
            self.assertIs(target, resource)
            await on_data(b"recording")
            return 9

        dtcp.stream = AsyncMock(side_effect=receive)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "show-stream.m2ts"
            with (patch.object(logic, "DLNAClient", return_value=dlna),
                  patch.object(logic, "DTCPClient", return_value=dtcp),
                  patch.object(logic, "DeviceStore"),
                  patch.object(logic, "is_broadcast", return_value=False),
                  patch.object(logic, "describe", return_value=entry()),
                  patch.object(logic, "collect_move_metadata", new=AsyncMock(return_value=(None, None))),
                  patch.object(logic, "run_move", new=AsyncMock()) as move):
                self.assertEqual(asyncio.run(logic.save_via_stream(entry(), resource, output, Job())), 9)
                self.assertEqual(output.read_bytes(), b"recording")
                move.assert_not_awaited()
                with self.assertRaises(FileExistsError):
                    asyncio.run(logic.save_via_stream(entry(), resource, output, Job()))
                self.assertEqual(output.read_bytes(), b"recording")
                output.unlink()
                sidecar = output.with_suffix(".xml")
                sidecar.write_text("existing", encoding="utf-8")
                with self.assertRaises(FileExistsError):
                    asyncio.run(logic.save_via_stream(entry(), resource, output, Job()))
                self.assertEqual(sidecar.read_text(encoding="utf-8"), "existing")
                sidecar.unlink()
                output.with_name(".show-stream.m2ts.part").write_bytes(b"existing partial")
                with self.assertRaises(FileExistsError):
                    asyncio.run(logic.save_via_stream(entry(), resource, output, Job()))
                recording.original_resource = None
                with self.assertRaisesRegex(ValueError, "画質が変わりました"):
                    asyncio.run(logic.save_via_stream(entry(), resource, output, Job()))
                self.assertEqual(dtcp.stream.await_count, 1)

    def test_incomplete_stream_does_not_publish_partial_file(self):
        from pydtcpip.errors import DTCPError
        from pydtcpip.models import ProtocolInfo, Resource

        resource = Resource(url="http://server/stream", raw_xml="",
                            attributes={"{urn:schemas-dlna-org:metadata-1-0/}cleartextSize": "20"},
                            protocol_info=ProtocolInfo(raw="", protocol="http-get", network="*",
                                                       content_type="application/x-dtcp1",
                                                       parameters={"DLNA.ORG_CI": "0"},
                                                       content_type_parameters={}))

        async def receive(target, on_data, *, on_event):
            await on_data(b"partial")
            return 7

        client = SimpleNamespace(stream=AsyncMock(side_effect=receive))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "show.m2ts"
            with self.assertRaises(DTCPError):
                asyncio.run(logic.save_stream(client, resource, output, sidecar=None, on_event=lambda event: None))
            self.assertFalse(output.exists())
            self.assertFalse(output.with_name(".show.m2ts.part").exists())

    def test_existing_partial_file_blocks_move(self):
        recording = MagicMock(spec=logic.Recording)

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get_server(self, url):
                return SimpleNamespace(get_metadata=AsyncMock(return_value=recording))

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "show.m2ts"
            output.with_name(".show.m2ts.part").touch()
            recording.original_move_resource = object()
            with (patch.object(logic, "DLNAClient", FakeClient),
                  patch.object(logic, "is_broadcast", return_value=False),
                  patch.object(logic, "is_protected", return_value=False),
                  patch.object(logic, "describe", return_value=entry()),
                  patch.object(logic, "DeviceStore") as store):
                with self.assertRaises(FileExistsError):
                    asyncio.run(logic.transfer(entry(), output, Job()))
                store.assert_not_called()

    def test_real_copy_count_interpretation(self):
        from pydtcpip import ProtectionValue
        resource = SimpleNamespace(quality_label="DR", url="http://server/video")
        item = SimpleNamespace(
            id="id/1", title="News", date=None, duration=None, original_move_resource=resource,
            channel_name=None, write_status=None, copy_count_for=lambda r: ProtectionValue[int](
                status="omitted", source="metadata"),
        )
        self.assertEqual(logic.describe("http://server", item).count, "不明")
        item.copy_count_for = lambda r: ProtectionValue[int](status="known", value=0, source="metadata")
        self.assertEqual(logic.describe("http://server", item).count, "0")

    def test_columns_and_chronological_values(self):
        first = logic.Entry("http://server", "1", "A", "2026-01-01T10:00:00+09:00",
                            "", "不明", "", False, "", "NHK")
        second = logic.Entry("http://server", "2", "B", "2026-01-01T02:00:00+00:00",
                             "", "不明", "", False, "", "BS")
        unknown = logic.Entry("http://server", "3", "C", "unknown", "", "不明", "", False, "")
        paths.set_entries([first, second, unknown])
        rows = [SimpleNamespace(path=child) for child in paths.RecordingPath("dtcprec://").iterdir()]
        self.assertEqual(layout.channel("dtcprec://", rows), ["NHK", "BS", None])
        starts = layout.start("dtcprec://", rows)
        self.assertLess(starts[0], starts[1])
        self.assertIsNone(starts[2])
        self.assertEqual(layout.format_start(None, rows[2]), "不明")
        self.assertEqual(len(layout.format_start(starts[0], rows[0])), 16)
        self.assertTrue(layout.in_recordings("dtcprec://"))
        self.assertFalse(layout.in_recordings("C:\\recordings"))

    def test_recording_duration_replaces_file_size_attribute(self):
        first = logic.Entry("http://server", "1", "A", "today", "1:02:03.5",
                            "", "", False, "")
        second = logic.Entry("http://server", "2", "B", "today", "30:00", "", "", False, "")
        unknown = logic.Entry("http://server", "3", "C", "today", "?", "", "", False, "")
        paths.set_entries([first, second, unknown])
        rows = [SimpleNamespace(path=child) for child in paths.RecordingPath("dtcprec://").iterdir()]
        durations = layout.duration("dtcprec://", rows)
        self.assertEqual(durations[:2], [3723.5, 1800.0])
        self.assertIsNone(durations[2])

    def test_date_only_does_not_invent_start_time(self):
        date_only = logic.Entry("http://server", "1", "A", "2026-01-01", "", "不明", "", False, "")
        paths.set_entries([date_only])
        row = SimpleNamespace(path=next(paths.RecordingPath("dtcprec://").iterdir()))
        value = layout.start("dtcprec://", [row])[0]
        self.assertEqual(layout.format_start(value, row), "2026-01-01")

    def test_deduplicates_only_supported_recording_identity(self):
        from pydtcpip import ProtectionValue

        def recording(object_id, resource_url, *, reference=None, date="2026-01-01T10:00:00+09:00"):
            return SimpleNamespace(
                id=object_id, reference_id=reference, title="News", date=date, duration="30:00",
                channel_name="NHK", write_status=None, upnp_class="object.item.videoItem",
                original_move_resource=SimpleNamespace(url=resource_url, quality_label="DR"),
                copy_count_for=lambda resource: ProtectionValue[int](status="omitted", source="metadata"),
            )

        items = [
            recording("a", "http://host/a"),
            recording("alias", "http://host/other", reference="a"),
            recording("b", "http://host/a"),
            recording("c", "http://host/c"),
            recording("d", "http://host/c", date=None),
            recording("e", "http://host/c", date=None),
        ]

        class FakeClient:
            def __init__(self, *, timeout):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get_server(self, url):
                async def browse(container_id, *, start, count):
                    return SimpleNamespace(objects=items, number_returned=len(items), total_matches=len(items))
                return SimpleNamespace(profile=SimpleNamespace(resolve_recording_roots=lambda: ("0",)),
                                       browse=browse)

        with patch.object(logic, "DLNAClient", FakeClient), patch.object(logic, "is_broadcast", return_value=False):
            found = asyncio.run(logic.recordings("http://server"))
        self.assertEqual([item.object_id for item in found], ["a", "c", "d", "e"])

    def test_folder_fetches_only_direct_children_and_paginates(self):
        from pydtcpip import ProtectionValue

        child = logic.Container(id="child", parent_id="0", title="Series", upnp_class="object.container",
                                child_count=None, raw_xml="")
        recording = SimpleNamespace(
            id="recording", reference_id=None, upnp_class="object.item.videoItem", title="News",
            date="today", duration="30:00", channel_name="NHK", write_status=None,
            original_move_resource=SimpleNamespace(url="http://server/video", quality_label="DR"),
            copy_count_for=lambda resource: ProtectionValue[int](status="omitted", source="metadata"),
        )
        alias = SimpleNamespace(**(vars(recording) | {"id": "alias", "reference_id": "recording"}))
        audio = SimpleNamespace(id="audio", upnp_class="object.item.audioItem")
        objects = [child, recording, alias, audio]
        requests = []

        async def browse(object_id, *, start, count):
            requests.append((object_id, start))
            page = objects[start:start + 2]
            return SimpleNamespace(objects=page, number_returned=len(page), total_matches=len(objects))

        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.get_server = AsyncMock(return_value=SimpleNamespace(browse=browse))
        with (patch.object(logic, "DLNAClient", return_value=client),
              patch.object(logic, "is_broadcast", return_value=False)):
            folders, found = asyncio.run(logic.folder("http://server", "0"))
        self.assertEqual(folders, [logic.Folder("http://server", "child", "Series")])
        self.assertEqual([item.object_id for item in found], ["recording"])
        self.assertEqual(requests, [("0", 0), ("0", 2)])

    def test_listing_retries_timeout_without_returning_partial_results(self):
        attempts = []
        closed = []
        item = SimpleNamespace(id="1", reference_id=None, original_move_resource=None,
                               upnp_class="object.item.videoItem")

        class FakeClient:
            def __init__(self, *, timeout):
                self.timeout = timeout
                attempts.append(timeout)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                closed.append(self.timeout)

            async def get_server(self, url):
                async def browse(container_id, *, start, count):
                    if self.timeout == attempts[0] and start:
                        try:
                            try:
                                raise TimeoutError()
                            except TimeoutError as error:
                                raise logic.DLNAError("Browse request failed ().") from error
                        except logic.DLNAError as error:
                            raise error from error
                    return SimpleNamespace(objects=[item], number_returned=1,
                                           total_matches=2 if self.timeout == attempts[0] else 1)
                return SimpleNamespace(profile=SimpleNamespace(resolve_recording_roots=lambda: ("0",)),
                                       browse=browse)

        with (patch.object(logic, "DLNAClient", FakeClient),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "describe", side_effect=[entry(title="partial"), entry(title="complete")])):
            found = asyncio.run(logic.recordings("http://server"))
        self.assertEqual([item.title for item in found], ["complete"])
        self.assertEqual(len(attempts), 2)
        self.assertGreater(attempts[1], attempts[0])
        self.assertEqual(closed, attempts)

    def test_listing_surfaces_retry_timeout_and_does_not_retry_other_errors(self):
        async def fail(url, timeout):
            try:
                raise TimeoutError()
            except TimeoutError as error:
                raise logic.DLNAError("Browse request failed ().") from error

        with patch.object(logic, "_recordings", side_effect=fail) as load:
            with self.assertRaisesRegex(TimeoutError, "一覧取得がタイムアウト"):
                asyncio.run(logic.recordings("http://server"))
            self.assertEqual(load.call_count, 2)

        failure = logic.DLNAError("Browse request failed (HTTP 500).")
        with patch.object(logic, "_recordings", side_effect=failure) as load:
            with self.assertRaises(logic.DLNAError) as caught:
                asyncio.run(logic.recordings("http://server"))
            self.assertIs(caught.exception, failure)
            self.assertEqual(load.call_count, 1)

    def test_incomplete_response_retries_page_and_reduces_size(self):
        requests = []
        items = [SimpleNamespace(id=str(i), reference_id=None, upnp_class="object.item.videoItem",
                                 original_move_resource=None)
                 for i in range(3)]

        async def browse(container_id, *, start, count):
            requests.append((start, count))
            if start == 1 and count > 50:
                try:
                    try:
                        raise logic.ClientPayloadError("incomplete")
                    except logic.ClientPayloadError as error:
                        raise logic.DLNAError("Browse request failed") from error
                except logic.DLNAError as error:
                    raise error from error
            return SimpleNamespace(objects=[items[start]], number_returned=1, total_matches=3)

        server = SimpleNamespace(profile=SimpleNamespace(resolve_recording_roots=lambda: ("0",)),
                                 browse=browse)
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.get_server = AsyncMock(return_value=server)
        with (patch.object(logic, "DLNAClient", return_value=client),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "describe", side_effect=lambda url, item: item)):
            found = asyncio.run(logic.recordings("http://server"))
        self.assertEqual([item.id for item in found], ["0", "1", "2"])
        self.assertEqual(requests, [(0, 100), (1, 100), (1, 100), (1, 50), (2, 50)])

    def test_incomplete_response_never_returns_partial_listing(self):
        item = SimpleNamespace(id="1", reference_id=None, original_move_resource=None,
                               upnp_class="object.item.videoItem")
        requests = []

        async def browse(container_id, *, start, count):
            requests.append((start, count))
            if not start:
                return SimpleNamespace(objects=[item], number_returned=1, total_matches=2)
            try:
                raise logic.ClientPayloadError("incomplete")
            except logic.ClientPayloadError as error:
                raise logic.DLNAError("Browse request failed") from error

        server = SimpleNamespace(profile=SimpleNamespace(resolve_recording_roots=lambda: ("0",)),
                                 browse=browse)
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.get_server = AsyncMock(return_value=server)
        with (patch.object(logic, "DLNAClient", return_value=client),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "describe", return_value=entry())):
            with self.assertRaisesRegex(logic.DLNAError, "完全に受信できませんでした"):
                asyncio.run(logic.recordings("http://server"))
        self.assertEqual([start for start, _ in requests], [0, 1, 1, 1, 1, 1, 1])
        client.__aexit__.assert_awaited_once()

    def test_listing_preserves_folder_and_reference_deduplication(self):
        folder = logic.Container(id="folder", parent_id="0", title="", upnp_class="object.container",
                                 child_count=None, raw_xml="")
        first = SimpleNamespace(id="1", reference_id=None, upnp_class="object.item.videoItem",
                                original_move_resource=None)
        alias = SimpleNamespace(id="alias", reference_id="1", upnp_class="object.item.videoItem",
                                original_move_resource=None)
        audio = SimpleNamespace(id="audio", reference_id=None, upnp_class="object.item.audioItem")
        pages = {"0": [folder, first], "folder": [folder, alias, audio]}
        calls = []

        async def browse(container_id, *, start, count):
            calls.append((container_id, start))
            objects = pages[container_id][start:start + 1]
            return SimpleNamespace(objects=objects, number_returned=len(objects),
                                   total_matches=len(pages[container_id]))

        server = SimpleNamespace(profile=SimpleNamespace(resolve_recording_roots=lambda: ("0", "folder")),
                                 browse=browse)
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.get_server = AsyncMock(return_value=server)
        with (patch.object(logic, "DLNAClient", return_value=client),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "describe", side_effect=lambda url, item: item)):
            found = asyncio.run(logic.recordings("http://server"))
        self.assertEqual([item.id for item in found], ["1"])
        self.assertEqual(calls, [("0", 0), ("0", 1), ("folder", 0), ("folder", 1), ("folder", 2)])

    def test_real_truncated_http_payload_is_retried(self):
        import aiohttp
        from pydtcpip.dlna.soap import call_action

        async def exercise():
            requests = 0
            body = (b'<?xml version="1.0"?><s:Envelope '
                    b'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                    b'<u:BrowseResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
                    b'</u:BrowseResponse></s:Body></s:Envelope>')

            async def handle(reader, writer):
                nonlocal requests
                headers = await reader.readuntil(b"\r\n\r\n")
                for line in headers.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        await reader.readexactly(int(line.split(b":", 1)[1].strip()))
                requests += 1
                if requests == 1:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\nshort")
                else:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode()
                                 + b"\r\nConnection: close\r\n\r\n" + body)
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            listener = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = listener.sockets[0].getsockname()[1]
            try:
                async with aiohttp.ClientSession() as session:
                    async def browse(container_id, *, start, count):
                        try:
                            await call_action(session, f"http://127.0.0.1:{port}/",
                                              "urn:schemas-upnp-org:service:ContentDirectory:1",
                                              "Browse", {}, timeout=2)
                        except logic.DLNAError as error:
                            raise error from error
                        return SimpleNamespace(objects=[], number_returned=0, total_matches=0)

                    server = SimpleNamespace(browse=browse)
                    client = MagicMock()
                    client.__aenter__ = AsyncMock(return_value=client)
                    client.__aexit__ = AsyncMock(return_value=None)
                    client.get_server = AsyncMock(return_value=server)
                    with patch.object(logic, "DLNAClient", return_value=client):
                        found = await logic.folder("http://server", "0")
                    self.assertEqual(found, ([], []))
                    self.assertEqual(requests, 2)
            finally:
                listener.close()
                await listener.wait_closed()

        asyncio.run(exercise())

    def test_discovery_deduplicates_by_device_identity_not_name(self):
        descriptions = [
            ("one", "http://a", "uuid:1"), ("one alias", "http://b", "uuid:1"),
            ("one", "http://c", "uuid:2"), ("unknown", "http://d", ""),
            ("unknown", "http://d", ""),
        ]

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def discover(self):
                return [SimpleNamespace(description=SimpleNamespace(
                    friendly_name=name, location=url, udn=udn)) for name, url, udn in descriptions]

        with patch.object(logic, "DLNAClient", FakeClient):
            found = asyncio.run(logic.discover())
        self.assertEqual(found, [("one", "http://a"), ("one", "http://c"), ("unknown", "http://d")])

    def test_stream_relays_decrypted_chunks_to_mpv_without_move(self):
        payload = b"\x47" * 192

        async def read_stream(url):
            parsed = urlsplit(url)
            reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
            writer.write(f"GET {parsed.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
            await writer.drain()
            headers = await reader.readuntil(b"\r\n\r\n")
            self.assertIn(b"Content-Type: video/mp2t", headers)
            body = bytearray()
            while True:
                size = int((await reader.readline()).strip(), 16)
                if size == 0:
                    await reader.readline()
                    break
                body.extend(await reader.readexactly(size))
                self.assertEqual(await reader.readline(), b"\r\n")
            writer.close()
            await writer.wait_closed()
            return bytes(body)

        async def exercise():
            player_task = None

            class FakeClient:
                def __init__(self):
                    self.streamed = None

                async def stream(self, resource, on_data):
                    self.streamed = resource
                    await on_data(payload[:96])
                    await on_data(payload[96:])
                    return len(payload)

            client = FakeClient()
            resource = SimpleNamespace(cleartext_size=len(payload))
            with patch.object(logic.shutil, "which", return_value="mpv.exe"):
                target = logic.prepare_stream()
                self.assertTrue(target.url.startswith("http://127.0.0.1:"))
                player_task = asyncio.create_task(read_stream(target.url))
                written = await logic.stream_to_mpv(client, resource, Job(), target.listener, target.token)
                playback = await player_task
            return written, playback, client.streamed, resource

        written, playback, streamed, resource = asyncio.run(exercise())
        self.assertEqual(written, len(payload))
        self.assertEqual(playback, payload)
        self.assertIs(streamed, resource)

    def test_player_write_reset_is_distinct_from_recorder_reset(self):
        async def exercise(recorder_error):
            async def read_until_disconnect(size):
                await asyncio.Event().wait()

            reader = MagicMock()
            reader.readline = AsyncMock(side_effect=[b"GET /token HTTP/1.1\r\n", b"\r\n"])
            reader.read = AsyncMock(side_effect=read_until_disconnect)
            writer = MagicMock()
            reset = ConnectionResetError(64, "connection reset")
            writer.drain = AsyncMock(side_effect=[None, reset])
            writer.wait_closed = AsyncMock(side_effect=reset)
            server = MagicMock()
            server.wait_closed = AsyncMock()

            async def start_server(accept, *, sock):
                accept(reader, writer)
                return server

            class FakeClient:
                async def stream(self, resource, on_data):
                    if recorder_error:
                        raise ConnectionResetError("recorder disconnected")
                    await on_data(b"video")

            with patch.object(logic.asyncio, "start_server", side_effect=start_server):
                try:
                    return await logic.stream_to_mpv(
                        FakeClient(), SimpleNamespace(cleartext_size=0), Job(), MagicMock(), "token")
                finally:
                    writer.close.assert_called_once()
                    writer.wait_closed.assert_awaited_once()
                    server.close.assert_called_once()
                    server.wait_closed.assert_awaited_once()

        self.assertIsNone(asyncio.run(exercise(False)))
        with self.assertRaisesRegex(ConnectionResetError, "recorder disconnected"):
            asyncio.run(exercise(True))

    def test_player_disconnect_cancels_waiting_recorder_stream(self):
        async def exercise():
            started = asyncio.Event()
            cancelled = asyncio.Event()

            class FakeClient:
                async def stream(self, resource, on_data):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()

            with patch.object(logic.shutil, "which", return_value="mpv.exe"):
                target = logic.prepare_stream()
            task = asyncio.create_task(logic.stream_to_mpv(
                FakeClient(), SimpleNamespace(cleartext_size=0), Job(), target.listener, target.token))
            parsed = urlsplit(target.url)
            reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
            writer.write(f"GET {parsed.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.wait_for(started.wait(), 2)
            writer.close()
            await writer.wait_closed()
            self.assertIsNone(await asyncio.wait_for(task, 2))
            self.assertTrue(cancelled.is_set())
            self.assertEqual(target.listener.fileno(), -1)

        asyncio.run(exercise())

    def test_task_cancel_closes_waiting_recorder_and_player(self):
        async def exercise():
            started = asyncio.Event()
            cancelled = asyncio.Event()

            class CancelJob(Job):
                def checkpoint(self):
                    if started.is_set():
                        raise RuntimeError("task cancelled")

            class FakeClient:
                async def stream(self, resource, on_data):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()

            with patch.object(logic.shutil, "which", return_value="mpv.exe"):
                target = logic.prepare_stream()
            task = asyncio.create_task(logic.stream_to_mpv(
                FakeClient(), SimpleNamespace(cleartext_size=0), CancelJob(), target.listener, target.token))
            parsed = urlsplit(target.url)
            reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
            writer.write(f"GET {parsed.path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            with self.assertRaisesRegex(RuntimeError, "task cancelled"):
                await asyncio.wait_for(task, 2)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
            self.assertEqual(target.listener.fileno(), -1)
            writer.close()
            await writer.wait_closed()

        asyncio.run(exercise())

    def test_player_disconnect_message_does_not_claim_completion(self):
        listener = MagicMock()
        target = logic.StreamTarget("mpv.exe", "http://127.0.0.1:1234/token", listener, "token")
        ctx = FakeContext(tempfile.gettempdir())
        with patch.object(logic, "prepare_stream", return_value=target):
            actions.stream(ctx)
        ctx.finish(None)
        self.assertIn("接続が終了", ctx.messages[-1])

    def test_missing_mpv_fails_before_network_stream(self):
        with patch.object(logic.shutil, "which", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, "mpv"):
                logic.prepare_stream()

    def test_stream_action_does_not_intercept_other_pane_or_files(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = FakeContext(directory)
            ctx.pane.focused = SimpleNamespace(path=Path(directory) / "movie.mkv")
            actions.stream(ctx)
            self.assertEqual(ctx.tasks, [])
            self.assertEqual(ctx.programs, [])
            self.assertIn("録画一覧", ctx.messages[0])

    def test_stream_action_uses_xefm_program_runner(self):
        listener = MagicMock()
        target = logic.StreamTarget("mpv.exe", "http://127.0.0.1:1234/token", listener, "token")
        ctx = FakeContext(tempfile.gettempdir())
        with patch.object(logic, "prepare_stream", return_value=target):
            actions.stream(ctx)
        self.assertEqual(ctx.programs, [(
            ["mpv.exe", "--no-terminal", "--cache=yes", "--cache-on-disk=no",
             "--demuxer-max-bytes=512MiB", "--demuxer-max-back-bytes=1GiB", "--", target.url],
            {"terminal": False},
        )])
        self.assertEqual(len(ctx.tasks), 1)

    def test_stream_action_passes_target_to_recording_stream(self):
        listener = MagicMock()
        target = logic.StreamTarget("mpv.exe", "http://127.0.0.1:1234/token", listener, "token")
        ctx = FakeContext(tempfile.gettempdir())
        job = Job()
        recording = MagicMock(spec=logic.Recording)
        resource = object()
        recording.original_resource = resource
        server = SimpleNamespace(get_metadata=AsyncMock(return_value=recording))
        dlna = MagicMock()
        dlna.__aenter__ = AsyncMock(return_value=dlna)
        dlna.__aexit__ = AsyncMock(return_value=None)
        dlna.get_server = AsyncMock(return_value=server)
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        store = MagicMock()

        with (patch.object(logic, "prepare_stream", return_value=target),
              patch.object(logic, "DLNAClient", return_value=dlna),
              patch.object(logic, "DeviceStore", return_value=store),
              patch.object(logic, "DTCPClient", return_value=client),
              patch.object(logic, "is_broadcast", return_value=False),
              patch.object(logic, "stream_to_mpv", new=AsyncMock(return_value=192)) as relay):
            actions.stream(ctx)
            work, _ = ctx.tasks[0]
            self.assertEqual(work(job), 192)

        dlna.get_server.assert_awaited_once_with(entry().server)
        server.get_metadata.assert_awaited_once_with(entry().object_id)
        relay.assert_awaited_once_with(client, resource, job, listener, "token")
        listener.close.assert_called_once()

    def test_stream_action_closes_listener_when_task_fails(self):
        listener = MagicMock()
        target = logic.StreamTarget("mpv.exe", "http://127.0.0.1:1234/token", listener, "token")
        ctx = FakeContext(tempfile.gettempdir())
        job = MagicMock()
        job.checkpoint.side_effect = RuntimeError("cancelled")
        with patch.object(logic, "prepare_stream", return_value=target):
            actions.stream(ctx)
            work, _ = ctx.tasks[0]
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                work(job)
        listener.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
