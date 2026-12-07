"""Public two-year FX -> plugin/proxy/render -> runner/worker/Discord file.

Run with Oracle's existing Discord Python; --source selects reviewed source.
Public provider HTTP, host rendering, plugin handlers and wire boundaries are
real. A deterministic tool caller replaces inference; native model tool choice
has a separate operator canary. Only channel.send replaces Discord delivery.
No original messages, response bodies, datasets or images are saved to disk.
"""
import argparse
import asyncio
import base64
import calendar
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import http.client
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import math
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import discord
from PIL import Image

STAGE = 'initialization'


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def run(args):
    global STAGE
    helpers = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(helpers))
    for name in ('model_profiles', 'image_profiles', 'generated_image', 'statistical_sources', 'chart_tools', 'data_chart',
                 'capabilities', 'image_tasks', 'generated_video', 'voice_stt', 'attach_image',
                 'attach_video', 'video_analysis', 'x_post', 'naver_stock', 'naver_market', 'web_broker'):
        importlib.import_module(name)
    import chart_tools as tools
    import data_chart
    import generated_image
    relay = load('data_chart_relay', helpers / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    worker = load('data_chart_worker', helpers / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    runner = load('data_chart_runner', helpers / 'discord-turn.py' if args.source else '/srv/yaniko-bot/artifacts/discord-turn.py')
    proxy = load('data_chart_proxy', helpers / 'model-proxy.py' if args.source else '/usr/local/libexec/yaniko-bot-model-proxy')
    plugin = load('data_chart_plugin', args.source / 'config/yaniko/bundled-plugins/data-chart/__init__.py'
                  if args.source else '/etc/yaniko-bot/bundled-plugins/data-chart/__init__.py')
    registered = {}
    plugin.register(NS(register_tool=lambda **entry: registered.setdefault(entry['name'], entry)))
    require(set(registered) == {'get_market_history', 'get_statistics', 'render_chart', 'render_pele', 'render_table', 'geocode_place', 'get_route', 'render_map'}, 'native_plugin_registration')

    def invoke(name, payload):
        result = json.loads(registered[name]['handler'](payload))
        require(isinstance(result, dict) and type(result.get('ok')) is bool, 'plugin_json_result')
        return result

    end = datetime.now(data_chart.KST).date()
    start = date(end.year - 2, end.month, min(end.day, calendar.monthrange(end.year - 2, end.month)[1]))
    request = {'symbol': 'USDKRW', 'start_date': start.isoformat(), 'end_date': end.isoformat()}
    observed_history, observed_render, files, sent = [], [], [], []
    gate = {'enabled': False, 'entered': threading.Event(), 'release': threading.Event()}
    original_history, original_render = data_chart.history, data_chart.render

    def history(payload):
        result = original_history(payload)
        observed_history.append(result)
        return result

    def render(payload):
        if gate['enabled']:
            gate['entered'].set()
            require(gate['release'].wait(10), 'cancellation_fixture_deadline')
        result = original_render(payload)
        observed_render.append((payload, result))
        return result

    scratch = Path(tempfile.mkdtemp(prefix='hermes-data-chart-e2e-'))
    model_socket = str(scratch / 'model.sock')
    worker_socket = str(scratch / 'worker.sock')
    model = proxy.Server(model_socket, proxy.Handler)
    model.slots = threading.BoundedSemaphore(2)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    with patch.dict(os.environ, {'STATE_DIRECTORY': str(scratch)}):
        server = worker.Server(worker_socket, worker.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    relay.WORKER_SOCKET = worker_socket
    base_connection = http.client.HTTPConnection

    class LocalBroker(base_connection):
        def __init__(self, host, port=None, **kwargs):
            require(host == '127.0.0.1' and port == 18080, 'fixed_broker_destination')
            super().__init__('localhost', **kwargs)

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(model_socket)

    broker_http = NS(client=NS(HTTPConnection=LocalBroker, HTTPException=http.client.HTTPException))
    summary, metadata, final_chart = {}, {}, {}

    def public_tool_turn(_query, _images, cancel, **_kwargs):
        require(not cancel.is_set(), 'worker_cancelled_before_tool_execution')
        tools.begin_turn()
        generated_image.begin_turn()
        try:
            summary.update(invoke('get_market_history', request))
            require(summary.get('ok') is True and 'points' not in summary, 'history_summary_without_raw_dataset')
            require(isinstance(summary.get('dataset_id'), str), 'turn_local_dataset_required')
            metadata.update(invoke('render_chart', {
                'dataset_id': summary['dataset_id'], 'title': 'USD/KRW 최근 2년',
                'chart_type': 'line', 'x_label': '날짜', 'y_label': 'ignored fixture unit',
                'source_label': 'ignored fixture source',
            }))
            require(metadata.get('ok') is True and 'image' not in metadata, 'model_receives_metadata_only')
            output = io.BytesIO()
            turn = runner.TurnResult(output, 1, time.monotonic())
            turn.tool_calls_started = turn.tool_calls_completed = 2
            turn.finish({'final_response': '확인한 원자료의 날짜·단위·출처로 차트를 그렸습니다.'}, 0)
            frames = [worker.decode_event(raw, 1) for raw in output.getvalue().splitlines()]
            require([frame['type'] for frame in frames] == ['metrics', 'final'], 'runner_worker_frame_order')
            result = frames[-1]
            require(result.get('generated_chart') and 'generated_image' not in result, 'chart_wire_artifact_kind')
            final_chart.update(result['generated_chart'])
            result = {key: value for key, value in result.items() if key != 'type'}
            relay.validate_answer(result)
            return result
        finally:
            generated_image.end_turn()
            tools.end_turn()

    server.run_turn = public_tool_turn
    guild, channel_id, user, bot = (10000000000000000 + n for n in range(1, 5))
    channel = NS(id=channel_id, guild=NS(id=guild, me=None), permissions_for=lambda _: NS(attach_files=True))
    message = NS(id=1, content=f'<@{bot}> 최근 2년 USDKRW 차트를 그려줘.',
                 attachments=[], reference=None, channel=channel, guild=channel.guild,
                 author=NS(id=user, bot=False, display_name='synthetic operator'), webhook_id=None,
                 mentions=[NS(id=bot)], created_at=datetime.now(timezone.utc) + timedelta(seconds=2))
    message.to_reference = lambda **_: discord.MessageReference(message_id=message.id, channel_id=channel_id, guild_id=guild)

    async def network_send(text, **kwargs):
        attachment = kwargs.get('file')
        require(isinstance(attachment, discord.File) and attachment.filename == 'chart.png', 'pinned_discord_file')
        require(kwargs.get('allowed_mentions').everyone is False, 'discord_mentions_disabled')
        raw = attachment.fp.read()
        require(raw.startswith(b'\x89PNG\r\n\x1a\n'), 'discord_png_bytes')
        with Image.open(io.BytesIO(raw)) as image:
            require(image.format == 'PNG' and image.size == (1200, 640), 'rendered_image_dimensions')
            require(image.convert('RGB').getextrema() != ((255, 255),) * 3, 'nonempty_chart_pixels')
        files.append(attachment)
        sent.append(raw)
        return NS(id=100 + len(sent), channel=channel)

    channel.send = AsyncMock(side_effect=network_send)

    async def delivery(target, text, **kwargs):
        require(target is channel and set(kwargs) <= {'chart', 'failed'}, 'chart_delivery_projection')
        return await relay.send_chart(target, text, kwargs['chart'], reply_source=message)

    settings = relay.Settings('synthetic-token-' * 5, user, channel_id, guild)
    app = relay.Relay(settings)
    app.ready = True
    try:
        with patch.object(tools, 'http', broker_http), patch.object(data_chart, 'history', history), \
                patch.object(data_chart, 'render', render), redirect_stdout(io.StringIO()):
            STAGE = 'public_history_to_discord_file'
            await asyncio.wait_for(app.handle(message, bot, delivery), 90)
            require(app.completed == 1 and channel.send.await_count == 1 and len(sent) == 1,
                    'single_completed_chart_delivery')
            require(files[0].fp.closed, 'discord_file_closed_after_success')
            require(len(observed_history) == 1 and observed_history[0].get('ok') is True, 'one_real_public_history_fetch')
            source = observed_history[0]
            points = source['points']
            days = [date.fromisoformat(point['date']) for point in points]
            require(source['count'] == len(points) == summary['count'] == metadata['count']
                    and 400 <= len(points) <= 800, 'complete_two_year_observation_count')
            require(days == sorted(set(days)) and days[0].isoformat() == source['first_date']
                    and days[-1].isoformat() == source['last_date'], 'sorted_unique_dated_observations')
            require(start <= days[0] <= start + timedelta(days=14)
                    and end - timedelta(days=14) <= days[-1] <= end, 'requested_period_coverage')
            require(source['requested_start'] == request['start_date']
                    and source['requested_end'] == request['end_date'], 'requested_dates_preserved')
            require(all(type(point['value']) in (int, float) and math.isfinite(point['value'])
                        and point['value'] > 0 for point in points), 'finite_public_fx_values')
            url = urlsplit(source['source_url'])
            require(url.scheme == 'https' and url.hostname.endswith('.naver.com'), 'public_provider_provenance')
            payload, rendered = observed_render[0]
            require(payload['points'] == [{'x': point['date'], 'y': point['value']} for point in points],
                    'all_original_values_reach_renderer')
            provenance = source['source_label'] + ' · ' + source['source_url']
            require(metadata['y_label'] == source['unit'] and metadata['source_label'] == provenance
                    and payload['source_label'] == provenance
                    and metadata['date_axis'] is True, 'source_unit_and_real_date_axis')
            require(base64.b64decode(final_chart['b64'], validate=True) == sent[0]
                    and rendered['image'] == final_chart, 'unchanged_png_through_every_wire_boundary')

            STAGE = 'inline_user_data_to_discord_file'
            inline = {'title': '사용자 제공 수치 비교', 'chart_type': 'bar', 'x_label': '분류', 'y_label': '건',
                      'source_label': '사용자 제공 합성 수치',
                      'points': [{'x': 'A', 'y': 12}, {'x': 'B', 'y': 5}, {'x': 'C', 'y': 8}]}
            inline_chart, inline_metadata = {}, {}
            history_count, render_count, delivery_count = len(observed_history), len(observed_render), len(sent)

            def inline_tool_turn(_query, _images, cancel, **_kwargs):
                require(not cancel.is_set(), 'inline_worker_cancelled')
                tools.begin_turn()
                generated_image.begin_turn()
                try:
                    require(tools.take_chart() is None, 'inline_turn_starts_without_a_previous_chart')
                    inline_metadata.update(invoke('render_chart', inline))
                    require(inline_metadata.get('ok') is True and inline_metadata['count'] == 3,
                            'inline_chart_rendered_without_market_history')
                    output = io.BytesIO()
                    turn = runner.TurnResult(output, 1, time.monotonic())
                    turn.tool_calls_started = turn.tool_calls_completed = 1
                    turn.finish({'final_response': '사용자 제공 합성 수치 세 건을 원래 단위와 출처로 그렸습니다.'}, 0)
                    frames = [worker.decode_event(raw, 1) for raw in output.getvalue().splitlines()]
                    require([frame['type'] for frame in frames] == ['metrics', 'final'], 'inline_runner_worker_frames')
                    result = {key: value for key, value in frames[-1].items() if key != 'type'}
                    relay.validate_answer(result)
                    inline_chart.update(result['generated_chart'])
                    return result
                finally:
                    generated_image.end_turn()
                    tools.end_turn()

            server.run_turn = inline_tool_turn
            inline_message = NS(**vars(message))
            inline_message.id = 2
            inline_message.created_at = datetime.now(timezone.utc) + timedelta(seconds=2)
            inline_message.content = f'<@{bot}> 사용자 제공 합성 수치 A=12, B=5, C=8을 건 단위의 막대차트로 그려줘.'
            inline_message.to_reference = lambda **_: discord.MessageReference(
                message_id=inline_message.id, channel_id=channel_id, guild_id=guild)

            async def inline_delivery(target, text, **kwargs):
                require(target is channel and set(kwargs) <= {'chart', 'failed'}, 'inline_delivery_projection')
                return await relay.send_chart(target, text, kwargs['chart'], reply_source=inline_message)

            inline_app = relay.Relay(settings)
            inline_app.ready = True
            channel.send.reset_mock()
            await asyncio.wait_for(inline_app.handle(inline_message, bot, inline_delivery), 30)
            require(inline_app.completed == 1 and channel.send.await_count == 1
                    and len(sent) == delivery_count + 1 and files[-1].fp.closed,
                    'inline_chart_sent_once_and_closed')
            require(len(observed_history) == history_count and len(observed_render) == render_count + 1,
                    'inline_chart_never_queries_market_history')
            inline_payload, inline_rendered = observed_render[-1]
            require(inline_payload == inline and inline_metadata['y_label'] == inline['y_label']
                    and inline_metadata['source_label'] == inline['source_label']
                    and inline_metadata['date_axis'] is False, 'inline_values_source_unit_and_categories_preserved')
            require(inline_rendered['image'] == inline_chart
                    and base64.b64decode(inline_chart['b64'], validate=True) == sent[-1],
                    'inline_png_preserved_through_runner_worker_and_discord')

            STAGE = 'invalid_and_stale_data'
            tools.begin_turn()
            require(invoke('render_chart', {'dataset_id': summary['dataset_id'], 'title': 'stale'})['ok'] is False,
                    'previous_turn_dataset_rejected')
            require(tools.take_chart() is None, 'previous_turn_chart_absent')
            invalid = {'title': 'invalid public fixture', 'chart_type': 'line',
                       'points': [{'x': 'A', 'y': True}, {'x': 'B', 'y': 2}], 'source_label': 'synthetic fixture'}
            require(invoke('render_chart', invalid)['ok'] is False and tools.take_chart() is None,
                    'invalid_numeric_input_has_no_artifact')
            tools.end_turn()

            STAGE = 'cancelled_chart_cannot_cross_turns'
            tools.begin_turn()
            gate['enabled'] = True
            generic = {'title': 'public fixture', 'chart_type': 'bar', 'x_label': '범주', 'y_label': '개',
                       'source_label': 'synthetic fixture', 'points': [{'x': 'A', 'y': 2}, {'x': 'B', 'y': 5}]}
            pending = asyncio.create_task(asyncio.to_thread(invoke, 'render_chart', generic))
            require(await asyncio.to_thread(gate['entered'].wait, 5), 'render_request_reached_real_host_handler')
            tools.end_turn()
            tools.begin_turn()
            gate['release'].set()
            late = await asyncio.wait_for(pending, 15)
            require(late.get('ok') is False and late.get('error_category') == 'chart_turn_ended'
                    and tools.take_chart() is None, 'late_render_discarded_in_next_turn')
            gate['enabled'] = False
            tools.end_turn()

            STAGE = 'uncertain_delivery_is_not_retried'
            uncertain_files = []

            async def uncertain_send(_text, **kwargs):
                uncertain_files.append(kwargs['file'])
                raise OSError('synthetic uncertain delivery')

            channel.send = AsyncMock(side_effect=uncertain_send)
            try:
                await app.send_answer(delivery, channel, relay.ChartReply('합성 전송 경계', final_chart))
            except relay.DeliveryError:
                pass
            else:
                raise AssertionError('uncertain_delivery_must_fail')
            require(channel.send.await_count == 1 and len(uncertain_files) == 1
                    and uncertain_files[0].fp.closed, 'uncertain_send_once_and_file_closed')

            STAGE = 'cancelled_delivery_closes_file'
            cancelled_files = []

            async def cancelled_send(_text, **kwargs):
                cancelled_files.append(kwargs['file'])
                raise asyncio.CancelledError()

            channel.send = AsyncMock(side_effect=cancelled_send)
            try:
                await app.send_answer(delivery, channel, relay.ChartReply('합성 취소 경계', final_chart))
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError('cancelled_delivery_must_propagate')
            require(channel.send.await_count == 1 and len(cancelled_files) == 1
                    and cancelled_files[0].fp.closed, 'cancelled_file_closed_without_replay')
    finally:
        gate['release'].set()
        tools.end_turn()
        generated_image.end_turn()
        for service in (server, model):
            service.shutdown()
            service.server_close()
    print(json.dumps({'case': 'real_public_fx_chart', 'ok': True, 'count': summary['count'],
                      'first_date': summary['first_date'], 'last_date': summary['last_date'],
                      'real_proxy_plugin_runner_worker': True, 'discord_file_sends': 2,
                      'inline_points': 3, 'inline_without_market_history': True,
                      'stale_cancelled_artifacts_rejected': True, 'uncertain_send_retried': False,
                      'discord_network_stubbed': True}, ensure_ascii=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except Exception:
        print(json.dumps({'ok': False, 'case': STAGE, 'error': 'data_chart_e2e_failed_private_details_suppressed'}))
        sys.exit(1)
