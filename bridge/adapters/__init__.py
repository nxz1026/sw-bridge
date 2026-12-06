"""平台适配器。每个文件一个平台，互不依赖。"""

from bridge.adapters.base import Adapter, AdapterError, MessageHandler

__all__ = ["Adapter", "AdapterError", "MessageHandler"]
