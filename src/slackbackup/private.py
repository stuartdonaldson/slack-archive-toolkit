#!/usr/bin/env python3
"""`slackbackup private ...` - discover/register/validate tracked private
conversations (DMs, group DMs, opted-in private channels) in private.json.
`dm` is kept as a deprecated alias of the group (sat-060)."""
import argparse
import sys
from pathlib import Path

from . import channel_logic, private_logic


def register(groups: argparse._SubParsersAction) -> None:
    group = groups.add_parser(
        "private", aliases=["dm"],
        help="register and validate tracked private conversations (DMs, group DMs, opted-in private channels); 'dm' is a deprecated alias",
    )
    sub = group.add_subparsers(dest="command", required=True)

    def _file_arg(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--private-file", "--dms-file", dest="private_file", default="./private.json")

    p_register = sub.add_parser(
        "register-matching",
        help="discover DM/group-DM conversations across registered workspaces and add them to private.json",
        epilog=(
            "Examples:\n"
            "  ./slackbackup private register-matching 'f3*'\n"
            "  ./slackbackup private register-matching '*' --no-group\n"
            "Output: appends {id, name, workspace, kind: dm} per new conversation to --private-file\n"
            "        (default ./private.json, gitignored - see .gitignore). A 1:1 DM's\n"
            "        synthesized name is 'dm-<other-user-id>' (Slack never gives one);\n"
            "        a group DM keeps Slack's own 'mpdm-...' name. Also PRUNES already-\n"
            "        tracked kind=dm conversations no longer present in a fresh listing\n"
            "        (reported as \"removed\", reason \"missing\"); kind=private_channel\n"
            "        entries are opt-in and never touched. --no-group excludes\n"
            "        group DMs (mpim), tracking 1:1 DMs only."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_register.add_argument("workspace", help="exact workspace name, a glob like 'f3*', or a comma-separated list")
    _file_arg(p_register)
    p_register.add_argument(
        "--no-group", dest="include_group", action="store_false", default=True,
        help="track 1:1 DMs only, excluding group DMs (mpim)",
    )
    p_register.set_defaults(handler=_register)

    p_report = sub.add_parser(
        "report-untracked",
        help="list private channels the account belongs to that are in neither private.json nor channels.json",
        epilog=(
            "Example:\n  ./slackbackup private report-untracked '*'\n"
            "Output: a shell script on stdout - per untracked private channel a comment line\n"
            "        (workspace, name, id, with --activity the recent message count and last\n"
            "        date) then the exact 'private add' command. Pipe it to sh to opt every\n"
            "        channel in. Progress and the count go to stderr. Writes no register."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_report.add_argument("workspace", nargs="?", default="*", help="workspace name or glob (default '*')")
    _file_arg(p_report)
    p_report.add_argument("--channels-file", default="./channels.json")
    p_report.add_argument(
        "--activity", action="store_true",
        help="probe each channel (one slackdump call per channel, nothing kept) for recent message count and last date",
    )
    p_report.add_argument("--activity-days", type=int, default=90, help="activity window in days (default 90)")
    p_report.set_defaults(handler=_report)

    p_add = sub.add_parser(
        "add",
        help="opt a private channel you are a member of in to tracking (kind=private_channel)",
        epilog=(
            "Example:\n  ./slackbackup private add f3pugetsound C0123ABC --private-file private.json\n"
            "Output: appends {id, name, workspace, kind: private_channel} to --private-file.\n"
            "        Refuses a public channel, a non-member or unknown channel, or one\n"
            "        already tracked in private.json or channels.json."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_add.add_argument("workspace")
    p_add.add_argument("channel", help="channel name (with or without #) or id")
    _file_arg(p_add)
    p_add.add_argument("--channels-file", default="./channels.json")
    p_add.set_defaults(handler=_add)

    p_validate = sub.add_parser(
        "validate",
        help="validate a private.json file",
        epilog=(
            "Example:\n  ./slackbackup private validate private.json\n"
            "Output: no file written - exits 0 (valid) or 1 with an error printed to stderr."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_validate.add_argument("private_file")
    p_validate.set_defaults(handler=_validate)


def _note_alias(args: argparse.Namespace) -> None:
    if args.group == "dm":
        print("slackbackup: 'dm' is deprecated; use 'private' (same subcommands)", file=sys.stderr)


def _register(args: argparse.Namespace) -> int:
    _note_alias(args)
    result = private_logic.register_matching(args.workspace, Path(args.private_file), include_group=args.include_group)

    for workspace in result["workspaces_skipped_unregistered"]:
        print(
            f"private register-matching: skipping '{workspace}' - not registered yet "
            f"(run: workspace register {workspace} <cookie>)",
            file=sys.stderr,
        )

    for entry in result["added"]:
        print(f"private register-matching: added {entry['name']} ({entry['id']}) in {entry['workspace']} to {args.private_file}")

    for entry in result["removed"]:
        print(
            f"private register-matching: removed {entry['name']} ({entry['id']}) from "
            f"{entry['workspace']} — {entry['reason']}"
        )

    print(
        f"private register-matching: {len(result['added'])} new conversation(s), "
        f"{len(result['removed'])} removed, across {len(result['workspaces_checked'])} workspace(s)"
    )
    return 0


def _report(args: argparse.Namespace) -> int:
    _note_alias(args)
    rows = private_logic.untracked_private_channels(args.workspace, Path(args.private_file), Path(args.channels_file))
    days = args.activity_days if args.activity else None
    if days is not None:
        rows = private_logic.attach_activity(rows, days)
    sys.stdout.write(private_logic.render_report_script(rows, args.private_file, days))
    print(f"private report-untracked: {len(rows)} private channel(s) not tracked", file=sys.stderr)
    return 0


def _add(args: argparse.Namespace) -> int:
    _note_alias(args)
    try:
        channel_id, name = private_logic.add(
            args.workspace, args.channel, Path(args.private_file), Path(args.channels_file)
        )
    except channel_logic.ChannelError as exc:
        print(f"private add: {exc}", file=sys.stderr)
        return 1
    print(f"private add: added {name} ({channel_id}) in {args.workspace} to {args.private_file} as private_channel")
    return 0


def _validate(args: argparse.Namespace) -> int:
    _note_alias(args)
    try:
        channel_logic.validate(Path(args.private_file))
    except channel_logic.ChannelError as exc:
        print(f"private validate: {exc}", file=sys.stderr)
        return 1
    return 0
