"""XeFM actions for discovery, browsing and safe Move confirmation."""
from pathlib import Path

from dtcp_recordings import logic, paths


def _failure(ctx, outcome):
    if outcome.status == "cancelled":
        ctx.message("処理をキャンセルしました。")
    else:
        ctx.message(f"処理に失敗しました: {outcome.error}")


def browse(ctx):
    """録画機器を検索し、ペインからフォルダをたどります。"""
    pane = ctx.pane

    def work(job):
        job.checkpoint()
        return logic.run(logic.discover())

    def done(ctx, outcome):
        if not outcome.ok:
            _failure(ctx, outcome)
            return
        servers = outcome.value
        if not servers:
            ctx.message("録画機器が見つかりません。dtcp.open-server で URL を指定できます。")
            return

        paths.set_servers(servers)
        if str(pane.path) == "dtcprec://":
            pane.refresh()
        else:
            pane.cd("dtcprec://")
        ctx.message(f"録画機器 {len(servers)} 台。機器を開いてフォルダをたどってください。")

    ctx.run_task("録画機器を検索", work, on_done=done, read_only=True)


def open_server(ctx):
    """録画機器のデバイス記述 URL を指定してフォルダを開きます。"""
    pane = ctx.pane

    def accepted(url):
        if not url.startswith(("http://", "https://")):
            ctx.message("http:// または https:// のデバイス記述 URL を指定してください。")
            return
        pane.cd(paths.add_server(url))

    ctx.input("デバイス記述 URL", title="録画機器", on_accept=accepted)


def refresh(ctx):
    """現在の録画機器フォルダを再取得します。"""
    pane = ctx.pane
    if str(pane.path) == "dtcprec://":
        browse(ctx)
    elif paths.invalidate(pane.path):
        pane.refresh()
    else:
        ctx.message("録画機器のフォルダを開いてください。")


def move(ctx):
    """カーソルの録画を確認後、反対側のローカルフォルダへ Move します。"""
    focused = ctx.pane.focused
    entry = paths.entry_for_path(focused.path) if focused else None
    if entry is None:
        ctx.message("録画一覧の録画を選択してください。")
        return
    directory = str(ctx.other.path)
    if "://" in directory or not Path(directory).is_dir():
        ctx.message("反対側のペインでローカルの保存先フォルダを開いてください。")
        return
    directory = Path(directory)

    def work(job):
        job.checkpoint()
        return logic.run(logic.inspect(entry.server, entry.object_id, directory))

    def checked(ctx, outcome):
        if not outcome.ok:
            _failure(ctx, outcome)
            return
        current, output = outcome.value
        prompt = (
            f"番組: {current.title}\n日時: {current.date}\n"
            f"コピー残数（最後の Move を除く）: {current.count}\n"
            f"画質: {current.quality}\n保存先: {output}\n\n"
            "Move はコピー回数を消費します。残数 0 またはコピー禁止なら元録画が削除されます。"
            "残数不明の場合も削除される可能性があります。実行しますか？"
        )

        def confirmed(yes):
            if not yes:
                ctx.message("Move を実行しませんでした。")
                return

            def moving(job):
                job.checkpoint()
                return logic.run(logic.transfer(current, output, job))

            def moved(ctx, result):
                if result.ok:
                    if isinstance(result.value, logic.MoveRejected):
                        rejected = result.value
                        ctx.message(f"録画機器が PC 主導の Move 開始を拒否しました: {rejected.reason}")
                        if rejected.stream_resource is None:
                            ctx.message("元画質のストリーミング保存を選択できません。機器側からの送り出しに対応する場合があります。")
                            return
                        stream_output = output.with_name(f"{output.stem}-stream{output.suffix}")

                        def save_confirmed(yes):
                            if not yes:
                                ctx.message("ストリーミング保存を実行しませんでした。")
                                return

                            def saving(job):
                                job.checkpoint()
                                return logic.run(logic.save_via_stream(
                                    current, rejected.stream_resource, stream_output, job))

                            def saved(ctx, saved_result):
                                if saved_result.ok:
                                    ctx.message(f"ストリーミング保存完了: {stream_output}")
                                    ctx.other.refresh()
                                else:
                                    _failure(ctx, saved_result)

                            ctx.run_task("録画をストリーミング保存", saving, on_done=saved)

                        ctx.confirm(
                            f"Move 開始が拒否されました。元画質のストリーミングで保存しますか？\n"
                            f"番組: {current.title}\n保存先: {stream_output}\n\n"
                            "Move ではありません。元録画とコピー残数は変更されません。"
                            "既存ファイルは上書きしません。",
                            title="ストリーミング保存の確認", on_result=save_confirmed,
                        )
                    else:
                        ctx.message(f"Move 完了: {output}")
                        ctx.other.refresh()
                else:
                    _failure(ctx, result)
                    ctx.message("元録画の残数と保存先を確認してください。再開情報がある場合は pydtcpip resume を使用してください。")

            ctx.run_task("録画を Move", moving, on_done=moved)

        ctx.confirm(prompt, title="録画 Move の確認", on_result=confirmed)

    ctx.run_task("録画情報を確認", work, on_done=checked, read_only=True)


def stream(ctx):
    """カーソルの録画を mpv でストリーミング再生します。元録画は変更しません。"""
    focused = ctx.pane.focused
    entry = paths.entry_for_path(focused.path) if focused else None
    if entry is None:
        ctx.message("録画一覧の録画を選択してください。")
        return

    target = logic.prepare_stream()
    try:
        ctx.run_program(
            [target.executable, "--no-terminal", "--cache=yes", "--cache-on-disk=no",
             "--demuxer-max-bytes=512MiB", "--demuxer-max-back-bytes=1GiB", "--", target.url],
            terminal=False,
        )
    except BaseException:
        target.listener.close()
        raise

    def work(job):
        try:
            job.checkpoint()
            return logic.run(logic.stream_recording(entry.server, entry.object_id, job, target.listener, target.token))
        finally:
            target.listener.close()

    def done(ctx, outcome):
        if outcome.status == "cancelled":
            ctx.message("ストリーミングをキャンセルしました。")
        elif outcome.ok and outcome.value is None:
            ctx.message("mpv との接続が終了したため、ストリーミングを停止しました。")
        elif outcome.ok:
            ctx.message(f"ストリーミング終了: {entry.title}（{outcome.value:,} bytes、元録画は変更されません）")
        else:
            ctx.message(f"ストリーミングに失敗しました: {outcome.error}")

    try:
        ctx.run_task("録画を mpv でストリーミング再生", work, on_done=done)
    except BaseException:
        target.listener.close()
        raise
