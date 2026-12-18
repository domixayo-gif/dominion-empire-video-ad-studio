from .meta import Facebook, Instagram
from .tiktok import TikTok
from .youtube import YouTube


def default_publishers(http=None):
    kw = {"http": http} if http else {}
    return {p.name: p(**kw) for p in (YouTube, Facebook, Instagram, TikTok)}
