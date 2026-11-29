"""VK community wall collector: official API first, public HTML fallback."""

from fast_parser.vk.collect import VkStats, collect_vk

__all__ = ["VkStats", "collect_vk"]
