"""飞书适配器包：导出 FeishuAdapter 及原有公共符号。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Protocol
import uuid

from bridge.adapters.base import ActionHandler, Adapter, AdapterError, MessageHandler
from bridge.adapters.feishu.adapter import FeishuAdapter
from bridge.adapters.feishu.client import FeishuClient
from bridge.adapters.feishu.helpers import (
    DATE_RE,
    DEFAULT_TIMEOUT,
    FILE_RE,
    IMAGE_RE,
    MAX_BACKOFF,
    SessionStore,
    date_of,
    event_to_message,
    lark_result,
    log,
    parse_file,
    parse_image_key,
)
from bridge.core.models import ActionEvent, InboundMessage, Media, Reply

__all__ = [
    "ActionEvent",
    "ActionHandler",
    "Adapter",
    "AdapterError",
    "Any",
    "DATE_RE",
    "DEFAULT_TIMEOUT",
    "FILE_RE",
    "FeishuAdapter",
    "FeishuClient",
    "IMAGE_RE",
    "InboundMessage",
    "MAX_BACKOFF",
    "Media",
    "MessageHandler",
    "OrderedDict",
    "Path",
    "Protocol",
    "Reply",
    "SessionStore",
    "annotations",
    "asyncio",
    "contextlib",
    "date_of",
    "deque",
    "event_to_message",
    "json",
    "lark_result",
    "log",
    "logging",
    "os",
    "parse_file",
    "parse_image_key",
    "re",
    "tempfile",
    "uuid",
]
