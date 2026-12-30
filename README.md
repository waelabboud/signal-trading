# signal-trading
A repo that receive trade signals from telegram and posts them to amana.


Instructions
1) set the group from the url : GROUP =
2) run this prompt python3 telegram_signal_extractor.py

python3 ~/Downloads/Signal_Trading_V1/telegram_signal_extractor.py --group=-5486715465 --dow-offset=40

python3 ~/Downloads/Signal_Trading_V1/telegram_signal_extractor.py --group=-5078499522 --dow-offset=40

Set the group from telegram > url

3) Start the watcher:

python3 amana_json_watcher.py input_signal.json

4) In a separate terminal, start the break-even SL watcher:

python3 amana_break_even_watcher.py --move-sl-to-entry-after=40

Notes
-----

- For market orders, an SL explicitly labeled in pips is converted using the latest one-minute candle close. For example, `BUY GOLD NOW`, `SL: 40 pips`, with a fetched price of `3615` sets SL to `3611`.
- An absolute SL price is used as-is and does not trigger a price fetch. For example, `SL: 3605` remains `3605`.

Examples
--------

Gold uses 0.1 price units per pip. The break-even watcher uses the filled entry price when it adds missing SL/TP levels.

1) `BUY GOLD` — place a market buy. After the fill, the break-even watcher adds SL at entry minus 100 pips and TP at entry plus 100 pips.
2) `BUY GOLD SL 40 pips` — place a market buy and set SL to the latest fetched price minus 40 pips. Since TP is missing, the break-even watcher later adds TP at entry plus 100 pips.
3) `BUY GOLD LIMIT AT 3560 SL 40 pips` — place a buy limit at 3560 with SL at 3556. After the order fills, the break-even watcher adds TP at entry plus 100 pips, about 3570 if filled at 3560. The actual level can differ if the fill price differs.

Mandate to use in ChatGPT after connecting the MCP:
Place a trade without confirmation only when both conditions are met. Otherwise, print `invalid trade` and state the reason:
1) The instrument is XAUUSD.m, BTCUSD, U30USD.m, or NASUSD.m.
2) The lot size is no greater than 1.1.
3) SL and TP are optional; a trade may have either one or both missing. I will add them later.

