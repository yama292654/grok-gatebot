"""Ticker extraction from Telegram text. Run: venv/bin/python tests/test_sources.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot.sources import extract_tickers

bases = {"AKE", "BTC", "EVAA", "EUL", "PEPE", "SOL", "AI", "ONE"}
t = "【链上异动】AKE 那批地址又在出货 收到 6.8 亿枚 $AKE，BTC/USDT 走弱，EUL_USDT 爆空，PEPEUSDT 拉盘, THE ONE AI"
got = extract_tickers(t, bases)
assert got["AKE"] == "bare" or got["AKE"] == "cashtag"
assert {"AKE", "BTC", "EUL", "PEPE", "ONE"} <= set(got), got
assert "AI" not in got and "THE" not in got        # stoplist
assert extract_tickers("$evaa to the moon", bases) == {"EVAA": "cashtag"}
assert extract_tickers("0x13E10F8F03b2755B30E3C92FaD5C36947d8aeEDf", bases) == {}
print("source extraction tests passed")
