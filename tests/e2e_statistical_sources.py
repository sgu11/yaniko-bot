"""Real public statistics -> registered tool/proxy -> numeric reply and chart.

Use Oracle's existing Discord Python; --source selects reviewed source modules.
OECD, World Bank and OWID reads, the host renderer and every delivery wire are
real. A deterministic caller selects tools; native model selection has a
separate operator canary. Only Discord network sends are replaced. Public
datasets and PNGs stay in RAM; an OS-managed directory holds synthetic sockets.
The existing e2e_data_chart.py covers cancellation and uncertain-send behavior.
"""
import argparse
import asyncio
import base64
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import http.client
import importlib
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
from urllib.parse import parse_qs, urlsplit
import urllib.request

import discord
from PIL import Image

from e2e_data_chart import load

STAGE = 'initialization'
DIAGNOSTICS = {}


class ContractFailure(Exception):
    """Only fixed, test-owned reason codes may cross the diagnostic boundary."""


def require(condition, reason):
    if not condition:
        raise ContractFailure(reason)


def month_number(value):
    return int(value[:4]) * 12 + int(value[5:7]) - 1


def valid_series(result):
    require(result.get('ok') is True, 'real_public_statistics_available')
    points = result['points']
    require(points and result['count'] == len(points), 'nonempty_observation_count')
    dates = [point['date'] for point in points]
    require(dates == sorted(set(dates)), 'observations_sorted_unique')
    require(all(date.fromisoformat(day) for day in dates), 'iso_observation_anchors')
    require(all(type(point['value']) in (int, float) and math.isfinite(point['value'])
                for point in points), 'finite_actual_observations')
    require(result['first_date'] == dates[0] and result['last_date'] == dates[-1], 'observation_extents')
    require(isinstance(result.get('unit'), str) and result['unit'], 'statistics_unit_present')
    require(urlsplit(result['source_url']).scheme == 'https', 'public_source_provenance')
    return points


