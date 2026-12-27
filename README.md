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

Mandate to use in chatgpt after connecting the mcp:
Whenever you receive a trade with the following conditions met then no need for confirmation, otherwise print 'invalid trade' and state the reason, conditions:
1) Both SL and TP are set
2) The instrument is XAUUSD.m/BTCUSD/U30USD.m/NASUSD.m
3) If it is a buy limit or sell limit, then distance from suggested price to SL must be less than distance of suggested price to TP1
4) If it is buy now/ sell now, no need to check any distance to SL/ TP.
5) If lot size > 1.1 don't accept the trade.
