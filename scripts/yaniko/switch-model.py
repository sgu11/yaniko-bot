#!/usr/bin/env python3
"""Commit and apply a fixed model profile on Oracle; no images/builds/Discord posts."""
import argparse
import json
import re
from model_profiles import PROFILES, model_config
from profile_switch import ROOT, recover, switch


def render_config(text, name):
    config = model_config(PROFILES[name])
    block = 'model:\n' + ''.join(f'  {key}: {str(value).lower() if isinstance(value, bool) else value}\n' for key, value in config.items())
    result, count = re.subn(r'(?ms)^model:\n.*?(?=^\S)', lambda _: block, text)
    if count != 1:
        raise ValueError('model block missing or ambiguous')
    effort = PROFILES[name].get('effort', 'low')
    result, count = re.subn(r'^  reasoning_effort: .*$', '  reasoning_effort: ' + effort, result, flags=re.M)
    if count != 1:
        raise ValueError('reasoning setting missing or ambiguous')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', nargs='?', choices=PROFILES)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--source-only', action='store_true', help='edit selection sources locally')
    modes.add_argument('--check', action='store_true', help='verify the proposed switch without writing')
    modes.add_argument('--recover', action='store_true', help='restore an interrupted Oracle profile switch')
    args = parser.parse_args()
    if args.recover:
        if args.profile is not None:
            parser.error('--recover does not take a profile')
        recover('model')
        return
    if args.profile is None:
        parser.error('a profile is required')
    if not args.source_only and args.profile not in ('muse', 'deepseek', 'mimo'):
        parser.error('canonical defaults support muse, deepseek and mimo')
    changes = {'config/yaniko/model-profile.json': (json.dumps({'profile': args.profile}) + '\n').encode()}
    config = 'config/yaniko/config.yaml'
    changes[config] = render_config((ROOT / config).read_text(), args.profile).encode()
    switch('model', args.profile, changes, source_only=args.source_only, check=args.check)


if __name__ == '__main__':
    main()