async def run(args):
    global STAGE
    helpers = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(helpers))
    for name in ('model_profiles', 'image_profiles', 'generated_image', 'statistical_sources',
                 'chart_tools', 'data_chart', 'capabilities', 'image_tasks', 'generated_video',
                 'voice_stt', 'attach_image', 'attach_video', 'video_analysis', 'x_post',
                 'naver_stock', 'naver_market', 'market_brief', 'web_broker'):
        importlib.import_module(name)
    import statistical_sources as stats
    import chart_tools as tools
    import capabilities
    import data_chart
    import generated_image
    import market_brief
    import market_news
    import market_situation
    relay = load('statistics_relay', helpers / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    worker = load('statistics_worker', helpers / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    runner = load('statistics_runner', helpers / 'discord-turn.py' if args.source else '/srv/yaniko-bot/artifacts/discord-turn.py')
    proxy = load('statistics_proxy', helpers / 'model-proxy.py' if args.source else '/usr/local/libexec/yaniko-bot-model-proxy')
    plugin = load('statistics_plugin', args.source / 'config/yaniko/bundled-plugins/data-chart/__init__.py'
                  if args.source else '/etc/yaniko-bot/bundled-plugins/data-chart/__init__.py')
    registered = {}
    plugin.register(NS(register_tool=lambda **entry: registered.setdefault(entry['name'], entry)))
    require(set(registered) == {'get_market_history', 'get_statistics', 'render_chart', 'render_pele', 'render_table', 'geocode_place', 'get_route', 'render_map'}, 'real_plugin_registry')

    STAGE = 'catalog_schema_and_model_context'
    catalog = stats.catalog()
    ready = {entry['dataset']: entry for entry in catalog if entry.get('ready') is True}
    require(len(ready) == len(catalog) >= 8, 'catalog_only_contains_ready_datasets')
    require({'kr_cpi', 'kr_inflation_yoy', 'population', 'gdp_per_capita', 'gdp_growth',
             'life_expectancy', 'co2_per_capita', 'renewable_electricity_share'} <= ready.keys(), 'ready_source_families')
    schema = registered['get_statistics']['schema']
    require(set(schema['parameters']['properties']['dataset']['enum']) == ready.keys(), 'schema_enum_equals_catalog')
    require(schema['parameters']['additionalProperties'] is False, 'no_caller_url_schema')
    context = capabilities.model_context('synthetic-e2e', 'synthetic-e2e', capabilities.TOOLS, False)
    context = json.loads(context[context.index('{'):])
    require('get_statistics' in context['tools'] and 'get_statistics' in runner.TOOLS, 'statistics_in_strict_native_tools')
    require({entry['dataset'] for entry in context['statistics_catalog']} == ready.keys(), 'model_context_has_actual_catalog')
    require(all(all(entry[key] == ready[entry['dataset']][key]
                    for key in ('name', 'provider', 'frequency', 'unit', 'countries'))
                for entry in context['statistics_catalog']), 'model_catalog_matches_provider_metadata')
    require((market_brief.resolve('국장 어때') or {}).get('markets') == ['KR']
            and (market_brief.resolve('오늘 시황') or {}).get('default_market') is True
            and (market_brief.resolve('미국 지수') or {}).get('markets') == ['US']
            and 'KOSPI' in (market_brief.resolve('한국 CPI 발표 후 코스피 지수 전망') or {}).get('codes', []),
            'explicit_equity_intent_preserved')

    def invoke(name, payload):
        result = json.loads(registered[name]['handler'](payload))
        require(isinstance(result, dict) and type(result.get('ok')) is bool, 'actual_tool_json_result')
        return result

    network_attempts, broker_paths, fetches, renders, deliveries, files = [], [], [], [], [], []
    market_reads = []
    original_open, original_fetch, original_render = urllib.request.OpenerDirector.open, stats.fetch, data_chart.render
    original_quote, original_news, original_situation = relay.fetch_index_snapshot, market_news.collect, market_situation.collect

    def public_open(opener, request, *values, **kwargs):
        address = request.full_url if isinstance(request, urllib.request.Request) else request
        parsed = urlsplit(address)
        require(parsed.scheme == 'https' and not parsed.username and not parsed.password, 'authfree_https_provider_request')
        require(not ({key.lower() for key in parse_qs(parsed.query)} & {'servicekey', 'api_key', 'apikey'})
                and (not isinstance(request, urllib.request.Request) or not request.has_header('Authorization')),
                'no_provider_credentials_used')
        network_attempts.append(parsed.hostname)
        return original_open(opener, request, *values, **kwargs)

    def observed_fetch(payload):
        result = original_fetch(payload)
        fetches.append((dict(payload), result))
        return result

    def observed_render(payload):
        result = original_render(payload)
        renders.append((payload, result))
        return result

    async def observed_quote(*values, **kwargs):
        market_reads.append('quote')
        return await original_quote(*values, **kwargs)

    async def observed_news(*values, **kwargs):
        market_reads.append('news')
        return await original_news(*values, **kwargs)

    async def observed_situation(*values, **kwargs):
        market_reads.append('situation')
        return await original_situation(*values, **kwargs)

    class AuditedHandler(proxy.Handler):
        def do_POST(self):
            broker_paths.append(self.path)
            return super().do_POST()

    scratch = Path(tempfile.mkdtemp(prefix='hermes-statistics-e2e-'))
    model_socket, worker_socket = str(scratch / 'model.sock'), str(scratch / 'worker.sock')
    model = proxy.Server(model_socket, AuditedHandler)
    model.slots = threading.BoundedSemaphore(2)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    with patch.dict(os.environ, {'STATE_DIRECTORY': str(scratch)}):
        server = worker.Server(worker_socket, worker.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    relay.WORKER_SOCKET = worker_socket
    base_connection = http.client.HTTPConnection

    class LocalBroker(base_connection):
        def __init__(self, host, port=None, **kwargs):
            require(host == '127.0.0.1' and port == 18080, 'fixed_statistics_broker')
            super().__init__('localhost', **kwargs)

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(model_socket)

    broker_http = NS(client=NS(HTTPConnection=LocalBroker, HTTPException=http.client.HTTPException))
    summaries, charts = [], []
    turn_request = {'dataset': 'population', 'country': 'KOR'}
    draw = False

    def actual_tool_turn(_query, _images, cancel, **_kwargs):
        require(not cancel.is_set(), 'statistics_turn_not_cancelled')
        tools.begin_turn()
        generated_image.begin_turn()
        try:
            summary = invoke('get_statistics', turn_request)
            summaries.append(summary)
            require(summary.get('ok') is True and 'points' not in summary, 'summary_hides_full_dataset')
            text = f"{summary['name']}: {summary['latest']['period']} {summary['latest']['value']} {summary['unit']}"
            if draw:
                require(summary['chart_available'] is True, 'complete_dataset_can_render')
                metadata = invoke('render_chart', {'dataset_id': summary['dataset_id'], 'title': '한국 소비자물가 월별 추세'})
                require(metadata.get('ok') is True and 'image' not in metadata, 'chart_tool_metadata_only')
            output = io.BytesIO()
            turn = runner.TurnResult(output, 1, time.monotonic())
            turn.tool_calls_started = turn.tool_calls_completed = 2 if draw else 1
            turn.finish({'final_response': text}, 0)
            frames = [worker.decode_event(raw, 1) for raw in output.getvalue().splitlines()]
            require([frame['type'] for frame in frames] == ['metrics', 'final'], 'actual_runner_worker_frames')
            result = {key: value for key, value in frames[-1].items() if key != 'type'}
            relay.validate_answer(result)
            if draw:
                require(result.get('generated_chart') and 'generated_image' not in result, 'statistics_chart_wire')
                charts.append(result['generated_chart'])
            else:
                require(not result.get('generated_chart') and not result.get('generated_image'), 'numeric_answer_has_no_attachment')
            return result
        finally:
            generated_image.end_turn()
            tools.end_turn()

    server.run_turn = actual_tool_turn
    guild, channel_id, user, bot = (10000000000000000 + n for n in range(11, 15))
    channel = NS(id=channel_id, guild=NS(id=guild, me=None), permissions_for=lambda _: NS(attach_files=True))

    async def network_send(text, **kwargs):
        attachment = kwargs.get('file')
        raw = None
        if attachment is not None:
            require(isinstance(attachment, discord.File) and attachment.filename == 'chart.png', 'real_pinned_discord_file')
            raw = attachment.fp.read()
            with Image.open(io.BytesIO(raw)) as image:
                require(image.format == 'PNG' and image.size == (1200, 640), 'statistics_png_dimensions')
                require(image.convert('RGB').getextrema() != ((255, 255),) * 3, 'statistics_chart_has_pixels')
            files.append(attachment)
        deliveries.append({'text': text, 'png': raw})
        return NS(id=100 + len(deliveries), channel=channel)

    channel.send = AsyncMock(side_effect=network_send)
    app = relay.Relay(relay.Settings('synthetic-token-' * 5, user, channel_id, guild))
    app.ready = True

    async def deliver(index, content):
        message = NS(id=index, content=f'<@{bot}> {content}', attachments=[], reference=None,
                     channel=channel, guild=channel.guild, author=NS(id=user, bot=False, display_name='synthetic operator'),
                     webhook_id=None, mentions=[NS(id=bot)], created_at=datetime.now(timezone.utc) + timedelta(seconds=2))
        message.to_reference = lambda **_: discord.MessageReference(message_id=index, channel_id=channel_id, guild_id=guild)

        async def send(target, text, **kwargs):
            if kwargs.get('chart'):
                return await relay.send_chart(target, text, kwargs['chart'], reply_source=message)
            return await target.send(text)

        await asyncio.wait_for(app.handle(message, bot, send), 120)

    try:
        with patch.object(urllib.request.OpenerDirector, 'open', public_open), \
                patch.object(stats, 'fetch', observed_fetch), patch.object(data_chart, 'render', observed_render), \
                patch.object(tools, 'http', broker_http), \
                patch.object(relay, 'fetch_index_snapshot', observed_quote), \
                patch.object(market_news, 'collect', observed_news), \
                patch.object(market_situation, 'collect', observed_situation), redirect_stdout(io.StringIO()):
            STAGE = 'real_oecd_monthly_coverage_and_cache'
            cpi_args = {'dataset': 'kr_cpi', 'country': 'KOR', 'last_n': 48}
            cpi = stats.fetch(cpi_args)
            points = valid_series(cpi)
            require(network_attempts and cpi['cache_hit'] is False, 'first_public_read_performs_http')
            require(cpi['frequency'] == 'monthly' and type(cpi.get('base_year')) is int
                    and str(cpi['base_year']) in cpi['unit'], 'monthly_index_reference_year_is_explicit')
            months = [month_number(point['date']) for point in points]
            require(len(points) == 48 and months == list(range(months[-1] - 47, months[-1] + 1)), 'forty_eight_continuous_cpi_months')
            require(cpi['coverage_complete'] is True, 'complete_monthly_coverage_reported')
            now_month = datetime.now(timezone.utc).year * 12 + datetime.now(timezone.utc).month - 1
            require(0 <= now_month - months[-1] <= 3, 'recent_published_month_not_stale')
            before = len(network_attempts)
            repeated = stats.fetch(cpi_args)
            require(repeated['cache_hit'] is True and repeated['points'] == points
                    and len(network_attempts) == before, 'cache_hit_without_provider_http')

            STAGE = 'explicit_monthly_period_matches_observations'
            expected_period = points[-36:]
            start_period, end_period = expected_period[0]['date'][:7], expected_period[-1]['date'][:7]
            explicit = stats.fetch({'dataset': 'kr_cpi', 'country': 'KOR',
                                    'start_period': start_period, 'end_period': end_period})
            explicit_points = valid_series(explicit)
            require(explicit_points == expected_period and len(explicit_points) == 36
                    and explicit['coverage_complete'] is True and explicit['missing_periods'] == []
                    and explicit['requested_start'] == explicit['first_period'] == start_period
                    and explicit['requested_end'] == explicit['last_period'] == end_period,
                    'explicit_cpi_range_preserves_all_36_actual_observations')

            STAGE = 'inflation_uses_twelve_month_lag'
            inflation = stats.fetch({'dataset': 'kr_inflation_yoy', 'country': 'KOR', 'last_n': 36})
            yoy = valid_series(inflation)
            require(len(yoy) == 36 and [point['date'] for point in yoy] == [point['date'] for point in points[12:]], 'yoy_36_matching_months')
            require(all(abs(point['value'] - (points[index + 12]['value'] / points[index]['value'] - 1) * 100) < 0.000001
                        for index, point in enumerate(yoy)), 'yoy_actual_twelve_month_ratio')

            STAGE = 'real_owid_annual_series'
            before = len(network_attempts)
            owid = stats.fetch({'dataset': 'life_expectancy', 'country': 'KOR', 'last_n': 3})
            require(len(valid_series(owid)) == 3 and owid['frequency'] == 'annual'
                    and len(network_attempts) > before, 'three_actual_owid_annual_observations')

            STAGE = 'worldbank_single_value_numeric_delivery'
            before = len(network_attempts)
            await deliver(1, '대한민국의 최근 공표된 인구를 수치로 알려줘.')
            population = fetches[-1][1]
            population_points = valid_series(population)
            summary = summaries[-1]
            require(len(population_points) == summary['count'] == 1
                    and summary['latest']['value'] == population_points[0]['value']
                    and summary['latest']['period'] == population['last_period']
                    and population['frequency'] == 'annual' and len(population['last_period']) == 4
                    and population['coverage_complete'] is True and len(network_attempts) > before,
                    'single_value_summary_matches_provider')
            require(summary['chart_available'] is False and len(deliveries) == 1
                    and deliveries[0]['png'] is None and not files
                    and str(summary['latest']['value']) in deliveries[0]['text'], 'actual_numeric_answer_without_chart')
            tools.begin_turn()
            single = invoke('get_statistics', turn_request)
            rejected_chart = invoke('render_chart', {'dataset_id': single['dataset_id'], 'title': 'single observation'})
            require(rejected_chart.get('ok') is False
                    and rejected_chart.get('error_category') == 'not_enough_chart_points'
                    and tools.take_chart() is None and not renders, 'single_observation_never_invents_chart_points')
            tools.end_turn()

            STAGE = 'full_statistics_dataset_to_discord_file'
            draw, turn_request = True, cpi_args
            before = len(network_attempts)
            await deliver(2, '한국 소비자물가의 최근 4년 월별 지수 차트를 그려줘.')
            require(len(network_attempts) == before, 'chart_reuses_public_dataset_cache')
            DIAGNOSTICS.update(completed=app.completed, send_attempts=channel.send.await_count,
                               deliveries=len(deliveries), files=len(files), charts=len(charts),
                               renders=len(renders), files_closed=[file.fp.closed for file in files],
                               text_lengths=[len(item['text']) for item in deliveries],
                               with_file=[item['png'] is not None for item in deliveries])
            require(app.completed == 2 and channel.send.await_count == len(deliveries)
                    and len(files) == 1 and files[0].fp.closed
                    and sum(item['png'] is not None for item in deliveries) == 1,
                    'one_chart_attachment_once_and_closed')
            DIAGNOSTICS.clear()
            payload, rendered = renders[-1]
            require(payload['points'] == [{'x': point['date'], 'y': point['value']} for point in points], 'all_fetched_values_reach_renderer')
            require(payload['y_label'] == cpi['unit'] and cpi['source_url'] in payload['source_label'], 'chart_preserves_unit_and_provenance')
            require(rendered['date_axis'] is True and rendered['image'] == charts[0]
                    and base64.b64decode(charts[0]['b64'], validate=True) == deliveries[-1]['png'], 'same_png_across_all_wires')
            require(not market_reads, 'statistics_never_fetches_equity_quotes_or_news')
            require(set(broker_paths) == {'/v1/chart/statistics', '/v1/chart/render'}, 'no_web_search_or_extraction_route')

            STAGE = 'unsupported_inputs_and_missing_data'
            before = len(network_attempts)
            for invalid in ({'dataset': 'unknown_dataset'}, {'dataset': 'https://example.com/data.csv'},
                            {'dataset': 'population', 'url': 'https://example.com/data.csv'},
                            {'dataset': 'kr_cpi', 'country': 'USA'}, {'dataset': 'population', 'country': 'KO'}):
                tools.begin_turn()
                result = invoke('get_statistics', invalid)
                tools.end_turn()
                require(result.get('ok') is False and not ({'points', 'latest', 'dataset_id', 'value'} & result.keys()), 'invalid_request_returns_no_invented_values')
            require(len(network_attempts) == before, 'invalid_requests_never_reach_provider_http')
            tools.begin_turn()
            missing = invoke('get_statistics', {'dataset': 'population', 'country': 'KOR', 'start_period': '1900', 'end_period': '1900'})
            tools.end_turn()
            require(missing.get('ok') is False and missing.get('error_category') == 'no_data'
                    and not ({'points', 'latest', 'dataset_id', 'value'} & missing.keys()), 'actual_missing_period_has_no_fabricated_value')
    finally:
        tools.end_turn()
        generated_image.end_turn()
        for service in (server, model):
            service.shutdown()
            service.server_close()
    print(json.dumps({'ok': True, 'case': 'public_structured_statistics', 'catalog_count': len(ready),
                      'cpi_months': len(points), 'latest_cpi_period': cpi['last_period'],
                      'continuous_last_36_months': True, 'explicit_cpi_months': len(explicit_points),
                      'yoy_months': len(yoy),
                      'providers': ['OECD', 'World Bank', 'OWID'], 'cache_without_http': True,
                      'numeric_replies': 1, 'chart_attachments': len(files), 'discord_network_stubbed': True,
                      'equity_prefetch_calls': len(market_reads),
                      'provider_http_attempts': len(network_attempts), 'broker_no_web_search_or_extract': True}, ensure_ascii=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except ContractFailure as exc:
        print(json.dumps({'ok': False, 'case': STAGE, 'error': str(exc), 'diagnostics': DIAGNOSTICS}))
        sys.exit(1)
    except Exception:
        print(json.dumps({'ok': False, 'case': STAGE, 'error': 'statistics_e2e_failed_private_details_suppressed'}))
        sys.exit(1)
