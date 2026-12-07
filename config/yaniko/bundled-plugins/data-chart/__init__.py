"""Bounded chart tools; datasets and PNGs live only in the current turn."""
import json
import sys

sys.path.insert(0, '/opt/yaniko-bot')
from chart_tools import (
    CHART_SCHEMA, GEOCODE_SCHEMA, HISTORY_SCHEMA, MAP_SCHEMA, PELE_SCHEMA, ROUTE_SCHEMA, STATS_SCHEMA, TABLE_SCHEMA,
    handle_chart, handle_geocode, handle_history, handle_map, handle_pele, handle_route, handle_statistics, handle_table,
)


def history(args, **kwargs):
    return json.dumps(handle_history(args, **kwargs), ensure_ascii=False)


def chart(args, **kwargs):
    return json.dumps(handle_chart(args, **kwargs), ensure_ascii=False)


def statistics(args, **kwargs):
    return json.dumps(handle_statistics(args, **kwargs), ensure_ascii=False)


def pele(args, **kwargs):
    return json.dumps(handle_pele(args, **kwargs), ensure_ascii=False)


def table(args, **kwargs):
    return json.dumps(handle_table(args, **kwargs), ensure_ascii=False)


def geocode(args, **kwargs):
    return json.dumps(handle_geocode(args, **kwargs), ensure_ascii=False)


def route(args, **kwargs):
    return json.dumps(handle_route(args, **kwargs), ensure_ascii=False)


def render_map(args, **kwargs):
    return json.dumps(handle_map(args, **kwargs), ensure_ascii=False)


def register(ctx):
    for schema, handler in ((HISTORY_SCHEMA, history), (STATS_SCHEMA, statistics), (CHART_SCHEMA, chart),
                            (PELE_SCHEMA, pele), (TABLE_SCHEMA, table),
                            (GEOCODE_SCHEMA, geocode), (ROUTE_SCHEMA, route), (MAP_SCHEMA, render_map)):
        ctx.register_tool(name=schema['name'], toolset='data_chart', schema=schema,
                          handler=handler, requires_env=[], description=schema['description'])
