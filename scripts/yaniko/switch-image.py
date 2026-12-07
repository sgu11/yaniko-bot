#!/usr/bin/env python3
"""Commit and apply a fixed image-generation profile on Oracle; no builds/Discord posts."""
import argparse
import json
from image_profiles import IMAGE_PROFILES
from profile_switch import ROOT, recover, switch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', nargs='?', choices=IMAGE_PROFILES)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--source-only', action='store_true', help='edit selection sources locally')
    modes.add_argument('--check', action='store_true', help='verify the proposed switch without writing')
    modes.add_argument('--recover', action='store_true', help='restore an interrupted Oracle profile switch')
    args = parser.parse_args()
    if args.recover:
        if args.profile is not None:
            parser.error('--recover does not take a profile')
        recover('image')
        return
    if args.profile is None:
        parser.error('a profile is required')
    changes = {'config/yaniko/image-profile.json': (json.dumps({'profile': args.profile}) + '\n').encode()}
    switch('image', args.profile, changes, source_only=args.source_only, check=args.check)


if __name__ == '__main__':
    main()
