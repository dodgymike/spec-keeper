"""The shared ``speckeeper task`` subcommand group.

Several modules add verbs under ``task`` (``cmd_task_read`` adds ``list`` and ``show``; a ``create`` verb may follow).
argparse refuses a second ``add_parser("task")`` on the same subparsers, so each one asks for the group here instead
of creating it.
"""
from __future__ import annotations


def task_group(sub):
    """The ``task`` group's own subparsers (``dest="task_verb"``), created on ``sub`` the first time it is asked for."""
    p = sub.choices.get("task")
    if p is None:
        p = sub.add_parser("task", help="read (and, where available, create) Spec Server tasks")
        p.set_defaults(_task_sub=p.add_subparsers(dest="task_verb", required=True))
    return p.get_default("_task_sub")
